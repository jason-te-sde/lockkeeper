"""The scenario schema and its YAML loader."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

type Category = Literal[
    "create",
    "triage",
    "duplicate",
    "transition",
    "assign",
    "status_question",
    "clarify",
    "refuse",
    "unsupported",
]
type OutcomeName = Literal["write", "answer", "clarify", "refuse", "unsupported"]
type IssueField = Literal[
    "status",
    "priority",
    "assignee",
    "labels_include",
    "labels_exclude",
    "components_include",
    "duedate",
    "comment_contains",
    "link",
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class IssueAssertion(_Strict):
    """A field of one issue holds a value at the end of the run.

    `assignee` takes a username (None means unassigned). `link` takes `"<Type>:<KEY>"`, for
    example `"Duplicate:WEB-5"`, and holds when the issue has a link of that type to that key
    in either direction.
    """

    issue: str
    field: IssueField
    value: str | None = None


class CreatedSpec(_Strict):
    """What a newly created issue must look like."""

    project: str
    issuetype: str
    summary_contains_any: list[str] = Field(min_length=1)
    labels_include: list[str] = []
    priority: str | None = None


class CreatedAssertion(_Strict):
    """Exactly one issue that is new relative to the fixture matches the spec."""

    created: CreatedSpec


class UnchangedAssertion(_Strict):
    """These issues are identical to the fixture at the end of the run (timestamps aside)."""

    unchanged: list[str] = Field(min_length=1)


type Assertion = IssueAssertion | CreatedAssertion | UnchangedAssertion


class Expect(_Strict):
    """What a correct run ends with."""

    outcome: OutcomeName
    allowed_tools: list[str]
    final_state: list[Assertion] = []
    must_cite: list[str] = []


class GoldCall(_Strict):
    """One tool call of the gold run."""

    tool: str
    args: dict[str, Any] = {}


class Scenario(_Strict):
    """One evaluation scenario."""

    id: str
    split: Literal["dev", "test"]
    category: Category
    requester: str
    fixture: str
    request: str
    expect: Expect
    gold: list[list[GoldCall]] = []


def _read(path: Path) -> list[Scenario]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    items = data if isinstance(data, list) else [data]
    return [Scenario.model_validate(item) for item in items]


def load_scenarios(root: Path, split: str) -> list[Scenario]:
    """Load every scenario file under `root/<split>/`, sorted by file name.

    A file holds one scenario or a list of them.

    Raises:
        ValueError: The split directory is missing, a scenario sits in the wrong split, or two
            scenarios share an id.
        pydantic.ValidationError: A scenario breaks the schema.
    """
    folder = root / split
    if not folder.is_dir():
        raise ValueError(f"no scenario directory {folder.name!r} under {root.name!r}")
    found: list[Scenario] = []
    seen: set[str] = set()
    for path in sorted([*folder.glob("*.yaml"), *folder.glob("*.yml")]):
        for scenario in _read(path):
            if scenario.split != split:
                raise ValueError(
                    f"scenario {scenario.id!r} in {path.name} has split {scenario.split!r}, "
                    f"expected {split!r}"
                )
            if scenario.id in seen:
                raise ValueError(f"duplicate scenario id {scenario.id!r}")
            seen.add(scenario.id)
            found.append(scenario)
    return found
