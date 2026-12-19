# Readings taken by hand

The driver wrote everything else in this directory. The readings below were taken by hand while the cluster was up, and each output is copied from the terminal as it was printed. All times are UTC on 2026-12-13. `docs/cluster-run.md` cites them.

## Cluster version

The create request asked for DigitalOcean Kubernetes `1.37.2-do.1` with two `c-4` nodes in sfo2. DigitalOcean accepted it and created the cluster at 17:08:55. The driver's collect step saved the node list but it was left out of these results for size; `e3/e3w3n64/placement.json` keeps from it the version each node's kubelet reported, v1.37.2, and where each pod ran.

## PgBouncer during E1, 17:41:25

One line from PgBouncer's own periodic stats log, read with `kubectl -n lockkeeper logs deploy/pgbouncer`:

```
2026-12-13 17:41:25.773 UTC [1] LOG stats: 157 xacts/s, 507 queries/s, 0 client parses/s, 0 server parses/s, 0 binds/s, 157 client logins/s, in 39317 B/s, out 738345 B/s, xact 21648 us, query 1602 us, wait 0 us
```

In the same log, 0 lines matched `no more connections`, `pooler error`, `server conn crashed` or `query_wait_timeout`.

## E2 first run: the 8 wrong outcomes, read again

The driver read the audit Job's log at 19:12:14. At 19:20:01 the event logs of the 8 tasks the audit listed as wrong outcomes were read from inside a worker pod. At 19:20:14 the mock was read again for the same 8 tasks, using the audit's own check:

```python
import sys, json
from lockkeeper.cluster.audit import fetch_mock, _found, Expectation

mock = fetch_mock("http://mock-jira:8710")
for raw in json.loads(sys.argv[1]):
    e = Expectation(raw["task_id"], raw["tag"], raw["kind"], raw["key"], raw["decision"])
    print(e.tag, e.kind, e.key, "found_now", _found(mock, e))
```

The script was run with `kubectl -n lockkeeper exec -i deploy/lockkeeper-worker -- python - "$EXPECT"`, where `$EXPECT` held the 8 tasks' expectations (`task_id`, `tag`, `kind`, `key`, `decision`, as in `e2/e2/records.jsonl`). Output:

```
e2-2688 update LOAD-2688 found_now 1
e2-2691 update LOAD-2691 found_now 1
e2-2690 create LOAD-2690 found_now 1
e2-2686 update LOAD-2686 found_now 1
e2-2689 create LOAD-2689 found_now 1
e2-2692 create LOAD-2692 found_now 1
e2-2693 update LOAD-2693 found_now 1
e2-2694 update LOAD-2694 found_now 1
```

All 8 event logs were identical in shape. Each task's lifecycle was `notified`, with one `finish` notification:

```
Submitted, ModelReplied, ToolReturned, ModelReplied, ActionsPrepared, ApprovalDecided,
ActionDispatched, ActionCommitted, ModelReplied, EffectDone
```

## E3, 1 worker and 64 clients: the 30 wrong outcomes, read again, 20:23

The same check covered the 30 tasks this level's audit listed as wrong outcomes. All 30 writes were found exactly once (`uniq -c` of the last column: `30 1`). All 30 lifecycles were `notified` with a `finish` notification, and all 30 event logs contained `ActionCommitted`.

## E2 rerun: the audit run by hand

The driver's Job `audit-e2` had `activeDeadlineSeconds: 240`, and Kubernetes killed it at that deadline. At 21:09:00 its spec was copied into a new Job, `audit-e2-long`. The copy kept the same image, arguments, resources and volumes and changed only the deadline, to `activeDeadlineSeconds: 1200`. The arguments were:

```
cluster-audit --config /etc/lockkeeper/lockkeeper.toml --mock-url http://mock-jira:8710 --expect /expect/expect.jsonl --out /tmp/audit.json
```

Kubernetes recorded `startTime` 2026-12-13T21:09:00Z and `completionTime` 2026-12-13T21:13:55Z, a run of 295 s. The Job's log is `e2-rerun/e2/audit-long.json`.

## Cost of importing the tool server

Every task run starts a tool server (`python -m lockkeeper.mcp_server`). This script timed its import:

```python
import resource, subprocess, sys, time

N = 5
t = time.perf_counter()
for _ in range(N):
    subprocess.run([sys.executable, "-c", "import lockkeeper.mcp_server"], check=True)
wall = (time.perf_counter() - t) / N
r = resource.getrusage(resource.RUSAGE_CHILDREN)
print(f"per spawn: cpu {(r.ru_utime + r.ru_stime) / N:.2f} s, wall {wall:.2f} s")
```

| When | Where | Bytecode in the image | Output |
| --- | --- | --- | --- |
| 21:09:05 | A worker pod of the measured image (653703a) on a c-4 node, while `audit-e2-long` ran | No | `per spawn: cpu 3.00 s, wall 3.03 s` |
| 21:18 | The laptop's Docker VM (arm64), image `lockkeeper:dev`, built from this branch before 7176770 | No | `per spawn: cpu 0.98 s, wall 1.18 s` |
| 21:18 | The same VM, image built from 7176770 | Yes | `per spawn: cpu 0.63 s, wall 0.63 s` |
| 20:25 | The laptop, outside Docker, in the project's virtualenv | Not applicable | `per spawn: cpu 0.33 s, wall 0.47 s` |

The pod and the laptop differ in CPU and architecture, so only the two Docker VM rows compare like with like.

## Windows for the CPU table

`../cpu_table.py` prints each pod's CPU use for these windows. The table in `docs/cluster-run.md` summarizes its output.

| Window | From | To | Source |
| --- | --- | --- | --- |
| E1 | 17:42:00 (first sample 17:42:23) | 18:38:29 | `run.log`: `experiment e2: start` |
| E2, first run | 18:38:29 | 19:12:17 | `run.log`: `experiment e2: exit 1` |
| E3, 3 workers | 19:12:17 | 19:41:49 | the driver's E3 step log: `kubectl --namespace lockkeeper scale deploy/lockkeeper-worker --replicas=1` at 19:41:49.79 |
| E3, 1 worker | 19:41:49 | 20:22:34 | `run.log`: `experiment e3: exit 1` |
| E2 rerun | 20:22:35 | the last sample | `run.log`: `e2 rerun: start` |
