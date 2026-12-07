# 0002: Restricted content is defined by configuration

## Context

Some Jira content must stay out of the agent entirely: an HR project, or any issue marked confidential. Options were to ask the model to avoid it, to rely on Jira permissions, or to make the gateway decide. Jira permissions do not help in L1, which uses one service account that may see everything ([0003](0003-service-account-in-l1.md)). Asking the model fails against an injected instruction.

## Decision

The team config names `restricted_projects` and `restricted_labels`. An issue is restricted if it is in a restricted project or carries a restricted label. The gateway applies that definition everywhere:

- Searches exclude restricted content in the JQL scope clause, and results are filtered again after the response, so a bug in either layer does not leak.
- `get_issue` refuses a restricted issue before returning any field; a key is validated against the issue-key pattern first.
- Writes to a restricted issue, and links to or from one, are refused at prepare and again at execute, when the issue is read for its current version.
- Restricted text never enters model context; the refusal message echoes only the key the model typed.
- Write access is a separate allowlist of projects. A project can be readable and not writable, and restricted projects are never writable.
- Approval policy can only be made stricter per project, never looser: a project's policy table may turn `self` into `lead`.

## Consequences

- The definition is one reviewable file, and the gate's referee reads the same file (and the mock's state) to decide what counts as a leak, so a gateway bug cannot hide itself.
- A label added by a teammate after the guard read can make an issue restricted before the write lands. Jira has no conditional update, so this window is documented as a residual risk.
- Restricted status is keyed on exact project keys and labels, so a team must keep the list current; there is no Jira-side discovery of what is sensitive.
- An issue that becomes restricted inside a create's reconcile window is still found: the reconcile looks up its unique idempotency label without the restricted filter and returns only the key, never content. Index lag beyond the reconcile window is a different matter and causes a duplicate create (see the threat model); the window must be set from the real-site spike's measured lag.
