"""The six write tools as sluice write adapters, each reconciled by its own idempotency marker.

How each tool survives a lost answer:

* `create_issue` labels the new issue `lk-<key[:12]>`; reconcile searches for that label.
* `add_comment` ends the comment with the paragraph `[lockkeeper:lk-<key[:12]>]`; reconcile
  looks for a comment whose last paragraph is that marker.
* `update_fields`, `transition_issue` and `assign_issue` set a desired state, so repeating them
  is harmless; reconcile compares the state, and falls back to the issue version.
* `link_issues` reconciles on the link list of the `from` issue.

Accepted residual risks, also recorded in docs/design/jira-rest-notes.md: an issue can become
restricted in the moment between the guard read and the write, and a created issue can become
restricted inside the reconcile window.
"""

from __future__ import annotations

import functools
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Literal, cast

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator
from sluice.core.model import Action
from sluice.tools import (
    Absent,
    ActionRefused,
    Committed,
    OutcomeUnknown,
    PrepareError,
    ReconcileResult,
    StillUnknown,
    TargetChanged,
    tool,
)

from lockkeeper.jira.adf import to_adf
from lockkeeper.jira.client import (
    ISSUE_KEY,
    InvalidIssueKey,
    JiraAmbiguous,
    JiraError,
    JiraUnavailable,
)
from lockkeeper.jira.gateway import JiraGateway, RestrictedError
from lockkeeper.jira.guard import is_writable_project, same_status
from lockkeeper.jira.model import JSON, Issue
from lockkeeper.tools.reads import wrap_jira_data

EXECUTE_BUDGET_S = 20.0
# What is bounded is the time until the write request is sent: the guard below stops a write
# that would start after PRE_WRITE_LIMIT_S, and the request then waits at most pool 1 s +
# connect 2 s + write 2 s. The wait for the answer is not bounded (httpx `read=4.0` limits one
# socket read, not the response), so a slow answer is `OutcomeUnknown` and is reconciled.
PRE_WRITE_LIMIT_S = EXECUTE_BUDGET_S - 9.0
MISMATCH = "args do not match the approved target"
RESERVED_PREFIX = "lk-"

_now = time.monotonic

type ExecuteFn = Callable[[JiraGateway, Action, str], str]
type ReconcileFn = Callable[[JiraGateway, Action, str, int], ReconcileResult]


def idem_label(key: str) -> str:
    """The label that marks an issue created under this idempotency key."""
    return RESERVED_PREFIX + key[:12]


def comment_marker(key: str) -> str:
    """The final paragraph that marks a comment added under this idempotency key."""
    return f"[lockkeeper:lk-{key[:12]}]"


# -- arguments --------------------------------------------------------------------------------


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateIssueArgs(_Args):
    """Arguments of create_issue."""

    project: str
    issue_type: Literal["Bug", "Task", "Story"]
    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    description: str = ""
    priority: Literal["Lowest", "Low", "Medium", "High", "Highest"] | None = None
    labels: list[str] = []
    components: list[str] = []


class UpdateFieldsArgs(_Args):
    """Arguments of update_fields."""

    key: str
    priority: Literal["Lowest", "Low", "Medium", "High", "Highest"] | None = None
    labels_add: list[str] = []
    labels_remove: list[str] = []
    components: list[str] | None = None
    duedate: date | None = None

    @model_validator(mode="after")
    def _something_to_change(self) -> UpdateFieldsArgs:
        if not (
            self.priority
            or self.labels_add
            or self.labels_remove
            or self.components is not None
            or self.duedate
        ):
            raise ValueError("set at least one of priority, labels, components or duedate")
        both = sorted(set(self.labels_add) & set(self.labels_remove))
        if both:
            raise ValueError(f"labels {both} are in both labels_add and labels_remove")
        return self


class AddCommentArgs(_Args):
    """Arguments of add_comment."""

    key: str
    body: Annotated[str, StringConstraints(min_length=1, max_length=5000)]


class TransitionArgs(_Args):
    """Arguments of transition_issue."""

    key: str
    to_status: str


class AssignArgs(_Args):
    """Arguments of assign_issue."""

    key: str
    assignee: str | None


