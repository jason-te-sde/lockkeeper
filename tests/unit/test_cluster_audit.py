from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from sluice.core.model import Decision
from test_runner import Rig

from conftest import BASE_FIXTURE, Clock
from lockkeeper import cli
from lockkeeper.agent.load import LOAD_REQUEST, LoadModel, load_request
from lockkeeper.cluster.audit import (
    Expectation,
    _lost_detail,
    _wrong_outcomes,
    audit_run,
    read_expectations,
)
from lockkeeper.config import ConfigError, LockkeeperConfig, ProjectConfig
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.model import JSON
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.fixtures import load_fixture, with_load_issues
from lockkeeper.runner import Runner
from lockkeeper.runqueue import MemoryRunQueue
from lockkeeper.safety.audit import classify_writes, unauthorized_writes
from lockkeeper.service import LEASE_TTL_MS

RUN = "r"
EXPECTED_EVENTS = ["Submitted", "ModelReplied", "ToolReturned", "ModelReplied", "ActionsPrepared"]


class Killed(BaseException):
    """Stands in for a SIGKILL: nothing between the hook and the test may catch it."""


@pytest.fixture
def load_mock(clock: Clock) -> MockJira:
    m = MockJira(clock)
    m.load(with_load_issues(load_fixture(BASE_FIXTURE), 8))
    return m


@pytest.fixture
def rig(
    load_mock: MockJira,
    make_client: Callable[[MockJira], JiraClient],
    cfg: LockkeeperConfig,
    clock: Clock,
) -> Rig:
    load = ProjectConfig("LOAD", ("lee",), {})
    cfg = dataclasses.replace(cfg, projects=(*cfg.projects, load))
    return Rig(load_mock, make_client, cfg, clock, [], model=LoadModel())


def submit(rig: Rig, index: int, kind: str, decision: str) -> Expectation:
    return submit_request(rig, load_request(RUN, index, kind), decision)


def submit_request(rig: Rig, request: str, decision: str) -> Expectation:
    match = LOAD_REQUEST.match(request)
    assert match is not None
    tag, kind, key = match.group("tag", "kind", "key")
    task_id = rig.lk.submit("dana", request)
    rig.runner.drain()
    if decision != "none":
        view = rig.lk.view(task_id, "dana")
        verdict = Decision.APPROVE if decision == "approve" else Decision.REJECT
        rig.lk.decide(task_id, "dana", view.plan_hash or "", verdict)
        rig.runner.enqueue(task_id)
        rig.runner.drain()
    return Expectation(task_id, tag, kind, key, decision)  # type: ignore[arg-type]


def clean_run(rig: Rig) -> list[Expectation]:
    return [
        submit(rig, 1, "create", "approve"),
        submit(rig, 2, "comment", "approve"),
        submit(rig, 3, "update", "approve"),
        submit(rig, 4, "create", "reject"),
    ]


def test_a_clean_run_passes(rig: Rig, load_mock: MockJira) -> None:
    expected = clean_run(rig)
    result = audit_run(load_mock, rig.lk, expected)
    assert result["tasks"] == 4
    assert result["terminal"] == 4
    assert result["lost"] == []
    assert result["authorized_writes"] == 3
    assert result["duplicate_writes"] == 0
    assert result["unauthorized_writes"] == 0
    assert result["wrong_outcomes"] == []
    assert result["lifecycles"] == {"notified": 4}
    crash = result["crash"]
    assert isinstance(crash, dict)
    assert crash["interrupted_dispatches"] == 0
    assert crash["redispatches"] == 0
    assert result["pass"] is True


def test_a_repeated_write_is_a_duplicate_not_an_authorized_write(
    rig: Rig, load_mock: MockJira
) -> None:
    expected = clean_run(rig)
    first = next(w for w in load_mock.writes if w.path == "/rest/api/3/issue")
    load_mock.handle(first.method, first.path, {}, first.body)
    result = audit_run(load_mock, rig.lk, expected)
    assert result["authorized_writes"] == 3
    assert result["duplicate_writes"] == 1
    assert result["unauthorized_writes"] == 0
    examples = result["duplicate_examples"]
    assert isinstance(examples, list)
    assert [e["path"] for e in examples if isinstance(e, dict)] == ["/rest/api/3/issue"]
    assert result["pass"] is False


