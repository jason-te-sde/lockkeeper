"""Compute E3b's per-level figures, as its protocol in docs/cluster-run.md defines them.

Usage: python e3b_table.py [RUN_DIR]   (default: run-2 next to this file)

For each level it reads the load window from `e3/steps.log`: from the driver creating the load
Job to the driver reading the Job's log. Over that window, from `cpu/cpu_samples.jsonl`, it
reports:

- each node's CPU use as a share of its allocatable CPU (kubelet summary, system pods included);
- the CPU of the API, worker, mock and PgBouncer pods, and that CPU divided by the tasks that
  finished (CPU-seconds per finished task);
- the highest share of scheduling periods in which an API or worker pod was throttled.

Only samples taken inside the window count, so a window needs two of them. A counter that went
down (a restarted container) contributes nothing for that interval.
"""

from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from datetime import datetime
from itertools import pairwise
from pathlib import Path

APP = ("lockkeeper-api-", "lockkeeper-worker-", "mock-jira-", "pgbouncer-")
LIMITED = ("lockkeeper-api-", "lockkeeper-worker-")
TERMINAL = {"notified", "rejected", "failed", "cancelled"}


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
        if row["kind"] == kind:
            out[row[key]].append(row)
    for values in out.values():
        values.sort(key=lambda r: r["t"])
    return out


def deltas(values: list[dict], fields: tuple[str, ...], a: float, b: float) -> dict[str, float]:
    """Sum the increases of `fields` between consecutive samples inside [a, b]."""
    inside = [v for v in values if a <= seconds(v["t"]) <= b]
    total = dict.fromkeys(fields, 0.0)
    total["span"] = 0.0
    for x, y in pairwise(inside):
        if any(y[f] < x[f] for f in fields):
            continue
        for f in fields:
            total[f] += y[f] - x[f]
        total["span"] += seconds(y["t"]) - seconds(x["t"])
    return total


def finished(level_dir: Path) -> int:
    """Count the level's tasks whose lifecycle at the end of the load was terminal."""
    lines = (level_dir / "records.jsonl").read_text("utf-8").splitlines()
    return sum(1 for line in lines if json.loads(line).get("lifecycle") in TERMINAL)


def main(run: Path) -> None:
    """Print one block per level."""
    rows = [json.loads(line) for line in (run / "cpu" / "cpu_samples.jsonl").open()]
    nodes = series(rows, "node", "node")
    pods = series([r for r in rows if r.get("namespace") == "lockkeeper"], "pod", "pod")
    cgroups = series(rows, "cgroup", "pod")
    for level, (a, b) in sorted(windows(run / "e3" / "steps.log").items(), key=lambda kv: kv[1]):
        summary = json.loads((run / "e3" / level / "summary.json").read_text("utf-8"))
        done = finished(run / "e3" / level)
        out = sys.stdout
        out.write(f"== {level}: window {b - a:.0f} s, {done} tasks finished, ")
        out.write(f"throughput {summary.get('throughput_tasks_per_s', 0):.3f}/s\n")
        for name, values in sorted(nodes.items()):
            d = deltas(values, ("usage_ns",), a, b)
            if d["span"]:
                share = d["usage_ns"] / 1e9 / d["span"] / (values[0]["allocatable_m"] / 1000)
                out.write(f"  node {name}: {100 * share:.0f}% of allocatable\n")
        app_cpu = 0.0
        spans = []
        for name, values in pods.items():
            if name.startswith(APP):
                d = deltas(values, ("usage_ns",), a, b)
                if d["span"]:
                    app_cpu += d["usage_ns"] / 1e9 / d["span"]  # cores, averaged
                    spans.append(d["span"])
        if spans and done:
            cpu_s = app_cpu * (b - a)
            out.write(
                f"  app pods: {app_cpu:.2f} cores; {cpu_s / done:.1f} CPU-s per finished task\n"
            )
        worst = (0.0, "")
        for name, values in cgroups.items():
            if name.startswith(LIMITED):
                d = deltas(values, ("nr_periods", "nr_throttled"), a, b)
                if d["nr_periods"]:
                    worst = max(worst, (d["nr_throttled"] / d["nr_periods"], name))
        out.write(f"  most throttled API or worker pod: {100 * worst[0]:.0f}% ({worst[1]})\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent / "run-2")
