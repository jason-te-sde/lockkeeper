"""A stdio MCP server that exposes lockkeeper's Jira tools.

Reads run the same functions as the in-process registry. Each write tool takes its model
arguments plus `idempotency_key`, `target_ref` and `expected_version`, rebuilds the approved
action and runs the same `WriteSpec.execute`, so the guard, the target binding, the version
check and the time budget are the in-process ones. Failures come back as error results with a
prefix the worker decodes: `REFUSED:`, `STALE:` or `OUTCOME_UNKNOWN:`.

Jira credentials are `JIRA_BASE_URL`, `JIRA_EMAIL` and `JIRA_API_TOKEN`. Each comes from the
file named by `--credentials-file` (`KEY=VALUE` lines, mode 0600) and otherwise from the
environment. They are never printed or logged, and never belong in the command line.
"""

from __future__ import annotations

import argparse
import logging
import os
import stat
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import anyio.to_thread
import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent, Tool
from pydantic import ValidationError
from sluice.core.model import JSON, Action, ToolCall
from sluice.tools import (
    ActionRefused,
    OutcomeUnknown,
    TargetChanged,
    ToolArgsInvalid,
    ToolCallFailed,
    ToolRegistry,
    UnknownTool,
    tool_def,
)

from lockkeeper.config import ConfigError, LockkeeperConfig, load_config
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.gateway import JiraGateway, make_write_client
from lockkeeper.kb import KnowledgeBase
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.fixtures import load_fixture
from lockkeeper.tools.reads import read_tools
from lockkeeper.tools.writes import WRITE_SPECS, WriteSpec

SERVER_NAME = "lockkeeper-jira"
KEY_ARG = "idempotency_key"
BINDING_ARGS = ("target_ref", "expected_version")


def _result(text: str, *, error: bool) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=error)


def _write_schema(spec: WriteSpec) -> dict[str, Any]:
    schema = spec.args_model.model_json_schema(by_alias=True)
    props: dict[str, Any] = dict(schema.get("properties", {}))
    props[KEY_ARG] = {"type": "string", "description": "Idempotency key of this write."}
    props["target_ref"] = {
        "anyOf": [{"type": "string"}, {"type": "null"}],
        "default": None,
        "description": "The target the approval was bound to.",
    }
    props["expected_version"] = {
        "anyOf": [{"type": "string"}, {"type": "null"}],
        "default": None,
        "description": "The target version the approval was bound to.",
    }
    schema["properties"] = props
    schema["required"] = [*schema.get("required", []), KEY_ARG]
    return schema


class LockkeeperServer(MCPServer):
    """Serves the read tools, and the write tools only when not `read_only`."""

    def __init__(self, gw: JiraGateway, kb: KnowledgeBase | None, *, read_only: bool) -> None:
        """Build the tool table over a gateway."""
        super().__init__(SERVER_NAME)
        self._gw = gw
        self._reads = ToolRegistry()
        self._read_defs = []
        for read in read_tools(gw, kb):
            self._reads.register(read)
            self._read_defs.append(tool_def(read))
        self._writes: dict[str, WriteSpec] = (
            {} if read_only else {spec.name: spec for spec in WRITE_SPECS}
        )

    async def list_tools(self) -> list[Tool]:
        """List the read tools and the write tools."""
        tools = [
            Tool(name=d.name, description=d.description, input_schema=dict(d.input_schema))
            for d in self._read_defs
        ]
        tools.extend(
            Tool(name=s.name, description=s.description, input_schema=_write_schema(s))
            for s in self._writes.values()
        )
        return tools

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Any = None
    ) -> CallToolResult:
        """Run a read tool or a write tool; failures are error results."""
        spec = self._writes.get(name)
        if spec is not None:
            return await anyio.to_thread.run_sync(self._write, spec, arguments)
        return await anyio.to_thread.run_sync(self._read, name, arguments)

    def _read(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        try:
            return _result(self._reads.call_read(ToolCall("mcp", name, arguments)), error=False)
        except (ToolArgsInvalid, ToolCallFailed, UnknownTool) as exc:
            return _result(getattr(exc, "message", None) or str(exc), error=True)

    def _write(self, spec: WriteSpec, arguments: dict[str, Any]) -> CallToolResult:
        raw = dict(arguments)
        key = raw.pop(KEY_ARG, None)
        if not isinstance(key, str) or not key:
            return _result(f"{KEY_ARG} is required", error=True)
        target_ref = raw.pop("target_ref", None)
        version = raw.pop("expected_version", None)
        try:
            args = spec.args_model.model_validate(raw).model_dump(mode="json", by_alias=True)
        except ValidationError as exc:
            parts = [
                f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}"
                for e in exc.errors()
            ]
            return _result(f"invalid arguments: {'; '.join(parts)}", error=True)
        action = Action("mcp", spec.name, _json_dict(args), target_ref, version)
        try:
            return _result(spec.execute(self._gw, action, key), error=False)
        except ActionRefused as exc:
            return _result(f"REFUSED: {exc.reason}", error=True)
        except TargetChanged as exc:
            return _result(f"STALE:{exc.current_version or ''}", error=True)
        except OutcomeUnknown as exc:
            return _result(f"OUTCOME_UNKNOWN: {exc.reason}", error=True)
        except Exception as exc:
            # Only the type name: the text of an unexpected error may carry Jira-supplied data.
            return _result(f"OUTCOME_UNKNOWN: {type(exc).__name__}", error=True)


