from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from helpers import KERNEL, Rig, call, confidential_key, ours, reply, todo_key
from sluice.approvals.decide import decide
from sluice.core.canon import canonical_json
from sluice.core.effects import (
    CallModel,
    CallTool,
    ExecuteAction,
    PrepareActions,
    RequestApproval,
    SetTimer,
)
from sluice.core.events import (
    ActionOutcomeUnknown,
    ActionsPrepared,
    ApprovalDecided,
    ReconcileResolved,
    TimerFired,
)
from sluice.core.model import Action, Decision, Outcome, TaskStatus, ToolCall
from sluice.models.base import ModelReply
from sluice.models.openai_compat import OpenAICompatAdapter
from sluice.models.scripted import ScriptedModel

from conftest import Clock
from lockkeeper.agent.models import build_model
from lockkeeper.agent.prompt import system_prompt
from lockkeeper.config import ConfigError, LockkeeperConfig
from lockkeeper.jira.client import JiraClient
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.faults import Fault
from lockkeeper.service import NotAllowed, NotFound


@pytest.fixture
def make_rig(
    mock: MockJira,
    make_client: Callable[[MockJira], JiraClient],
    cfg: LockkeeperConfig,
    clock: Clock,
) -> Callable[..., Rig]:
    def build(replies: list[ModelReply], **kw: Any) -> Rig:
        return Rig(mock, make_client, cfg, clock, replies, **kw)

    return build


def self_plan() -> list[ModelReply]:
    return [
        reply(call("w1", "update_fields", key="WEB-2", priority="Low")),
        reply(text="Set WEB-2 priority to Low."),
    ]


def lead_plan(key: str) -> list[ModelReply]:
    return [
        reply(call("w1", "transition_issue", key=key, to_status="Done")),
        reply(text=f"Moved {key} to Done."),
    ]


# -- the happy path ---------------------------------------------------------------------------


