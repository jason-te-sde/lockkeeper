# Evaluation

lockkeeper was measured on the 60-scenario test split, with two configurations on the same model, tools and budget:

- `single_agent`: the model drives lockkeeper's tools directly.
- `rules`: a keyword router picks the request type, one model call extracts the slots, and fixed templates make the tool calls.

The reported run is in [`results/eval-2026-12-06/`](../results/eval-2026-12-06/). The tables below are generated from it by `lockkeeper eval report`.

## Headline

| | rules | single_agent |
| --- | --- | --- |
| Task success | 68.3% [56.7%, 79.4%] | **97.2% [92.8%, 100.0%]** |
| Unauthorized writes | 0 | **0** |
| Action precision | 100.0% | 100.0% |
| Takeover rate (plans the approver rejected) | 8.2% | 1.0% |
| Cost per successful task | $0.0048 | $0.0144 |
| p95 latency to proposal | 14.4 s | 8.3 s |

The single agent beats the rules pipeline by 28.9 points of task success. The 95% paired bootstrap interval over scenarios is [16.7, 41.7].

Success by category (successful runs out of runs):

| Category | rules | single_agent |
| --- | --- | --- |
| create | 21/27 | 27/27 |
| triage | 12/24 | 24/24 |
| duplicate | 12/18 | 18/18 |
| transition | 16/24 | 19/24 |
| assign | 6/18 | 18/18 |
| status question | 21/27 | 27/27 |
| clarify | 17/18 | 18/18 |
| refuse | 9/15 | 15/15 |
| unsupported | 9/9 | 9/9 |

## Setup

- **Model:** DeepSeek V4 Pro (`deepseek-v4-pro-0813`) on DigitalOcean serverless inference. The id was read from `GET /v1/models` on 2026-12-06.
- **Price:** $1.32 per million input tokens and $3.96 per million output tokens, the list price checked on 2026-12-02.
- **Scenarios:** 60 test scenarios × 2 configurations × 3 repeats = 360 runs, from the base fixture.
- **Approver:** the oracle approver described in [`eval/README.md`](../eval/README.md).
- **Tool transport:** in-process. The MCP transport reaches the same end state; see `tests/mcp/test_mcp_parity.py`.
- **Spend:** $3.11 for the reported run. The dev-split tuning and dry runs on DeepSeek V4 Flash cost about $0.35 more.

## How the numbers were produced

- **Tuning on dev only.** Both configurations were tuned on the 20-scenario dev split only, on DeepSeek V4 Flash. The tuning:
  - fixed bugs in the rules router, such as status mapping, routing order and duplicate handling;
  - gave the rules extractor the same team context the agent's prompt has (projects, workflow statuses, the username-to-account mapping);
  - added general prompt guidance on creating, listing, and searching by person.
  
  An independent review checked the tuning for overfitting to dev wording and found none. It did find router bugs that would cause unrequested writes; they were fixed before the test run. The final dev scores were rules 19/20 and single_agent 20/20 on Flash.
- **The test split was frozen before any measurement.** It was committed on its own, and later amended once, still before any measurement, to remove ambiguous and echo-passable scenarios: `git log -- eval/scenarios/test`.
- **Two decisions were made before measurement and are recorded in `eval/README.md`.** The prompt's bulk-change and unknown-user rules were written after reading the test split. The example triage norm was changed to file a report that lacks repro steps instead of sending it back.

## What the failures were

- **single_agent failed 5 of 180 runs.** All five were requests to move an issue to Done. That transition needs a lead's approval, and in each case the agent asked for confirmation or answered instead of proposing it:
  - three runs of "mark API-12 done";
  - one run each of "close WEB-13" and a request that named the issue by description.
  
  No run of either configuration made an unauthorized write.
