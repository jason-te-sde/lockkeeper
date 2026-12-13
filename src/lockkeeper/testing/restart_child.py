"""A process for the restart test: it builds the same service as `serve` and drives one task.

`first` submits a task, approves it and keeps running until the test hook kills the process
mid-write. `second` is the restart: it recovers the task and waits for it to finish. Both use
Postgres from `LOCKKEEPER_DSN` and a scripted model, so no model key and no API are needed.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from sluice.core.model import Decision, ToolCall
from sluice.models.base import ModelReply
from sluice.worker.ports import Hook
from sluice.worker.pump import Worker

from lockkeeper.config import ConfigError
from lockkeeper.runner import Runner
from lockkeeper.wiring import binding_key, build_service, hook_from_env

WAIT_S = 120.0
FINAL = "Created the task."
SUMMARY = "Restart test task"


def _first_script() -> list[ModelReply]:
    call = ToolCall(
        "w1", "create_issue", {"project": "WEB", "issue_type": "Task", "summary": SUMMARY}
    )
    return [ModelReply("", (call,), 10, 5), ModelReply(FINAL, (), 10, 5)]


def _wait(check: Callable[[], bool], timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


def _report_children() -> None:
    """Print the command line of each child process, so the test knows the MCP server ran."""
    pids = subprocess.run(
        ["pgrep", "-P", str(os.getpid())], capture_output=True, text=True, check=False
    ).stdout.split()
    for pid in pids:
        line = subprocess.run(
            ["ps", "-o", "pid=,command=", "-p", pid], capture_output=True, text=True, check=False
        ).stdout.strip()
        if line:
            sys.stdout.write(f"child={line}\n")
    sys.stdout.flush()


def _reporting(base: Hook | None) -> Hook | None:
    """Wrap the kill hook so the children are listed just before the process dies."""
    if base is None:
        return None

    def hook(point: str, worker: Worker) -> None:
        if point == "after_dispatch":
            _report_children()
        base(point, worker)

    return hook


def _first(config: Path, dsn: str) -> int:
    built = build_service(
        config, dsn=dsn, scripted=_first_script(), hook=_reporting(hook_from_env())
    )
    try:
        built.runner.start()
        service = built.service
        task_id = service.submit("dana", "Create a task")
        sys.stdout.write(f"task_id={task_id}\n")
        sys.stdout.flush()
        if not _wait(lambda: service.view(task_id, "dana").lifecycle == "awaiting_approval", 60):
            return 1
        plan_hash = service.view(task_id, "dana").plan_hash or ""
        service.decide(task_id, "dana", plan_hash, Decision.APPROVE)
        _wait(lambda: False, WAIT_S)
        return 3
    finally:
        built.close()


def _second(config: Path, dsn: str, task_id: str) -> int:
    reply = ModelReply(FINAL, (), 10, 5)
    built = build_service(config, dsn=dsn, scripted=[reply])
    try:
        runner = built.runner
        assert isinstance(runner, Runner)
        runner.start()
        recovered = runner.recover()
        sys.stdout.write(f"recovered={recovered}\n")
        sys.stdout.flush()
        service = built.service
        done = _wait(lambda: service.view(task_id, "dana").lifecycle == "notified", WAIT_S)
        sys.stdout.write(f"lifecycle={service.view(task_id, 'dana').lifecycle}\n")
        return 0 if done else 1
    finally:
        built.close()


def main(argv: list[str] | None = None) -> int:
    """Run `first` or `second`. Returns the exit code."""
    parser = argparse.ArgumentParser(prog="restart_child")
    parser.add_argument("phase", choices=["first", "second"])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--task-id", default="")
    ns = parser.parse_args(argv)
    dsn = os.environ.get("LOCKKEEPER_DSN")
    if not dsn:
        sys.stderr.write("restart_child: LOCKKEEPER_DSN is not set\n")
        return 2
    try:
        binding_key()
        if ns.phase == "first":
            return _first(ns.config, dsn)
        return _second(ns.config, dsn, ns.task_id)
    except ConfigError as exc:
        sys.stderr.write(f"restart_child: {exc}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main())
