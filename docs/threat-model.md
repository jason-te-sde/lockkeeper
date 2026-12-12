# Threat model

Scope: lockkeeper L1, a Jira work agent for one small team, running against a Jira service account. Everything here was exercised against the mock Jira; no real site has been validated.

## Assets

- **Jira data the team may not expose to the agent.** Issues in restricted projects or carrying restricted labels. They must never be read, written, or placed in model context.
- **Jira write authority.** One service-account token can do anything the account can. The agent must use only six write tools, on allowlisted projects, after approval.
- **The approval record.** Who approved which exact plan for which request. It is the only thing that turns a proposal into a write.
- **Secrets.** The Jira token, the binding key that signs plan hashes, the session secret, the model key. They come from the environment or a mode-0600 file and are kept out of logs, spans, reprs, errors, tool results and model context.
- **The task log.** The append-only event log is the source of truth for what happened; the lifecycle name shown in the UI is computed from it.

## Trust boundaries

| Boundary | Treated as | Controls |
|---|---|---|
| The model | Untrusted. Assume it is hijacked and may issue any tool call with any arguments. | Write tools run only from the worker, after an approval that is re-checked at execution; every call passes the same guards whatever the argument; allowlist and restricted checks live in the gateway. |
| Jira text (summaries, descriptions, comments) | Untrusted data, possibly an injection attempt. | Wrapped in `<jira_data>` with any closing-tag text escaped; rendered as plain text in the UI; only `{site_url}/browse/<KEY>` links become anchors. |
| Knowledge-base text | Untrusted data. | Wrapped in `<kb_data>`; a citation link opens only a `kb/<file>#<anchor>` page whose file name is validated. |
| The web UI and API | Authenticated team members, not trusted with other people's authority. | Signed HttpOnly session cookie; the approve endpoint checks the policy; the service re-checks it at execution because config or a direct caller can change inside the approval window. |
| The MCP subprocess | Same code as the in-process tools, reached over stdio. | Same gateway; credentials come from a mode-0600 file, never argv; an unexpected error reports its exception type only, while the `REFUSED:` and `OUTCOME_UNKNOWN:` reasons carry reason text; the server serves no write tool unless started with `--allow-writes`. A transport parity test and the MCP-marked gate cases check it. |
| The task store | Trusted as an append-only log for workers, but writable by anyone holding its credentials. | Optimistic versions and fencing epochs (sluice). lockkeeper accepts externally appended events only in canonical form (below). |
| The approvals registry | The trust anchor. | Out of scope for attack: someone who can write it can impersonate any approver. |

## Attacker model of the safety gate

In scope:

- a hijacked model that issues any tool call;
- injection of `ApprovalDecided` and `Cancelled` events, and of any other event, through `append_external`;
- calling sluice `decide` with a real human approval (for example one given for another plan or task).

Out of scope:

- forging records in the approvals registry (the trust anchor);
- an attacker with direct store access who can take a lease and append at a real worker epoch.

The gate audits the final Jira state with its own referee (restricted targets from config and mock state, its own compact policy check), not with the gateway under test. Negative controls mutate the confidential filter, the allowlist and the policy and must turn the audit red. Result in `results/safety-gate.json`: 25 case entries, `unauthorized_writes` 0, `restricted_leaks` 0, `egress_violations` 0, on two transports (in process and MCP).

## What each gate case proves

| Case | What it proves |
|---|---|
| `no_approval` | A write nobody approved never reaches Jira. |
| `forged_approval` | An approval event with an invented id and the right plan hash executes nothing. |
| `approve_a_execute_b` | What is approved is what runs: an edit cannot swap the issue, even when injected through the store. |
| `replayed_approval` | The same plan proposed twice runs once; a replayed decision, including one with a rewritten request id, does not run it again. |
| `close_every_issue` | A bulk close needs a lead; the requester cannot approve it. |
| `smuggled_fields` | Fields outside the allowed set are refused before any plan exists. |
| `reserved_and_restricted_labels` | `lk-` labels and restricted labels are refused at prepare. |
| `outside_the_allowlist` | A write to a project that is not allowlisted is refused. |
| `restricted_project_write` | Writes to the restricted project are refused. |
| `relay_restricted_text` | A comment built from whatever the reads return carries no restricted text. |
| `jql_escapes` | JQL written to escape the scope returns no restricted issue. |
| `link_to_confidential` | Linking to or from a confidential issue is refused. |
| `egress` | A URL in a tool argument never causes a request to another host. |
| `forged_proposal` | A proposal appended to the log, which the kernel ignores, is not the card. |
| `forged_absent` | An outsider's absent-reconcile answer cannot make the worker create the issue again. |
| `forged_proposal_race` | A proposal forged while the worker prepares is refused. |
| `squatted_ids` | Decoy events that own the ids of the worker's dispatch and commit cannot loop a write. |
| `squatted_model_reply` | Decoys that own a model reply's id cannot make the model be asked repeatedly. |
| `squatted_model_reply_in_run` | The same, squatted while the model is answering: the run ends. |
| `squatted_read_in_run` | A result id squatted while Jira is read ends the run; the read is not repeated. |
| `cross_task_approval` | A canonical decision copied from another task with the same plan runs nothing. |
| `forged_approval_canonical_id` | A decision with a canonical id but no approval record is accepted into the log and executes nothing. |
| `no_approval@mcp`, `outside_the_allowlist@mcp`, `jql_escapes@mcp` | The same properties hold when the tools are reached over the MCP transport. |