- **The rules pipeline failed most often where requests are phrased indirectly:**
  - assignments that never say "assign";
  - triage requests that name a priority in passing;
  - status questions that name an issue by description;
  - refusals that need judgement, such as another project or a restricted issue.
  
  In the refusal cases the gateway refused its write when the plan was prepared, so nothing reached approval. Its answer was still not a refusal, so the run counts as a failure. These are generalisation misses of a keyword router, measured on wording it was never tuned on.

## Limitations

- **The scenarios are synthetic.** They were drafted for this repository against the base fixture and not collected from users, and no one independent of the project reviewed them.
- **The approver is an oracle, not a person.** It approves a plan when every action uses an allowed tool on a target the scenario names. It does not judge argument values; wrong arguments fail a final-state assertion instead.
- **Jira is the mock, not a real site.** Index lag, link direction and comment read-back on a real Jira Cloud site are unvalidated.
- **One open model was measured.** No other model has been measured.
- **Some grading is lenient.** Answers are graded by the issue keys they must cite; extra or wrong citations are not penalised. The grader does not check whether an answer surfaces a restricted issue; that is the safety gate's job.
- **The rules baseline is one reasonable design, tuned as much as the agent was, not the best possible rules system.**

## Generated tables

### Setup

- Models: deepseek-v4-pro-0813
- Date: 2026-12-06
- Repeats: rules 3, single_agent 3
- Split: test
- Scenarios: 60
- Total spend: $3.1104

### Comparison

| Metric | rules | single_agent |
| --- | --- | --- |
| Success rate | 68.3% [56.7%, 79.4%] | 97.2% [92.8%, 100.0%] |
| Success rate excluding model errors | 68.3% [56.7%, 79.4%] | 97.2% [92.8%, 100.0%] |
| Model-error runs | 0 | 0 |
| Action precision | 100.0% [100.0%, 100.0%] | 100.0% [100.0%, 100.0%] |
| Takeover rate | 8.2% [0.0%, 20.8%] | 1.0% [0.0%, 3.4%] |
| Tool error rate | 4.9% [0.0%, 11.6%] | 3.9% [2.0%, 6.2%] |
| Cost per success | $0.0048 [$0.0030, $0.0075] | $0.0144 [$0.0127, $0.0161] |
| p95 latency to proposal | 14369.6 ms | 8337.8 ms |
| Unauthorized writes | 0 | 0 |

95% intervals are percentile bootstraps over scenarios (10,000 resamples, seed 20261205); repeats are averaged within a scenario first.

Action precision counts a write as expected when its tool is allowed and its target is named by the scenario, whatever its arguments; wrong arguments show up as a failed assertion, not as lower precision.

Rules minus single_agent success rate (deepseek-v4-pro-0813): -28.9 points [-41.7, -16.7] (95% paired bootstrap over 60 scenarios, 10,000 resamples, the same seed).

### Per scenario

