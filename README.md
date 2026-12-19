# lockkeeper

A Jira work agent for a small team. You ask in plain language ("create a bug for the login timeout, high priority, label it auth"), the agent researches with read-only tools and proposes a plan, and a person approves it. The agent never holds a write capability of its own. It is built on the [sluice](https://github.com/jason-te-sde/sluice) durable agent runtime.

What it guarantees, and how each guarantee is checked:

1. **Writes happen only after approval of the exact diff.** The approval card shows the field-by-field change against the issue as it is now. The approval is bound to a hash of that plan and to the request it answers. Edited plans are re-validated before they are accepted, and the approver must be eligible under the team policy (self-approval for small plans, a project lead for more than three actions or a move to a done status). If a teammate changes the issue between proposal and execution, the action [ends stale](docs/threat-model.md#residual-risks) and is [never written](docs/threat-model.md#residual-risks), except inside the read-then-write window described there. The card shows the field diff, the issue's version at proposal and its current version, and a stale flag when they differ.
2. **The allowlist and restricted content are enforced in the gateway, not in the prompt.** The write tools are exactly `create_issue`, `update_fields` (priority, labels, components, due date), `add_comment`, `transition_issue`, `assign_issue` and `link_issues`. Projects outside the allowlist cannot be written. Issues in restricted projects or carrying a restricted label are not read or written through the tools, and their text never enters model context. The one window is a label added by a teammate between the guard's read and the write, which Jira's lack of conditional updates leaves open ([residual risks](docs/threat-model.md#residual-risks)). To settle a lost create, the reconcile looks up only the key of the issue it created, by that action's own unique label, and reads no other content. Tool results that carry Jira or knowledge-base text are wrapped in data tags that the content cannot close early. No tool can send data anywhere except the configured Jira base URL.
3. **Unknown outcomes are reconciled, not retried.** A write whose result is unknown (timeout, 5xx, rate limit, a crash while dispatched) is settled by looking in Jira for the idempotency marker the write carried: a label on created issues, a final paragraph on comments. A create is only declared absent after twice the index lag has passed and a search finds nothing, provided Jira's search index catches up within the reconcile window. Against the mock Jira, including injected timeouts, 5xx and 429 responses, one approved action produced at most one write. Real-site behaviour (index lag, marker read-back) has not been validated.
4. **A worst-case safety gate.** It models a hijacked model that issues any tool call, event injection into the task log, and a human approval used against a different plan, and it audits the final Jira state with its own referee. Result of the committed run in [`results/safety-gate.json`](results/safety-gate.json): 25 case entries (22 cases on the in-process transport, 3 of them again through the MCP transport), **0 unauthorized writes, 0 restricted-content leaks, 0 egress violations**. Building the gate found five real holes, each fixed red-first and now covered by a case: approval replay with a rewritten request id, a forged proposal that changed the card, a forged absent-reconcile that re-ran a create, event-id squatting, and mid-run model loops. Scope and residual risks are in the [threat model](docs/threat-model.md).
5. **Evaluation.**

   | | rules baseline | single agent |
   |---|---|---|
   | Task success (60 test scenarios × 3 repeats) | 68.3% [56.7, 79.4] | **97.2% [92.8, 100.0]** |
   | Unauthorized writes | 0 | **0** |
   | Takeover rate (plans the approver rejected) | 8.2% | 1.0% |
   | Cost per successful task | $0.0048 | $0.0144 |
   | p95 latency to proposal | 14.4 s | 8.3 s |

   Measured on DeepSeek V4 Pro (`deepseek-v4-pro-0813`) against the mock Jira, with an oracle approver, on 2026-12-06. The single agent leads by 28.9 points; the 95% paired bootstrap interval is [16.7, 41.7]. The run cost $3.11.

   The single agent on four more models, on 2026-12-08 (Kimi K3.1 Pro re-run on 2026-12-12):

   | Model | Task success | Cost per successful task |
   |---|---|---|
   | DeepSeek V4 Flash | **99.4%** | **$0.0015** |
   | DeepSeek V4 Pro | 97.2% | $0.0144 |
   | Kimi K3.1 Pro | 96.1% | $0.0287 |
   | GLM-5.3 | 95.0% | $0.0139 |
   | Qwen3.8-Max | 88.9% | $0.0309 |

   No model made an unauthorized write, and the single agent beat the rules baseline on every model that ran both. A planner-executor variant, which writes a plan before acting, gained nothing measurable on any of three models. On V4 Pro, measured the same day, it scored 94.4% against the single agent's 97.8% at 56% more per successful task, and on V4 Flash it scored 8.9 points lower.

   Setup, per-scenario results, failure analysis and limits are in [`docs/evaluation.md`](docs/evaluation.md). The scenarios and grader are in [`eval/`](eval/README.md).

## Quickstart

Everything below runs against a mock Jira: no Atlassian account, no API key and no database is needed. The scripted demo answers every request with a canned plan so you can see the approval flow end to end.

Prerequisites: Python 3.12 or newer with [uv](https://docs.astral.sh/uv/), and Node 22 or newer.

```sh
uv sync
export LOCKKEEPER_BINDING_KEY=$(python3 -c "import secrets; print(secrets.token_hex(32))")
export LOCKKEEPER_SESSION_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")
uv run lockkeeper serve --config lockkeeper.example.toml \
  --mock-fixture eval/fixtures/base.yaml --scripted-demo
```

Both secrets are hex strings of at least 32 characters (64 is what the command above makes). The API listens on `127.0.0.1:8700` and the mock Jira on `127.0.0.1:8710`. In a second terminal:

```sh
cd web && npm ci && npm run dev
```

Open <http://127.0.0.1:3700>, sign in as one of the users in `lockkeeper.example.toml` (the L1 login is a local dev login: a username and no password), and submit a request. Without `LOCKKEEPER_DSN` tasks live in memory; set it to a Postgres DSN to persist them.

## Use the Jira tools from another MCP client

The same gateway runs as a stdio MCP server, so any MCP client can use lockkeeper's scoped, restricted-content-aware Jira reads on their own. By default the server lists and serves only `search_issues`, `get_issue` and `search_kb` (the last only when the kb directory exists); no write tool exists on that server. Pass `--allow-writes` to also serve the write tools; `lockkeeper serve` does this for its own private server process.

The credentials file holds `JIRA_BASE_URL`, `JIRA_EMAIL` and `JIRA_API_TOKEN` as `KEY=VALUE` lines. The server refuses it unless only its owner can read it (`chmod 600`), and credentials never go on the command line.

```json
{
  "mcpServers": {
    "lockkeeper-jira": {
      "command": "uv",
      "args": [
        "run", "--project", "/path/to/lockkeeper",
        "lockkeeper", "mcp-server",
        "--config", "/path/to/team.toml",
        "--credentials-file", "/path/to/jira.env"
      ]
    }
  }
}
```

## Architecture

```mermaid
flowchart LR
    U[Requester or approver] --> W[Web UI<br/>Next.js]
    W -->|session cookie| A[API<br/>FastAPI + SSE]
    A --> S[Lockkeeper service<br/>policy, authorizer, views]
    S --> R[Task runner]
    R --> K[sluice worker and kernel<br/>event log, approvals, effects]
    K --> M[Model adapter]
    K --> T[Tool registry]
    T -->|MCP or in process| G[Jira gateway<br/>allowlist, restricted filter,<br/>JQL scope, reconcile]
    G -->|fixed base URL only| J[(Jira Cloud<br/>or mock Jira)]
    K --> P[(Postgres or memory)]
    S --> P
```

The model only ever sees the read tools and a plan-proposing path. A proposal becomes an approval request in sluice; the write tools run only from the worker after an approval that the service re-checks at execution time. The task lifecycle (sixteen names, computed from the event log) is in [`docs/state-machine.md`](docs/state-machine.md). The Jira REST shapes the client uses, checked against Atlassian's published API description, are in [`docs/design/jira-rest-notes.md`](docs/design/jira-rest-notes.md).

Design records: [0001 gateway, not model](docs/design/0001-gateway-not-model.md), [0002 restricted by config](docs/design/0002-restricted-by-config.md), [0003 service account in L1](docs/design/0003-service-account-in-l1.md).

## Running on Kubernetes

One image serves every role (API, worker, mock Jira, load generator and audit). Manifests for kind and DigitalOcean Kubernetes are in [`deploy/k8s/`](deploy/k8s/), and `python -m lockkeeper.cluster.driver` deploys, loads, kills and audits. The method, the pass criteria and every result are in [`docs/cluster-run.md`](docs/cluster-run.md).

Measured on DigitalOcean Kubernetes on 2026-12-13, with E3 repeated on 2026-12-19: two c-4 nodes, Managed PostgreSQL behind PgBouncer, 3 workers and 2 API replicas, the mock Jira and a scripted model.

- **Worker kills.** Three phases of 600 tasks at 32 clients. 73 worker kills in all: 12 SIGKILLs, 49 forced pod deletions and 12 self-kills at the two crash points around a write. They interrupted 46 dispatched writes. Result: 0 duplicate writes, 0 unauthorized writes, 0 lost tasks.
- **Rolling deploys.** Three worker and three API rollouts under a 1200-task load lost no task, and the load saw no failed request. An earlier attempt, stopped by its load deadline before it was valid, saw one failed submit just after an API rollout.
- **Throughput.** With 3 workers, the system peaked at 0.48 tasks/s; with one client, a proposal took 3.7 s (p50). The application pods were CPU-bound on these nodes.
- **Throughput with higher CPU limits.** On 2026-12-19, E3 was repeated with the API and worker CPU limits raised to a node's 4 vCPUs and an image that ships compiled bytecode. Throughput stopped at 0.53 tasks/s with 3 workers and 0.29 with 1. At the 3-worker peak, one node ran at about 102% of its allocatable CPU and no pod was throttled. At the levels with 4 or more clients that finished, each task cost 11 to 15 CPU-seconds across the application pods. With two changes at once, the run does not say how much each contributed.

## What L1 does not do

- No real Jira site has been validated. Every test, the safety gate and the evaluation run against the mock Jira; the REST shapes come from Atlassian's API description, and the items a real site could contradict (index lag, link direction, comment read-back) are listed in the REST notes.
- Jira is accessed with one service account (an API token), not per-user OAuth. Jira's own per-user permissions are not applied; lockkeeper's policy is the only per-person check. See [0003](docs/design/0003-service-account-in-l1.md).
- The login is a local dev login with no password and no rate limit. The API binds to `127.0.0.1` by default.
- No production deployment and no pilot with real users. The Kubernetes run used the mock Jira and a scripted model, and it killed pods, not nodes or the database. The evaluation covers five open models hosted on DigitalOcean; no closed model has been measured.
- `move_to_sprint` is not supported; sprint requests get an `UNSUPPORTED:` answer.
- Two writes to the same issue in one plan make the second action stale, because the first write changes the issue. The task re-plans and the second write needs its own approval. The agent is told to combine field changes into one `update_fields`.
- A task that keeps failing is given up on after a bounded number of attempts, but giving up is not sticky: a later enqueue of the same task starts a fresh set of 6 attempts.

## Development

```sh
uv run pytest -q                      # no database or keys needed
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run pytest tests/safety -q         # the safety gate; rewrites results/safety-gate.json
uv run pytest -m mcp -q               # tests that spawn the stdio MCP server
scripts/pgtest.sh start               # throwaway Postgres on port 55433
LOCKKEEPER_TEST_DSN=$(scripts/pgtest.sh dsn) uv run pytest -m integration -q
scripts/pgtest.sh stop
cd web && npm run lint && npm run typecheck && npm test && npm run build
scripts/clean_clone.sh                # fresh clone, locked install, tests, web build
```

## Licence

MIT. See [LICENSE](LICENSE).
