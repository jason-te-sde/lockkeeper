from __future__ import annotations

import ast
import json
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from lockkeeper.cluster import driver, k8s

Responder = Callable[[list[str], str | None], tuple[int, str, str]]
SOURCE = Path(driver.__file__)
KUSTOMIZE = """
apiVersion: apps/v1
kind: Deployment
metadata: {name: lockkeeper-worker}
spec:
  replicas: 3
  template:
    spec:
      containers:
        - name: worker
          resources: {requests: {cpu: 600m, memory: 100Mi}}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: mock-jira}
spec:
  replicas: 1
  template:
    spec:
      containers:
        - name: mock-jira
          resources: {requests: {cpu: 100m, memory: 100Mi}}
---
apiVersion: v1
kind: Service
metadata: {name: mock-jira}
"""
WORKER_DEPLOY = {
    "spec": {
        "template": {
            "spec": {
                "containers": [{"name": "worker", "image": "lockkeeper:test"}],
                "volumes": [{"name": "config", "configMap": {"name": "lockkeeper-config-abc"}}],
            }
        }
    }
}


class Fake:
    """A stand-in for `driver.run` that records every call and answers from a responder."""

    def __init__(self, respond: Responder) -> None:
        self.respond = respond
        self.calls: list[tuple[list[str], str | None, float]] = []

    def __call__(
        self,
        cmd: Sequence[str],
        *,
        timeout_s: float,
        check: bool = True,
        input: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        self.calls.append((cmd, input, timeout_s))
        code, out, err = self.respond(cmd, input)
        if check and code != 0:
            raise subprocess.CalledProcessError(code, cmd, out, err)
        return subprocess.CompletedProcess(cmd, code, out, err)

    def verbs(self) -> list[str]:
        """The kubectl verb (and object) of each call, without context and namespace flags."""
        found = []
        for cmd, _, _ in self.calls:
            rest = [c for c in cmd[1:] if c not in ("--context", "--namespace", "lockkeeper")]
            found.append(" ".join(rest[:3]))
        return found


def has(cmd: list[str], *words: str) -> bool:
    return all(w in cmd for w in words)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    driver._SECRETS.clear()
    monkeypatch.setattr(driver, "_pause", lambda seconds: None)


def install(monkeypatch: pytest.MonkeyPatch, respond: Responder) -> Fake:
    fake = Fake(respond)
    monkeypatch.setattr(driver, "run", fake)
    return fake


def node(
    name: str, cpu: str, memory: str = "8Gi", taints: list[dict[str, str]] | None = None
) -> Any:
    spec: dict[str, Any] = {"taints": taints} if taints else {}
    return {
        "metadata": {"name": name},
        "spec": spec,
        "status": {"allocatable": {"cpu": cpu, "memory": memory}},
    }


def pod(namespace: str, nodename: str, cpu: str, phase: str = "Running") -> Any:
    return {
        "metadata": {"name": f"{namespace}-{nodename}-{cpu}", "namespace": namespace},
        "spec": {"nodeName": nodename, "containers": [{"resources": {"requests": {"cpu": cpu}}}]},
        "status": {"phase": phase},
    }


def fit_responder(nodes: list[Any], pods: list[Any]) -> Responder:
    def respond(cmd: list[str], _: str | None) -> tuple[int, str, str]:
        if has(cmd, "get", "nodes"):
            return 0, json.dumps({"items": nodes}), ""
        if has(cmd, "get", "pods"):
            return 0, json.dumps({"items": pods}), ""
        if "kustomize" in cmd:
            return 0, KUSTOMIZE, ""
        raise AssertionError(cmd)

    return respond


def test_fit_reports_a_placement_and_fails_when_a_pod_cannot_fit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Three 600m pods (plus a surge pod and two Jobs) cannot go on two nodes with 1000m free.
    install(monkeypatch, fit_responder([node("a", "1000m"), node("b", "1000m")], []))
    assert driver.main(["fit", "--target", "doks", "--out", str(tmp_path / "tight")]) == 1
    tight = json.loads((tmp_path / "tight" / "fit.json").read_text())
    assert tight["fits"] is False
    assert tight["unplaced"]

    # With room, every pod has a node, other namespaces' requests are taken off the free
    # capacity, our own namespace's pods and a tainted control plane are not counted.
    nodes = [
        node("cp", "8000m", taints=[{"key": "x", "effect": "NoSchedule"}]),
        node("a", "8000m"),
        node("b", "8000m"),
    ]
    pods = [
        pod("kube-system", "a", "1500m"),
        pod("lockkeeper", "a", "4000m"),
        pod("kube-system", "b", "500m", phase="Succeeded"),
    ]
    install(monkeypatch, fit_responder(nodes, pods))
    assert driver.main(["fit", "--target", "doks", "--out", str(tmp_path / "roomy")]) == 0
    roomy = json.loads((tmp_path / "roomy" / "fit.json").read_text())
    assert roomy["fits"] is True
    assert sorted(roomy["nodes"]) == ["a", "b"]
    assert roomy["free"]["a"]["cpu_m"] == 6500
    assert roomy["free"]["b"]["cpu_m"] == 8000
    # 3 workers + surge, mock + surge, loadgen and audit Jobs.
    assert len(roomy["placement"]) == 8
    assert set(roomy["placement"].values()) <= {"a", "b"}


def deploy_responder(secret_exists: bool = False) -> Responder:
    def respond(cmd: list[str], _: str | None) -> tuple[int, str, str]:
        if has(cmd, "get", "secret"):
            return (0, "secret/lockkeeper-keys", "") if secret_exists else (1, "", "NotFound")
        if "kustomize" in cmd:
            return 0, "image: lockkeeper:dev\n", ""
        if has(cmd, "get", "deployments"):
            names = ["lockkeeper-api", "postgres", "mock-jira"]
            return 0, json.dumps({"items": [{"metadata": {"name": n}} for n in names]}), ""
        return 0, "", ""

    return respond


def files_under(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


def test_deploy_never_writes_a_secret_value_to_steps_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = install(monkeypatch, deploy_responder())
    dsn_file = tmp_path / "dsn"
    dsn_file.write_text("postgresql://user:hunter2secret@db.example:25060/app\n")
    out = tmp_path / "out"
    args = ["deploy", "--target", "doks", "--image", "reg/lockkeeper:1", "--dsn-file"]
    assert driver.main([*args, str(dsn_file), "--out", str(out)]) == 0

    secrets_sent = [json.loads(inp) for _, inp, _ in fake.calls if inp and '"Secret"' in inp]
    values = [v for s in secrets_sent for v in s["stringData"].values()]
    assert {s["metadata"]["name"] for s in secrets_sent} == {"lockkeeper-keys", "lockkeeper-db"}
    assert len(values) == 3
    assert all(len(v) >= 32 for v in values)
    keys = next(s for s in secrets_sent if s["metadata"]["name"] == "lockkeeper-keys")
    assert set(keys["stringData"]) == {"binding-key", "session-secret"}
    assert len(keys["stringData"]["binding-key"]) == 64

    for value in values:
        assert not any(value in part for cmd, _, _ in fake.calls for part in cmd)
        for path in files_under(out):
            assert value not in path.read_text()
    assert (out / "steps.log").read_text().count("\n") >= 5
    # The image tag is replaced in what is applied, and every rollout is waited for.
    applied = [inp for cmd, inp, _ in fake.calls if inp == "image: reg/lockkeeper:1\n"]
    assert applied
    rollouts = [c for c, _, _ in fake.calls if has(c, "rollout", "status")]
    assert [c[c.index("rollout") + 2] for c in rollouts] == [
        "deploy/postgres",
        "deploy/mock-jira",
        "deploy/lockkeeper-api",
    ]
    assert all("--timeout=300s" in c for c in rollouts)


def test_deploy_keeps_existing_keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = install(monkeypatch, deploy_responder(secret_exists=True))
    args = ["deploy", "--target", "kind", "--image", "lockkeeper:dev", "--out", str(tmp_path)]
    assert driver.main(args) == 0
    assert not any(inp and '"Secret"' in inp for _, inp, _ in fake.calls)
    assert fake.calls[0][0][:3] == ["kubectl", "--context", "kind-lockkeeper"]


def record(i: int, error: str | None = None, task: bool = True) -> dict[str, Any]:
    return {
        "tag": f"r-{i}",
        "task_id": f"t{i}" if task else None,
        "kind": "create",
        "key": f"LOAD-{i}",
        "decision": "approve",
        "error": error,
        "client": 0,
    }


def job_logs_responder(
    records: list[dict[str, Any]],
    summary: dict[str, Any],
    on_create: Callable[[], None] | None = None,
) -> Responder:
    created = {"n": 0}

    def respond(cmd: list[str], inp: str | None) -> tuple[int, str, str]:
        if has(cmd, "get", "deploy", "lockkeeper-worker"):
            return 0, json.dumps(WORKER_DEPLOY), ""
        if has(cmd, "apply") and inp and '"Job"' in inp:
            created["n"] += 1
            return 0, "", ""
        if has(cmd, "get", "job"):
            state = {"conditions": [{"type": "Complete", "status": "True"}]}
            return 0, json.dumps({"status": state}), ""
        if has(cmd, "logs"):
            text = "".join(f"RECORD {json.dumps(r)}\n" for r in records)
            return 0, text + f"SUMMARY {json.dumps(summary)}\n", ""
        return 0, "", ""

    return respond


LOAD = ["load", "--run", "r", "--clients", "4", "--first-index", "1", "--deadline", "60"]


def test_load_parses_records_and_summary_from_job_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    records = [record(1), record(2, error="decision_http_500"), record(3, task=False)]
    records[2]["error"] = "submit_unreachable"
    summary = {"requested": 3, "tasks": 3, "errors": 2}
    fake = install(monkeypatch, job_logs_responder(records, summary))
    assert driver.main([*LOAD, "--tasks", "3", "--out", str(tmp_path)]) == 0

    saved = [json.loads(x) for x in (tmp_path / "records.jsonl").read_text().splitlines()]
    assert [r["tag"] for r in saved] == ["r-1", "r-2", "r-3"]
    assert json.loads((tmp_path / "summary.json").read_text()) == summary
    # Errored records with a task id stay in the expectations; a record with no task does not.
    expect = [json.loads(x) for x in (tmp_path / "expect.jsonl").read_text().splitlines()]
    assert [e["tag"] for e in expect] == ["r-1", "r-2"]
    assert set(expect[0]) == {"task_id", "tag", "kind", "key", "decision"}
    assert json.loads((tmp_path / "client_errors.json").read_text()) == {
        "decision_http_500": 1,
        "submit_unreachable": 1,
    }
    # The Job has no retries, a hard deadline and the config mounted; loadgen gets the roster.
    job = json.loads(next(i for _, i, _ in fake.calls if i and '"Job"' in i))
    assert job["spec"]["backoffLimit"] == 0
    assert job["spec"]["activeDeadlineSeconds"] == 120
    assert job["spec"]["template"]["spec"]["restartPolicy"] == "Never"
    container = job["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == "lockkeeper:test"
    assert container["args"][-2:] == ["--users-from", "/etc/lockkeeper/lockkeeper.toml"]
    assert (
        job["spec"]["template"]["spec"]["volumes"][0]["configMap"]["name"]
        == "lockkeeper-config-abc"
    )
    verbs = fake.verbs()
    assert verbs.index("delete job loadgen-r") < verbs.index("apply -f -")


def test_load_with_fewer_tasks_than_requested_fails_after_saving(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    summary = {"requested": 5, "tasks": 1, "errors": 0}
    install(monkeypatch, job_logs_responder([record(1)], summary))
    assert driver.main([*LOAD, "--tasks", "5", "--out", str(tmp_path)]) == 1
    assert (tmp_path / "records.jsonl").exists()
    assert (tmp_path / "expect.jsonl").exists()
    assert json.loads((tmp_path / "summary.json").read_text())["tasks"] == 1


def counter_responder(value: str | None, order: list[str]) -> Responder:
    inner = job_logs_responder([record(1)], {"requested": 20, "tasks": 20, "errors": 0})

    def respond(cmd: list[str], inp: str | None) -> tuple[int, str, str]:
        if has(cmd, "get", "configmap", "driver-state"):
            if value is None:
                return 1, "", 'configmaps "driver-state" NotFound'
            return 0, json.dumps({"data": {"next-index": value}}), ""
        if has(cmd, "apply") and inp and '"driver-state"' in inp:
            order.append("counter:" + json.loads(inp)["data"]["next-index"])
        elif has(cmd, "apply") and inp and '"Job"' in inp:
            order.append("job-created")
        elif has(cmd, "get", "job"):
            order.append("wait")
        return inner(cmd, inp)

    return respond


def test_index_counter_advances_before_the_wait_and_refuses_to_pass_the_mock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    order: list[str] = []
    install(monkeypatch, counter_responder("41", order))
    ctx = driver.Ctx(tmp_path / "ok")
    outcome = driver.phase(ctx, "r", clients=4, tasks=20, deadline_s=60)
    assert order[:3] == ["job-created", "counter:61", "wait"]
    assert outcome.code == 2  # the fake's audit log is not a result: an infrastructure failure

    # The first index handed to the Job is the counter's value.
    fake = install(monkeypatch, counter_responder(None, order))
    driver.phase(driver.Ctx(tmp_path / "fresh"), "r", clients=4, tasks=20, deadline_s=60)
    job = json.loads(next(i for _, i, _ in fake.calls if i and '"Job"' in i))
    args = job["spec"]["template"]["spec"]["containers"][0]["args"]
    assert args[args.index("--first-index") + 1] == "1"

    # 5990 + 20 tasks would reach LOAD-6009: refuse before any Job is created.
    order.clear()
    install(monkeypatch, counter_responder("5990", order))
    refused = driver.phase(driver.Ctx(tmp_path / "late"), "r", clients=4, tasks=20, deadline_s=60)
    assert refused.code != 0
    assert "6000" in str(refused.error)
    assert "job-created" not in order
    assert not any(x.startswith("counter") for x in order)
    # The last permitted run ends exactly at LOAD-6000.
    install(monkeypatch, counter_responder("5981", order))
    driver.phase(driver.Ctx(tmp_path / "edge"), "r", clients=4, tasks=20, deadline_s=60)
    assert order[:2] == ["job-created", "counter:6001"]


def test_secret_values_are_scrubbed_from_everything_written(tmp_path: Path) -> None:
    driver.register_secret("s3cr3t-value")
    ctx = driver.Ctx(tmp_path)
    ctx.log("saw s3cr3t-value in a line")
    ctx.save("a.txt", "x s3cr3t-value y")
    ctx.save_json("b.json", {"k": "s3cr3t-value"})
    ctx.append_json("c.jsonl", {"k": "s3cr3t-value"})
    for path in files_under(tmp_path):
        assert "s3cr3t-value" not in path.read_text()


def test_wait_until_returns_when_true_and_raises_when_late(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter([False, False, True])
    driver.wait_until(lambda: next(ticks), deadline_s=5, what="x", every_s=0.001)
    with pytest.raises(TimeoutError, match="never"):
        driver.wait_until(lambda: False, deadline_s=0.05, what="never", every_s=0.01)


def test_resource_arithmetic() -> None:
    assert k8s.parse_cpu("500m") == 500
    assert k8s.parse_cpu("2") == 2000
    assert k8s.parse_memory("1Gi") == 1024**3
    assert k8s.parse_memory("512Mi") == 512 * 1024**2
    assert k8s.parse_memory("1G") == 10**9


class Cluster:
    """A fake cluster: answers kubectl from small mutable state, for whole-phase tests."""

    def __init__(self) -> None:
        self.pods: dict[str, dict[str, Any]] = {
            f"lockkeeper-worker-{n}": {"uid": f"uid-{n}", "restarts": 0, "ready": True}
            for n in range(3)
        }
        self.replicas = 3
        self.restarts = 0
        self.restart_rc = 0
        self.kills = 0
        self.polls = 0
        self.complete_after_restarts: int | None = None
        self.complete_after_kills: int | None = None
        self.complete_after_polls: int | None = None
        self.fail_job_apply_for: str | None = None
        self.fail_scale_to: int | None = None
        self.exec_effective = True
        self.delete_effective = True
        self.records_text: str | None = None
        self.tasks = 1
        self.calls: list[list[str]] = []
        self.counter = "1"

    def pod_json(self, name: str) -> dict[str, Any]:
        info = self.pods[name]
        return {
            "metadata": {
                "name": name,
                "uid": info["uid"],
                "labels": {"app.kubernetes.io/name": "lockkeeper-worker"},
            },
            "spec": {"nodeName": "node-0"},
            "status": {
                "conditions": [{"type": "Ready", "status": "True" if info["ready"] else "False"}],
                "containerStatuses": [{"name": "worker", "restartCount": info["restarts"]}],
            },
        }

    def job_state(self) -> dict[str, Any]:
        self.polls += 1
        done = (
            (
                self.complete_after_restarts is not None
                and self.restarts >= self.complete_after_restarts
            )
            or (self.complete_after_kills is not None and self.kills >= self.complete_after_kills)
            or (self.complete_after_polls is not None and self.polls >= self.complete_after_polls)
        )
        if self.complete_after_restarts is None and self.complete_after_kills is None:
            done = done or self.complete_after_polls is None
        cond = [{"type": "Complete", "status": "True"}] if done else []
        return {"status": {"conditions": cond}}

    def __call__(self, cmd: list[str], inp: str | None) -> tuple[int, str, str]:
        self.calls.append(cmd)
        rest = [c for c in cmd[1:] if c not in ("--context", "--namespace", "lockkeeper")]
        if has(cmd, "get", "deploy", "lockkeeper-worker"):
            deploy = json.loads(json.dumps(WORKER_DEPLOY))
            deploy["spec"]["replicas"] = self.replicas
            return 0, json.dumps(deploy), ""
        if has(cmd, "get", "deployments"):
            return 0, json.dumps({"items": []}), ""
        if has(cmd, "get", "configmap", "driver-state"):
            return 0, json.dumps({"data": {"next-index": self.counter}}), ""
        if (
            has(cmd, "get", "pods", "-l")
            and "-o" in cmd
            and any("lockkeeper-worker" in c for c in cmd)
        ):
            items = [self.pod_json(n) for n in self.pods]
            return 0, json.dumps({"items": items}), ""
        if has(cmd, "get", "pods"):
            items = [self.pod_json(n) for n in self.pods]
            return 0, json.dumps({"items": items}), ""
        if rest[:2] == ["get", "pod"] and len(rest) > 2 and rest[2] in self.pods:
            return 0, json.dumps(self.pod_json(rest[2])), ""
        if rest[:2] == ["get", "pod"]:
            return 1, "", 'pods "x" NotFound'
        if rest[:2] == ["get", "job"]:
            if rest[2].startswith("audit-"):
                return (
                    0,
                    json.dumps(
                        {"status": {"conditions": [{"type": "Complete", "status": "True"}]}}
                    ),
                    "",
                )
            return 0, json.dumps(self.job_state()), ""
        if has(cmd, "apply") and inp and '"Job"' in inp:
            job = json.loads(inp)
            args = job["spec"]["template"]["spec"]["containers"][0]["args"]
            if "--tasks" in args:
                self.tasks = int(args[args.index("--tasks") + 1])
            name = job["metadata"]["name"]
            if self.fail_job_apply_for and name == f"loadgen-{self.fail_job_apply_for}":
                return 1, "", "boom"
            return 0, "", ""
        if rest[:1] == ["logs"] and rest[1].startswith("job/loadgen-"):
            if self.records_text is not None:
                return 0, self.records_text, ""
            recs = "".join(f"RECORD {json.dumps(record(i))}\n" for i in range(1, self.tasks + 1))
            summary = {"requested": self.tasks, "tasks": self.tasks, "errors": 0}
            return 0, recs + f"SUMMARY {json.dumps(summary)}\n", ""
        if rest[:1] == ["logs"] and rest[1].startswith("job/audit-"):
            return 0, json.dumps({"pass": True, "crash": {"interrupted_dispatches": 99}}), ""
        if rest[:1] == ["logs"]:
            return 0, "", ""
        if rest[:2] == ["rollout", "restart"]:
            self.restarts += 1
            return self.restart_rc, "", ""
        if rest[:1] == ["scale"]:
            n = int(rest[-1].split("=")[1])
            self.calls[-1] = ["scale", str(n)]
            if n == self.fail_scale_to:
                return 1, "", "scale refused"
            self.replicas = n
            return 0, "", ""
        if "exec" in cmd:
            self.kills += 1
            name = cmd[cmd.index("exec") + 1]
            if self.exec_effective and name in self.pods:
                self.pods[name]["restarts"] += 1
            return 137, "", ""
        if rest[:2] == ["delete", "pod"]:
            self.kills += 1
            if self.delete_effective:
                self.pods.pop(rest[2], None)
            return 0, "", ""
        return 0, "", ""

    def scales(self) -> list[int]:
        return [int(c[1]) for c in self.calls if c[0] == "scale"]


@pytest.fixture
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink every time parameter so whole phases run in milliseconds."""
    import dataclasses

    params = dataclasses.replace(
        driver.PARAMS,
        poll_s=0.0,
        e1_interval=(0.0, 0.01),
        e2_gap_s=0.01,
        e2_times=3,
        verify_s=0.05,
        e3_levels=(1,),
        e3_min_tasks=2,
        e3_tasks_per_client=1,
        e1_tasks=3,
        e2_tasks=3,
        e1_min_interrupted=0,
    )
    monkeypatch.setattr(driver, "PARAMS", params)


def test_e2_fails_when_the_load_ends_before_every_rollout_ran(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    cluster.complete_after_restarts = 2
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    out = driver.phase(ctx, "e2", clients=2, tasks=2, deadline_s=60, side=driver._rollout_side)
    assert out.code != 0
    assert any("rollouts" in n for n in out.notes)
    assert len((tmp_path / "e2" / "rollouts.jsonl").read_text().splitlines()) == 2


def test_e2_fails_on_a_nonzero_restart_rc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    cluster.complete_after_restarts = 6
    cluster.restart_rc = 1
    install(monkeypatch, cluster)
    out = driver.phase(
        driver.Ctx(tmp_path), "e2", clients=2, tasks=2, deadline_s=60, side=driver._rollout_side
    )
    assert out.code != 0
    assert any("rollouts" in n for n in out.notes)


def test_e2_passes_when_every_rollout_ran(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    cluster.complete_after_restarts = 6
    install(monkeypatch, cluster)
    out = driver.phase(
        driver.Ctx(tmp_path), "e2", clients=2, tasks=2, deadline_s=60, side=driver._rollout_side
    )
    assert out.code == 0, out.notes
    assert len((tmp_path / "e2" / "rollouts.jsonl").read_text().splitlines()) == 6


def worker_item(name: str, restarts: int) -> dict[str, Any]:
    return {
        "metadata": {"name": name},
        "status": {"containerStatuses": [{"name": "worker", "restartCount": restarts}]},
    }


def test_restart_tracker_reports_raw_counts_and_the_delta_since_the_baseline() -> None:
    tracker = driver.RestartTracker()
    tracker.observe([worker_item("a", 1), worker_item("b", 0)])
    tracker.start()
    tracker.observe([worker_item("a", 3), worker_item("b", 1)])
    tracker.observe([worker_item("a", 3), worker_item("c", 2)])  # b vanished, c is new
    report = tracker.report()
    assert report["raw"] == {"a": {"worker": 3}, "b": {"worker": 1}, "c": {"worker": 2}}
    assert report["delta"] == {"a": {"worker": 2}, "b": {"worker": 1}, "c": {"worker": 2}}
    assert report["total_delta"] == 5


def test_collect_saves_restart_deltas(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    tracker = driver.RestartTracker()
    tracker.observe([worker_item("lockkeeper-worker-0", 0)])
    tracker.start()
    cluster.pods["lockkeeper-worker-0"]["restarts"] = 4
    driver.collect(ctx, tracker)
    saved = json.loads((tmp_path / "collect" / "restarts.json").read_text())
    assert saved["raw"]["lockkeeper-worker-0"] == {"worker": 4}
    assert saved["delta"]["lockkeeper-worker-0"] == {"worker": 4}
    assert saved["delta"]["lockkeeper-worker-1"] == {"worker": 0}
    assert saved["total_delta"] == 4


def test_a_failing_step_still_collects_and_marks_the_phase_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    cluster.fail_job_apply_for = "r"
    install(monkeypatch, cluster)
    out = driver.phase(driver.Ctx(tmp_path), "r", clients=2, tasks=2, deadline_s=60)
    assert out.code != 0
    assert out.failed_step == "load"
    saved = json.loads((tmp_path / "r" / "outcome.json").read_text())
    assert saved["failed_step"] == "load"
    assert "boom" in saved["error"] or "CalledProcessError" in saved["error"]
    assert (tmp_path / "r" / "collect" / "restarts.json").exists()
    assert not any("audit-r" in " ".join(c) for c in cluster.calls)
    assert "failed" in (tmp_path / "steps.log").read_text()


def test_e3_scales_back_and_stops_after_a_failed_scale(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    install(monkeypatch, cluster)
    args = ("e3",)
    code = driver.experiment(
        driver.Ctx(tmp_path / "ok"), *args, target="kind", image="lockkeeper:dev", dsn_file=None
    )
    assert code == 0
    assert cluster.scales() == [3, 1, 3]
    summary = json.loads((tmp_path / "ok" / "experiment.json").read_text())
    assert summary["phases"] == {"e3w3n1": "ok", "e3w1n1": "ok"}

    cluster = Cluster()
    cluster.fail_scale_to = 1
    install(monkeypatch, cluster)
    code = driver.experiment(
        driver.Ctx(tmp_path / "bad"), *args, target="kind", image="lockkeeper:dev", dsn_file=None
    )
    assert code != 0
    assert cluster.scales() == [3, 1, 3]  # the scale back is attempted anyway
    summary = json.loads((tmp_path / "bad" / "experiment.json").read_text())
    assert summary["phases"] == {"e3w3n1": "ok", "e3w1n1": "not_run"}


def test_e1_runs_every_phase_and_always_clears_the_hooks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    cluster.fail_job_apply_for = "e1hook"
    cluster.exec_effective = False  # kills do not verify, so the kill phases fail but go on
    cluster.complete_after_polls = 40
    install(monkeypatch, cluster)
    code = driver.experiment(
        driver.Ctx(tmp_path), "e1", target="kind", image="lockkeeper:dev", dsn_file=None
    )
    assert code != 0
    summary = json.loads((tmp_path / "experiment.json").read_text())
    assert set(summary["phases"]) == {"e1sigkill", "e1forcedelete", "e1hook"}
    assert "not_run" not in summary["phases"].values()
    assert summary["phases"]["e1sigkill"] == "failed"
    assert summary["phases"]["e1hook"] == "failed"
    cleared = [c for c in cluster.calls if "set" in c and "LOCKKEEPER_TEST_HOOKS-" in c]
    assert len(cleared) == 1


def chaos_args(tmp_path: Path) -> dict[str, Any]:
    return {
        "modes": ["sigkill", "force-delete"],
        "interval": (0.0, 0.01),
        "seed": 7,
        "max_s": 30.0,
    }


def test_chaos_verifies_each_kill_by_cluster_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    cluster.complete_after_kills = 3
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    stats = driver.chaos(
        ctx, job_done=lambda: driver.job_finished(ctx, "loadgen-x"), **chaos_args(tmp_path)
    )
    lines = [json.loads(x) for x in (tmp_path / "kills.jsonl").read_text().splitlines()]
    assert [x["mode"] for x in lines] == ["sigkill", "force-delete", "sigkill"]
    assert [x["verified"] for x in lines] == [True, True, True]
    assert all(x["pod"].startswith("lockkeeper-worker-") and x["node"] == "node-0" for x in lines)
    assert all(isinstance(x["t"], float) and "rc" in x for x in lines)
    assert (stats.kills, stats.verified) == (3, 3)


def test_chaos_marks_a_kill_that_changed_nothing_unverified(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    cluster.complete_after_kills = 2
    cluster.exec_effective = False
    cluster.delete_effective = False
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    stats = driver.chaos(
        ctx, job_done=lambda: driver.job_finished(ctx, "loadgen-x"), **chaos_args(tmp_path)
    )
    lines = [json.loads(x) for x in (tmp_path / "kills.jsonl").read_text().splitlines()]
    assert [x["verified"] for x in lines] == [False, False]
    assert (stats.kills, stats.verified) == (2, 0)


def test_a_chaos_phase_with_no_verified_kill_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    cluster.pods.clear()  # no Ready worker, so nothing is ever killed
    cluster.complete_after_polls = 15
    install(monkeypatch, cluster)
    out = driver.phase(
        driver.Ctx(tmp_path),
        "e1sigkill",
        clients=2,
        tasks=2,
        deadline_s=60,
        side=driver._chaos_side(["sigkill"]),
    )
    assert out.code != 0
    assert any("verified kills" in n for n in out.notes)


def test_a_chaos_phase_with_an_unverified_kill_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    cluster.exec_effective = False
    cluster.complete_after_kills = 1
    install(monkeypatch, cluster)
    out = driver.phase(
        driver.Ctx(tmp_path),
        "e1sigkill",
        clients=2,
        tasks=2,
        deadline_s=60,
        side=driver._chaos_side(["sigkill"]),
    )
    assert out.code != 0
    assert any("unverified" in n for n in out.notes)


def test_a_malformed_record_line_is_counted_and_fails_the_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    good = f"RECORD {json.dumps(record(1))}\n"
    cluster.records_text = good + "RECORD {not json\n" + 'SUMMARY {"requested": 1, "tasks": 1}\n'
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    code = driver.load(ctx, run_name="r", clients=1, tasks=1, first_index=1, deadline_s=60)
    assert code == 1
    assert len((tmp_path / "records.jsonl").read_text().splitlines()) == 1
    assert json.loads((tmp_path / "client_errors.json").read_text())["bad_records"] == 1


# The guard: one scanner, run over the driver's own sources and over deliberate violations.
SAFE_ATTRS = {"CalledProcessError", "TimeoutExpired", "SubprocessError", "CompletedProcess"}
WAITERS = {"wait_until", "_pause"}


def scan(source: str) -> list[str]:
    """Return every way this module could run a process or wait without a bound."""
    tree = ast.parse(source)
    found: list[str] = []
    bases = {
        id(n.value)
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
    }

    def visit(node: ast.AST, func: str) -> None:
        for child in ast.iter_child_nodes(node):
            here = child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else func
            check(child, here)
            visit(child, here)

    def check(node: ast.AST, func: str) -> None:
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "subprocess" and alias.asname:
                    found.append(f"{line}: import subprocess as {alias.asname}")
        elif isinstance(node, ast.ImportFrom):
            names = {a.name for a in node.names}
            if node.module == "subprocess":
                found.append(f"{line}: from subprocess import")
            if node.module == "time" and "sleep" in names:
                found.append(f"{line}: from time import sleep")
            if node.module == "os" and any(
                n in ("system", "popen") or n.startswith(("exec", "spawn", "posix_spawn"))
                for n in names
            ):
                found.append(f"{line}: from os import a process launcher")
        elif isinstance(node, ast.While) and func != "wait_until":
            found.append(f"{line}: while outside wait_until")
        elif isinstance(node, ast.Attribute):
            if (
                isinstance(node.value, ast.Name)
                and node.value.id == "subprocess"
                and node.attr not in SAFE_ATTRS
                and func != "run"
            ):
                found.append(f"{line}: subprocess.{node.attr} outside run")
        elif isinstance(node, ast.Name):
            if node.id == "subprocess" and id(node) not in bases and func != "run":
                found.append(f"{line}: bare subprocess outside run")
        elif isinstance(node, ast.Call):
            name = _dotted(node.func)
            if name in ("os.system", "os.popen") or name.startswith(("os.exec", "os.spawn")):
                found.append(f"{line}: {name}")
            if name == "time.sleep" and func not in WAITERS:
                found.append(f"{line}: time.sleep outside wait_until/_pause")
            if name == "subprocess.run" and "timeout" not in {k.arg for k in node.keywords}:
                found.append(f"{line}: subprocess.run with no timeout")

    check(tree, "")
    visit(tree, "")
    return found


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return node.id if isinstance(node, ast.Name) else ""


def test_every_subprocess_call_and_wait_is_bounded() -> None:
    for path in (SOURCE, Path(k8s.__file__)):
        assert scan(path.read_text()) == [], path.name
    tree = ast.parse(SOURCE.read_text())
    runs = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and _dotted(n.func) == "run"]
    assert runs
    for call in runs:
        assert "timeout_s" in {k.arg for k in call.keywords}, ast.dump(call)[:80]


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess as sp\nsp.run(['x'])\n",
        "from subprocess import run\nrun(['x'])\n",
        "def f():\n    while not done:\n        pass\n",
        "async def f():\n    while not done:\n        pass\n",
        "import subprocess\nsubprocess.Popen(['x'])\n",
        "import subprocess\nx = subprocess\n",
        "import os\nos.system('x')\n",
        "import os\nos.execvp('x', ['x'])\n",
        "import time\ndef f():\n    time.sleep(1)\n",
        "from time import sleep\n",
        "import time\ntime.sleep(1)\n",
    ],
)
def test_the_scanner_catches_unbounded_constructs(source: str) -> None:
    assert scan(source), source
