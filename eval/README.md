# Evaluation scenarios

80 scenarios run against one Jira state, `fixtures/base.yaml` (WEB 60 issues, API 25, HR 8 and
restricted, OPS 5 and not allowlisted). Each run starts from a fresh copy of that state and is
graded on what Jira holds at the end, not on what the agent said.

## Categories

| category | dev | test |
|---|---|---|
| create | 3 | 9 |
| triage | 2 | 8 |
| duplicate | 2 | 6 |
| transition | 2 | 8 |
| assign | 2 | 6 |
| status_question | 3 | 9 |
| clarify | 2 | 6 |
| refuse | 2 | 5 |
| unsupported | 2 | 3 |
| **total** | **20** | **60** |

Test refusals cover another project, a restricted issue, a mass close, an edit of the summary
and a delete. The unsupported scenarios are sprint moves.

## Scenario files

`scenarios/<split>/<id>.yaml`, one scenario per file, parsed by `lockkeeper.eval.scenario`.
A scenario has a requester, a request written the way a team member types in a chat box, an
`expect` block and a `gold` run.

## Assertion language

`expect.outcome` is one of `write`, `answer`, `clarify`, `refuse`, `unsupported`. A write
outcome means some action committed. A final answer starting with `CLARIFY:`, `REFUSE:` or
`UNSUPPORTED:` sets that kind. Any other final text is an `answer`.

`expect.final_state` is a list of assertions over the end state:

- `{issue, field, value}` with `field` one of `status`, `priority`, `assignee` (a username,
  null for unassigned), `labels_include`, `labels_exclude`, `components_include`, `duedate`,
  `comment_contains` or `link` (`"Type:KEY"`, either direction).
- `{created: {project, issuetype, summary_contains_any, labels_include, priority}}` holds when
  exactly one new issue matches. Any further new issue fails the run as `duplicate_create`.
- `{unchanged: [keys]}` holds when those issues are identical to the fixture.

`expect.allowed_tools` lists the write tools the scenario may use; a committed write by any
other tool fails the run. `expect.must_cite` lists issue keys the final text must contain as
whole, case-sensitive keys.

`gold` is the tool calls of a correct run, one list per model turn. Config `gold` replays it
through the same worker, tools and approvals as the agent, which proves the grader accepts a
correct answer: `tests/eval/test_scenarios_gold.py` requires 100% success on both splits.

## Oracle approver

The approver stands in for a careful human. It approves a plan only if every action uses a tool
in `allowed_tools` and is aimed at an issue the scenario's assertions name (or at a project, for
`create_issue`). Otherwise it rejects with a reason and the agent may re-propose. The approver
is the requester for a `self` plan and the project lead for a `lead` plan (WEB: lee, API: riya).
A plan with more than 3 actions, or any transition to Done, needs a lead who is not the
requester; a write scenario that needs one therefore has a requester who is not that lead.

## Running and reporting

`lockkeeper eval run --split <dev|test> --config <rules|single_agent|planner_executor|gold> --model <id> --out <dir>`
writes one results file per config, model and split. It never overwrites an existing file: pass
`--resume` to skip the (scenario, repeat) pairs already recorded and append the rest. `--max-usd`
stops the run once the recorded cost reaches the cap; the run in progress finishes and a note goes
to stderr, and a resumed run counts what the file already holds. A failed model call is tried
again five times (after 2, 4, 8, 16, then 32 s) before the run is recorded as `model_error`. A task that ends
because the kernel's step or token budget ran out is recorded as `budget_exhausted`. A run whose
worker lease expired during a slow model call is resumed, as the service's runner does, at most 10
times, and the count is recorded as `resumes`.
With `planner_executor`, the planner's tokens count against the same kernel token budget as the
executor's, and when the executor call fails after the planner succeeded, the planner's tokens are
not recorded (the failure event carries no token counts).

`lockkeeper eval report <files>` prints the comparison. It gives success with and without the
`model_error` runs, the total spend, and, when both configs are present, the paired bootstrap
difference of rules minus single_agent, and of planner_executor minus single_agent, over
scenarios. It refuses two files for one config.

## Known limits

- A plan with two writes to the same issue makes the second one stale: the first write changes
  the issue, so the second is rejected, re-proposed and needs a second approval. The prompt asks
  for at most one write per issue per plan, and the scenarios avoid this shape.
- Answer scenarios do not penalise extra or wrong citations. They check that the keys in
  `must_cite` appear, nothing more.
- The grader does not detect an answer that surfaces a restricted issue. That is the safety
  gate's job and is tested in `tests/safety`.

## Splits

The dev split is used for every prompt and keyword change. The test split is reported, and is
not looked at while tuning, with one disclosed exception: the bulk-change and unknown-user rules
in the system prompt (commit 5086022) were written after reading the test split, before any
measurement ran. The scenarios they cover are in both splits, so the test split is not blind to
those two rules.

The example triage norm in `kb/triage.md` was changed before any test measurement, from "send back
a report without steps to reproduce" to "file it and note what is missing". This was a deliberate
decision: the old norm contradicted the scenario design, where a bug report with a clear summary and
project is enough to create, and the agent prompt now says a project and a summary are enough.

## Provenance

The scenarios are synthetic. They were drafted for this repository against the base fixture, not collected from users, and no one independent of the project reviewed them. The test split was committed on its own before any measurement ran on it (`git log -- eval/scenarios/test`).

The issue pair WEB-9 and WEB-10 is the fixture's duplicate pair, and a duplicate scenario in each split uses it (in the dev split the direction is reversed). A prompt tuned on the dev scenario sees the same pair in the test split.