def _json_dict(value: dict[str, Any]) -> dict[str, JSON]:
    return value


CREDENTIAL_KEYS = ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN")


def read_credentials_file(path: Path) -> dict[str, str]:
    """Read `KEY=VALUE` lines (blank lines and `#` comments allowed) from a private file.

    Raises:
        ConfigError: The file is missing, readable by group or others, or has a malformed
            line. Messages never include the file's contents.
    """
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"credentials file {path.name} cannot be read: {exc.strerror}") from None
    if mode & 0o077:
        raise ConfigError(
            f"credentials file {path.name} has mode {mode:04o}; it must be 0600 "
            "(not readable by group or others)"
        )
    values: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        if not sep or not name.strip():
            raise ConfigError(f"credentials file {path.name} line {number} is not KEY=VALUE")
        values[name.strip()] = value.strip()
    return values


def _gateway(
    cfg: LockkeeperConfig, mock_fixture: Path | None, credentials: dict[str, str]
) -> JiraGateway:
    if mock_fixture is not None:
        mock = MockJira(lambda: time.time_ns() // 1_000_000, site_url=cfg.site_url)
        mock.load(load_fixture(mock_fixture))
        http = httpx.Client(
            base_url=mock.site_url, transport=mock.transport(), follow_redirects=False
        )
        client = JiraClient(mock.site_url, "mock@example.com", "mock", http=http)
        write_client = JiraClient(
            mock.site_url, "mock@example.com", "mock", http=http, read_retries=0
        )
        return JiraGateway(client, cfg, write_client=write_client)
    found = {k: credentials.get(k) or os.environ.get(k) for k in CREDENTIAL_KEYS}
    missing = [k for k, v in found.items() if not v]
    if missing:
        raise ConfigError(f"{', '.join(missing)} not set in the credentials file or environment")
    base_url, email, token = (found[k] or "" for k in CREDENTIAL_KEYS)
    return JiraGateway(
        JiraClient(base_url, email, token),
        cfg,
        write_client=make_write_client(base_url, email, token),
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lockkeeper-mcp-server", description=__doc__)
    parser.add_argument("--config", type=Path, default=None, help="team config (TOML)")
    parser.add_argument(
        "--allow-writes",
        action="store_true",
        help="also serve the write tools (the default serves only the read tools)",
    )
    parser.add_argument(
        "--credentials-file",
        type=Path,
        default=None,
        help="KEY=VALUE lines with the JIRA_* settings; must be mode 0600",
    )
    parser.add_argument("--mock-fixture", type=Path, default=None, help="serve a mock Jira")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the stdio server until its client disconnects. Returns the exit code."""
    ns = _parser().parse_args(argv)
    # httpx logs every request line at INFO, which floods stderr with Jira URLs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config_path: Path | None = ns.config
    if config_path is None and os.environ.get("LOCKKEEPER_CONFIG"):
        config_path = Path(os.environ["LOCKKEEPER_CONFIG"])
    if config_path is None:
        sys.stderr.write("lockkeeper-mcp-server: --config or LOCKKEEPER_CONFIG is required\n")
        return 2
    try:
        cfg = load_config(config_path)
        credentials = read_credentials_file(ns.credentials_file) if ns.credentials_file else {}
        gw = _gateway(cfg, ns.mock_fixture, credentials)
    except (ConfigError, OSError) as exc:
        sys.stderr.write(f"lockkeeper-mcp-server: {exc}\n")
        return 2
    kb_dir = (config_path.parent / cfg.kb_dir).resolve()
    kb = KnowledgeBase.load_if_present(kb_dir)
    LockkeeperServer(gw, kb, read_only=not ns.allow_writes).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
