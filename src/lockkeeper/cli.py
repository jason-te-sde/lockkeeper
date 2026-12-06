"""The `lockkeeper` command line."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
from collections.abc import Sequence
from importlib import util
from pathlib import Path
from types import FrameType
from typing import Any

import uvicorn
from sluice.models.base import ModelAdapter
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from lockkeeper import mcp_server
from lockkeeper.agent.models import DemoModel
from lockkeeper.config import ConfigError
from lockkeeper.wiring import MOCK_PORT, Built, binding_key, build_service, hook_from_env

DEFAULT_PORT = 8700
NO_PERSISTENCE = "warning: LOCKKEEPER_DSN is not set; tasks and approvals live in memory only"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lockkeeper", description="A Jira work agent.")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run the API and the task runner")
    serve.add_argument("--config", type=Path, default=None, help="team config (TOML)")
    serve.add_argument(
        "--mock-fixture",
        type=Path,
        default=None,
        help=f"serve a mock Jira from this fixture on port {MOCK_PORT} instead of using Jira",
    )
    serve.add_argument(
        "--mock-port", type=int, default=MOCK_PORT, help="port for --mock-fixture's mock Jira"
    )
    serve.add_argument(
        "--scripted-demo", action="store_true", help="answer every request with a canned script"
    )
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    sub.add_parser("mcp-server", help="run the stdio Jira MCP server (see its own --help)")
    sub.add_parser("eval", help="run the evaluation")
    return parser


def _placeholder_app() -> Starlette:
    async def not_found(_request: Any) -> PlainTextResponse:
        return PlainTextResponse("not found", status_code=404)

    return Starlette(routes=[Route("/{path:path}", not_found)])


def create_http_app(built: Built) -> Any:
    """Return the ASGI app: the API when `lockkeeper.api.app` exists, else a 404 placeholder."""
    try:
        found = util.find_spec("lockkeeper.api.app")
    except ModuleNotFoundError:
        found = None
    if found is None:
        return _placeholder_app()
    module = __import__("lockkeeper.api.app", fromlist=["create_app"])
    return module.create_app(built.service, built.cfg)


def _serve(ns: argparse.Namespace) -> int:
    config: Path | None = ns.config
    if config is None and os.environ.get("LOCKKEEPER_CONFIG"):
        config = Path(os.environ["LOCKKEEPER_CONFIG"])
    if config is None:
        sys.stderr.write("lockkeeper: --config or LOCKKEEPER_CONFIG is required\n")
        return 2
    dsn = os.environ.get("LOCKKEEPER_DSN") or None
    model: ModelAdapter | None = DemoModel() if ns.scripted_demo else None
    try:
        binding_key()
        built = build_service(
            config,
            dsn=dsn,
            mock_fixture=ns.mock_fixture,
            mock_port=ns.mock_port,
            model=model,
            hook=hook_from_env(),
        )
    except ConfigError as exc:
        sys.stderr.write(f"lockkeeper: {exc}\n")
        return 2
    if dsn is None:
        sys.stderr.write(NO_PERSISTENCE + "\n")
    try:
        server = uvicorn.Server(
            uvicorn.Config(create_http_app(built), host=ns.host, port=ns.port, log_level="warning")
        )
        thread = threading.Thread(target=server.run, name="lockkeeper-api", daemon=True)

        def stop(_signum: int, _frame: FrameType | None) -> None:
            server.should_exit = True

        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
        built.runner.start()
        built.runner.recover()
        thread.start()
        sys.stdout.write(f"lockkeeper listening on http://{ns.host}:{ns.port}\n")
        sys.stdout.flush()
        while thread.is_alive():
            thread.join(0.2)
    finally:
        built.close()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line. Returns the exit code."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "mcp-server":
        return mcp_server.main(args[1:])
    ns = _parser().parse_args(args)
    if ns.command == "serve":
        return _serve(ns)
    sys.stderr.write(f"lockkeeper: {ns.command} is not available yet\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
