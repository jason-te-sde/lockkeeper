"""Sample CPU use on every node and pod while an experiment runs.

Run beside the driver:

    python -m lockkeeper.cluster.cpusample --out DIR [--context C] [--interval 30]
        [--max-s 14400] [--until-pid PID]

Each round appends JSON lines to `DIR/cpu_samples.jsonl`, all with the round's UTC time `t`:

- `node`: the node's cumulative CPU time in nanoseconds (`usage_ns`) and its allocatable CPU
  in millicores, from the kubelet summary API (`/api/v1/nodes/NODE/proxy/stats/summary`);
- `pod`: each pod's cumulative CPU time on that node, from the same read, system pods included;
- `cgroup`: the counters in `/sys/fs/cgroup/cpu.stat` of each running pod in the lockkeeper
  namespace, read with `kubectl exec`, which show CPU throttling;
- `error`: a read that failed, with the exception's type name only.

The counters are cumulative, so CPU use over a window is the difference between two rounds; a
counter that goes down belongs to a restarted container. Sampling stops at `--max-s` or when
the process `--until-pid` has exited, whichever comes first.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lockkeeper.cluster import driver

SAMPLES = "cpu_samples.jsonl"
CPU_STAT_KEYS = ("usage_usec", "nr_periods", "nr_throttled", "throttled_usec")
READ_TIMEOUT_S = 15.0


def parse_summary(doc: Mapping[str, Any]) -> tuple[int | None, list[dict[str, Any]]]:
    """Return the node's cumulative CPU nanoseconds and each pod's, from a kubelet summary."""
    node = doc.get("node", {}).get("cpu", {}).get("usageCoreNanoSeconds")
    pods = []
    for pod in doc.get("pods", []):
        used = (pod.get("cpu") or {}).get("usageCoreNanoSeconds")
        if used is None:
            continue
        ref = pod.get("podRef", {})
        pods.append({"namespace": ref.get("namespace"), "pod": ref.get("name"), "usage_ns": used})
    return (int(node) if node is not None else None), pods


def parse_cpu_stat(text: str) -> dict[str, int]:
    """Keep the usage and throttling counters of a cgroup v2 `cpu.stat` file."""
    found: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in CPU_STAT_KEYS:
            found[parts[0]] = int(parts[1])
    return found


def millicores(quantity: str) -> int:
    """Parse a Kubernetes CPU quantity such as `3890m` or `4` into millicores."""
    if quantity.endswith("m"):
        return int(quantity[:-1])
    return round(float(quantity) * 1000)


def _error(t: str, what: str, exc: BaseException) -> dict[str, Any]:
    return {"t": t, "kind": "error", "what": what, "error": type(exc).__name__}


def sample_round(ctx: driver.Ctx, t: str) -> list[dict[str, Any]]:
    """Read every node's and pod's CPU once; a failed read becomes an `error` row."""
    rows: list[dict[str, Any]] = []
    try:
        nodes = driver.kube_json(ctx, ["get", "nodes"], namespaced=False)["items"]
    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
        return [_error(t, "nodes", exc)]
    for node in nodes:
        name = node["metadata"]["name"]
        path = f"/api/v1/nodes/{name}/proxy/stats/summary"
        try:
            text = driver.kube(
                ctx, ["get", "--raw", path], namespaced=False, timeout_s=READ_TIMEOUT_S
            ).stdout
            used, pods = parse_summary(json.loads(text))
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            rows.append(_error(t, f"summary {name}", exc))
            continue
        if used is not None:
            allocatable = millicores(node["status"]["allocatable"]["cpu"])
            rows.append(
                {
                    "t": t,
                    "kind": "node",
                    "node": name,
                    "usage_ns": used,
                    "allocatable_m": allocatable,
                }
            )
        rows.extend({"t": t, "kind": "pod", "node": name, **pod} for pod in pods)
    try:
        pods_doc = driver.kube_json(ctx, ["get", "pods"])
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        rows.append(_error(t, "pods", exc))
        return rows
    for pod in pods_doc["items"]:
        if pod["status"].get("phase") != "Running":
            continue
        name = pod["metadata"]["name"]
        try:
            text = driver.kube(
                ctx,
                ["exec", name, "--", "cat", "/sys/fs/cgroup/cpu.stat"],
                timeout_s=READ_TIMEOUT_S,
            ).stdout
        except (subprocess.SubprocessError, OSError) as exc:
            rows.append(_error(t, f"cpu.stat {name}", exc))
            continue
        rows.append({"t": t, "kind": "cgroup", "pod": name, **parse_cpu_stat(text)})
    return rows


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def sample(ctx: driver.Ctx, *, interval_s: float, max_s: float, until_pid: int | None) -> int:
    """Sample every `interval_s` until `max_s` passes or `until_pid` exits; return the rounds."""
    start = time.monotonic()
    rounds = 0
    while time.monotonic() - start < max_s:
        if until_pid is not None and not _alive(until_pid):
            break
        began = time.monotonic()
        t = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        for row in sample_round(ctx, t):
            ctx.append_json(SAMPLES, row)
        rounds += 1
        time.sleep(max(0.0, interval_s - (time.monotonic() - began)))
    return rounds


def main(argv: Sequence[str] | None = None) -> int:
    """Run the sampler from the command line."""
    parser = argparse.ArgumentParser(prog="python -m lockkeeper.cluster.cpusample")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--context", default=None)
    parser.add_argument("--interval", type=float, default=30.0)
    parser.add_argument("--max-s", type=float, default=4 * 3600.0)
    parser.add_argument("--until-pid", type=int, default=None)
    ns = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    ctx = driver.Ctx(ns.out, ns.context)
    rounds = sample(ctx, interval_s=ns.interval, max_s=ns.max_s, until_pid=ns.until_pid)
    ctx.log(f"cpusample: {rounds} rounds")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
