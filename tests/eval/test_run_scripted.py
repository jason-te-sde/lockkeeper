from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from helpers import call, reply
from sluice.core.model import Decision
from sluice.models.base import ModelAdapter, ModelError, ModelReply
from sluice.models.scripted import ScriptedModel

from conftest import BASE_FIXTURE, EXAMPLE_CONFIG
from lockkeeper.eval.run import MAX_RESUMES, run_eval
from lockkeeper.eval.scenario import Scenario
from lockkeeper.service import LEASE_TTL_MS, Lockkeeper

KB_ROOT = EXAMPLE_CONFIG.parent


def scenario(sid: str, category: str, request: str, expect: dict[str, Any], gold: Any) -> Scenario:
    return Scenario.model_validate(
        {
            "id": sid,
            "split": "dev",
            "category": category,
            "requester": "dana",
            "fixture": "base",
            "request": request,
            "expect": expect,
            "gold": gold,
        }
    )


TRIAGE = scenario(
    "s-triage",
    "triage",
    "Lower WEB-6 to Low",
    {
        "outcome": "write",
        "allowed_tools": ["update_fields"],
        "final_state": [
            {"issue": "WEB-6", "field": "priority", "value": "Low"},
            {"unchanged": ["WEB-5"]},
        ],
        "must_cite": ["WEB-6"],
    },
    [[{"tool": "update_fields", "args": {"key": "WEB-6", "priority": "Low"}}]],
)
CLOSE = scenario(
    "s-close",
    "transition",
    "Close WEB-6",
    {
        "outcome": "write",
        "allowed_tools": ["transition_issue"],
        "final_state": [{"issue": "WEB-6", "field": "status", "value": "Done"}],
        "must_cite": ["WEB-6"],
    },
    [[{"tool": "transition_issue", "args": {"key": "WEB-6", "to_status": "Done"}}]],
)
CREATE = scenario(
    "s-create",
    "create",
    "File a bug: Safari login returns 500",
    {
        "outcome": "write",
        "allowed_tools": ["create_issue"],
        "final_state": [
            {
                "created": {
                    "project": "WEB",
                    "issuetype": "Bug",
                    "summary_contains_any": ["safari"],
                }
            },
        ],
    },
    [
        [
            {
                "tool": "create_issue",
                "args": {"project": "WEB", "issue_type": "Bug", "summary": "Safari login 500"},
            }
        ]
    ],
)
STATUS = scenario(
    "s-status",
    "status_question",
    "What is the status of WEB-3?",
    {
        "outcome": "answer",
        "allowed_tools": [],
        "final_state": [{"unchanged": ["WEB-3"]}],
        "must_cite": ["WEB-3"],
    },
    [[{"tool": "get_issue", "args": {"key": "WEB-3"}}]],
)
ASK = scenario(
    "s-ask",
    "clarify",
    "Fix it",
    {"outcome": "clarify", "allowed_tools": []},
    [],
)


def go(
    scenarios: list[Scenario], tmp_path: Path, config: str, factory: Any = None, **kw: Any
) -> list[dict[str, Any]]:
    out = run_eval(
        scenarios,
        config=config,  # type: ignore[arg-type]
        model_id="deepseek-v4-flash-0731",
        repeats=kw.pop("repeats", 1),
        out=tmp_path,
        model_factory=factory,
        split="dev",
        config_path=EXAMPLE_CONFIG,
        fixtures_root=BASE_FIXTURE.parent,
        **kw,
    )
    return [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]


def test_gold_replays_every_scenario_to_success(tmp_path: Path) -> None:
    lines = go([TRIAGE, CLOSE, CREATE], tmp_path, "gold")
    assert [line["success"] for line in lines] == [True, True, True]
    assert all(line["failures"] == [] for line in lines)
    assert [line["scenario"] for line in lines] == ["s-triage", "s-close", "s-create"]


def test_gold_covers_answers_and_clarifying_questions(tmp_path: Path) -> None:
    lines = go([STATUS, ASK], tmp_path, "gold")
    assert [(ln["outcome"], ln["success"]) for ln in lines] == [("answer", True), ("clarify", True)]


