# Task lifecycle

Every task shows one of sixteen lifecycle names. The names are not stored. `lockkeeper.lifecycle.lifecycle` computes the name from the task's sluice state and its event log each time a view is built, so the name can never disagree with what sluice recorded.

## Diagram

Transitions are labelled with the sluice event that causes them. Events that only add to the log (tool results, effect acknowledgements, timers) are left out unless they change the name.

```mermaid
stateDiagram-v2
    [*] --> received: Submitted
    received --> researching: Submitted folded, model turn starts
    researching --> researching: ModelReplied with read tool calls
    researching --> answered: ModelReplied with text only
    researching --> proposed: ActionsPrepared
    researching --> needs_attention: ModelFailed, budget exceeded
    proposed --> awaiting_approval: RequestApproval effect delivered
    awaiting_approval --> committing: ApprovalDecided approve
    awaiting_approval --> edited: ApprovalDecided approve with edits
    awaiting_approval --> rejected: ApprovalDecided reject
    awaiting_approval --> cancelled: Cancelled
    rejected --> researching: model re-proposes
    committing --> approved: ActionCommitted, model resumes
    committing --> edited: ActionCommitted, model resumes
    committing --> researching: ActionStale, model resumes
    committing --> outcome_unknown: ActionOutcomeUnknown
    committing --> needs_attention: ActionRejected
    committing --> cancelled: Cancelled
    outcome_unknown --> committing: ReconcileResolved absent, action runs again
    outcome_unknown --> approved: ReconcileResolved committed, model resumes
    outcome_unknown --> reconciling: ReconcileResolved still unknown, attempt bumped
    reconciling --> approved: ReconcileResolved committed, model resumes
    reconciling --> committing: ReconcileResolved absent
    reconciling --> needs_attention: ReconcileResolved still unknown, attempts exhausted
    approved --> committed: model reply with final text
    edited --> committed: model reply with final text
    committed --> notified: EffectDone for the Finish effect
    answered --> feedback_collected: feedback stored
    notified --> feedback_collected: feedback stored
    needs_attention --> feedback_collected: feedback stored
    cancelled --> feedback_collected: feedback stored
    notified --> [*]
    feedback_collected --> [*]
```

`cancelled` can also be reached from `outcome_unknown` and `reconciling` once the pending reconcile settles. Feedback is accepted after any finished task, so `feedback_collected` has an arrow from every terminal name; the diagram shows four of them.

## Names and their rules

`lifecycle()` tries the rules from the top; the first one that holds gives the name.

| # | Name | Rule | Notes |
| --- | --- | --- | --- |
| 1 | `feedback_collected` | the requester has stored feedback | beats everything else |
| 2 | `cancelled` | status is `CANCELLED` | |
| 3 | `needs_attention` | status is `NEEDS_ATTENTION` or `FAILED` | `FAILED` (model failure, token or step budget) has no name of its own and shows as `needs_attention` |
| 4 | `answered` | status is `DONE` and no `ActionsPrepared` event exists | a reply with no write: an answer, a clarifying question, a refusal |
| 5 | `notified` | status is `DONE`, a plan was proposed, and no `Finish` effect is still outstanding | the final notice was delivered |
| 6 | `committed` | status is `DONE`, a plan was proposed, and a `Finish` effect is still outstanding | the writes are done and the final notice is not yet delivered, so this is a short moment |
| 7 | `reconciling` | an action is `UNKNOWN` and its reconcile attempt number is greater than 1 | the first reconcile attempt ended without an answer and the kernel bumped the number |
| 8 | `outcome_unknown` | an action is `UNKNOWN` and its attempt number is 1 or less | Jira never answered the write; the first reconcile is pending or running |
| 9 | `committing` | status is `EXECUTING` | a write is being sent |
| 10 | `awaiting_approval` | status is `AWAITING_APPROVAL` | the card waits for a decision |
| 11 | `rejected` | status is `RUNNING` and the last `ApprovalDecided` is a rejection | the model is re-proposing |
| 12 | `edited` | status is `RUNNING` and the last `ApprovalDecided` approved with `modified` set | |
| 13 | `approved` | status is `RUNNING` and the last `ApprovalDecided` approved without edits | |
| 14 | `proposed` | an `ActionsPrepared` event came after the last decision (or there is none) | rarely visible: the kernel moves straight to `AWAITING_APPROVAL` in the same step |
| 15 | `researching` | status is `RUNNING` | the model is reading |
| 16 | `received` | anything else | the task exists and the first model turn has not started |

### Things to know

- `reconciling` means the reconcile attempt number is above 1. Until one reconcile attempt has finished without an answer, the name is `outcome_unknown`.
- `FAILED` maps to `needs_attention`. The user sees one name for "a person has to look", whichever way the kernel got there.
- `proposed` is rarely reachable. Preparing the plan and requesting approval happen in one kernel step, so a view almost always sees `awaiting_approval` directly.
- `approved` and `edited` show only while the model is resuming after a decision. Directly after the decision the status is `EXECUTING`, so the name is `committing`.
- The SSE stream (`GET /api/tasks/{id}/stream`) closes at `awaiting_approval`, `notified`, `feedback_collected`, `needs_attention`, `cancelled` and `answered`.
