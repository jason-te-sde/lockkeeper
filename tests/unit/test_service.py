from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from helpers import ours, todo_key
from sluice.approvals.records import MemoryApprovals
from sluice.core.config import KernelConfig
from sluice.core.events import ApprovalDecided
from sluice.core.model import Action, Decision, ToolCall
from sluice.models.base import ModelReply
from sluice.models.openai_compat import OpenAICompatAdapter
from sluice.models.scripted import ScriptedModel
from sluice.store.memory import MemoryStore

from conftest import Clock
from lockkeeper.agent.models import build_model
from lockkeeper.agent.prompt import system_prompt
from lockkeeper.config import ConfigError, LockkeeperConfig
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.gateway import JiraGateway
from lockkeeper.kb import KnowledgeBase
from lockkeeper.meta import MemoryMeta, TaskMeta
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.faults import Fault
from lockkeeper.service import Lockkeeper, NotAllowed, NotFound

KB_DIR = Path(__file__).resolve().parents[2] / "kb"
KERNEL = KernelConfig(binding_key=b"k" * 32, execute_timeout_ms=20_000)


class Now:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock

    def now_ms(self) -> int:
        return self._clock()


def call(call_id: str, tool: str, **args: Any) -> ToolCall:
    return ToolCall(call_id, tool, args)


def reply(*calls: ToolCall, text: str = "") -> ModelReply:
    return ModelReply(text, calls, 10, 5)


class Rig:
    def __init__(
        self,
        mock: MockJira,
        make_client: Callable[[MockJira], JiraClient],
        cfg: LockkeeperConfig,
        clock: Clock,
        replies: list[ModelReply],
        hook: Callable[[str, Any], None] | None = None,
    ) -> None:
        self.mock = mock
        self.clock = clock
        self.store = MemoryStore()
        self.meta = MemoryMeta()
        self.model = ScriptedModel(replies)
        self.runnable: list[str] = []
        gateway = JiraGateway(make_client(mock), cfg, write_client=make_client(mock))
        self.lk = Lockkeeper(
            cfg=cfg,
            kernel=KERNEL,
            store=self.store,
            approvals=MemoryApprovals(),
            meta=self.meta,
            gateway=gateway,
            kb=KnowledgeBase.load(KB_DIR),
            model=self.model,
            clock=Now(clock),
            on_runnable=self.runnable.append,
            hook=hook,
        )

    def propose(self, requester: str = "dana", request: str = "do it") -> str:
        task_id = self.lk.submit(requester, request)
        self.lk.run(task_id)
        return task_id

    def decisions(self, task_id: str) -> list[ApprovalDecided]:
        return [
            se.event for se in self.store.read(task_id) if isinstance(se.event, ApprovalDecided)
        ]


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
    assert view.outcome_kind == "write"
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
    "bad",
    [
        {"key": "WEB-3"},
        {"project": "WEB"},
        {"colour": "red"},
        {"priority": "Urgent"},
        {"labels_add": ["lk-sneaky"]},
    ],
)
def test_an_invalid_or_redirected_edit_is_refused_before_sluice_sees_it(
    make_rig: Callable[..., Rig], bad: dict[str, Any]
) -> None:
    rig = make_rig(self_plan())
    task_id = rig.propose()
    view = rig.lk.view(task_id, "dana")
    (shown,) = view.plan
    proposed = Action("w1", shown.tool, dict(shown.args), shown.target_ref, shown.target_version)
    with pytest.raises(NotAllowed):
        rig.lk.decide(
            task_id,
            "dana",
            view.plan_hash or "",
            Decision.APPROVE,
            modified=[edited(proposed, **bad)],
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


def test_memory_meta_is_idempotent() -> None:
    meta = MemoryMeta()
    meta.add_task(TaskMeta("t1", "dana", "req", 1))
    assert meta.task("t1") == TaskMeta("t1", "dana", "req", 1)
    assert meta.task("nope") is None
    assert [m.task_id for m in meta.tasks()] == ["t1"]
    meta.open_request("t1", "e1", "h1", 5)
    meta.open_request("t1", "e1", "h1", 6)
    assert meta.pending_requests() == [("t1", "h1")]
    meta.close_requests("t1", 7)
    meta.close_requests("t1", 8)
    meta.open_request("t1", "e1", "h1", 9)
    assert meta.pending_requests() == []
    meta.add_notification("n1", "t1", "finish", "done", 10)
    meta.add_notification("n1", "t1", "finish", "done", 11)
    assert len(meta.notifications("t1")) == 1
    assert meta.feedback("t1") is None
    meta.set_feedback("t1", "dana", 3, "a", 12)
    meta.set_feedback("t1", "dana", 5, "b", 13)
    fb = meta.feedback("t1")
    assert fb is not None
    assert (fb.score, fb.correction, fb.at) == (5, "b", 13)
