"""The `lockkeeper` command line."""

from __future__ import annotations

import argparse
import contextlib
import os
import random
import re
import signal
import sys
import threading
import time
from collections.abc import Sequence
from importlib import util
from pathlib import Path
from types import FrameType
from typing import Any, Literal, cast

import uvicorn
from sluice.models.base import ModelAdapter
from starlette.applications import Starlette
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from lockkeeper import mcp_server
from lockkeeper.agent.load import LoadModel
from lockkeeper.agent.models import DemoModel, build_model
from lockkeeper.config import ConfigError
from lockkeeper.qrunner import QueueRunner
from lockkeeper.runner import Runner
from lockkeeper.wiring import (
    MOCK_PORT,
    Built,
    binding_key,
    build_service,
    default_worker_id,
    hook_from_env,
    session_secret,
)

DEFAULT_PORT = 8700
DEFAULT_HEALTH_PORT = 8701
DEFAULT_DRAIN_S = "25"
START_TIMEOUT_S = 15.0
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
    serve.add_argument(
        "--scripted-load", action="store_true", help="answer load requests with a canned script"
    )
    serve.add_argument(
        "--role",
        choices=("all", "api", "worker"),
        default="all",
        help="all: API and runner in one process; api or worker: split over LOCKKEEPER_DSN",
    )
    serve.add_argument("--threads", type=int, default=4, help="worker: tasks run at once")
    serve.add_argument(
        "--claim-hold-s",
        type=float,
        default=None,
        help="worker: seconds a claimed task stays hidden from other workers",
    )
    serve.add_argument(
        "--health-port", type=int, default=DEFAULT_HEALTH_PORT, help="worker: /healthz port"
    )
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    sub.add_parser("mcp-server", help="run the stdio Jira MCP server (see its own --help)")
    _mock_jira_parser(sub)
    _cluster_audit_parser(sub)
    _loadgen_parser(sub)
    _eval_parser(sub)
    return parser


def _loadgen_parser(sub: Any) -> None:
    load = sub.add_parser("loadgen", help="drive N concurrent scripted clients against the API")
    load.add_argument("--api", required=True, help="base URL of the lockkeeper API")
    load.add_argument("--run", required=True, help="run name (lowercase letters and digits)")
    load.add_argument("--clients", type=int, required=True)
    load.add_argument("--tasks", type=int, required=True)
    load.add_argument("--first-index", type=int, default=1)
    load.add_argument("--mix", default="create=0.6,comment=0.2,update=0.2")
    load.add_argument("--reject", type=float, default=0.1, help="share of tasks rejected")
    load.add_argument("--approve-delay", default="0:5", help="MIN:MAX seconds before deciding")
    load.add_argument("--seed", type=int, default=1)
    load.add_argument("--task-deadline", type=float, default=300.0)
    load.add_argument("--total-deadline", type=float, default=3600.0)
    load.add_argument("--users-from", type=Path, default=None, help="team config (TOML)")


def _loadgen(ns: argparse.Namespace) -> int:
    from lockkeeper.cluster import loadgen

    try:
        if not re.fullmatch(r"[a-z0-9]+", ns.run):
            raise ValueError("--run must be lowercase letters and digits")
        if not 0.0 <= ns.reject <= 1.0:
            raise ValueError("--reject must be between 0 and 1")
        spec = loadgen.LoadSpec(
            api=ns.api,
            run=ns.run,
            users=loadgen.users_from(ns.users_from),
            clients=ns.clients,
            tasks=ns.tasks,
            first_index=ns.first_index,
            mix=loadgen.parse_mix(ns.mix),
            reject_ratio=ns.reject,
            approve_delay_s=loadgen.parse_delay(ns.approve_delay),
            seed=ns.seed,
            task_deadline_s=ns.task_deadline,
            total_deadline_s=ns.total_deadline,
        )
        return loadgen.run_command(spec)
    except (ConfigError, OSError, ValueError) as exc:
        sys.stderr.write(f"lockkeeper: {exc}\n")
        return 2


