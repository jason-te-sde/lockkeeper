from __future__ import annotations

import os
import signal
import stat
import tempfile
from pathlib import Path
from typing import Any

import pytest

from conftest import BASE_FIXTURE, EXAMPLE_CONFIG
from lockkeeper import cli, mcp_server, wiring
from lockkeeper.config import ConfigError

KEY = "ab" * 16


def test_serve_help_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["serve", "--help"])
    assert raised.value.code == 0
    assert "--mock-fixture" in capsys.readouterr().out


def test_serve_without_a_binding_key_exits_two(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("LOCKKEEPER_BINDING_KEY", raising=False)
    assert cli.main(["serve", "--config", str(EXAMPLE_CONFIG)]) == 2
    assert "LOCKKEEPER_BINDING_KEY is not set" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("value", "reason"),
    [(None, "is not set"), ("ab" * 8, "need at least 32"), ("zz" * 16, "must be hex")],
)
def test_serve_without_a_usable_session_secret_exits_two(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str | None,
    reason: str,
) -> None:
    monkeypatch.setenv("LOCKKEEPER_BINDING_KEY", KEY)
    if value is None:
        monkeypatch.delenv("LOCKKEEPER_SESSION_SECRET", raising=False)
    else:
        monkeypatch.setenv("LOCKKEEPER_SESSION_SECRET", value)
    assert cli.main(["serve", "--config", str(EXAMPLE_CONFIG)]) == 2
    err = capsys.readouterr().err
    assert "LOCKKEEPER_SESSION_SECRET" in err
    assert reason in err