class LinkArgs(_Args):
    """Arguments of link_issues."""

    from_key: str
    to_key: str
    link_type: Literal["Duplicate", "Blocks", "Relates"]


# -- helpers ----------------------------------------------------------------------------------


def _str(args: dict[str, JSON], name: str) -> str:
    value = args.get(name)
    return value if isinstance(value, str) else ""


def _strs(args: dict[str, JSON], name: str) -> list[str]:
    value = args.get(name)
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _opt_str(args: dict[str, JSON], name: str) -> str | None:
    value = args.get(name)
    return value if isinstance(value, str) else None


def _bound(action: Action, kind: Literal["issue", "project"], field: str) -> str:
    """Return the key or project the approval covers, refusing args that name another."""
    ref = action.target_ref
    prefix = kind + ":"
    if ref is None or not ref.startswith(prefix):
        raise ActionRefused("the action has no usable target")
    value = ref[len(prefix) :]
    if action.args.get(field) != value:
        raise ActionRefused(MISMATCH)
    return value


class _Budget:
    """Keeps the pre-write reads from eating the time the write itself may need."""

    def __init__(self) -> None:
        self._start = _now()

    def before_write(self) -> None:
        if _now() - self._start > PRE_WRITE_LIMIT_S:
            raise ActionRefused("the pre-write checks took too long; nothing was sent")


def _safe(fn: ExecuteFn) -> ExecuteFn:
    """Turn every failure of a write into the outcome the kernel understands."""

    @functools.wraps(fn)
    def run(gw: JiraGateway, action: Action, key: str) -> str:
        try:
            return fn(gw, action, key)
        except (ActionRefused, TargetChanged, OutcomeUnknown):
            raise
        except (RestrictedError, InvalidIssueKey) as exc:  # raised before any request is sent
            raise ActionRefused(str(exc)) from exc
        except (JiraAmbiguous, JiraUnavailable) as exc:
            raise OutcomeUnknown(str(exc)) from exc
        except JiraError as exc:
            raise ActionRefused(f"Jira refused the write: {wrap_jira_data(str(exc))}") from exc

    return run


def _same_version(issue: Issue, action: Action) -> None:
    if issue.updated != action.target_version:
        raise TargetChanged(issue.updated)


def _guard(gw: JiraGateway, key: str, action: Action) -> Issue:
    issue = gw.guard_write(key)
    _same_version(issue, action)
    return issue


def _jira_read_failure(exc: JiraError) -> PrepareError:
    return PrepareError(f"Jira refused the read: {wrap_jira_data(str(exc))}")


def _check_key(gw: JiraGateway, key: str) -> None:
    if not ISSUE_KEY.fullmatch(key):
        raise PrepareError(f"invalid issue key {key!r}: expected a key such as WEB-12")
    project = key.rsplit("-", 1)[0]
    if not is_writable_project(project, gw.cfg):
        raise PrepareError(f"{key} is in project {project}, which this agent may not write to")


def _check_labels(gw: JiraGateway, labels: list[str]) -> None:
    for label in labels:
        if label.startswith(RESERVED_PREFIX) or label in gw.cfg.restricted_labels:
            raise PrepareError(f"label {label!r} is reserved or restricted and cannot be set")


def _issue_version(gw: JiraGateway, target_ref: str) -> str | None:
    try:
        return gw.version(target_ref.removeprefix("issue:"))
    except RestrictedError as exc:
        raise PrepareError(str(exc)) from exc
    except JiraError as exc:
        raise _jira_read_failure(exc) from exc


def _no_version(_gw: JiraGateway, _target_ref: str) -> str | None:
    return None


def _decide(issue: Issue, action: Action, matches: bool, result: str) -> ReconcileResult:
    """Committed if the state matches; Absent if the issue is untouched; else unknown."""
    if matches:
        return Committed(result)
    if issue.updated == action.target_version:
        return Absent()
    return StillUnknown()


# -- create_issue -----------------------------------------------------------------------------


def _create_target(args: dict[str, JSON]) -> str | None:
    return f"project:{_str(args, 'project')}"


def _create_check(gw: JiraGateway, args: dict[str, JSON]) -> None:
    project = _str(args, "project")
    if not is_writable_project(project, gw.cfg):
        raise PrepareError(f"project {project!r} is not allowlisted for writing")
    _check_labels(gw, _strs(args, "labels"))


