from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar

import pytest

from conftest import BASE_FIXTURE, EXAMPLE_CONFIG
from lockkeeper import mcp_server
from lockkeeper.kb import KnowledgeBase


class _Capture:
    seen: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, gw: Any, kb: Any, *, read_only: bool) -> None:
        self.seen.append({"kb": kb, "read_only": read_only})

    def run(self) -> None:
        return None


@pytest.mark.parametrize(("flags", "read_only"), [([], True), (["--allow-writes"], False)])
def test_the_server_is_read_only_unless_writes_are_allowed(
    monkeypatch: pytest.MonkeyPatch, flags: list[str], read_only: bool
) -> None:
    _Capture.seen = []
    monkeypatch.setattr(mcp_server, "LockkeeperServer", _Capture)
    argv = ["--config", str(EXAMPLE_CONFIG), "--mock-fixture", str(BASE_FIXTURE), *flags]
    assert mcp_server.main(argv) == 0
    assert [s["read_only"] for s in _Capture.seen] == [read_only]


def test_a_missing_kb_directory_means_no_knowledge_base(tmp_path: Path) -> None:
    assert KnowledgeBase.load_if_present(tmp_path / "missing") is None
    (tmp_path / "kb").mkdir()
    assert KnowledgeBase.load_if_present(tmp_path / "kb") is not None


def test_the_server_and_serve_agree_on_a_missing_kb_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = tmp_path / "team.toml"
    config.write_text(EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
    _Capture.seen = []
    monkeypatch.setattr(mcp_server, "LockkeeperServer", _Capture)
    argv = ["--config", str(config), "--mock-fixture", str(BASE_FIXTURE)]
    assert mcp_server.main(argv) == 0
    assert _Capture.seen[0]["kb"] is None


def test_the_server_keeps_httpx_request_lines_off_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    import logging

    logging.getLogger("httpx").setLevel(logging.INFO)
    monkeypatch.setattr(mcp_server, "LockkeeperServer", _Capture)
    argv = ["--config", str(EXAMPLE_CONFIG), "--mock-fixture", str(BASE_FIXTURE)]
    assert mcp_server.main(argv) == 0
    assert logging.getLogger("httpx").level == logging.WARNING
