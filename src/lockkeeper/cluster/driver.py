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
from urllib.parse import quote, unquote, urlsplit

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
    "LOCKKEEPER_TEST_KILL_MAX",
    "LOCKKEEPER_TEST_KILL_STATE",
)
HOOK_STATE_PATH = "/var/lib/lockkeeper-test/kills"
INFRA = ("postgres", "pgbouncer", "mock-jira")
MAX_ROUNDS = 100_000  # a hard cap on chaos rounds; the clock ends a run long before it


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
    e1_clients: int = 32
    e1_tasks: int = 600
    e1_interval: tuple[float, float] = (15.0, 30.0)
    # Each in-place crash raises the pod's CrashLoopBackOff step, so crashes per pod are bounded.
    e1_kills_per_pod: int = 4
    e1_hook_p: float = 0.02
    e1_hook_max_per_pod: int = 4
    e1_hook_points: str = "after_dispatch,after_execute"
    e1_min_interrupted: int = 10
    # The two external kill phases aim at a worker with a write in flight, and slow the mock's
    # writes so that a dispatch stays open long enough to be found and hit. The longest delay
    # stays 1 s below the write client's read timeout (WRITE_READ_TIMEOUT_S, 4 s) and far below
    # the kernel's 20 s dispatch budget.
    e1_aim_every_s: float = 0.5
    e1_aim_wait_s: float = 10.0
    e1_write_delay_ms: tuple[int, int] = (1000, 3000)
    # The mock's write delay in deploy/k8s/base/mock-jira.yaml; a phase restores this value.
    mock_write_delay_ms: tuple[int, int] = (300, 1500)
    # E2: rolling deploys (†)
    e2_times: int = 3
    e2_tasks: int = 1200  # long enough for six rollouts; the rehearsal tunes it
    # 1200 tasks at the 0.48 tasks/s measured on DigitalOcean take about 2500 s, more than the
    # shared load deadline allows.
    e2_deadline_s: float = 3600.0
    # The gap is measured from the END of the previous rollout (restart plus status), not from
    # its start, so a slow rollout never shortens the pause before the next one.
    e2_gap_s: float = 30.0
    # E3: time to proposal (†)
    e3_levels: tuple[int, ...] = (1, 4, 16, 64)
    e3_workers: tuple[int, ...] = (3, 1)
    e3_min_tasks: int = 40
    e3_tasks_per_client: int = 4
    e3_deadline_s: float = 900.0
    # Driver mechanics
    nodes_ready_s: float = 180.0  # (†) kind's --wait covers the control plane only
    kubectl_s: float = 60.0
    rollout_s: float = 300.0
    poll_s: float = 2.0
    verify_s: float = 30.0  # how long a kill has to show in cluster state
    verify_every_s: float = 1.0
    job_grace_s: float = 120.0  # wait this long past a Job's own deadline before giving up
    # The audit reads every task in the store, so it slows as runs add tasks: on DigitalOcean,
    # with about 4750 tasks stored, it took 295 s.
    audit_deadline_s: float = 900.0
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


TARGETS = ("kind", "doks", "doks-cpu")
"""Overlays the driver deploys. Every `doks*` target runs against a managed database."""


def is_doks(target: str) -> bool:
    """Whether the target is a DigitalOcean overlay, which needs the managed database's DSN."""
    return target.startswith("doks")


def overlay_path(target: str) -> Path:
    """Return the kustomize overlay for a target."""
    return REPO / "deploy" / "k8s" / "overlays" / target


def render(ctx: Ctx, target: str, image: str | None = None) -> str:
    """Render the overlay; with `image`, replace the dev tag in it."""
    text = kube(ctx, ["kustomize", str(overlay_path(target))], namespaced=False).stdout
    return text.replace("lockkeeper:dev", image) if image else text


# fit ---------------------------------------------------------------------------------------


def _ready_nodes(ctx: Ctx) -> list[dict[str, Any]]:
    """Return the nodes once all are settled; after `nodes_ready_s` return them as they are.

    Settled means Ready with no startup taint left (`k8s.node_settled`).
    """
    latest: list[dict[str, Any]] = []

    def all_ready() -> bool:
        nonlocal latest
        latest = kube_json(ctx, ["get", "nodes"], namespaced=False)["items"]
        return all(k8s.node_settled(n) for n in latest)

    try:
        wait_until(
            all_ready,
            deadline_s=PARAMS.nodes_ready_s,
            what="nodes did not become Ready",
            every_s=PARAMS.poll_s,
        )
    except TimeoutError:
        waiting = [n["metadata"]["name"] for n in latest if not k8s.node_settled(n)]
        ctx.log(
            f"fit: nodes not Ready or still starting after {PARAMS.nodes_ready_s:.0f}s: {waiting}"
        )
    return latest


def fit(ctx: Ctx, target: str) -> int:
    """Check that the workload, one surge pod each and the Jobs fit on the cluster."""
    nodes = _ready_nodes(ctx)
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
        "excluded": {
            n["metadata"]["name"]: reason
            for n in nodes
            if (reason := k8s.exclusion_reason(n)) is not None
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


def split_dsn(dsn: str) -> tuple[dict[str, str], str]:
    """Split a managed-database DSN into the PgBouncer upstream values and the DSN to use.

    The returned DSN points at the in-cluster pooler. Errors name what is missing, never a value.
    """
    parts = urlsplit(dsn)
    try:
        port = parts.port
    except ValueError:
        raise DriverError("the DSN file has an invalid port") from None
    dbname = unquote(parts.path.removeprefix("/"))
    present = {
        "scheme postgresql": parts.scheme in ("postgresql", "postgres"),
        "host": bool(parts.hostname),
        "user": bool(parts.username),
        "password": bool(parts.password),
        "database name": bool(dbname),
    }
    missing = [what for what, ok in present.items() if not ok]
    if missing:
        raise DriverError("the DSN file is missing: " + ", ".join(missing))
    assert parts.hostname
    assert parts.username
    assert parts.password
    user, password = unquote(parts.username), unquote(parts.password)
    upstream = {
        "host": parts.hostname,
        "port": str(port or 5432),
        "user": user,
        "password": password,
        "dbname": dbname,
    }
    pooled = (
        f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}"
        f"@pgbouncer:5432/{quote(dbname, safe='')}"
    )
    return upstream, pooled


