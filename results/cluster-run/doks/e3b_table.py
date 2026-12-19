"""Compute E3b's per-level figures, as its protocol in docs/cluster-run.md defines them.

Usage, from the repository root:
    uv run python results/cluster-run/doks/e3b_table.py [RUN_DIR]
    uv run python results/cluster-run/doks/e3b_table.py --run-1 LEVEL

For each level, the load window runs from the driver creating the load Job to the driver
reading the Job's log (`e3/steps.log`). The CPU samples (`cpu/cpu_samples.jsonl`) are cumulative
counters read every 30 s. Two estimators are used, and each figure says which:

- whole window: each counter is interpolated linearly to the window's two ends, so the figure
  covers the whole window, ramp-up and drain included. CPU-seconds per finished task uses this:
  the API, worker, mock and PgBouncer pods' CPU time over the window divided by the tasks that
  finished.
- inside samples: the rate between the first and last samples taken inside the window, which
  covers its middle. The protocol's "what binds" rule is judged on these samples: a node at 90%
  or more of its allocatable CPU, or an API or worker pod throttled in 50% or more of its periods.

An interval in which a counter went down (a restarted container) contributes nothing.

With `--run-1 LEVEL`, it prints each application pod's cores in that 2026-12-13 E3 level from
run-1's cgroup samples, over the span from the level's first submit to its last final event, by
both estimators.
"""

from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from datetime import datetime
from itertools import pairwise
from pathlib import Path

from lockkeeper.cluster.audit import TERMINAL_LIFECYCLES

HERE = Path(__file__).parent
APP = ("lockkeeper-api-", "lockkeeper-worker-", "mock-jira-", "pgbouncer-")
LIMITED = ("lockkeeper-api-", "lockkeeper-worker-")


def seconds(stamp: str) -> float:
    """Seconds since the epoch for an ISO timestamp ending in Z."""
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def windows(steps: Path) -> dict[str, tuple[float, float]]:
    """Map each level to (load Job created, Job log read) from the driver's step log."""
    start: dict[str, float] = {}
    found: dict[str, tuple[float, float]] = {}
    for line in steps.read_text("utf-8").splitlines():
        stamp, _, rest = line.partition(" ")
        if m := re.match(r"load (e3w\d+n\d+): job created", rest):
            start[m.group(1)] = seconds(stamp)
        elif (m := re.search(r"logs job/loadgen-(e3w\d+n\d+)$", rest)) and m.group(1) in start:
            found[m.group(1)] = (start[m.group(1)], seconds(stamp))
    return found


def series(rows: list[dict], kind: str, key: str) -> dict[str, list[dict]]:
    """Group sample rows of one kind by node or pod name, in time order."""
    out: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        if row.get("kind", kind) == kind:
            out[row[key]].append(row)
    for values in out.values():
        values.sort(key=lambda r: r["t"])
    return out


def whole(values: list[dict], field: str, a: float, b: float) -> tuple[float, float]:
    """Increase of a counter over [a, b], interpolated linearly, and the seconds covered."""
    total = covered = 0.0
    for x, y in pairwise(values):
        tx, ty = seconds(x["t"]), seconds(y["t"])
        lo, hi = max(tx, a), min(ty, b)
        if hi <= lo or ty <= tx or y[field] < x[field]:
            continue
        total += (y[field] - x[field]) * (hi - lo) / (ty - tx)
        covered += hi - lo
    return total, covered


def inside(values: list[dict], fields: tuple[str, ...], a: float, b: float) -> dict[str, float]:
    """Sum the increases of `fields` between consecutive samples taken inside [a, b]."""
    taken = [v for v in values if a <= seconds(v["t"]) <= b]
    total = dict.fromkeys(fields, 0.0)
    total["span"] = total["intervals"] = 0.0
    for x, y in pairwise(taken):
        if any(y[f] < x[f] for f in fields):
            continue
        for f in fields:
            total[f] += y[f] - x[f]
        total["span"] += seconds(y["t"]) - seconds(x["t"])
        total["intervals"] += 1
    return total


