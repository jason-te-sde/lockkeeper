"""The cluster experiment driver: deploy, load, kill, roll, audit and collect.

Run as `python -m lockkeeper.cluster.driver <command>`. Every command writes under `--out DIR` and
appends one line per step to `DIR/steps.log`.

Discipline:

- `run` is the only place that starts a process and `wait_until` the only place that sleeps in a
  loop. Every call has a timeout and every wait has a deadline.
- Secret values reach kubectl on stdin only. They never appear in an argv, in `steps.log` or in
  any file under `--out`; every line and file is scrubbed of the secrets this process knows.
- The mock Jira is shared by every run on one deployment, so the `LOAD-<i>` issues are handed out
  from a counter kept in a ConfigMap and are never reused.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import secrets
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from lockkeeper.cluster import k8s
from lockkeeper.cluster.k8s import NAMESPACE, Resources

REPO = Path(__file__).resolve().parents[3]
WORKER_LABEL = "app.kubernetes.io/name=lockkeeper-worker"
HOOK_VARS = (
    "LOCKKEEPER_TEST_HOOKS",
    "LOCKKEEPER_TEST_KILL_P",
    "LOCKKEEPER_TEST_KILL_POINTS",
    "LOCKKEEPER_TEST_KILL_SEED",
)
INFRA = ("postgres", "pgbouncer", "mock-jira")


_MI256_250M = Resources(250, 256 * 1024**2)
_MI256_200M = Resources(200, 256 * 1024**2)
_MI512_1CPU = Resources(1000, 512 * 1024**2)


@dataclass(frozen=True)
class Params:
    """Every experiment parameter in one place. The values marked (†) are set by the rehearsal."""

    kind_context: str = "kind-lockkeeper"
    api_url: str = "http://lockkeeper-api:8700"
    mock_url: str = "http://mock-jira:8710"
    mock_issues: int = 6000  # the mock's LOAD-1..LOAD-n; must match deploy/k8s/base/mock-jira.yaml
    seed: int = 1
    # Workload (†)
    mix: str = "create=0.6,comment=0.2,update=0.2"
    reject: float = 0.1
    approve_delay: str = "0:5"
    task_deadline_s: float = 300.0
    deadline_s: float = 1800.0  # total load deadline for an experiment run
    # Smoke
    smoke_clients: int = 4
    smoke_tasks: int = 20
    smoke_deadline_s: float = 300.0
    # E1: worker kills (†)
    e1_clients: int = 16
    e1_tasks: int = 400
    e1_interval: tuple[float, float] = (15.0, 30.0)
    e1_hook_p: float = 0.2
    e1_hook_points: str = "after_dispatch,after_execute"
    e1_min_interrupted: int = 10
    # E2: rolling deploys (†)
    e2_times: int = 3
    e2_gap_s: float = 30.0
    # E3: time to proposal (†)
    e3_levels: tuple[int, ...] = (1, 4, 16, 64)
    e3_workers: tuple[int, ...] = (3, 1)
    e3_min_tasks: int = 40
    e3_tasks_per_client: int = 4
    e3_deadline_s: float = 900.0
    # Driver mechanics
    kubectl_s: float = 60.0
    rollout_s: float = 300.0
    poll_s: float = 2.0
    job_grace_s: float = 120.0  # wait this long past a Job's own deadline before giving up
    audit_deadline_s: float = 240.0
    load_requests: Resources = _MI256_250M
    load_limits: Resources = _MI512_1CPU
    audit_requests: Resources = _MI256_200M
    audit_limits: Resources = _MI512_1CPU


PARAMS = Params()

_SECRETS: set[str] = set()


class DriverError(Exception):
    """A step failed in a way the driver can name."""


def run(
    cmd: Sequence[str], *, timeout_s: float, check: bool = True, input: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run one external command with a timeout; text in, text out."""
    return subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=check,
        input=input,
    )


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def wait_until(
    check: Callable[[], bool], *, deadline_s: float, what: str, every_s: float = 2.0
) -> None:
    """Poll `check` until it is true; raise `TimeoutError(what)` after `deadline_s` seconds."""
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        if check():
            return
        _pause(max(0.0, min(every_s, end - time.monotonic())))
    if check():
        return
    raise TimeoutError(what)


def register_secret(value: str) -> None:
    """Teach the scrubber a value that must never be written anywhere."""
    if value:
        _SECRETS.add(value)


def scrub(text: str) -> str:
    """Remove every known secret value from `text`."""
    for value in sorted(_SECRETS, key=len, reverse=True):
        text = text.replace(value, "<redacted>")
    return text


