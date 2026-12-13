"""Pure helpers for the cluster driver: resource arithmetic and Kubernetes object rendering.

Nothing here runs a process or sleeps, so it is all testable without a cluster.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

NAMESPACE = "lockkeeper"
_MEM_SUFFIX = {
    "Ki": 1024,
    "Mi": 1024**2,
    "Gi": 1024**3,
    "Ti": 1024**4,
    "k": 1000,
    "K": 1000,
    "M": 1000**2,
    "G": 1000**3,
    "T": 1000**4,
}


@dataclass(frozen=True)
class Resources:
    """CPU in millicores and memory in bytes."""

    cpu_m: int = 0
    mem_b: int = 0

    def __add__(self, other: Resources) -> Resources:
        """Add two amounts."""
        return Resources(self.cpu_m + other.cpu_m, self.mem_b + other.mem_b)

    def __sub__(self, other: Resources) -> Resources:
        """Subtract an amount."""
        return Resources(self.cpu_m - other.cpu_m, self.mem_b - other.mem_b)

    def fits_in(self, free: Resources) -> bool:
        """Say whether both dimensions fit in `free`."""
        return self.cpu_m <= free.cpu_m and self.mem_b <= free.mem_b

    def as_json(self) -> dict[str, int]:
        """Return a JSON-ready mapping."""
        return {"cpu_m": self.cpu_m, "mem_b": self.mem_b}


def parse_cpu(text: str) -> int:
    """Return millicores for `500m`, `2` or `0.5`."""
    if text.endswith("m"):
        return int(float(text[:-1]))
    return round(float(text) * 1000)


def parse_memory(text: str) -> int:
    """Return bytes for `512Mi`, `1G`, `1.5Gi` or a plain number."""
    for suffix, factor in _MEM_SUFFIX.items():
        if text.endswith(suffix):
            return int(float(text[: -len(suffix)]) * factor)
    if text.endswith("m"):
        return int(float(text[:-1]) / 1000)
    return int(float(text))


def parse_resources(raw: Mapping[str, Any] | None) -> Resources:
    """Read a `{cpu, memory}` mapping; a missing key counts as zero."""
    raw = raw or {}
    return Resources(
        parse_cpu(str(raw["cpu"])) if "cpu" in raw else 0,
        parse_memory(str(raw["memory"])) if "memory" in raw else 0,
    )


def pod_requests(spec: Mapping[str, Any]) -> Resources:
    """Return what the scheduler reserves for a pod spec: containers summed, init maxed."""
    total = Resources()
    for container in spec.get("containers", []):
        total += parse_resources(container.get("resources", {}).get("requests"))
    for init in spec.get("initContainers", []):
        asked = parse_resources(init.get("resources", {}).get("requests"))
        total = Resources(max(total.cpu_m, asked.cpu_m), max(total.mem_b, asked.mem_b))
    return total


def node_ready(node: Mapping[str, Any]) -> bool:
    """Say whether the node reports condition Ready=True."""
    conditions = node.get("status", {}).get("conditions", [])
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)


STARTUP_TAINTS = frozenset(
    {
        "node.kubernetes.io/not-ready",
        "node.kubernetes.io/unreachable",
        "node.kubernetes.io/network-unavailable",
        "node.cloudprovider.kubernetes.io/uninitialized",
    }
)
"""Taints Kubernetes puts on a starting node and removes once it is up.