def test_the_session_secret_is_read_as_hex(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCKKEEPER_SESSION_SECRET", "ab" * 16)
    assert wiring.session_secret() == bytes.fromhex("ab" * 16)


def test_serve_without_a_config_exits_two(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("LOCKKEEPER_CONFIG", raising=False)
    monkeypatch.setenv("LOCKKEEPER_BINDING_KEY", KEY)
    assert cli.main(["serve"]) == 2
    assert "--config or LOCKKEEPER_CONFIG" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["zz" * 16, "ab" * 8])
def test_a_bad_binding_key_is_refused_with_the_reason(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("LOCKKEEPER_BINDING_KEY", value)
    with pytest.raises(ConfigError, match="LOCKKEEPER_BINDING_KEY"):
        wiring.binding_key()


def test_eval_needs_a_subcommand(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        cli.main(["eval"])
    assert stop.value.code == 2
    assert "run,report" in capsys.readouterr().err


def test_mcp_server_is_delegated(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def fake(argv: Any) -> int:
        seen.append(list(argv))
        return 7

    monkeypatch.setattr(mcp_server, "main", fake)
    assert cli.main(["mcp-server", "--allow-writes"]) == 7
    assert seen == [["--allow-writes"]]


def test_role_api_without_a_dsn_exits_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("LOCKKEEPER_DSN", raising=False)
    monkeypatch.setenv("LOCKKEEPER_BINDING_KEY", KEY)
    monkeypatch.setenv("LOCKKEEPER_SESSION_SECRET", KEY)
    assert cli.main(["serve", "--role", "api", "--config", str(EXAMPLE_CONFIG)]) == 2
    assert "lockkeeper: --role api needs LOCKKEEPER_DSN" in capsys.readouterr().err


def test_role_worker_refuses_a_mock_fixture(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LOCKKEEPER_DSN", "postgresql://nobody@127.0.0.1:1/none")
    monkeypatch.setenv("LOCKKEEPER_BINDING_KEY", KEY)
    monkeypatch.setenv("LOCKKEEPER_SESSION_SECRET", KEY)
    argv = ["serve", "--role", "worker", "--config", str(EXAMPLE_CONFIG)]
    assert cli.main([*argv, "--mock-fixture", str(BASE_FIXTURE)]) == 2
    assert "--mock-fixture" in capsys.readouterr().err


def test_scripted_load_and_demo_are_exclusive(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LOCKKEEPER_BINDING_KEY", KEY)
    monkeypatch.setenv("LOCKKEEPER_SESSION_SECRET", KEY)
    argv = ["serve", "--config", str(EXAMPLE_CONFIG), "--scripted-load", "--scripted-demo"]
    assert cli.main(argv) == 2
    assert "--scripted-load and --scripted-demo" in capsys.readouterr().err


def test_the_placeholder_app_answers_404() -> None:
    from starlette.testclient import TestClient

    assert TestClient(cli._placeholder_app()).get("/anything").status_code == 404


# -- credentials -------------------------------------------------------------------------------


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **values: str) -> None:
    monkeypatch.setenv("LOCKKEEPER_BINDING_KEY", KEY)
    monkeypatch.setenv("LOCKKEEPER_SESSION_SECRET", KEY)
    monkeypatch.delenv("LOCKKEEPER_JIRA_ENV_FILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in mcp_server.CREDENTIAL_KEYS:
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


def test_credentials_come_from_the_named_file_and_the_same_file_is_used(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "creds.env"
    path.write_text("JIRA_BASE_URL=https://x.example\nJIRA_EMAIL=a@b.c\nJIRA_API_TOKEN=tok\n")
    path.chmod(0o600)
    _env(monkeypatch, tmp_path, LOCKKEEPER_JIRA_ENV_FILE=str(path))
    import contextlib

    with contextlib.ExitStack() as stack:
        found, used = wiring._credentials(stack)
    assert used == path
    assert found["JIRA_BASE_URL"] == "https://x.example"


def test_a_group_readable_credentials_file_is_refused_without_its_contents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "creds.env"
    path.write_text("JIRA_BASE_URL=https://x.example\nJIRA_EMAIL=a@b.c\nJIRA_API_TOKEN=tok-9\n")
    path.chmod(0o644)
    _env(monkeypatch, tmp_path, LOCKKEEPER_JIRA_ENV_FILE=str(path))
    import contextlib

    with contextlib.ExitStack() as stack, pytest.raises(ConfigError) as raised:
        wiring._credentials(stack)
    assert "tok-9" not in str(raised.value)


def test_credentials_fall_back_to_the_environment_through_a_private_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _env(
        monkeypatch,
        tmp_path,
        JIRA_BASE_URL="https://env.example",
        JIRA_EMAIL="e@x.y",
        JIRA_API_TOKEN="tok-env",
    )
    import contextlib

    with contextlib.ExitStack() as stack:
        found, used = wiring._credentials(stack)
        assert found["JIRA_API_TOKEN"] == "tok-env"
        assert stat.S_IMODE(used.stat().st_mode) == 0o600
        assert "tok-env" in used.read_text()
    assert not used.exists()


def test_missing_settings_are_named_but_not_valued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _env(monkeypatch, tmp_path, JIRA_BASE_URL="https://env.example", JIRA_API_TOKEN="tok-env")
    import contextlib

    with contextlib.ExitStack() as stack, pytest.raises(ConfigError) as raised:
        wiring._credentials(stack)
    assert "JIRA_EMAIL" in str(raised.value)
    assert "tok-env" not in str(raised.value)


# -- test hook ---------------------------------------------------------------------------------


def test_the_kill_hook_is_off_unless_test_hooks_are_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LOCKKEEPER_TEST_HOOKS", raising=False)
    monkeypatch.setenv("LOCKKEEPER_TEST_KILL_AT", "after_dispatch")
    assert wiring.hook_from_env() is None
    monkeypatch.setenv("LOCKKEEPER_TEST_HOOKS", "1")
    monkeypatch.delenv("LOCKKEEPER_TEST_KILL_AT")
    assert wiring.hook_from_env() is None


def test_the_kill_hook_kills_only_at_after_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCKKEEPER_TEST_HOOKS", "1")
    monkeypatch.setenv("LOCKKEEPER_TEST_KILL_AT", "after_dispatch")
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    hook = wiring.hook_from_env()
    assert hook is not None
    hook("before_dispatch", None)  # type: ignore[arg-type]
    assert sent == []
    hook("after_dispatch", None)  # type: ignore[arg-type]
    assert sent == [(os.getpid(), signal.SIGKILL)]


# -- serve failures and signals ----------------------------------------------------------------


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_serve_fails_when_the_api_port_is_taken(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import socket

    from conftest import BASE_FIXTURE

    _env(monkeypatch, tmp_path)
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        code = cli.main(
            [
                "serve",
                "--config",
                str(EXAMPLE_CONFIG),
                "--mock-fixture",
                str(BASE_FIXTURE),
                "--scripted-demo",
                "--scripted-demo",
                "--mock-port",
                str(_free_port()),
                "--port",
                str(port),
            ]
        )
    assert code == 1
    assert f"cannot listen on 127.0.0.1:{port}" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_a_signal_during_the_build_still_cleans_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from conftest import BASE_FIXTURE

    _env(monkeypatch, tmp_path)
    real = wiring.build_service

    def build_then_signal(*args: Any, **kwargs: Any) -> Any:
        built = real(*args, **kwargs)
        assert list(tmp_path.iterdir()) != []
        os.kill(os.getpid(), signal.SIGTERM)
        return built

    monkeypatch.setattr("lockkeeper.cli.build_service", build_then_signal)
    before = signal.getsignal(signal.SIGTERM)
    code = cli.main(
        [
            "serve",
            "--config",
            str(EXAMPLE_CONFIG),
            "--mock-fixture",
            str(BASE_FIXTURE),
            "--scripted-demo",
            "--mock-port",
            str(_free_port()),
            "--port",
            str(_free_port()),
        ]
    )
    assert code == 0
    assert list(tmp_path.iterdir()) == []
    assert signal.getsignal(signal.SIGTERM) == before


def test_mock_jira_rejects_a_bad_write_delay(capsys: pytest.CaptureFixture[str]) -> None:
    from conftest import BASE_FIXTURE

    code = cli.main(["mock-jira", "--fixture", str(BASE_FIXTURE), "--write-delay-ms", "9:1"])
    assert code == 2
    assert "MIN:MAX" in capsys.readouterr().err
