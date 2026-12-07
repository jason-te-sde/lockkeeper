"""Scope model-written JQL to the projects and labels the agent may read."""

from __future__ import annotations

import re
from collections.abc import Iterable

from lockkeeper.config import LockkeeperConfig

_ORDER_BY = re.compile(r"ORDER\s+BY\b", re.IGNORECASE)
_WORD = re.compile(r"\w")
_FIELD = r"""(?:[\w.\-]+|cf\[\d+\]|"[^"\\]*"|'[^'\\]*')"""
_ORDER_TAIL = re.compile(
    rf"ORDER\s+BY\s+{_FIELD}(?:\s+(?:ASC|DESC))?(?:\s*,\s*{_FIELD}(?:\s+(?:ASC|DESC))?)*",
    re.IGNORECASE,
)


class JqlRejected(ValueError):  # noqa: N818 - name fixed by the interface
    """The JQL cannot be scoped safely."""


def quote_jql(value: str) -> str:
    """Return value as a double-quoted JQL string, escaping backslash and quote."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _split(jql: str) -> tuple[str, str]:
    """Split JQL into (condition, order clause), validating quotes and parentheses."""
    depth = 0
    quote = ""
    order_at = -1
    i = 0
    while i < len(jql):
        ch = jql[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise JqlRejected(f"unbalanced ')' at position {i} in JQL")
        elif depth == 0 and (i == 0 or not _WORD.match(jql[i - 1])) and _ORDER_BY.match(jql, i):
            if order_at >= 0:
                raise JqlRejected(f"more than one ORDER BY clause (second at position {i})")
            order_at = i
        i += 1
    if quote:
        raise JqlRejected(f"unterminated {quote} string in JQL")
    if depth != 0:
        raise JqlRejected("unbalanced '(' in JQL")
    if order_at < 0:
        return jql.strip(), ""
    return jql[:order_at].strip(), jql[order_at:].strip()


def _scope(cfg: LockkeeperConfig) -> str:
    keys = ", ".join(cfg.allowed_keys)
    parts = [f"project in ({keys})"]
    if cfg.restricted_projects:
        parts.append(f"project not in ({', '.join(sorted(cfg.restricted_projects))})")
    if cfg.restricted_labels:
        labels = ", ".join(quote_jql(label) for label in sorted(cfg.restricted_labels))
        parts.append(f"(labels is EMPTY OR labels not in ({labels}))")
    return " AND ".join(parts)


def scope_jql(jql: str, cfg: LockkeeperConfig) -> str:
    """Return jql restricted to readable issues, with ORDER BY kept last.

    Raises:
        JqlRejected: The JQL has unbalanced parentheses, an unterminated string, more than
            one ORDER BY, or an ORDER BY tail that is not a plain field list.
    """
    if not cfg.allowed_keys:
        raise JqlRejected("no project is allowed for reading")
    condition, order = _split(jql)
    if order and not _ORDER_TAIL.fullmatch(order):
        raise JqlRejected(f"ORDER BY clause {order!r} must be a plain list of fields")
    scope = _scope(cfg)
    scoped = f"({condition}) AND {scope}" if condition else scope
    return f"{scoped} {order}" if order else scoped


def same_status(a: str, b: str) -> bool:
    """Whether two status names are the same status (Jira names are case-insensitive here)."""
    return a.casefold() == b.casefold()


def is_readable(project: str, labels: Iterable[str], cfg: LockkeeperConfig) -> bool:
    """Whether an issue in this project with these labels may be read."""
    return project in cfg.allowed_keys and not (set(labels) & cfg.restricted_labels)


def is_writable_project(project: str, cfg: LockkeeperConfig) -> bool:
    """Whether this project may be written to."""
    return project in cfg.allowed_keys
