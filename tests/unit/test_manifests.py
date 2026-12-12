"""Render the kustomize overlays and check the properties the experiments rely on."""

import base64
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
KUBECTL = shutil.which("kubectl") or ("/opt/homebrew/bin/kubectl")

pytestmark = pytest.mark.skipif(not Path(KUBECTL).exists(), reason="kubectl is not installed")


def render(overlay: str) -> list[dict[str, Any]]:
    out = subprocess.run(
        [KUBECTL, "kustomize", str(ROOT / "deploy" / "k8s" / "overlays" / overlay)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def kinds(docs: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [d for d in docs if d["kind"] == kind]


def deployment(docs: list[dict[str, Any]], name: str) -> dict[str, Any]:
    (found,) = [d for d in kinds(docs, "Deployment") if d["metadata"]["name"] == name]
    return found


def containers(dep: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = dep["spec"]["template"]["spec"]["containers"]
    return result


@pytest.fixture(params=["kind", "doks"])
def docs(request: pytest.FixtureRequest) -> list[dict[str, Any]]:
    return render(request.param)


def test_every_container_has_requests_and_limits(docs: list[dict[str, Any]]) -> None:
    deployments = kinds(docs, "Deployment")
    assert deployments
    for dep in deployments:
        for c in containers(dep):
            res = c["resources"]
            for side in ("requests", "limits"):
                assert res[side]["cpu"], (dep["metadata"]["name"], side)
                assert res[side]["memory"], (dep["metadata"]["name"], side)


def test_nothing_is_exposed_outside_the_cluster(docs: list[dict[str, Any]]) -> None:
    assert not kinds(docs, "Ingress")
    services = kinds(docs, "Service")
    assert services
    for svc in services:
        assert svc["spec"].get("type", "ClusterIP") == "ClusterIP", svc["metadata"]["name"]


def test_api_and_worker_roll_with_no_unavailable_pod(docs: list[dict[str, Any]]) -> None:
    for name in ("lockkeeper-api", "lockkeeper-worker"):
        strategy = deployment(docs, name)["spec"]["strategy"]
        assert strategy["type"] == "RollingUpdate"
        assert strategy["rollingUpdate"] == {"maxUnavailable": 0, "maxSurge": 1}
    assert deployment(docs, "mock-jira")["spec"]["strategy"]["type"] == "Recreate"


def test_the_worker_id_comes_from_the_pod_name(docs: list[dict[str, Any]]) -> None:
    (worker,) = containers(deployment(docs, "lockkeeper-worker"))
    env = {e["name"]: e for e in worker["env"]}
    ref = env["LOCKKEEPER_WORKER_ID"]["valueFrom"]["fieldRef"]
    assert ref["fieldPath"] == "metadata.name"
    assert env["LOCKKEEPER_DRAIN_S"]["value"] == "25"


def test_container_names_and_labels_are_what_the_driver_selects(
    docs: list[dict[str, Any]],
) -> None:
    expected = {"mock-jira": "mock-jira", "lockkeeper-api": "api", "lockkeeper-worker": "worker"}
    for dep_name, container in expected.items():
        dep = deployment(docs, dep_name)
        assert [c["name"] for c in containers(dep)] == [container]
        for labels in (dep["metadata"]["labels"], dep["spec"]["template"]["metadata"]["labels"]):
            assert labels["app.kubernetes.io/name"] == dep_name
            assert labels["app.kubernetes.io/part-of"] == "lockkeeper"
        assert dep["spec"]["selector"]["matchLabels"]["app.kubernetes.io/name"] == dep_name


def test_mock_jira_preloads_enough_issues(docs: list[dict[str, Any]]) -> None:
    (mock,) = containers(deployment(docs, "mock-jira"))
    args = mock["args"]
    assert args[args.index("--load-issues") + 1] == "6000"


def test_the_kind_pool_runs_in_session_mode() -> None:
    docs = render("kind")
    bouncer = deployment(docs, "pgbouncer")
    env = {e["name"]: e.get("value") for e in containers(bouncer)[0]["env"]}
    assert env["POOL_MODE"] == "session"
    assert any(s["metadata"]["name"] == "pgbouncer" for s in kinds(docs, "Service"))
    (secret,) = [s for s in kinds(docs, "Secret") if s["metadata"]["name"] == "lockkeeper-db"]
    dsn = base64.b64decode(secret["data"]["dsn"]).decode()
    assert dsn.endswith("@pgbouncer:5432/lockkeeper")
    for name in ("lockkeeper-api", "lockkeeper-worker", "mock-jira"):
        assert containers(deployment(docs, name))[0]["imagePullPolicy"] == "IfNotPresent"


def test_no_secret_value_is_in_the_doks_overlay() -> None:
    docs = render("doks")
    assert not kinds(docs, "Secret")
    assert not [d for d in docs if d["metadata"]["name"] in ("postgres", "pgbouncer")]
    for name in ("lockkeeper-api", "lockkeeper-worker", "mock-jira"):
        assert containers(deployment(docs, name))[0]["imagePullPolicy"] == "IfNotPresent"
    for name in ("lockkeeper-api", "lockkeeper-worker"):
        env = {e["name"]: e for e in containers(deployment(docs, name))[0]["env"]}
        for secret_env in ("LOCKKEEPER_DSN", "LOCKKEEPER_BINDING_KEY", "LOCKKEEPER_SESSION_SECRET"):
            assert "value" not in env[secret_env]
            assert "secretKeyRef" in env[secret_env]["valueFrom"]
