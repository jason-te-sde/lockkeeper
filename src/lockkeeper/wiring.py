"""Builds a running lockkeeper service from configuration and the environment."""

from __future__ import annotations

import contextlib
import json
import os
import random
import re
import signal
import socket
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import psycopg
import uvicorn
from sluice.approvals.records import ApprovalRegistry, MemoryApprovals
from sluice.core.config import KernelConfig
from sluice.models.base import ModelAdapter, ModelReply
from sluice.store.base import EventStore
from sluice.store.memory import MemoryStore
from sluice.store.postgres import PostgresApprovals, PostgresStore, migrate
from sluice.worker.ports import Clock, Hook, SystemClock
from sluice.worker.pump import Worker

from lockkeeper.agent.models import build_model
from lockkeeper.config import ConfigError, LockkeeperConfig, load_config
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.gateway import JiraGateway, make_write_client
from lockkeeper.kb import KnowledgeBase
from lockkeeper.mcp_server import CREDENTIAL_KEYS, read_credentials_file
from lockkeeper.meta import MemoryMeta, MetaStore, PostgresMeta, migrate_meta
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.fixtures import load_fixture
from lockkeeper.mockjira.http import asgi_app
from lockkeeper.qrunner import QueueRunner
from lockkeeper.runner import Runner
from lockkeeper.runqueue import PostgresRunQueue, migrate_queue
from lockkeeper.service import Lockkeeper
from lockkeeper.tools.mcp_binding import mcp_registry

MOCK_PORT = 8710
EXECUTE_TIMEOUT_MS = 20_000
DEFAULT_ENV_FILE = "~/.config/lockkeeper-jira.env"
PLACEHOLDER = {"JIRA_EMAIL": "mock@example.com", "JIRA_API_TOKEN": "mock-token"}
TEST_KILL_POINT = "after_dispatch"
KILL_POINTS = ("after_dispatch", "after_execute")


@dataclass
class Built:
    """A wired service and its runner, with what must be released when it stops."""

    cfg: LockkeeperConfig
    service: Lockkeeper
    runner: Runner | QueueRunner
    persistent: bool
    _stack: contextlib.ExitStack

    def close(self) -> None:
        """Stop the runner, then the mock Jira and delete temporary files."""
        try:
            self.runner.stop()
        finally:
            self._stack.close()


def migrate_all(dsn: str) -> None:
    """Create or update every table, one process at a time.

    Several processes start together in a cluster; an advisory lock held on its own connection
    makes them take turns, and each migration is idempotent once the previous one finished.
    """
    with psycopg.connect(dsn, autocommit=True) as lock:
        lock.execute("SELECT pg_advisory_lock(hashtext('lockkeeper-migrate'))")
        try:
            migrate(dsn)
            migrate_meta(dsn)
            migrate_queue(dsn)
        finally:
            lock.execute("SELECT pg_advisory_unlock(hashtext('lockkeeper-migrate'))")


def default_worker_id() -> str:
    """The id this process stamps on its task leases: `LOCKKEEPER_WORKER_ID` or the host name."""
    return os.environ.get("LOCKKEEPER_WORKER_ID") or socket.gethostname()


def _hex_secret(name: str, purpose: str) -> bytes:
    raw = os.environ.get(name)
    if not raw:
        raise ConfigError(f"{name} is not set; it holds {purpose}")
    try:
        key = bytes.fromhex(raw)
    except ValueError:
        raise ConfigError(f"{name} must be hex") from None
    if len(raw) < 32:
        raise ConfigError(f"{name} has {len(raw)} hex characters; need at least 32")
    return key


def binding_key() -> bytes:
    """Read the approval binding key from `LOCKKEEPER_BINDING_KEY`.

    Raises:
        ConfigError: The variable is unset, not hex, or shorter than 32 hex characters.
    """
    return _hex_secret("LOCKKEEPER_BINDING_KEY", "the approval binding key")


def session_secret() -> bytes:
    """Read the session-cookie signing key from `LOCKKEEPER_SESSION_SECRET`.

    Raises:
        ConfigError: The variable is unset, not hex, or shorter than 32 hex characters.
    """
    return _hex_secret("LOCKKEEPER_SESSION_SECRET", "the session cookie signing key")