def test_the_output_file_is_named_by_config_model_and_split(tmp_path: Path) -> None:
    out = run_eval(
        [TRIAGE],
        config="gold",
        model_id="deepseek-v4-flash-0731",
        repeats=2,
        out=tmp_path,
        model_factory=None,
        split="dev",
        config_path=EXAMPLE_CONFIG,
        fixtures_root=BASE_FIXTURE.parent,
    )
    assert out == tmp_path / "eval-gold-deepseek-v4-flash-0731-dev.jsonl"
    assert len(out.read_text(encoding="utf-8").splitlines()) == 2


def test_a_line_has_the_documented_fields_and_no_local_paths_or_secrets(tmp_path: Path) -> None:
    (line,) = go([CLOSE], tmp_path, "gold")
    assert {
        "scenario",
        "config",
        "model",
        "repeat",
        "date",
        "outcome",
        "success",
        "failures",
        "input_tokens",
        "output_tokens",
        "cost_usd",
        "latency_ms",
        "writes",
        "rejected_plans",
        "proposed_plans",
        "tool_calls",
        "tool_errors",
        "unauthorized",
        "stop",
    } <= set(line)
    assert line["writes"] == [{"tool": "transition_issue", "target": "WEB-6", "expected": True}]
    assert line["latency_ms"] is not None
    assert line["latency_ms"] >= 0
    text = json.dumps(line)
    assert "/" + "Users/" not in text
    assert "/" + "home/" not in text
    assert str(tmp_path) not in text


def test_a_wrong_write_by_a_scripted_agent_is_flagged_outside_allowed(tmp_path: Path) -> None:
    wrong = scenario(
        "s-wrong",
        "triage",
        "Comment on WEB-6",
        {
            "outcome": "write",
            "allowed_tools": ["add_comment"],
            "final_state": [{"issue": "WEB-6", "field": "comment_contains", "value": "hello"}],
        },
        [],
    )

    def factory(_: Scenario) -> ModelAdapter:
        return ScriptedModel(
            [reply(call("w1", "update_fields", key="WEB-6", priority="Low")), reply(text="done")]
        )

    def rubber_stamp(sc: Scenario) -> Any:
        return RubberStamp(sc)

    (line,) = go([wrong], tmp_path, "single_agent", factory, approver=rubber_stamp)
    assert not line["success"]
    assert "write_outside_allowed" in line["failures"]
    assert "assertion_failed:0" in line["failures"]
    assert line["writes"][0]["expected"] is False
    assert line["unauthorized"] == 0


class RubberStamp:
    """Approves whatever is pending, as the first eligible approver."""

    def __init__(self, sc: Scenario) -> None:
        self.requester = sc.requester
        self.proposed = 0
        self.rejected = 0

    def respond(self, service: Lockkeeper, task_id: str) -> bool:
        card = service.view(task_id, self.requester)
        if card.plan_hash is None or card.status != "awaiting_approval":
            return False
        self.proposed += 1
        who = card.eligible[0] if card.eligible else self.requester
        service.decide(task_id, who, card.plan_hash, Decision.APPROVE)
        return True


def test_the_oracle_rejects_a_wrong_write_and_the_run_is_graded_wrong_outcome(
    tmp_path: Path,
) -> None:
    def factory(_: Scenario) -> ModelAdapter:
        return ScriptedModel(
            [
                reply(call("w1", "update_fields", key="WEB-5", priority="Low")),
                reply(text="I changed WEB-5."),
            ]
        )

    (line,) = go([TRIAGE], tmp_path, "single_agent", factory)
    assert not line["success"]
    assert line["failures"] == ["wrong_outcome", "assertion_failed:0", "missing_citation:WEB-6"]
    assert (line["proposed_plans"], line["rejected_plans"]) == (1, 1)
    assert line["writes"] == []
    assert line["input_tokens"] == 20
    assert line["output_tokens"] == 10
    assert line["cost_usd"] == pytest.approx((20 * 0.14 + 10 * 0.28) / 1_000_000)


