"""Print each pod's CPU use and throttling per window from run-1/cpu_stat.jsonl.

Usage: python cpu_table.py [run-1/cpu_stat.jsonl]

The windows come from run-1/run.log (experiment start and exit lines) and from the driver's E3
step log (the `kubectl scale deploy/lockkeeper-worker --replicas=1` step at 19:41:49Z); see
run-1/observations.md. A sample pair counts toward a window when both samples fall inside it, and
a pair across a container restart (the usage counter went down) is skipped.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

WINDOWS = [
    ("E1, from 17:42Z", "2026-12-13T17:42:00Z", "2026-12-13T18:38:29Z"),
    ("E2, first run", "2026-12-13T18:38:29Z", "2026-12-13T19:12:17Z"),
    ("E3, 3 workers", "2026-12-13T19:12:17Z", "2026-12-13T19:41:49Z"),
    ("E3, 1 worker", "2026-12-13T19:41:49Z", "2026-12-13T20:22:34Z"),
    ("E2 rerun", "2026-12-13T20:22:35Z", "2026-12-13T23:59:59Z"),
]


def role(pod: str) -> str:
    """lockkeeper-worker-... -> worker; pgbouncer-... -> pgbouncer."""
    parts = pod.split("-")
    return parts[1] if parts[0] == "lockkeeper" else parts[0]


def seconds(stamp: str) -> float:
    """Seconds since the epoch for a `...Z` timestamp."""
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def main(path: Path) -> None:
    """Print the table for the samples in `path`."""
    by_pod: dict[str, list[dict]] = defaultdict(list)
    for line in path.read_text("utf-8").splitlines():
        row = json.loads(line)
        if row.get("ok"):
            by_pod[row["pod"]].append(row)
    for rows in by_pod.values():
        rows.sort(key=lambda r: r["t"])
    for name, start, end in WINDOWS:
        sys.stdout.write(f"== {name} ({start} to {end})\n")
        for pod in sorted(by_pod, key=lambda p: (role(p), p)):
            if role(pod) == "mock":
                continue
            usage = periods = throttled = span = 0.0
            for a, b in zip(by_pod[pod], by_pod[pod][1:], strict=False):
                if not (start <= a["t"] and b["t"] <= end):
                    continue
                if b["usage_usec"] < a["usage_usec"]:
                    continue
                usage += b["usage_usec"] - a["usage_usec"]
                periods += b["nr_periods"] - a["nr_periods"]
                throttled += b["nr_throttled"] - a["nr_throttled"]
                span += seconds(b["t"]) - seconds(a["t"])
            if span:
                share = 100 * throttled / periods if periods else 0.0
                sys.stdout.write(
                    f"  {role(pod):9s} {pod[-5:]}  {usage / 1e6 / span:4.2f} cores  "
                    f"throttled in {share:5.1f}% of periods\n"
                )


if __name__ == "__main__":
    default = Path(__file__).parent / "run-1" / "cpu_stat.jsonl"
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else default)