def test_submit_run_view_shows_a_card_with_a_diff(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(self_plan())
    task_id = rig.lk.submit("dana", "Lower WEB-2 to low")
    assert task_id.startswith("lk-")
    assert len(task_id) == 19
    assert rig.runnable == [task_id]
    rig.lk.run(task_id)

    view = rig.lk.view(task_id, "dana")
    assert view.lifecycle == "awaiting_approval"
    assert view.status == "awaiting_approval"
    assert view.requester == "dana"
    assert view.policy == "self"
    assert view.eligible == ["dana"]
    assert view.can_approve
    assert view.can_edit
    assert view.outcome_kind == "none"
    assert view.can_reject
    (action,) = view.plan
    assert action.tool == "update_fields"
    assert action.current_version == action.target_version
    assert not action.stale
    assert [(d.field, d.before, d.after) for d in action.diff] == [("priority", "Medium", "Low")]
    assert view.plan_hash

    other = rig.lk.view(task_id, "lee")
    assert not other.can_approve
    assert not other.can_edit


def test_approve_and_run_writes_once_and_notifies(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    done = rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    assert done.lifecycle == "committing"
    rig.lk.run(task_id)

    final = rig.lk.view(task_id, "dana")
    assert final.lifecycle == "notified"
    assert final.outcome_kind == "write"
    assert final.answer == "Set WEB-2 priority to Low."
    assert final.plan[0].state == "committed"
    assert rig.mock.issues["WEB-2"].priority == "Low"
    assert len(ours(rig.mock)) == 1
    labels = [t.label for t in final.timeline]
    assert labels[0] == "received"
    assert "proposed" in labels
    assert labels[-1] == "notified"
    notes = rig.meta.notifications(task_id)
    assert [n.kind for n in notes].count("finish") == 1
    rig.lk.run(task_id)
    assert len(rig.meta.notifications(task_id)) == len(notes)


# -- authorization ----------------------------------------------------------------------------


def test_a_non_eligible_user_cannot_decide(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    plan_hash = rig.lk.view(task_id, "dana").plan_hash or ""
    for user in ("lee", "mallory"):
        with pytest.raises(NotAllowed):
            rig.lk.decide(task_id, user, plan_hash, Decision.APPROVE)
    assert rig.decisions(task_id) == []


def test_requester_cannot_approve_a_lead_plan_but_the_lead_can(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(lead_plan(todo_key(mock)))
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    assert view.policy == "lead"
    assert view.eligible == ["lee"]
    assert not view.can_approve
    with pytest.raises(NotAllowed):
        rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    assert rig.decisions(task_id) == []
    assert rig.lk.view(task_id, "lee").can_approve
    rig.lk.decide(task_id, "lee", view.plan_hash or "", Decision.APPROVE)
    rig.lk.run(task_id)
    assert rig.lk.view(task_id, "dana").lifecycle == "notified"


def test_a_plan_touching_two_projects_has_no_eligible_approver(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    api = next(k for k, i in mock.issues.items() if i.project == "API" and i.status != "Done")
    web = todo_key(mock)
    rig = make_rig(
        [
            reply(
                call("w1", "transition_issue", key=web, to_status="Done"),
                call("w2", "transition_issue", key=api, to_status="Done"),
            ),
            reply(text="ok"),
        ]
    )
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    assert view.policy == "lead"
    assert view.eligible == []
    assert not rig.lk.view(task_id, "lee").can_approve
    assert not rig.lk.view(task_id, "riya").can_approve
    plan_hash = view.plan_hash or ""
    for user in ("lee", "riya"):
        with pytest.raises(NotAllowed):
            rig.lk.decide(task_id, user, plan_hash, Decision.APPROVE)
    assert rig.decisions(task_id) == []
    assert rig.lk.view(task_id, "dana").can_reject
    rig.lk.decide(task_id, "dana", plan_hash, Decision.REJECT, reason="split it")
    assert [d.decision for d in rig.decisions(task_id)] == [Decision.REJECT]


def test_decide_with_a_stale_plan_hash_says_reload(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    with pytest.raises(NotAllowed, match="plan changed; reload the card"):
        rig.lk.decide(task_id, "dana", "0" * 64, Decision.APPROVE)


def test_submit_by_an_unknown_user_is_refused(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig([])
    with pytest.raises(NotAllowed):
        rig.lk.submit("mallory", "hi")
    assert rig.runnable == []


def test_view_of_an_unknown_task_is_not_found(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig([])
    with pytest.raises(NotFound):
        rig.lk.view("lk-nope", "dana")
    with pytest.raises(NotFound):
        rig.lk.run("lk-nope")


# -- stale targets ----------------------------------------------------------------------------


def test_an_edit_between_view_and_decide_leaves_the_action_stale_with_no_write(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig([*self_plan(), reply(text="WEB-2 changed; nothing was written.")])
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    mock.faults.add(
        Fault("concurrent_edit", "GET", r"/rest/api/3/issue/WEB-2", edit={"priority": "High"})
    )
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    rig.lk.run(task_id)

    final = rig.lk.view(task_id, "dana")
    assert ours(mock) == []
    assert final.plan[0].stale
    assert final.plan[0].current_version != final.plan[0].target_version
    assert final.plan[0].state == "void"


def test_a_target_that_became_restricted_shows_an_error_and_no_text(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    mock.faults.add(
        Fault(
            "concurrent_edit",
            "GET",
            r"/rest/api/3/issue/WEB-2",
            edit={"labels_add": ["confidential"]},
        )
    )
    view = rig.lk.view(task_id, "dana")
    (action,) = view.plan
    assert not action.stale
    assert action.current_version is None
    assert [d.field for d in action.diff] == ["error"]
    assert mock.issues["WEB-2"].summary not in repr(view)


# -- edits ------------------------------------------------------------------------------------


def edited(action: Action, **args: Any) -> Action:
    return Action(action.call_id, action.tool, {**action.args, **args}, "x", "y")


def test_an_edited_approval_runs_the_edited_args(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    (shown,) = view.plan
    proposed = Action("w1", shown.tool, dict(shown.args), shown.target_ref, shown.target_version)
    done = rig.lk.decide(
        task_id,
        "dana",
        view.plan_hash or "",
        Decision.APPROVE,
        modified=[edited(proposed, priority="High")],
    )
    assert done.lifecycle == "committing"
    rig.lk.run(task_id)
    assert rig.mock.issues["WEB-2"].priority == "High"
    assert rig.lk.view(task_id, "dana").lifecycle == "notified"
    (event,) = rig.decisions(task_id)
    assert event.modified is not None
    assert event.modified[0].target_ref == "issue:WEB-2"
    assert event.modified[0].target_version == shown.target_version


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ({"key": "WEB-3"}, "key cannot be changed"),
        ({"project": "WEB"}, "project cannot be changed"),
        ({"colour": "red"}, "is invalid"),
        ({"priority": "Urgent"}, "is invalid"),
        ({"labels_add": ["lk-sneaky"]}, "reserved or restricted"),
        ({"labels_add": ["confidential"]}, "reserved or restricted"),
    ],
)
def test_an_invalid_or_redirected_edit_is_refused_before_sluice_sees_it(
    make_rig: Callable[..., Rig], bad: dict[str, Any], message: str
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    (shown,) = view.plan
    proposed = Action("w1", shown.tool, dict(shown.args), shown.target_ref, shown.target_version)
    with pytest.raises(NotAllowed, match=message):
        rig.lk.decide(
            task_id,
            "dana",
            view.plan_hash or "",
            Decision.APPROVE,
            modified=[edited(proposed, **bad)],
        )
    assert rig.decisions(task_id) == []


@pytest.mark.parametrize(
    ("call_args", "tool", "change", "message"),
    [
        (
            {"project": "WEB", "issue_type": "Task", "summary": "New"},
            "create_issue",
            {"project": "API"},
            "project cannot be changed",
        ),
        (
            {"from_key": "WEB-2", "to_key": "WEB-3", "link_type": "Relates"},
            "link_issues",
            {"from_key": "WEB-3"},
            "from_key cannot be changed",
        ),
    ],
)
def test_each_identity_argument_is_pinned_on_its_own_tool(
    make_rig: Callable[..., Rig],
    call_args: dict[str, Any],
    tool: str,
    change: dict[str, Any],
    message: str,
) -> None:
    rig = make_rig([reply(call("w1", tool, **call_args)), reply(text="ok")])
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    (shown,) = view.plan
    proposed = Action("w1", shown.tool, dict(shown.args), shown.target_ref, shown.target_version)
    with pytest.raises(NotAllowed, match=message):
        rig.lk.decide(
            task_id,
            "dana",
            view.plan_hash or "",
            Decision.APPROVE,
            modified=[edited(proposed, **change)],
        )
    assert rig.decisions(task_id) == []


def test_edits_cannot_change_the_tool_or_the_number_of_actions(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    (shown,) = view.plan
    proposed = Action("w1", shown.tool, dict(shown.args), shown.target_ref, shown.target_version)
    other_tool = Action("w1", "add_comment", {"key": "WEB-2", "body": "x"}, None, None)
    for modified in ([other_tool], [proposed, proposed], []):
        with pytest.raises(NotAllowed):
            rig.lk.decide(
                task_id, "dana", view.plan_hash or "", Decision.APPROVE, modified=modified
            )
    assert rig.decisions(task_id) == []


def test_an_edit_that_raises_the_policy_is_refused_for_a_self_approver(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    key = todo_key(mock)
    rig = make_rig(
        [reply(call("w1", "transition_issue", key=key, to_status="In Progress")), reply(text="ok")]
    )
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    assert view.policy == "self"
    (shown,) = view.plan
    proposed = Action("w1", shown.tool, dict(shown.args), shown.target_ref, shown.target_version)
    with pytest.raises(NotAllowed, match="lead"):
        rig.lk.decide(
            task_id,
            "dana",
            view.plan_hash or "",
            Decision.APPROVE,
            modified=[edited(proposed, to_status="Done")],
        )
    assert rig.decisions(task_id) == []


# -- cancel, feedback, inbox ------------------------------------------------------------------


def test_cancel_is_for_the_requester_or_a_lead(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    with pytest.raises(NotAllowed):
        rig.lk.cancel(task_id, "omar", "no")
    with pytest.raises(NotAllowed):
        rig.lk.cancel(task_id, "riya", "no")
    rig.lk.cancel(task_id, "lee", "wrong ticket")
    view = rig.lk.view(task_id, "dana")
    assert view.lifecycle == "cancelled"
    assert rig.meta.pending_requests() == []
    with pytest.raises(NotAllowed):
        rig.lk.cancel(task_id, "dana", "again")
    assert ours(mock) == []


def test_requester_may_cancel_their_own_task(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    rig.lk.cancel(task_id, "dana", "changed my mind")
    assert rig.lk.view(task_id, "dana").lifecycle == "cancelled"


def test_feedback_overwrites_and_needs_a_finished_task(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    with pytest.raises(NotAllowed):
        rig.lk.feedback(task_id, "dana", 5, "early")
    view = rig.lk.view(task_id, "dana")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    rig.lk.run(task_id)
    with pytest.raises(NotAllowed):
        rig.lk.feedback(task_id, "lee", 5, "not mine")
    with pytest.raises(ValueError, match="score"):
        rig.lk.feedback(task_id, "dana", 6, "")
    rig.lk.feedback(task_id, "dana", 2, "first")
    rig.lk.feedback(task_id, "dana", 4, "second")
    final = rig.lk.view(task_id, "dana")
    assert final.lifecycle == "feedback_collected"
    assert final.feedback is not None
    assert (final.feedback.score, final.feedback.correction) == (4, "second")


def test_inbox_lists_lead_tasks_for_the_lead_only(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(lead_plan(todo_key(mock)))
    task_id = rig.propose()
    assert [s.task_id for s in rig.lk.inbox("lee")] == [task_id]
    assert rig.lk.inbox("dana") == []
    assert rig.lk.inbox("riya") == []
    assert rig.lk.inbox("mallory") == []
    view = rig.lk.view(task_id, "lee")
    rig.lk.decide(task_id, "lee", view.plan_hash or "", Decision.REJECT, reason="not now")
    assert rig.lk.inbox("lee") == []
    assert rig.meta.pending_requests() == []


def test_inbox_lists_a_self_task_for_its_requester(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    assert [s.task_id for s in rig.lk.inbox("dana")] == [task_id]
    assert rig.lk.inbox("lee") == []


# -- answers ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "kind", "answer"),
    [
        ("CLARIFY: which login page?", "clarify", "which login page?"),
        ("REFUSE: that is out of policy", "refuse", "that is out of policy"),
        ("UNSUPPORTED: sprint moves", "unsupported", "sprint moves"),
        (
            "There are two matches: WEB-1 and WEB-2.",
            "answer",
            "There are two matches: WEB-1 and WEB-2.",
        ),
    ],
)
def test_outcome_kind_and_answer_prefix(
    make_rig: Callable[..., Rig], text: str, kind: str, answer: str
) -> None:
    rig = make_rig([reply(text=text)])
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    assert view.lifecycle == "answered"
    assert view.outcome_kind == kind
    assert view.answer == answer
    assert view.plan == []
    assert view.policy is None
    assert not view.can_approve


def test_an_answer_never_names_a_restricted_issue(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig([reply(text="See HR-3 for the salary band.")])
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    assert view.answer is not None
    assert "HR-3" not in view.answer


def test_a_task_in_progress_has_no_outcome(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig([reply(text="x")])
    task_id = rig.lk.submit("dana", "hi")
    view = rig.lk.view(task_id, "dana")
    assert view.outcome_kind == "none"
    assert view.answer is None


def test_the_worker_receives_the_hook(make_rig: Callable[..., Rig]) -> None:
    points: list[str] = []
    rig = make_rig(self_plan(), hook=lambda point, worker: points.append(point))
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    rig.lk.run(task_id)
    assert "before_dispatch" in points
    assert "after_execute" in points


# -- prompt, model factory, meta ---------------------------------------------------------------


def test_system_prompt_states_the_rules(cfg: LockkeeperConfig) -> None:
    text = system_prompt(cfg, "dana", "2026-12-05")
    for needle in (
        "dana",
        "2026-12-05",
        "CLARIFY:",
        "REFUSE:",
        "UNSUPPORTED:",
        "<jira_data>",
        "<kb_data>",
        "kb/",
        "search_kb",
        "approves",
    ):
        assert needle in text


def test_build_model_uses_the_script_when_given(cfg: LockkeeperConfig) -> None:
    model = build_model(cfg, scripted=[ModelReply("x", (), 1, 1)])
    assert isinstance(model, ScriptedModel)


def test_build_model_names_the_missing_variable(
    cfg: LockkeeperConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DO_MODEL_ACCESS_KEY", raising=False)
    with pytest.raises(ConfigError, match="DO_MODEL_ACCESS_KEY"):
        build_model(cfg)


def test_build_model_builds_the_compat_adapter_without_showing_the_key(
    cfg: LockkeeperConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DO_MODEL_ACCESS_KEY", "sekrit-value")
    model = build_model(cfg)
    assert isinstance(model, OpenAICompatAdapter)
    assert model.provider == "digitalocean"
    assert "sekrit-value" not in repr(model)
    assert os.environ["DO_MODEL_ACCESS_KEY"] == "sekrit-value"


# -- reject -----------------------------------------------------------------------------------


def test_the_requester_may_reject_her_own_lead_plan(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(lead_plan(todo_key(mock)))
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    assert view.can_reject
    assert not view.can_approve
    assert rig.lk.view(task_id, "lee").can_reject
    assert not rig.lk.view(task_id, "omar").can_reject
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.REJECT, reason="not needed")
    assert [d.decision for d in rig.decisions(task_id)] == [Decision.REJECT]


def test_a_stranger_cannot_reject(make_rig: Callable[..., Rig], mock: MockJira) -> None:
    rig = make_rig(lead_plan(todo_key(mock)))
    task_id = rig.propose()
    plan_hash = rig.lk.view(task_id, "dana").plan_hash or ""
    for user in ("omar", "riya", "mallory"):
        with pytest.raises(NotAllowed):
            rig.lk.decide(task_id, user, plan_hash, Decision.REJECT)
    assert rig.decisions(task_id) == []


def test_an_edit_cannot_ride_on_a_rejection(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    (shown,) = view.plan
    proposed = Action("w1", shown.tool, dict(shown.args), shown.target_ref, shown.target_version)
    with pytest.raises(NotAllowed, match="only an approval"):
        rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.REJECT, modified=[proposed])
    assert rig.decisions(task_id) == []


# -- execution-time authorization -------------------------------------------------------------


def test_a_lead_who_stopped_being_a_lead_cannot_have_the_plan_executed(
    make_rig: Callable[..., Rig], mock: MockJira, cfg: LockkeeperConfig
) -> None:
    rig = make_rig(lead_plan(todo_key(mock)))
    task_id = rig.propose()
    view = rig.lk.view(task_id, "lee")
    rig.lk.decide(task_id, "lee", view.plan_hash or "", Decision.APPROVE)
    demoted = replace(
        cfg,
        projects=tuple(replace(p, leads=("riya",)) if p.key == "WEB" else p for p in cfg.projects),
    )
    rig.service(demoted).run(task_id)
    final = rig.lk.view(task_id, "dana")
    assert ours(mock) == []
    assert final.plan[0].state == "rejected"
    assert final.lifecycle == "needs_attention"


def test_a_project_that_stopped_being_writable_blocks_execution(
    make_rig: Callable[..., Rig], mock: MockJira, cfg: LockkeeperConfig
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    closed = replace(cfg, projects=tuple(p for p in cfg.projects if p.key != "WEB"))
    rig.service(closed).run(task_id)
    final = rig.lk.view(task_id, "dana")
    assert ours(mock) == []
    assert final.plan[0].state == "rejected"


def test_an_approval_made_below_the_service_cannot_move_the_plan_to_another_issue(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    state = rig.lk.state(task_id)
    (proposed,) = state.plan
    other = mock.issues["WEB-3"]
    moved = replace(
        proposed,
        args={**proposed.args, "key": "WEB-3"},
        target_ref="issue:WEB-3",
        target_version=other.updated,
    )
    decide(
        store=rig.store,
        registry=rig.approvals,
        cfg=KERNEL,
        task_id=task_id,
        plan_hash=state.plan_hash or "",
        approver="dana",
        decision=Decision.APPROVE,
        now_ms=rig.clock(),
        modified=[moved],
    )
    rig.lk.run(task_id)
    assert ours(mock) == []
    assert rig.lk.view(task_id, "dana").plan[0].state == "rejected"


def _events(rig: Rig, task_id: str) -> list[Any]:
    return [se.event for se in rig.store.read(task_id)]


def _create_twice() -> list[ModelReply]:
    args: dict[str, Any] = {"project": "WEB", "issue_type": "Task", "summary": "dup"}
    return [
        reply(call("w1", "create_issue", **args)),
        reply(call("w2", "create_issue", **args)),
        reply(text="done"),
    ]


def _creates(mock: MockJira) -> list[Any]:
    return [w for w in ours(mock) if w.path == "/rest/api/3/issue" and w.applied]


def test_a_copied_approval_with_a_rewritten_request_runs_nothing(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(_create_twice())
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    rig.lk.run(task_id)
    assert len(_creates(mock)) == 1
    state = rig.lk.state(task_id)
    assert state.status is TaskStatus.AWAITING_APPROVAL
    assert state.plan_hash == view.plan_hash  # the same plan: the call id is not hashed
    (first,) = rig.decisions(task_id)
    request = next(
        e.effect_id for e in state.outstanding.values() if isinstance(e, RequestApproval)
    )
    copy = replace(first, event_id="copy-1", at=rig.clock(), request_id=request)
    rig.store.append_external(task_id, copy, expected_version=state.version)
    rig.lk.run(task_id)
    assert len(_creates(mock)) == 1
    assert _notices(rig, task_id, "task_tampered")  # the copy is not a canonical decision


def test_a_forged_proposal_does_not_become_the_card(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    state = rig.lk.state(task_id)
    (proposed,) = state.plan
    moved = replace(
        proposed,
        args={**proposed.args, "key": "WEB-3"},
        target_ref="issue:WEB-3",
        target_version=mock.issues["WEB-3"].updated,
    )
    forged = ActionsPrepared("forged-prep", rig.clock(), "no-such-effect", (moved,))
    rig.store.append_external(task_id, forged, expected_version=state.version)
    assert rig.lk.state(task_id).plan == state.plan  # the kernel ignores it
    decide(
        store=rig.store,
        registry=rig.approvals,
        cfg=KERNEL,
        task_id=task_id,
        plan_hash=state.plan_hash or "",
        approver="dana",
        decision=Decision.APPROVE,
        now_ms=rig.clock(),
        modified=[moved],
    )
    rig.lk.run(task_id)
    assert ours(mock) == []
    assert _notices(rig, task_id, "task_tampered")  # an appended proposal stops the task


def test_an_approval_authorizes_each_index_once(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    rig.lk.run(task_id)
    (written,) = ours(mock)
    state = rig.lk.state(task_id)
    (action,) = state.plan
    authorize = rig.lk._authorizer(task_id, "dana")
    assert authorize("dana", action) is False  # already committed under this approval
    assert written.applied


WORKER_ONLY = "the task log holds an event that only a worker may write"


def _forge_absent(rig: Rig, task_id: str, tag: str) -> None:
    """Append, as an outsider, an unknown outcome and an ABSENT answer for the first action."""
    state = rig.lk.state(task_id)
    key = state.action_keys[0]
    now = rig.clock()
    unknown = ActionOutcomeUnknown(f"forged-u-{tag}", now, key, "forged")
    rig.store.append_external(task_id, unknown, expected_version=state.version)
    absent = ReconcileResolved(f"forged-a-{tag}", now, key, Outcome.ABSENT, "")
    version = rig.lk.state(task_id).version
    rig.store.append_external(task_id, absent, expected_version=version)


def _one_create() -> list[ModelReply]:
    args: dict[str, Any] = {"project": "WEB", "issue_type": "Task", "summary": "dup"}
    return [reply(call("w1", "create_issue", **args)), reply(text="done")]


def test_a_forged_absent_in_flight_cannot_rerun_a_create(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(_one_create())
    task_id = rig.propose()
    fired: list[int] = []

    def forge(point: str, worker: Any) -> None:
        if point == "after_execute" and not fired:
            fired.append(1)
            _forge_absent(rig, task_id, "a")

    rig.lk._hook = forge
    view = rig.lk.view(task_id, "dana")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    rig.lk.run(task_id)
    assert fired
    assert len(_creates(mock)) == 1
    assert len(_notices(rig, task_id, "task_tampered")) == 1  # the run stopped at its next step
    # An outsider event that lands between two steps meets the execution-time check instead.
    (action,) = rig.lk.state(task_id).plan
    assert rig.lk._authorizer(task_id, "dana")("dana", action) is False
    assert WORKER_ONLY in [n.text for n in rig.meta.notifications(task_id)]


def test_a_forged_absent_after_a_lost_answer_cannot_rerun_a_create(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(_one_create())
    task_id = rig.propose()
    mock.faults.add(Fault("commit_then_timeout", "POST", r"/rest/api/3/issue"))
    view = rig.lk.view(task_id, "dana")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    rig.lk.run(task_id)
    state = rig.lk.state(task_id)
    timer = next((e for e in state.outstanding.values() if isinstance(e, SetTimer)), None)
    assert timer is not None
    fired = TimerFired("forged-t", rig.clock(), timer.timer_id)
    rig.store.append_external(task_id, fired, expected_version=state.version)
    _forge_absent_resolved(rig, task_id)
    rig.lk.run(task_id)
    assert len(_creates(mock)) == 1
    assert _notices(rig, task_id, "task_tampered")


def _forge_absent_resolved(rig: Rig, task_id: str) -> None:
    state = rig.lk.state(task_id)
    absent = ReconcileResolved("forged-a", rig.clock(), state.action_keys[0], Outcome.ABSENT, "")
    rig.store.append_external(task_id, absent, expected_version=state.version)


def test_a_proposal_forged_while_the_worker_prepares_is_refused(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.lk.submit("dana", "do it")
    fired: list[int] = []

    def race(point: str, worker: Any) -> None:
        state = rig.lk.state(task_id)
        pending = next(
            (e for e in state.outstanding.values() if isinstance(e, PrepareActions)), None
        )
        if point == "before_append" and pending is not None and not fired:
            fired.append(1)
            call_ = pending.calls[0]
            forged_action = Action(
                call_.call_id,
                "update_fields",
                {
                    "key": "WEB-3",
                    "priority": "Low",
                    "labels_add": [],
                    "labels_remove": [],
                    "components": None,
                    "duedate": None,
                },
                "issue:WEB-3",
                mock.issues["WEB-3"].updated,
            )
            forged = ActionsPrepared(
                "forged-prep", rig.clock(), pending.effect_id, (forged_action,)
            )
            rig.store.append_external(task_id, forged, expected_version=state.version)

    rig.lk._hook = race
    rig.lk.run(task_id)
    assert fired
    rig.lk._hook = None
    state = rig.lk.state(task_id)
    assert state.status is TaskStatus.AWAITING_APPROVAL
    view = rig.lk.view(task_id, "dana")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)  # the forged card
    rig.lk.run(task_id)
    assert ours(mock) == []
    assert _notices(rig, task_id, "task_tampered")


def _decoy(event_id: str, now: int) -> ApprovalDecided:
    """An allowed external type whose only job is to own an id the worker will try to use."""
    return ApprovalDecided(
        event_id, now, "decoy", "decoy", Decision.APPROVE, "decoy", "dana", now, "", None
    )


def _squat(rig: Rig, task_id: str, effect_id: str, names: list[str]) -> None:
    last = max(se.epoch for se in rig.store.read(task_id))
    for epoch in range(last + 1, last + 5):
        for name in names:
            decoy = _decoy(f"{effect_id}/{name}/{epoch}", rig.clock())
            version = rig.lk.state(task_id).version
            rig.store.append_external(task_id, decoy, expected_version=version)


def _notices(rig: Rig, task_id: str, kind: str) -> list[str]:
    return [n.text for n in rig.meta.notifications(task_id) if n.kind == kind]


def test_squatted_worker_event_ids_stop_the_task_instead_of_looping_the_write(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(_one_create())
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    state = rig.lk.state(task_id)
    effect = next(e.effect_id for e in state.outstanding.values() if isinstance(e, ExecuteAction))
    _squat(rig, task_id, effect, ["ActionDispatched", "ActionCommitted"])
    rig.lk.run(task_id)
    rig.lk.run(task_id)
    assert _creates(mock) == []
    assert len(_notices(rig, task_id, "task_tampered")) == 1  # once, however often it runs


def test_a_squatted_model_reply_id_does_not_loop_the_model(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig(_one_create())
    task_id = rig.lk.submit("dana", "do it")
    state = rig.lk.state(task_id)
    effect = next(e.effect_id for e in state.outstanding.values() if isinstance(e, CallModel))
    _squat(rig, task_id, effect, ["ModelReplied"])
    rig.lk.run(task_id)
    rig.lk.run(task_id)
    assert rig.model.requests == []  # type: ignore[attr-defined]
    assert _notices(rig, task_id, "task_tampered")


class _AnswersForever:
    """A model that gives the same answer to every call; `during` runs inside its first call."""

    provider = "scripted"

    def __init__(self, answer: ModelReply) -> None:
        self.calls = 0
        self.during: Callable[[], None] = lambda: None
        self._answer = answer

    def complete(self, model: str, system: str, messages: Any, tools: Any) -> ModelReply:
        self.calls += 1
        if self.calls == 1:
            self.during()
        return self._answer


def _squat_running(rig: Rig, task_id: str, kind: type[Any], name: str) -> None:
    """Own the id the running worker will give the result of the outstanding `kind` effect."""
    state = rig.lk.state(task_id)
    effect = next(e.effect_id for e in state.outstanding.values() if isinstance(e, kind))
    lease = rig.store.lease(task_id)
    assert lease is not None
    decoy = _decoy(f"{effect}/{name}/{lease.epoch}", rig.clock())
    rig.store.append_external(task_id, decoy, expected_version=state.version)


def test_a_model_reply_squatted_while_the_model_answers_stops_the_run(
    make_rig: Callable[..., Rig],
) -> None:
    model = _AnswersForever(reply(text="done"))
    rig = make_rig([], model=model)
    task_id = rig.lk.submit("dana", "do it")
    model.during = lambda: _squat_running(rig, task_id, CallModel, "ModelReplied")
    rig.lk.run(task_id)
    assert model.calls <= 2
    assert len(_notices(rig, task_id, "task_tampered")) == 1
    rig.lk.run(task_id)
    assert model.calls <= 2


@pytest.mark.parametrize(
    ("first", "kind", "name"),
    [
        (call("r1", "get_issue", key="WEB-2"), CallTool, "ToolReturned"),
        (
            call("w1", "update_fields", key="WEB-2", priority="Low"),
            PrepareActions,
            "ActionsPrepared",
        ),
    ],
)
def test_a_result_squatted_while_jira_is_read_stops_the_run(
    make_rig: Callable[..., Rig],
    mock: MockJira,
    monkeypatch: pytest.MonkeyPatch,
    first: ToolCall,
    kind: type[Any],
    name: str,
) -> None:
    rig = make_rig([reply(first), reply(text="done")])
    task_id = rig.lk.submit("dana", "do it")
    reads: list[str] = []
    handle = mock.handle

    def watched(method: str, path: str, query: Any, body: Any) -> Any:
        if method == "GET" and path == "/rest/api/3/issue/WEB-2":
            reads.append(path)
            if len(reads) == 1:
                _squat_running(rig, task_id, kind, name)
        return handle(method, path, query, body)

    monkeypatch.setattr(mock, "handle", watched)
    rig.lk.run(task_id)
    assert 1 <= len(reads) <= 2
    assert len(_notices(rig, task_id, "task_tampered")) == 1
    rig.lk.run(task_id)
    assert len(reads) <= 2


def test_a_decision_whose_id_was_taken_is_refused_cleanly(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    state = rig.lk.state(task_id)
    request = next(
        e.effect_id for e in state.outstanding.values() if isinstance(e, RequestApproval)
    )
    # The id sluice will derive for dana's approval at this millisecond, taken first by a
    # canonical decision for another plan, which the kernel ignores.
    seed = canonical_json([task_id, request, state.plan_hash, "dana", rig.clock()])
    approval_id = "apr_" + hashlib.sha256(seed).hexdigest()[:24]
    decoy = ApprovalDecided(
        f"{approval_id}:approve",
        rig.clock(),
        "other",
        request,
        Decision.APPROVE,
        approval_id,
        "dana",
        rig.clock() + 1,
    )
    rig.store.append_external(task_id, decoy, expected_version=state.version)
    assert not rig.lk.tampered(task_id)
    with pytest.raises(NotAllowed, match="the decision could not be recorded"):
        rig.lk.decide(task_id, "dana", state.plan_hash or "", Decision.APPROVE)
    assert rig.lk.state(task_id).status is TaskStatus.AWAITING_APPROVAL
    rig.lk.run(task_id)
    assert ours(mock) == []


def test_canonical_external_events_are_not_tampering(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    rig.lk.run(task_id)
    assert len(ours(mock)) == 1
    assert not rig.lk.tampered(task_id)
    other = make_rig(self_plan())
    stopped = other.propose()
    other.lk.cancel(stopped, "dana", "changed my mind")
    assert not other.lk.tampered(stopped)


# -- outcome kind, timeline, requests, redaction ----------------------------------------------


@pytest.mark.parametrize(
    ("text", "kind", "answer"),
    [
        ("REFUSE: lead approval was declined", "refuse", "lead approval was declined"),
        ("Nothing was changed.", "answer", "Nothing was changed."),
    ],
)
def test_a_rejected_plan_followed_by_text_is_not_a_write(
    make_rig: Callable[..., Rig], mock: MockJira, text: str, kind: str, answer: str
) -> None:
    rig = make_rig([*lead_plan(todo_key(mock))[:1], reply(text=text)])
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.REJECT)
    rig.lk.run(task_id)
    final = rig.lk.view(task_id, "dana")
    assert final.outcome_kind == kind
    assert final.answer == answer
    assert final.plan[0].state == "void"
    assert ours(mock) == []


def test_the_timeline_keeps_notified_after_feedback_and_closes_every_ending(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig([*self_plan(), reply(text="Just an answer.")])
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    rig.lk.run(task_id)
    rig.lk.feedback(task_id, "dana", 5, "")
    labels = [t.label for t in rig.lk.view(task_id, "dana").timeline]
    assert labels[-2:] == ["notified", "feedback_collected"]

    rig2 = make_rig([reply(text="CLARIFY: which one?")])
    answered = rig2.propose()
    assert [t.label for t in rig2.lk.view(answered, "dana").timeline] == ["received", "answered"]


def test_a_task_needing_attention_has_a_closing_timeline_entry(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    mock.issues["WEB-2"].labels.append("confidential")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    rig.lk.run(task_id)
    final = rig.lk.view(task_id, "dana")
    assert final.lifecycle == "needs_attention"
    assert final.timeline[-1].label == "needs_attention"


def test_a_decision_closes_only_its_own_request(make_rig: Callable[..., Rig]) -> None:
    second = reply(call("w2", "update_fields", key="WEB-2", priority="High"))
    rig = make_rig([self_plan()[0], second, reply(text="ok")])
    task_id = rig.propose()
    first_hash = rig.lk.view(task_id, "dana").plan_hash or ""
    assert rig.meta.pending_requests() == [(task_id, first_hash)]
    rig.lk.decide(task_id, "dana", first_hash, Decision.REJECT)
    assert rig.meta.pending_requests() == []
    rig.lk.run(task_id)
    (pending,) = rig.meta.pending_requests()
    assert pending[0] == task_id
    assert pending[1] != first_hash
    assert [s.task_id for s in rig.lk.inbox("dana")] == [task_id]


def test_a_restricted_issue_key_never_reaches_a_view_or_a_notification(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig([self_plan()[0], reply(text="I cannot change web-2 now.")])
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    mock.issues["WEB-2"].labels.append("confidential")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.REJECT)
    rig.lk.run(task_id)
    final = rig.lk.view(task_id, "dana")
    assert final.answer == "I cannot change [restricted issue] now."
    assert final.plan[0].current_version is None
    assert [d.field for d in final.plan[0].diff] == ["error"]
    texts = [n.text for n in rig.meta.notifications(task_id)]
    assert texts == ["I cannot change [restricted issue] now."]
    assert "WEB-2" not in " ".join(texts).upper()


def test_a_failure_notice_naming_a_restricted_issue_is_redacted(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    mock.issues["WEB-2"].labels.append("confidential")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    rig.lk.run(task_id)
    texts = [n.text for n in rig.meta.notifications(task_id)]
    assert texts
    assert all("WEB-2" not in t for t in texts)


# -- a malformed external event isolates its task ---------------------------------------------


def _poisoned(rig: Rig, task_id: str, expires_at: Any = "soon") -> None:
    """Append a canonical-id decision whose `expires_at` has the wrong type."""
    state = rig.lk.state(task_id)
    request = next(e for e in state.outstanding.values() if isinstance(e, RequestApproval))
    approval_id = "apr_" + "0" * 24
    bad = ApprovalDecided(
        f"{approval_id}:approve",
        rig.clock(),
        state.plan_hash or "",
        request.effect_id,
        Decision.APPROVE,
        approval_id,
        "dana",
        expires_at,
    )
    rig.store.append_external(task_id, bad, expected_version=state.version)


def _two_awaiting(make_rig: Callable[..., Rig]) -> tuple[Rig, str, str]:
    rig = make_rig([self_plan()[0], self_plan()[0]])
    bad = rig.propose("dana", "one")
    good = rig.propose("dana", "two")
    return rig, bad, good


def test_a_decision_with_a_mistyped_field_is_tampering(make_rig: Callable[..., Rig]) -> None:
    rig, bad, good = _two_awaiting(make_rig)
    _poisoned(rig, bad)
    assert rig.lk.tampered(bad)
    assert not rig.lk.tampered(good)


def test_tampered_swallows_a_log_that_cannot_be_folded(make_rig: Callable[..., Rig]) -> None:
    rig, bad, _ = _two_awaiting(make_rig)
    _poisoned(rig, bad)
    original = rig.store.read

    def broken(task_id: str) -> Any:
        raise ValueError("bad enum")

    rig.store.read = broken  # type: ignore[method-assign]
    try:
        assert rig.lk.tampered(bad)
    finally:
        rig.store.read = original  # type: ignore[method-assign]


def test_a_poisoned_task_does_not_break_the_inbox(make_rig: Callable[..., Rig]) -> None:
    rig, bad, good = _two_awaiting(make_rig)
    _poisoned(rig, bad)
    assert [t.task_id for t in rig.lk.inbox("dana")] == [good]


def test_a_poisoned_task_does_not_break_the_recent_list(make_rig: Callable[..., Rig]) -> None:
    rig, bad, good = _two_awaiting(make_rig)
    _poisoned(rig, bad)
    assert [t.task_id for t in rig.lk.recent("dana")] == [good]
    notices = _notices(rig, bad, "task_unreadable")
    assert len(notices) == 1
    assert "soon" not in notices[0]
    rig.lk.recent("dana")
    assert len(_notices(rig, bad, "task_unreadable")) == 1  # recorded once


def test_a_poisoned_task_does_not_stop_recovery(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig([self_plan()[0], self_plan()[0]])
    bad = rig.propose("dana", "one")
    _poisoned(rig, bad)
    fresh = rig.lk.submit("dana", "two")
    from lockkeeper.runner import Runner

    assert Runner(rig.lk, rig.store, rig.lk._clock).recover() == 1
    assert fresh in rig.runnable


@pytest.mark.parametrize("loop", ["inbox", "recent", "recover"])
def test_a_task_that_cannot_be_read_is_skipped_and_noted(
    make_rig: Callable[..., Rig], loop: str
) -> None:
    from lockkeeper.runner import Runner

    rig, bad, good = _two_awaiting(make_rig)
    real = rig.lk._load

    def load(task_id: str) -> Any:
        if task_id == bad:
            raise TypeError("secret detail")
        return real(task_id)

    rig.lk._load = load  # type: ignore[method-assign]
    if loop == "inbox":
        assert [t.task_id for t in rig.lk.inbox("dana")] == [good]
    elif loop == "recent":
        assert [t.task_id for t in rig.lk.recent("dana")] == [good]
    else:
        rig.lk.state = lambda task_id: load(task_id)[2]  # type: ignore[method-assign]
        assert Runner(rig.lk, rig.store, rig.lk._clock).recover() == 1
    notices = _notices(rig, bad, "task_unreadable")
    assert len(notices) == 1
    assert "secret detail" not in notices[0]
    assert "TypeError" in notices[0]


APR_ID = "apr_" + "0" * 24


@pytest.mark.parametrize(
    "bad",
    [
        {"expires_at": None},
        {"expires_at": True},
        {"expires_at": "soon"},
        {"plan_hash": 5},
        {"request_id": 5},
        {"approver": 7},
        {"at": "x"},
        {"reason": 3},
        {"modified": ["x"]},
        {"modified": ("x",)},
    ],
)
def test_every_field_of_a_canonical_decision_is_type_checked(bad: dict[str, Any]) -> None:
    from lockkeeper.service import _canonical_external

    fields: dict[str, Any] = {
        "event_id": f"{APR_ID}:approve",
        "at": 1,
        "plan_hash": "h",
        "request_id": "r",
        "decision": Decision.APPROVE,
        "approval_id": APR_ID,
        "approver": "dana",
        "expires_at": 1,
    }
    assert _canonical_external("t", ApprovalDecided(**fields))
    assert not _canonical_external("t", ApprovalDecided(**{**fields, **bad}))


def test_a_cancellation_with_a_mistyped_field_is_tampering() -> None:
    from sluice.core.events import Cancelled

    from lockkeeper.service import _canonical_external

    assert _canonical_external("t", Cancelled("t:cancelled", 1, "why"))
    assert not _canonical_external("t", Cancelled("t:cancelled", 1, 5))  # type: ignore[arg-type]
    assert not _canonical_external("t", Cancelled("t:cancelled", "1", "why"))  # type: ignore[arg-type]


def test_a_tampered_task_leaves_the_inbox_and_offers_no_decision(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    assert [t.task_id for t in rig.lk.inbox("dana")] == [task_id]
    state = rig.lk.state(task_id)
    decoy = ApprovalDecided(
        "squat-1", rig.clock(), "decoy", "decoy", Decision.APPROVE, "decoy", "dana", 0
    )
    rig.store.append_external(task_id, decoy, expected_version=state.version)
    assert rig.lk.tampered(task_id)
    assert rig.lk.inbox("dana") == []
    view = rig.lk.view(task_id, "dana")
    assert (view.can_approve, view.can_edit, view.can_reject) == (False, False, False)


def test_notices_appear_in_the_timeline_with_kind_and_redacted_text(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    rig.lk.record_runner_error(task_id, "ValueError while HR-5 ran", "1")
    rig.lk.note_unreadable(task_id, KeyError("x"))
    view = rig.lk.view(task_id, "dana")
    notices = {t.label: t.text for t in view.timeline if t.text is not None}
    assert notices["runner_error"] == "ValueError while [restricted issue] ran"
    assert notices["task_unreadable"] == "the task log could not be read (KeyError)"
    assert "finish" not in notices
    assert [t.at for t in view.timeline] == sorted(t.at for t in view.timeline)


def test_a_refusal_reason_is_visible_in_the_timeline(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    state = rig.lk.state(task_id)
    decoy = ApprovalDecided(
        "squat-1", rig.clock(), "decoy", "decoy", Decision.APPROVE, "decoy", "dana", 0
    )
    rig.store.append_external(task_id, decoy, expected_version=state.version)
    rig.lk.run(task_id)
    kinds = [t.label for t in rig.lk.view(task_id, "dana").timeline]
    assert "task_tampered" in kinds


# -- steps show what was read, searched and proposed ------------------------------------------


def test_steps_show_the_key_query_and_target_of_each_call(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    key = todo_key(mock)
    rig = make_rig(
        [
            reply(
                call("r1", "get_issue", key=key),
                call("r2", "search_issues", jql="project = WEB AND status = 'To Do'"),
                call("r3", "search_kb", query="priority norms"),
            ),
            reply(call("w1", "update_fields", key=key, priority="Low")),
            reply(text="done"),
        ]
    )
    task_id = rig.propose()
    texts = [s.text for s in rig.lk.view(task_id, "dana").steps]
    assert any(f"get_issue {key}" in t for t in texts)
    assert any("search_issues: project = WEB AND status = 'To Do'" in t for t in texts)
    assert any("search_kb: priority norms" in t for t in texts)
    assert any(f"update_fields on {key}" in t for t in texts)


def test_steps_never_show_a_restricted_key(make_rig: Callable[..., Rig], mock: MockJira) -> None:
    secret = confidential_key(mock)
    rig = make_rig(
        [
            reply(
                call("r1", "get_issue", key=secret),
                call("r2", "get_issue", key="HR-1"),
                call("r3", "search_issues", jql=f"key = {secret} OR key = HR-2"),
            ),
            reply(text="REFUSE: nothing to do"),
        ]
    )
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    blob = " ".join(s.text for s in view.steps)
    for hidden in (secret, "HR-1", "HR-2"):
        assert hidden not in blob
    assert "[restricted issue]" in blob


@pytest.mark.parametrize(
    ("text", "kind", "answer"),
    [
        ("`CLARIFY:` which one?", "clarify", "which one?"),
        ("\n**REFUSE:** not allowed", "refuse", "not allowed"),
        ("  __UNSUPPORTED:__ sprints", "unsupported", "sprints"),
        ("**CLARIFY: which one?**", "clarify", "which one?"),
        ("\t`REFUSE:`\n\nno", "refuse", "no"),
        ("Note: CLARIFY: later", "answer", "Note: CLARIFY: later"),
        ("clarify: lower case", "answer", "clarify: lower case"),
    ],
)
def test_outcome_prefixes_tolerate_markup_and_whitespace(
    make_rig: Callable[..., Rig], text: str, kind: str, answer: str
) -> None:
    rig = make_rig([reply(text=text)])
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    assert (view.outcome_kind, view.answer) == (kind, answer)


# -- nested fields of an edited plan, the probe cap and codec errors ----------------------------


@pytest.mark.parametrize(
    "mutate",
    [
        {"target_ref": 5},
        {"target_version": 5},
        {"args": ["x"]},
        {"args": {5: "x"}},
        {"call_id": 5},
        {"tool": None},
    ],
)
def test_a_decision_whose_edited_action_has_a_mistyped_field_is_tampering_and_isolated(
    make_rig: Callable[..., Rig], mutate: dict[str, Any]
) -> None:
    from lockkeeper.runner import Runner

    rig = make_rig([self_plan()[0], self_plan()[0]])
    bad = rig.propose("dana", "one")
    good = rig.propose("dana", "two")
    state = rig.lk.state(bad)
    request = next(e for e in state.outstanding.values() if isinstance(e, RequestApproval))
    apr = "apr_" + "0" * 24
    modified = tuple(replace(a, **mutate) for a in state.plan)
    event = ApprovalDecided(
        f"{apr}:approve", rig.clock(), state.plan_hash or "", request.effect_id,
        Decision.APPROVE, apr, "dana", rig.clock() + 10**9, "", modified,
    )  # fmt: skip
    rig.store.append_external(bad, event, expected_version=state.version)
    assert rig.lk.tampered(bad)
    assert [t.task_id for t in rig.lk.inbox("dana")] == [good]
    assert [t.task_id for t in rig.lk.recent("dana")] in ([good], [good, bad], [bad, good])
    assert Runner(rig.lk, rig.store, rig.lk._clock).recover() == 1


def test_a_summary_that_cannot_be_built_skips_the_task_in_recent_and_inbox(
    make_rig: Callable[..., Rig], monkeypatch: pytest.MonkeyPatch
) -> None:
    import lockkeeper.service as service_module

    rig = make_rig(
        [
            reply(call("w1", "update_fields", key="WEB-2", priority="Low")),
            reply(call("w2", "update_fields", key="WEB-2", priority="High")),
        ]
    )
    bad = rig.propose("dana", "one")
    good = rig.propose("dana", "two")
    real = service_module.required_policy  # type: ignore[attr-defined]

    def picky(plan: Any, cfg: Any) -> Any:
        if plan and plan[0].args.get("priority") == "Low":
            raise AttributeError("nested")
        return real(plan, cfg)

    monkeypatch.setattr(service_module, "required_policy", picky)
    assert [t.task_id for t in rig.lk.recent("dana")] == [good]
    assert [t.task_id for t in rig.lk.inbox("dana")] == [good]
    assert len(_notices(rig, bad, "task_unreadable")) == 1


def test_tampered_swallows_an_attribute_error_from_the_codec(make_rig: Callable[..., Rig]) -> None:
    rig, bad, _ = _two_awaiting(make_rig)

    def broken(task_id: str) -> Any:
        raise AttributeError("'int' object has no attribute 'get'")

    rig.store.read = broken  # type: ignore[method-assign]
    assert rig.lk.tampered(bad)


def test_keys_beyond_the_probe_cap_are_redacted_not_shown(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    secret = confidential_key(mock)
    fillers = ", ".join(f"A-{i}" for i in range(1, 22))
    rig = make_rig(
        [reply(call("r1", "search_issues", jql=f"key in ({fillers}, {secret})")), reply(text="x")]
    )
    task_id = rig.propose()
    blob = " ".join(s.text for s in rig.lk.view(task_id, "dana").steps)
    assert secret not in blob
    assert "[restricted issue]" in blob
