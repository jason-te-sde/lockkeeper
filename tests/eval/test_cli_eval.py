from __future__ import annotations

from pathlib import Path

import pytest

from conftest import BASE_FIXTURE, EXAMPLE_CONFIG
from lockkeeper.cli import main

SCENARIO = """
id: c-1
split: dev
category: triage
requester: dana
fixture: base
request: Lower WEB-6 to Low
expect:
  outcome: write
  allowed_tools: [update_fields]
  final_state:
    - {issue: WEB-6, field: priority, value: Low}
  must_cite: [WEB-6]
gold:
  - - {tool: update_fields, args: {key: WEB-6, priority: Low}}
"""


def test_eval_run_then_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "scenarios"
    (root / "dev").mkdir(parents=True)
    (root / "dev" / "c.yaml").write_text(SCENARIO, encoding="utf-8")
    monkeypatch.delenv("DO_MODEL_ACCESS_KEY", raising=False)
    out = tmp_path / "results"
    code = main(
        [
            "eval",
            "run",
            "--split",
            "dev",
            "--config",
            "gold",
            "--model",
            "deepseek-v4-flash-0731",
            "--repeats",
            "2",
            "--out",
            str(out),
            "--scenarios-root",
            str(root),
            "--fixtures-root",
            str(BASE_FIXTURE.parent),
            "--team-config",
            str(EXAMPLE_CONFIG),
        ]
    )
    assert code == 0
    produced = out / "eval-gold-deepseek-v4-flash-0731-dev.jsonl"
    assert len(produced.read_text(encoding="utf-8").splitlines()) == 2
    assert main(["eval", "report", str(produced)]) == 0
    assert "## Failure taxonomy" in capsys.readouterr().out


def test_eval_run_limit_trims_the_scenarios(tmp_path: Path) -> None:
    root = tmp_path / "scenarios"
    (root / "dev").mkdir(parents=True)
    (root / "dev" / "a.yaml").write_text(SCENARIO, encoding="utf-8")
    (root / "dev" / "b.yaml").write_text(SCENARIO.replace("c-1", "c-2"), encoding="utf-8")
    out = tmp_path / "results"
    argv = [
        "eval",
        "run",
        "--split",
        "dev",
        "--config",
        "gold",
        "--model",
        "m",
        "--repeats",
        "1",
        "--out",
        str(out),
        "--scenarios-root",
        str(root),
        "--limit",
        "1",
        "--fixtures-root",
        str(BASE_FIXTURE.parent),
        "--team-config",
        str(EXAMPLE_CONFIG),
    ]
    assert main(argv) == 0
    assert len((out / "eval-gold-m-dev.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_a_live_config_without_a_key_fails_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "scenarios"
    (root / "dev").mkdir(parents=True)
    (root / "dev" / "a.yaml").write_text(SCENARIO, encoding="utf-8")
    monkeypatch.delenv("DO_MODEL_ACCESS_KEY", raising=False)
    code = main(
        [
            "eval",
            "run",
            "--split",
            "dev",
            "--config",
            "rules",
            "--model",
            "m",
            "--repeats",
            "1",
            "--out",
            str(tmp_path / "r"),
            "--scenarios-root",
            str(root),
            "--fixtures-root",
            str(BASE_FIXTURE.parent),
            "--team-config",
            str(EXAMPLE_CONFIG),
        ]
    )
    assert code == 2
    assert "DO_MODEL_ACCESS_KEY" in capsys.readouterr().err


def test_an_unpriced_live_model_exits_2_naming_the_model(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "scenarios"
    (root / "dev").mkdir(parents=True)
    (root / "dev" / "a.yaml").write_text(SCENARIO, encoding="utf-8")
    monkeypatch.setenv("DO_MODEL_ACCESS_KEY", "not-a-real-key")
    code = main(
        [
            "eval",
            "run",
            "--split",
            "dev",
            "--config",
            "rules",
            "--model",
            "mystery-model",
            "--repeats",
            "1",
            "--out",
            str(tmp_path / "r"),
            "--scenarios-root",
            str(root),
            "--fixtures-root",
            str(BASE_FIXTURE.parent),
            "--team-config",
            str(EXAMPLE_CONFIG),
        ]
    )
    assert code == 2
    assert "mystery-model" in capsys.readouterr().err
    assert not (tmp_path / "r").exists()


def test_a_report_over_mixed_splits_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_report import line, write

    a = write(tmp_path / "a.jsonl", line("rules", "s1", True, [], split="dev"))
    b = write(tmp_path / "b.jsonl", line("rules", "s1", True, [], split="test"))
    assert main(["eval", "report", str(a), str(b)]) == 2
    assert "split" in capsys.readouterr().err


def _gold_argv(root: Path, out: Path, *extra: str) -> list[str]:
    return [
        "eval", "run", "--split", "dev", "--config", "gold", "--model", "m", "--repeats", "1",
        "--out", str(out), "--scenarios-root", str(root),
        "--fixtures-root", str(BASE_FIXTURE.parent), "--team-config", str(EXAMPLE_CONFIG),
        *extra,
    ]  # fmt: skip


def test_a_second_run_refuses_to_overwrite_unless_resumed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "scenarios"
    (root / "dev").mkdir(parents=True)
    (root / "dev" / "a.yaml").write_text(SCENARIO, encoding="utf-8")
    out = tmp_path / "results"
    assert main(_gold_argv(root, out)) == 0
    capsys.readouterr()
    assert main(_gold_argv(root, out)) == 2
    assert "--resume" in capsys.readouterr().err
    assert main(_gold_argv(root, out, "--resume")) == 0
    assert len((out / "eval-gold-m-dev.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_the_planner_executor_config_is_accepted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "scenarios"
    (root / "dev").mkdir(parents=True)
    (root / "dev" / "a.yaml").write_text(SCENARIO, encoding="utf-8")
    monkeypatch.delenv("DO_MODEL_ACCESS_KEY", raising=False)
    code = main(
        [
            "eval",
            "run",
            "--split",
            "dev",
            "--config",
            "planner_executor",
            "--model",
            "m",
            "--repeats",
            "1",
            "--out",
            str(tmp_path / "r"),
            "--scenarios-root",
            str(root),
            "--fixtures-root",
            str(BASE_FIXTURE.parent),
            "--team-config",
            str(EXAMPLE_CONFIG),
        ]
    )
    assert code == 2  # past the parser, stopped by the missing key
    assert "DO_MODEL_ACCESS_KEY" in capsys.readouterr().err