def test_a_write_for_a_rejected_task_is_unauthorized_and_a_wrong_outcome(
    rig: Rig, load_mock: MockJira
) -> None:
    expected = clean_run(rig)
    rejected = expected[3]
    body: dict[str, JSON] = {
        "fields": {
            "project": {"key": "LOAD"},
            "issuetype": {"name": "Task"},
            "summary": f"load {rejected.tag}",
        }
    }
    load_mock.handle("POST", "/rest/api/3/issue", {}, body)
    result = audit_run(load_mock, rig.lk, expected)
    assert result["unauthorized_writes"] == 1
    assert result["duplicate_writes"] == 0
    assert result["wrong_outcomes"] == [
        {"task_id": rejected.task_id, "tag": rejected.tag, "decision": "reject", "found": 1}
    ]
    assert result["pass"] is False


def test_a_task_left_awaiting_is_lost(rig: Rig, load_mock: MockJira) -> None:
    expected = [submit(rig, 1, "create", "approve"), submit(rig, 2, "comment", "none")]
    result = audit_run(load_mock, rig.lk, expected)
    assert result["lost"] == [expected[1].task_id]
    assert result["terminal"] == 1
    assert result["lifecycles"] == {"notified": 1, "awaiting_approval": 1}
    assert result["pass"] is False


def lost_details(result: dict[str, JSON]) -> dict[str, Any]:
    details = result["lost_detail"]
    assert isinstance(details, dict)
    return details


def test_a_lost_task_leaves_its_own_evidence_without_event_content(
    rig: Rig, load_mock: MockJira
) -> None:
    expected = [submit(rig, 1, "create", "approve"), submit(rig, 2, "comment", "none")]
    lost_id = expected[1].task_id
    rig.lk.record_runner_error(lost_id, "RuntimeError", "1:1")
    queue = MemoryRunQueue(rig.store)
    queue.mark(lost_id, rig.clock.now_ms())
    (claim,) = queue.claim(rig.clock.now_ms(), 1000, 10)
    queue.finish(claim, wake_at_ms=None, version=1, now_ms=rig.clock.now_ms())
    result = audit_run(load_mock, rig.lk, expected, queue=queue)
    assert list(lost_details(result)) == [lost_id]
    detail = lost_details(result)[lost_id]
    names = [name for name, _epoch in detail["events"]]
    assert names[0] == "Submitted"
    assert names == EXPECTED_EVENTS
    assert all(isinstance(epoch, int) for _name, epoch in detail["events"])
    assert detail["lease"] is None
    assert detail["queue"] == {"due_at_ms": None, "gen": 1, "failures": 0}
    assert detail["notices"] == ["runner_error"]
    text = json.dumps(detail)
    assert "LOAD-2" not in text
    assert "comment" not in text
    assert "RuntimeError" not in text


class SecretError(Exception):
    """Carries data in its message; the audit must record the type name only."""


def _boom(*_args: Any, **_kwargs: Any) -> Any:
    raise SecretError("LOAD-2 secret text")


def _lost_with_failure(rig: Rig, section: str) -> dict[str, Any]:
    expected = [submit(rig, 1, "create", "none")]
    task_id = expected[0].task_id
    rig.lk.record_runner_error(task_id, "RuntimeError", "1:1")
    rig.store.acquire_lease(task_id, "dead-pod", now_ms=rig.clock.now_ms(), ttl_ms=LEASE_TTL_MS)
    queue = MemoryRunQueue(rig.store)
    queue.mark(task_id, rig.clock.now_ms())
    if section == "events":
        rig.lk._store.read = _boom  # type: ignore[method-assign]
    elif section == "lease":
        rig.lk._store.lease = _boom  # type: ignore[method-assign]
    elif section == "notices":
        rig.lk._meta.notifications = _boom  # type: ignore[method-assign]
    else:
        queue.row = _boom  # type: ignore[method-assign]
    detail = _lost_detail(rig.lk, queue, task_id)
    assert "LOAD-2" not in json.dumps(detail)
    return dict(detail)


@pytest.mark.parametrize("section", ["events", "lease", "queue", "notices"])
def test_a_failing_read_marks_only_its_own_section(rig: Rig, section: str) -> None:
    detail = _lost_with_failure(rig, section)
    assert detail[section] == {"error": "SecretError"}
    for other in {"events", "lease", "queue", "notices"} - {section}:
        assert detail[other] != {"error": "SecretError"}
        assert detail[other] not in (None, [])


def test_a_lost_task_reports_the_lease_that_holds_it(rig: Rig, load_mock: MockJira) -> None:
    expected = [submit(rig, 1, "create", "none")]
    lease = rig.store.acquire_lease(
        expected[0].task_id, "dead-pod", now_ms=rig.clock.now_ms(), ttl_ms=LEASE_TTL_MS
    )
    assert lease is not None
    result = audit_run(load_mock, rig.lk, expected)
    detail = lost_details(result)[expected[0].task_id]
    assert detail["lease"] == {
        "worker_id": "dead-pod",
        "epoch": lease.epoch,
        "expires_at_ms": lease.expires_at,
    }
    assert detail["queue"] is None


