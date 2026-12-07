from pathlib import Path

import pytest

from lockkeeper.config import ConfigError, Policy, load_config

EXAMPLE = Path("lockkeeper.example.toml")

BASE = """
site_url = "https://x.atlassian.net"
restricted_projects = {restricted}
restricted_labels = []

[users]
lee = "acc-lee"

[[projects]]
key = "{key}"
leads = {leads}
{extra}
"""


def write(
    tmp_path: Path,
    key: str = "WEB",
    leads: str = '["lee"]',
    extra: str = "",
    restricted: str = "[]",
) -> Path:
    path = tmp_path / "c.toml"
    path.write_text(BASE.format(key=key, leads=leads, extra=extra, restricted=restricted))
    return path


def test_load_example_config() -> None:
    cfg = load_config(EXAMPLE)
    assert cfg.allowed_keys == ("API", "WEB")
    assert cfg.restricted_projects == {"HR"}
    assert cfg.restricted_labels == {"confidential"}
    assert cfg.users["dana"]
    project = cfg.project("WEB")
    assert project is not None
    assert project.leads == ("lee",)
    assert cfg.project("OPS") is None
    assert cfg.site_url == "https://mock.atlassian.net"


def test_policy_override_cannot_loosen(tmp_path: Path) -> None:
    ok = load_config(write(tmp_path, extra='policies = { transition_issue = "self" }'))
    project = ok.project("WEB")
    assert project is not None
    assert project.policies == {"transition_issue": Policy.SELF}
    with pytest.raises(ConfigError, match="sometimes"):
        load_config(write(tmp_path, extra='policies = { transition_issue = "sometimes" }'))


def test_rejects_bad_project_key(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        load_config(write(tmp_path, key="web"))
    assert str(exc.value) == "project key 'web' must match ^[A-Z][A-Z0-9_]+$"


def test_lead_must_be_user(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="ghost"):
        load_config(write(tmp_path, leads='["ghost"]'))


def test_restricted_project_never_allowed(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, restricted='["WEB"]'))
    assert cfg.allowed_keys == ()