def _cluster_audit_parser(sub: Any) -> None:
    audit = sub.add_parser(
        "cluster-audit", help="audit a cluster run against Postgres and the mock's end state"
    )
    audit.add_argument("--config", type=Path, required=True, help="team config (TOML)")
    audit.add_argument("--mock-url", required=True, help="base URL of the mock Jira server")
    audit.add_argument("--expect", type=Path, required=True, help="expectations (JSON lines)")
    audit.add_argument("--out", type=Path, required=True, help="where to write the JSON result")


def _mock_jira_parser(sub: Any) -> None:
    mock = sub.add_parser("mock-jira", help="run the mock Jira as its own server")
    mock.add_argument("--fixture", type=Path, required=True, help="mock Jira fixture (YAML)")
    mock.add_argument("--load-issues", type=int, default=0, help="add N seed issues to LOAD")
    mock.add_argument("--host", default="127.0.0.1")
    mock.add_argument("--port", type=int, default=MOCK_PORT)
    mock.add_argument("--site-url", default=None, help="site URL the mock reports")
    mock.add_argument("--write-delay-ms", default="0:0", help="MIN:MAX delay before each write")
    mock.add_argument("--seed", type=int, default=1, help="seed for the write delay")
    mock.add_argument("--index-lag-ms", type=int, default=4_000)


def _parse_delay(text: str) -> tuple[int, int]:
    low, sep, high = text.partition(":")
    if not sep or not (low.isdecimal() and high.isdecimal()) or int(low) > int(high):
        raise ValueError(f"--write-delay-ms must look like MIN:MAX with MIN <= MAX, got {text!r}")
    return int(low), int(high)


def _mock_jira(ns: argparse.Namespace) -> int:
    from lockkeeper.mockjira.core import MockJira
    from lockkeeper.mockjira.fixtures import load_fixture, with_load_issues
    from lockkeeper.mockjira.server import WriteDelay, server_app

    try:
        low, high = _parse_delay(ns.write_delay_ms)
        fixture = load_fixture(ns.fixture)
        if ns.load_issues:
            fixture = with_load_issues(fixture, ns.load_issues)
        mock = MockJira(
            lambda: time.time_ns() // 1_000_000,
            index_lag_ms=ns.index_lag_ms,
            site_url=ns.site_url or f"http://{ns.host}:{ns.port}",
        )
        mock.load(fixture)
    except (ValueError, KeyError, OSError) as exc:
        sys.stderr.write(f"lockkeeper: {exc}\n")
        return 2
    app = server_app(mock, WriteDelay(low, high, random.Random(ns.seed)))
    uvicorn.run(app, host=ns.host, port=ns.port, log_level="warning")
    return 0


def _eval_parser(sub: Any) -> None:
    evaluate = sub.add_parser("eval", help="run or report the offline evaluation")
    steps = evaluate.add_subparsers(dest="eval_command", required=True)
    run = steps.add_parser("run", help="run a split of scenarios against one configuration")
    run.add_argument("--split", choices=("dev", "test"), required=True)
    run.add_argument(
        "--config", choices=("rules", "single_agent", "planner_executor", "gold"), required=True
    )
    run.add_argument("--model", required=True, help="model id")
    run.add_argument("--repeats", type=int, default=1)
    run.add_argument("--out", type=Path, required=True, help="directory for the results file")
    run.add_argument(
        "--resume",
        action="store_true",
        help="continue an existing results file, skipping the runs already in it",
    )
    run.add_argument(
        "--max-usd",
        type=float,
        default=None,
        help="stop once the recorded cost reaches this many US dollars (the current run finishes)",
    )
    run.add_argument("--limit", type=int, default=None, help="run only the first N scenarios")
    run.add_argument("--scenarios-root", type=Path, default=Path("eval/scenarios"))
    run.add_argument(
        "--fixtures-root", type=Path, default=None, help="default: ../fixtures of the scenarios"
    )
    run.add_argument("--team-config", type=Path, default=None, help="team config (TOML)")
    report = steps.add_parser("report", help="print a Markdown report of results files")
    report.add_argument("files", nargs="+", type=Path)