@dataclass
class Ctx:
    """Where a step writes, and which cluster it talks to."""

    out: Path
    context: str | None = None
    log_path: Path | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        """Create the artifact directory and default the log path."""
        self.out.mkdir(parents=True, exist_ok=True)
        if self.log_path is None:
            self.log_path = self.out / "steps.log"

    def child(self, name: str) -> Ctx:
        """Return a context that writes artifacts to a subdirectory and logs to the same file."""
        return Ctx(self.out / name, self.context, self.log_path, self.lock)

    def log(self, message: str) -> None:
        """Append one UTC-stamped line to steps.log."""
        assert self.log_path is not None
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        line = scrub(f"{stamp} {message}".replace("\n", " "))
        with self.lock, self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def save(self, name: str, text: str) -> Path:
        """Write a scrubbed text file under the artifact directory."""
        path = self.out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(scrub(text), encoding="utf-8")
        return path

    def save_json(self, name: str, value: object) -> Path:
        """Write a scrubbed JSON file under the artifact directory."""
        return self.save(name, json.dumps(value, indent=2, sort_keys=True) + "\n")

    def append_json(self, name: str, value: object) -> None:
        """Append one scrubbed JSON line under the artifact directory."""
        path = self.out / name
        with self.lock, path.open("a", encoding="utf-8") as handle:
            handle.write(scrub(json.dumps(value, sort_keys=True)) + "\n")


