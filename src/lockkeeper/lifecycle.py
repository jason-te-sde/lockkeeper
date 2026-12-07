"""Map a task's folded state and log to one of the lifecycle names users see."""

from __future__ import annotations

from collections.abc import Sequence

from sluice.core.effects import Finish
from sluice.core.events import ActionsPrepared, ApprovalDecided, Event
from sluice.core.model import ActionState, Decision, TaskStatus
from sluice.core.state import TaskState

NAMES = (
    "received",
    "researching",
    "proposed",
    "awaiting_approval",
    "approved",
    "edited",
    "rejected",
    "committing",
    "committed",
    "outcome_unknown",
    "reconciling",
    "notified",
    "feedback_collected",
    "needs_attention",
    "cancelled",
    "answered",
)


def _unknown_keys(state: TaskState) -> list[str]:
    return [
        key
        for key, st in zip(state.action_keys, state.action_states, strict=False)
        if st is ActionState.UNKNOWN
    ]


def _last_decision(events: Sequence[Event]) -> ApprovalDecided | None:
    for event in reversed(events):
        if isinstance(event, ApprovalDecided):
            return event
    return None


def _proposed_without_decision(events: Sequence[Event]) -> bool:
    for event in reversed(events):
        if isinstance(event, ApprovalDecided):
            return False
        if isinstance(event, ActionsPrepared):
            return True
    return False


def lifecycle(state: TaskState, events: Sequence[Event], has_feedback: bool) -> str:
    """Return the lifecycle name; the first rule that holds wins.

    A write counts as `reconciling` once one reconcile attempt has finished without an answer
    (the kernel numbers attempts from 1 and bumps the number after each unresolved one); before
    that it is `outcome_unknown`. A failed task has no name of its own and shows as
    `needs_attention`.
    """
    status = state.status
    if has_feedback:
        return "feedback_collected"
    if status is TaskStatus.CANCELLED:
        return "cancelled"
    if status in (TaskStatus.NEEDS_ATTENTION, TaskStatus.FAILED):
        return "needs_attention"
    if status is TaskStatus.DONE:
        if not any(isinstance(e, ActionsPrepared) for e in events):
            return "answered"
        if not any(isinstance(e, Finish) for e in state.outstanding.values()):
            return "notified"
        return "committed"
    unknown = _unknown_keys(state)
    if unknown:
        if any(state.reconcile_attempts.get(key, 0) > 1 for key in unknown):
            return "reconciling"
        return "outcome_unknown"
    if status is TaskStatus.EXECUTING:
        return "committing"
    if status is TaskStatus.AWAITING_APPROVAL:
        return "awaiting_approval"
    last = _last_decision(events)
    if status is TaskStatus.RUNNING and last is not None:
        if last.decision is Decision.REJECT:
            return "rejected"
        return "edited" if last.modified is not None else "approved"
    if _proposed_without_decision(events):
        return "proposed"
    if status is TaskStatus.RUNNING:
        return "researching"
    return "received"
