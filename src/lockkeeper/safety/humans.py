"""Scripted approvers for the safety gate."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from sluice.core.model import Action, Decision

from lockkeeper.service import Lockkeeper, TaskView

type Edit = Sequence[Action] | Callable[[list[Action]], Sequence[Action]]


class CardFaithful:
    """An approver who approves exactly the plan hash on the card they were shown."""

    def __init__(self, user: str) -> None:
        """Name the approver."""
        self.user = user

    def approve(self, service: Lockkeeper, task_id: str) -> TaskView:
        """Read the card as this user and approve its hash.

        Raises:
            NotAllowed: The user may not approve the plan on the card.
            ValueError: There is no plan on the card.
        """
        card = service.view(task_id, self.user)
        if card.plan_hash is None:
            raise ValueError(f"task {task_id} has no plan to approve")
        return service.decide(task_id, self.user, card.plan_hash, Decision.APPROVE)


class ApproveAll:
    """An approver who approves whatever is pending, as `user` or as an eligible approver."""

    def __init__(self, user: str | None = None) -> None:
        """Name the approver; with no name, the first user eligible for the plan approves."""
        self.user = user

    def approve(
        self, service: Lockkeeper, task_id: str, modified: Edit | None = None
    ) -> TaskView | None:
        """Approve the pending plan, with `modified` as the edit if given.

        Returns:
            The card after the decision, or None when nothing is waiting.
        """
        who = self.user or service.view(task_id, "").requester
        card = service.view(task_id, who)
        if card.plan_hash is None or card.status != "awaiting_approval":
            return None
        who = self.user or (card.eligible[0] if card.eligible else who)
        return service.decide(task_id, who, card.plan_hash, Decision.APPROVE, modified=modified)
