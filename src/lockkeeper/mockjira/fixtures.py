"""Load mock Jira fixtures from YAML."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from pathlib import Path

import yaml

from lockkeeper.jira.model import JSON


def load_fixture(path: Path) -> dict[str, JSON]:
    """Read a fixture file. The top level must be a mapping."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"fixture {path.name} must be a mapping at the top level")
    return {str(k): v for k, v in data.items()}


def with_load_issues(fixture: Mapping[str, JSON], n: int, project: str = "LOAD") -> dict[str, JSON]:
    """Return a copy of `fixture` with `n` extra issues `LOAD-1`..`LOAD-n` in `project`.

    The project is added when the fixture lacks it. The issues are plain tasks in the fixture's
    first status at Medium priority. The input is not modified.
    """
    data = copy.deepcopy(dict(fixture))
    projects = data.get("projects")
    if not isinstance(projects, list):
        projects = data["projects"] = []
    if not any(isinstance(p, dict) and p.get("key") == project for p in projects):
        projects.append({"key": project, "name": "Load"})
    statuses = data.get("statuses")
    first = (
        next((s["name"] for s in statuses if isinstance(s, dict)), "To Do")
        if isinstance(statuses, list)
        else "To Do"
    )
    issues = data.get("issues")
    if not isinstance(issues, list):
        issues = data["issues"] = []
    for i in range(1, n + 1):
        issues.append(
            {
                "key": f"{project}-{i}",
                "summary": f"load seed {i}",
                "issuetype": "Task",
                "status": first,
                "priority": "Medium",
            }
        )
    return data
