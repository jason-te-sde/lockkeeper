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


def pods_json(names: list[str]) -> str:
    items = [
        {
            "metadata": {"name": n, "labels": {"app.kubernetes.io/name": "lockkeeper-worker"}},
            "spec": {"nodeName": f"node-{i % 2}"},
            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        }
        for i, n in enumerate(names)
    ]
    return json.dumps({"items": items})


def test_chaos_rotates_modes_and_records_each_kill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    kills: list[list[str]] = []

    def respond(cmd: list[str], _: str | None) -> tuple[int, str, str]:
        if has(cmd, "get", "pods"):
            return 0, pods_json(["w-0", "w-1", "w-2"]), ""
        if has(cmd, "get", "job"):
            state = {"conditions": [{"type": "Complete", "status": "True"}]}
            return 0, json.dumps({"status": state if len(kills) >= 3 else {}}), ""
        if has(cmd, "exec") or has(cmd, "delete", "pod"):
            kills.append(cmd)
            return (137 if has(cmd, "exec") else 0), "", ""
        raise AssertionError(cmd)

    install(monkeypatch, respond)
    args = ["chaos", "--modes", "sigkill,force-delete", "--interval", "0:0.01"]
    args += ["--until-job", "loadgen-x", "--seed", "7", "--out", str(tmp_path)]
    assert driver.main(args) == 0

    lines = [json.loads(x) for x in (tmp_path / "kills.jsonl").read_text().splitlines()]
    assert [x["mode"] for x in lines] == ["sigkill", "force-delete", "sigkill"]
    assert [x["rc"] for x in lines] == [137, 0, 137]
    assert all(x["pod"] in {"w-0", "w-1", "w-2"} and x["node"].startswith("node-") for x in lines)
    assert all(isinstance(x["t"], float) for x in lines)
    assert "kill -9 -1" in kills[0][-1]
    assert kills[0][kills[0].index("exec") + 1] in {"w-0", "w-1", "w-2"}
    assert has(kills[1], "--grace-period=0", "--force")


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
    with pytest.raises(driver.DriverError, match="6000"):
        driver.phase(driver.Ctx(tmp_path / "late"), "r", clients=4, tasks=20, deadline_s=60)
    assert order == []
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


def _calls(tree: ast.AST) -> list[ast.Call]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)]


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return node.id if isinstance(node, ast.Name) else ""


def test_every_subprocess_call_and_wait_is_bounded() -> None:
    for path in (SOURCE, Path(k8s.__file__)):
        tree = ast.parse(path.read_text())
        assert not [n for n in ast.walk(tree) if isinstance(n, ast.While) and _always(n.test)]
        for func in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            for call in _calls(func):
                name = _dotted(call.func)
                if name.startswith("subprocess.") or name in ("os.system", "os.popen"):
                    assert func.name == "run", f"{name} called outside run in {func.name}"
                if name in ("time.sleep", "sleep"):
                    assert func.name == "_pause", f"{name} called outside _pause in {func.name}"
    tree = ast.parse(SOURCE.read_text())
    runs = [c for c in _calls(tree) if _dotted(c.func) == "run"]
    assert runs
    for call in runs:
        assert "timeout_s" in {k.arg for k in call.keywords}, ast.dump(call)[:80]
    for call in _calls(tree):
        if _dotted(call.func).endswith("subprocess.run"):
            assert "timeout" in {k.arg for k in call.keywords}


def _always(test: ast.expr) -> bool:
    return isinstance(test, ast.Constant) and bool(test.value)
