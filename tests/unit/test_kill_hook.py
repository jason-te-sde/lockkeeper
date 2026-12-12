from __future__ import annotations

import os
import signal
from typing import Any

import pytest

from lockkeeper.config import ConfigError
from lockkeeper.wiring import hook_from_env

ENV = ("LOCKKEEPER_TEST_HOOKS", "LOCKKEEPER_TEST_KILL_AT", "LOCKKEEPER_TEST_KILL_P")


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
