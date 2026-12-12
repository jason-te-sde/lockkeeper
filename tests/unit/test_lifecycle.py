from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel
from sluice.approvals.decide import decide
from sluice.approvals.records import MemoryApprovals
from sluice.core.config import KernelConfig
from sluice.core.effects import Finish, Notify, RequestApproval
from sluice.core.events import Cancelled, Event, Submitted
from sluice.core.model import JSON, Action, Decision, ToolCall
from sluice.core.state import TaskState
from sluice.core.step import fold
from sluice.models.base import ModelReply
from sluice.models.scripted import ScriptedModel
from sluice.tools import (
    OutcomeUnknown,
    ReconcileResult,
    StillUnknown,
    ToolRegistry,
    tool,
)
from sluice.worker.pump import Worker

from direct_store import DirectWriteStore
from lockkeeper.lifecycle import lifecycle

TASK = "t-1"
KERNEL = KernelConfig(binding_key=b"k" * 32, execute_timeout_ms=20_000)


class Args(BaseModel):
    ref: str


@tool(level="read", name="peek")
def peek(args: Args) -> str:
    """Read one thing."""
    return f"{args.ref} is fine"


@tool(level="write", name="poke")
class Poke:
    """Write one thing."""

    Args = Args
    unknown = False

    def target(self, args: dict[str, JSON]) -> str | None:
        return f"thing:{args['ref']}"

    def read_version(self, target_ref: str) -> str | None:
        return "1"

    def execute(self, action: Action, key: str) -> str:
        if self.unknown:
            raise OutcomeUnknown("no answer")
        return "poked"

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        return StillUnknown()


class Now:
    def __init__(self) -> None:
        self.now = 1_000_000

    def now_ms(self) -> int:
        return self.now


class Sink:
    def request(self, task_id: str, effect: RequestApproval) -> None:
        return None

    def notify(self, task_id: str, effect: Notify | Finish) -> None:
        return None


def write_call() -> ToolCall:
    return ToolCall("w1", "poke", {"ref": "a"})


def replies(*steps: str | ToolCall) -> list[ModelReply]:
    out = []
    for step in steps:
        if isinstance(step, str):
            out.append(ModelReply(step, (), 1, 1))
        else:
            out.append(ModelReply("", (step,), 1, 1))
    return out


class Rig:
    def __init__(self, script: Sequence[str | ToolCall], *, unknown: bool = False) -> None:
        self.store = DirectWriteStore()
        self.now = Now()
        poke = Poke()
        poke.unknown = unknown
        registry = ToolRegistry()
        registry.register(peek)
        registry.register(poke)
        self.approvals = MemoryApprovals()
        self.store.create_task(
            Submitted("s", self.now.now_ms(), TASK, "do it", "scripted", registry.specs())
        )
        self.worker = Worker(
            worker_id="w",
            store=self.store,
            cfg=KERNEL,
            model=ScriptedModel(replies(*script)),
            tools=registry,
            approvals=self.approvals,
            authorize=lambda approver, action: True,
            approval_sink=Sink(),
            notify_sink=Sink(),
            clock=self.now,
        )

    def run(self, max_effects: int = 10_000) -> None:
        self.worker.run(TASK, max_effects=max_effects)

    def events(self) -> list[Event]:
        return [se.event for se in self.store.read(TASK)]

    def state(self) -> TaskState:
        return fold(TASK, self.events(), KERNEL)

    def name(self, *, feedback: bool = False) -> str:
        return lifecycle(self.state(), self.events(), feedback)

    def decide(self, decision: Decision = Decision.APPROVE) -> None:
        state = self.state()
        assert state.plan_hash is not None
        decide(
            store=self.store,
            registry=self.approvals,
            cfg=KERNEL,
            task_id=TASK,
            plan_hash=state.plan_hash,
            approver="lee",
            decision=decision,
            now_ms=self.now.now_ms(),
        )


def test_an_empty_log_is_received() -> None:
    assert lifecycle(TaskState.initial(TASK), [], False) == "received"


def test_researching_while_a_read_is_outstanding() -> None:
    rig = Rig([ToolCall("r1", "peek", {"ref": "a"}), "done"])
    rig.run(max_effects=1)
    assert rig.name() == "researching"


def test_awaiting_approval_once_the_plan_is_proposed() -> None:
    rig = Rig([write_call(), "done"])
    rig.run()
    assert rig.name() == "awaiting_approval"


def test_approval_moves_to_committing_then_approved_then_committed_then_notified() -> None:
    rig = Rig([write_call(), "Poked a."])
    rig.run()
    rig.decide()
    assert rig.name() == "committing"
    rig.run(max_effects=1)
    assert rig.name() == "approved"
    rig.run(max_effects=1)
    assert rig.name() == "committed"
    rig.run()
    assert rig.name() == "notified"
    assert rig.name(feedback=True) == "feedback_collected"


def test_an_edited_approval_is_named_edited() -> None:
    rig = Rig([write_call(), "Poked b."])
    rig.run()
    state = rig.state()
    assert state.plan_hash is not None
    edited = (Action("w1", "poke", {"ref": "b"}, "thing:a", "1"),)
    decide(
        store=rig.store,
        registry=rig.approvals,
        cfg=KERNEL,
        task_id=TASK,
        plan_hash=state.plan_hash,
        approver="lee",
        decision=Decision.APPROVE,
        now_ms=rig.now.now_ms(),
        modified=edited,
    )
    rig.run(max_effects=1)
    assert rig.name() == "edited"


def test_a_task_that_only_answers_is_answered() -> None:
    rig = Rig(["CLARIFY: which one?"])
    rig.run()
    assert rig.name() == "answered"


def test_rejection_shows_rejected_while_the_model_replans() -> None:
    rig = Rig([write_call(), "ok"])
    rig.run()
    rig.decide(Decision.REJECT)
    assert rig.name() == "rejected"


def test_cancelling_a_waiting_task_is_cancelled() -> None:
    rig = Rig([write_call(), "ok"])
    rig.run()
    rig.store.append_external(
        TASK,
        Cancelled("c", rig.now.now_ms(), "changed my mind"),
        expected_version=len(rig.events()),
    )
    assert rig.name() == "cancelled"


def test_a_write_with_no_answer_is_outcome_unknown_then_reconciling() -> None:
    rig = Rig([write_call(), "ok"], unknown=True)
    rig.run()
    rig.decide()
    rig.run(max_effects=1)
    assert rig.name() == "outcome_unknown"
    rig.run(max_effects=1)
    assert rig.name() == "reconciling"


def test_exhausted_reconciliation_needs_attention() -> None:
    rig = Rig([write_call(), "ok"], unknown=True)
    rig.run()
    rig.decide()
    for _ in range(40):
        rig.run()
        rig.now.now += 40_000
        if rig.state().status.value == "needs_attention":
            break
    assert rig.name() == "needs_attention"