class _KillBudget:
    """A pod's crash-test kill count, kept in a file that outlives the container.

    The file sits in an emptyDir, so a restarted container does not start from zero.
    """

    def __init__(self, path: Path, maximum: int) -> None:
        self.path = path
        self.maximum = maximum

    def spend(self) -> bool:
        """Count one kill and say whether it may happen; call under a lock.

        The count is durable before this returns True, so a SIGKILL right after cannot lose it.
        """
        try:
            count = int(self.path.read_text(encoding="utf-8").strip())
        except FileNotFoundError:
            count = 0
        except (OSError, ValueError) as exc:
            return self._refuse(f"cannot read {self.path}: {exc!r}")
        if count < 0:
            return self._refuse(f"{self.path} holds a negative count")
        if count >= self.maximum:
            return False
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as handle:
                handle.write(f"{count + 1}\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        except OSError as exc:
            return self._refuse(f"cannot write {self.path}: {exc!r}")
        return True

    @staticmethod
    def _refuse(why: str) -> bool:
        # No kill without a durable count: an uncounted crash loop has no cap.
        sys.stderr.write(f"lockkeeper: test kill budget: {why}; not killing\n")
        sys.stderr.flush()
        return False


def _kill_budget_from_env() -> _KillBudget | None:
    raw_max = os.environ.get("LOCKKEEPER_TEST_KILL_MAX")
    state = os.environ.get("LOCKKEEPER_TEST_KILL_STATE")
    if raw_max is None:
        return None
    try:
        maximum = int(raw_max)
    except ValueError:
        raise ConfigError("LOCKKEEPER_TEST_KILL_MAX must be an integer") from None
    if maximum < 1:
        raise ConfigError("LOCKKEEPER_TEST_KILL_MAX must be at least 1")
    if not state:
        raise ConfigError("LOCKKEEPER_TEST_KILL_MAX needs LOCKKEEPER_TEST_KILL_STATE")
    path = Path(state)
    if not path.parent.is_dir():
        raise ConfigError(f"the directory of LOCKKEEPER_TEST_KILL_STATE is missing: {path.parent}")
    return _KillBudget(path, maximum)


def _kill_hook_from_env() -> Hook | None:
    raw_p = os.environ.get("LOCKKEEPER_TEST_KILL_P")
    if raw_p is None:
        for name in ("LOCKKEEPER_TEST_KILL_MAX", "LOCKKEEPER_TEST_KILL_STATE"):
            if name in os.environ:
                raise ConfigError(f"{name} is set but LOCKKEEPER_TEST_KILL_P is not")
        return None
    try:
        p = float(raw_p)
    except ValueError:
        raise ConfigError("LOCKKEEPER_TEST_KILL_P must be a number") from None
    if not 0 < p <= 1:
        raise ConfigError("LOCKKEEPER_TEST_KILL_P must be in (0, 1]")
    points = {
        part.strip()
        for part in os.environ.get("LOCKKEEPER_TEST_KILL_POINTS", ",".join(KILL_POINTS)).split(",")
    }
    unknown = points - set(KILL_POINTS)
    if unknown:
        raise ConfigError(
            f"LOCKKEEPER_TEST_KILL_POINTS has unknown points: {', '.join(sorted(unknown))}"
        )
    raw_seed = os.environ.get("LOCKKEEPER_TEST_KILL_SEED")
    try:
        seed = int(raw_seed) if raw_seed else int.from_bytes(os.urandom(8), "big")
    except ValueError:
        raise ConfigError("LOCKKEEPER_TEST_KILL_SEED must be an integer") from None
    rng = random.Random(seed)
    lock = threading.Lock()
    budget = _kill_budget_from_env()

    def kill(point: str, worker: Worker) -> None:
        del worker
        if point not in points:
            return
        with lock:
            hit = rng.random() < p
            if hit and budget is not None:
                hit = budget.spend()
        if hit:
            sys.stderr.write(f"lockkeeper: test kill at {point}\n")
            sys.stderr.flush()
            os.kill(os.getpid(), signal.SIGKILL)

    return kill


def hook_from_env() -> Hook | None:
    """Return the crash-test hook, only when `LOCKKEEPER_TEST_HOOKS=1` asks for it.

    With `LOCKKEEPER_TEST_KILL_AT=after_dispatch` the process kills itself with SIGKILL right
    after an action is dispatched, which is how the restart test simulates a crash mid-write.
    Otherwise `LOCKKEEPER_TEST_KILL_P` (a probability in (0, 1]) kills the process with that
    probability at each point in `LOCKKEEPER_TEST_KILL_POINTS` (comma list of `after_dispatch`
    and `after_execute`, default both); `LOCKKEEPER_TEST_KILL_SEED` makes the draws repeatable.
    `LOCKKEEPER_TEST_KILL_MAX` (an integer >= 1) caps the kills per pod: each one is counted in
    the file `LOCKKEEPER_TEST_KILL_STATE` before the process dies, and once the count reaches the
    cap the hook stops killing. Without MAX the hook kills without limit.

    Raises:
        ConfigError: The probability, a point, the seed or the kill cap is invalid, or the cap
            has no state file.
    """
    if os.environ.get("LOCKKEEPER_TEST_HOOKS") != "1":
        return None
    if os.environ.get("LOCKKEEPER_TEST_KILL_AT") != TEST_KILL_POINT:
        return _kill_hook_from_env()

    def kill(point: str, worker: Worker) -> None:
        del worker
        if point == TEST_KILL_POINT:
            os.kill(os.getpid(), signal.SIGKILL)

    return kill


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def _credentials(stack: contextlib.ExitStack) -> tuple[dict[str, str], Path]:
    """Resolve the Jira settings and the credentials file the MCP server can be given.

    The file named by `LOCKKEEPER_JIRA_ENV_FILE` (default `~/.config/lockkeeper-jira.env`)
    comes first, the process environment fills any gap. When the file does not hold all three
    settings, a private temporary file with the merged values is made for the MCP server,
    whose own environment is deliberately minimal.
    """
    named = os.environ.get("LOCKKEEPER_JIRA_ENV_FILE")
    path = Path(named).expanduser() if named else Path(DEFAULT_ENV_FILE).expanduser()
    from_file = read_credentials_file(path) if named or path.exists() else {}
    found = {k: from_file.get(k) or os.environ.get(k) or "" for k in CREDENTIAL_KEYS}
    missing = [k for k, v in found.items() if not v]
    if missing:
        raise ConfigError(f"{', '.join(missing)} not set in the credentials file or environment")
    if all(from_file.get(k) for k in CREDENTIAL_KEYS):
        return found, path
    workdir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="lockkeeper-")))
    merged = workdir / "jira.env"
    _write_private(merged, "".join(f"{k}={v}\n" for k, v in found.items()))
    return found, merged