def kube(
    ctx: Ctx,
    args: Sequence[str],
    *,
    timeout_s: float | None = None,
    check: bool = True,
    input: str | None = None,
    namespaced: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run kubectl against the chosen context and namespace, logging the step."""
    cmd = ["kubectl"]
    if ctx.context:
        cmd += ["--context", ctx.context]
    if namespaced:
        cmd += ["--namespace", NAMESPACE]
    cmd += list(args)
    ctx.log("$ " + " ".join(cmd) + (" <stdin>" if input is not None else ""))
    try:
        proc = run(cmd, timeout_s=timeout_s or PARAMS.kubectl_s, check=check, input=input)
    except subprocess.CalledProcessError as exc:
        ctx.log(f"  rc={exc.returncode} {str(exc.stderr or '').strip()[-400:]}")
        raise
    except subprocess.TimeoutExpired:
        ctx.log("  timed out")
        raise
    ctx.log(f"  rc={proc.returncode}")
    return proc


def kube_json(ctx: Ctx, args: Sequence[str], *, namespaced: bool = True) -> Any:
    """Run `kubectl ... -o json` and parse it."""
    return json.loads(kube(ctx, [*args, "-o", "json"], namespaced=namespaced).stdout)


def apply(ctx: Ctx, manifest: Mapping[str, Any] | str) -> None:
    """Apply one object (or a rendered multi-document string) from stdin."""
    text = manifest if isinstance(manifest, str) else json.dumps(manifest)
    kube(ctx, ["apply", "-f", "-"], input=text, timeout_s=120)


def overlay_path(target: str) -> Path:
    """Return the kustomize overlay for a target."""
    return REPO / "deploy" / "k8s" / "overlays" / target


def render(ctx: Ctx, target: str, image: str | None = None) -> str:
    """Render the overlay; with `image`, replace the dev tag in it."""
    text = kube(ctx, ["kustomize", str(overlay_path(target))], namespaced=False).stdout
    return text.replace("lockkeeper:dev", image) if image else text


# fit ---------------------------------------------------------------------------------------


def fit(ctx: Ctx, target: str) -> int:
    """Check that the workload, one surge pod each and the Jobs fit on the cluster."""
    nodes = kube_json(ctx, ["get", "nodes"], namespaced=False)["items"]
    pods = kube_json(ctx, ["get", "pods", "--all-namespaces"], namespaced=False)["items"]
    manifests = [d for d in yaml.safe_load_all(render(ctx, target)) if d]
    wanted = k8s.workload_pods(manifests)
    wanted.append(("job-loadgen", PARAMS.load_requests))
    wanted.append(("job-audit", PARAMS.audit_requests))
    usable = [n for n in nodes if k8s.schedulable(n)]
    names = {n["metadata"]["name"] for n in usable}
    others = Counter[str]()
    used: dict[str, Resources] = {name: Resources() for name in names}
    for pod in pods:
        node = pod.get("spec", {}).get("nodeName")
        phase = pod.get("status", {}).get("phase")
        if node not in names or phase in ("Succeeded", "Failed"):
            continue
        if pod["metadata"].get("namespace") == NAMESPACE:
            continue
        used[node] += k8s.pod_requests(pod["spec"])
        others[node] += 1
    allocatable = {
        n["metadata"]["name"]: k8s.parse_resources(n["status"]["allocatable"]) for n in usable
    }
    free = {name: allocatable[name] - used[name] for name in sorted(allocatable)}
    placement, unplaced = k8s.place(wanted, free)
    needed = sum((need for _, need in wanted), Resources())
    result = {
        "target": target,
        "nodes": {
            name: {
                "allocatable": allocatable[name].as_json(),
                "used_by_other_pods": used[name].as_json(),
                "other_pods": others[name],
            }
            for name in sorted(allocatable)
        },
        "free": {name: res.as_json() for name, res in free.items()},
        "needed": needed.as_json(),
        "pods": {name: need.as_json() for name, need in wanted},
        "placement": placement,
        "unplaced": unplaced,
        "fits": not unplaced and bool(free),
    }
    ctx.save_json("fit.json", result)
    ctx.log(f"fit: fits={result['fits']} unplaced={unplaced}")
    sys.stdout.write(f"fit: {'ok' if result['fits'] else 'does not fit'} ({len(wanted)} pods)\n")
    return 0 if result["fits"] else 1


# deploy ------------------------------------------------------------------------------------


def _secret_exists(ctx: Ctx, name: str) -> bool:
    return kube(ctx, ["get", "secret", name, "-o", "name"], check=False).returncode == 0


def deploy(ctx: Ctx, target: str, image: str, dsn_file: Path | None) -> int:
    """Create the namespace and Secrets, apply the overlay and wait for every rollout."""
    if target == "doks" and dsn_file is None:
        raise DriverError("deploy --target doks needs --dsn-file")
    apply(ctx, k8s.namespace_manifest())
    if _secret_exists(ctx, "lockkeeper-keys"):
        # New keys would not reach running pods and would not open old rows.
        ctx.log("secret lockkeeper-keys exists: kept")
    else:
        keys = {"binding-key": secrets.token_hex(32), "session-secret": secrets.token_hex(32)}
        for value in keys.values():
            register_secret(value)
        apply(ctx, k8s.secret_manifest("lockkeeper-keys", keys))
        ctx.log("secret lockkeeper-keys created")
    if target == "doks" and dsn_file is not None:
        dsn = dsn_file.read_text(encoding="utf-8").strip()
        register_secret(dsn)
        apply(ctx, k8s.secret_manifest("lockkeeper-db", {"dsn": dsn}))
        ctx.log("secret lockkeeper-db created from the DSN file")
    apply(ctx, render(ctx, target, image))
    names = [d["metadata"]["name"] for d in kube_json(ctx, ["get", "deployments"])["items"]]
    names.sort(key=lambda n: (INFRA.index(n) if n in INFRA else len(INFRA), n))
    for name in names:
        rollout_status(ctx, name)
    ctx.log(f"deploy: {len(names)} deployments ready")
    return 0


def rollout_status(ctx: Ctx, deployment: str) -> int:
    """Wait for a Deployment's rollout; returns kubectl's exit code."""
    proc = kube(
        ctx,
        ["rollout", "status", f"deploy/{deployment}", f"--timeout={int(PARAMS.rollout_s)}s"],
        timeout_s=PARAMS.rollout_s + 30,
        check=False,
    )
    if proc.returncode != 0:
        raise DriverError(f"rollout of {deployment} did not finish: {proc.stderr.strip()[-300:]}")
    return proc.returncode


# jobs --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Deployed:
    """What the running worker Deployment tells the Jobs to reuse."""

    image: str
    config_map: str


def deployed(ctx: Ctx) -> Deployed:
    """Read the image and config ConfigMap name from the worker Deployment."""
    spec = kube_json(ctx, ["get", "deploy", "lockkeeper-worker"])["spec"]["template"]["spec"]
    image = next(c["image"] for c in spec["containers"] if c["name"] == "worker")
    config = next(v["configMap"]["name"] for v in spec["volumes"] if v["name"] == "config")
    return Deployed(image, config)


def job_state(ctx: Ctx, name: str) -> str:
    """Return `complete`, `failed`, `running` or `missing` for a Job."""
    proc = kube(ctx, ["get", "job", name, "-o", "json"], check=False)
    if proc.returncode != 0:
        return "missing"
    status = json.loads(proc.stdout).get("status", {})
    for cond in status.get("conditions", []):
        if cond.get("status") == "True" and cond.get("type") in ("Complete", "Failed"):
            return str(cond["type"]).lower()
    if status.get("failed"):
        return "failed"
    return "complete" if status.get("succeeded") else "running"


def start_job(ctx: Ctx, job: Mapping[str, Any]) -> None:
    """Delete a finished Job of the same name, then create the new one."""
    name = job["metadata"]["name"]
    kube(ctx, ["delete", "job", name, "--ignore-not-found", "--wait=true"], timeout_s=120)
    apply(ctx, job)


def wait_for_job(ctx: Ctx, name: str, deadline_s: float) -> str:
    """Wait for a Job to end; returns its state, or `timeout`."""
    try:
        wait_until(
            lambda: job_state(ctx, name) in ("complete", "failed"),
            deadline_s=deadline_s,
            what=f"job {name} did not end",
            every_s=PARAMS.poll_s,
        )
    except TimeoutError:
        ctx.log(f"job {name}: still running after {deadline_s:.0f}s")
        return "timeout"
    return job_state(ctx, name)


def job_logs(ctx: Ctx, name: str) -> str:
    """Return a Job's pod log."""
    return kube(ctx, ["logs", f"job/{name}"], timeout_s=120, check=False).stdout


def check_run_name(run_name: str) -> None:
    """A run name is lowercase letters and digits, as loadgen needs."""
    if not re.fullmatch(r"[a-z][a-z0-9]*", run_name):
        raise DriverError(f"run name {run_name!r} must be lowercase letters and digits")


# load --------------------------------------------------------------------------------------


def parse_pair(text: str) -> tuple[float, float]:
    """Parse `A:B` into two ordered floats."""
    low, _, high = text.partition(":")
    pair = (float(low), float(high))
    if not 0 <= pair[0] <= pair[1]:
        raise DriverError(f"{text!r} is not MIN:MAX with 0 <= MIN <= MAX")
    return pair


def load(
    ctx: Ctx,
    *,
    run_name: str,
    clients: int,
    tasks: int,
    first_index: int,
    reject: float = PARAMS.reject,
    approve_delay: str = PARAMS.approve_delay,
    mix: str = PARAMS.mix,
    deadline_s: float = PARAMS.deadline_s,
    after_create: Callable[[], None] | None = None,
) -> int:
    """Run the loadgen Job and save its records, summary and the audit's expectations."""
    check_run_name(run_name)
    parse_pair(approve_delay)
    if clients < 1 or tasks < 1 or first_index < 1:
        raise DriverError("clients, tasks and first-index must be at least 1")
    where = deployed(ctx)
    name = f"loadgen-{run_name}"
    args = [
        "loadgen",
        "--api",
        PARAMS.api_url,
        "--run",
        run_name,
        "--clients",
        str(clients),
        "--tasks",
        str(tasks),
        "--first-index",
        str(first_index),
        "--mix",
        mix,
        "--reject",
        str(reject),
        "--approve-delay",
        approve_delay,
        "--seed",
        str(PARAMS.seed),
        "--task-deadline",
        str(PARAMS.task_deadline_s),
        "--total-deadline",
        str(deadline_s),
        "--users-from",
        "/etc/lockkeeper/lockkeeper.toml",
    ]
    job = k8s.job_manifest(
        name=name,
        image=where.image,
        args=args,
        active_deadline_s=int(deadline_s + 60),
        config_map=where.config_map,
        requests=PARAMS.load_requests,
        limits=PARAMS.load_limits,
    )
    start_job(ctx, job)
    ctx.log(f"load {run_name}: job created (first index {first_index}, {tasks} tasks)")
    if after_create is not None:
        after_create()
    state = wait_for_job(ctx, name, deadline_s + PARAMS.job_grace_s)
    return save_load(ctx, name, run_name, tasks, state)


def save_load(ctx: Ctx, job: str, run_name: str, requested: int, state: str) -> int:
    """Parse the Job's log into records, summary, errors and expectations."""
    text = job_logs(ctx, job)
    records: list[dict[str, Any]] = []
    summary: dict[str, Any] | None = None
    for line in text.splitlines():
        if line.startswith("RECORD "):
            records.append(json.loads(line[len("RECORD ") :]))
        elif line.startswith("SUMMARY "):
            summary = json.loads(line[len("SUMMARY ") :])
    ctx.save("records.jsonl", "".join(json.dumps(r, sort_keys=True) + "\n" for r in records))
    # Errored records stay: they are exactly the tasks a kill or a rollout may have lost.
    expect = [
        {k: r[k] for k in ("task_id", "tag", "kind", "key", "decision")}
        for r in records
        if r.get("task_id")
    ]
    ctx.save("expect.jsonl", "".join(json.dumps(e, sort_keys=True) + "\n" for e in expect))
    ctx.save_json("client_errors.json", dict(Counter(r["error"] for r in records if r["error"])))
    if summary is None:
        ctx.log(f"load {run_name}: no SUMMARY line (job {state})")
        return 1
    ctx.save_json("summary.json", summary)
    ctx.log(
        f"load {run_name}: job {state}, requested={summary.get('requested')} "
        f"tasks={summary.get('tasks')} errors={summary.get('errors')}"
    )
    if state != "complete":
        return 1
    if int(summary.get("tasks", 0)) < int(summary.get("requested", requested)):
        ctx.log(f"load {run_name}: cut off before every task started; not evidence")
        return 1
    return 0


# audit -------------------------------------------------------------------------------------


def audit(ctx: Ctx, run_name: str) -> int:
    """Run the cluster-audit Job over this run's expectations; returns the audit's exit code."""
    check_run_name(run_name)
    expect = ctx.out / "expect.jsonl"
    if not expect.exists() or not expect.read_text(encoding="utf-8").strip():
        ctx.log(f"audit {run_name}: no expectations to audit")
        return 2
    where = deployed(ctx)
    config = f"expect-{run_name}"
    apply(ctx, k8s.configmap_manifest(config, {"expect.jsonl": expect.read_text("utf-8")}))
    name = f"audit-{run_name}"
    job = k8s.job_manifest(
        name=name,
        image=where.image,
        args=[
            "cluster-audit",
            "--config",
            "/etc/lockkeeper/lockkeeper.toml",
            "--mock-url",
            PARAMS.mock_url,
            "--expect",
            "/expect/expect.jsonl",
            "--out",
            "/tmp/audit.json",
        ],
        active_deadline_s=int(PARAMS.audit_deadline_s),
        config_map=where.config_map,
        requests=PARAMS.audit_requests,
        limits=PARAMS.audit_limits,
        env=[
            k8s.secret_env("LOCKKEEPER_DSN", "lockkeeper-db", "dsn"),
            k8s.secret_env("LOCKKEEPER_BINDING_KEY", "lockkeeper-keys", "binding-key"),
        ],
        extra_volumes=[
            {"name": "expect", "configMap": {"name": config}},
            {"name": "tmp", "emptyDir": {}},
        ],
        extra_mounts=[
            {"name": "expect", "mountPath": "/expect", "readOnly": True},
            {"name": "tmp", "mountPath": "/tmp"},
        ],
    )
    start_job(ctx, job)
    state = wait_for_job(ctx, name, PARAMS.audit_deadline_s + PARAMS.job_grace_s)
    text = job_logs(ctx, name)
    ctx.save("audit.log", text)
    try:
        result = json.loads(text)
        passed = bool(result["pass"])
    except (ValueError, KeyError, TypeError):
        code = _exit_code(ctx, name)
        ctx.log(f"audit {run_name}: no result (job {state}, exit {code})")
        return code if code else 2
    ctx.save("audit.json", text)
    ctx.log(f"audit {run_name}: pass={passed}")
    return 0 if passed else 1


def _exit_code(ctx: Ctx, job: str) -> int:
    proc = kube(ctx, ["get", "pods", "-l", f"job-name={job}", "-o", "json"], check=False)
    try:
        for pod in json.loads(proc.stdout).get("items", []):
            for status in pod.get("status", {}).get("containerStatuses", []):
                return int(status["state"]["terminated"]["exitCode"])
    except (ValueError, KeyError, TypeError):
        pass
    return 2


# chaos and rollouts ------------------------------------------------------------------------


def worker_pods(ctx: Ctx) -> list[dict[str, Any]]:
    """Return the worker pods that are Ready and not already being deleted."""
    items = kube_json(ctx, ["get", "pods", "-l", WORKER_LABEL])["items"]
    ready = []
    for pod in items:
        if pod["metadata"].get("deletionTimestamp"):
            continue
        conds = pod.get("status", {}).get("conditions", [])
        if any(c["type"] == "Ready" and c["status"] == "True" for c in conds):
            ready.append(pod)
    return ready


def kill(ctx: Ctx, mode: str, pod: str) -> int:
    """Kill one pod the way `mode` says; returns kubectl's exit code."""
    if mode == "sigkill":
        cmd = ["exec", pod, "-c", "worker", "--", "sh", "-c", "kill -9 -1"]
    elif mode == "force-delete":
        cmd = ["delete", "pod", pod, "--grace-period=0", "--force"]
    else:
        raise DriverError(f"unknown kill mode {mode!r}")
    return kube(ctx, cmd, check=False).returncode


def _due_or_done(due: float, job_done: Callable[[], bool]) -> Callable[[], bool]:
    return lambda: time.monotonic() >= due or job_done()


def chaos(
    ctx: Ctx,
    *,
    modes: Sequence[str],
    interval: tuple[float, float],
    job_done: Callable[[], bool],
    seed: int,
    max_s: float,
) -> int:
    """Kill a random Ready worker every `interval` seconds until the Job ends. Returns the count."""
    rng = random.Random(seed)
    end = time.monotonic() + max_s
    count = 0
    while time.monotonic() < end and not job_done():
        due = time.monotonic() + rng.uniform(*interval)
        try:
            wait_until(
                _due_or_done(due, job_done),
                deadline_s=max(0.0, end - time.monotonic()),
                what="chaos interval",
                every_s=min(PARAMS.poll_s, max(interval[0], 0.01)),
            )
        except TimeoutError:
            break
        if job_done():
            break
        pods = worker_pods(ctx)
        if not pods:
            ctx.log("chaos: no Ready worker to kill this round")
            continue
        pod = rng.choice(pods)
        mode = modes[count % len(modes)]
        name = pod["metadata"]["name"]
        rc = kill(ctx, mode, name)
        ctx.append_json(
            "kills.jsonl",
            {
                "t": time.time(),
                "mode": mode,
                "pod": name,
                "node": pod["spec"].get("nodeName"),
                "rc": rc,
            },
        )
        count += 1
    ctx.log(f"chaos: {count} kills")
    return count


def rollouts(
    ctx: Ctx, *, deployment: str, times: int, gap_s: float, job_done: Callable[[], bool]
) -> int:
    """Restart a Deployment `times` times, `gap_s` apart, while the Job runs. Returns the count."""
    done = 0
    for n in range(times):
        if job_done():
            break
        t_start = time.time()
        kube(ctx, ["rollout", "restart", f"deploy/{deployment}"], check=False)
        proc = kube(
            ctx,
            ["rollout", "status", f"deploy/{deployment}", f"--timeout={int(PARAMS.rollout_s)}s"],
            timeout_s=PARAMS.rollout_s + 30,
            check=False,
        )
        ctx.append_json(
            "rollouts.jsonl",
            {
                "t_start": t_start,
                "t_done": time.time(),
                "deployment": deployment,
                "rc": proc.returncode,
            },
        )
        done += 1
        if n + 1 < times:
            try:
                wait_until(
                    lambda: job_done(),
                    deadline_s=gap_s,
                    what="rollout gap",
                    every_s=PARAMS.poll_s,
                )
            except TimeoutError:
                continue
    ctx.log(f"rollouts: {done} of {deployment}")
    return done


# hooks, scale, collect ---------------------------------------------------------------------


def set_hooks(ctx: Ctx, p: float, points: str) -> None:
    """Turn the in-process kill hook on for every worker and wait for the rollout."""
    kube(
        ctx,
        [
            "set",
            "env",
            "deploy/lockkeeper-worker",
            "LOCKKEEPER_TEST_HOOKS=1",
            f"LOCKKEEPER_TEST_KILL_P={p}",
            f"LOCKKEEPER_TEST_KILL_POINTS={points}",
        ],
    )
    rollout_status(ctx, "lockkeeper-worker")


def clear_hooks(ctx: Ctx) -> None:
    """Remove the kill hook and wait for the rollout."""
    kube(ctx, ["set", "env", "deploy/lockkeeper-worker", *[f"{v}-" for v in HOOK_VARS]])
    rollout_status(ctx, "lockkeeper-worker")


def scale(ctx: Ctx, workers: int) -> None:
    """Set the worker replicas and wait for the rollout."""
    kube(ctx, ["scale", "deploy/lockkeeper-worker", f"--replicas={workers}"])
    rollout_status(ctx, "lockkeeper-worker")


def collect(ctx: Ctx) -> None:
    """Save nodes, pods, events and the count of `test kill at` lines in worker logs."""
    sub = ctx.child("collect")
    sub.save("nodes.json", kube(ctx, ["get", "nodes", "-o", "json"], namespaced=False).stdout)
    sub.save("pods.txt", kube(ctx, ["get", "pods", "-o", "wide"]).stdout)
    pods_json = kube(ctx, ["get", "pods", "-o", "json"]).stdout
    sub.save("pods.json", pods_json)
    sub.save("events.txt", kube(ctx, ["get", "events", "--sort-by=.lastTimestamp"]).stdout)
    restarts: dict[str, dict[str, int]] = {}
    kill_lines: dict[str, dict[str, int | None]] = {}
    for pod in json.loads(pods_json).get("items", []):
        name = pod["metadata"]["name"]
        statuses = pod.get("status", {}).get("containerStatuses", [])
        restarts[name] = {s["name"]: int(s.get("restartCount", 0)) for s in statuses}
        if pod["metadata"].get("labels", {}).get("app.kubernetes.io/name") != "lockkeeper-worker":
            continue
        counts: dict[str, int | None] = {}
        for key, extra in (("current", []), ("previous", ["--previous"])):
            proc = kube(ctx, ["logs", name, "-c", "worker", *extra], timeout_s=120, check=False)
            counts[key] = proc.stdout.count("test kill at") if proc.returncode == 0 else None
        kill_lines[name] = counts
    sub.save_json("restarts.json", restarts)
    sub.save_json("kill_lines.json", kill_lines)
    ctx.log(f"collect: {len(restarts)} pods")


# task indices ------------------------------------------------------------------------------


def read_counter(ctx: Ctx) -> int:
    """Return the next unused `LOAD-<i>` index (1 when the ConfigMap does not exist yet)."""
    proc = kube(ctx, ["get", "configmap", "driver-state", "-o", "json"], check=False)
    if proc.returncode != 0:
        if "NotFound" not in proc.stderr and "not found" not in proc.stderr:
            raise DriverError(f"cannot read driver-state: {proc.stderr.strip()[-300:]}")
        return 1
    return int(json.loads(proc.stdout).get("data", {}).get("next-index", "1"))


def write_counter(ctx: Ctx, value: int) -> None:
    """Store the next unused index."""
    apply(ctx, k8s.configmap_manifest("driver-state", {"next-index": str(value)}))


# experiments -------------------------------------------------------------------------------


@dataclass
class Outcome:
    """What one phase did: the worst exit code of its steps."""

    code: int = 0
    notes: list[str] = field(default_factory=list)

    def fold(self, code: int, note: str) -> None:
        """Keep the worst code and say why."""
        if code:
            self.code = max(self.code, code)
            self.notes.append(note)


Side = Callable[[Ctx, Callable[[], bool]], None]


def phase(
    ctx: Ctx,
    run_name: str,
    *,
    clients: int,
    tasks: int,
    deadline_s: float,
    reject: float = PARAMS.reject,
    approve_delay: str = PARAMS.approve_delay,
    side: Side | None = None,
) -> Outcome:
    """Load, audit and collect one run; `side` (chaos, rollouts) runs while the Job runs."""
    check_run_name(run_name)
    pctx = ctx.child(run_name)
    outcome = Outcome()
    first = read_counter(ctx)
    if first + tasks - 1 > PARAMS.mock_issues:
        raise DriverError(
            f"{run_name}: indices {first}..{first + tasks - 1} would pass the mock's "
            f"{PARAMS.mock_issues} issues"
        )
    stop = threading.Event()
    job = f"loadgen-{run_name}"
    errors: list[BaseException] = []
    threads: list[threading.Thread] = []

    def job_done() -> bool:
        return stop.is_set() or job_state(pctx, job) in ("complete", "failed")

    def body() -> None:
        assert side is not None
        try:
            side(pctx, job_done)
        except BaseException as exc:
            errors.append(exc)
            pctx.log(f"side task failed: {exc!r}")

    def after_create() -> None:
        # Advance before waiting: a run that dies half way must not hand its indices out again.
        write_counter(ctx, first + tasks)
        if side is not None:
            thread = threading.Thread(target=body, name=f"side-{run_name}", daemon=True)
            thread.start()
            threads.append(thread)

    try:
        outcome.fold(
            load(
                pctx,
                run_name=run_name,
                clients=clients,
                tasks=tasks,
                first_index=first,
                reject=reject,
                approve_delay=approve_delay,
                deadline_s=deadline_s,
                after_create=after_create,
            ),
            f"{run_name}: load step failed",
        )
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=PARAMS.rollout_s + 60)
            if thread.is_alive():
                outcome.fold(1, f"{run_name}: side task did not stop")
    if errors:
        outcome.fold(1, f"{run_name}: side task failed")
    try:
        outcome.fold(audit(pctx, run_name), f"{run_name}: audit did not pass")
    finally:
        try:
            collect(pctx)
        except (subprocess.SubprocessError, OSError, ValueError, DriverError) as exc:
            outcome.fold(1, f"{run_name}: collect failed")
            ctx.log(f"collect failed: {exc!r}")
    pctx.save_json("phase.json", {"run": run_name, "code": outcome.code, "notes": outcome.notes})
    return outcome


