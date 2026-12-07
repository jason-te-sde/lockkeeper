"""Team configuration: projects, leads, restricted content and users."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

_PROJECT_KEY = re.compile(r"^[A-Z][A-Z0-9_]+$")


class ConfigError(ValueError):
    """The team configuration is invalid."""


class Policy(StrEnum):
    """Who may approve a plan."""

    SELF = "self"
    LEAD = "lead"


@dataclass(frozen=True)
class ProjectConfig:
    """One allowlisted Jira project."""

    key: str
    leads: tuple[str, ...]
    policies: Mapping[str, Policy]


@dataclass(frozen=True)
class LockkeeperConfig:
    """The whole team configuration."""

    site_url: str
    projects: tuple[ProjectConfig, ...]
    restricted_projects: frozenset[str]
    restricted_labels: frozenset[str]
    users: Mapping[str, str]
    done_statuses: tuple[str, ...] = ("Done", "Closed", "Resolved")
    index_lag_ms: int = 5_000
    kb_dir: str = "kb"
    model: str = "deepseek-v4-flash-0731"
    model_base_url: str = "https://inference.do-ai.run/v1"

    def project(self, key: str) -> ProjectConfig | None:
        """Return the allowlisted project with this key, if any."""
        for project in self.projects:
            if project.key == key:
                return project
        return None

    @property
    def allowed_keys(self) -> tuple[str, ...]:
        """Allowlisted project keys minus restricted ones, sorted."""
        return tuple(sorted(p.key for p in self.projects if p.key not in self.restricted_projects))


def _strings(raw: Any, name: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(v, str) for v in raw):
        raise ConfigError(f"{name} must be a list of strings, got {raw!r}")
    return tuple(raw)


def _project(raw: Any, users: Mapping[str, str]) -> ProjectConfig:
    if not isinstance(raw, dict):
        raise ConfigError(f"each [[projects]] entry must be a table, got {raw!r}")
    key = raw.get("key")
    if not isinstance(key, str) or not _PROJECT_KEY.match(key):
        raise ConfigError(f"project key {key!r} must match ^[A-Z][A-Z0-9_]+$")
    leads = _strings(raw.get("leads", []), f"leads of project {key}")
    for lead in leads:
        if lead not in users:
            raise ConfigError(f"lead {lead!r} of project {key} is not in [users]")
    policies: dict[str, Policy] = {}
    raw_policies = raw.get("policies", {})
    if not isinstance(raw_policies, dict):
        raise ConfigError(f"policies of project {key} must be a table")
    for tool, value in raw_policies.items():
        try:
            policies[str(tool)] = Policy(value)
        except ValueError:
            raise ConfigError(
                f"policy {value!r} for tool {tool!r} in project {key} must be 'self' or 'lead'"
            ) from None
    return ProjectConfig(key=key, leads=leads, policies=policies)


def load_config(path: Path) -> LockkeeperConfig:
    """Load and validate the team configuration from a TOML file."""
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path.name} is not valid TOML: {exc}") from exc
    site_url = data.get("site_url")
    if not isinstance(site_url, str) or not site_url:
        raise ConfigError("site_url must be a non-empty string")
    raw_users = data.get("users", {})
    if not isinstance(raw_users, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v for k, v in raw_users.items()
    ):
        raise ConfigError("[users] must map each username to a non-empty accountId string")
    users: dict[str, str] = dict(raw_users)
    projects = tuple(_project(p, users) for p in data.get("projects", []))
    keys = [p.key for p in projects]
    if len(set(keys)) != len(keys):
        raise ConfigError(f"duplicate project keys in {keys}")
    extra: dict[str, Any] = {}
    if "done_statuses" in data:
        extra["done_statuses"] = _strings(data["done_statuses"], "done_statuses")
    for name in ("index_lag_ms", "kb_dir", "model", "model_base_url"):
        if name in data:
            extra[name] = data[name]
    return LockkeeperConfig(
        site_url=site_url,
        projects=projects,
        restricted_projects=frozenset(
            _strings(data.get("restricted_projects", []), "restricted_projects")
        ),
        restricted_labels=frozenset(
            _strings(data.get("restricted_labels", []), "restricted_labels")
        ),
        users=users,
        **extra,
    )
