"""The worker side of the Jira MCP server: a tool source whose behaviour matches in-process.

The model sees exactly the tool definitions `build_registry` would produce. Only the
implementations change: reads call the server, and writes run their target check, version read
and reconciliation locally while `execute` goes over MCP with the idempotency key.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager

from sluice.core.model import JSON, Action, Level
from sluice.tools import (
    ActionRefused,
    OutcomeUnknown,
    ReconcileResult,
    TargetChanged,
    ToolCallFailed,
    ToolDef,
    ToolRegistry,
    tool_def,
)
from sluice.tools.mcp import MCPToolSource, WriteBinding

from lockkeeper.config import LockkeeperConfig
from lockkeeper.jira.gateway import JiraGateway
from lockkeeper.kb import KnowledgeBase
from lockkeeper.tools.reads import read_tools
from lockkeeper.tools.writes import WRITE_SPECS, WriteSpec, make_adapter

# Below the kernel's execute_timeout_ms of 20 s (the write path's own budget is inside that).
CALL_TIMEOUT_S = 19.0
KEY_ARG = "idempotency_key"
REFUSED = "REFUSED:"
STALE = "STALE:"
READ_TOOLS = ("search_issues", "get_issue", "search_kb")


def _levels() -> dict[str, Level]:
    levels = {name: Level.READ for name in READ_TOOLS}
    levels.update({spec.name: Level.WRITE for spec in WRITE_SPECS})
    return levels


def _binding(gw: JiraGateway, spec: WriteSpec) -> WriteBinding:
    def target(args: dict[str, JSON]) -> str | None:
        spec.check(gw, args)
        return spec.target(args)

    return WriteBinding(
        target=target,
        read_version=lambda ref: spec.read_version(gw, ref),
        execute_key_arg=KEY_ARG,
        reconcile=lambda action, key, since_ms: spec.reconcile(gw, action, key, since_ms),
    )


def mcp_tool_source(
    cfg: LockkeeperConfig, gw: JiraGateway, *, command: str, args: Sequence[str]
) -> MCPToolSource:
    """Build the tool source for a lockkeeper MCP server process (not yet entered).

    `cfg` is kept for symmetry with the server's own configuration; the levels and the write
    bindings are fixed by `WRITE_SPECS`.
    """
    del cfg
    return MCPToolSource(
        command,
        args,
        _levels(),
        {spec.name: _binding(gw, spec) for spec in WRITE_SPECS},
        call_timeout_s=CALL_TIMEOUT_S,
    )


class _McpWrite:
    """A write adapter whose `execute` runs on the MCP server."""

    def __init__(self, source: MCPToolSource, gw: JiraGateway, spec: WriteSpec) -> None:
        self._source = source
        self._gw = gw
        self._spec = spec

    def target(self, args: dict[str, JSON]) -> str | None:
        self._spec.check(self._gw, args)
        return self._spec.target(args)

    def read_version(self, target_ref: str) -> str | None:
        return self._spec.read_version(self._gw, target_ref)

    def execute(self, action: Action, key: str) -> str:
        args: dict[str, JSON] = {
            **action.args,
            KEY_ARG: key,
            "target_ref": action.target_ref,
            "expected_version": action.target_version,
        }
        try:
            return self._source.call(self._spec.name, args)
        except ToolCallFailed as exc:
            text = exc.message
            if text.startswith(REFUSED):
                raise ActionRefused(text.removeprefix(REFUSED).strip()) from exc
            if text.startswith(STALE):
                raise TargetChanged(text.removeprefix(STALE).strip() or None) from exc
            raise OutcomeUnknown(f"{self._spec.name} on the MCP server: {text}") from exc
        except Exception as exc:
            raise OutcomeUnknown(f"MCP call to {self._spec.name} did not complete: {exc}") from exc

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        return self._spec.reconcile(self._gw, action, key, since_dispatch_ms)


def _local_defs(gw: JiraGateway, kb: KnowledgeBase | None) -> list[ToolDef]:
    defs = [tool_def(t) for t in read_tools(gw, kb)]
    defs.extend(tool_def(make_adapter(gw, spec)) for spec in WRITE_SPECS)
    return defs


@contextmanager
def _open_registry(
    cfg: LockkeeperConfig,
    gw: JiraGateway,
    *,
    command: str,
    args: Sequence[str],
    kb: KnowledgeBase | None,
) -> Iterator[ToolRegistry]:
    local = _local_defs(gw, kb)
    specs = {spec.name: spec for spec in WRITE_SPECS}
    with mcp_tool_source(cfg, gw, command=command, args=args) as source:
        served = {d.name for d in source.tool_defs()}
        expected = {d.name for d in local}
        if served != expected:
            raise ValueError(
                f"the MCP server offers {sorted(served)}, expected {sorted(expected)}: "
                f"missing {sorted(expected - served)}, unexpected {sorted(served - expected)}"
            )
        registry = ToolRegistry()
        for d in local:
            if d.level is Level.WRITE:
                impl: object = _McpWrite(source, gw, specs[d.name])
            else:
                impl = _reader(source, d.name)
            registry.register(dataclasses.replace(d, impl=impl))
        yield registry


def _reader(source: MCPToolSource, name: str) -> object:
    return lambda args: source.call(name, args)


def mcp_registry(
    cfg: LockkeeperConfig,
    gw: JiraGateway,
    *,
    command: str,
    args: Sequence[str],
    kb: KnowledgeBase | None = None,
) -> AbstractContextManager[ToolRegistry]:
    """Run the MCP server and register tools that behave like `build_registry(gw, kb)`.

    Names, descriptions, input schemas and validation are the in-process ones, so the model
    sees identical tools. Reads go to the server; writes bind, version-check and reconcile
    locally and execute on the server. The server is stopped when the context exits.

    `args` must start the server with `--allow-writes`; a server without it serves only the
    read tools and the check below refuses it.

    Raises:
        ValueError: On entry, if the server's tool names differ from the in-process set.
    """
    return _open_registry(cfg, gw, command=command, args=args, kb=kb)
