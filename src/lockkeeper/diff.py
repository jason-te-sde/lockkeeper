"""Field-level diffs of a proposed write, for the approval card."""

from __future__ import annotations

from dataclasses import dataclass

from sluice.core.model import JSON, Action

from lockkeeper.config import LockkeeperConfig
from lockkeeper.jira.model import Issue


@dataclass(frozen=True)
class FieldDiff:
    """One field of a proposed change."""

    field: str
    before: str | None
    after: str | None


def _s(args: dict[str, JSON], name: str) -> str | None:
    value = args.get(name)
    return value if isinstance(value, str) else None


def _strs(args: dict[str, JSON], name: str) -> list[str]:
    value = args.get(name)
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _join(values: list[str] | tuple[str, ...]) -> str:
    return ", ".join(values)


def _create(args: dict[str, JSON]) -> list[FieldDiff]:
    out = [FieldDiff("project", None, _s(args, "project"))]
    out.append(FieldDiff("issue_type", None, _s(args, "issue_type")))
    out.append(FieldDiff("summary", None, _s(args, "summary")))
    if description := _s(args, "description"):
        out.append(FieldDiff("description", None, description))
    if priority := _s(args, "priority"):
        out.append(FieldDiff("priority", None, priority))
    for name in ("labels", "components"):
        if values := _strs(args, name):
            out.append(FieldDiff(name, None, _join(values)))
    return out


def _update(args: dict[str, JSON], current: Issue | None) -> list[FieldDiff]:
    out: list[FieldDiff] = []
    if (priority := _s(args, "priority")) is not None:
        before = current.priority if current else None
        if priority != before:
            out.append(FieldDiff("priority", before, priority))
    add, remove = _strs(args, "labels_add"), _strs(args, "labels_remove")
    if add or remove:
        have = sorted(current.labels) if current else []
        after = sorted((set(have) | set(add)) - set(remove))
        if current is None or after != have:
            before_text = _join(have) if current else None
            out.append(FieldDiff("labels", before_text, _join(after)))
    if isinstance(args.get("components"), list):
        wanted = _strs(args, "components")
        have_c = list(current.components) if current else []
        if current is None or set(wanted) != set(have_c):
            out.append(FieldDiff("components", _join(have_c) if current else None, _join(wanted)))
    if (duedate := _s(args, "duedate")) is not None:
        before_due = current.duedate if current else None
        if duedate != before_due:
            out.append(FieldDiff("duedate", before_due, duedate))
    return out


def _username(account: str | None, cfg: LockkeeperConfig) -> str | None:
    if account is None:
        return None
    for name, known in cfg.users.items():
        if known == account:
            return name
    return account


def action_diff(action: Action, current: Issue | None, cfg: LockkeeperConfig) -> list[FieldDiff]:
    """Return what the action changes, given the target's current state when it is known."""
    args = action.args
    match action.tool:
        case "create_issue":
            return _create(args)
        case "update_fields":
            return _update(args, current)
        case "transition_issue":
            return [FieldDiff("status", current.status if current else None, _s(args, "to_status"))]
        case "assign_issue":
            before = _username(current.assignee, cfg) if current else None
            return [FieldDiff("assignee", before, _s(args, "assignee"))]
        case "add_comment":
            return [FieldDiff("comment", None, _s(args, "body"))]
        case "link_issues":
            return [FieldDiff("link", None, f"{_s(args, 'link_type')} {_s(args, 'to_key')}")]
        case _:
            return []