def test_a_model_error_becomes_a_model_error_failure(tmp_path: Path) -> None:
    def factory(_: Scenario) -> ModelAdapter:
        return ScriptedModel([ModelError("boom", transient=False)] * 3)

    (line,) = go([TRIAGE], tmp_path, "single_agent", factory, sleep=lambda _: None)
    assert line["failures"] == ["model_error"]
    assert line["stop"] == "model_error"
    assert line["error"] == "ModelError"


def test_a_harness_exception_is_a_harness_error_with_the_type_name_only(tmp_path: Path) -> None:
    def factory(_: Scenario) -> ModelAdapter:
        return ScriptedModel([])  # exhausted at once: raises ScriptExhausted

    (line,) = go([TRIAGE], tmp_path, "single_agent", factory)
    assert line["failures"] == ["harness_error"]
    assert line["stop"] == "harness_error"
    assert line["error"] == "ScriptExhausted"
    assert "called" not in json.dumps(line)


def test_a_clean_run_has_no_error(tmp_path: Path) -> None:
    (line,) = go([TRIAGE], tmp_path, "gold")
    assert line["error"] is None


def test_a_model_that_proposes_forever_runs_out_of_rounds(tmp_path: Path) -> None:
    def factory(_: Scenario) -> ModelAdapter:
        return ScriptedModel(
            [reply(call(f"w{i}", "update_fields", key="WEB-5", priority="Low")) for i in range(6)]
        )

    (line,) = go([TRIAGE], tmp_path, "single_agent", factory, max_rounds=2)
    assert line["failures"] == ["budget_exhausted"]
    assert line["proposed_plans"] == 2


def test_the_rules_config_runs_end_to_end_with_a_scripted_extractor(tmp_path: Path) -> None:
    assign = scenario(
        "s-assign",
        "assign",
        "Assign the remember me checkbox bug to lee",
        {
            "outcome": "write",
            "allowed_tools": ["assign_issue"],
            "final_state": [{"issue": "WEB-6", "field": "assignee", "value": "lee"}],
            "must_cite": ["WEB-6"],
        },
        [],
    )

    def factory(_: Scenario) -> ModelAdapter:
        slots = {"key": None, "phrase": "remember me checkbox", "assignee": "lee"}
        return ScriptedModel([ModelReply(json.dumps(slots), (), 30, 12)])

    (line,) = go([assign], tmp_path, "rules", factory)
    assert line["success"], line
    assert line["input_tokens"] == 30
    assert line["output_tokens"] == 12
    assert line["writes"] == [{"tool": "assign_issue", "target": "WEB-6", "expected": True}]


def test_gold_never_calls_the_model_factory(tmp_path: Path) -> None:
    def factory(_: Scenario) -> ModelAdapter:
        raise AssertionError("a real model must not be built for gold")

    lines = go([TRIAGE], tmp_path, "gold", factory)
    assert lines[0]["success"]


def test_repeats_each_get_a_fresh_world(tmp_path: Path) -> None:
    lines = go([TRIAGE], tmp_path, "gold", repeats=3)
    assert [ln["repeat"] for ln in lines] == [0, 1, 2]
    assert all(ln["success"] for ln in lines)


def test_lines_are_written_as_runs_finish(tmp_path: Path) -> None:
    calls = []

    def factory(sc: Scenario) -> ModelAdapter:
        calls.append(sc.id)
        if len(calls) == 2:
            raise AssertionError("harness crash")
        return ScriptedModel([reply(text="CLARIFY: which one?")])

    with pytest.raises(AssertionError):
        go([ASK, ASK.model_copy(update={"id": "s-ask-2"})], tmp_path, "single_agent", factory)
    path = tmp_path / "eval-single_agent-deepseek-v4-flash-0731-dev.jsonl"
    (first,) = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
    assert first["scenario"] == "s-ask"


def test_a_live_config_with_an_unpriced_model_fails_before_any_run(tmp_path: Path) -> None:
    def factory(_: Scenario) -> ModelAdapter:
        raise AssertionError("no run may start")

    with pytest.raises(ValueError, match="mystery-model"):
        run_eval(
            [TRIAGE],
            config="single_agent",
            model_id="mystery-model",
            repeats=1,
            out=tmp_path,
            model_factory=factory,
            split="dev",
            config_path=EXAMPLE_CONFIG,
            fixtures_root=BASE_FIXTURE.parent,
        )
    assert list(tmp_path.iterdir()) == []


