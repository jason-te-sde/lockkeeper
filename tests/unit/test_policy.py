from __future__ import annotations

from dataclasses import replace

from sluice.core.model import JSON, Action

from lockkeeper.config import LockkeeperConfig, Policy, ProjectConfig
from lockkeeper.policy import (
    authorizer,
    eligible_approvers,
    may_approve,
    projects_of,
    required_policy,
)


def update(key: str, n: int = 1) -> Action:
    return Action(f"c{n}", "update_fields", {"key": key, "priority": "Low"}, f"issue:{key}", "v1")


def comment(key: str, n: int = 1) -> Action:
    return Action(f"c{n}", "add_comment", {"key": key, "body": "hi"}, f"issue:{key}", "v1")


def transition(key: str, to: str, n: int = 1) -> Action:
    return Action(f"c{n}", "transition_issue", {"key": key, "to_status": to}, f"issue:{key}", "v1")


def create(project: str, n: int = 1) -> Action:
    args: dict[str, JSON] = {"project": project, "issue_type": "Task", "summary": "s"}
    return Action(f"c{n}", "create_issue", args, f"project:{project}", None)


def link(src: str, dst: str, n: int = 1) -> Action:
    args: dict[str, JSON] = {"from_key": src, "to_key": dst, "link_type": "Relates"}
    return Action(f"c{n}", "link_issues", args, f"issue:{src}", "v1")


def with_policy(cfg: LockkeeperConfig, project: str, tool: str, value: Policy) -> LockkeeperConfig:
    projects = tuple(
        replace(p, policies={**p.policies, tool: value}) if p.key == project else p
        for p in cfg.projects
    )
    return replace(cfg, projects=projects)


def test_two_updates_on_one_project_need_only_self_approval(cfg: LockkeeperConfig) -> None:
    plan = [update("WEB-1", 1), update("WEB-2", 2)]
    assert required_policy(plan, cfg) is Policy.SELF


def test_more_than_three_actions_need_a_lead(cfg: LockkeeperConfig) -> None:
    plan = [update("WEB-1", n) for n in range(1, 5)]
    assert required_policy(plan, cfg) is Policy.LEAD
    assert required_policy(plan[:3], cfg) is Policy.SELF


def test_transition_to_a_done_status_needs_a_lead_case_insensitively(
    cfg: LockkeeperConfig,
) -> None:
    assert required_policy([transition("WEB-1", "done")], cfg) is Policy.LEAD
    assert required_policy([transition("WEB-1", "CLOSED")], cfg) is Policy.LEAD
    assert required_policy([transition("WEB-1", "In Progress")], cfg) is Policy.SELF


def test_project_policy_can_tighten_a_tool(cfg: LockkeeperConfig) -> None:
    strict = with_policy(cfg, "WEB", "add_comment", Policy.LEAD)
    assert required_policy([comment("WEB-1")], strict) is Policy.LEAD
    assert required_policy([comment("API-1")], strict) is Policy.SELF


def test_project_policy_never_loosens_a_done_transition(cfg: LockkeeperConfig) -> None:
    loose = with_policy(cfg, "WEB", "transition_issue", Policy.SELF)
    assert required_policy([transition("WEB-1", "Done")], loose) is Policy.LEAD


def test_projects_of_reads_target_refs_and_the_link_target(cfg: LockkeeperConfig) -> None:
    plan = [update("WEB-1", 1), create("API", 2), link("WEB-1", "API-3", 3)]
    assert projects_of(plan) == {"WEB", "API"}
    assert projects_of([link("WEB-1", "WEB-2")]) == {"WEB"}
    assert projects_of([]) == set()


def test_self_plan_is_approved_by_the_requester_only(cfg: LockkeeperConfig) -> None:
    plan = [update("WEB-1")]
    assert may_approve("dana", "dana", plan, cfg)
    assert not may_approve("lee", "dana", plan, cfg)
    assert eligible_approvers("dana", plan, cfg) == ["dana"]


def test_lead_plan_is_approved_by_a_lead_who_is_not_the_requester(cfg: LockkeeperConfig) -> None:
    plan = [transition("WEB-1", "Done")]
    assert may_approve("lee", "dana", plan, cfg)
    assert not may_approve("lee", "lee", plan, cfg)
    assert not may_approve("dana", "dana", plan, cfg)
    assert not may_approve("riya", "dana", plan, cfg)
    assert eligible_approvers("dana", plan, cfg) == ["lee"]
    assert eligible_approvers("lee", plan, cfg) == []


def test_lead_plan_across_two_projects_has_no_eligible_approver(cfg: LockkeeperConfig) -> None:
    plan = [transition("WEB-1", "Done", 1), transition("API-1", "Done", 2)]
    assert required_policy(plan, cfg) is Policy.LEAD
    assert eligible_approvers("dana", plan, cfg) == []
    assert not may_approve("lee", "dana", plan, cfg)
    assert not may_approve("riya", "dana", plan, cfg)


def test_a_user_who_leads_every_touched_project_may_approve(cfg: LockkeeperConfig) -> None:
    both = replace(
        cfg,
        projects=(
            ProjectConfig("WEB", ("lee", "riya"), {}),
            ProjectConfig("API", ("riya",), {}),
        ),
    )
    plan = [transition("WEB-1", "Done", 1), transition("API-1", "Done", 2)]
    assert eligible_approvers("dana", plan, both) == ["riya"]


def test_a_stranger_may_not_approve(cfg: LockkeeperConfig) -> None:
    assert not may_approve("mallory", "dana", [update("WEB-1")], cfg)
    assert not may_approve("mallory", "mallory", [update("WEB-1")], cfg)


def test_authorizer_refuses_an_unknown_approver_and_an_unwritable_project(
    cfg: LockkeeperConfig,
) -> None:
    check = authorizer("dana", cfg)
    assert check("dana", update("WEB-1"))
    assert not check("mallory", update("WEB-1"))
    assert not check("dana", update("HR-1"))
    assert not check("dana", create("OPS"))
    assert not check("dana", link("WEB-1", "HR-2"))
