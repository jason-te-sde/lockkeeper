# Readings and steps taken by hand

The driver and the CPU sampler wrote everything else in this directory. These steps and readings were taken by hand while the cluster was up. All times are UTC on 2026-12-19.

## Cluster

The cluster was created at 02:33:04 with DigitalOcean Kubernetes `1.37.2-do.3`, the newest 1.37 slug offered that day, with two `c-4` nodes in sfo2 and a non-HA control plane. Managed PostgreSQL 17 (`db-s-1vcpu-2gb`, one node) was created at 02:33:10 and the registry at 02:32:59. The nodes reported kubelet v1.37.2 and 3890m allocatable CPU (`e3/*/placement.json`). The cluster, database and registry were deleted at about 03:47:30, and the node droplets were gone by 03:51:33.

## Image

Docker on the laptop was not working, so the image was built inside the cluster by a kaniko Job (`gcr.io/kaniko-project/executor:v1.23.2`) from commit `bdedf5142542ce8f19d1ff8a89cf5ec6f70c8210` of the public repository, with the repository's Dockerfile. It was pushed as `lockkeeper:bdedf51` with digest `sha256:4795aae583ab17e40b8b0c7f68be91b4825e4746a5bb992a92b5103fa3a01cbf`. The build took 49 s (`build/`).

## The script that ran the driver

A shell script on the laptop drove the run and wrote `run.log`. It started the sampler in the background with `--interval 30`, `--max-s` set to the seconds left until 05:45:00 (the protocol's stop time), and `--until-pid` set to its own process ID. Then it ran these, each killed if still running at 05:45:00, stopping at the first that failed:

```
python -m lockkeeper.cluster.driver fit --target doks-cpu --out run/fit
python -m lockkeeper.cluster.driver experiment smoke --target doks-cpu --image IMAGE --dsn-file DSN --pull-secret-file AUTH --out run/smoke
(the bytecode check, below)
python -m lockkeeper.cluster.driver experiment e3 --target doks-cpu --image IMAGE --dsn-file DSN --pull-secret-file AUTH --out run/e3
```

The bytecode check ran the Python program from `scripts/check_image.sh` in a one-off pod instead of with Docker:

```
kubectl -n lockkeeper run check-image --rm -i --restart=Never --quiet --image=IMAGE \
  --env=PYTHONDONTWRITEBYTECODE=1 \
  --overrides='{"apiVersion":"v1","spec":{"imagePullSecrets":[{"name":"lockkeeper-pull"}]}}' \
  --command -- python -c "$SCRIPT"
```

Its output is `check_image.txt`.

## Sampler dry run, 02:43:49 to 02:44:04

Before the run, the sampler ran for two rounds 15 s apart (`sampler-dry-run/cpu_samples.jsonl`). Both rounds read both nodes and every pod from the kubelet summary API. The one failed read was `cpu.stat` in the kaniko build pod, whose image has no `cat`.

## First attempt: the database was unreachable

The first attempt's smoke failed at 02:50:40 (`attempt-1/run.log`): the API rollout timed out. PgBouncer's log showed every connection to the database failing with `connect failed` or `connect timeout`, so the API and worker pods could not log in and kept restarting.

The database's trusted sources held one rule, of type `k8s`, for the cluster, created at 02:39:39 while the cluster was still provisioning. The rule was applied again, together with two `ip_addr` rules for the nodes' public addresses. At 02:51:38 a pod opened a TCP connection to the database in 0.05 s. Which of the changes fixed it is not known.

The API and worker Deployments were then restarted (`kubectl rollout restart`), all their pods became Ready, and the run started over from fit.

## The last level's unfinished tasks, read again at 03:46:59

The driver read the audit of level e3w1n64 at 03:46:13. At 03:46:59 the lifecycle and the mock's record of each of its 55 unfinished tasks were read again from a worker pod with this script, which uses the audit's own functions (shown formatted; the code is as it ran):

```python
import json, os, sys
from pathlib import Path
from lockkeeper.cluster.audit import Expectation, _found, _lifecycle, fetch_mock, read_only_service
from lockkeeper.wiring import binding_key

svc = read_only_service(
    Path("/etc/lockkeeper/lockkeeper.toml"),
    os.environ["LOCKKEEPER_DSN"],
    binding_key(),
    "http://mock-jira:8710",
)
mock = fetch_mock("http://mock-jira:8710")
for raw in json.loads(sys.argv[1]):
    e = Expectation(raw["task_id"], raw["tag"], raw["kind"], raw["key"], raw["decision"])
    print(e.tag, e.decision, _lifecycle(svc, e.task_id), "found_now", _found(mock, e))
```

It ran as `kubectl -n lockkeeper exec -i deploy/lockkeeper-worker -- python - "$EXPECT"`, with the 55 tasks' expectations from `e3/e3w1n64/records.jsonl`. The output is `e3/e3w1n64/reread_lost.txt`. Counted by decision, lifecycle and writes found:

```
  44 approve notified 1
  11 none awaiting_approval 0
```