def deploy(
    ctx: Ctx,
    target: str,
    image: str,
    dsn_file: Path | None,
    pull_secret_file: Path | None = None,
) -> int:
    """Create the namespace and Secrets, apply the overlay and wait for every rollout."""
    if is_doks(target) and dsn_file is None:
        raise DriverError(f"deploy --target {target} needs --dsn-file")
    upstream: dict[str, str] | None = None
    pooled = ""
    if is_doks(target) and dsn_file is not None:
        dsn = dsn_file.read_text(encoding="utf-8").strip()
        register_secret(dsn)
        upstream, pooled = split_dsn(dsn)
        register_secret(upstream["password"])
        register_secret(quote(upstream["password"], safe=""))
        register_secret(pooled)
    pull: dict[str, Any] | None = None
    if is_doks(target) and pull_secret_file is not None:
        text = pull_secret_file.read_text(encoding="utf-8")
        register_secret(text)
        register_secret(text.strip())
        try:
            pull = k8s.pull_secret_manifest("lockkeeper-pull", text)
        except ValueError as exc:
            raise DriverError(str(exc)) from None
        for value in k8s.pull_secret_values(text):
            register_secret(value)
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
    if upstream is not None:
        apply(ctx, k8s.secret_manifest("lockkeeper-upstream", upstream))
        apply(ctx, k8s.secret_manifest("lockkeeper-db", {"dsn": pooled}))
        ctx.log("secrets lockkeeper-upstream and lockkeeper-db created from the DSN file")
    if pull is not None:
        apply(ctx, pull)
        apply(ctx, k8s.service_account_manifest("default", "lockkeeper-pull"))
        ctx.log("secret lockkeeper-pull created; ServiceAccount default pulls with it")
    docs = [d for d in yaml.safe_load_all(render(ctx, target, image)) if d]
    # Stage 1: everything but the application, so Postgres and PgBouncer are up before the API
    # and the workers start; a pod that starts early crashes and enters the experiment already
    # in CrashLoopBackOff.
    stage2 = [d for d in docs if _is_application(d)]
    stage1 = [d for d in docs if not _is_application(d)]
    infra = sorted(
        (d["metadata"]["name"] for d in stage1 if d.get("kind") == "Deployment"),
        key=lambda n: (INFRA.index(n), n),
    )
    if stage1:
        apply(ctx, yaml.safe_dump_all(stage1))
    for name in infra:
        rollout_status(ctx, name)
    names = [d["metadata"]["name"] for d in stage2]
    if stage2:
        apply(ctx, yaml.safe_dump_all(stage2))
        for name in names:
            rollout_status(ctx, name)
    ctx.log(f"deploy: {len(infra) + len(names)} deployments ready")
    return 0


def _is_application(doc: Mapping[str, Any]) -> bool:
    """A Deployment that is not one of the infrastructure the application depends on."""
    return doc.get("kind") == "Deployment" and doc["metadata"]["name"] not in INFRA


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


def job_finished(ctx: Ctx, name: str) -> bool:
    """Say whether a Job has completed or failed."""
    return job_state(ctx, name) in ("complete", "failed")