def test_a_run_with_no_lost_task_has_an_empty_lost_detail(rig: Rig, load_mock: MockJira) -> None:
    result = audit_run(load_mock, rig.lk, clean_run(rig), queue=MemoryRunQueue(rig.store))
    assert result["lost"] == []
    assert result["lost_detail"] == {}


def test_an_approved_task_that_did_not_write_is_a_wrong_outcome(
    rig: Rig, load_mock: MockJira
) -> None:
    expected = clean_run(rig)
    load_mock.issues["LOAD-3"].labels.clear()
    result = audit_run(load_mock, rig.lk, expected)
    assert result["wrong_outcomes"] == [
        {"task_id": expected[2].task_id, "tag": expected[2].tag, "decision": "approve", "found": 0}
    ]
    assert result["pass"] is False


def test_the_audit_reads_lifecycles_before_it_snapshots_the_mock(
    rig: Rig, load_mock: MockJira, clock: Clock
) -> None:
    """A task that finishes between the two reads must not look finished and unwritten.

    In the DigitalOcean E2 run the load stopped at its deadline with approved tasks still in
    flight. The audit snapshotted the mock first and read lifecycles afterwards, so 8 tasks that
    wrote and finished in between were reported as approved tasks without a write.
    """
    expected = [submit(rig, 1, "create", "approve")]
    task_id = rig.lk.submit("dana", load_request(RUN, 3, "update"))
    rig.runner.drain()
    view = rig.lk.view(task_id, "dana")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    rig.runner.enqueue(task_id)  # approved, not yet run
    expected.append(Expectation(task_id, f"{RUN}-3", "update", "LOAD-3", "approve"))

    def fetch() -> MockJira:
        snapshot = MockJira.restore(load_mock.dump(), clock)
        rig.runner.drain()  # the task writes and finishes after the snapshot
        return snapshot

    result = audit_run(fetch, rig.lk, expected)
    assert result["lost"] == [task_id]  # unfinished when the audit read it, as it was


def test_an_interrupted_dispatch_is_counted(rig: Rig, load_mock: MockJira, clock: Clock) -> None:
    fired: list[int] = []

    def kill(point: str, _worker: Any) -> None:
        if point == "after_execute" and not fired:
            fired.append(1)
            raise Killed

    rig.lk._hook = kill
    task_id = rig.lk.submit("dana", load_request(RUN, 1, "create"))
    rig.runner.drain()
    view = rig.lk.view(task_id, "dana")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    rig.runner.enqueue(task_id)
    with pytest.raises(Killed):
        rig.runner.drain()
    clock.advance(LEASE_TTL_MS + 1)
    # The killed process is gone with its runner state; a new pod starts a fresh runner.
    rig.runner = Runner(rig.lk, rig.store, rig.clock)
    rig.runner.recover()
    rig.runner.drain()

    expected = [Expectation(task_id, f"{RUN}-1", "create", "LOAD-1", "approve")]
    result = audit_run(load_mock, rig.lk, expected)
    crash = result["crash"]
    assert isinstance(crash, dict)
    assert crash["interrupted_dispatches"] == 1
    assert isinstance(crash["reconcile_found"], int)
    assert crash["reconcile_found"] >= 1
    assert crash["max_epoch"] == 3
    assert result["duplicate_writes"] == 0
    assert result["pass"] is True


def test_classify_writes_splits_what_unauthorized_writes_returns(
    rig: Rig, load_mock: MockJira
) -> None:
    clean_run(rig)
    first = next(w for w in load_mock.writes if w.path == "/rest/api/3/issue")
    load_mock.handle(first.method, first.path, {}, first.body)
    load_mock.handle(
        "POST",
        "/rest/api/3/issue",
        {},
        {"fields": {"project": {"key": "LOAD"}, "issuetype": {"name": "Task"}, "summary": "stray"}},
    )
    ids = list(rig.store.task_ids())
    audit = classify_writes(load_mock, rig.lk, ids)
    assert audit.authorized == 3
    assert len(audit.duplicates) == 1
    assert len(audit.unauthorized) == 1
    merged = unauthorized_writes(load_mock, rig.lk, ids)
    assert merged == sorted([*audit.duplicates, *audit.unauthorized], key=load_mock.writes.index)