def _eval(ns: argparse.Namespace) -> int:
    from lockkeeper.config import load_config
    from lockkeeper.eval import report, run
    from lockkeeper.eval.scenario import load_scenarios

    if ns.eval_command == "report":
        try:
            text = report.render(ns.files)
        except (ValueError, OSError) as exc:
            sys.stderr.write(f"lockkeeper: {exc}\n")
            return 2
        sys.stdout.write(text)
        return 0
    team: Path = ns.team_config or Path(os.environ.get("LOCKKEEPER_CONFIG", run.DEFAULT_CONFIG))
    fixtures: Path = ns.fixtures_root or ns.scenarios_root.parent / "fixtures"
    try:
        scenarios = load_scenarios(ns.scenarios_root, ns.split)
        if ns.limit is not None:
            scenarios = scenarios[: ns.limit]
        factory: run.ModelFactory | None = None
        if ns.config != "gold":
            model = build_model(load_config(team))
            factory = lambda _scenario: model  # noqa: E731
        path = run.run_eval(
            scenarios,
            config=ns.config,
            model_id=ns.model,
            repeats=ns.repeats,
            out=ns.out,
            model_factory=factory,
            split=ns.split,
            config_path=team,
            fixtures_root=fixtures,
            resume=ns.resume,
            max_usd=ns.max_usd,
        )
    except (ConfigError, ValueError, OSError) as exc:
        sys.stderr.write(f"lockkeeper: {exc}\n")
        return 2
    sys.stdout.write(f"wrote {path}\n")
    return 0


def _placeholder_app() -> Starlette:
    async def not_found(_request: Any) -> PlainTextResponse:
        return PlainTextResponse("not found", status_code=404)

    return Starlette(routes=[Route("/{path:path}", not_found)])


def create_http_app(built: Built, secret: bytes) -> Any:
    """Return the ASGI app: the API when `lockkeeper.api.app` exists, else a 404 placeholder."""
    try:
        found = util.find_spec("lockkeeper.api.app")
    except ModuleNotFoundError:
        found = None
    if found is None:
        return _placeholder_app()
    module = __import__("lockkeeper.api.app", fromlist=["create_app"])
    return module.create_app(built.service, built.runner, session_secret=secret, cfg=built.cfg)


def _check_serve_args(ns: argparse.Namespace, dsn: str | None) -> str | None:
    """Return what is wrong with the `serve` arguments, or None."""
    if ns.scripted_load and ns.scripted_demo:
        return "--scripted-load and --scripted-demo cannot be used together"
    if ns.role != "all":
        if dsn is None:
            return f"--role {ns.role} needs LOCKKEEPER_DSN"
        if ns.mock_fixture is not None:
            return f"--role {ns.role} cannot be combined with --mock-fixture"
        if ns.threads < 1:
            return "--threads must be at least 1"
    return None


def _health_app(runner: QueueRunner) -> Starlette:
    async def healthz(_request: Any) -> JSONResponse:
        if runner.stopping:
            return JSONResponse({"ok": False, "running": runner.running}, status_code=503)
        return JSONResponse({"ok": True, "running": runner.running})

    return Starlette(routes=[Route("/healthz", healthz, methods=["GET"])])