def wait_for_job(
    ctx: Ctx, name: str, deadline_s: float, on_poll: Callable[[], None] | None = None
) -> str:
    """Wait for a Job to end; returns its state, or `timeout`. `on_poll` runs on every poll."""

    def ended() -> bool:
        done = job_finished(ctx, name)
        if on_poll is not None:
            on_poll()
        return done

    try:
        wait_until(
            ended,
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
    on_poll: Callable[[], None] | None = None,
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
    state = wait_for_job(ctx, name, deadline_s + PARAMS.job_grace_s, on_poll)
    return save_load(ctx, name, run_name, tasks, state)


def save_load(ctx: Ctx, job: str, run_name: str, requested: int, state: str) -> int:
    """Parse the Job's log into records, summary, errors and expectations."""
    text = job_logs(ctx, job)
    records: list[dict[str, Any]] = []
    summary: dict[str, Any] | None = None
    bad = 0
    for line in text.splitlines():
        try:
            if line.startswith("RECORD "):
                record = json.loads(line[len("RECORD ") :])
                for key in ("task_id", "tag", "kind", "key", "decision", "error"):
                    record[key]
                records.append(record)
            elif line.startswith("SUMMARY "):
                summary = json.loads(line[len("SUMMARY ") :])
        except (ValueError, KeyError, TypeError):
            bad += 1
            ctx.log(f"load {run_name}: skipped a malformed log line")
    ctx.save("records.jsonl", "".join(json.dumps(r, sort_keys=True) + "\n" for r in records))
    # Errored records stay: they are exactly the tasks a kill or a rollout may have lost.
    expect = [
        {k: r[k] for k in ("task_id", "tag", "kind", "key", "decision")}
        for r in records
        if r.get("task_id")
    ]
    ctx.save("expect.jsonl", "".join(json.dumps(e, sort_keys=True) + "\n" for e in expect))
    errors: dict[str, int] = dict(Counter(r["error"] for r in records if r["error"]))
    if bad:
        errors["bad_records"] = bad
    ctx.save_json("client_errors.json", errors)
    if summary is None:
        ctx.log(f"load {run_name}: no SUMMARY line (job {state})")
        return 1
    ctx.save_json("summary.json", summary)
    ctx.log(
        f"load {run_name}: job {state}, requested={summary.get('requested')} "
        f"tasks={summary.get('tasks')} errors={summary.get('errors')}"
    )
    if bad:
        return 1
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


def observe_pods(ctx: Ctx, tracker: RestartTracker) -> None:
    """Feed the tracker the current pods; a failed read is logged and skipped."""
    try:
        proc = kube(ctx, ["get", "pods", "-o", "json"], check=False)
        if proc.returncode == 0:
            tracker.observe(json.loads(proc.stdout).get("items", []))
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as exc:
        ctx.log(f"restart observation skipped: {exc!r}")


def worker_pods(ctx: Ctx, tracker: RestartTracker | None = None) -> list[dict[str, Any]]:
    """Return the worker pods that are Ready and not already being deleted."""
    items = kube_json(ctx, ["get", "pods", "-l", WORKER_LABEL])["items"]
    if tracker is not None:
        tracker.observe(items)
    ready = []
    for pod in items:
        if pod["metadata"].get("deletionTimestamp"):
            continue
        conds = pod.get("status", {}).get("conditions", [])
        if any(c["type"] == "Ready" and c["status"] == "True" for c in conds):
            ready.append(pod)
    return ready


def worker_restarts(pod: Mapping[str, Any]) -> int:
    """Return the restart count of a pod's worker container."""
    status = _worker_status(pod)
    return int(status.get("restartCount", 0)) if status else 0


def _worker_status(pod: Mapping[str, Any]) -> Mapping[str, Any] | None:
    for status in pod.get("status", {}).get("containerStatuses", []):
        if status.get("name") == "worker":
            found: Mapping[str, Any] = status
            return found
    return None


def _is_running(pod: Mapping[str, Any]) -> bool:
    status = _worker_status(pod)
    return bool(status and status.get("state", {}).get("running") is not None)


def running_container_id(pod: Mapping[str, Any]) -> str | None:
    """Return the ID of the worker container that is running now, if one is."""
    status = _worker_status(pod)
    running = (status or {}).get("state", {}).get("running")
    if status is None or running is None:
        return None
    found = running.get("containerID") or status.get("containerID")
    return str(found) if found else None


def terminated_record(pod: Mapping[str, Any], container_id: str) -> Mapping[str, Any] | None:
    """Return the pod's terminated record of the worker container `container_id`, if it has one."""
    status = _worker_status(pod) or {}
    for where in ("state", "lastState"):
        done = status.get(where, {}).get("terminated")
        if done and done.get("containerID") == container_id:
            record: Mapping[str, Any] = done
            return record
    return None


MOCK_DEPLOYMENT = "deploy/mock-jira"
MOCK_CONTAINER = "mock-jira"
_MOCK_CALL = (
    "import sys, urllib.request as u;"
    "r = u.Request(sys.argv[1], data=sys.argv[2].encode() if len(sys.argv) > 2 else None,"
    " method='PUT' if len(sys.argv) > 2 else 'GET',"
    " headers={'Content-Type': 'application/json'});"
    "print(u.urlopen(r, timeout=10).read().decode())"
)


def mock_admin(ctx: Ctx, route: str, body: Mapping[str, Any] | None = None) -> Any:
    """GET (or, with `body`, PUT) a `/_mock/` route from inside the mock pod; return the JSON.

    The mock has no public route, so the call runs a short `python -c` in the mock container
    against its own port. kubectl's timeout bounds it.
    """
    port = urlsplit(PARAMS.mock_url).port or 80
    cmd = [
        "exec",
        MOCK_DEPLOYMENT,
        "-c",
        MOCK_CONTAINER,
        "--",
        "python",
        "-c",
        _MOCK_CALL,
        f"http://127.0.0.1:{port}/_mock/{route}",
    ]
    if body is not None:
        cmd.append(json.dumps(body))
    return json.loads(kube(ctx, cmd, timeout_s=PARAMS.kubectl_s).stdout)


def mock_inflight(ctx: Ctx) -> dict[str, int]:
    """Return how many writes each client host has inside the mock's write delay now."""
    writes = mock_admin(ctx, "inflight")["writes"]
    return {str(host): int(count) for host, count in writes.items()}


def mock_write_delay(ctx: Ctx, new: tuple[int, int] | None = None) -> tuple[int, int]:
    """Read the mock's write delay in ms, or set it to `new`; return the value now in force."""
    body = None if new is None else {"min_ms": new[0], "max_ms": new[1]}
    got = mock_admin(ctx, "write-delay", body)
    return int(got["min_ms"]), int(got["max_ms"])


def _aim(
    ctx: Ctx,
    eligible: Sequence[Mapping[str, Any]],
    rng: random.Random,
    *,
    job_done: Callable[[], bool],
    end: float,
) -> tuple[Mapping[str, Any], int] | None:
    """Pick the eligible pod with the most writes in flight; fall back to a random one.

    Polls the mock every `e1_aim_every_s` for up to `e1_aim_wait_s`, but never past `end` (a
    monotonic time) and never once the load is done. Ties go to the seeded rng. Returns the pod
    and the number of writes it had in flight when it was chosen (0 on the fallback), or None
    when the load ended or the time ran out while waiting: the round then makes no kill.
    """
    by_ip = {str(p.get("status", {}).get("podIP")): p for p in eligible}
    hits: list[tuple[Mapping[str, Any], int]] = []

    def found() -> bool:
        if job_done():
            return True
        try:
            counts = mock_inflight(ctx)
        except (subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
            ctx.log(f"chaos: could not read the mock's writes in flight: {exc!r}")
            return False
        hits[:] = [(by_ip[ip], n) for ip, n in sorted(counts.items()) if ip in by_ip and n > 0]
        return bool(hits)

    try:
        wait_until(
            found,
            deadline_s=min(PARAMS.e1_aim_wait_s, max(0.0, end - time.monotonic())),
            what="a write in flight",
            every_s=PARAMS.e1_aim_every_s,
        )
    except TimeoutError:
        if job_done() or time.monotonic() >= end:
            return None
        ctx.log("chaos: no eligible worker had a write in flight; killing a random one")
        return rng.choice(list(eligible)), 0
    if job_done():
        return None
    top = max(n for _pod, n in hits)
    return rng.choice([hit for hit in hits if hit[1] == top])


def _fresh_pod(ctx: Ctx, name: str, mode: str) -> Mapping[str, Any] | None:
    """Read the aimed pod again, because the aim wait takes seconds; None says why to skip it.

    The pod must still exist and be Ready, and for a SIGKILL have a running container.
    """
    proc = kube(ctx, ["get", "pod", name, "-o", "json"], check=False)
    if proc.returncode != 0:
        ctx.log(f"chaos: {name} is gone after the aim; skipped this round")
        return None
    pod: Mapping[str, Any] = json.loads(proc.stdout)
    conds = pod.get("status", {}).get("conditions", [])
    if pod["metadata"].get("deletionTimestamp") or not any(
        c["type"] == "Ready" and c["status"] == "True" for c in conds
    ):
        ctx.log(f"chaos: {name} is not Ready after the aim; skipped this round")
        return None
    if mode == "sigkill" and running_container_id(pod) is None:
        ctx.log(f"chaos: {name} has no running container after the aim; skipped this round")
        return None
    return pod


def kill(ctx: Ctx, mode: str, pod: str) -> int:
    """Kill one pod the way `mode` says; returns kubectl's exit code (not trusted as proof)."""
    if mode == "sigkill":
        cmd = ["exec", pod, "-c", "worker", "--", "sh", "-c", "kill -9 -1"]
    elif mode == "force-delete":
        cmd = ["delete", "pod", pod, "--grace-period=0", "--force"]
    else:
        raise DriverError(f"unknown kill mode {mode!r}")
    return kube(ctx, cmd, check=False).returncode


def verify_kill(
    ctx: Ctx, mode: str, name: str, uid: str, container_id: str | None
) -> tuple[bool, int | None]:
    """Say whether cluster state shows the kill, and the exit code of the killed container.

    A SIGKILL shows when the same pod records the container that was running as terminated, or
    runs a different container. The restart count is no proof: in CrashLoopBackOff the kubelet
    raises it only when it starts the new container, after the back-off delay. A force-delete
    shows when the pod is gone or has a new uid.
    """
    exit_code: int | None = None
    if mode == "sigkill" and container_id is None:
        ctx.log(f"verify: {name} had no running container id; the kill cannot be verified")
        return False, None

    def shown() -> bool:
        nonlocal exit_code
        proc = kube(ctx, ["get", "pod", name, "-o", "json"], check=False)
        if proc.returncode != 0:
            gone = "NotFound" in proc.stderr or "not found" in proc.stderr
            return mode == "force-delete" and gone
        pod = json.loads(proc.stdout)
        if mode == "force-delete":
            return str(pod["metadata"]["uid"]) != uid
        if str(pod["metadata"]["uid"]) != uid:
            return False
        assert container_id is not None
        done = terminated_record(pod, container_id)
        if done is not None:
            code = done.get("exitCode")
            exit_code = int(code) if code is not None else None
            return True
        now = running_container_id(pod)
        return now is not None and now != container_id

    try:
        wait_until(
            shown,
            deadline_s=PARAMS.verify_s,
            what=f"kill of {name} not visible",
            every_s=PARAMS.verify_every_s,
        )
    except TimeoutError:
        return False, None
    return True, exit_code


@dataclass
class ChaosStats:
    """How many kills were made and how many the cluster state confirms."""

    kills: int = 0
    verified: int = 0
    aimed: int = 0  # kills aimed at a pod that had a write in flight when it was chosen

    @property
    def unverified(self) -> int:
        """Kills the cluster state does not confirm."""
        return self.kills - self.verified

    def failures(self) -> list[str]:
        """Return why this run does not count as evidence, if it does not."""
        notes = []
        if self.verified == 0:
            notes.append(f"chaos: no verified kills (made {self.kills})")
        if self.unverified:
            notes.append(f"chaos: {self.unverified} unverified kills of {self.kills}")
        return notes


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
    tracker: RestartTracker | None = None,
    aim: bool = False,
) -> ChaosStats:
    """Kill a Ready worker every `interval` seconds until the Job ends, and verify each.

    The target is random among the eligible pods (Ready, a running container for a SIGKILL,
    under the per-pod cap). With `aim`, the round first waits for an eligible pod that has a
    write in flight in the mock and kills one of those; if none shows up in time it kills a
    random eligible pod. Each kills.jsonl line records `in_flight`: the writes in flight on the
    target when the pod was chosen, not at the kill (the aim poll and the kill are two kubectl
    exec hops apart), 0 on the fallback. The pod is read again before the kill, and the kill and
    its verification use that read. Whether a kill interrupted a write shows only in the audit's
    interrupted dispatches.
    """
    rng = random.Random(seed)
    end = time.monotonic() + max_s
    stats = ChaosStats()
    per_pod = Counter[str]()
    for _ in range(MAX_ROUNDS):
        if time.monotonic() >= end or job_done():
            break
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
        pods = worker_pods(ctx, tracker)
        if not pods:
            ctx.log("chaos: no Ready worker to kill this round")
            continue
        # Every in-place kill raises the pod's CrashLoopBackOff step, so a pod is killed at most
        # `e1_kills_per_pod` times in a phase.
        mode = modes[stats.kills % len(modes)]
        # A container that is waiting out a back-off cannot be SIGKILLed: skip it.
        live = [p for p in pods if mode != "sigkill" or _is_running(p)]
        if not live:
            ctx.log("chaos: no worker has a running container to SIGKILL this round")
            continue
        eligible = [p for p in live if per_pod[p["metadata"]["name"]] < PARAMS.e1_kills_per_pod]
        if not eligible:
            ctx.log(f"chaos: every Ready worker is at the kill cap of {PARAMS.e1_kills_per_pod}")
            continue
        if aim:
            aimed_at = _aim(ctx, eligible, rng, job_done=job_done, end=end)
            if aimed_at is None:
                continue
            picked, in_flight = aimed_at
            fresh = _fresh_pod(ctx, picked["metadata"]["name"], mode)
            if fresh is None:
                continue
            pod = fresh
        else:
            pod, in_flight = rng.choice(eligible), 0
        name = pod["metadata"]["name"]
        container_id = running_container_id(pod)
        rc = kill(ctx, mode, name)
        per_pod[name] += 1
        verified, exit_code = verify_kill(
            ctx, mode, name, str(pod["metadata"].get("uid")), container_id
        )
        ctx.append_json(
            "kills.jsonl",
            {
                "t": time.time(),
                "mode": mode,
                "pod": name,
                "node": pod["spec"].get("nodeName"),
                "rc": rc,
                "verified": verified,
                "exit_code": exit_code,
                "in_flight": in_flight,
            },
        )
        stats.kills += 1
        stats.verified += verified
        stats.aimed += in_flight > 0
    ctx.log(
        f"chaos: {stats.kills} kills, {stats.verified} verified, "
        f"{stats.aimed} aimed at a pod with a write in flight"
    )
    return stats


@dataclass
class RolloutStats:
    """Rollouts finished, and how many of their kubectl calls returned nonzero."""

    done: int = 0
    bad: int = 0


def _gap(job_done: Callable[[], bool], gap_s: float) -> None:
    """Wait `gap_s` seconds, or until the Job ends."""
    try:
        wait_until(job_done, deadline_s=gap_s, what="rollout gap", every_s=PARAMS.poll_s)
    except TimeoutError:
        return


def rollouts(
    ctx: Ctx, *, deployment: str, times: int, gap_s: float, job_done: Callable[[], bool]
) -> RolloutStats:
    """Restart a Deployment `times` times, `gap_s` after each rollout ends, while the Job runs."""
    stats = RolloutStats()
    for n in range(times):
        if job_done():
            break
        t_start = time.time()
        restart = kube(ctx, ["rollout", "restart", f"deploy/{deployment}"], check=False)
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
                "restart_rc": restart.returncode,
                "rc": proc.returncode,
            },
        )
        stats.done += 1
        stats.bad += bool(restart.returncode) + bool(proc.returncode)
        if n + 1 < times:
            _gap(job_done, gap_s)
    ctx.log(f"rollouts: {stats.done} of {deployment}, {stats.bad} failed calls")
    return stats