def _chaos_side(modes: Sequence[str]) -> Side:
    def side(ctx: Ctx, job_done: Callable[[], bool]) -> None:
        chaos(
            ctx,
            modes=modes,
            interval=PARAMS.e1_interval,
            job_done=job_done,
            seed=PARAMS.seed,
            max_s=PARAMS.deadline_s + PARAMS.job_grace_s,
        )

    return side


def _rollout_side(ctx: Ctx, job_done: Callable[[], bool]) -> None:
    for deployment in ("lockkeeper-worker", "lockkeeper-api"):
        rollouts(
            ctx,
            deployment=deployment,
            times=PARAMS.e2_times,
            gap_s=PARAMS.e2_gap_s,
            job_done=job_done,
        )


def _interrupted(ctx: Ctx, run_name: str) -> int | None:
    try:
        crash = json.loads((ctx.out / run_name / "audit.json").read_text("utf-8"))["crash"]
        return int(crash["interrupted_dispatches"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def experiment(ctx: Ctx, name: str, *, target: str, image: str, dsn_file: Path | None) -> int:
    """Deploy, run the named experiment with the frozen parameters and audit it."""
    p = PARAMS
    deploy(ctx, target, image, dsn_file)
    outcomes: list[Outcome] = []
    if name == "smoke":
        outcomes.append(
            phase(
                ctx,
                "smoke",
                clients=p.smoke_clients,
                tasks=p.smoke_tasks,
                deadline_s=p.smoke_deadline_s,
            )
        )
    elif name == "e1":
        for mode in ("sigkill", "force-delete"):
            run_name = f"e1{mode.replace('-', '')}"
            outcomes.append(
                phase(
                    ctx,
                    run_name,
                    clients=p.e1_clients,
                    tasks=p.e1_tasks,
                    deadline_s=p.deadline_s,
                    side=_chaos_side([mode]),
                )
            )
            _need_evidence(ctx, run_name, outcomes[-1])
        set_hooks(ctx, p.e1_hook_p, p.e1_hook_points)
        try:
            outcomes.append(
                phase(
                    ctx,
                    "e1hook",
                    clients=p.e1_clients,
                    tasks=p.e1_tasks,
                    deadline_s=p.deadline_s,
                )
            )
            _need_evidence(ctx, "e1hook", outcomes[-1])
        finally:
            clear_hooks(ctx)
    elif name == "e2":
        outcomes.append(
            phase(
                ctx,
                "e2",
                clients=p.e1_clients,
                tasks=p.e1_tasks,
                deadline_s=p.deadline_s,
                side=_rollout_side,
            )
        )
    elif name == "e3":
        for workers in p.e3_workers:
            scale(ctx, workers)
            for n in p.e3_levels:
                outcomes.append(
                    phase(
                        ctx,
                        f"e3w{workers}n{n}",
                        clients=n,
                        tasks=max(p.e3_tasks_per_client * n, p.e3_min_tasks),
                        deadline_s=p.e3_deadline_s,
                        reject=0.0,
                        approve_delay="0:0",
                    )
                )
    else:
        raise DriverError(f"unknown experiment {name!r}")
    code = max(o.code for o in outcomes)
    ctx.log(f"experiment {name}: exit {code}")
    return code


def _need_evidence(ctx: Ctx, run_name: str, outcome: Outcome) -> None:
    """A kill phase with too few interrupted dispatches proves nothing: fail it."""
    seen = _interrupted(ctx, run_name)
    if seen is not None and seen < PARAMS.e1_min_interrupted:
        outcome.fold(1, f"{run_name}: {seen} interrupted dispatches is not evidence")
        ctx.log(f"{run_name}: only {seen} interrupted dispatches; rerun with a higher kill rate")


# command line ------------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m lockkeeper.cluster.driver")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--out", type=Path, required=True, help="directory for artifacts")
    common.add_argument("--context", default=None, help="kubectl context (kind: kind-lockkeeper)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, **kw: Any) -> argparse.ArgumentParser:
        return sub.add_parser(name, parents=[common], **kw)

    p = add("fit")
    p.add_argument("--target", choices=("kind", "doks"), required=True)
    p = add("deploy")
    p.add_argument("--target", choices=("kind", "doks"), required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--dsn-file", type=Path, default=None)
    p = add("load")
    p.add_argument("--run", required=True)
    p.add_argument("--clients", type=int, required=True)
    p.add_argument("--tasks", type=int, required=True)
    p.add_argument("--first-index", type=int, required=True)
    p.add_argument("--reject", type=float, default=PARAMS.reject)
    p.add_argument("--approve-delay", default=PARAMS.approve_delay)
    p.add_argument("--mix", default=PARAMS.mix)
    p.add_argument("--deadline", type=float, default=PARAMS.deadline_s)
    p = add("audit")
    p.add_argument("--run", required=True)
    p = add("chaos")
    p.add_argument("--modes", default="sigkill,force-delete")
    p.add_argument("--interval", default="15:30")
    p.add_argument("--until-job", required=True)
    p.add_argument("--seed", type=int, default=PARAMS.seed)
    p.add_argument("--max-s", type=float, default=PARAMS.deadline_s + PARAMS.job_grace_s)
    p = add("rollout")
    p.add_argument("--deployment", required=True)
    p.add_argument("--times", type=int, required=True)
    p.add_argument("--gap", type=float, required=True)
    p.add_argument("--until-job", required=True)
    p = add("set-hooks")
    p.add_argument("--p", type=float, required=True)
    p.add_argument("--points", required=True)
    add("clear-hooks")
    p = add("scale")
    p.add_argument("--workers", type=int, required=True)
    add("collect")
    p = add("experiment")
    p.add_argument("name", choices=("smoke", "e1", "e2", "e3"))
    p.add_argument("--target", choices=("kind", "doks"), required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--dsn-file", type=Path, default=None)
    return parser


def _dispatch(ctx: Ctx, ns: argparse.Namespace) -> int:
    command = ns.command
    if command == "fit":
        return fit(ctx, ns.target)
    if command == "deploy":
        return deploy(ctx, ns.target, ns.image, ns.dsn_file)
    if command == "load":
        return load(
            ctx,
            run_name=ns.run,
            clients=ns.clients,
            tasks=ns.tasks,
            first_index=ns.first_index,
            reject=ns.reject,
            approve_delay=ns.approve_delay,
            mix=ns.mix,
            deadline_s=ns.deadline,
        )
    if command == "audit":
        return audit(ctx, ns.run)
    if command == "chaos":
        modes = [m for m in ns.modes.split(",") if m]
        count = chaos(
            ctx,
            modes=modes,
            interval=parse_pair(ns.interval),
            job_done=lambda: job_state(ctx, ns.until_job) in ("complete", "failed"),
            seed=ns.seed,
            max_s=ns.max_s,
        )
        return 0 if count else 1
    if command == "rollout":
        done = rollouts(
            ctx,
            deployment=ns.deployment,
            times=ns.times,
            gap_s=ns.gap,
            job_done=lambda: job_state(ctx, ns.until_job) in ("complete", "failed"),
        )
        return 0 if done else 1
    if command == "set-hooks":
        set_hooks(ctx, ns.p, ns.points)
    elif command == "clear-hooks":
        clear_hooks(ctx)
    elif command == "scale":
        scale(ctx, ns.workers)
    elif command == "collect":
        collect(ctx)
    elif command == "experiment":
        return experiment(ctx, ns.name, target=ns.target, image=ns.image, dsn_file=ns.dsn_file)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run one driver command. Returns the exit code (the audit's for `audit` and smoke)."""
    ns = _parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    target = getattr(ns, "target", None)
    context = ns.context or (PARAMS.kind_context if target == "kind" else None)
    ctx = Ctx(ns.out, context)
    ctx.log(f"driver {ns.command} start")
    try:
        code = _dispatch(ctx, ns)
    except (
        DriverError,
        subprocess.SubprocessError,
        TimeoutError,
        OSError,
        ValueError,
        KeyError,
    ) as exc:
        ctx.log(f"driver {ns.command} failed: {exc!r}")
        sys.stderr.write(scrub(f"driver: {ns.command} failed: {exc}\n"))
        return 2
    ctx.log(f"driver {ns.command} exit {code}")
    return code


if __name__ == "__main__":
    sys.exit(main())
