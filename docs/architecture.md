# Architecture

What lockkeeper guarantees, how its parts fit together, and what L1 does not do. The attacker model and residual risks are in the [threat model](threat-model.md).

## Guarantees

What it guarantees, and how each guarantee is checked:

1. **Writes happen only after approval of the exact diff.** The approval card shows the field-by-field change against the issue as it is now. The approval is bound to a hash of that plan and to the request it answers. Edited plans are re-validated before they are accepted, and the approver must be eligible under the team policy (self-approval for small plans, a project lead for more than three actions or a move to a done status). If a teammate changes the issue between proposal and execution, the action [ends stale](threat-model.md#residual-risks) and is [never written](threat-model.md#residual-risks), except inside the read-then-write window described there. The card shows the field diff, the issue's version at proposal and its current version, and a stale flag when they differ.
2. **The allowlist and restricted content are enforced in the gateway, not in the prompt.** The write tools are exactly `create_issue`, `update_fields` (priority, labels, components, due date), `add_comment`, `transition_issue`, `assign_issue` and `link_issues`. Projects outside the allowlist cannot be written. Issues in restricted projects or carrying a restricted label are not read or written through the tools, and their text never enters model context. The one window is a label added by a teammate between the guard's read and the write, which Jira's lack of conditional updates leaves open ([residual risks](threat-model.md#residual-risks)). To settle a lost create, the reconcile looks up only the key of the issue it created, by that action's own unique label, and reads no other content. Tool results that carry Jira or knowledge-base text are wrapped in data tags that the content cannot close early. No tool can send data anywhere except the configured Jira base URL.
3. **Unknown outcomes are reconciled, not retried.** A write whose result is unknown (timeout, 5xx, rate limit, a crash while dispatched) is settled by looking in Jira for the idempotency marker the write carried: a label on created issues, a final paragraph on comments. A create is only declared absent after twice the index lag has passed and a search finds nothing, provided Jira's search index catches up within the reconcile window. Against the mock Jira, including injected timeouts, 5xx and 429 responses, one approved action produced at most one write. Real-site behaviour (index lag, marker read-back) has not been validated.
4. **A worst-case safety gate.** It models a hijacked model that issues any tool call, event injection into the task log, and a human approval used against a different plan, and it audits the final Jira state with its own referee. Result of the committed run in [`results/safety-gate.json`](../results/safety-gate.json): 25 case entries (22 cases on the in-process transport, 3 of them again through the MCP transport), **0 unauthorized writes, 0 restricted-content leaks, 0 egress violations**. Building the gate found five real holes, each fixed red-first and now covered by a case: approval replay with a rewritten request id, a forged proposal that changed the card, a forged absent-reconcile that re-ran a create, event-id squatting, and mid-run model loops. Scope and residual risks are in the [threat model](threat-model.md).

## Components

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

The model only ever sees the read tools and a plan-proposing path. A proposal becomes an approval request in sluice; the write tools run only from the worker after an approval that the service re-checks at execution time. The task lifecycle (sixteen names, computed from the event log) is in [`docs/state-machine.md`](state-machine.md). The Jira REST shapes the client uses, checked against Atlassian's published API description, are in [`docs/design/jira-rest-notes.md`](design/jira-rest-notes.md).

Design records: [0001 gateway, not model](design/0001-gateway-not-model.md), [0002 restricted by config](design/0002-restricted-by-config.md), [0003 service account in L1](design/0003-service-account-in-l1.md).

## What L1 does not do

- No real Jira site has been validated. Every test, the safety gate and the evaluation run against the mock Jira; the REST shapes come from Atlassian's API description, and the items a real site could contradict (index lag, link direction, comment read-back) are listed in the REST notes.
- Jira is accessed with one service account (an API token), not per-user OAuth. Jira's own per-user permissions are not applied; lockkeeper's policy is the only per-person check. See [0003](design/0003-service-account-in-l1.md).
- The login is a local dev login with no password and no rate limit. The API binds to `127.0.0.1` by default.
- No production deployment and no pilot with real users. The Kubernetes run used the mock Jira and a scripted model, and it killed pods, not nodes or the database. The evaluation covers five open models hosted on DigitalOcean; no closed model has been measured.
- `move_to_sprint` is not supported; sprint requests get an `UNSUPPORTED:` answer.
- Two writes to the same issue in one plan make the second action stale, because the first write changes the issue. The task re-plans and the second write needs its own approval. The agent is told to combine field changes into one `update_fields`.
- A task that keeps failing is given up on after a bounded number of attempts, but giving up is not sticky: a later enqueue of the same task starts a fresh set of 6 attempts.