# hooks, scale, collect ---------------------------------------------------------------------


def set_hooks(ctx: Ctx, p: float, points: str, max_per_pod: int) -> None:
    """Turn the in-process kill hook on for every worker and wait for the rollout.

    Each worker pod crashes at most `max_per_pod` times; the count lives in the pod's emptyDir.
    """
    kube(
        ctx,
        [
            "set",
            "env",
            "deploy/lockkeeper-worker",
            "LOCKKEEPER_TEST_HOOKS=1",
            f"LOCKKEEPER_TEST_KILL_P={p}",
            f"LOCKKEEPER_TEST_KILL_POINTS={points}",
            f"LOCKKEEPER_TEST_KILL_MAX={max_per_pod}",
            f"LOCKKEEPER_TEST_KILL_STATE={HOOK_STATE_PATH}",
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


class RestartTracker:
    """Remember each container's restart count: raw at last sight, and relative to a baseline."""

    def __init__(self) -> None:
        """Start with nothing seen and no baseline."""
        self._lock = threading.Lock()
        self._seen: dict[str, dict[str, int]] = {}
        self._before: dict[str, dict[str, int]] = {}

    def observe(self, items: Sequence[Mapping[str, Any]]) -> None:
        """Record the counts of these pods; a pod that stops appearing keeps its last values."""
        with self._lock:
            for pod in items:
                statuses = pod.get("status", {}).get("containerStatuses", [])
                self._seen[pod["metadata"]["name"]] = {
                    s["name"]: int(s.get("restartCount", 0)) for s in statuses
                }

    def start(self) -> None:
        """Freeze what has been seen so far as the baseline."""
        with self._lock:
            self._before = {pod: dict(counts) for pod, counts in self._seen.items()}

    def report(self) -> dict[str, Any]:
        """Return raw counts, the delta per container and the total delta."""
        with self._lock:
            raw = {pod: dict(counts) for pod, counts in self._seen.items()}
            delta = {
                pod: {c: n - self._before.get(pod, {}).get(c, 0) for c, n in counts.items()}
                for pod, counts in raw.items()
            }
        total = sum(n for counts in delta.values() for n in counts.values())
        return {"raw": raw, "delta": delta, "total_delta": total}


def collect(ctx: Ctx, tracker: RestartTracker | None = None) -> None:
    """Save nodes, pods, events, restart deltas and `test kill at` counts from worker logs."""
    sub = ctx.child("collect")
    tracker = tracker or RestartTracker()
    sub.save("nodes.json", kube(ctx, ["get", "nodes", "-o", "json"], namespaced=False).stdout)
    sub.save("pods.txt", kube(ctx, ["get", "pods", "-o", "wide"]).stdout)
    pods_json = kube(ctx, ["get", "pods", "-o", "json"]).stdout
    sub.save("pods.json", pods_json)
    sub.save("events.txt", kube(ctx, ["get", "events", "--sort-by=.lastTimestamp"]).stdout)
    items = json.loads(pods_json).get("items", [])
    tracker.observe(items)
    kill_lines: dict[str, dict[str, int | None]] = {}
    for pod in items:
        name = pod["metadata"]["name"]
        if pod["metadata"].get("labels", {}).get("app.kubernetes.io/name") != "lockkeeper-worker":
            continue
        counts: dict[str, int | None] = {}
        for key, extra in (("current", []), ("previous", ["--previous"])):
            proc = kube(ctx, ["logs", name, "-c", "worker", *extra], timeout_s=120, check=False)
            counts[key] = proc.stdout.count("test kill at") if proc.returncode == 0 else None
        kill_lines[name] = counts
    report = tracker.report()
    sub.save_json("restarts.json", report)
    sub.save_json("kill_lines.json", kill_lines)
    ctx.log(f"collect: {len(report['raw'])} pods, restart delta {report['total_delta']}")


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
    """What one phase did: the worst exit code of its steps, and the step that raised."""

    code: int = 0
    notes: list[str] = field(default_factory=list)
    failed_step: str | None = None
    error: str | None = None
    facts: dict[str, Any] = field(default_factory=dict)

    def fold(self, code: int, note: str) -> None:
        """Keep the worst code and say why."""
        if code:
            self.code = max(self.code, code)
            self.notes.append(note)

    def raised(self, step: str, exc: BaseException) -> None:
        """Record the first step that raised; later ones are only added to the notes."""
        if self.failed_step is None:
            self.failed_step = step
            self.error = repr(exc)
        self.fold(1, f"step {step} raised {exc!r}")


@dataclass
class SideResult:
    """What a concurrent task (chaos, rollouts) found: reasons to fail, and facts to keep."""

    failures: list[str] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)


Side = Callable[[Ctx, Callable[[], bool], RestartTracker], SideResult]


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
    evidence: bool = False,
    write_delay: tuple[int, int] | None = None,
) -> Outcome:
    """Load, audit and collect one run; `side` (chaos, rollouts) runs while the Job runs.

    With `write_delay`, the mock's write delay is set to it before the load and restored to
    `PARAMS.mock_write_delay_ms` (the manifest default) when the load and the side task have
    ended, even when the phase fails. A different value found at the start is logged: a driver
    killed mid-phase leaves its aimed delay behind.

    A step that raises is recorded and the phase is marked failed, but the audit (when the load
    Job was created) and the collect always run. With `evidence`, too few interrupted dispatches
    in the audit fail the phase, in outcome.json as well as in the return value.
    """
    check_run_name(run_name)
    pctx = ctx.child(run_name)
    outcome = Outcome()
    tracker = RestartTracker()
    stop = threading.Event()
    job = f"loadgen-{run_name}"
    results: list[SideResult] = []
    errors: list[BaseException] = []
    threads: list[threading.Thread] = []
    created = False
    step = "baseline"
    delay_set = False

    def job_done() -> bool:
        return stop.is_set() or job_finished(pctx, job)

    def body() -> None:
        assert side is not None
        try:
            results.append(side(pctx, job_done, tracker))
        except Exception as exc:
            errors.append(exc)
            pctx.log(f"side task failed: {exc!r}")

    first = 0

    def after_create() -> None:
        nonlocal created
        created = True
        # Advance before waiting: a run that dies half way must not hand its indices out again.
        write_counter(ctx, first + tasks)
        if side is not None:
            thread = threading.Thread(target=body, name=f"side-{run_name}", daemon=True)
            thread.start()
            threads.append(thread)

    try:
        observe_pods(pctx, tracker)
        tracker.start()
        if write_delay is not None:
            step = "write-delay"
            found = mock_write_delay(pctx)
            if found != PARAMS.mock_write_delay_ms:
                pctx.log(
                    f"warning: the mock's write delay was {found} at the start, not the "
                    f"manifest default {PARAMS.mock_write_delay_ms}; it is restored to the default"
                )
            delay_set = True
            mock_write_delay(pctx, write_delay)
        step = "counter"
        first = read_counter(ctx)
        if first + tasks - 1 > PARAMS.mock_issues:
            raise DriverError(
                f"{run_name}: indices {first}..{first + tasks - 1} would pass the mock's "
                f"{PARAMS.mock_issues} issues"
            )
        step = "load"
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
                on_poll=lambda: observe_pods(pctx, tracker),
            ),
            f"{run_name}: load step failed",
        )
    except Exception as exc:
        pctx.log(f"phase {run_name}: step {step} failed: {exc!r}")
        outcome.raised(step, exc)
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=PARAMS.rollout_s + 60)
            if thread.is_alive():
                outcome.fold(1, f"{run_name}: side task did not stop")
        if delay_set:
            try:
                mock_write_delay(pctx, PARAMS.mock_write_delay_ms)
            except Exception as exc:
                pctx.log(f"phase {run_name}: restoring the write delay failed: {exc!r}")
                outcome.raised("write-delay-restore", exc)
    for side_error in errors:
        outcome.raised("side", side_error)
    for result in results:
        outcome.facts.update(result.facts)
        for note in result.failures:
            outcome.fold(1, f"{run_name}: {note}")
    if created:
        try:
            outcome.fold(audit(pctx, run_name), f"{run_name}: audit did not pass")
        except Exception as exc:
            pctx.log(f"phase {run_name}: step audit failed: {exc!r}")
            outcome.raised("audit", exc)
    else:
        outcome.fold(1, f"{run_name}: no load Job was created, so nothing was audited")
    try:
        collect(pctx, tracker)
    except Exception as exc:
        pctx.log(f"phase {run_name}: step collect failed: {exc!r}")
        outcome.raised("collect", exc)
    outcome.facts.update(_awaiting_facts(pctx))
    if evidence:
        _need_evidence(ctx, run_name, outcome)
    pctx.save_json(
        "outcome.json",
        {
            "run": run_name,
            "code": outcome.code,
            "notes": outcome.notes,
            "failed_step": outcome.failed_step,
            "error": outcome.error,
            "facts": outcome.facts,
        },
    )
    return outcome


