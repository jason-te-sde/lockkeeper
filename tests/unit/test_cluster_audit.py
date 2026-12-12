from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sluice.core.model import Decision
from test_runner import Rig

from conftest import BASE_FIXTURE, Clock
from lockkeeper import cli
from lockkeeper.agent.load import LoadModel, load_request
from lockkeeper.cluster.audit import Expectation, audit_run
from lockkeeper.config import LockkeeperConfig, ProjectConfig
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.model import JSON
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.fixtures import load_fixture, with_load_issues
from lockkeeper.runner import Runner
from lockkeeper.safety.audit import classify_writes, unauthorized_writes
from lockkeeper.service import LEASE_TTL_MS

RUN = "r"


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
    task_id = rig.lk.submit("dana", load_request(RUN, index, kind))
    rig.runner.drain()
    if decision != "none":
        view = rig.lk.view(task_id, "dana")
        verdict = Decision.APPROVE if decision == "approve" else Decision.REJECT
        rig.lk.decide(task_id, "dana", view.plan_hash or "", verdict)
        rig.runner.enqueue(task_id)
        rig.runner.drain()
    return Expectation(task_id, f"{RUN}-{index}", kind, f"LOAD-{index}", decision)  # type: ignore[arg-type]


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
