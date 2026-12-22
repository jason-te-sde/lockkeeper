# lockkeeper

[![ci](https://github.com/jason-te-sde/lockkeeper/actions/workflows/ci.yml/badge.svg)](https://github.com/jason-te-sde/lockkeeper/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

lockkeeper is a Jira agent for small teams whose writes run only after a person approves the exact diff. You ask in plain language ("create a bug for the login timeout, high priority, label it auth"), the agent researches with read-only tools and proposes a plan, and a teammate approves it.

The model never holds a write capability. Writes go through a gateway that enforces the project allowlist and restricted content, and they run from a [sluice](https://github.com/jason-te-sde/sluice) worker only after an approval bound to a hash of the plan and the request it answers.

## Features

- Approval cards with a field-by-field diff against the issue as it is now. If the issue changed since the proposal, the action ends stale and is not written.
- Team approval policy: self-approval for small plans, a project lead for more than three actions or a move to a done status.
- Six write tools (`create_issue`, `update_fields`, `add_comment`, `transition_issue`, `assign_issue`, `link_issues`), only on allowlisted projects.
- Restricted projects and labels are filtered in the gateway. Their text never enters model context.
- A write whose outcome is unknown is settled by finding its idempotency marker in Jira, not by retrying.
- A stdio MCP server that gives other MCP clients the scoped Jira reads.
- Web UI (Next.js), FastAPI API with server-sent events, Postgres or in-memory storage.
- Kubernetes manifests for kind and DigitalOcean Kubernetes.

## Quick start

This runs against a mock Jira: no Atlassian account, API key or database is needed. The scripted demo answers every request with a canned plan, so you can see the approval flow end to end.

Requires Python 3.12 or newer with [uv](https://docs.astral.sh/uv/), and Node 22 or newer.

```sh
uv sync
export LOCKKEEPER_BINDING_KEY=$(python3 -c "import secrets; print(secrets.token_hex(32))")
export LOCKKEEPER_SESSION_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")
uv run lockkeeper serve --config lockkeeper.example.toml \
  --mock-fixture eval/fixtures/base.yaml --scripted-demo
```

Both secrets are hex strings of at least 32 characters. The API listens on `127.0.0.1:8700` and the mock Jira on `127.0.0.1:8710`. In a second terminal:

```sh
cd web && npm ci && npm run dev
```

Open <http://127.0.0.1:3700> and sign in as one of the users in `lockkeeper.example.toml`. The L1 login is a local dev login: a username and no password. Tasks live in memory unless `LOCKKEEPER_DSN` points at Postgres.

## Use from another MCP client

`lockkeeper mcp-server` serves `search_issues`, `get_issue` and, when the kb directory exists, `search_kb` over stdio. It serves no write tool unless you pass `--allow-writes`. The credentials file holds `JIRA_BASE_URL`, `JIRA_EMAIL` and `JIRA_API_TOKEN` as `KEY=VALUE` lines, and the server refuses it unless only its owner can read it (`chmod 600`).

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

## Results

The safety gate models a hijacked model that issues any tool call, events injected into the task log, and an approval used against a different plan, then audits the final Jira state. Its committed run ([`results/safety-gate.json`](results/safety-gate.json)) has 25 case entries with 0 unauthorized writes, 0 restricted-content leaks and 0 egress violations.

Evaluation on 60 synthetic test scenarios, 3 repeats each, against the mock Jira with an oracle approver:

| Model | Configuration | Task success | Cost per successful task |
| --- | --- | --- | --- |
| DeepSeek V4 Pro | rules baseline | 68.3% | $0.0048 |
| DeepSeek V4 Pro | single agent | 97.2% | $0.0144 |
| DeepSeek V4 Flash | single agent | 99.4% | $0.0015 |

No model made an unauthorized write. Five hosted open models and a planner-executor variant are compared in [evaluation](docs/evaluation.md).

On DigitalOcean Kubernetes (two c-4 nodes, Managed PostgreSQL behind PgBouncer, 3 workers, mock Jira, scripted model), 73 worker kills interrupted 46 dispatched writes and caused 0 duplicate writes, 0 unauthorized writes and 0 lost tasks. Rolling deploys under load lost no task. With CPU limits raised to a node's 4 vCPUs, throughput peaked at 0.53 tasks/s with 3 workers. Method and every result: [cluster run](docs/cluster-run.md).

## Documentation

- [Architecture](docs/architecture.md): guarantees, components, what L1 does not do
- [Threat model](docs/threat-model.md) and [task lifecycle](docs/state-machine.md)
- [Evaluation](docs/evaluation.md) and [scenarios and grader](eval/README.md)
- [Kubernetes run](docs/cluster-run.md)
- [Development](docs/development.md)
- Design records: [0001 gateway, not model](docs/design/0001-gateway-not-model.md), [0002 restricted by config](docs/design/0002-restricted-by-config.md), [0003 service account in L1](docs/design/0003-service-account-in-l1.md), [Jira REST notes](docs/design/jira-rest-notes.md)

## Limitations

- Not validated against a real Jira site. Tests, the safety gate and the evaluation use the mock Jira.
- Jira is accessed with one service account, not per-user OAuth, so Jira's per-user permissions are not applied.
- The login is a local dev login with no password. The API binds to `127.0.0.1` by default.
- No production deployment or pilot with real users. No closed model has been measured.
- `move_to_sprint` is not supported.

The full list is in [architecture](docs/architecture.md#what-l1-does-not-do).

## License

MIT. See [LICENSE](LICENSE).
