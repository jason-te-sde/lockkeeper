"""Read tools. Every Jira string reaches the model inside a `<jira_data>` block."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field
from sluice.tools import ToolCallFailed, tool

from lockkeeper.jira.client import ISSUE_KEY, JiraBadRequest, JiraError, JiraNotFound
from lockkeeper.jira.gateway import JiraGateway, RestrictedError
from lockkeeper.jira.guard import JqlRejected

MAX_RESULT_CHARS = 8_000
TRUNCATED = "[truncated]"
DATA_TAG = "jira_data"


def escape_untrusted(text: str, tag: str) -> str:
    r"""Neutralise closing tags so text cannot end its data block early.

    Any `<`, optional blanks, `/`, optional blanks, then the tag name (case-insensitive) is
    rewritten to `<\\/tag`. The escaped text no longer parses as a closing tag. Readers see a
    backslash where the slash was; nothing else changes.
    """
    return re.sub(rf"<\s*/\s*({re.escape(tag)})", r"<\\/\1", text, flags=re.IGNORECASE)


def wrap_untrusted(tag: str, text: str) -> str:
    """Return text, escaped, inside `<tag>` and `</tag>` on lines of their own."""
    return f"<{tag}>\n{escape_untrusted(text, tag)}\n</{tag}>"


def wrap_jira_data(text: str) -> str:
    """Wrap Jira text in a `<jira_data>` block."""
    return wrap_untrusted(DATA_TAG, text)


def truncate(text: str) -> str:
    """Cut a result to `MAX_RESULT_CHARS` characters, ending with `[truncated]`."""
    if len(text) <= MAX_RESULT_CHARS:
        return text
    return text[: MAX_RESULT_CHARS - len(TRUNCATED)] + TRUNCATED


class SearchArgs(BaseModel):
    """Arguments of search_issues."""

    model_config = ConfigDict(extra="forbid")

    jql: str = Field(description="JQL query. It is always limited to the projects you may read.")
    limit: int = Field(default=20, ge=1, le=50, description="Maximum number of issues to return.")


class GetArgs(BaseModel):
    """Arguments of get_issue."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(description="Issue key such as WEB-12.")


def _line(text: str) -> str:
    return " ".join(text.split())


def read_tools(gw: JiraGateway) -> list[object]:
    """Build the read tools over a gateway."""
    site = gw.cfg.site_url.rstrip("/")
    by_account = {account: name for name, account in gw.cfg.users.items()}

    def person(account: str | None) -> str:
        if account is None:
            return "unassigned"
        return by_account.get(account, "unknown")

    @tool(level="read", name="search_issues")
    def search_issues(args: SearchArgs) -> str:
        """Search Jira issues with JQL. Returns one line per issue: KEY [status] summary - URL."""
        try:
            found = gw.search(args.jql, args.limit)
        except JqlRejected as exc:
            raise ToolCallFailed(f"JQL rejected: {exc}") from exc
        except JiraBadRequest as exc:
            raise ToolCallFailed(f"JQL rejected: {wrap_jira_data(str(exc))}") from exc
        except JiraError as exc:
            raise ToolCallFailed(_unavailable(exc)) from exc
        if not found:
            return "No matching issues."
        lines = [
            f"{i.key} [{_line(i.status)}] {_line(i.summary)} — {site}/browse/{i.key}" for i in found
        ]
        return truncate(wrap_jira_data("\n".join(lines)))

    @tool(level="read", name="get_issue")
    def get_issue(args: GetArgs) -> str:
        """Get one issue: fields, links, the last 10 comments and the available transitions."""
        key = args.key
        if not ISSUE_KEY.fullmatch(key):
            raise ToolCallFailed(f"invalid issue key {key!r}: expected a key such as WEB-12.")
        try:
            detail = gw.get_detail(key)
        except RestrictedError as exc:
            raise ToolCallFailed(f"{key} is restricted and cannot be read.") from exc
        except JiraNotFound as exc:
            raise ToolCallFailed(f"{key} was not found.") from exc
        except JiraError as exc:
            raise ToolCallFailed(_unavailable(exc)) from exc
        i = detail.issue
        links = "; ".join(f"{k.type} ({k.direction}): {k.other_key}" for k in i.links) or "none"
        comments = (
            "\n".join(f"- {c.id} {person(c.author)}: {c.body}" for c in detail.comments) or "none"
        )
        transitions = ", ".join(f"{t.name} -> {t.to_status}" for t in detail.transitions) or "none"
        text = "\n".join(
            [
                f"{i.key}: {_line(i.summary)}",
                f"URL: {site}/browse/{i.key}",
                f"Project: {i.project}",
                f"Type: {i.issuetype}",
                f"Status: {i.status}",
                f"Priority: {i.priority or 'none'}",
                f"Labels: {', '.join(i.labels) or 'none'}",
                f"Components: {', '.join(i.components) or 'none'}",
                f"Assignee: {person(i.assignee)}",
                f"Due: {i.duedate or 'none'}",
                f"Links: {links}",
                f"Transitions: {transitions}",
                f"Description:\n{i.description or '(empty)'}",
                f"Last comments:\n{comments}",
            ]
        )
        return truncate(wrap_jira_data(text))

    return [search_issues, get_issue]


def _unavailable(exc: JiraError) -> str:
    if exc.status in (401, 403):
        return "Jira refused the request."
    return "Jira is unavailable right now; try again later."
