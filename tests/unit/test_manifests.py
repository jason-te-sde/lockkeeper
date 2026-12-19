"""Render the kustomize overlays and check the properties the experiments rely on."""

import base64
import copy
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
KUBECTL = shutil.which("kubectl")

pytestmark = pytest.mark.skipif(KUBECTL is None, reason="kubectl is not installed")


def render(overlay: str) -> list[dict[str, Any]]:
    assert KUBECTL is not None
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


@pytest.fixture(params=["kind", "doks", "doks-cpu"])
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
    assert not [d for d in docs if d["metadata"]["name"] == "postgres"]
    for name in ("lockkeeper-api", "lockkeeper-worker", "mock-jira"):
        assert containers(deployment(docs, name))[0]["imagePullPolicy"] == "IfNotPresent"
    for name in ("lockkeeper-api", "lockkeeper-worker"):
        env = {e["name"]: e for e in containers(deployment(docs, name))[0]["env"]}
        for secret_env in ("LOCKKEEPER_DSN", "LOCKKEEPER_BINDING_KEY", "LOCKKEEPER_SESSION_SECRET"):
            assert "value" not in env[secret_env]
            assert "secretKeyRef" in env[secret_env]["valueFrom"]


EXPECTED_ARGS = {
    "mock-jira": (
        "mock-jira --fixture /app/fixtures/base.yaml --load-issues 6000 --host 0.0.0.0 "
        "--site-url http://mock-jira:8710 --write-delay-ms 300:1500 --seed 1"
    ),
    "lockkeeper-api": "serve --role api --host 0.0.0.0 --port 8700 --scripted-load",
    "lockkeeper-worker": (
        "serve --role worker --threads 4 --host 0.0.0.0 --health-port 8701 --scripted-load"
    ),
}
EXPECTED_REPLICAS = {"mock-jira": 1, "lockkeeper-api": 2, "lockkeeper-worker": 3}


def test_replicas_and_args_match_the_experiment_design(docs: list[dict[str, Any]]) -> None:
    for name, args in EXPECTED_ARGS.items():
        dep = deployment(docs, name)
        assert dep["spec"]["replicas"] == EXPECTED_REPLICAS[name], name
        assert " ".join(containers(dep)[0]["args"]) == args, name


def test_grace_periods_and_probes_allow_a_clean_drain(docs: list[dict[str, Any]]) -> None:
    api = deployment(docs, "lockkeeper-api")["spec"]["template"]["spec"]
    assert api["terminationGracePeriodSeconds"] == 30
    assert containers(deployment(docs, "lockkeeper-api"))[0]["lifecycle"]["preStop"]["exec"][
        "command"
    ] == ["sleep", "5"]

    worker = deployment(docs, "lockkeeper-worker")["spec"]["template"]["spec"]
    grace = worker["terminationGracePeriodSeconds"]
    assert grace == 40
    c = worker["containers"][0]
    env = {e["name"]: e.get("value") for e in c["env"]}
    assert int(env["LOCKKEEPER_DRAIN_S"] or 0) < grace
    live = c["livenessProbe"]
    assert live["failureThreshold"] * live["periodSeconds"] > grace
    assert c["readinessProbe"]["httpGet"]["path"] == "/healthz"
    assert live["httpGet"]["path"] == "/healthz"


def test_workers_spread_across_nodes(docs: list[dict[str, Any]]) -> None:
    spec = deployment(docs, "lockkeeper-worker")["spec"]["template"]["spec"]
    (spread,) = spec["topologySpreadConstraints"]
    assert spread["maxSkew"] == 1
    assert spread["topologyKey"] == "kubernetes.io/hostname"
    assert spread["whenUnsatisfiable"] == "ScheduleAnyway"


def test_the_worker_keeps_the_crash_test_count_in_an_empty_dir(docs: list[dict[str, Any]]) -> None:
    spec = deployment(docs, "lockkeeper-worker")["spec"]["template"]["spec"]
    (volume,) = [v for v in spec["volumes"] if v["name"] == "crash-test-state"]
    assert volume == {"name": "crash-test-state", "emptyDir": {}}
    (mount,) = [m for m in spec["containers"][0]["volumeMounts"] if m["name"] == "crash-test-state"]
    assert mount["mountPath"] == "/var/lib/lockkeeper-test"
    assert not mount.get("readOnly", False)


def test_the_doks_pool_sits_in_front_of_the_managed_database() -> None:
    docs = render("doks")
    bouncer = deployment(docs, "pgbouncer")
    env = {e["name"]: e for e in containers(bouncer)[0]["env"]}
    for var, key in (
        ("DB_HOST", "host"),
        ("DB_PORT", "port"),
        ("DB_USER", "user"),
        ("DB_PASSWORD", "password"),
        ("DB_NAME", "dbname"),
    ):
        assert "value" not in env[var], var
        assert env[var]["valueFrom"]["secretKeyRef"] == {"name": "lockkeeper-upstream", "key": key}
    assert env["SERVER_TLS_SSLMODE"]["value"] == "require"
    assert env["POOL_MODE"]["value"] == "session"
    assert env["AUTH_TYPE"]["value"] == "scram-sha-256"
    assert int(env["MAX_CLIENT_CONN"]["value"]) == 500
    assert int(env["DEFAULT_POOL_SIZE"]["value"]) <= 44
    (svc,) = [s for s in kinds(docs, "Service") if s["metadata"]["name"] == "pgbouncer"]
    assert svc["spec"]["ports"][0]["port"] == 5432


def test_the_kind_pool_is_unchanged_by_the_doks_pool() -> None:
    bouncer = deployment(render("kind"), "pgbouncer")
    env = {e["name"]: e.get("value") for e in containers(bouncer)[0]["env"]}
    assert env["DB_HOST"] == "postgres"
    assert env["DEFAULT_POOL_SIZE"] == "50"
    assert "SERVER_TLS_SSLMODE" not in env


def test_the_driver_starts_the_doks_pool_before_the_application() -> None:
    from lockkeeper.cluster import driver

    docs = render("doks")
    stage1 = {
        d["metadata"]["name"] for d in kinds(docs, "Deployment") if not driver._is_application(d)
    }
    assert stage1 == {"mock-jira", "pgbouncer"}


def test_every_object_renders_in_the_lockkeeper_namespace(docs: list[dict[str, Any]]) -> None:
    # `kubectl apply -k` on its own must not put anything, PgBouncer included, in `default`.
    for doc in docs:
        if doc["kind"] == "Namespace":
            continue
        assert doc["metadata"].get("namespace") == "lockkeeper", doc["metadata"]["name"]


def test_the_doks_cpu_overlay_raises_only_the_app_pods_cpu_limits() -> None:
    plain = render("doks")
    raised = render("doks-cpu")
    app = ("lockkeeper-worker", "lockkeeper-api")
    for name in app:
        assert containers(deployment(raised, name))[0]["resources"]["limits"]["cpu"] == "4", name
    # With those two limits put back, the render is exactly the doks overlay's.
    restored = copy.deepcopy(raised)
    for name in app:
        limits = containers(deployment(restored, name))[0]["resources"]["limits"]
        limits["cpu"] = containers(deployment(plain, name))[0]["resources"]["limits"]["cpu"]
    assert restored == plain