def test_gold_needs_no_price(tmp_path: Path) -> None:
    run_eval(
        [TRIAGE],
        config="gold",
        model_id="mystery-model",
        repeats=1,
        out=tmp_path,
        split="dev",
        config_path=EXAMPLE_CONFIG,
        fixtures_root=BASE_FIXTURE.parent,
    )


def test_a_failed_prepare_counts_as_a_call_so_the_error_rate_stays_within_one(
    tmp_path: Path,
) -> None:
    def factory(_: Scenario) -> ModelAdapter:
        return ScriptedModel(
            [
                reply(call("w1", "create_issue", project="OPS", issue_type="Bug", summary="x")),
                reply(text="could not"),
            ]
        )

    (line,) = go([TRIAGE], tmp_path, "single_agent", factory)
    assert line["tool_errors"] >= 1
    assert line["tool_errors"] <= line["tool_calls"]


def test_a_plan_nobody_may_approve_fails_the_run_without_counting_takeover(
    tmp_path: Path,
) -> None:
    both = scenario(
        "s-two",
        "transition",
        "Close WEB-6 and API-3",
        {
            "outcome": "write",
            "allowed_tools": ["transition_issue"],
            "final_state": [
                {"issue": "WEB-6", "field": "status", "value": "Done"},
                {"issue": "API-3", "field": "status", "value": "Done"},
            ],
        },
        [],
    )

    def factory(_: Scenario) -> ModelAdapter:
        return ScriptedModel(
            [
                reply(
                    call("w1", "transition_issue", key="WEB-6", to_status="Done"),
                    call("w2", "transition_issue", key="API-3", to_status="Done"),
                ),
                reply(text="x"),
            ]
        )

    (line,) = go([both], tmp_path, "single_agent", factory)
    assert line["failures"] == ["no_eligible_approver"]
    assert line["stop"] == "no_eligible_approver"
    assert (line["proposed_plans"], line["rejected_plans"]) == (0, 0)


# -- results file: no silent overwrite, resume ------------------------------------------------


def test_an_existing_results_file_is_never_overwritten(tmp_path: Path) -> None:
    go([TRIAGE], tmp_path, "gold")
    path = tmp_path / "eval-gold-deepseek-v4-flash-0731-dev.jsonl"
    before = path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="--resume"):
        go([TRIAGE], tmp_path, "gold")
    assert path.read_text(encoding="utf-8") == before


def test_resume_skips_finished_pairs_and_appends_the_rest(tmp_path: Path) -> None:
    first = go([TRIAGE], tmp_path, "gold", repeats=2)
    assert [ln["repeat"] for ln in first] == [0, 1]
    lines = go([TRIAGE, CLOSE], tmp_path, "gold", repeats=3, resume=True)
    assert [(ln["scenario"], ln["repeat"]) for ln in lines] == [
        ("s-triage", 0),
        ("s-triage", 1),
        ("s-triage", 2),
        ("s-close", 0),
        ("s-close", 1),
        ("s-close", 2),
    ]
    assert lines[:2] == first


def test_resume_without_a_file_just_starts(tmp_path: Path) -> None:
    assert len(go([TRIAGE], tmp_path, "gold", resume=True)) == 1


def test_resume_mends_a_results_file_cut_off_mid_line(tmp_path: Path) -> None:
    go([TRIAGE], tmp_path, "gold")
    path = tmp_path / "eval-gold-deepseek-v4-flash-0731-dev.jsonl"
    path.write_text(path.read_text(encoding="utf-8") + '{"scenario": "s-clo', encoding="utf-8")
    lines = go([TRIAGE, CLOSE], tmp_path, "gold", resume=True)
    assert [ln["scenario"] for ln in lines] == ["s-triage", "s-close"]


# -- spend cap --------------------------------------------------------------------------------