def _start_mock(stack: contextlib.ExitStack, fixture: Path, port: int, url: str) -> None:
    mock = MockJira(lambda: time.time_ns() // 1_000_000, site_url=url)
    mock.load(load_fixture(fixture))
    server = uvicorn.Server(
        uvicorn.Config(asgi_app(mock), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, name="lockkeeper-mock-jira", daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise ConfigError(f"the mock Jira could not listen on 127.0.0.1:{port}")
        time.sleep(0.01)

    def stop() -> None:
        server.should_exit = True
        thread.join(timeout=10)

    stack.callback(stop)


def _config_copy(workdir: Path, original: Path, site_url: str) -> Path:
    """Copy the config with `site_url` replaced and `kb_dir` made absolute."""
    cfg = load_config(original)
    kb_dir = (original.parent / cfg.kb_dir).resolve()
    text = re.sub(r"(?m)^(site_url|kb_dir)\s*=.*\n?", "", original.read_text(encoding="utf-8"))
    header = f"site_url = {json.dumps(site_url)}\nkb_dir = {json.dumps(str(kb_dir))}\n"
    copy = workdir / "lockkeeper.toml"
    copy.write_text(header + text, encoding="utf-8")
    return copy


def build_service(
    cfg_path: Path,
    *,
    dsn: str | None,
    mock_fixture: Path | None = None,
    mock_port: int = MOCK_PORT,
    scripted: Sequence[ModelReply] | None = None,
    model: ModelAdapter | None = None,
    hook: Hook | None = None,
    threads: int = 2,
    role: Literal["all", "api", "worker"] = "all",
    worker_id: str = "lockkeeper",
    claim_hold_s: float | None = None,
) -> Built:
    """Build the service and its (not yet started) runner the way `serve` runs them.

    Stores are Postgres when `dsn` is given and in memory otherwise. With `mock_fixture` a mock
    Jira is served over HTTP on `mock_port`, the effective `site_url` is that mock, and the
    MCP server is pointed at it through private temporary files.

    `role` picks the shape: `all` runs tasks in this process with the in-memory runner; `api`
    only marks new work on the shared Postgres queue (its `runner` is never started); `worker`
    runs a queue runner with `threads` threads, each claim held for `claim_hold_s` seconds
    (default: twice the task lease). The last two need `dsn` and no `mock_fixture`.

    Raises:
        ConfigError: The binding key, the configuration or the Jira settings are missing or
            invalid.
    """
    key = binding_key()
    if role != "all" and dsn is None:
        raise ConfigError(f"--role {role} needs LOCKKEEPER_DSN")
    if role != "all" and mock_fixture is not None:
        raise ConfigError(f"--role {role} cannot be combined with --mock-fixture")
    stack = contextlib.ExitStack()
    try:
        workdir: Path | None = None
        if mock_fixture is not None:
            workdir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="lockkeeper-")))
            url = f"http://127.0.0.1:{mock_port}"
            cfg_path = _config_copy(workdir, cfg_path, url)
            creds = workdir / "jira.env"
            _write_private(
                creds,
                f"JIRA_BASE_URL={url}\n" + "".join(f"{k}={v}\n" for k, v in PLACEHOLDER.items()),
            )
            credentials = read_credentials_file(creds)
            _start_mock(stack, mock_fixture, mock_port, url)
        else:
            credentials, creds = _credentials(stack)
        cfg = load_config(cfg_path)
        base_url, email, token = (credentials[k] for k in CREDENTIAL_KEYS)
        gateway = JiraGateway(
            JiraClient(base_url, email, token),
            cfg,
            write_client=make_write_client(base_url, email, token),
        )
        kb_dir = (cfg_path.parent / cfg.kb_dir).resolve()
        kb = KnowledgeBase.load_if_present(kb_dir)
        store: EventStore
        approvals: ApprovalRegistry
        meta: MetaStore
        if dsn is None:
            store, approvals, meta = MemoryStore(), MemoryApprovals(), MemoryMeta()
        else:
            if role == "all":
                migrate(dsn)
                migrate_meta(dsn)
            else:
                migrate_all(dsn)
            store, approvals, meta = PostgresStore(dsn), PostgresApprovals(dsn), PostgresMeta(dsn)
        clock: Clock = SystemClock()
        server_args = [
            "-m",
            "lockkeeper.mcp_server",
            "--config",
            str(cfg_path),
            "--credentials-file",
            str(creds),
            "--allow-writes",
        ]
        runners: list[Runner] = []
        queue = PostgresRunQueue(dsn) if dsn is not None and role != "all" else None

        def announce(task_id: str) -> None:
            if queue is not None:
                if role == "api":
                    queue.mark(task_id, clock.now_ms())
                return
            for runner in runners:
                runner.enqueue(task_id)

        service = Lockkeeper(
            cfg=cfg,
            kernel=KernelConfig(binding_key=key, execute_timeout_ms=EXECUTE_TIMEOUT_MS),
            store=store,
            approvals=approvals,
            meta=meta,
            gateway=gateway,
            kb=kb,
            model=model or build_model(cfg, scripted=scripted),
            clock=clock,
            tools=lambda: mcp_registry(
                cfg, gateway, command=sys.executable, args=server_args, kb=kb
            ),
            on_runnable=announce,
            hook=hook,
            worker_id=worker_id,
        )
        runner: Runner | QueueRunner
        if queue is not None:
            hold = {} if claim_hold_s is None else {"hold_ms": int(claim_hold_s * 1000)}
            runner = QueueRunner(service, store, queue, clock, threads=threads, **hold)
        else:
            runner = Runner(service, store, clock, threads=threads)
            runners.append(runner)
        return Built(cfg, service, runner, dsn is not None, stack)
    except BaseException:
        stack.close()
        raise
