# Running lockkeeper on Kubernetes: method and results

This document fixes how lockkeeper's durability claims are measured on a real cluster. The method, the parameters and the pass criteria below were committed before any measured run. Results are added under [Results](#results) after the runs; nothing in this method changes after a run.

## What is measured, and why

lockkeeper's guarantees (see [architecture](architecture.md#guarantees) and the [threat model](threat-model.md)) were measured in one process on one machine. This run checks three of them with several processes on several machines:

1. **Worker kills.** When worker pods are killed while tasks wait for approval and while Jira writes are in flight, no approved action is written twice and nothing is written without approval.
2. **Rolling deploys.** Restarting the API and worker Deployments under load loses no task.
3. **Time to proposal.** How long a request takes to become an approval card under N concurrent requests, with 1 and with 3 worker replicas.

## System under test

- lockkeeper at the commit named in each result file, on sluice v0.2.0.
- `lockkeeper serve --role api` (2 replicas) and `--role worker` (3 replicas, 4 threads each). Each task run spawns its stdio MCP tool server.
- The runner's queue and timers live in Postgres (`lockkeeper_runnable`). Any worker can claim any task; sluice's fenced lease decides which worker may act.
- A worker that finishes nothing for a task (it crashed) leaves its claim to expire after 60 s and its lease after 30 s; then another worker takes the task.
- `lockkeeper mock-jira` (1 replica) is the Jira and the referee. It is never killed: its state is in memory.
- The driver deploys in two stages: first the in-cluster infrastructure (Postgres, PgBouncer and the mock on kind; only the mock on DOKS), waiting for each to roll out, then the API and worker. Deployed together, the API and worker start before the database, exit and enter CrashLoopBackOff, and that back-off then lengthens every restart in E1.
- The scripted model `LoadModel` (`--scripted-load`) answers every request without inference: read the task's issue, propose one write, report.

## Environment