def _chaos_side(modes: Sequence[str], *, aim: bool = False) -> Side:
    def side(ctx: Ctx, job_done: Callable[[], bool], tracker: RestartTracker) -> SideResult:
        stats = chaos(
            ctx,
            modes=modes,
            interval=PARAMS.e1_interval,
            job_done=job_done,
            seed=PARAMS.seed,
            max_s=PARAMS.deadline_s + PARAMS.job_grace_s,
            tracker=tracker,
            aim=aim,
        )
        facts = {
            "kills": stats.kills,
            "verified_kills": stats.verified,
            "kills_aimed": stats.aimed,
        }
        return SideResult(stats.failures(), facts)

    return side


def _rollout_side(ctx: Ctx, job_done: Callable[[], bool], tracker: RestartTracker) -> SideResult:
    del tracker
    result = SideResult()
    for number, deployment in enumerate(("lockkeeper-worker", "lockkeeper-api")):
        stats = rollouts(
            ctx,
            deployment=deployment,
            times=PARAMS.e2_times,
            gap_s=PARAMS.e2_gap_s,
            job_done=job_done,
        )
        result.facts[f"{deployment}_rollouts"] = stats.done
        if stats.done < PARAMS.e2_times:
            result.failures.append(
                f"rollouts: {stats.done} of {PARAMS.e2_times} {deployment} rollouts completed"
            )
        if stats.bad:
            result.failures.append(f"rollouts: {stats.bad} failed kubectl calls on {deployment}")
        if number == 0:
            _gap(job_done, PARAMS.e2_gap_s)
    return result


