"""Read tools. Jira text reaches the model inside `<jira_data>`, KB text inside `<kb_data>`."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field
from sluice.tools import ToolCallFailed, tool

from lockkeeper.jira.client import ISSUE_KEY, JiraBadRequest, JiraError, JiraNotFound
from lockkeeper.jira.gateway import JiraGateway, RestrictedError
from lockkeeper.jira.guard import JqlRejected
from lockkeeper.kb import KnowledgeBase

MAX_RESULT_CHARS = 8_000
TRUNCATED = "[truncated]"
DATA_TAG = "jira_data"
KB_TAG = "kb_data"
_CLOSER = re.compile(r"<[\s\u200b-\u200f\u2028\u2029\u2060\ufeff]*/")


def escape_untrusted(text: str, tag: str) -> str:
    r"""Neutralise every closing-tag opener so text cannot end its data block early.

    Each `<` followed by optional blanks or zero-width characters and a `/` becomes `<\/`, whatever
    tag follows. Readers see a backslash where the slash was; nothing else changes. `tag` is
    kept in the signature so callers state which block they are escaping for.
    """
    del tag
    return _CLOSER.sub(r"<\\/", text)


def wrap_untrusted(tag: str, text: str, *, limit: int | None = None) -> str:
    """Return text, escaped, inside `<tag>` and `</tag>` on lines of their own.

    With `limit`, the inner text is cut so the whole result fits in `limit` characters, and
    `[truncated]` follows the closing tag.
    """
    inner = escape_untrusted(text, tag)
    head, tail = f"<{tag}>\n", f"\n</{tag}>"
    whole = head + inner + tail
    if limit is None or len(whole) <= limit:
        return whole
    room = limit - len(head) - len(tail) - len("\n" + TRUNCATED)
    return head + inner[: max(room, 0)] + tail + "\n" + TRUNCATED


def wrap_jira_data(text: str, *, limit: int | None = None) -> str:
    """Wrap Jira text in a `<jira_data>` block."""
    return wrap_untrusted(DATA_TAG, text, limit=limit)


class SearchArgs(BaseModel):
    """Arguments of search_issues."""

    model_config = ConfigDict(extra="forbid")

    jql: str = Field(description="JQL query. It is always limited to the projects you may read.")
    limit: int = Field(default=20, ge=1, le=50, description="Maximum number of issues to return.")


class KbArgs(BaseModel):
    """Arguments of search_kb."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(description="What to look up in the team's norms.")


class GetArgs(BaseModel):
    """Arguments of get_issue."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(description="Issue key such as WEB-12.")


def _line(text: str) -> str:
    return " ".join(text.split())


def read_tools(gw: JiraGateway, kb: KnowledgeBase | None = None) -> list[object]:
    """Build the read tools over a gateway; `search_kb` is included only when `kb` is given."""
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
        return wrap_jira_data("\n".join(lines), limit=MAX_RESULT_CHARS)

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
        links = (
            "; ".join(f"{k.type} ({k.direction}): {k.other_key}" for k in detail.links) or "none"
        )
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
        return wrap_jira_data(text, limit=MAX_RESULT_CHARS)

    tools: list[object] = [search_issues, get_issue]
    if kb is not None:
        tools.append(_search_kb_tool(kb))
    return tools


def _search_kb_tool(kb: KnowledgeBase) -> object:
    @tool(level="read", name="search_kb")
    def search_kb(args: KbArgs) -> str:
        """Search the team's norms. Returns passages as [kb/file.md#section] Title, then text."""
        found = kb.search(args.query)
        if not found:
            return "No matching passages."
        text = "\n\n".join(f"[{p.ref}] {p.title}\n{p.text}" for p in found)
        return wrap_untrusted(KB_TAG, text, limit=MAX_RESULT_CHARS)

    return search_kb


def _unavailable(exc: JiraError) -> str:
    if exc.status in (401, 403):
        return "Jira refused the request."
    return "Jira is unavailable right now; try again later."