def finished(level_dir: Path) -> int:
    """Count the level's tasks whose lifecycle at the end of the load was terminal."""
    lines = (level_dir / "records.jsonl").read_text("utf-8").splitlines()
    return sum(1 for line in lines if json.loads(line).get("lifecycle") in TERMINAL_LIFECYCLES)


def main(run: Path) -> None:
    """Print one block per level."""
    out = sys.stdout
    rows = [json.loads(line) for line in (run / "cpu" / "cpu_samples.jsonl").open()]
    nodes = series(rows, "node", "node")
    pods = series([r for r in rows if r.get("namespace") == "lockkeeper"], "pod", "pod")
    cgroups = series(rows, "cgroup", "pod")
    for level, (a, b) in sorted(windows(run / "e3" / "steps.log").items(), key=lambda kv: kv[1]):
        summary = json.loads((run / "e3" / level / "summary.json").read_text("utf-8"))
        done = finished(run / "e3" / level)
        out.write(f"== {level}: window {b - a:.0f} s, {done} tasks finished, ")
        out.write(f"throughput {summary.get('throughput_tasks_per_s', 0):.3f}/s\n")
        for name, values in sorted(nodes.items()):
            cores = values[0]["allocatable_m"] / 1000
            mid = inside(values, ("usage_ns",), a, b)
            used, covered = whole(values, "usage_ns", a, b)
            text = f"  node {name}: inside samples "
            if mid["span"]:
                share = mid["usage_ns"] / 1e9 / mid["span"] / cores
                text += f"{100 * share:.1f}% of allocatable over {mid['intervals']:.0f} intervals"
            if covered:
                text += f"; whole window {100 * used / 1e9 / covered / cores:.1f}%"
            out.write(text + "\n")
        app = sum(whole(v, "usage_ns", a, b)[0] / 1e9 for n, v in pods.items() if n.startswith(APP))
        if done:
            out.write(f"  app pods, whole window: {app:.0f} CPU-s, {app / done:.1f} per task\n")
        worst = 0.0
        for name, values in sorted(cgroups.items()):
            if not name.startswith(LIMITED):
                continue
            d = inside(values, ("usage_usec", "nr_periods", "nr_throttled"), a, b)
            if d["span"] and d["nr_periods"]:
                out.write(
                    f"  {name}: {d['usage_usec'] / 1e6 / d['span']:.2f} cores inside samples, "
                    f"throttled in {d['nr_throttled']:.0f} of {d['nr_periods']:.0f} periods\n"
                )
                worst = max(worst, d["nr_throttled"] / d["nr_periods"])
        out.write(f"  most throttled API or worker pod: {100 * worst:.2f}% of its periods\n")


def run_1(level: str) -> None:
    """Print each application pod's cores in a 2026-12-13 E3 level, from run-1's cgroup samples."""
    run = HERE / "run-1"
    lines = (run / "e3" / level / "records.jsonl").read_text("utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    a = min(r["t_submit"] for r in records if r.get("t_submit"))
    b = max(r["t_final"] for r in records if r.get("t_final"))
    rows = [json.loads(line) for line in (run / "cpu_stat.jsonl").open()]
    by_pod = series([r for r in rows if r.get("ok")], "cgroup", "pod")
    sys.stdout.write(f"== run-1 {level}: first submit to last final, {b - a:.0f} s\n")
    for name, values in sorted(by_pod.items()):
        used, covered = whole(values, "usage_usec", a, b)
        mid = inside(values, ("usage_usec",), a, b)
        if name.startswith(APP) and covered and mid["span"]:
            sys.stdout.write(
                f"  {name}: {mid['usage_usec'] / 1e6 / mid['span']:.3f} cores inside samples, "
                f"{used / 1e6 / covered:.3f} over the whole span\n"
            )


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--run-1":
        run_1(sys.argv[2])
    else:
        main(Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "run-2")