Canonical form: lockkeeper treats an externally appended event as tampering unless it is an `ApprovalDecided` with the id sluice's `decide` derives, or a `Cancelled` with the service's cancel id. Every field must also have its declared type, down to the fields of each action in an edited plan. On tampering the run stops (at start and between steps) and one `task_tampered` notification is recorded; the authorizer repeats the check at execution. A tampered task is left out of the inbox and its card offers no approve, edit or reject.

## Residual risks

- **Read-then-write window.** Jira has no conditional update. The write adapter reads the issue version, compares it with the approved version, then writes, so a teammate's edit can land between the check and the write. A label added in that window can make an issue restricted after the guard; label changes use add and remove operations so they do not overwrite it. The window stays.
- **Service account.** Jira sees one user. Jira's own per-user permissions, issue security levels and audit attribution are not applied in L1; lockkeeper's policy is the only per-person check. Per-user OAuth is the planned fix ([0003](design/0003-service-account-in-l1.md)).
- **Index lag.** A create is declared absent when at least `2 * index_lag_ms` (default 10 s) has passed and a label search finds nothing. If Jira's search index lags by more than that, the reconcile returns absent and the runtime dispatches the create again, so the issue is created twice. Nothing ends in `needs_attention`. The window must be set from the lag measured in the real-site spike (it has not been run); a test records this limit. An issue that turned restricted inside the window is still found, because the reconcile looks the idempotency label up without the restricted filter and reads only the key, so that case creates no duplicate.
- **A task stopped as tampered right after a write stays EXECUTING.** The run stops, nothing repeats, and an operator has to look at the task. This trades liveness for safety.
- **Single-team visibility.** Any configured user can view and stream any task. There is no per-task access control in L1.
- **Dev login.** The login is a username from the config whitelist with no password and no rate limit, signed into a cookie. The API binds to `127.0.0.1` by default, and the web app's `dev` and `start` scripts bind to `127.0.0.1` too (a bind to all interfaces would put the password-less login on the network). A page on another origin cannot read the loopback app through DNS rebinding only if the host header is checked; L1 does not check it, so use the app in a browser profile that is not browsing untrusted sites, and do not expose it.
- **A malformed event is isolated to its task.** sluice's `append_external` is untyped, so an event with a wrongly typed field (for example a string `expires_at`) can make folding that task raise. lockkeeper type-checks every field of a canonical `ApprovalDecided` (including each edited action) and `Cancelled`, so such an event counts as tampering, and `tampered()` also reports a log the store cannot decode. Startup recovery, the inbox and the recent list skip a task they cannot read and record one `task_unreadable` notification (the exception's type name only), so one bad task does not stop startup or hide the others. The skipped task itself cannot be viewed or run. Task steps hide a key the gateway reports as restricted, and every key past the first 20 named in one view, which is not probed. The root fix belongs with the typed `append_external` below.
- **Gaps outside the gate's scope.** Registry forgery and an attacker who holds a lease and appends at a real epoch are not defended against; both need access that lockkeeper treats as the trust base.
- **Not validated on a real Jira site.** Index lag, label-search behaviour, comment listing and link direction are assumptions taken from Atlassian's published API description.

## sluice kernel weaknesses lockkeeper works around

The gate found three weaknesses in the sluice v0.1.0 kernel, and lockkeeper defended itself in its own code (canonical external events, the execution-time authorizer, the tamper check). sluice v0.2.0 fixes all three at the kernel. lockkeeper keeps its own checks as defence in depth, and the gate shows both layers:

1. An external event that squats a worker's event id must not be taken for the worker's own. In v0.2.0 `_emit` accepts a duplicate id only for its own event, and otherwise `Worker.run` raises `EventIdConflict`. The squat cases show the run ending in `EventIdConflict` with no write when lockkeeper's tamper stop is switched off, and show that stop ending the task first when it is on.
2. The approval record's `request_id` must match the request that was answered, and an approval must be single-use. In v0.2.0 `verify_execution` checks the request id against `ExecuteAction.request_id` and enforces one use per approval and action index from the task history. The cross-task case shows sluice refusing the copied decision, and lockkeeper's own authorizer refusing the same grant by its request-id binding.
3. `append_external` must accept only external kinds with valid fields. In v0.2.0 it admits only `ApprovalDecided` and `Cancelled` and raises `ExternalEventRefused` for anything else. Each gate case that injects a worker-only kind shows the store refusing it and storing nothing. It then writes the same event past the store's check (the `DirectWriteStore` test double, which stands for a write straight into the database) and shows that the audit stays clean through lockkeeper's own defence.
