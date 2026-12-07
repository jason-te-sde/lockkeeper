# 0003: One service account in L1, per-user OAuth later

## Context

The ideal is that a write runs with the approver's own Jira identity, so Jira's permissions, issue security and audit trail apply to the person who approved. That needs Atlassian OAuth 3LO with per-user delegated tokens, an app registration, token storage and refresh, and a real Jira site to test against. L1 has none of those: no real site has been validated, and the evaluation and the safety gate run against a mock.

## Decision

L1 authenticates to Jira with one service account: an API token, sent as Basic auth, read from the environment or a mode-0600 credentials file. The agent reads and writes as that one user.

Because Jira cannot tell people apart, lockkeeper's own policy is the only per-person check:

- logins come from a configured user list, each mapped to a Jira account id;
- `self` approval means the approver is the requester; `lead` approval means the approver leads every project the plan touches and is not the requester;
- the policy is checked when the approval is given and again at execution;
- the web login is a local dev login with no password, bound to `127.0.0.1`.

## Consequences

- Jira's own per-user permissions, issue security levels and attribution are not applied. Anything the service account can do is reachable if lockkeeper's checks are bypassed, which is why the allowlist and restricted rules sit in the gateway ([0001](0001-gateway-not-model.md)).
- Jira's audit log shows the service user for every write. lockkeeper's own task log records who requested and who approved.
- The dev login is not an authentication system and must not be exposed to a network.
- Moving to OAuth changes the credential source and which token a write uses; the gateway interface, policy and gate stay as they are, and the gate should be re-run against the new path.