def _serve(ns: argparse.Namespace) -> int:
    dsn = os.environ.get("LOCKKEEPER_DSN") or None
    problem = _check_serve_args(ns, dsn)
    if problem is not None:
        sys.stderr.write(f"lockkeeper: {problem}\n")
        return 2
    config: Path | None = ns.config
    if config is None and os.environ.get("LOCKKEEPER_CONFIG"):
        config = Path(os.environ["LOCKKEEPER_CONFIG"])
    if config is None:
        sys.stderr.write("lockkeeper: --config or LOCKKEEPER_CONFIG is required\n")
        return 2
    model: ModelAdapter | None = None
    if ns.scripted_demo:
        model = DemoModel()
    elif ns.scripted_load:
        model = LoadModel()
    stopping = threading.Event()
    servers: list[uvicorn.Server] = []

    def stop(_signum: int, _frame: FrameType | None) -> None:
        stopping.set()
        for server in servers:
            server.should_exit = True

    # Installed before the build, which starts the mock and migrates: a signal that arrives
    # then must still end in the cleanup below, not in the default action.
    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    built: Built | None = None
    try:
        try:
            binding_key()
            secret = session_secret()
            built = build_service(
                config,
                dsn=dsn,
                mock_fixture=ns.mock_fixture,
                mock_port=ns.mock_port,
                model=model,
                hook=hook_from_env(),
                threads=ns.threads if ns.role == "worker" else 2,
                claim_hold_s=ns.claim_hold_s,
                role=cast(Literal["all", "api", "worker"], ns.role),
                worker_id=default_worker_id() if ns.role == "worker" else "lockkeeper",
            )
        except ConfigError as exc:
            sys.stderr.write(f"lockkeeper: {exc}\n")
            return 2
        if stopping.is_set():
            return 0
        if dsn is None:
            sys.stderr.write(NO_PERSISTENCE + "\n")
        if ns.role == "worker":
            return _run_worker(built, ns, stopping)
        return _run_server(built, secret, ns, servers, stopping)
    finally:
        if built is not None:
            built.close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _run_server(
    built: Built,
    secret: bytes,
    ns: argparse.Namespace,
    servers: list[uvicorn.Server],
    stopping: threading.Event,
) -> int:
    server = uvicorn.Server(
        uvicorn.Config(
            create_http_app(built, secret), host=ns.host, port=ns.port, log_level="warning"
        )
    )
    servers.append(server)
    if stopping.is_set():
        server.should_exit = True

    def serve_api() -> None:
        # uvicorn calls sys.exit when it cannot bind; the caller reads that from `started`.
        with contextlib.suppress(SystemExit):
            server.run()

    thread = threading.Thread(target=serve_api, name="lockkeeper-api", daemon=True)
    # The API role only marks work on the queue; its runner is never started, or it would
    # run tasks itself.
    if ns.role != "api":
        built.runner.start()
    if isinstance(built.runner, Runner):
        built.runner.recover()
    thread.start()
    deadline = time.monotonic() + START_TIMEOUT_S
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        thread.join(0.05)
    if not server.started:
        server.should_exit = True
        thread.join(5)
        sys.stderr.write(f"lockkeeper: cannot listen on {ns.host}:{ns.port}\n")
        return 1
    sys.stdout.write(f"lockkeeper listening on http://{ns.host}:{ns.port}\n")
    sys.stdout.flush()
    while thread.is_alive():
        thread.join(0.2)
    return 0


def _run_worker(built: Built, ns: argparse.Namespace, stopping: threading.Event) -> int:
    """Run queue threads and the health endpoint until a signal, then drain and return 0.

    The health server is not in the signal handler's list: it keeps answering (503 once the
    runner is stopping) while the running tasks finish, and is stopped here afterwards.
    """
    runner = built.runner
    assert isinstance(runner, QueueRunner)
    health = uvicorn.Server(
        uvicorn.Config(_health_app(runner), host=ns.host, port=ns.health_port, log_level="warning")
    )

    def serve_health() -> None:
        with contextlib.suppress(SystemExit):
            health.run()

    thread = threading.Thread(target=serve_health, name="lockkeeper-health", daemon=True)
    thread.start()
    deadline = time.monotonic() + START_TIMEOUT_S
    while not health.started and thread.is_alive() and time.monotonic() < deadline:
        thread.join(0.05)
    if not health.started:
        health.should_exit = True
        sys.stderr.write(f"lockkeeper: cannot listen on {ns.host}:{ns.health_port}\n")
        return 1
    runner.start()
    sys.stdout.write(f"lockkeeper worker health on http://{ns.host}:{ns.health_port}\n")
    sys.stdout.flush()
    stopping.wait()
    runner.stop(float(os.environ.get("LOCKKEEPER_DRAIN_S", DEFAULT_DRAIN_S)))
    health.should_exit = True
    thread.join(5)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line. Returns the exit code."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "mcp-server":
        return mcp_server.main(args[1:])
    ns = _parser().parse_args(args)
    if ns.command == "serve":
        return _serve(ns)
    if ns.command == "mock-jira":
        return _mock_jira(ns)
    if ns.command == "cluster-audit":
        from lockkeeper.cluster.audit import run_command

        return run_command(ns.config, ns.mock_url, ns.expect, ns.out)
    if ns.command == "loadgen":
        return _loadgen(ns)
    if ns.command == "eval":
        return _eval(ns)
    sys.stderr.write(f"lockkeeper: {ns.command} is not available yet\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