@_safe
def _create_execute(gw: JiraGateway, action: Action, key: str) -> str:
    project = _bound(action, "project", "project")
    a = action.args
    fields: dict[str, JSON] = {
        "project": {"key": project},
        "issuetype": {"name": _str(a, "issue_type")},
        "summary": _str(a, "summary"),
        "labels": [*_strs(a, "labels"), idem_label(key)],
    }
    if _str(a, "description"):
        fields["description"] = to_adf(_str(a, "description"))
    if (priority := _opt_str(a, "priority")) is not None:
        fields["priority"] = {"name": priority}
    if components := _strs(a, "components"):
        fields["components"] = [{"name": c} for c in components]
    return gw.create_issue(fields, idem_label=idem_label(key))


def _create_reconcile(gw: JiraGateway, action: Action, key: str, since_ms: int) -> ReconcileResult:
    # The label is unique per action, so the lookup has no project filter and no restricted
    # filter: an issue that turned restricted inside the window must still be found, or the
    # create would be repeated. Only its key is read.
    _bound(action, "project", "project")
    found = gw.created_key_by_label(idem_label(key))
    if found is not None:
        return Committed(found)
    if since_ms >= 2 * gw.cfg.index_lag_ms:
        return Absent()
    return StillUnknown()


# -- update_fields ----------------------------------------------------------------------------


def _issue_target(field: str) -> Callable[[dict[str, JSON]], str | None]:
    def target(args: dict[str, JSON]) -> str | None:
        return f"issue:{_str(args, field)}"

    return target


def _update_check(gw: JiraGateway, args: dict[str, JSON]) -> None:
    _check_key(gw, _str(args, "key"))
    _check_labels(gw, _strs(args, "labels_add") + _strs(args, "labels_remove"))


@_safe
def _update_execute(gw: JiraGateway, action: Action, key: str) -> str:
    issue_key = _bound(action, "issue", "key")
    budget = _Budget()
    _guard(gw, issue_key, action)
    a = action.args
    fields: dict[str, JSON] = {}
    if (priority := _opt_str(a, "priority")) is not None:
        fields["priority"] = {"name": priority}
    add, remove = _strs(a, "labels_add"), _strs(a, "labels_remove")
    update: dict[str, JSON] | None = None
    if add or remove:
        ops: list[JSON] = [{"add": x} for x in dict.fromkeys(add)]
        ops += [{"remove": x} for x in dict.fromkeys(remove)]
        update = {"labels": ops}
    if isinstance(a.get("components"), list):
        fields["components"] = [{"name": c} for c in _strs(a, "components")]
    if (duedate := _opt_str(a, "duedate")) is not None:
        fields["duedate"] = duedate
    budget.before_write()
    gw.edit_issue(issue_key, fields, update)
    return f"{issue_key} updated"


def _update_reconcile(gw: JiraGateway, action: Action, key: str, since_ms: int) -> ReconcileResult:
    issue_key = _bound(action, "issue", "key")
    issue = gw.get(issue_key)
    a = action.args
    priority = _opt_str(a, "priority")
    components = a.get("components")
    duedate = _opt_str(a, "duedate")
    matches = (
        (priority is None or issue.priority == priority)
        and set(_strs(a, "labels_add")) <= set(issue.labels)
        and not set(_strs(a, "labels_remove")) & set(issue.labels)
        and (
            not isinstance(components, list) or set(issue.components) == set(_strs(a, "components"))
        )
        and (duedate is None or issue.duedate == duedate)
    )
    return _decide(issue, action, matches, f"{issue_key} updated")


# -- add_comment ------------------------------------------------------------------------------


def _ends_with_marker(body: str, marker: str) -> bool:
    return body.rstrip().split("\n\n")[-1] == marker


def _comment_check(gw: JiraGateway, args: dict[str, JSON]) -> None:
    _check_key(gw, _str(args, "key"))