def awaiting_at_kills(
    kills: Sequence[Mapping[str, Any]], records: Sequence[Mapping[str, Any]]
) -> dict[str, int]:
    """Count the tasks awaiting approval at each verified kill.

    A task counts as awaiting from the moment its client saw the proposal until it posted a
    decision, or for good if it never did. The client sees the proposal after the server
    records it and decides after its think time, so this is a lower bound. Kill times come from
    the driver's clock and record times from the load generator's (see Known limits).
    """
    windows = [
        (float(r["t_proposal"]), r.get("t_decided"))
        for r in records
        if r.get("t_proposal") is not None
    ]
    with_any = pairs = 0
    for kill in kills:
        if not kill.get("verified"):
            continue
        t = float(kill["t"])
        n = sum(1 for start, end in windows if start <= t and (end is None or t < float(end)))
        pairs += n
        with_any += n > 0
    return {"kills_during_approval": with_any, "awaiting_at_kills": pairs}


def _awaiting_facts(ctx: Ctx) -> dict[str, int]:
    """`awaiting_at_kills` over the phase's saved kills and records; empty without kills."""
    try:
        kills = [json.loads(x) for x in (ctx.out / "kills.jsonl").read_text("utf-8").splitlines()]
        lines = (ctx.out / "records.jsonl").read_text("utf-8").splitlines()
        return awaiting_at_kills(kills, [json.loads(x) for x in lines])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if not isinstance(exc, FileNotFoundError):
            ctx.log(f"awaiting-at-kill count failed: {type(exc).__name__}")
        return {}


