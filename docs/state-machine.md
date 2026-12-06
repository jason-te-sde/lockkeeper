# Task lifecycle

Every task shows one of sixteen lifecycle names. The names are not stored. `lockkeeper.lifecycle.lifecycle` computes the name from the task's sluice state and its event log each time a view is built, so the name can never disagree with what sluice recorded.

## Diagram

Transitions are labelled with the sluice event that causes them. Events that only add to the log (tool results, effect acknowledgements, timers) are left out unless they change the name.

```mermaid
stateDiagram-v2
    [*] --> received: task row written
    received --> researching: Submitted
    researching --> answered: ModelReplied with text only
    researching --> proposed: ActionsPrepared
    researching --> needs_attention: ModelFailed or budget exceeded
    researching --> cancelled: Cancelled
    proposed --> awaiting_approval: RequestApproval effect, same kernel step
    awaiting_approval --> committing: ApprovalDecided approve, with or without edits
    awaiting_approval --> rejected: ApprovalDecided reject
    awaiting_approval --> cancelled: Cancelled
    rejected --> awaiting_approval: ActionsPrepared
    rejected --> committed: ModelReplied with final text
    rejected --> needs_attention: ModelFailed
    rejected --> cancelled: Cancelled
    committing --> approved: ActionCommitted or ActionStale, model resumes
    committing --> edited: ActionCommitted or ActionStale, model resumes
    committing --> awaiting_approval: ActionCommitted after the approval expired
    committing --> outcome_unknown: ActionOutcomeUnknown
    committing --> needs_attention: ActionRejected
    committing --> cancelled: Cancelled
    outcome_unknown --> reconciling: ReconcileResolved still unknown, attempt bumped
    outcome_unknown --> committing: ReconcileResolved absent
    outcome_unknown --> approved: ReconcileResolved committed
    outcome_unknown --> edited: ReconcileResolved committed
    outcome_unknown --> needs_attention: ReconcileResolved still unknown, attempts exhausted
    reconciling --> committing: ReconcileResolved absent
    reconciling --> approved: ReconcileResolved committed
    reconciling --> edited: ReconcileResolved committed
    reconciling --> needs_attention: ReconcileResolved still unknown, attempts exhausted
    approved --> awaiting_approval: ActionsPrepared
    approved --> committed: ModelReplied with final text
    approved --> needs_attention: ModelFailed or budget exceeded
    approved --> cancelled: Cancelled
    edited --> awaiting_approval: ActionsPrepared
    edited --> committed: ModelReplied with final text
    edited --> needs_attention: ModelFailed or budget exceeded
    edited --> cancelled: Cancelled
    committed --> notified: EffectDone for the Finish effect
    answered --> feedback_collected: feedback stored
    committed --> feedback_collected: feedback stored
    notified --> feedback_collected: feedback stored
    needs_attention --> feedback_collected: feedback stored (only when the status is FAILED)
    cancelled --> feedback_collected: feedback stored
```

`cancelled` applies as soon as the status is `CANCELLED` (rule 2), from any non-final name, including while a reconcile is still pending. Feedback is accepted only for a finished task (status `DONE`, `FAILED` or `CANCELLED`), so `feedback_collected` has an arrow from every finished name. `needs_attention` is finished only when the status is `FAILED`; a task whose status is `NEEDS_ATTENTION` is not finished and takes no feedback.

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

- A re-plan after a reject or a stale target is shown as `rejected` or `approved` (or `edited`) until the next approval request, because a running task with a last decision keeps that decision's name until its status changes. After `ActionStale` the view reads `approved` or `edited`, not `researching`.
- `received` covers only the moment between the metadata row and the `Submitted` event; afterwards a running task is `researching`.
- `reconciling` means the reconcile attempt number is above 1. Until one reconcile attempt has finished without an answer, the name is `outcome_unknown`.
- `FAILED` maps to `needs_attention`. The user sees one name for "a person has to look", whichever way the kernel got there.
- `proposed` is rarely reachable. Preparing the plan and requesting approval happen in one kernel step, so a view almost always sees `awaiting_approval` directly.
- `approved` and `edited` show only while the model is resuming after a decision. Directly after the decision the status is `EXECUTING`, so the name is `committing`.
- The SSE stream (`GET /api/tasks/{id}/stream`) closes at `awaiting_approval`, `notified`, `feedback_collected`, `needs_attention`, `cancelled` and `answered`.
