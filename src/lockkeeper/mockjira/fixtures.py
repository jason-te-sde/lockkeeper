"""Load mock Jira fixtures from YAML."""

from __future__ import annotations

from pathlib import Path

import yaml

from lockkeeper.jira.model import JSON


def load_fixture(path: Path) -> dict[str, JSON]:
    """Read a fixture file. The top level must be a mapping."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"fixture {path.name} must be a mapping at the top level")
    return {str(k): v for k, v in data.items()}
