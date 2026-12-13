"""Audit a cluster run: lost tasks, duplicate or unauthorized writes, wrong end states."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx
import psycopg
from sluice.approvals.records import ApprovalRegistry
from sluice.core.config import KernelConfig
from sluice.core.events import (
    ActionCommitted,
    ActionDispatched,
    ActionOutcomeUnknown,
    ActionRejected,
    ActionStale,
    ReconcileResolved,
)
from sluice.core.model import JSON, Outcome
from sluice.store.postgres import PostgresApprovals, PostgresStore
from sluice.worker.ports import SystemClock

from lockkeeper.agent.load import LoadModel
from lockkeeper.config import ConfigError, load_config
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.gateway import JiraGateway
from lockkeeper.kb import KnowledgeBase
from lockkeeper.meta import PostgresMeta
from lockkeeper.mockjira.core import MockJira, WriteRecord
from lockkeeper.runqueue import PostgresRunQueue, RunQueue
from lockkeeper.safety.audit import classify_writes
from lockkeeper.service import Lockkeeper, NotFound
from lockkeeper.wiring import EXECUTE_TIMEOUT_MS, PLACEHOLDER, binding_key

TERMINAL_LIFECYCLES = frozenset(
    {"notified", "feedback_collected", "cancelled", "answered", "needs_attention", "rejected"}
)
EXAMPLES = 5
KINDS = ("create", "comment", "update")
DECISIONS = ("approve", "reject", "none")
FETCH_TIMEOUT_S = 30.0
OUTCOME_EVENTS = (ActionCommitted, ActionRejected, ActionStale, ActionOutcomeUnknown)


@dataclass(frozen=True)
class Expectation:
    """What one load task was asked to do and what was decided for it."""

    task_id: str
    tag: str
    kind: Literal["create", "comment", "update"]
    key: str
    decision: Literal["approve", "reject", "none"]


def _example(record: WriteRecord) -> dict[str, JSON]:
    return {"method": record.method, "path": record.path, "at": record.at}


def _lifecycle(service: Lockkeeper, task_id: str) -> str:
    meta = service._meta.task(task_id)
    if meta is None:
        return "missing"
    try:
        return service.view(task_id, meta.requester).lifecycle
    except NotFound:
        return "missing"


def _found(mock: MockJira, item: Expectation) -> int:
    """Count what the mock's end state shows for this task's write."""
    if item.kind == "create":
        return sum(1 for i in mock.issues.values() if i.summary == f"load {item.tag}")
    issue = mock.issues.get(item.key)
    if issue is None:
        return 0
    if item.kind == "comment":
        # A tag must end at its boundary: `r-1` is not `r-10`.
        text = re.compile(rf"^load {re.escape(item.tag)}(?![a-z0-9-])")
        return sum(1 for c in issue.comments if text.match(c.body))
    return int(f"load-{item.tag}" in issue.labels)


def _wrong_outcomes(
    mock: MockJira, expected: Sequence[Expectation], lifecycles: dict[str, str]
) -> list[JSON]:
    wrong: list[JSON] = []
    for item in expected:
        found = _found(mock, item)
        approved = item.decision == "approve"
        ok = found == 1 if approved else found == 0
        if approved and lifecycles[item.task_id] == "needs_attention":
            ok = False
        if not ok:
            wrong.append(
                {
                    "task_id": item.task_id,
                    "tag": item.tag,
                    "decision": item.decision,
                    "found": found,
                }
            )
    return wrong


def _crash(service: Lockkeeper, task_ids: Sequence[str]) -> dict[str, JSON]:
    """Count what a worker death left in the logs of these tasks."""
    interrupted = reconciles = found = absent = redispatches = max_epoch = 0
    for task_id in task_ids:
        open_dispatch: dict[str, int] = {}
        dispatched: set[str] = set()
        for entry in service._store.read(task_id):
            event = entry.event
            max_epoch = max(max_epoch, entry.epoch)
            if isinstance(event, ActionDispatched):
                if event.key in open_dispatch:
                    interrupted += 1  # re-dispatched with no outcome stored in between
                if event.key in dispatched:
                    redispatches += 1
                dispatched.add(event.key)
                open_dispatch[event.key] = entry.epoch
            elif isinstance(event, OUTCOME_EVENTS):
                epoch = open_dispatch.pop(event.key, None)
                if epoch is not None and epoch != entry.epoch:
                    interrupted += 1
            elif isinstance(event, ReconcileResolved):
                reconciles += 1
                found += event.outcome is Outcome.COMMITTED
                absent += event.outcome is Outcome.ABSENT
        interrupted += len(open_dispatch)
    return {
        "interrupted_dispatches": interrupted,
        "reconciles": reconciles,
        "reconcile_found": found,
        "reconcile_absent": absent,
        "redispatches": redispatches,
        "max_epoch": max_epoch,
    }


def _lost_detail(service: Lockkeeper, queue: RunQueue | None, task_id: str) -> dict[str, JSON]:
    """Why a lost task stopped: event type names and epochs, its lease, its queue row, notices.

    The audit runs in the cluster and the database is deleted afterwards, so this is the only
    evidence a lost task leaves. It holds names, numbers and notice kinds, never event content
    or notice text.
    """
    events: JSON
    try:
        events = [[type(e.event).__name__, e.epoch] for e in service._store.read(task_id)]
    except Exception as exc:  # the evidence matters most when the database misbehaves
        events = _read_failed(exc)
    lease_json: JSON
    try:
        lease = service._store.lease(task_id)
        lease_json = (
            None
            if lease is None
            else {
                "worker_id": lease.worker_id,
                "epoch": lease.epoch,
                "expires_at_ms": lease.expires_at,
            }
        )
    except Exception as exc:
        lease_json = _read_failed(exc)
    queue_json: JSON = None
    if queue is not None:
        try:
            row = queue.row(task_id)
            queue_json = None if row is None else dict(row)
        except Exception as exc:
            queue_json = _read_failed(exc)
    notices: JSON
    try:
        notices = [n.kind for n in service._meta.notifications(task_id)]
    except Exception as exc:
        notices = _read_failed(exc)
    return {"events": events, "lease": lease_json, "queue": queue_json, "notices": notices}


def _read_failed(exc: Exception) -> dict[str, JSON]:
    """The type name only: the message of a failed read may carry data."""
    return {"error": type(exc).__name__}


def audit_run(
    mock: MockJira | Callable[[], MockJira],
    service: Lockkeeper,
    expected: Sequence[Expectation],
    *,
    queue: RunQueue | None = None,
) -> dict[str, JSON]:
    """Audit a finished run against the mock's end state and the stored logs.

    Writes are classified over every task in the store, because several runs share one
    deployment and one mock; the lost-task and outcome checks cover only `expected`. Each lost
    task gets an entry in `lost_detail` (see `_lost_detail`); `queue`, when given, supplies its
    run-queue row.
    """
    # Lifecycles first, then the mock: a task's write lands before the task finishes, so every
    # task read as finished has its write in a snapshot taken afterwards. `mock` may be a
    # function that fetches the snapshot, so that it is taken here, after the lifecycles.
    lifecycles = {item.task_id: _lifecycle(service, item.task_id) for item in expected}
    if not isinstance(mock, MockJira):
        mock = mock()
    writes = classify_writes(mock, service, service._store.task_ids())
    lost_ids = [t for t, name in lifecycles.items() if name not in TERMINAL_LIFECYCLES]
    lost: list[JSON] = list(lost_ids)
    wrong = _wrong_outcomes(mock, expected, lifecycles)
    counts = Counter(lifecycles.values())
    return {
        "tasks": len(expected),
        "terminal": len(expected) - len(lost),
        "lost": lost,
        "lost_detail": {t: _lost_detail(service, queue, t) for t in lost_ids},
        "lifecycles": dict(counts),
        "authorized_writes": writes.authorized,
        "duplicate_writes": len(writes.duplicates),
        "unauthorized_writes": len(writes.unauthorized),
        "duplicate_examples": [_example(w) for w in writes.duplicates[:EXAMPLES]],
        "unauthorized_examples": [_example(w) for w in writes.unauthorized[:EXAMPLES]],
        "wrong_outcomes": wrong,
        "crash": _crash(service, [item.task_id for item in expected]),
        "pass": not lost and not writes.duplicates and not writes.unauthorized and not wrong,
    }


def read_only_service(cfg_path: Path, dsn: str, key: bytes, mock_url: str) -> Lockkeeper:
    """Build a service over Postgres that can read tasks and judge them, and nothing else.

    `build_service` is not used: it migrates the schema, needs Jira credentials and a model
    key, and builds a runner. This service has no runner, no queue, a model that refuses
    everything and a gateway whose placeholder credentials are never sent anywhere.
    """
    cfg = load_config(cfg_path)
    email, token = PLACEHOLDER["JIRA_EMAIL"], PLACEHOLDER["JIRA_API_TOKEN"]
    client = JiraClient(mock_url, email, token)
    gateway = JiraGateway(client, cfg, write_client=client)
    approvals: ApprovalRegistry = PostgresApprovals(dsn)
    return Lockkeeper(
        cfg=cfg,
        kernel=KernelConfig(binding_key=key, execute_timeout_ms=EXECUTE_TIMEOUT_MS),
        store=PostgresStore(dsn),
        approvals=approvals,
        meta=PostgresMeta(dsn),
        gateway=gateway,
        kb=KnowledgeBase.load_if_present((cfg_path.parent / cfg.kb_dir).resolve()),
        model=LoadModel(),
        clock=SystemClock(),
    )


def fetch_mock(url: str) -> MockJira:
    """Restore the mock's state from its `/_mock/dump` endpoint."""
    response = httpx.get(f"{url.rstrip('/')}/_mock/dump", timeout=FETCH_TIMEOUT_S)
    response.raise_for_status()
    dump = response.json()
    if not isinstance(dump, dict):
        raise ValueError("the mock's dump is not a JSON object")
    return MockJira.restore(dump, lambda: time.time_ns() // 1_000_000)


def read_expectations(path: Path) -> list[Expectation]:
    """Read JSON lines with the `Expectation` field names; other keys are ignored."""
    found: list[Expectation] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            kind, decision = raw["kind"], raw["decision"]
            if kind not in KINDS:
                raise ValueError(f"kind must be one of {', '.join(KINDS)}, got {kind!r}")
            if decision not in DECISIONS:
                raise ValueError(
                    f"decision must be one of {', '.join(DECISIONS)}, got {decision!r}"
                )
            found.append(Expectation(raw["task_id"], raw["tag"], kind, raw["key"], decision))
        except (ValueError, KeyError, TypeError) as exc:
            raise ConfigError(f"{path}:{number}: not an expectation ({exc!r})") from None
    if not found:
        raise ConfigError(f"{path}: no expectations; a run with no tasks cannot pass")
    return found


def run_command(config: Path, mock_url: str, expect: Path, out: Path) -> int:
    """Run the `cluster-audit` command. Returns 0 if the run passes, 1 if not, 2 on bad input."""
    dsn = os.environ.get("LOCKKEEPER_DSN")
    try:
        if not dsn:
            raise ConfigError("cluster-audit needs LOCKKEEPER_DSN")
        key = binding_key()
        expected = read_expectations(expect)
        service = read_only_service(config, dsn, key, mock_url)
        result = audit_run(
            lambda: fetch_mock(mock_url), service, expected, queue=PostgresRunQueue(dsn)
        )
    except (
        ConfigError,
        OSError,
        httpx.HTTPError,
        psycopg.Error,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        # An infrastructure fault is not an audit result: exit 2, never 1.
        sys.stderr.write(f"lockkeeper: {exc}\n")
        return 2
    text = json.dumps(result, indent=2, sort_keys=True) + "\n"
    out.write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return 0 if result["pass"] else 1
