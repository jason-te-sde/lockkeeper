from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from lockkeeper.cluster import cpusample, driver

SUMMARY = {
    "node": {"nodeName": "n1", "cpu": {"usageCoreNanoSeconds": 9_000_000_000}},
    "pods": [
        {
            "podRef": {"name": "lockkeeper-worker-a", "namespace": "lockkeeper"},
            "cpu": {"usageCoreNanoSeconds": 5_000_000_000},
        },
        {
            "podRef": {"name": "cilium-x", "namespace": "kube-system"},
            "cpu": {"usageCoreNanoSeconds": 1_000_000_000},
        },
        {"podRef": {"name": "starting", "namespace": "lockkeeper"}},  # no CPU reading yet
    ],
}

CPU_STAT = """usage_usec 1288904479
user_usec 1000000000
system_usec 288904479
nr_periods 13747
nr_throttled 11034
throttled_usec 631447205
"""


def test_parse_summary_reads_the_node_and_every_pod_with_a_reading() -> None:
    node, pods = cpusample.parse_summary(SUMMARY)
    assert node == 9_000_000_000
    assert pods == [
        {"namespace": "lockkeeper", "pod": "lockkeeper-worker-a", "usage_ns": 5_000_000_000},
        {"namespace": "kube-system", "pod": "cilium-x", "usage_ns": 1_000_000_000},
    ]


def test_parse_summary_without_a_node_reading_returns_none() -> None:
    assert cpusample.parse_summary({"node": {"nodeName": "n1"}, "pods": []}) == (None, [])


def test_parse_cpu_stat_keeps_the_four_counters() -> None:
    assert cpusample.parse_cpu_stat(CPU_STAT) == {
        "usage_usec": 1288904479,
        "nr_periods": 13747,
        "nr_throttled": 11034,
        "throttled_usec": 631447205,
    }


@pytest.mark.parametrize(("text", "want"), [("3890m", 3890), ("4", 4000), ("0.5", 500)])
def test_millicores_parses_kubernetes_cpu_quantities(text: str, want: int) -> None:
    assert cpusample.millicores(text) == want


NODES = {
    "items": [
        {"metadata": {"name": "n1"}, "status": {"allocatable": {"cpu": "3890m"}}},
        {"metadata": {"name": "n2"}, "status": {"allocatable": {"cpu": "3890m"}}},
    ]
}
PODS = {
    "items": [
        {"metadata": {"name": "lockkeeper-worker-a"}, "status": {"phase": "Running"}},
        {"metadata": {"name": "loadgen-x"}, "status": {"phase": "Succeeded"}},
    ]
}


def fake_kube(fail_node: str | None = None, fail_exec: bool = False) -> Any:
    calls: list[list[str]] = []

    def kube(ctx: driver.Ctx, args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        if args[:2] == ["get", "nodes"]:
            out = json.dumps(NODES)
        elif args[:2] == ["get", "pods"]:
            out = json.dumps(PODS)
        elif args[:2] == ["get", "--raw"]:
            node = args[2].split("/")[4]
            if node == fail_node:
                raise subprocess.CalledProcessError(1, "kubectl", "", "no agent available")
            doc = json.loads(json.dumps(SUMMARY))
            doc["node"]["nodeName"] = node
            out = json.dumps(doc)
        elif args[0] == "exec":
            if fail_exec:
                raise subprocess.TimeoutExpired("kubectl", 15)
            out = CPU_STAT
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess(args, 0, out, "")

    kube.calls = calls  # type: ignore[attr-defined]
    return kube


def test_a_round_reads_every_node_and_execs_only_into_running_pods(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    kube = fake_kube()
    monkeypatch.setattr(driver, "kube", kube)
    rows = cpusample.sample_round(driver.Ctx(tmp_path), "2026-12-19T10:00:00Z")
    nodes = [r for r in rows if r["kind"] == "node"]
    assert [(r["node"], r["usage_ns"], r["allocatable_m"]) for r in nodes] == [
        ("n1", 9_000_000_000, 3890),
        ("n2", 9_000_000_000, 3890),
    ]
    pods = [r for r in rows if r["kind"] == "pod"]
    assert {(r["node"], r["pod"]) for r in pods} == {
        ("n1", "lockkeeper-worker-a"),
        ("n1", "cilium-x"),
        ("n2", "lockkeeper-worker-a"),
        ("n2", "cilium-x"),
    }
    cgroups = [r for r in rows if r["kind"] == "cgroup"]
    assert [r["pod"] for r in cgroups] == ["lockkeeper-worker-a"]
    assert cgroups[0]["nr_throttled"] == 11034
    assert all(r["t"] == "2026-12-19T10:00:00Z" for r in rows)
    execs = [c for c in kube.calls if c[0] == "exec"]
    assert execs == [["exec", "lockkeeper-worker-a", "--", "cat", "/sys/fs/cgroup/cpu.stat"]]


def test_a_failed_read_is_recorded_and_the_round_goes_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(driver, "kube", fake_kube(fail_node="n1", fail_exec=True))
    rows = cpusample.sample_round(driver.Ctx(tmp_path), "t")
    errors = [(r["what"], r["error"]) for r in rows if r["kind"] == "error"]
    assert errors == [
        ("summary n1", "CalledProcessError"),
        ("cpu.stat lockkeeper-worker-a", "TimeoutExpired"),
    ]
    assert [r["node"] for r in rows if r["kind"] == "node"] == ["n2"]


def test_sampling_stops_at_its_deadline_and_appends_every_round(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(driver, "kube", fake_kube())
    clock = {"now": 0.0}
    monkeypatch.setattr("lockkeeper.cluster.cpusample.time.monotonic", lambda: clock["now"])

    def sleep(seconds: float) -> None:
        clock["now"] += seconds

    monkeypatch.setattr("lockkeeper.cluster.cpusample.time.sleep", sleep)
    out = tmp_path / "cpu"
    rounds = cpusample.sample(driver.Ctx(out), interval_s=30, max_s=95, until_pid=None)
    assert rounds == 4  # at 0, 30, 60 and 90 s
    lines = (out / "cpu_samples.jsonl").read_text().splitlines()
    assert len([x for x in lines if json.loads(x)["kind"] == "node"]) == 8


def test_sampling_stops_when_the_watched_process_is_gone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(driver, "kube", fake_kube())
    monkeypatch.setattr("lockkeeper.cluster.cpusample.time.sleep", lambda s: None)
    alive = iter([True, True, False])
    monkeypatch.setattr(cpusample, "_alive", lambda pid: next(alive))
    rounds = cpusample.sample(driver.Ctx(tmp_path), interval_s=30, max_s=10**6, until_pid=42)
    assert rounds == 2