A node can report Ready a few seconds before these are gone.
"""


def node_settled(node: Mapping[str, Any]) -> bool:
    """Say whether the node is Ready and no startup taint is left on it."""
    taints = node.get("spec", {}).get("taints", [])
    return node_ready(node) and not any(t.get("key") in STARTUP_TAINTS for t in taints)


def exclusion_reason(node: Mapping[str, Any]) -> str | None:
    """Say why a node takes none of our pods (not Ready, cordoned, tainted), else None."""
    spec = node.get("spec", {})
    reasons = []
    if not node_ready(node):
        reasons.append("not Ready")
    if spec.get("unschedulable"):
        reasons.append("cordoned")
    blocking = [
        f"{t.get('key')}:{t.get('effect')}"
        for t in spec.get("taints", [])
        if t.get("effect") in ("NoSchedule", "NoExecute")
    ]
    if blocking:
        reasons.append("tainted " + ", ".join(blocking))
    return "; ".join(reasons) or None


def schedulable(node: Mapping[str, Any]) -> bool:
    """A node takes our pods unless it is cordoned or carries a taint they do not tolerate."""
    return exclusion_reason(node) is None


def place(
    pods: Sequence[tuple[str, Resources]], free: Mapping[str, Resources]
) -> tuple[dict[str, str], list[str]]:
    """Place pods first-fit-decreasing. Returns (pod -> node, pods that did not fit)."""
    left = dict(free)
    placement: dict[str, str] = {}
    unplaced: list[str] = []
    for name, need in sorted(pods, key=lambda p: (-p[1].cpu_m, -p[1].mem_b, p[0])):
        for node, room in left.items():
            if need.fits_in(room):
                placement[name] = node
                left[node] = room - need
                break
        else:
            unplaced.append(name)
    return placement, unplaced


def workload_pods(manifests: Sequence[Mapping[str, Any]]) -> list[tuple[str, Resources]]:
    """List every pod the manifests ask for, plus one surge pod per Deployment."""
    pods: list[tuple[str, Resources]] = []
    for doc in manifests:
        if doc.get("kind") != "Deployment":
            continue
        name = str(doc["metadata"]["name"])
        need = pod_requests(doc["spec"]["template"]["spec"])
        replicas = int(doc["spec"].get("replicas", 1))
        pods.extend((f"{name}-{n}", need) for n in range(replicas))
        pods.append((f"{name}-surge", need))
    return pods


def labels(name: str) -> dict[str, str]:
    """Return the labels every driver-made object carries."""
    return {"app.kubernetes.io/name": name, "app.kubernetes.io/part-of": "lockkeeper"}


def secret_manifest(name: str, values: Mapping[str, str]) -> dict[str, Any]:
    """Render a Secret; the caller sends it on stdin so values never reach an argv."""
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": NAMESPACE, "labels": labels(name)},
        "type": "Opaque",
        "stringData": dict(values),
    }


def pull_secret_manifest(name: str, config_json: str) -> dict[str, Any]:
    """Render a docker-registry Secret from a Docker config JSON (`{"auths": {...}}`).

    Raises ValueError, without echoing the content, when the text is not that.
    """
    try:
        config = json.loads(config_json)
    except ValueError:
        raise ValueError("the pull secret file is not JSON with an `auths` object") from None
    if not isinstance(config, dict) or not isinstance(config.get("auths"), dict):
        raise ValueError("the pull secret file is not JSON with an `auths` object")
    manifest = secret_manifest(name, {".dockerconfigjson": config_json.strip()})
    manifest["type"] = "kubernetes.io/dockerconfigjson"
    return manifest


def pull_secret_values(config_json: str) -> list[str]:
    """Return every `auth`, `password` and `identitytoken` string in a Docker config JSON."""
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("auth", "password", "identitytoken", "registrytoken") and isinstance(
                    value, str
                ):
                    found.append(value)
                else:
                    walk(value)

    walk(json.loads(config_json))
    return found


def service_account_manifest(name: str, pull_secret: str) -> dict[str, Any]:
    """Render a ServiceAccount that pulls images with the named Secret."""
    return {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {"name": name, "namespace": NAMESPACE},
        "imagePullSecrets": [{"name": pull_secret}],
    }


def configmap_manifest(name: str, data: Mapping[str, str]) -> dict[str, Any]:
    """Render a ConfigMap."""
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": NAMESPACE, "labels": labels(name)},
        "data": dict(data),
    }


def namespace_manifest() -> dict[str, Any]:
    """Render the Namespace."""
    return {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE}}


def secret_env(var: str, secret: str, key: str) -> dict[str, Any]:
    """Render an env var read from a Secret key."""
    return {"name": var, "valueFrom": {"secretKeyRef": {"name": secret, "key": key}}}


def job_manifest(
    *,
    name: str,
    image: str,
    args: Sequence[str],
    active_deadline_s: int,
    config_map: str,
    requests: Resources,
    limits: Resources,
    env: Sequence[Mapping[str, Any]] = (),
    extra_volumes: Sequence[Mapping[str, Any]] = (),
    extra_mounts: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Render a one-shot Job: one pod, no retries, a hard deadline, the team config mounted."""

    def quantities(res: Resources) -> dict[str, str]:
        return {"cpu": f"{res.cpu_m}m", "memory": f"{res.mem_b // 1024**2}Mi"}

    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": NAMESPACE, "labels": labels(name)},
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": active_deadline_s,
            "ttlSecondsAfterFinished": 86400,
            "template": {
                "metadata": {"labels": labels(name)},
                "spec": {
                    "restartPolicy": "Never",
                    "containers": [
                        {
                            "name": "run",
                            "image": image,
                            "imagePullPolicy": "IfNotPresent",
                            "args": list(args),
                            "env": list(env),
                            "volumeMounts": [
                                {
                                    "name": "config",
                                    "mountPath": "/etc/lockkeeper",
                                    "readOnly": True,
                                },
                                *extra_mounts,
                            ],
                            "resources": {
                                "requests": quantities(requests),
                                "limits": quantities(limits),
                            },
                        }
                    ],
                    "volumes": [
                        {"name": "config", "configMap": {"name": config_map}},
                        *extra_volumes,
                    ],
                },
            },
        },
    }
