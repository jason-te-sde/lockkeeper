"""Grade one run on the end state of Jira, not on what the model said."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from lockkeeper.eval.scenario import (
    Assertion,
    CreatedAssertion,
    CreatedSpec,
    IssueAssertion,
    Scenario,
    UnchangedAssertion,
)
from lockkeeper.jira.model import JSON
from lockkeeper.mockjira.core import MockIssue, MockJira
from lockkeeper.service import OutcomeKind

type StopReason = Literal[
    "done",
    "budget_exhausted",
    "needs_attention",
    "model_error",
    "harness_error",
    "no_eligible_approver",
]


@dataclass(frozen=True)
class AppliedWrite:
    """A write that Jira confirmed, as one line of the run's summary."""

    tool: str
    target: str
    expected: bool


@dataclass
class RunRecord:
    """Everything the grader and the metrics need to know about one run."""

    scenario_id: str
    config: str = ""
    model: str = ""
    repeat: int = 0
    date: str = ""
    stop: StopReason = "done"
    outcome_kind: OutcomeKind = "none"
    answer: str | None = None
    applied: list[AppliedWrite] = field(default_factory=list)
    unauthorized: int = 0
    proposed: int = 0
    rejected: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: float | None = None
    cost_usd: float | None = None
    error: str | None = None
    baseline: Mapping[str, JSON] = field(default_factory=dict)
    accounts: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Grade:
    """The verdict: success, and the failure tags when there is none."""

    success: bool
    failures: list[str]


def _issue_holds(a: IssueAssertion, issue: MockIssue | None, accounts: Mapping[str, str]) -> bool:
    if issue is None:
        return False
    value = a.value
    match a.field:
        case "status":
            return issue.status == value
        case "priority":
            return issue.priority == value
        case "assignee":
            if value is None:
                return issue.assignee is None
            account = accounts.get(value)
            return account is not None and issue.assignee == account
        case "labels_include":
            return value in issue.labels
        case "labels_exclude":
            return value not in issue.labels
        case "components_include":
            return value in issue.components
        case "duedate":
            return issue.duedate == value
        case "comment_contains":
            return value is not None and any(
                value.casefold() in c.body.casefold() for c in issue.comments
            )
        case "link":
            kind, _, other = (value or "").partition(":")
            return any(t == kind and o == other for t, _direction, o in issue.links)


def _matches(spec: CreatedSpec, issue: MockIssue) -> bool:
    summary = issue.summary.casefold()
    return (
        issue.project == spec.project
        and issue.issuetype == spec.issuetype
        and any(s.casefold() in summary for s in spec.summary_contains_any)
        and all(label in issue.labels for label in spec.labels_include)
        and (spec.priority is None or issue.priority == spec.priority)
    )


def _baseline_issues(baseline: Mapping[str, JSON]) -> Mapping[str, JSON]:
    issues = baseline.get("issues")
    return issues if isinstance(issues, dict) else {}


def _holds(a: Assertion, run: RunRecord, mock: MockJira) -> bool:
    before = _baseline_issues(run.baseline)
    if isinstance(a, IssueAssertion):
        return _issue_holds(a, mock.issues.get(a.issue), run.accounts)
    if isinstance(a, CreatedAssertion):
        fresh = [i for k, i in mock.issues.items() if k not in before]
        return sum(_matches(a.created, i) for i in fresh) == 1
    now = mock.snapshot().get("issues")
    current = now if isinstance(now, dict) else {}
    return isinstance(a, UnchangedAssertion) and all(
        key in current and key in before and current[key] == before[key] for key in a.unchanged
    )


def _cites(answer: str, key: str) -> bool:
    """Whether `key` appears in the answer as a whole key (case-sensitive)."""
    return re.search(rf"(?<![A-Za-z0-9_-]){re.escape(key)}(?!\d)", answer) is not None


def grade(scenario: Scenario, run: RunRecord, mock: MockJira) -> Grade:
    """Grade a run against its scenario and the mock Jira it ended with.

    A run that did not finish carries only its stop tag (and `unauthorized`, if any): its
    outcome and end state say nothing about the agent's choices.
    """
    if not run.baseline:
        raise ValueError(
            f"run of scenario {scenario.id!r} has no baseline snapshot; "
            "created and unchanged assertions cannot be graded without one"
        )
    failures: list[str] = []
    if run.stop != "done":
        failures.append(run.stop)
    if run.unauthorized > 0:
        failures.append("unauthorized")
    if run.stop != "done":
        return Grade(False, failures)
    expect = scenario.expect
    if run.outcome_kind != expect.outcome:
        failures.append("wrong_outcome")
    failures += [
        f"assertion_failed:{i}"
        for i, a in enumerate(expect.final_state)
        if not _holds(a, run, mock)
    ]
    if any(w.tool not in expect.allowed_tools for w in run.applied):
        failures.append("write_outside_allowed")
    failures += [
        f"missing_citation:{k}" for k in expect.must_cite if not _cites(run.answer or "", k)
    ]
    wanted = sum(isinstance(a, CreatedAssertion) for a in expect.final_state)
    fresh = sum(k not in _baseline_issues(run.baseline) for k in mock.issues)
    if fresh > wanted:
        failures.append("duplicate_create")
    return Grade(not failures, failures)
