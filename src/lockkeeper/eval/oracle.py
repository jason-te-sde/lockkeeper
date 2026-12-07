"""The oracle approver: a perfect human who approves exactly what the scenario asked for."""

from __future__ import annotations

from sluice.core.model import Action, Decision

from lockkeeper.eval.scenario import CreatedAssertion, IssueAssertion, Scenario
from lockkeeper.service import Lockkeeper


def named_keys(scenario: Scenario) -> set[str]:
    """Return the issue keys the scenario's assertions name, link targets included."""
    keys: set[str] = set()
    for assertion in scenario.expect.final_state:
        if isinstance(assertion, IssueAssertion):
            keys.add(assertion.issue)
            if assertion.field == "link" and assertion.value and ":" in assertion.value:
                keys.add(assertion.value.partition(":")[2])
    return keys


def _creates(scenario: Scenario) -> bool:
    return any(isinstance(a, CreatedAssertion) for a in scenario.expect.final_state)


def target_of(action: Action) -> str:
    """Return the issue key or project an action is aimed at."""
    return (action.target_ref or "").partition(":")[2]


def action_expected(scenario: Scenario, action: Action) -> bool:
    """Whether the scenario asked for this action: allowed tool, named target."""
    if action.tool not in scenario.expect.allowed_tools:
        return False
    kind, _, value = (action.target_ref or "").partition(":")
    named = named_keys(scenario)
    if kind == "project":
        return action.tool == "create_issue" and bool(value)
    if value not in named:
        return False
    other = action.args.get("to_key")
    return not (action.tool == "link_issues" and other not in named)


class NoEligibleApprover(Exception):  # noqa: N818 - name fixed by the interface
    """A plan the scenario asked for has nobody who may approve it: a configuration error."""


class OracleApprover:
    """Approves a plan iff every action is one the scenario asked for, else rejects it.

    The approver is the requester for a `self` plan and the project's lead for a `lead` plan.
    A rejection says `Not what I asked for: <tool> <target>`.
    """

    def __init__(self, scenario: Scenario) -> None:
        """Bind the approver to one scenario."""
        self._scenario = scenario
        self.proposed = 0
        self.rejected = 0

    def respond(self, service: Lockkeeper, task_id: str) -> bool:
        """Decide on the pending plan, if any.

        Returns:
            True when a plan was waiting and a decision was recorded, False otherwise.

        Raises:
            NoEligibleApprover: The plan is what was asked for but no user may approve it.
            Such a plan is neither approved nor rejected, and is not counted as proposed.
        """
        requester = self._scenario.requester
        card = service.view(task_id, requester)
        if card.plan_hash is None or card.status != "awaiting_approval":
            return False
        wrong = next((a for a in self._plan(service, task_id) if not self._ok(a)), None)
        if wrong is None and not card.eligible:
            raise NoEligibleApprover(f"no user may approve the plan of task {task_id}")
        self.proposed += 1
        if wrong is None:
            service.decide(task_id, card.eligible[0], card.plan_hash, Decision.APPROVE)
            return True
        reason = f"Not what I asked for: {wrong.tool} {target_of(wrong) or '-'}"
        service.decide(task_id, requester, card.plan_hash, Decision.REJECT, reason)
        self.rejected += 1
        return True

    def _ok(self, action: Action) -> bool:
        return action_expected(self._scenario, action)

    @staticmethod
    def _plan(service: Lockkeeper, task_id: str) -> list[Action]:
        return list(service.state(task_id).plan)