def _interrupted(ctx: Ctx, run_name: str) -> int | None:
    try:
        crash = json.loads((ctx.out / run_name / "audit.json").read_text("utf-8"))["crash"]
        return int(crash["interrupted_dispatches"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _need_evidence(ctx: Ctx, run_name: str, outcome: Outcome) -> None:
    """A kill phase with too few interrupted dispatches proves nothing: fail it."""
    seen = _interrupted(ctx, run_name)
    if seen is not None and seen < PARAMS.e1_min_interrupted:
        outcome.fold(1, f"{run_name}: {seen} interrupted dispatches is not evidence")
        ctx.log(f"{run_name}: only {seen} interrupted dispatches; rerun with a higher kill rate")


def worker_replicas(ctx: Ctx) -> int:
    """Return the worker Deployment's current replica count."""
    return int(kube_json(ctx, ["get", "deploy", "lockkeeper-worker"])["spec"]["replicas"])


@dataclass
class Plan:
    """The phases an experiment intends to run, and how each ended."""

    ctx: Ctx
    name: str
    order: list[str]
    status: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    code: int = 0

    def record(self, run_name: str, outcome: Outcome) -> None:
        """Note a finished phase."""
        self.status[run_name] = "ok" if outcome.code == 0 else "failed"
        self.code = max(self.code, outcome.code)

    def broke(self, what: str, exc: BaseException) -> None:
        """Note a failed cleanup or setup step; the experiment exits nonzero."""
        self.ctx.log(f"experiment {self.name}: {what} failed: {exc!r}")
        self.errors.append(f"{what}: {exc!r}")
        self.code = max(self.code, 1)

    def finish(self) -> None:
        """Mark every phase that never ran and write experiment.json."""
        for run_name in self.order:
            self.status.setdefault(run_name, "not_run")
        self.ctx.save_json(
            "experiment.json",
            {
                "experiment": self.name,
                "phases": {n: self.status[n] for n in self.order},
                "errors": self.errors,
                "exit": self.code,
            },
        )


def _phase_names(name: str) -> list[str]:
    p = PARAMS
    if name == "smoke":
        return ["smoke"]
    if name == "e1":
        return ["e1sigkill", "e1forcedelete", "e1hook"]
    if name == "e2":
        return ["e2"]
    if name == "e3":
        return [f"e3w{w}n{n}" for w in p.e3_workers for n in p.e3_levels]
    raise DriverError(f"unknown experiment {name!r}")


def experiment(
    ctx: Ctx,
    name: str,
    *,
    target: str,
    image: str,
    dsn_file: Path | None,
    pull_secret_file: Path | None = None,
) -> int:
    """Deploy, run the named experiment with the frozen parameters and audit it.

    A phase that fails does not stop the next one. A failed setup or cleanup step does: the
    phases behind it are marked `not_run` in experiment.json and the exit code is nonzero.
    """
    p = PARAMS
    plan = Plan(ctx, name, _phase_names(name))

    def go(run_name: str, evidence: bool = False, **kwargs: Any) -> None:
        deadline_s = kwargs.pop("deadline_s", p.deadline_s)
        outcome = phase(ctx, run_name, deadline_s=deadline_s, evidence=evidence, **kwargs)
        plan.record(run_name, outcome)

    try:
        deploy(ctx, target, image, dsn_file, pull_secret_file)
        if name == "smoke":
            go(
                "smoke",
                clients=p.smoke_clients,
                tasks=p.smoke_tasks,
                deadline_s=p.smoke_deadline_s,
            )
        elif name == "e1":
            for mode in ("sigkill", "force-delete"):
                go(
                    f"e1{mode.replace('-', '')}",
                    evidence=True,
                    clients=p.e1_clients,
                    tasks=p.e1_tasks,
                    side=_chaos_side([mode], aim=True),
                    write_delay=p.e1_write_delay_ms,
                )
            try:
                set_hooks(ctx, p.e1_hook_p, p.e1_hook_points, p.e1_hook_max_per_pod)
                go("e1hook", evidence=True, clients=p.e1_clients, tasks=p.e1_tasks)
            except Exception as exc:
                plan.broke("set-hooks or e1hook", exc)
            finally:
                try:
                    clear_hooks(ctx)
                except Exception as exc:
                    plan.broke("clear-hooks", exc)
        elif name == "e2":
            go(
                "e2",
                clients=p.e1_clients,
                tasks=p.e2_tasks,
                deadline_s=p.e2_deadline_s,
                side=_rollout_side,
            )
        elif name == "e3":
            original = worker_replicas(ctx)
            try:
                for workers in p.e3_workers:
                    try:
                        scale(ctx, workers)
                    except Exception as exc:
                        plan.broke(f"scale to {workers}", exc)
                        break
                    for n in p.e3_levels:
                        go(
                            f"e3w{workers}n{n}",
                            clients=n,
                            tasks=max(p.e3_tasks_per_client * n, p.e3_min_tasks),
                            deadline_s=p.e3_deadline_s,
                            reject=0.0,
                            approve_delay="0:0",
                        )
            finally:
                try:
                    scale(ctx, original)
                except Exception as exc:
                    plan.broke(f"scale back to {original}", exc)
    finally:
        plan.finish()
    ctx.log(f"experiment {name}: exit {plan.code}")
    return plan.code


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
    p.add_argument("--target", choices=TARGETS, required=True)
    p = add("deploy")
    p.add_argument("--target", choices=TARGETS, required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--dsn-file", type=Path, default=None)
    p.add_argument("--pull-secret-file", type=Path, default=None)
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
    p.add_argument("--max", type=int, default=PARAMS.e1_hook_max_per_pod)
    add("clear-hooks")
    p = add("scale")
    p.add_argument("--workers", type=int, required=True)
    add("collect")
    p = add("experiment")
    p.add_argument("name", choices=("smoke", "e1", "e2", "e3"))
    p.add_argument("--target", choices=TARGETS, required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--dsn-file", type=Path, default=None)
    p.add_argument("--pull-secret-file", type=Path, default=None)
    return parser


def _dispatch(ctx: Ctx, ns: argparse.Namespace) -> int:
    command = ns.command
    if command == "fit":
        return fit(ctx, ns.target)
    if command == "deploy":
        return deploy(ctx, ns.target, ns.image, ns.dsn_file, ns.pull_secret_file)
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
        stats = chaos(
            ctx,
            modes=modes,
            interval=parse_pair(ns.interval),
            job_done=lambda: job_finished(ctx, ns.until_job),
            seed=ns.seed,
            max_s=ns.max_s,
        )
        return 1 if stats.failures() else 0
    if command == "rollout":
        rolled = rollouts(
            ctx,
            deployment=ns.deployment,
            times=ns.times,
            gap_s=ns.gap,
            job_done=lambda: job_finished(ctx, ns.until_job),
        )
        return 0 if rolled.done == ns.times and not rolled.bad else 1
    if command == "set-hooks":
        set_hooks(ctx, ns.p, ns.points, ns.max)
    elif command == "clear-hooks":
        clear_hooks(ctx)
    elif command == "scale":
        scale(ctx, ns.workers)
    elif command == "collect":
        collect(ctx)
    elif command == "experiment":
        return experiment(
            ctx,
            ns.name,
            target=ns.target,
            image=ns.image,
            dsn_file=ns.dsn_file,
            pull_secret_file=ns.pull_secret_file,
        )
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