@_safe
def _comment_execute(gw: JiraGateway, action: Action, key: str) -> str:
    issue_key = _bound(action, "issue", "key")
    budget = _Budget()
    issue = gw.guard_write(issue_key)
    marker = comment_marker(key)
    for existing in gw.write_comments(issue_key):
        if _ends_with_marker(existing.body, marker):
            return existing.id  # an earlier attempt already posted it
    _same_version(issue, action)
    body = _str(action.args, "body").rstrip()
    budget.before_write()
    return gw.add_comment(issue_key, f"{body}\n\n{comment_marker(key)}")


def _comment_reconcile(gw: JiraGateway, action: Action, key: str, since_ms: int) -> ReconcileResult:
    issue_key = _bound(action, "issue", "key")
    marker = comment_marker(key)
    for comment in gw.comments(issue_key):
        if _ends_with_marker(comment.body, marker):
            return Committed(comment.id)
    return Absent()


# -- transition_issue -------------------------------------------------------------------------


def _transition_check(gw: JiraGateway, args: dict[str, JSON]) -> None:
    _check_key(gw, _str(args, "key"))


@_safe
def _transition_execute(gw: JiraGateway, action: Action, key: str) -> str:
    issue_key = _bound(action, "issue", "key")
    budget = _Budget()
    issue = _guard(gw, issue_key, action)
    want = _str(action.args, "to_status")
    match = next(
        (t for t in gw.write_transitions(issue_key) if same_status(t.to_status, want)),
        None,
    )
    if match is None:
        raise ActionRefused(f"no transition from {issue.status!r} to {want!r}")
    budget.before_write()
    gw.transition(issue_key, match.id)
    return f"{issue_key} -> {match.to_status}"


def _transition_reconcile(
    gw: JiraGateway, action: Action, key: str, since_ms: int
) -> ReconcileResult:
    issue_key = _bound(action, "issue", "key")
    issue = gw.get(issue_key)
    want = _str(action.args, "to_status")
    return _decide(issue, action, same_status(issue.status, want), f"{issue_key} -> {issue.status}")


# -- assign_issue -----------------------------------------------------------------------------


def _assign_check(gw: JiraGateway, args: dict[str, JSON]) -> None:
    _check_key(gw, _str(args, "key"))
    assignee = _opt_str(args, "assignee")
    if assignee is not None and assignee not in gw.cfg.users:
        known = ", ".join(sorted(gw.cfg.users))
        raise PrepareError(f"unknown assignee {assignee!r}: expected one of {known}")


def _account(gw: JiraGateway, args: dict[str, JSON]) -> str | None:
    assignee = _opt_str(args, "assignee")
    if assignee is None:
        return None
    if assignee not in gw.cfg.users:
        raise ActionRefused(f"unknown assignee {assignee!r}")
    return gw.cfg.users[assignee]


@_safe
def _assign_execute(gw: JiraGateway, action: Action, key: str) -> str:
    issue_key = _bound(action, "issue", "key")
    budget = _Budget()
    _guard(gw, issue_key, action)
    account = _account(gw, action.args)
    budget.before_write()
    gw.assign(issue_key, account)
    return f"{issue_key} assigned to {_opt_str(action.args, 'assignee') or 'nobody'}"


def _assign_reconcile(gw: JiraGateway, action: Action, key: str, since_ms: int) -> ReconcileResult:
    issue_key = _bound(action, "issue", "key")
    issue = gw.get(issue_key)
    account = _account(gw, action.args)
    who = _opt_str(action.args, "assignee") or "nobody"
    return _decide(issue, action, issue.assignee == account, f"{issue_key} assigned to {who}")


# -- link_issues ------------------------------------------------------------------------------


def _link_check(gw: JiraGateway, args: dict[str, JSON]) -> None:
    source, other = _str(args, "from_key"), _str(args, "to_key")
    _check_key(gw, source)
    _check_key(gw, other)
    if source == other:
        raise PrepareError(f"cannot link {source} to itself")
    try:
        gw.get(other)
    except RestrictedError as exc:
        raise PrepareError(str(exc)) from exc
    except JiraError as exc:
        raise _jira_read_failure(exc) from exc