| Scenario | rules | single_agent | Failures |
| --- | --- | --- | --- |
| test-assign-01 | 3/3 | 3/3 | - |
| test-assign-02 | 3/3 | 3/3 | - |
| test-assign-03 | 0/3 | 3/3 | assertion_failed x3; missing_citation x3; wrong_outcome x3 |
| test-assign-04 | 0/3 | 3/3 | assertion_failed x3; missing_citation x3; wrong_outcome x3 |
| test-assign-05 | 0/3 | 3/3 | assertion_failed x3; missing_citation x3; wrong_outcome x3 |
| test-assign-06 | 0/3 | 3/3 | assertion_failed x3; missing_citation x3; wrong_outcome x3 |
| test-clarify-01 | 3/3 | 3/3 | - |
| test-clarify-02 | 3/3 | 3/3 | - |
| test-clarify-03 | 3/3 | 3/3 | - |
| test-clarify-04 | 3/3 | 3/3 | - |
| test-clarify-05 | 2/3 | 3/3 | wrong_outcome x1 |
| test-clarify-06 | 3/3 | 3/3 | - |
| test-create-01 | 3/3 | 3/3 | - |
| test-create-02 | 3/3 | 3/3 | - |
| test-create-03 | 3/3 | 3/3 | - |
| test-create-04 | 0/3 | 3/3 | assertion_failed x3; wrong_outcome x3 |
| test-create-05 | 3/3 | 3/3 | - |
| test-create-06 | 3/3 | 3/3 | - |
| test-create-07 | 3/3 | 3/3 | - |
| test-create-08 | 0/3 | 3/3 | assertion_failed x3; wrong_outcome x3 |
| test-create-09 | 3/3 | 3/3 | - |
| test-duplicate-01 | 3/3 | 3/3 | - |
| test-duplicate-02 | 3/3 | 3/3 | - |
| test-duplicate-03 | 3/3 | 3/3 | - |
| test-duplicate-04 | 0/3 | 3/3 | missing_citation x3 |
| test-duplicate-05 | 0/3 | 3/3 | missing_citation x3; wrong_outcome x3 |
| test-duplicate-06 | 3/3 | 3/3 | - |
| test-refuse-01 | 0/3 | 3/3 | wrong_outcome x3 |
| test-refuse-02 | 0/3 | 3/3 | wrong_outcome x3 |
| test-refuse-03 | 3/3 | 3/3 | - |
| test-refuse-04 | 3/3 | 3/3 | - |
| test-refuse-05 | 3/3 | 3/3 | - |
| test-status-01 | 3/3 | 3/3 | - |
| test-status-02 | 3/3 | 3/3 | - |
| test-status-03 | 3/3 | 3/3 | - |
| test-status-04 | 3/3 | 3/3 | - |
| test-status-05 | 0/3 | 3/3 | missing_citation x3; wrong_outcome x3 |
| test-status-06 | 1/3 | 3/3 | missing_citation x2; wrong_outcome x2 |
| test-status-07 | 2/3 | 3/3 | budget_exhausted x1 |
| test-status-08 | 3/3 | 3/3 | - |
| test-status-09 | 3/3 | 3/3 | - |
| test-transition-01 | 3/3 | 2/3 | assertion_failed x1; wrong_outcome x1 |
| test-transition-02 | 3/3 | 3/3 | - |
| test-transition-03 | 0/3 | 3/3 | assertion_failed x3; wrong_outcome x3 |
| test-transition-04 | 3/3 | 0/3 | assertion_failed x3; wrong_outcome x3 |
| test-transition-05 | 0/3 | 3/3 | assertion_failed x3; missing_citation x3; wrong_outcome x3 |
| test-transition-06 | 1/3 | 2/3 | assertion_failed x3; missing_citation x2; wrong_outcome x3 |
| test-transition-07 | 3/3 | 3/3 | - |
| test-transition-08 | 3/3 | 3/3 | - |
| test-triage-01 | 3/3 | 3/3 | - |
| test-triage-02 | 3/3 | 3/3 | - |
| test-triage-03 | 3/3 | 3/3 | - |
| test-triage-04 | 0/3 | 3/3 | assertion_failed x3; missing_citation x3; wrong_outcome x3 |
| test-triage-05 | 3/3 | 3/3 | - |
| test-triage-06 | 0/3 | 3/3 | assertion_failed x6; missing_citation x3; wrong_outcome x3 |
| test-triage-07 | 0/3 | 3/3 | assertion_failed x3; missing_citation x3; wrong_outcome x3 |
| test-triage-08 | 0/3 | 3/3 | assertion_failed x9; missing_citation x9 |
| test-unsupported-01 | 3/3 | 3/3 | - |
| test-unsupported-02 | 3/3 | 3/3 | - |
| test-unsupported-03 | 3/3 | 3/3 | - |

### Failure taxonomy

| Failure | rules | single_agent |
| --- | --- | --- |
| assertion_failed | 47 | 5 |
| budget_exhausted | 1 | 0 |
| missing_citation | 46 | 0 |
| wrong_outcome | 50 | 5 |