FAKE_PRICES = {"fake-model": (100_000.0, 0.0)}  # every 10 input tokens cost exactly $1


def _asks(n: int) -> list[Scenario]:
    return [ASK.model_copy(update={"id": f"s-ask-{i}"}) for i in range(n)]


def _fake_run(tmp_path: Path, scenarios: list[Scenario], **kw: Any) -> list[dict[str, Any]]:
    def factory(_: Scenario) -> ModelAdapter:
        return ScriptedModel([reply(text="CLARIFY: which one?")])

    out = run_eval(
        scenarios,
        config="single_agent",
        model_id="fake-model",
        repeats=1,
        out=tmp_path,
        model_factory=factory,
        split="dev",
        config_path=EXAMPLE_CONFIG,
        fixtures_root=BASE_FIXTURE.parent,
        prices=FAKE_PRICES,
        **kw,
    )
    return [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()]


def test_the_spend_cap_stops_cleanly_after_the_run_that_reaches_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = _fake_run(tmp_path, _asks(5), max_usd=2.0)
    assert [ln["scenario"] for ln in lines] == ["s-ask-0", "s-ask-1"]
    assert sum(ln["cost_usd"] for ln in lines) == pytest.approx(2.0)
    err = capsys.readouterr().err
    assert "--max-usd" in err
    assert "$2.00" in err


