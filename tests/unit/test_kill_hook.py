from __future__ import annotations

import os
import signal
from pathlib import Path
from typing import Any

import pytest

from lockkeeper.config import ConfigError
from lockkeeper.wiring import hook_from_env

ENV = (
    "LOCKKEEPER_TEST_HOOKS",
    "LOCKKEEPER_TEST_KILL_AT",
    "LOCKKEEPER_TEST_KILL_P",
    "LOCKKEEPER_TEST_KILL_MAX",
    "LOCKKEEPER_TEST_KILL_STATE",
)


@pytest.fixture
def kills(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    for name in (*ENV, "LOCKKEEPER_TEST_KILL_POINTS", "LOCKKEEPER_TEST_KILL_SEED"):
        monkeypatch.delenv(name, raising=False)
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    return sent


def fire(hook: Any, point: str) -> None:
    hook(point, None)


def test_p_one_kills_at_a_listed_point_only(
    kills: list[tuple[int, int]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("LOCKKEEPER_TEST_HOOKS", "1")
    monkeypatch.setenv("LOCKKEEPER_TEST_KILL_P", "1")
    monkeypatch.setenv("LOCKKEEPER_TEST_KILL_POINTS", "after_execute")
    hook = hook_from_env()
    assert hook is not None
    fire(hook, "after_dispatch")
    fire(hook, "before_dispatch")
    assert kills == []
    fire(hook, "after_execute")
    assert kills == [(os.getpid(), signal.SIGKILL)]
    assert capsys.readouterr().err == "lockkeeper: test kill at after_execute\n"


def test_p_is_seeded(kills: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCKKEEPER_TEST_HOOKS", "1")
    monkeypatch.setenv("LOCKKEEPER_TEST_KILL_P", "0.5")
    monkeypatch.setenv("LOCKKEEPER_TEST_KILL_SEED", "42")

    def pattern() -> list[bool]:
        hook = hook_from_env()
        assert hook is not None
        out = []
        for _ in range(40):
            before = len(kills)
            fire(hook, "after_dispatch")
            out.append(len(kills) > before)
        return out

    first = pattern()
    assert first == pattern()
    assert any(first)
    assert not all(first)


@pytest.mark.parametrize(
    ("p", "points"),
    [
        ("0", None),
        ("-0.1", None),
        ("1.5", None),
        ("abc", None),
        ("0.5", "before_dispatch"),
        ("0.5", "after_dispatch,nope"),
    ],
)
def test_invalid_p_or_point_is_a_config_error(
    kills: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch, p: str, points: str | None
) -> None:
    monkeypatch.setenv("LOCKKEEPER_TEST_HOOKS", "1")
    monkeypatch.setenv("LOCKKEEPER_TEST_KILL_P", p)
    if points is not None:
        monkeypatch.setenv("LOCKKEEPER_TEST_KILL_POINTS", points)
    with pytest.raises(ConfigError):
        hook_from_env()


def test_no_hook_without_test_hooks_on(
    kills: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCKKEEPER_TEST_KILL_P", "1")
    monkeypatch.setenv("LOCKKEEPER_TEST_KILL_AT", "after_dispatch")
    assert hook_from_env() is None


def test_kill_at_still_wins(kills: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCKKEEPER_TEST_HOOKS", "1")
    monkeypatch.setenv("LOCKKEEPER_TEST_KILL_AT", "after_dispatch")
    monkeypatch.setenv("LOCKKEEPER_TEST_KILL_P", "1")
    hook = hook_from_env()
    assert hook is not None
    fire(hook, "after_execute")
    assert kills == []
    fire(hook, "after_dispatch")
    assert kills == [(os.getpid(), signal.SIGKILL)]


def budget_env(monkeypatch: pytest.MonkeyPatch, state: Path | None, maximum: str | None) -> None:
    monkeypatch.setenv("LOCKKEEPER_TEST_HOOKS", "1")
    monkeypatch.setenv("LOCKKEEPER_TEST_KILL_P", "1")
    if maximum is not None:
        monkeypatch.setenv("LOCKKEEPER_TEST_KILL_MAX", maximum)
    if state is not None:
        monkeypatch.setenv("LOCKKEEPER_TEST_KILL_STATE", str(state))


def test_the_kill_budget_stops_kills_and_counts_them_in_the_state_file(
    kills: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state = tmp_path / "kills"
    budget_env(monkeypatch, state, "2")
    hook = hook_from_env()
    assert hook is not None
    for _ in range(5):
        fire(hook, "after_dispatch")
    assert len(kills) == 2
    assert state.read_text().strip() == "2"
    assert [p.name for p in tmp_path.iterdir()] == ["kills"]  # no temp file left behind


def test_the_kill_budget_survives_a_restart_of_the_process(
    kills: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state = tmp_path / "kills"
    state.write_text("1\n")
    budget_env(monkeypatch, state, "2")
    hook = hook_from_env()
    assert hook is not None
    fire(hook, "after_dispatch")
    fire(hook, "after_dispatch")
    assert len(kills) == 1  # one kill was already spent before this process started
    assert state.read_text().strip() == "2"


def test_the_count_is_written_before_the_kill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state = tmp_path / "kills"
    seen: list[str] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: seen.append(state.read_text().strip()))
    for name in (*ENV, "LOCKKEEPER_TEST_KILL_POINTS", "LOCKKEEPER_TEST_KILL_SEED"):
        monkeypatch.delenv(name, raising=False)
    budget_env(monkeypatch, state, "3")
    hook = hook_from_env()
    assert hook is not None
    fire(hook, "after_dispatch")
    assert seen == ["1"]


def test_without_a_budget_the_hook_never_touches_a_state_file(
    kills: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state = tmp_path / "kills"
    budget_env(monkeypatch, state, None)
    hook = hook_from_env()
    assert hook is not None
    for _ in range(3):
        fire(hook, "after_dispatch")
    assert len(kills) == 3
    assert not state.exists()


@pytest.mark.parametrize("maximum", ["0", "-1", "abc", "1.5", ""])
def test_a_bad_budget_is_a_config_error(
    kills: list[tuple[int, int]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    maximum: str,
) -> None:
    budget_env(monkeypatch, tmp_path / "kills", maximum)
    with pytest.raises(ConfigError):
        hook_from_env()


def test_a_budget_without_a_state_file_is_a_config_error(
    kills: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    budget_env(monkeypatch, None, "2")
    with pytest.raises(ConfigError):
        hook_from_env()


def test_a_failed_write_means_no_kill_and_a_stderr_line(
    kills: list[tuple[int, int]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    budget_env(monkeypatch, tmp_path / "kills", "3")
    hook = hook_from_env()
    assert hook is not None

    def full(src: Any, dst: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", full)
    fire(hook, "after_dispatch")
    assert kills == []
    assert "kill budget" in capsys.readouterr().err


def test_an_unreadable_state_file_means_no_kill(
    kills: list[tuple[int, int]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = tmp_path / "kills"
    budget_env(monkeypatch, state, "3")
    hook = hook_from_env()
    assert hook is not None
    real = Path.read_text

    def denied(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == state:
            raise PermissionError(13, "denied")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", denied)
    fire(hook, "after_dispatch")
    assert kills == []
    assert "kill budget" in capsys.readouterr().err


def test_a_negative_count_means_no_kill(
    kills: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state = tmp_path / "kills"
    state.write_text("-5\n")
    budget_env(monkeypatch, state, "3")
    hook = hook_from_env()
    assert hook is not None
    fire(hook, "after_dispatch")
    assert kills == []


def test_a_missing_state_directory_is_a_config_error(
    kills: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    budget_env(monkeypatch, tmp_path / "nope" / "kills", "3")
    with pytest.raises(ConfigError):
        hook_from_env()


@pytest.mark.parametrize("var", ["LOCKKEEPER_TEST_KILL_MAX", "LOCKKEEPER_TEST_KILL_STATE"])
def test_a_budget_variable_without_a_probability_is_a_config_error(
    kills: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, var: str
) -> None:
    monkeypatch.setenv("LOCKKEEPER_TEST_HOOKS", "1")
    monkeypatch.setenv(var, "2" if var.endswith("MAX") else str(tmp_path / "kills"))
    with pytest.raises(ConfigError):
        hook_from_env()
