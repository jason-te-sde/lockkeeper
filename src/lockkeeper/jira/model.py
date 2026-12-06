"""Plain data returned by the Jira client."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

type JSON = bool | int | float | str | list[JSON] | dict[str, JSON] | None


@dataclass(frozen=True)
class Link:
    """One issue link, seen from the issue that carries it."""

    type: str
    direction: Literal["inward", "outward"]
    other_key: str


@dataclass(frozen=True)
class Issue:
    """The Jira fields lockkeeper reads. `updated` is the raw string Jira sent."""

    key: str
    project: str
    issuetype: str
    summary: str
    description: str
    status: str
    status_category: str
    priority: str | None
    labels: tuple[str, ...]
    components: tuple[str, ...]
    duedate: str | None
    assignee: str | None
    reporter: str | None
    updated: str
    links: tuple[Link, ...]


@dataclass(frozen=True)
class Comment:
    """One issue comment with its body flattened to text."""

    id: str
    body: str
    author: str | None
    created: str


@dataclass(frozen=True)
class Transition:
    """A workflow transition available on an issue."""

    id: str
    name: str
    to_status: str
    to_category: str