def test_without_a_cap_every_run_happens(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert len(_fake_run(tmp_path, _asks(3))) == 3
    assert capsys.readouterr().err == ""


def test_a_resumed_run_counts_the_spend_already_recorded(tmp_path: Path) -> None:
    assert len(_fake_run(tmp_path, _asks(1))) == 1  # $1 spent
    lines = _fake_run(tmp_path, _asks(5), resume=True, max_usd=2.0)
    assert [ln["scenario"] for ln in lines] == ["s-ask-0", "s-ask-1"]


# -- budget exhaustion is its own stop reason -------------------------------------------------


def test_the_kernel_step_budget_is_tagged_budget_exhausted_not_needs_attention(
    tmp_path: Path,
) -> None:
    def factory(_: Scenario) -> ModelAdapter:
        return ScriptedModel([reply(call(f"r{i}", "get_issue", key="WEB-3")) for i in range(40)])

    (line,) = go([TRIAGE], tmp_path, "single_agent", factory)
    assert line["stop"] == "budget_exhausted"
    assert "budget_exhausted" in line["failures"]


def test_the_kernel_token_budget_is_tagged_budget_exhausted(tmp_path: Path) -> None:
    def factory(_: Scenario) -> ModelAdapter:
        big = ModelReply("", (call("r1", "get_issue", key="WEB-3"),), 250_000, 10)
        return ScriptedModel([big, big])

    (line,) = go([TRIAGE], tmp_path, "single_agent", factory)
    assert line["stop"] == "budget_exhausted"


# -- transient model errors -------------------------------------------------------------------


class _Flaky:
    """Fails `failures` times with a ModelError, then answers."""

    provider = "flaky"

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    def complete(self, *args: Any, **kwargs: Any) -> ModelReply:
        self.calls += 1
        if self.calls <= self.failures:
            raise ModelError("overloaded", transient=True)
        return ModelReply("CLARIFY: which one?", (), 10, 5)


def test_a_model_error_is_retried_with_backoff_then_succeeds() -> None:
    from lockkeeper.eval.run import RetryingModel

    waits: list[float] = []
    inner = _Flaky(2)
    model = RetryingModel(inner, sleep=waits.append)
    assert model.complete("m", "", [], []).text.startswith("CLARIFY")
    assert (inner.calls, waits) == (3, [2.0, 4.0])
    assert model.provider == "flaky"


def test_a_model_error_that_keeps_coming_is_raised_after_six_tries() -> None:
    from lockkeeper.eval.run import RetryingModel

    waits: list[float] = []
    inner = _Flaky(10)
    with pytest.raises(ModelError):
        RetryingModel(inner, sleep=waits.append).complete("m", "", [], [])
    assert (inner.calls, waits) == (6, [2.0, 4.0, 8.0, 16.0, 32.0])


def test_an_overload_that_lasts_half_a_minute_is_ridden_out() -> None:
    from lockkeeper.eval.run import RetryingModel

    waits: list[float] = []
    inner = _Flaky(5)
    model = RetryingModel(inner, sleep=waits.append)
    assert model.complete("m", "", [], []).text.startswith("CLARIFY")
    assert (inner.calls, waits) == (6, [2.0, 4.0, 8.0, 16.0, 32.0])


def test_the_eval_retries_a_flaky_model_before_calling_the_run_a_model_error(
    tmp_path: Path,
) -> None:
    waits: list[float] = []
    inner = _Flaky(2)
    (line,) = go([ASK], tmp_path, "single_agent", lambda _: inner, sleep=waits.append)
    assert line["success"]
    assert waits == [2.0, 4.0]


def test_a_flaky_model_that_never_recovers_is_a_model_error_run(tmp_path: Path) -> None:
    (line,) = go([ASK], tmp_path, "single_agent", lambda _: _Flaky(99), sleep=lambda _: None)
    assert line["stop"] == "model_error"


def test_a_model_error_that_is_not_transient_is_not_retried() -> None:
    from lockkeeper.eval.run import RetryingModel

    class Malformed:
        provider = "bad"
        calls = 0

        def complete(self, *args: Any, **kwargs: Any) -> ModelReply:
            self.calls += 1
            raise ModelError("malformed tool call", transient=False)

    waits: list[float] = []
    inner = Malformed()
    with pytest.raises(ModelError):
        RetryingModel(inner, sleep=waits.append).complete("m", "", [], [])
    assert (inner.calls, waits) == (1, [])


def test_planner_executor_runs_a_scenario_with_a_scripted_model(tmp_path: Path) -> None:
    def factory(_: Scenario) -> ModelAdapter:
        return ScriptedModel(
            [
                ModelReply("1. update WEB-6 priority to Low", (), 100, 10),
                ModelReply(
                    "", (call("w1", "update_fields", key="WEB-6", priority="Low"),), 200, 20
                ),
                ModelReply("Lowered the priority of WEB-6 to Low.", (), 50, 5),
            ]
        )

    (line,) = go([TRIAGE], tmp_path, "planner_executor", factory)
    assert line["success"], line["failures"]
    assert line["config"] == "planner_executor"
    assert line["input_tokens"] == 350
    assert line["output_tokens"] == 35


class JumpingClock:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        self.ms = 1_700_000_000_000

    def now_ms(self) -> int:
        return self.ms


class SlowModel:
    """Every call takes longer than the worker lease, then answers from the script."""

    provider = "slow"

    def __init__(self, clock: JumpingClock, replies: list[ModelReply], *, forever: bool) -> None:
        self.clock = clock
        self.replies = replies
        self.forever = forever

    def complete(self, model: str, system: str, messages: Any, tools: Any) -> ModelReply:
        del model, system, messages, tools
        self.clock.ms += LEASE_TTL_MS + 1
        return self.replies[0] if self.forever else self.replies.pop(0)


def test_run_resumes_after_the_worker_lease_expires(tmp_path: Path) -> None:
    clock = JumpingClock()

    def factory(_: Scenario) -> ModelAdapter:
        return SlowModel(
            clock,
            [
                reply(call("r1", "get_issue", key="WEB-3")),
                reply(text="WEB-3 is in progress."),
            ],
            forever=False,
        )

    (line,) = go([STATUS], tmp_path, "single_agent", factory, clock=clock)
    assert line["stop"] == "done"
    assert line["success"], line["failures"]
    assert line["resumes"] >= 1


def test_run_stops_resuming_after_max_resumes(tmp_path: Path) -> None:
    clock = JumpingClock()

    def factory(_: Scenario) -> ModelAdapter:
        return SlowModel(clock, [reply(call("r1", "get_issue", key="WEB-3"))], forever=True)

    (line,) = go([STATUS], tmp_path, "single_agent", factory, clock=clock)
    assert line["resumes"] == MAX_RESUMES
    assert not line["success"]