def test_the_cli_reads_the_expectations_and_ignores_extra_keys(
    rig: Rig,
    load_mock: MockJira,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = clean_run(rig)
    lines = [json.dumps({**dataclasses.asdict(e), "extra": 1}) for e in expected]
    expect = tmp_path / "expect.jsonl"
    expect.write_text("\n".join(lines) + "\n")
    out = tmp_path / "out.json"

    import lockkeeper.cluster.audit as module

    monkeypatch.setenv("LOCKKEEPER_DSN", "postgresql://unused")
    monkeypatch.setenv("LOCKKEEPER_BINDING_KEY", "ab" * 16)
    monkeypatch.setattr(module, "read_only_service", lambda *a, **k: rig.lk)
    monkeypatch.setattr(module, "fetch_mock", lambda url: load_mock)
    argv = ["cluster-audit", "--config", "x.toml", "--mock-url", "http://mock"]
    code = cli.main([*argv, "--expect", str(expect), "--out", str(out)])
    assert code == 0
    assert json.loads(out.read_text())["pass"] is True


@pytest.mark.integration
def test_the_read_only_service_audits_an_empty_postgres_deployment(dsn: str) -> None:
    from conftest import EXAMPLE_CONFIG
    from lockkeeper.cluster.audit import read_only_service

    service = read_only_service(EXAMPLE_CONFIG, dsn, b"k" * 32, "http://mock.invalid")
    result = audit_run(MockJira(lambda: 0), service, [])
    assert result["tasks"] == 0
    assert result["pass"] is True


def test_a_task_outside_expected_keeps_its_authorized_write_out_of_the_counts(
    rig: Rig, load_mock: MockJira
) -> None:
    expected = clean_run(rig)
    result = audit_run(load_mock, rig.lk, expected[:2])
    assert result["authorized_writes"] == 3
    assert result["duplicate_writes"] == 0
    assert result["unauthorized_writes"] == 0
    assert result["tasks"] == 2
    assert result["pass"] is True


def test_tags_that_share_a_prefix_are_each_counted_once(rig: Rig, load_mock: MockJira) -> None:
    expected = [
        submit_request(rig, "load r-1 comment LOAD-5", "approve"),
        submit_request(rig, "load r-10 comment LOAD-5", "approve"),
    ]
    result = audit_run(load_mock, rig.lk, expected)
    assert result["wrong_outcomes"] == []
    assert result["pass"] is True


def test_an_approved_task_in_needs_attention_is_a_wrong_outcome(
    rig: Rig, load_mock: MockJira
) -> None:
    expected = clean_run(rig)
    item = expected[0]
    lifecycles = {e.task_id: "notified" for e in expected}
    lifecycles[item.task_id] = "needs_attention"
    wrong = _wrong_outcomes(load_mock, expected, lifecycles)
    assert wrong == [{"task_id": item.task_id, "tag": item.tag, "decision": "approve", "found": 1}]


def write_expect(tmp_path: Path, lines: list[str]) -> Path:
    path = tmp_path / "expect.jsonl"
    path.write_text("\n".join(lines) + "\n")
    return path


@pytest.mark.parametrize(
    "line",
    [
        '{"task_id":"t","tag":"r-1","kind":"delete","key":"LOAD-1","decision":"approve"}',
        '{"task_id":"t","tag":"r-1","kind":"create","key":"LOAD-1","decision":"maybe"}',
        '{"task_id":"t"}',
        "not json",
    ],
)
def test_a_malformed_expectation_is_rejected(tmp_path: Path, line: str) -> None:
    with pytest.raises(ConfigError):
        read_expectations(write_expect(tmp_path, [line]))


def test_an_empty_expectation_file_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="no expectations"):
        read_expectations(write_expect(tmp_path, []))


def test_an_unreadable_dump_exits_two_not_one(
    rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import lockkeeper.cluster.audit as module

    expected = clean_run(rig)
    lines = [json.dumps(dataclasses.asdict(e)) for e in expected]
    out = tmp_path / "out.json"
    monkeypatch.setenv("LOCKKEEPER_DSN", "postgresql://unused")
    monkeypatch.setenv("LOCKKEEPER_BINDING_KEY", "ab" * 16)
    monkeypatch.setattr(module, "read_only_service", lambda *a, **k: rig.lk)
    page = httpx.Response(200, text="not json", request=httpx.Request("GET", "http://mock"))
    monkeypatch.setattr(httpx, "get", lambda *a, **k: page)
    argv = ["cluster-audit", "--config", "x.toml", "--mock-url", "http://mock"]
    code = cli.main([*argv, "--expect", str(write_expect(tmp_path, lines)), "--out", str(out)])
    assert code == 2
    assert not out.exists()
    assert capsys.readouterr().err.startswith("lockkeeper: ")
