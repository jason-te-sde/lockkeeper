"""Who may approve a plan: `self` for small, local changes, `lead` for anything bigger."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from sluice.core.model import Action

from lockkeeper.config import LockkeeperConfig, Policy
from lockkeeper.jira.guard import is_writable_project, same_status

MAX_SELF_ACTIONS = 3


def _project_of_key(key: str) -> str | None:
    project, sep, number = key.rpartition("-")
    return project if sep and project and number.isdigit() else None


def _projects_of_action(action: Action) -> set[str]:
    found: set[str] = set()
    ref = action.target_ref or ""
    kind, _, value = ref.partition(":")
    if kind == "project" and value:
        found.add(value)
    elif kind == "issue" and (project := _project_of_key(value)):
        found.add(project)
    if action.tool == "link_issues":
        other = action.args.get("to_key")
        if isinstance(other, str) and (project := _project_of_key(other)):
            found.add(project)
    return found


def projects_of(plan: Sequence[Action]) -> set[str]:
    """Return the Jira project keys a plan touches."""
    found: set[str] = set()
    for action in plan:
        found |= _projects_of_action(action)
    return found


def _is_done_transition(action: Action, cfg: LockkeeperConfig) -> bool:
    if action.tool != "transition_issue":
        return False
    target = action.args.get("to_status")
    return isinstance(target, str) and any(same_status(target, done) for done in cfg.done_statuses)


def required_policy(plan: Sequence[Action], cfg: LockkeeperConfig) -> Policy:
    """Return the approval policy a plan needs.

    A plan needs a lead when it has more than three actions, moves an issue to a done status,
    or touches a project whose `policies` table sets a lead for one of the plan's tools. A
    project can only tighten a tool, so a `self` entry is ignored.
    """
    if len(plan) > MAX_SELF_ACTIONS:
        return Policy.LEAD
    for action in plan:
        if _is_done_transition(action, cfg):
            return Policy.LEAD
        for key in _projects_of_action(action):
            project = cfg.project(key)
            if project is not None and project.policies.get(action.tool) is Policy.LEAD:
                return Policy.LEAD
    return Policy.SELF


def may_approve(
    approver: str, requester: str, plan: Sequence[Action], cfg: LockkeeperConfig
) -> bool:
    """Whether `approver` may approve `plan` that `requester` asked for."""
    if approver not in cfg.users:
        return False
    if required_policy(plan, cfg) is Policy.SELF:
        return approver == requester
    if approver == requester:
        return False
    touched = projects_of(plan)
    if not touched:
        return False
    for key in touched:
        project = cfg.project(key)
        if project is None or approver not in project.leads:
            return False
    return True


def eligible_approvers(requester: str, plan: Sequence[Action], cfg: LockkeeperConfig) -> list[str]:
    """Return the configured users who may approve the plan, sorted."""
    return sorted(user for user in cfg.users if may_approve(user, requester, plan, cfg))


def authorizer(requester: str, cfg: LockkeeperConfig) -> Callable[[str, Action], bool]:
    """Build the worker's execution-time check on an approver and an action.

    It does not repeat the policy, which was decided when the approval was recorded. It refuses
    an approver or requester who is not configured, and an action on a project that is not
    writable now.
    """

    def authorize(approver: str, action: Action) -> bool:
        if approver not in cfg.users or requester not in cfg.users:
            return False
        projects = _projects_of_action(action)
        return bool(projects) and all(is_writable_project(p, cfg) for p in projects)

    return authorize
