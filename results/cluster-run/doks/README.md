# DigitalOcean Kubernetes run

The measured run of the protocol in `docs/cluster-run.md`, on 2026-12-13 in sfo2: DigitalOcean Kubernetes 1.37.2 with two c-4 nodes, Managed PostgreSQL 17 (db-s-1vcpu-2gb) behind PgBouncer in the cluster, the scripted model and the mock Jira. The results and their limits are in the Results section of `docs/cluster-run.md`.

| Directory | Driver commit | Image commit | Experiments |
| --- | --- | --- | --- |
| `run-1` | 653703a | 653703a | fit, smoke, E1, E2, E3 |
| `run-1/e2-rerun` | 790694d | 653703a | E2 |
| `run-2` | bdedf51 | bdedf51 | fit, smoke, E3b (target `doks-cpu`) |

`run-1` keeps `run.log`, `fit/fit.json`, and per experiment `experiment.json` and, per phase, `outcome.json`, `audit.json`, `summary.json`, `client_errors.json`, `records.jsonl`, `kills.jsonl` or `rollouts.jsonl`, and `collect/restarts.json` and `collect/kill_lines.json`. The rest of what the driver writes (pod and node JSON, events, step logs, expectations) is left out for size.

These files come from outside the driver:

- `cpu_stat.jsonl`: each pod's cgroup CPU counters (`usage_usec`, `nr_periods`, `nr_throttled`, `throttled_usec`), read every 60 s with `kubectl exec` from 17:42Z to the end. The counters restart with each container.
- `pgbouncer_stats.log`: PgBouncer's own once-a-minute statistics lines from 20:09Z to the end. Its log rotates within minutes under this load, so earlier lines were gone.
- `e2-rerun/e2/audit-long.json`: the rerun's audit. The driver's audit Job hit its 240 s deadline, and the same Job was created again by hand with a 1200 s deadline. The driver's own `outcome.json` for the rerun records the timeout.
- `run-1/observations.md`: the readings taken by hand while the cluster was up, each with its command and output.
- `run-1/e3/e3w3n64/placement.json`: which node each running pod was on after level e3w3n64, with its CPU request and limit and each node's allocatable CPU and kubelet version. It was extracted on 2026-12-19 from the pod and node lists that the driver's collect step saved, which are not kept here.
- `cpu_table.py`: prints each pod's CPU use and throttling per window from `cpu_stat.jsonl`; the CPU table in `docs/cluster-run.md` summarizes its output.

`run-2` is the E3b run of 2026-12-19. It keeps `run.log`, `fit/`, `check_image.txt`, and, per phase, `outcome.json`, `audit.json`, `summary.json`, `client_errors.json`, `records.jsonl`, `collect/restarts.json` and a `placement.json` extracted from the driver's pod and node lists. It also keeps `e3/steps.log`, from which `e3b_table.py` takes each level's load window, and `cpu/cpu_samples.jsonl`, from `python -m lockkeeper.cluster.cpusample`. `build/` holds the in-cluster image build's log and digest, `attempt-1/run.log` the first attempt, which stopped at smoke, `sampler-dry-run/` the sampler's two rounds before the run, and `observations.md` the steps and readings taken by hand. In the step logs, the local path of the repository in `kubectl kustomize` commands is replaced by `<repo>`.

- `e3b_table.py`: prints, for each E3b level, each node's CPU as a share of allocatable (over the samples inside the load window, and over the whole window), the application pods' CPU-seconds per finished task (over the whole window), and each API and worker pod's cores and throttled periods. Run it with `uv run python` from the repository root. With `--run-1 LEVEL`, it prints each application pod's cores in a 2026-12-13 E3 level.