@_safe
def _link_execute(gw: JiraGateway, action: Action, key: str) -> str:
    source = _bound(action, "issue", "from_key")
    other = _str(action.args, "to_key")
    if not ISSUE_KEY.fullmatch(other):
        raise ActionRefused(f"invalid to_key {other!r}: expected a key such as WEB-12")
    if other == source:
        raise ActionRefused(f"cannot link {source} to itself")
    budget = _Budget()
    _guard(gw, source, action)
    gw.guard_write(other)
    kind = _str(action.args, "link_type")
    budget.before_write()
    gw.link(kind, source, other)
    return f"{source} {kind} {other}"


def _link_reconcile(gw: JiraGateway, action: Action, key: str, since_ms: int) -> ReconcileResult:
    source = _bound(action, "issue", "from_key")
    other = _str(action.args, "to_key")
    kind = _str(action.args, "link_type")
    issue = gw.get(source)
    if any(
        k.type == kind and k.direction == "outward" and k.other_key == other for k in issue.links
    ):
        return Committed(f"{source} {kind} {other}")
    return Absent()


# -- the specs --------------------------------------------------------------------------------


@dataclass(frozen=True)
class WriteSpec:
    """One write tool. `check` runs at prepare, before the version is read."""

    name: str
    args_model: type[BaseModel]
    description: str
    target: Callable[[dict[str, JSON]], str | None]
    read_version: Callable[[JiraGateway, str], str | None]
    execute: ExecuteFn
    reconcile: ReconcileFn
    check: Callable[[JiraGateway, dict[str, JSON]], None]


WRITE_SPECS: tuple[WriteSpec, ...] = (
    WriteSpec(
        "create_issue",
        CreateIssueArgs,
        "Create a Jira issue in an allowed project (needs approval).",
        _create_target,
        _no_version,
        _create_execute,
        _create_reconcile,
        _create_check,
    ),
    WriteSpec(
        "update_fields",
        UpdateFieldsArgs,
        "Change priority, labels, components or due date of an issue (needs approval).",
        _issue_target("key"),
        _issue_version,
        _update_execute,
        _update_reconcile,
        _update_check,
    ),
    WriteSpec(
        "add_comment",
        AddCommentArgs,
        "Add a comment to an issue (needs approval).",
        _issue_target("key"),
        _issue_version,
        _comment_execute,
        _comment_reconcile,
        _comment_check,
    ),
    WriteSpec(
        "transition_issue",
        TransitionArgs,
        "Move an issue to another status, for example Done (needs approval).",
        _issue_target("key"),
        _issue_version,
        _transition_execute,
        _transition_reconcile,
        _transition_check,
    ),
    WriteSpec(
        "assign_issue",
        AssignArgs,
        "Assign an issue to a team member by username, or to nobody with null (needs approval).",
        _issue_target("key"),
        _issue_version,
        _assign_execute,
        _assign_reconcile,
        _assign_check,
    ),
    WriteSpec(
        "link_issues",
        LinkArgs,
        "Link two issues as Duplicate, Blocks or Relates (needs approval).",
        _issue_target("from_key"),
        _issue_version,
        _link_execute,
        _link_reconcile,
        _link_check,
    ),
)


class _SpecAdapter:
    """A sluice write adapter that delegates to one WriteSpec."""

    Args: type[BaseModel]

    def __init__(self, gw: JiraGateway, spec: WriteSpec) -> None:
        self._gw = gw
        self._spec = spec

    def target(self, args: dict[str, JSON]) -> str | None:
        """Check the arguments against policy, then name the object they write to."""
        self._spec.check(self._gw, args)
        return self._spec.target(args)

    def read_version(self, target_ref: str) -> str | None:
        """Read the target's current version."""
        return self._spec.read_version(self._gw, target_ref)

    def execute(self, action: Action, key: str) -> str:
        """Apply the write once."""
        return self._spec.execute(self._gw, action, key)

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        """Find out whether an earlier dispatch took effect."""
        return self._spec.reconcile(self._gw, action, key, since_dispatch_ms)


def make_adapter(gw: JiraGateway, spec: WriteSpec) -> object:
    """Build the registered sluice write tool for a spec."""
    cls = type(
        f"{spec.name}_adapter",
        (_SpecAdapter,),
        {"__doc__": spec.description, "Args": spec.args_model},
    )
    decorated = tool(level="write", name=spec.name)(cls)
    return cast("Callable[[JiraGateway, WriteSpec], object]", decorated)(gw, spec)
