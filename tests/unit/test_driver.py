from __future__ import annotations

import ast
import json
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import pytest
import yaml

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
OVERLAY = """
apiVersion: v1
kind: Service
metadata: {name: postgres}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: lockkeeper-api}
spec: {template: {spec: {containers: [{name: api, image: lockkeeper:dev}]}}}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: mock-jira}
spec: {template: {spec: {containers: [{name: mock-jira, image: mock:1}]}}}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: postgres}
spec: {template: {spec: {containers: [{name: postgres, image: postgres:16}]}}}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: lockkeeper-worker}
spec: {template: {spec: {containers: [{name: worker, image: lockkeeper:dev}]}}}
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
    name: str,
    cpu: str,
    memory: str = "8Gi",
    taints: list[dict[str, str]] | None = None,
    ready: bool = True,
    cordoned: bool = False,
) -> Any:
    spec: dict[str, Any] = {"taints": taints} if taints else {}
    if cordoned:
        spec["unschedulable"] = True
    return {
        "metadata": {"name": name},
        "spec": spec,
        "status": {
            "allocatable": {"cpu": cpu, "memory": memory},
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        },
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


def test_fit_waits_until_every_node_is_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    taint = [{"key": "node.kubernetes.io/not-ready", "effect": "NoSchedule"}]
    reads = {"n": 0}

    def respond(cmd: list[str], _: str | None) -> tuple[int, str, str]:
        if has(cmd, "get", "nodes"):
            reads["n"] += 1
            up = reads["n"] >= 3
            nodes = [
                node("w1", "8000m", ready=up, taints=None if up else taint),
                node("w2", "8000m", ready=up, taints=None if up else taint),
            ]
            return 0, json.dumps({"items": nodes}), ""
        if has(cmd, "get", "pods"):
            return 0, json.dumps({"items": []}), ""
        if "kustomize" in cmd:
            return 0, KUSTOMIZE, ""
        raise AssertionError(cmd)

    install(monkeypatch, respond)
    assert driver.main(["fit", "--target", "doks", "--out", str(tmp_path)]) == 0
    result = json.loads((tmp_path / "fit.json").read_text())
    assert reads["n"] >= 3
    assert sorted(result["nodes"]) == ["w1", "w2"]
    assert result["excluded"] == {}


@pytest.mark.parametrize(
    "key",
    [
        "node.kubernetes.io/not-ready",
        "node.kubernetes.io/unreachable",
        "node.kubernetes.io/network-unavailable",
        "node.cloudprovider.kubernetes.io/uninitialized",
    ],
)
def test_fit_waits_for_startup_taints_to_clear_after_nodes_report_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    # A node reports Ready a few seconds before its startup taint is removed: kind rehearsal 5
    # ran fit in that gap and found every node excluded.
    taint = [{"key": key, "effect": "NoSchedule"}]
    reads = {"n": 0}

    def respond(cmd: list[str], _: str | None) -> tuple[int, str, str]:
        if has(cmd, "get", "nodes"):
            reads["n"] += 1
            settled = reads["n"] >= 3
            nodes = [
                node("w1", "8000m", taints=None if settled else taint),
                node("w2", "8000m", taints=None if settled else taint),
            ]
            return 0, json.dumps({"items": nodes}), ""
        if has(cmd, "get", "pods"):
            return 0, json.dumps({"items": []}), ""
        if "kustomize" in cmd:
            return 0, KUSTOMIZE, ""
        raise AssertionError(cmd)

    install(monkeypatch, respond)
    assert driver.main(["fit", "--target", "doks", "--out", str(tmp_path)]) == 0
    result = json.loads((tmp_path / "fit.json").read_text())
    assert reads["n"] >= 3
    assert sorted(result["nodes"]) == ["w1", "w2"]
    assert result["excluded"] == {}


def test_fit_does_not_wait_for_a_permanent_taint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A control-plane taint never clears; fit must not spend `nodes_ready_s` waiting on it.
    nodes = [
        node(
            "cp",
            "8000m",
            taints=[{"key": "node-role.kubernetes.io/control-plane", "effect": "NoSchedule"}],
        ),
        node("w1", "8000m"),
    ]
    reads = {"n": 0}
    respond = fit_responder(nodes, [])

    def counting(cmd: list[str], env: str | None) -> tuple[int, str, str]:
        if has(cmd, "get", "nodes"):
            reads["n"] += 1
        return respond(cmd, env)

    install(monkeypatch, counting)
    driver.main(["fit", "--target", "doks", "--out", str(tmp_path)])
    assert reads["n"] == 1


def test_a_not_ready_node_without_a_taint_is_excluded_as_not_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import dataclasses

    monkeypatch.setattr(driver, "PARAMS", dataclasses.replace(driver.PARAMS, nodes_ready_s=0.05))
    install(monkeypatch, fit_responder([node("w1", "8000m", ready=False), node("w2", "8000m")], []))
    driver.main(["fit", "--target", "doks", "--out", str(tmp_path)])
    result = json.loads((tmp_path / "fit.json").read_text())
    assert sorted(result["nodes"]) == ["w2"]
    assert result["excluded"] == {"w1": "not Ready"}


def test_fit_explains_every_excluded_node_when_nodes_never_become_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import dataclasses

    monkeypatch.setattr(driver, "PARAMS", dataclasses.replace(driver.PARAMS, nodes_ready_s=0.05))
    nodes = [
        node(
            "cp",
            "8000m",
            taints=[{"key": "node-role.kubernetes.io/control-plane", "effect": "NoSchedule"}],
        ),
        node(
            "w1",
            "8000m",
            ready=False,
            taints=[{"key": "node.kubernetes.io/not-ready", "effect": "NoSchedule"}],
        ),
        node("w2", "8000m", cordoned=True),
        node("w3", "8000m"),
    ]
    install(monkeypatch, fit_responder(nodes, []))
    driver.main(["fit", "--target", "doks", "--out", str(tmp_path)])
    result = json.loads((tmp_path / "fit.json").read_text())
    assert sorted(result["nodes"]) == ["w3"]
    assert set(result["excluded"]) == {"cp", "w1", "w2"}
    assert "node-role.kubernetes.io/control-plane" in result["excluded"]["cp"]
    assert "node.kubernetes.io/not-ready" in result["excluded"]["w1"]
    assert "cordoned" in result["excluded"]["w2"]
    log = (tmp_path / "steps.log").read_text()
    assert "not Ready" in log
    assert "w1" in log


def deploy_responder(secret_exists: bool = False) -> Responder:
    def respond(cmd: list[str], _: str | None) -> tuple[int, str, str]:
        if has(cmd, "get", "secret"):
            return (0, "secret/lockkeeper-keys", "") if secret_exists else (1, "", "NotFound")
        if "kustomize" in cmd:
            return 0, OVERLAY, ""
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
    values = [
        v
        for s in secrets_sent
        if s["metadata"]["name"] != "lockkeeper-upstream"
        for v in s["stringData"].values()
    ]
    assert {s["metadata"]["name"] for s in secrets_sent} == {
        "lockkeeper-keys",
        "lockkeeper-db",
        "lockkeeper-upstream",
    }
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
    assert any(
        inp and "reg/lockkeeper:1" in inp and "lockkeeper:dev" not in inp
        for _, inp, _ in fake.calls
    )
    rollouts = [c for c, _, _ in fake.calls if has(c, "rollout", "status")]
    assert [c[c.index("rollout") + 2] for c in rollouts] == [
        "deploy/postgres",
        "deploy/mock-jira",
        "deploy/lockkeeper-api",
        "deploy/lockkeeper-worker",
    ]
    assert all("--timeout=300s" in c for c in rollouts)


PASSWORD = "p@ss:w/rd%41"
MANAGED = (
    f"postgresql://doadmin:{quote(PASSWORD, safe='')}"
    "@db-host.example:25060/defaultdb?sslmode=require"
)
DOCKER_AUTH = "dXNlcjpzZWNyZXQtdG9rZW4="
DOCKER_CONFIG = json.dumps(
    {"auths": {"registry.digitalocean.com": {"auth": DOCKER_AUTH, "password": "tok3n-value"}}}
)


def deploy_doks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    dsn: str = MANAGED,
    pull: str | None = None,
    target: str = "doks",
) -> tuple[Fake, Path]:
    fake = install(monkeypatch, deploy_responder())
    dsn_file = tmp_path / "dsn"
    dsn_file.write_text(dsn + "\n")
    out = tmp_path / "out"
    args = [
        "deploy",
        "--target",
        target,
        "--image",
        "reg/lockkeeper:1",
        "--dsn-file",
        str(dsn_file),
    ]
    if pull is not None:
        pull_file = tmp_path / "auth.json"
        pull_file.write_text(pull)
        args += ["--pull-secret-file", str(pull_file)]
    assert driver.main([*args, "--out", str(out)]) == 0
    return fake, out


def sent_secrets(fake: Fake) -> dict[str, dict[str, Any]]:
    docs = [json.loads(i) for _, i, _ in fake.calls if i and '"Secret"' in i]
    return {d["metadata"]["name"]: d for d in docs}


def test_deploy_doks_splits_the_dsn_into_an_upstream_secret_and_a_pooler_dsn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, _ = deploy_doks(monkeypatch, tmp_path)
    found = sent_secrets(fake)
    assert found["lockkeeper-upstream"]["stringData"] == {
        "host": "db-host.example",
        "port": "25060",
        "user": "doadmin",
        "password": PASSWORD,
        "dbname": "defaultdb",
    }
    dsn = found["lockkeeper-db"]["stringData"]["dsn"]
    assert dsn.endswith("@pgbouncer:5432/defaultdb")
    parts = urlsplit(dsn)
    assert parts.scheme == "postgresql"
    assert (unquote(parts.username or ""), unquote(parts.password or "")) == ("doadmin", PASSWORD)
    assert (parts.hostname, parts.port, parts.path) == ("pgbouncer", 5432, "/defaultdb")
    assert "?" not in dsn


@pytest.mark.parametrize(
    ("dsn", "missing"),
    [
        ("mysql://u:pw-secret1@h:1/d", "scheme"),
        ("postgresql://u:pw-secret1@/d", "host"),
        ("postgresql://:pw-secret1@h:1/d", "user"),
        ("postgresql://u@h:1/d", "password"),
        ("postgresql://u:pw-secret1@h:1", "database"),
        ("postgresql://u:pw-secret1@h:1/", "database"),
    ],
)
def test_deploy_doks_rejects_an_incomplete_dsn_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, dsn: str, missing: str
) -> None:
    fake = install(monkeypatch, deploy_responder())
    dsn_file = tmp_path / "dsn"
    dsn_file.write_text(dsn)
    ctx = driver.Ctx(tmp_path / "out")
    with pytest.raises(driver.DriverError) as caught:
        driver.deploy(ctx, "doks", "reg/lockkeeper:1", dsn_file, None)
    text = str(caught.value)
    assert missing in text
    assert dsn not in text
    assert "pw-secret1" not in text
    assert not any(i and "pw-secret1" in i for _, i, _ in fake.calls)


def test_a_pull_secret_file_creates_the_secret_and_the_service_account_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, _ = deploy_doks(monkeypatch, tmp_path, pull=DOCKER_CONFIG)
    pull = sent_secrets(fake)["lockkeeper-pull"]
    assert pull["type"] == "kubernetes.io/dockerconfigjson"
    assert json.loads(pull["stringData"][".dockerconfigjson"]) == json.loads(DOCKER_CONFIG)
    applied = [json.loads(i) if i.lstrip().startswith("{") else None for _, i, _ in fake.calls if i]
    kinds_in_order = [d["kind"] if d else "multi" for d in applied]
    account = next(d for d in applied if d and d["kind"] == "ServiceAccount")
    assert account["metadata"]["name"] == "default"
    assert account["imagePullSecrets"] == [{"name": "lockkeeper-pull"}]
    first_stage = kinds_in_order.index("multi")
    assert kinds_in_order.index("ServiceAccount") < first_stage
    assert kinds_in_order.index("Secret") < first_stage


def test_without_a_pull_secret_file_no_pull_secret_or_service_account_is_applied(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, _ = deploy_doks(monkeypatch, tmp_path)
    assert "lockkeeper-pull" not in sent_secrets(fake)
    assert not any(i and '"ServiceAccount"' in i for _, i, _ in fake.calls)


@pytest.mark.parametrize("content", ["not json", "[]", '{"auths": []}', '{"x": 1}'])
def test_a_bad_pull_secret_file_is_rejected_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str
) -> None:
    install(monkeypatch, deploy_responder())
    pull = tmp_path / "auth.json"
    pull.write_text(content + "leak-canary")
    dsn_file = tmp_path / "dsn"
    dsn_file.write_text(MANAGED)
    with pytest.raises(driver.DriverError) as caught:
        driver.deploy(driver.Ctx(tmp_path / "out"), "doks", "i", dsn_file, pull)
    assert "leak-canary" not in str(caught.value)
    assert "auths" in str(caught.value)


def test_no_doks_secret_value_reaches_the_log_an_argv_or_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, out = deploy_doks(monkeypatch, tmp_path, pull=DOCKER_CONFIG)
    found = sent_secrets(fake)
    values = {
        MANAGED,
        PASSWORD,
        quote(PASSWORD, safe=""),
        found["lockkeeper-db"]["stringData"]["dsn"],
        DOCKER_CONFIG,
        DOCKER_AUTH,
        "tok3n-value",
    }
    for value in values:
        assert not any(value in part for cmd, _, _ in fake.calls for part in cmd), value
        for path in files_under(out):
            assert value not in path.read_text(), (value, path)


def staged_events(fake: Fake) -> list[str]:
    """Reduce the calls to `apply:<deployments in it>` and `rollout:<name>` events, in order."""
    events = []
    for cmd, inp, _ in fake.calls:
        if has(cmd, "apply") and inp:
            docs = [d for d in yaml.safe_load_all(inp) if d]
            if any(d.get("kind") in ("Deployment", "Service") for d in docs):
                names = sorted(d["metadata"]["name"] for d in docs if d["kind"] == "Deployment")
                events.append("apply:" + ",".join(names))
        elif has(cmd, "rollout", "status"):
            events.append("rollout:" + cmd[cmd.index("rollout") + 2].removeprefix("deploy/"))
    return events


def test_deploy_starts_the_application_only_after_the_infrastructure_is_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = install(monkeypatch, deploy_responder(secret_exists=True))
    args = ["deploy", "--target", "kind", "--image", "lockkeeper:dev", "--out", str(tmp_path)]
    assert driver.main(args) == 0
    assert staged_events(fake) == [
        "apply:mock-jira,postgres",
        "rollout:postgres",
        "rollout:mock-jira",
        "apply:lockkeeper-api,lockkeeper-worker",
        "rollout:lockkeeper-api",
        "rollout:lockkeeper-worker",
    ]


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
            f"lockkeeper-worker-{n}": {
                "uid": f"uid-{n}",
                "ip": f"10.0.0.{n}",
                "restarts": 0,
                "ready": True,
                "gen": 0,
                "cid": f"containerd://w{n}-0",
                "last": None,
                "waiting": False,
            }
            for n in range(3)
        }
        self.crash_loop = False  # a kill leaves the pod waiting out a back-off, restartCount flat
        self.interrupted = 99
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
        self.total_deadlines: dict[str, float] = {}  # load Job name -> its --total-deadline
        self.active_deadlines: dict[str, int | None] = {}  # Job name -> activeDeadlineSeconds
        self.exec_effective = True
        self.delete_effective = True
        self.records_text: str | None = None
        self.tasks = 1
        self.calls: list[list[str]] = []
        self.counter = "1"
        self.inflight: dict[str, int] = {}  # pod IP -> writes in flight in the mock
        self.inflight_after_polls = 0  # the writes only show from this many reads on
        self.inflight_reads = 0
        self.delay = (300, 1500)
        self.delay_puts: list[tuple[int, int]] = []
        self.on_inflight_read: Callable[[int], None] | None = None

    def mock_exec(self, cmd: list[str]) -> tuple[int, str, str]:
        """Answer a `python -c` run inside the mock pod: GET or PUT of an admin route."""
        at = cmd.index("python")
        assert cmd[at + 1] == "-c"
        url, *body = cmd[at + 3 :]
        if url.endswith("/_mock/inflight"):
            self.inflight_reads += 1
            if self.on_inflight_read is not None:
                self.on_inflight_read(self.inflight_reads)
            seen = self.inflight if self.inflight_reads > self.inflight_after_polls else {}
            return 0, json.dumps({"writes": seen}), ""
        assert url.endswith("/_mock/write-delay"), url
        if body:
            sent = json.loads(body[0])
            self.delay = (sent["min_ms"], sent["max_ms"])
            self.delay_puts.append(self.delay)
        return 0, json.dumps({"min_ms": self.delay[0], "max_ms": self.delay[1]}), ""

    def container_status(self, info: dict[str, Any]) -> dict[str, Any]:
        status: dict[str, Any] = {"name": "worker", "restartCount": info["restarts"]}
        if info["waiting"]:
            # A real kubelet: containerID is still the dead container's, and lastState has it.
            status["state"] = {"waiting": {"reason": "CrashLoopBackOff"}}
        else:
            status["state"] = {"running": {"startedAt": "2026-12-12T00:00:00Z"}}
        if info["waiting"] and info["last"] is not None:
            status["containerID"] = info["last"]
        elif info["cid"] is not None:
            status["containerID"] = info["cid"]
        if info["last"] is not None:
            status["lastState"] = {
                "terminated": {"containerID": info["last"], "exitCode": 137, "reason": "Error"}
            }
        return status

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
                "podIP": info["ip"],
                "conditions": [{"type": "Ready", "status": "True" if info["ready"] else "False"}],
                "containerStatuses": [self.container_status(info)],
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
            if "--total-deadline" in args:
                self.total_deadlines[name] = float(args[args.index("--total-deadline") + 1])
            self.active_deadlines[name] = job["spec"].get("activeDeadlineSeconds")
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
            return (
                0,
                json.dumps({"pass": True, "crash": {"interrupted_dispatches": self.interrupted}}),
                "",
            )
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
        if "exec" in cmd and "deploy/mock-jira" in cmd:
            return self.mock_exec(cmd)
        if "exec" in cmd:
            self.kills += 1
            name = cmd[cmd.index("exec") + 1]
            if self.exec_effective and name in self.pods:
                info = self.pods[name]
                info["last"] = info["cid"]
                info["gen"] += 1
                info["cid"] = f"containerd://{name}-{info['gen']}"
                if self.crash_loop:
                    info["waiting"] = True
                    info["ready"] = False
                else:
                    info["restarts"] += 1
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


# E2's load on DigitalOcean ran at 0.48 tasks/s (E1's at 0.43), so its 1200 tasks need about
# 2500 s. Under the shared 1800 s load deadline the load stopped after 933 tasks.
DOKS_LOAD_RATE = 0.4  # tasks/s, rounded down from the DigitalOcean run


def test_e2_load_deadline_leaves_time_for_every_task_at_the_doks_rate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    cluster.complete_after_restarts = 6  # the load outlasts all six rollouts
    install(monkeypatch, cluster)
    code = driver.experiment(
        driver.Ctx(tmp_path), "e2", target="kind", image="lockkeeper:dev", dsn_file=None
    )
    assert code == 0
    assert cluster.total_deadlines["loadgen-e2"] >= driver.Params().e2_tasks / DOKS_LOAD_RATE


# The audit reads every task in the store. On DigitalOcean, with about 4750 tasks stored, E2's
# audit took 295 s, and the 240 s Job deadline killed it.
DOKS_AUDIT_S = 295


def test_the_audit_job_deadline_covers_the_audit_measured_on_doks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    install(monkeypatch, cluster)
    driver.phase(driver.Ctx(tmp_path), "r", clients=2, tasks=2, deadline_s=60)
    assert (cluster.active_deadlines["audit-r"] or 0) >= DOKS_AUDIT_S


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
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, quick_aim: None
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
    assert [x["exit_code"] for x in lines] == [137, None, 137]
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


def test_the_dead_container_in_a_crash_loop_shape_verifies_through_the_terminated_record() -> None:
    dead = "containerd://dead"
    pod = {
        "status": {
            "containerStatuses": [
                {
                    "name": "worker",
                    "restartCount": 3,
                    "containerID": dead,
                    "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                    "lastState": {"terminated": {"containerID": dead, "exitCode": 137}},
                }
            ]
        }
    }
    assert driver.running_container_id(pod) is None
    record = driver.terminated_record(pod, dead)
    assert record is not None
    assert record["exitCode"] == 137


def test_a_sigkill_is_verified_by_container_id_while_restart_count_stays_flat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    # In CrashLoopBackOff the kubelet raises restartCount only when it starts the new container.
    cluster = Cluster()
    cluster.crash_loop = True
    cluster.complete_after_kills = 2
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    stats = driver.chaos(
        ctx,
        modes=["sigkill"],
        interval=(0.0, 0.01),
        seed=7,
        max_s=30.0,
        job_done=lambda: driver.job_finished(ctx, "loadgen-x"),
    )
    lines = [json.loads(x) for x in (tmp_path / "kills.jsonl").read_text().splitlines()]
    assert [x["verified"] for x in lines] == [True, True]
    assert [x["exit_code"] for x in lines] == [137, 137]
    assert all(info["restarts"] == 0 for info in cluster.pods.values())
    assert (stats.kills, stats.verified) == (2, 2)


def test_a_waiting_pod_is_never_chosen_as_a_kill_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    for info in cluster.pods.values():
        info["waiting"] = True  # Ready stays True in this fake: only the state says waiting
        info["last"] = info["cid"]
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    stats = driver.chaos(
        ctx,
        modes=["sigkill"],
        interval=(0.0, 0.01),
        seed=7,
        max_s=30.0,
        job_done=lambda: (
            (tmp_path / "steps.log").exists()
            and "no worker has a running container" in (tmp_path / "steps.log").read_text()
        ),
    )
    assert stats.kills == 0
    assert not any("exec" in c for c in cluster.calls)


def test_a_sigkill_of_a_pod_with_no_running_container_id_is_unverified_and_logged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    for info in cluster.pods.values():
        info["cid"] = None
    cluster.complete_after_kills = 1
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    stats = driver.chaos(
        ctx,
        modes=["sigkill"],
        interval=(0.0, 0.01),
        seed=7,
        max_s=30.0,
        job_done=lambda: driver.job_finished(ctx, "loadgen-x"),
    )
    line = json.loads((tmp_path / "kills.jsonl").read_text().splitlines()[0])
    assert line["verified"] is False
    assert line["exit_code"] is None
    assert (stats.kills, stats.verified) == (1, 0)
    assert "no running container id" in (tmp_path / "steps.log").read_text().lower()


def capped(root: Path) -> bool:
    log = root / "steps.log"
    return log.exists() and "kill cap" in log.read_text()


def test_chaos_kills_each_pod_at_most_the_per_pod_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    import dataclasses

    monkeypatch.setattr(driver, "PARAMS", dataclasses.replace(driver.PARAMS, e1_kills_per_pod=2))
    cluster = Cluster()
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    stats = driver.chaos(
        ctx,
        modes=["sigkill"],
        interval=(0.0, 0.01),
        seed=3,
        max_s=30.0,
        job_done=lambda: capped(tmp_path),
    )
    lines = [json.loads(x) for x in (tmp_path / "kills.jsonl").read_text().splitlines()]
    per_pod = {name: sum(x["pod"] == name for x in lines) for name in cluster.pods}
    assert per_pod == {name: 2 for name in cluster.pods}
    assert stats.kills == 6
    assert "kill cap" in (tmp_path / "steps.log").read_text()


def test_the_per_pod_cap_applies_in_force_delete_mode_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    import dataclasses

    monkeypatch.setattr(driver, "PARAMS", dataclasses.replace(driver.PARAMS, e1_kills_per_pod=1))
    cluster = Cluster()
    cluster.delete_effective = False  # the pods keep their names, so the cap binds
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    stats = driver.chaos(
        ctx,
        modes=["force-delete"],
        interval=(0.0, 0.01),
        seed=3,
        max_s=30.0,
        job_done=lambda: capped(tmp_path),
    )
    assert stats.kills == 3


def aimed(tmp_path: Path, ctx: driver.Ctx, mode: str = "sigkill", **kw: Any) -> driver.ChaosStats:
    return driver.chaos(
        ctx,
        modes=[mode],
        interval=(0.0, 0.01),
        seed=kw.pop("seed", 7),
        max_s=30.0,
        job_done=kw.pop("job_done"),
        aim=True,
    )


def kill_lines(tmp_path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (tmp_path / "kills.jsonl").read_text().splitlines()]


@pytest.fixture
def quick_aim(monkeypatch: pytest.MonkeyPatch, fast: None) -> None:
    import dataclasses

    params = dataclasses.replace(driver.PARAMS, e1_aim_every_s=0.0, e1_aim_wait_s=0.02)
    monkeypatch.setattr(driver, "PARAMS", params)


def test_an_aimed_kill_picks_the_pod_whose_ip_has_a_write_in_flight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, quick_aim: None
) -> None:
    for seed in (1, 2, 3):
        cluster = Cluster()
        cluster.inflight = {"10.0.0.1": 2}
        cluster.complete_after_kills = 1
        install(monkeypatch, cluster)
        out = tmp_path / str(seed)
        ctx = driver.Ctx(out)
        stats = aimed(
            out, ctx, seed=seed, job_done=lambda c=ctx: driver.job_finished(c, "loadgen-x")
        )
        (line,) = kill_lines(out)
        assert line["pod"] == "lockkeeper-worker-1"
        assert line["in_flight"] == 2
        assert (stats.kills, stats.aimed) == (1, 1)


def test_an_aimed_kill_waits_for_a_write_to_appear(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, quick_aim: None
) -> None:
    import dataclasses

    params = dataclasses.replace(driver.PARAMS, e1_aim_wait_s=5.0)
    monkeypatch.setattr(driver, "PARAMS", params)
    cluster = Cluster()
    cluster.inflight = {"10.0.0.2": 1}
    cluster.inflight_after_polls = 3
    cluster.complete_after_kills = 1
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    aimed(tmp_path, ctx, job_done=lambda: driver.job_finished(ctx, "loadgen-x"))
    (line,) = kill_lines(tmp_path)
    assert (line["pod"], line["in_flight"]) == ("lockkeeper-worker-2", 1)
    assert cluster.inflight_reads == 4


def test_with_no_write_in_flight_the_kill_falls_back_to_a_random_pod(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, quick_aim: None
) -> None:
    cluster = Cluster()
    cluster.complete_after_kills = 2
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    stats = aimed(tmp_path, ctx, job_done=lambda: driver.job_finished(ctx, "loadgen-x"))
    lines = kill_lines(tmp_path)
    assert [x["in_flight"] for x in lines] == [0, 0]
    assert (stats.kills, stats.aimed) == (2, 0)
    assert cluster.inflight_reads >= 2


def test_an_aimed_phase_without_aim_never_reads_the_mock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    cluster.inflight = {"10.0.0.1": 1}
    cluster.complete_after_kills = 1
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    driver.chaos(
        ctx,
        job_done=lambda: driver.job_finished(ctx, "loadgen-x"),
        **chaos_args(tmp_path),
    )
    assert cluster.inflight_reads == 0
    assert kill_lines(tmp_path)[0]["in_flight"] == 0


def test_a_pod_at_the_cap_is_never_aimed_at(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, quick_aim: None
) -> None:
    import dataclasses

    monkeypatch.setattr(driver, "PARAMS", dataclasses.replace(driver.PARAMS, e1_kills_per_pod=1))
    cluster = Cluster()
    cluster.inflight = {"10.0.0.0": 3}
    cluster.delete_effective = False  # the pods keep their names, so the cap binds
    cluster.complete_after_kills = 2
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    aimed(
        tmp_path, ctx, mode="force-delete", job_done=lambda: driver.job_finished(ctx, "loadgen-x")
    )
    lines = kill_lines(tmp_path)
    assert (lines[0]["pod"], lines[0]["in_flight"]) == ("lockkeeper-worker-0", 3)
    assert lines[1]["pod"] != "lockkeeper-worker-0"
    assert lines[1]["in_flight"] == 0


def test_a_pod_with_no_running_container_is_never_aimed_at_for_a_sigkill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, quick_aim: None
) -> None:
    cluster = Cluster()
    cluster.pods["lockkeeper-worker-0"]["waiting"] = True
    cluster.pods["lockkeeper-worker-0"]["last"] = cluster.pods["lockkeeper-worker-0"]["cid"]
    cluster.inflight = {"10.0.0.0": 3}
    cluster.complete_after_kills = 1
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    aimed(tmp_path, ctx, job_done=lambda: driver.job_finished(ctx, "loadgen-x"))
    (line,) = kill_lines(tmp_path)
    assert line["pod"] != "lockkeeper-worker-0"
    assert line["in_flight"] == 0


def test_an_aimed_kill_prefers_the_pod_with_the_most_writes_in_flight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, quick_aim: None
) -> None:
    for seed in (1, 2, 3):
        cluster = Cluster()
        cluster.inflight = {"10.0.0.0": 1, "10.0.0.1": 3, "10.0.0.2": 2}
        cluster.complete_after_kills = 1
        install(monkeypatch, cluster)
        out = tmp_path / str(seed)
        ctx = driver.Ctx(out)
        aimed(out, ctx, seed=seed, job_done=lambda c=ctx: driver.job_finished(c, "loadgen-x"))
        (line,) = kill_lines(out)
        assert (line["pod"], line["in_flight"]) == ("lockkeeper-worker-1", 3)


def test_the_job_finishing_during_the_aim_wait_leads_to_no_kill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, quick_aim: None
) -> None:
    import dataclasses

    monkeypatch.setattr(
        driver, "PARAMS", dataclasses.replace(driver.PARAMS, e1_aim_wait_s=5.0, e1_aim_every_s=0.0)
    )
    cluster = Cluster()
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    stats = aimed(tmp_path, ctx, job_done=lambda: cluster.inflight_reads >= 3)
    assert stats.kills == 0
    assert not any("exec" in c and "deploy/mock-jira" not in c for c in cluster.calls)
    assert not any(c[:2] == ["delete", "pod"] for c in cluster.calls)


def test_the_aim_wait_stops_at_the_end_of_the_chaos_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, quick_aim: None
) -> None:
    import dataclasses

    monkeypatch.setattr(
        driver, "PARAMS", dataclasses.replace(driver.PARAMS, e1_aim_wait_s=60.0, e1_aim_every_s=0.0)
    )
    cluster = Cluster()
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    started = time.monotonic()
    stats = driver.chaos(
        ctx,
        modes=["sigkill"],
        interval=(0.0, 0.01),
        seed=7,
        max_s=0.2,
        job_done=lambda: False,
        aim=True,
    )
    assert time.monotonic() - started < 5.0
    assert stats.kills == 0


def test_a_container_that_restarted_during_the_aim_wait_is_verified_against_the_new_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, quick_aim: None
) -> None:
    cluster = Cluster()
    cluster.inflight = {"10.0.0.1": 2}
    cluster.exec_effective = False  # the kill does nothing, so the new container stays
    cluster.complete_after_kills = 1

    def restart(_reads: int) -> None:
        cluster.pods["lockkeeper-worker-1"]["cid"] = "containerd://restarted"

    cluster.on_inflight_read = restart
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    stats = aimed(tmp_path, ctx, job_done=lambda: driver.job_finished(ctx, "loadgen-x"))
    (line,) = kill_lines(tmp_path)
    assert line["pod"] == "lockkeeper-worker-1"
    # Against the stale id the unchanged container would look replaced and count as verified.
    assert (line["verified"], stats.verified) == (False, 0)


def test_a_pod_that_is_gone_after_the_aim_is_skipped_without_a_kill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, quick_aim: None
) -> None:
    cluster = Cluster()
    cluster.inflight = {"10.0.0.1": 2}

    def vanish(_n: int) -> None:
        cluster.pods.pop("lockkeeper-worker-1", None)

    cluster.on_inflight_read = vanish
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    stats = aimed(tmp_path, ctx, job_done=lambda: "skipped" in log_text(tmp_path))
    assert stats.kills == 0
    assert "gone" in log_text(tmp_path)


def test_a_pod_that_is_not_ready_after_the_aim_is_skipped_without_a_kill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, quick_aim: None
) -> None:
    cluster = Cluster()
    cluster.inflight = {"10.0.0.1": 2}

    def unready(_n: int) -> None:
        cluster.pods["lockkeeper-worker-1"]["ready"] = False

    cluster.on_inflight_read = unready
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    stats = aimed(tmp_path, ctx, job_done=lambda: "skipped" in log_text(tmp_path))
    assert stats.kills == 0
    assert "not Ready" in log_text(tmp_path)


def log_text(root: Path) -> str:
    log = root / "steps.log"
    return log.read_text() if log.exists() else ""


def test_a_phase_warns_when_the_mock_delay_differs_from_the_manifest_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    cluster.delay = (10, 20)  # left behind by a driver that died mid-phase
    install(monkeypatch, cluster)
    aimed_phase(tmp_path)
    assert cluster.delay == driver.PARAMS.mock_write_delay_ms
    assert "write delay" in log_text(tmp_path)
    assert "(10, 20)" in log_text(tmp_path)


def test_the_manifest_write_delay_is_the_restore_value() -> None:
    manifest = Path(__file__).parents[2] / "deploy/k8s/base/mock-jira.yaml"
    args = next(
        d["spec"]["template"]["spec"]["containers"][0]["args"]
        for d in yaml.safe_load_all(manifest.read_text())
        if d and d.get("kind") == "Deployment"
    )
    low, high = args[args.index("--write-delay-ms") + 1].split(":")
    assert (int(low), int(high)) == driver.PARAMS.mock_write_delay_ms


def test_a_chaos_side_reports_the_kills_that_found_a_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, quick_aim: None
) -> None:
    cluster = Cluster()
    cluster.inflight = {"10.0.0.1": 1}
    cluster.complete_after_kills = 2
    install(monkeypatch, cluster)
    ctx = driver.Ctx(tmp_path)
    result = driver._chaos_side(["sigkill"], aim=True)(
        ctx, lambda: driver.job_finished(ctx, "loadgen-x"), driver.RestartTracker()
    )
    assert result.facts["kills_aimed"] == 2
    assert result.facts["kills"] == 2


def aimed_phase(tmp_path: Path, **kw: Any) -> driver.Outcome:
    return driver.phase(
        driver.Ctx(tmp_path), "r", clients=2, tasks=2, deadline_s=60, write_delay=(2000, 5000), **kw
    )


def test_a_phase_sets_the_write_delay_and_restores_the_manifest_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    install(monkeypatch, cluster)
    aimed_phase(tmp_path)
    assert cluster.delay_puts == [(2000, 5000), (300, 1500)]
    assert cluster.delay == (300, 1500)


def test_a_failing_phase_still_restores_the_write_delay(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    cluster.fail_job_apply_for = "r"
    install(monkeypatch, cluster)
    out = aimed_phase(tmp_path)
    assert out.code != 0
    assert cluster.delay_puts == [(2000, 5000), (300, 1500)]


def test_the_two_external_kill_phases_are_aimed_with_a_longer_write_delay(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, quick_aim: None
) -> None:
    cluster = Cluster()
    cluster.complete_after_polls = 40
    install(monkeypatch, cluster)
    driver.experiment(
        driver.Ctx(tmp_path), "e1", target="kind", image="lockkeeper:dev", dsn_file=None
    )
    delay = driver.PARAMS.e1_write_delay_ms
    assert cluster.delay_puts == [delay, (300, 1500), delay, (300, 1500)]
    assert cluster.inflight_reads > 0


def test_the_aimed_write_delay_stays_below_the_write_timeouts() -> None:
    from lockkeeper.jira.gateway import WRITE_READ_TIMEOUT_S
    from lockkeeper.wiring import EXECUTE_TIMEOUT_MS

    low, high = driver.PARAMS.e1_write_delay_ms
    assert 0 < low <= high
    # The mock sends nothing until its delay ends, so the write client's read timeout bounds
    # the whole delay; a slower write would time out instead of waiting for the kill.
    assert high + 1000 <= WRITE_READ_TIMEOUT_S * 1000
    assert high + 5000 < EXECUTE_TIMEOUT_MS  # the kernel's budget for one dispatch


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


def test_set_hooks_sets_the_crash_budget_and_clear_hooks_removes_every_variable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster = Cluster()
    install(monkeypatch, cluster)
    args = ["set-hooks", "--p", "0.02", "--points", "after_dispatch", "--max", "4"]
    assert driver.main([*args, "--out", str(tmp_path)]) == 0
    (setting,) = [c for c in cluster.calls if "set" in c and "env" in c]
    assert "LOCKKEEPER_TEST_KILL_MAX=4" in setting
    assert "LOCKKEEPER_TEST_KILL_STATE=/var/lib/lockkeeper-test/kills" in setting
    assert "LOCKKEEPER_TEST_KILL_P=0.02" in setting
    assert driver.main(["clear-hooks", "--out", str(tmp_path)]) == 0
    clearing = [c for c in cluster.calls if "set" in c and "env" in c][-1]
    assert "LOCKKEEPER_TEST_KILL_MAX-" in clearing
    assert "LOCKKEEPER_TEST_KILL_STATE-" in clearing


def test_a_kill_phase_with_too_few_interrupted_dispatches_fails_in_outcome_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    import dataclasses

    monkeypatch.setattr(driver, "PARAMS", dataclasses.replace(driver.PARAMS, e1_min_interrupted=10))
    cluster = Cluster()
    cluster.interrupted = 7
    install(monkeypatch, cluster)
    out = driver.phase(
        driver.Ctx(tmp_path), "e1hook", clients=2, tasks=2, deadline_s=60, evidence=True
    )
    saved = json.loads((tmp_path / "e1hook" / "outcome.json").read_text())
    assert out.code == 1
    assert saved["code"] == 1
    assert any("7 interrupted dispatches is not evidence" in n for n in saved["notes"])


def test_outcome_json_and_experiment_json_agree_for_a_kill_phase(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    import dataclasses

    monkeypatch.setattr(driver, "PARAMS", dataclasses.replace(driver.PARAMS, e1_min_interrupted=10))
    cluster = Cluster()
    cluster.interrupted = 7
    install(monkeypatch, cluster)
    code = driver.experiment(
        driver.Ctx(tmp_path), "e1", target="kind", image="lockkeeper:dev", dsn_file=None
    )
    assert code != 0
    experiment = json.loads((tmp_path / "experiment.json").read_text())
    for name, status in experiment["phases"].items():
        outcome = json.loads((tmp_path / name / "outcome.json").read_text())
        assert (outcome["code"] == 0) == (status == "ok"), name


def test_params_hold_the_rehearsal_values_and_fit_the_mock() -> None:
    p = driver.Params()
    assert p.e1_clients == 32
    assert p.e1_tasks == 600
    assert p.e1_kills_per_pod == 4
    assert p.e1_hook_p == 0.02
    assert p.e1_hook_max_per_pod == 4
    assert p.nodes_ready_s == 180.0
    assert p.e1_interval == (15.0, 30.0)
    assert p.e1_clients <= 64  # the config scripts load01..load64
    e3 = sum(max(p.e3_tasks_per_client * n, p.e3_min_tasks) for n in p.e3_levels) * len(
        p.e3_workers
    )
    total = p.smoke_tasks + 3 * p.e1_tasks + p.e2_tasks + e3
    assert total == 3820
    assert total <= p.mock_issues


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


def test_awaiting_at_kills_counts_tasks_between_proposal_and_decision_at_each_verified_kill() -> (
    None
):
    kills = [
        {"t": 10.0, "verified": True},
        {"t": 20.0, "verified": True},
        {"t": 30.0, "verified": False},  # never killed anything
    ]
    records: list[dict[str, Any]] = [
        {"t_proposal": 5.0, "t_decided": 15.0},  # waiting at 10
        {"t_proposal": 8.0, "t_decided": None},  # never decided: waiting at 10 and 20
        {"t_proposal": 25.0, "t_decided": 26.0},  # waiting at no kill
        {"t_proposal": None, "t_decided": None},  # never reached a proposal
        {},
    ]
    assert driver.awaiting_at_kills(kills, records) == {
        "kills_during_approval": 2,
        "awaiting_at_kills": 3,
    }


def test_a_kill_phase_reports_the_tasks_awaiting_approval_at_its_kills(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    waiting = {"t_proposal": 0.0, "t_decided": None}
    cluster.records_text = (
        f"RECORD {json.dumps(record(1) | waiting)}\n"
        f"RECORD {json.dumps(record(2) | {'t_proposal': 0.0, 't_decided': 1.0})}\n"
        'SUMMARY {"requested": 2, "tasks": 2}\n'
    )
    install(monkeypatch, cluster)

    def side(ctx: driver.Ctx, job_done: Callable[[], bool], tracker: Any) -> driver.SideResult:
        ctx.append_json("kills.jsonl", {"t": 5.0, "verified": True})
        return driver.SideResult()

    out = driver.phase(driver.Ctx(tmp_path), "r", clients=2, tasks=2, deadline_s=60, side=side)
    assert out.facts["kills_during_approval"] == 1
    assert out.facts["awaiting_at_kills"] == 1
    saved = json.loads((tmp_path / "r" / "outcome.json").read_text())
    assert saved["facts"]["awaiting_at_kills"] == 1


def test_a_phase_without_kills_reports_no_awaiting_counts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fast: None
) -> None:
    cluster = Cluster()
    install(monkeypatch, cluster)
    out = driver.phase(driver.Ctx(tmp_path), "r", clients=2, tasks=2, deadline_s=60)
    assert "awaiting_at_kills" not in out.facts


def test_the_doks_cpu_target_deploys_with_the_same_secrets_as_doks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "plain").mkdir()
    (tmp_path / "raised").mkdir()
    plain, _ = deploy_doks(monkeypatch, tmp_path / "plain")
    raised, _ = deploy_doks(monkeypatch, tmp_path / "raised", target="doks-cpu")
    assert sent_secrets(raised).keys() == sent_secrets(plain).keys()
    for name in ("lockkeeper-upstream", "lockkeeper-db"):  # lockkeeper-keys is random each time
        assert sent_secrets(raised)[name] == sent_secrets(plain)[name]


def test_the_doks_cpu_target_needs_a_dsn_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    install(monkeypatch, deploy_responder())
    with pytest.raises(driver.DriverError, match="dsn-file"):
        driver.deploy(driver.Ctx(tmp_path), "doks-cpu", "reg/lockkeeper:1", None, None)


def test_the_doks_cpu_target_renders_its_own_overlay() -> None:
    assert driver.overlay_path("doks-cpu").name == "doks-cpu"
    assert (driver.overlay_path("doks-cpu") / "kustomization.yaml").is_file()
