# Kind rehearsals

Rehearsal runs of the protocol in `docs/cluster-run.md` on kind: one control-plane node and two worker nodes, all containers in one Docker VM on a laptop, with the scripted model. They test the procedure, not the claims. The findings and fixes are in the Results section of `docs/cluster-run.md`.

| Directory | Commit | Experiments |
| --- | --- | --- |
| `rehearsal-3` | 2446d77 | fit, smoke, E1, E2, E3 |
| `rehearsal-4` | 2be94ca | fit, smoke, E1, E2, E3 |
| `rehearsal-5` | c3ca8ba | fit, smoke, E1, E2, E3 |
| `rehearsal-6` | ed86a83 | fit, smoke |

Each directory keeps `rehearsal.log`, `fit/fit.json`, and per experiment `experiment.json` and, per phase, `outcome.json`, `audit.json`, `summary.json`, `client_errors.json`, `kills.jsonl` or `rollouts.jsonl`, and `collect/restarts.json` and `collect/kill_lines.json`. Rehearsal 5 also keeps each phase's `records.jsonl`. The rest of what the driver writes (pod and node JSON, events, step logs, expectations) is left out for size.