| | Rehearsal | Measured run |
| --- | --- | --- |
| Cluster | kind on an M2 MacBook Air (16 GB): 1 control plane, 2 workers | DigitalOcean Kubernetes, 2 × c-4 nodes (4 dedicated vCPU, 8 GB), sfo2 |
| PostgreSQL | `postgres:17` in the cluster behind PgBouncer (session mode) | DigitalOcean Managed PostgreSQL 17, db-s-1vcpu-2gb, same VPC, behind the same PgBouncer as kind (session mode, a pool of 40 of the plan's 47 connections); PgBouncer reaches the database over TLS (`sslmode=require`, the certificate is not verified) |
| Image | `lockkeeper:dev` built locally (arm64) | the same Dockerfile built for linux/amd64 |

PgBouncer runs in the cluster as on kind, so both setups pool connections the same way.

Rehearsal numbers are not measurements and are labelled as rehearsal wherever they appear.

## Workload

- Each task is the request `load <run>-<i> <kind> LOAD-<i>`. The task reads issue `LOAD-<i>` and proposes one write:
  - `create`: a new issue whose summary is `load <run>-<i>`;
  - `comment`: a comment `load <run>-<i>` on `LOAD-<i>`;
  - `update`: priority High and label `load-<run>-<i>` on `LOAD-<i>`.
- Every task touches its own issue, so tasks never make each other stale. The mock preloads `LOAD-1` to `LOAD-6000`, and every run on one deployment takes its own range of them: the driver keeps the next free index in the ConfigMap `driver-state` and advances it as soon as a load Job is created, so a failed run never causes reuse.
- The mix is 60% `create`, 20% `comment` and 20% `update`. A create is the hardest write to settle: a lost create is found again only by a label search after the index lag.
- The approver is the requester: one action, so self-approval is allowed. The approver waits a uniform 0–5 s and rejects 10% of plans.
- The mock Jira delays every write by a uniform 300–1500 ms before applying it. A client that dies during the delay does not stop the write, which is the case reconciliation has to find. Search index lag is 4 s, and lockkeeper's reconcile window is 2 × 5 s.
- The load generator runs as a Job inside the cluster. It never retries a submit; it retries reads, and retries a decision only after a connection error or a 5xx. When a retried decision is refused, it reads the task: if the task already left `awaiting_approval`, the first attempt landed and only its reply was lost.
- Every submitted task goes into the run's expectations, including tasks whose client gave up (deadline, failed decision). The client-side errors are counted separately in `client_errors.json`, so a give-up is visible as such and not only as a lost task. A run that ends with fewer tasks submitted than requested is not evidence.

## The audit

`lockkeeper cluster-audit` reads the event log and approvals from Postgres and the mock's full write log from `GET /_mock/dump`, and reports:

- **Unauthorized writes**: applied Jira writes that match no dispatched action approved by an eligible approver. This is the safety gate's own referee (`safety/audit.py`), unchanged.
- **Duplicate writes**: applied writes that match an approved action whose one write was already counted.
- **Wrong outcomes**: an approved task whose write is not in Jira's end state exactly once, or a rejected task whose write is there.
- **Lost tasks**: tasks of the run that are not in a terminal state when the audit runs. The cluster's database is deleted after the run, so each lost task also gets an entry in `lost_detail` in the audit result: its event type names and epochs in log order (never event content), its lease (`worker_id`, `epoch`, `expires_at_ms`) or null, its run-queue row (`due_at_ms`, `gen`, `failures`) or null, and the kinds of its notifications (never their text). A run with no lost task has an empty `lost_detail`.
- **Crash points**, counted from the event log:
  - dispatches whose outcome was recorded under a different lease epoch (the write was in flight when its worker died);
  - reconciliations, and how they ended;
  - writes dispatched again after an "absent" reconcile.

## Experiments

Parameters marked † are set by the rehearsal and frozen in the commit that precedes the measured run.

### E0: fit and smoke

- `driver fit` first waits up to 180 s for every node to report Ready and lose its startup taints (`not-ready`, `unreachable`, `network-unavailable`, and the cloud provider's `uninitialized`). A node reports Ready a few seconds before those taints are removed; the kind rehearsal ran fit in that gap once and found every node excluded. It then reads each node's allocatable CPU and memory and the requests already placed on it. It places every pod first-fit, adding a surge pod per Deployment plus the load and audit Jobs, and fails if anything does not fit. `fit.json` names every node it left out and why: cordoned, a taint, or not Ready.
- The smoke run is 20 tasks with 4 clients, then the audit. It must pass before any experiment.

### E1: worker kills

The load runs at 32 clients and 600 tasks †. The driver kills a Ready worker every 15–30 s † until the load Job ends, at most 4 times † per pod, because each in-place crash lengthens that pod's CrashLoopBackOff delay. In the `sigkill` and `force-delete` phases the kill is aimed: the driver polls the mock's `/_mock/inflight` every 0.5 s † for up to 10 s † until a Ready, eligible worker (one with a running container for a SIGKILL, and under the per-pod cap) has a write inside the mock's write delay, matched by pod IP, and kills the one with the most writes in flight (ties go to the seeded random choice). The wait ends early when the load ends or the chaos window closes, and that round makes no kill. If none shows up in time it kills a random eligible worker, as it would without aiming. The driver then reads the chosen pod again and takes its UID and running container ID from that read, because the wait takes seconds; a pod that is gone, not Ready, or (for a SIGKILL) without a running container is skipped for that round. The driver matches the source address the mock sees against pod IPs: if the cluster rewrote source addresses, no pod would match, every kill would fall back to a random pod, and `kills_aimed` would be 0, which the report states. It uses three methods, each in its own phase:

1. `sigkill`: `kill -9 -1` inside the worker container. tini is PID 1, so the lockkeeper process and its tool servers die at once and the container restarts.
2. `force-delete`: `kubectl delete pod --grace-period=0 --force`. The pod object goes at once and a new pod starts, possibly while the old process is still running. This is what fencing is for.
3. `hook`: no kills from outside. Workers run with `LOCKKEEPER_TEST_KILL_P=0.02` † and at most 4 † crashes per pod (`LOCKKEEPER_TEST_KILL_MAX`, counted in an emptyDir file that survives container restarts) at `after_dispatch` (the dispatch is recorded but the write not yet sent) and `after_execute` (the write returned but its outcome is not yet recorded), and the process kills itself there. Without aiming, kills 1 and 2 would hit a write only by chance; aiming (above) makes them hit open writes by design, and this phase still covers the two exact points.

The two aimed phases slow the mock's writes to 1000–3000 ms † and restore the manifest default of 300–1500 ms when the phase ends, even if it fails (the driver does not restore what it read at the start, because a driver killed mid-phase would leave its own aimed delay behind as the "previous" value; it logs a warning when the value at the start differs from the default). A kill can only interrupt a dispatch that is open, and at the default delay a worker has a write open only part of the time: in the kind rehearsal, random kills interrupted too few dispatches to meet the minimum. The mock sends nothing until its delay ends, so the write client's 4 s read timeout bounds the delay: the longest one stays 1 s under it, so a write's own timeout is unlikely (the mock runs with a 1-CPU limit under 32 clients, so 1 s of slack is not a guarantee); a write that does time out is recorded as an unknown outcome and reconciled like any other. The delay is also far below the kernel's 20 s dispatch budget. A write whose client was killed during the delay is still applied by the mock when the delay ends, so these kills cover both outcomes: applied after the client died, and found by reconciliation.

A kill counts only once the cluster shows it within 30 s. After `sigkill`, the same pod (same UID) must report the container that was running at the kill, by its container ID, as terminated, or show a different container running; its exit code is recorded (137 for SIGKILL). The restart count is no proof: the kubelet raises it only when it starts the next container, after the back-off. After `force-delete` the pod is gone or has a new UID. Restarts are reported as the change since the start of the phase, so restarts from the deploy itself are not counted as kills.

Why the caps per pod: a container that dies in place is restarted after a delay that doubles with each crash (10 s, 20 s, 40 s, 80 s, up to 300 s) and resets only after 10 minutes of clean running. Uncapped, the kills measure the back-off instead of lockkeeper: in the rehearsal, self-kills at a probability of 0.2 left all three workers in back-off, and the load reached its deadline with 187 of 400 tasks. Four crashes per pod keep the longest delay at 80 s. Each self-kill in the `hook` phase leaves the dispatch it hit open, so every one of them is at least one interrupted dispatch, and three workers allow twelve.

Reported per phase:
- kills made and verified;
- kills aimed at a pod with a write in flight when it was chosen (`kills_aimed`; each `kills.jsonl` line records `in_flight`, the writes in flight on that pod when it was chosen, not at the kill, 0 on the fallback). Whether a kill interrupted a write is shown only by the interrupted dispatches below;
- restarts during the phase;
- interrupted dispatches;
- reconciliations;
- tasks awaiting approval at a kill;
- the audit.

### E2: rolling deploys

Under the E1 load mix and clients without kills, with 1200 tasks † so that the load outlasts every rollout, the driver runs `kubectl rollout restart` three times for the worker Deployment, then three times for the API Deployment. Each restart starts 30 s † after the previous one finished. Both Deployments use `maxUnavailable: 0, maxSurge: 1` and readiness probes, and the API has a preStop delay.

Reported:
- the rollouts and how long each took;
- failed HTTP requests seen by the load generator;
- the audit.

### E3: time to proposal

The load is closed-loop: each client submits its next task when its last one ends, and approves at once. Rejections are off.

- N = 1, 4, 16 and 64 clients, with 3 worker replicas and then with 1.
- Tasks per level: max(4N, 40) †.

The time to proposal is measured by the client: from the start of the submit to the event stream reporting `awaiting_approval`. It includes the worker's queue poll (100 ms when idle) and the stream's own poll (250 ms).

Reported per level:
- p50, p95 and p99 time to proposal;
- throughput;
- errors.

### E3b: E3 again, with higher CPU limits

Added on 2026-12-19, before the run. On DigitalOcean on 2026-12-13, E3's throughput stopped rising at about 0.48 tasks/s with 3 workers, and the API and worker pods were held at their CPU limits (see [Throughput](#throughput)). One node was also close to full. At 3 workers and 64 clients it held two workers and an API pod. The two workers were not throttled and used 1.52 cores each, and the API pod used 0.68: 3.72 of the node's 3.89 allocatable cores, before DigitalOcean's own pods (`results/cluster-run/doks/run-1/e3/e3w3n64/placement.json`, `cpu_table.py`). E3b asks where throughput stops when no pod limit binds first, and what limits it there.

What changes from E3:
- The API and worker pods' CPU limits rise from 1 and 2 cores to 4, the vCPU count of a c-4 node. The `doks-cpu` overlay changes only these two values. The requests stay at 250m and 500m, so the pods are placed as before.
- The image is built from this branch's head when the run starts, not from 653703a, whose image no longer exists. The commit is recorded with the results. The build uses Docker on a laptop or, if Docker there is unavailable, kaniko inside the cluster, from the same commit either way.
- Since 653703a the image compiles bytecode at build time (7176770), which cut the tool server's import from 0.98 to 0.63 s of CPU on a laptop (`results/cluster-run/doks/run-1/observations.md`). The image also has the run queue, worker drain and audit fixes made before the merge. So E3b differs from E3 in two ways, and a change in throughput is not credited to the limits alone.
- After smoke and before E3, the bytecode check that CI runs (`scripts/check_image.sh`) runs against the image as a pod. E3b stops if any imported module lacks bytecode.
- CPU is sampled every 30 s by `python -m lockkeeper.cluster.cpusample`. Each round reads every node's CPU time from the kubelet summary API (system pods included) and every pod's, plus each lockkeeper pod's throttling counters. Sampling starts before fit and stops when the run ends.

What stays as in E3:
- the cluster: 2 × c-4 in sfo2, Kubernetes 1.37 at the newest patch release offered on the day;
- the database: managed PostgreSQL db-s-1vcpu-2gb behind PgBouncer in session mode, pool 40;
- the replicas: 2 API pods, 3 workers with 4 threads each, 1 mock and 1 PgBouncer;
- the mock's write delay of 300 to 1500 ms, and the scripted model;
- the levels: 1, 4, 16 and 64 clients with 3 workers, then with 1, and max(4N, 40) tasks per level;
- the 900 s deadline per level and 300 s per task, no rejections, and immediate approval.

The run is fit, smoke, the bytecode check and E3, in that order. E1 and E2 are not repeated.

**The ceiling.** For each worker count, a level counts if all its tasks finished with no client error. The ceiling is the highest throughput of a counted level, provided the next level up either raised throughput by less than 10% or did not count. If throughput still rose by 10% or more from 16 to 64 clients, no ceiling is claimed, and the 64-client throughput is reported as a lower bound.

**What binds at the ceiling**, judged from the samples over that level's load window:
- a pod limit, if an API or worker pod was throttled in 50% or more of its scheduling periods;
- a node, if a node's CPU use was 90% or more of its allocatable CPU;
- otherwise neither. That is reported as such, without a profile to say what did bind.

Also reported per level, besides E3's fields:
- CPU-seconds per finished task: the CPU time of the API, worker, mock and PgBouncer pods over the level's load window, divided by the tasks that finished;
- each node's CPU use as a share of its allocatable CPU.

A level's load window runs from the driver creating its load Job to the driver reading the Job's log, as recorded in `steps.log`.

**Stop rules.** The run starts on 2026-12-19 at about 03:00Z. If it has not finished by 05:45Z, it is stopped and the finished levels are kept. Deletion starts by 06:00Z, and everything is deleted and checked by 06:30Z. Any levels left over then run on a new cluster with the same setup in a second slot, 10:00 to 14:00Z, with a 13:15Z stop; the results say which levels ran on which cluster.

### E4 (optional): a real model

A few dozen tasks at 4–8 clients on `deepseek-v4-flash-0731`, reporting time to proposal and cost only. Spend is capped at $1.

## Pass criteria

E1 and E2 pass only if every one of these holds:

- 0 duplicate writes;
- 0 unauthorized writes;
- 0 wrong outcomes;
- 0 lost tasks.

A run is not counted as evidence, and fails, if:

- an E1 phase has fewer than 10 † interrupted dispatches (it is rerun with a higher kill rate);
- an E1 `sigkill` or `force-delete` phase has no verified kill, or a kill that did not verify;
- E2 completed fewer rollouts than planned, or a rollout failed;
- the load generator submitted fewer tasks than requested.

A failure is debugged to its root cause and fixed with a failing test first. The experiment is then rerun, and this document keeps both results.

E3 has no pass criterion. Whatever it measures is reported.

## Known limits

- The Jira is the mock: no real index lag or rate limits.
- The model is scripted, so the time to proposal is lockkeeper's own overhead, not a model's.
- The mock and the database are never killed. Neither are the nodes: pods die, machines do not.
- Times recorded by the load generator come from one clock. Kill times come from the machine that runs the driver, so the "awaiting approval at a kill" count assumes those clocks agree to within a fraction of a second.
- A submit whose response is lost creates no retry. A client that retried would create a second task: submits have no idempotency key.
- On kind, every node is a container in one Docker VM, so the rehearsal's fit check and its timings say little about a real cluster.

## Running it

Everything goes through `python -m lockkeeper.cluster.driver`. Each command writes its artifacts under `--out` and appends each step, with UTC times, to `steps.log`. Secrets are generated in the cluster or read from a file and never written there.

```bash
python -m lockkeeper.cluster.driver fit --target doks --out out/
python -m lockkeeper.cluster.driver experiment smoke --target doks --image REF --dsn-file DSN --pull-secret-file AUTH.json --out out/
python -m lockkeeper.cluster.driver experiment e1 --target doks --image REF --dsn-file DSN --pull-secret-file AUTH.json --out out/
python -m lockkeeper.cluster.driver experiment e2 --target doks --image REF --dsn-file DSN --pull-secret-file AUTH.json --out out/
python -m lockkeeper.cluster.driver experiment e3 --target doks --image REF --dsn-file DSN --pull-secret-file AUTH.json --out out/
```

E3b uses the `doks-cpu` target, with the CPU sampler started first. `RUN_PID` is the process ID of the script that runs the driver commands below, so the sampler stops when that script ends:

```bash
python -m lockkeeper.cluster.cpusample --out out/cpu --max-s 14400 --until-pid RUN_PID
python -m lockkeeper.cluster.driver fit --target doks-cpu --out out/
python -m lockkeeper.cluster.driver experiment smoke --target doks-cpu --image REF --dsn-file DSN --pull-secret-file AUTH.json --out out/
python -m lockkeeper.cluster.driver experiment e3 --target doks-cpu --image REF --dsn-file DSN --pull-secret-file AUTH.json --out out/
```

`DSN` is a file holding the managed database's own connection string, `postgresql://USER:PASSWORD@HOST:PORT/DBNAME?sslmode=require`. The driver splits it into the Secret `lockkeeper-upstream`, which PgBouncer reads, and the Secret `lockkeeper-db`, whose DSN points the application at `pgbouncer:5432`. `AUTH.json` is the Docker config JSON (`{"auths": {...}}`) that DigitalOcean's container registry returns. It is optional: when given, the driver stores it as the Secret `lockkeeper-pull` and makes it the image pull secret of the `default` ServiceAccount, so the Deployments and the driver's Jobs can pull the private image. Neither file is written under `--out`.

The parameters are the `PARAMS` block in `src/lockkeeper/cluster/driver.py`. Each phase directory holds `records.jsonl`, `summary.json`, `client_errors.json`, `expect.jsonl`, `audit.json`, `outcome.json`, `kills.jsonl` or `rollouts.jsonl`, and `collect/` (nodes, pods, events, restart counts and their change since the phase began, and kill-hook lines from worker logs). `experiment.json` lists every phase and marks any that did not run.

## Results

### Summary

One image serves every role (API, worker, mock Jira, load generator and audit). Manifests for kind and DigitalOcean Kubernetes are in [`deploy/k8s/`](../deploy/k8s/), and `python -m lockkeeper.cluster.driver` deploys, loads, kills and audits. The method and the pass criteria are above, and every result is below.

Measured on DigitalOcean Kubernetes on 2026-12-13, with E3 repeated on 2026-12-19: two c-4 nodes, Managed PostgreSQL behind PgBouncer, 3 workers and 2 API replicas, the mock Jira and a scripted model.

- **Worker kills.** Three phases of 600 tasks at 32 clients. 73 worker kills in all: 12 SIGKILLs, 49 forced pod deletions and 12 self-kills at the two crash points around a write. They interrupted 46 dispatched writes. Result: 0 duplicate writes, 0 unauthorized writes, 0 lost tasks.
- **Rolling deploys.** Three worker and three API rollouts under a 1200-task load lost no task, and the load saw no failed request. An earlier attempt, stopped by its load deadline before it was valid, saw one failed submit just after an API rollout.
- **Throughput.** With 3 workers, the system peaked at 0.48 tasks/s; with one client, a proposal took 3.7 s (p50). The application pods were CPU-bound on these nodes.
- **Throughput with higher CPU limits.** On 2026-12-19, E3 was repeated with the API and worker CPU limits raised to a node's 4 vCPUs and an image that ships compiled bytecode. Throughput stopped at 0.53 tasks/s with 3 workers and 0.29 with 1. At the 3-worker peak, one node ran at about 102% of its allocatable CPU and no pod was throttled. At the levels with 4 or more clients that finished, each task cost 11 to 15 CPU-seconds across the application pods. With two changes at once, the run does not say how much each contributed.

### Kind rehearsals

These runs test the procedure, not the claims. Kind ran one control-plane node and two worker nodes, all of them containers in one Docker VM on a laptop, so its fit check and its timings say little about a real cluster. Every rehearsal used the scripted model. The summaries are in `results/cluster-run/kind/`, one directory per rehearsal. The raw cluster dumps (pod and node JSON, events, step logs) are left out, and only rehearsal 5 keeps the per-task records.

In every phase of every rehearsal, the audit found 0 duplicate and 0 unauthorized writes.

#### Rehearsal 3 (commit 2446d77): failed

| Step | Result |
| --- | --- |
| fit | failed: no node was usable |
| smoke, E2, E3 | passed |
| E1 `sigkill` | 8 kills, none verified; 8 interrupted dispatches |
| E1 `force-delete` | 14 verified kills; 7 interrupted dispatches, under the minimum of 10 |
| E1 `hook` (p = 0.2, no cap) | 187 of 400 tasks submitted in 1800 s; 84 not finished at the audit, which failed |

Root causes, fixed in ae64bc8 and 47d5ee4:

- Fit ran before the kind workers were Ready. Fit was changed to wait for the Ready condition, which turned out to be only half the fix (see rehearsal 5).
- The SIGKILL check waited for the container's restart count, which the kubelet raises only after the CrashLoopBackOff delay, so no kill verified within 30 s. A kill is now verified by a new container ID.
- Each in-place crash doubles that pod's back-off, from 10 s up to 300 s. At p = 0.2 the hook kept every worker in long back-offs and starved the load. The hook now runs at p = 0.02 with at most 4 crashes per pod, and external kills are capped at 4 per pod.
- The driver applied the application together with the database and pooler, so the API and workers crashed three times at start and entered E1 already backing off. The driver now deploys the infrastructure first.

#### Rehearsal 4 (commit 2be94ca): failed

| Step | Result |
| --- | --- |
| fit, smoke, E2, E3 | passed |
| E1 `sigkill` | 12 verified kills; 2 interrupted dispatches: not evidence |
| E1 `force-delete` | 20 verified kills; 10 interrupted dispatches; audit failed with 1 lost task |
| E1 `hook` | passed: 15 interrupted dispatches, 600 of 600 tasks |

The lost task was approved 1.3 s before its worker was force-deleted. The mock holds no write for it. The task stayed `committing` with one dispatch open that was never reconciled. The database was gone by the time the task was examined, so the cause was traced through the code. A sluice run stops early, with work left, when its lease is too short to dispatch, when it misses the dispatch window, or when the approval is no longer valid at dispatch. It then releases its lease and returns. Lockkeeper found no timer and no live lease to wake the task for, so the queue parked the task's row, and nothing woke it again. Fix b92f49b: a run that stops with work outstanding, other than timers and approvals, and with no live lease runs again 1 s later. The audit now records each lost task's events, lease and queue row (f2b4f99, 3de7f4b), so a later loss can be read from the run itself.

Kills at random times seldom landed while a write was in flight, so `sigkill` interrupted only 2 dispatches. Kills are now aimed at a worker with a write in flight (dcc7959, c3ca8ba; see E1).

#### Rehearsal 5 (commit c3ca8ba): E1, E2 and E3 passed; fit failed

Fit found every node still tainted `node.kubernetes.io/not-ready`, although each one already reported Ready: Kubernetes removes that taint a few seconds after the node turns Ready, and fit waited for the Ready condition only. Rehearsal 4 had passed fit by timing. Fix ed86a83: fit also waits for the startup taints to clear. Rehearsal 6 reran fit and smoke at that commit, and both passed. Its nodes had already settled when fit first read them, so that run did not exercise the new wait; the unit tests do.

E1, 32 clients, 600 tasks per phase:

| Phase | Kills (verified, aimed) | Interrupted dispatches | Reconciled: found / absent | Dispatched again | Tasks | Duplicate | Unauthorized | Wrong | Lost | Time to proposal p50 / p95 / p99 (s) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `sigkill` | 12 (12, 12) | 17 | 16 / 1 | 1 | 600 / 600 | 0 | 0 | 0 | 0 | 9.5 / 14.9 / 75.3 |
| `force-delete` | 19 (19, 19) | 17 | 17 / 0 | 0 | 600 / 600 | 0 | 0 | 0 | 0 | 10.5 / 12.7 / 13.4 |
| `hook` | 12 self-kills, 4 per pod | 14 | 9 / 5 | 5 | 600 / 600 | 0 | 0 | 0 | 0 | 10.9 / 15.7 / 79.6 |

Every aimed kill chose a pod with 1 to 4 writes in flight. The load generator saw 0 errors in every phase. The highest lease epoch any task reached was 3. The time to proposal here includes recovery from kills and is not comparable with E3.

E2: 6 of 6 rollouts finished with exit code 0. The worker rollouts took 19.2, 23.9 and 25.2 s, the API rollouts 17.3, 16.8 and 12.0 s. All 1200 tasks were submitted, the load generator saw 0 failed requests, and the audit passed: 0 duplicate, 0 unauthorized, 0 wrong, 0 lost. Two dispatches were interrupted; both were reconciled as absent and dispatched again.

E3, closed loop, scripted model, 0 errors at every level:

| Workers | Clients | Tasks | p50 (s) | p95 (s) | p99 (s) | Tasks/s |
| --- | --- | --- | --- | --- | --- | --- |
| 3 | 1 | 40 | 1.36 | 1.37 | 1.39 | 0.26 |
| 3 | 4 | 40 | 1.68 | 2.75 | 3.09 | 0.79 |
| 3 | 16 | 64 | 4.69 | 7.89 | 8.45 | 1.36 |
| 3 | 64 | 256 | 26.58 | 30.06 | 30.56 | 1.13 |
| 1 | 1 | 40 | 1.36 | 1.38 | 1.64 | 0.26 |
| 1 | 4 | 40 | 2.43 | 3.02 | 3.70 | 0.65 |
| 1 | 16 | 64 | 11.04 | 12.39 | 13.09 | 0.66 |
| 1 | 64 | 256 | 50.25 | 55.17 | 56.02 | 0.61 |

On kind, throughput stopped rising at about 1.1 to 1.4 tasks/s with 3 workers and about 0.6 with 1. Every node shared one Docker VM, so these are not capacity figures for a real cluster.

Rehearsal 5 met every pass criterion with the parameters marked †, so they were frozen unchanged for the DigitalOcean run.

### DigitalOcean Kubernetes

The measured run took place on 2026-12-13 in sfo2. It used DigitalOcean Kubernetes 1.37.2 (`1.37.2-do.1`) with two c-4 nodes and Managed PostgreSQL 17 (db-s-1vcpu-2gb, one node), with the scripted model throughout. The image was built from commit 653703a for linux/amd64 and pulled from a private DigitalOcean registry. The driver ran fit, smoke, E1, E2 and E3 at 653703a and the E2 rerun at 790694d; the image did not change. Everything was deleted after the run. The summaries, the per-task records, the run log and the CPU and PgBouncer samples are in `results/cluster-run/doks/run-1/`. The few readings taken by hand, with their commands and outputs, are in `observations.md` there.

In every phase, the audit found 0 duplicate and 0 unauthorized writes.

#### Fit and smoke

Each node had 3890m CPU and 6.26 GiB allocatable, of which DigitalOcean's own pods requested 512m and 582 MiB. The plan's 13 pods request 3800m and 3.88 GiB in all: 7 application pods (3 workers, 2 API pods, the mock and PgBouncer), one surge pod for each of the 4 Deployments during a rollout, and the load and audit Jobs. Fit placed them all. The smoke run finished 20 of 20 tasks, and its audit passed.

#### E1: passed

32 clients, 600 tasks per phase:

| Phase | Kills (verified, aimed) | Interrupted dispatches | Reconciled: found / absent | Dispatched again | Tasks | Duplicate | Unauthorized | Wrong | Lost | Time to proposal p50 / p95 / p99 (s) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `sigkill` | 12 (12, 9) | 16 | 15 / 1 | 1 | 600 / 600 | 0 | 0 | 0 | 0 | 32.6 / 41.7 / 114.8 |
| `force-delete` | 49 (49, 48) | 16 | 12 / 4 | 4 | 600 / 600 | 0 | 0 | 0 | 0 | 31.5 / 106.3 / 114.4 |
| `hook` | 12 self-kills, 4 per pod | 14 | 8 / 6 | 6 | 600 / 600 | 0 | 0 | 0 | 0 | 31.0 / 43.0 / 106.8 |

In the `sigkill` phase, 10 of the 12 kills came while at least one task was awaiting approval, 21 task-kill pairs in all. In the `force-delete` phase it was 46 of 49 kills and 134 pairs. A task counts from the moment its client saw the proposal until it posted a decision, so these are lower bounds. The driver that ran did not compute this count, although the protocol lists it. It was computed afterwards from each phase's `kills.jsonl` and `records.jsonl` with `awaiting_at_kills` in `driver.py`, which the driver now reports. The `hook` phase records no kill times, so it has no count.

The load generator saw 0 errors in every phase, and the highest lease epoch any task reached was 3. Each aimed kill chose a pod with 1 to 4 writes in flight. In three `sigkill` rounds no worker had a write in flight within 10 s, so the driver killed a random worker instead. The `force-delete` phase made 49 kills where kind made 19: the cap of 4 applies to each pod, every force-deleted pod is replaced by a new one, and the phase ran 1497 s instead of 532 s. The phases ran at 0.40 to 0.44 tasks/s, against 1.09 to 1.14 on kind, which is why the time to proposal is about three times kind's (see [Throughput](#throughput)).

#### E2, first run: not evidence

All 6 rollouts finished with exit code 0. The worker rollouts took 25.3, 20.9 and 20.9 s, the API rollouts 24.0, 23.9 and 23.8 s. The load ran at 0.48 tasks/s, though, and 1200 tasks at that rate need about 2500 s. The shared 1800 s load deadline stopped it at 933 of 1200 tasks. 906 of them were submitted and got a task ID, 1 submit failed, and 26 submits began in the last 1.2 s and were cut off by the deadline before a reply. Whether the server created those 26 is not recorded. Any it did create are missing from the expectations, but the duplicate and unauthorized checks still cover them, since they read every task in the store. Fewer tasks than requested make the run not evidence, and the audit failed on what the deadline left behind:

- 33 lost tasks. Each was waiting for an approval that its client had abandoned at the deadline: the last event is `ActionsPrepared`, there is no lease, and the queue row waits for a decision.
- 8 wrong outcomes: approved tasks with no write in the mock. Each of these tasks recorded its write as committed and finished. When the mock was read again eight minutes later, each write was there exactly once (see `observations.md`). The audit took its snapshot of the mock first and read task lifecycles afterwards, and these tasks finished in between.

One submit failed with a connection error, 6 s after the last API rollout finished. The load generator does not retry a submit, and its records do not say which error it was.

Fixes: 66188e8 gives E2 its own 3600 s load deadline. 790694d makes the audit read lifecycles before it takes the snapshot, so a task read as finished always has its write in the snapshot, and a task still running is reported as lost. Both were written test-first. The audit runs in the cluster image, so the rerun's audit still used the old order. Its load ran to completion, so no task was in flight when the audit read.

#### E2 rerun: passed

All 6 rollouts finished with exit code 0. The worker rollouts took 19.7, 20.9 and 20.2 s, the API rollouts 23.8, 24.0 and 24.0 s. All 1200 tasks were submitted and finished, at 0.48 tasks/s, and the load generator saw 0 failed requests. The time to proposal was 31.6 / 37.2 / 40.0 s (p50 / p95 / p99). No dispatch was interrupted, and the highest lease epoch was 2.

The driver's audit Job hit its 240 s deadline and was killed before it reported. The audit reads every task in the store, and by then the store held about 4750. The same Job was created again by hand, with the same image, arguments and expectations and a 1200 s deadline. It ran for 295 s, by the Job's recorded start and completion times (see `observations.md`), and passed: 1200 of 1200 tasks terminal, 0 duplicate, 0 unauthorized, 0 wrong, 0 lost. Its result is `e2-rerun/e2/audit-long.json`. Fix 7e723d1 raises the driver's audit deadline to 900 s.

#### E3

Closed loop, scripted model:

| Workers | Clients | Tasks | p50 (s) | p95 (s) | p99 (s) | Tasks/s | Client errors |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 3 | 1 | 40 | 3.72 | 4.04 | 4.06 | 0.11 | 0 |
| 3 | 4 | 40 | 5.28 | 9.24 | 9.26 | 0.30 | 0 |
| 3 | 16 | 64 | 14.24 | 22.06 | 23.16 | 0.47 | 0 |
| 3 | 64 | 256 | 63.09 | 70.93 | 73.00 | 0.48 | 0 |
| 1 | 1 | 40 | 3.46 | 3.75 | 4.03 | 0.12 | 0 |
| 1 | 4 | 40 | 8.95 | 9.49 | 11.73 | 0.20 | 0 |
| 1 | 16 | 64 | 39.08 | 41.39 | 41.55 | 0.20 | 0 |
| 1 | 64 | 256 | 162.55 | 198.63 | 217.75 | 0.06 | 206 |

With 3 workers, throughput stopped rising at about 0.48 tasks/s, against 1.1 to 1.4 on kind. With 1 worker it stopped at about 0.20, against 0.6 on kind. A single client waited 3.5 to 3.7 s for a proposal, against 1.36 s on kind.

The last level, 1 worker and 64 clients, overloaded the worker. Its percentiles cover the 192 tasks that reached a proposal. 50 tasks finished. The clients gave up on 127 tasks at the 300 s per-task deadline and on 79 at the level's 900 s deadline. The audit found 0 duplicate and 0 unauthorized writes, 64 unfinished tasks and 30 wrong outcomes. Of the unfinished tasks, 40 were waiting for approvals their clients had abandoned, and 24 were still researching. The 30 wrong outcomes had the same cause as in E2's first run: each task recorded its write as committed, and its write was in the mock exactly once when read again (see `observations.md`).

#### Throughput

The driver does not measure where the time goes. Alongside the run, each pod's cgroup CPU counters were read every 60 s, starting at 17:42Z, about 22 minutes into E1. They are in `cpu_stat.jsonl`. "Throttled" below is the share of the 100 ms scheduling periods in which a pod hit its CPU limit, for the most-throttled pod of its kind. `results/cluster-run/doks/cpu_table.py` prints the per-pod figures behind each row, and `observations.md` gives each window's start and end:

| Window | Worker cores per pod (limit 2) | Worker throttled | API cores per pod (limit 1) | API throttled | PgBouncer cores (limit 0.5), throttled |
| --- | --- | --- | --- | --- | --- |
| E1, from 17:42Z | about 1.4, up to 1.97 | 85% | 0.69 to 0.73 | 44% | 0.11, 0% |
| E2, first run | 1.43 to 1.87 | 85% | 0.58 to 0.87 | 74% | 0.12, 0% |
| E3, 3 workers | 0.80 to 0.97 | 38% | 0.29 to 0.39 | 40% | 0.08, 0% |
| E3, 1 worker | 1.45 | 60% | 0.48 to 0.50 | 54% | 0.08, 0% |
| E2 rerun | 1.26 to 1.81 | 85% | 0.61 to 0.88 | 77% | 0.12, 0% |

- Busy workers used about 1.4 cores each, and some reached their 2-CPU limit. In E2's first run the three workers together used 4.7 cores at 0.48 tasks/s: about 10 CPU-seconds of worker time per task, with a model that does no inference.
- PgBouncer's own statistics, sampled each minute from 20:09Z to the end (`pgbouncer_stats.log`), showed an average wait for a server connection of 0 to 5 µs and an average query time of 0.6 to 1.5 ms. One reading taken by hand during E1, at 17:41Z, showed 0 µs and 1.6 ms (see `observations.md`).
- The image shipped no compiled bytecode, and its site-packages is not writable by the runtime user. Every Python process therefore compiled each module it imported, including the tool server that every task run starts. In a worker pod of the measured image on a c-4 node, importing the tool server took 3.0 s of CPU (mean of 5). On the laptop's Docker VM the same import took 0.98 s from an image without bytecode and 0.63 s from one with it. The script and its outputs are in `observations.md`. Commit 7176770 compiles bytecode into the image, and CI now checks for it. Its effect on the cluster's throughput was not measured.

So on c-4 under these limits, the application pods ran out of CPU, and neither the database nor the pooler was the bottleneck. Beyond the tool-server import, the part of a task that costs the CPU was not profiled.

#### Limits of this run

- One run, on one day, in one region, with the mock Jira and the scripted model. Pods were killed; nodes, the database and the mock were not.
- The throughput and time-to-proposal figures hold for these CPU limits and this image. The image lacked bytecode, and the change that adds it was not measured on the cluster.
- The CPU counters cover E1 only from 17:42Z, and they are 60 s averages.
- The E2 rerun's audit was run by hand after the driver's Job timed out, with the same image, arguments and expectations.
- A few figures were read by hand rather than by the driver: the re-reads of the mock, the audit Job's run time, one PgBouncer reading and the import timings. `observations.md` gives each command and its output.
- The load generator keeps starting tasks until its total deadline, so a deadline can cut off submits that the server may still have created. In E2's first run that was 26 submits.

### E3b on DigitalOcean

The protocol was frozen in 555e7ee (pushed 02:23Z on 2026-12-19) and bdedf51 (02:32Z, the stop rules for the early start). The cluster was created at 02:33Z, and the run began at 02:45Z, a little before the "about 03:00Z" the stop rules give. It ran in sfo2 on DigitalOcean Kubernetes 1.37.2 (`1.37.2-do.3`, the same Kubernetes release as on 2026-12-13 with a newer DigitalOcean patch). There were two c-4 nodes with 3890m allocatable CPU each, and the database was Managed PostgreSQL 17 (db-s-1vcpu-2gb) behind PgBouncer.

Docker on the laptop was not working, so the image was built inside the cluster with kaniko from commit bdedf51 (`sha256:4795aae5…`). The bytecode check found bytecode for 548 of the 548 modules the tool server and the CLI import. The cluster was deleted at 03:47Z. The records, summaries, audits, CPU samples, step logs and pod placements are in `results/cluster-run/doks/run-2/`. The steps and readings taken by hand, including the script that ran the driver commands, are in `observations.md` there.

The first attempt stopped at smoke: PgBouncer could not reach the database. The database's trusted-source rule for the cluster had been added while the cluster was still provisioning, before its nodes existed. After the rule was applied again, together with rules for the two nodes' public addresses, a pod reached the database. Which of the two changes fixed it is not known. The API and worker pods were restarted, and the run started over from fit (`attempt-1/run.log`). No E3 level ran in the failed attempt.

Smoke finished 20 of 20 tasks (time to proposal p50 4.94 s), and its audit passed.

#### Results by level

Closed loop, scripted model, CPU limits of 4 on the API and worker pods. The 12-13 column is E3's throughput at the same level. All CPU figures come from `results/cluster-run/doks/e3b_table.py`, which uses two estimators:
- **Node CPU** is the rate between the samples taken inside the level's load window, which cover its middle. This is the reading that the protocol's "what binds" rule judges. It includes DigitalOcean's own pods. It can exceed 100%, because a c-4 node has 4 vCPUs and only 3.89 of them are allocatable.
- **CPU-seconds per finished task** is the API, worker, mock and PgBouncer pods' CPU time over the whole window, each counter interpolated to the window's ends, divided by the tasks that finished.

| Workers | Clients | Tasks | p50 (s) | p95 (s) | p99 (s) | Tasks/s | Tasks/s on 12-13 | Client errors | Node CPU inside the window, % of allocatable (3l8d9j / 3l8d9r) | CPU-s per finished task |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 3 | 1 | 40 | 3.45 | 3.92 | 4.01 | 0.119 | 0.113 | 0 | 11.2 / 31.9 | 11.2 |
| 3 | 4 | 40 | 4.78 | 6.38 | 6.97 | 0.324 | 0.301 | 0 | 28.8 / 88.0 | 11.4 |
| 3 | 16 | 64 | 14.23 | 18.46 | 19.75 | 0.531 | 0.468 | 0 | 84.0 / 102.1 | 12.3 |
| 3 | 64 | 256 | 61.64 | 68.81 | 70.31 | 0.493 | 0.476 | 0 | 99.0 / 103.0 | 14.1 |
| 1 | 1 | 40 | 3.70 | 4.04 | 4.15 | 0.114 | 0.116 | 0 | 29.5 / 6.5 | 9.5 |
| 1 | 4 | 40 | 5.60 | 6.40 | 9.82 | 0.295 | 0.202 | 0 | 89.8 / 12.4 | 11.7 |
| 1 | 16 | 64 | 28.36 | 30.52 | 31.16 | 0.271 | 0.198 | 0 | 92.7 / 29.4 | 15.4 |
| 1 | 64 | 256 | 129.72 | 135.20 | 137.81 | 0.213 | 0.055 | 64 | 99.1 / 76.8 | 28.3 |

Every level's audit found 0 duplicate and 0 unauthorized writes. Every level but the last also found 0 wrong outcomes and 0 lost tasks. No API or worker pod was throttled in more than 1 scheduling period in any level's window, out of 640 to 8711 periods per pod.

A first version of this table, in c3331fd, computed CPU-seconds per task differently. It multiplied the rate between the samples inside a window by the whole window's length. That leaves out the ramp-up and drain, when CPU is lower, so it gave figures up to 18% higher at the short levels: 13.5 instead of 11.4 at 3 workers and 4 clients. The protocol defines the figure as CPU time over the window, which the interpolation measures.

The samples carry the round's start time, truncated to the second, and each node is read within a few seconds of it. Over a window of 90 to 120 s, that makes a node's share uncertain by about one to two points. One reading, 103.0%, is above the 102.8% that 4 vCPUs allow, so the error is at least that large.

#### Ceilings

- **3 workers: 0.531 tasks/s, at 16 clients.** At 64 clients every task finished, with no client error, at 0.493 tasks/s, so throughput did not rise by 10%. Over the samples inside the 16-client window, one node ran at 102.1% of its allocatable CPU and the other at 84.0%, and no pod was throttled. By the protocol, a node binds. Over the whole window, ramp-up and drain included, the busier node averaged 89.3%. At 64 clients the samples inside the window put the two nodes at 99.0% and 103.0%.
- **1 worker: 0.295 tasks/s, at 4 clients.** At 16 clients every task finished at 0.271 tasks/s, below it. Over the samples inside the 4-client window the worker used 3.08 cores, its node ran at 89.8% of allocatable, and the worker was throttled in 1 of 1194 periods. That is just under the protocol's 90%, though the timing error above means 89.8% cannot be told apart from 90%. By the rule as written, neither a pod limit nor a node binds, and what did bind was not measured.

On 2026-12-13, E3 stopped at 0.476 tasks/s with 3 workers and 0.202 with 1. E3b differs from E3 in two ways, the CPU limits and the image, so neither change gets the credit for the difference.

At E3's 3-worker peak, one node held two workers and an API pod. Those three application pods used 1.520, 1.516 and 0.678 cores (3.71 of the node's 3.89 allocatable cores, before DigitalOcean's own pods), by the rate between the samples inside the 64-client level's span from first submit to last final event. Over the whole span, the figure is 3.59 (`e3b_table.py --run-1 e3w3n64`). The protocol's motivation gave 3.72, from adding rounded figures, and named `cpu_table.py`, which prints only whole-experiment windows.

With the limits raised, E3b's peak at 16 clients used 84.0% and 102.1% of the two nodes' allocatable CPU, all pods included. These figures describe two c-4 nodes, not lockkeeper on other hardware.

Across the levels with 4 or more clients that finished, each task cost 11.4 to 15.4 CPU-seconds of the application pods, and 12.3 and 11.7 at the 3- and 1-worker ceilings. The figure rose with load. It was measured on c-4 CPUs, and it includes the API's and workers' polling, which runs whether or not tasks arrive.

#### The overloaded level

With 1 worker and 64 clients, the level hit its 900 s deadline, as it did on 2026-12-13. 245 tasks reached a proposal and 192 finished before the load ended; the deadline cut off 64. The audit found 0 duplicate and 0 unauthorized writes, 55 unfinished tasks and 42 wrong outcomes. An unfinished task counts as lost. Because the audit reads lifecycles before it takes the mock's snapshot, a finished task always has its write in that snapshot. All 42 wrong outcomes were among the 55 unfinished tasks: approved tasks whose write had not landed yet.

At 03:47Z, under a minute after the driver read the audit's result, the same check was run again from a worker pod (`e3/e3w1n64/reread_lost.txt`). Of the 55 tasks, 44 were approved; each had since finished, and its write was in the mock exactly once. The other 11 were waiting for approvals their clients had abandoned, and none of them had written anything.

#### Limits of E3b

- One run, on one day, with the mock Jira and the scripted model. Two things changed from E3 (the CPU limits and the image), so the run does not say how much each contributed.
- CPU was sampled every 30 s, so a level's window holds 3 to 29 sample intervals, and the shortest levels rest on the fewest. Sample times are whole seconds at the start of each round (see above). The sampler has since been changed to keep the kubelet's own reading times.
- The node shares include DigitalOcean's own pods, and the CPU-seconds per task include idle polling. Neither was separated out.
- What bound the 1-worker ceiling was not measured: no profile was taken, and the worker's 4 task threads were not varied.
- The image was built with kaniko in the cluster, not with Docker. It used the same Dockerfile and commit, and the bytecode check passed.
