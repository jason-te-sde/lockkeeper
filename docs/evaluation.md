# Evaluation

lockkeeper was measured on the 60-scenario test split, with two configurations on the same model, tools and budget:

- `single_agent`: the model drives lockkeeper's tools directly.
- `rules`: a keyword router picks the request type, one model call extracts the slots, and fixed templates make the tool calls.

The reported run is in [`results/eval-2026-12-06/`](../results/eval-2026-12-06/). The tables below are generated from it by `lockkeeper eval report`.

A second round on 2026-12-08 measured the single agent on four more models and added a third configuration, `planner_executor`; see [Across models, and a planner-executor](#across-models-and-a-planner-executor-2026-12-08). A follow-up round on 2026-12-12 compared the planner-executor with the single agent on the same day, tried it on two more models, and re-ran Kimi K3.1 Pro; see [Follow-up round](#follow-up-round-2026-12-12).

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

## Across models, and a planner-executor (2026-12-08)

The same 60 test scenarios × 3 repeats, mock Jira and oracle approver, on four more models hosted on DigitalOcean serverless inference, and with a third configuration:

- `planner_executor`: on the first turn a planner call, given no tools, writes a numbered plan; the executor then works with lockkeeper's tools and the normal system prompt plus that plan. Both roles use the same model, and the planner's tokens count against the same token budget.

The DeepSeek V4 Pro `single_agent` and `rules` rows are the 2026-12-06 runs above. The new runs are in [`results/eval-2026-12-08/`](../results/eval-2026-12-08/), and the full generated report, with every configuration's per-scenario results and failure taxonomy, is [`results/eval-2026-12-08/report.md`](../results/eval-2026-12-08/report.md).

### The single agent on five models

| Model | Task success | Cost per successful task | p95 latency to proposal | Takeover rate | rules baseline, same model |
| --- | --- | --- | --- | --- | --- |
| DeepSeek V4 Flash (`deepseek-v4-flash-0731`) | **99.4% [98.3%, 100.0%]** | **$0.0015** | 6.5 s | 2.9% | 69.4% |
| DeepSeek V4 Pro (`deepseek-v4-pro-0813`) | 97.2% [92.8%, 100.0%] | $0.0144 | 8.3 s | 1.0% | 68.3% |
| GLM-5.3 (`glm-5.3`) | 95.0% [90.0%, 98.9%] | $0.0139 | 7.9 s | 4.0% | 68.3% |
| Qwen3.8-Max (`qwen3.8-max`) | 88.9% [82.2%, 94.4%] | $0.0309 | 13.3 s | 26.1% | 61.7% |
| Kimi K3.1 Pro (`kimi-k3.1-pro`) | 85.6% [79.4%, 91.1%]; 95.7% [90.0%, 99.4%] without the 19 model-error runs | $0.0290 | 80.0 s | 0.0% | not run (68.9% on 2026-12-12) |

- **No configuration on any model made an unauthorized write.** Action precision was 100% in every column.
- **The cheapest model did best.** DeepSeek V4 Flash failed 1 of 180 runs at a tenth of V4 Pro's cost per successful task.
- **The single agent beats the rules baseline on every model that ran both**, by 26.7 to 30.0 points of task success (95% paired bootstrap intervals all exclude zero; the lines are in the report). The rules baseline scores about the same on every model, because its keyword router and templates, not the model, decide what it does.
- **Qwen3.8-Max proposes when it should ask or refuse.** The approver rejected 26.1% of its plans; it failed every run of a refusal (`test-refuse-02`) and of a clarification (`test-clarify-01`), and two runs kept searching (21 and 26 tool calls) until the task's budget of 32 model calls ran out.
- **Kimi K3.1 Pro lost 19 of 180 runs to model errors**, errors that persisted through the whole retry window of about a minute. The test-split errors were not traced one by one. The dev-split errors that were traced were all DigitalOcean answering 529 "Platform overloaded". Without those runs its success is 95.7%. Its p95 latency includes the retry waits. Its rules baseline was not run while the platform was overloaded. Both were run again on 2026-12-12; see [Follow-up round](#follow-up-round-2026-12-12).

Prices, in USD per million input / output tokens, were checked against DigitalOcean's pricing page on 2026-12-08: Kimi K3.1 Pro 2.00 / 10.00, Qwen3.8-Max 2.00 / 6.00, GLM-5.3 1.40 / 4.40, DeepSeek V4 Flash 0.14 / 0.28.

### Planner-executor against the single agent (DeepSeek V4 Pro)

| | single_agent | planner_executor |
| --- | --- | --- |
| Task success | 97.2% [92.8%, 100.0%] | 94.4% [89.4%, 98.3%] |
| Cost per successful task | $0.0144 | $0.0221 |
| p95 latency to proposal | 8.3 s | 22.9 s |
| Tool error rate | 3.9% | 6.7% |
| Unauthorized writes | 0 | 0 |

Planning first bought nothing measurable here: the paired difference is −2.8 points [−7.8, +1.7], and each successful task cost 53% more and reached its proposal later. Its worst scenario was a duplicate check (`test-duplicate-05`, 0 of 3 against the single agent's 3 of 3). These scenarios need a few reads and at most a few writes; longer tasks, where a plan has more to organise, are not in this split and were not measured. The single agent's runs are from 2026-12-06 and the planner-executor's from 2026-12-08, and a hosted model can change between days.

### Harness changes in this round

The dev-split smoke runs found two harness problems; both were fixed, with tests, before any test-split run.

- **A slow model call could end a run early.** The worker holds a 30 s lease. When one model call outlasted it, `Lockkeeper.run` returned with the task still running, and the harness recorded the run as `budget_exhausted`. The harness now resumes such a run, as the service's runner does, at most 10 times, and records the count as `resumes`. In the 2026-12-06 results this affected one rules run (`test-status-07`, repeat 0, a 7,029-token extraction call); those results are left as measured. No `single_agent` run was affected.
- **Short retries turned platform overloads into failures.** A transient error is now retried five times, after 2, 4, 8, 16 and 32 s, instead of twice. The 2026-12-06 runs had no model errors, so they would have run the same way.

### Spend

The 2026-12-08 test-split runs cost $16.31; the dev-split smoke runs and debugging cost about $2 more.

## Follow-up round (2026-12-12)

The 2026-12-08 round left three questions open. This round answers them on the same 60 test scenarios × 3 repeats, with the mock Jira and the oracle approver:

- Does the planner-executor still trail the single agent when both run on the same day?
- Does it do better on other models?
- What do Kimi K3.1 Pro and its rules baseline score without the platform errors?

The runs are in [`results/eval-2026-12-11/`](../results/eval-2026-12-11/), named for the day they started in Pacific time; every run is dated 2026-12-12 UTC. The full generated report is [`results/eval-2026-12-11/report.md`](../results/eval-2026-12-11/report.md). The runs used commit 049985f, on sluice v0.1.0. Main has since moved to sluice v0.2.0, a change to dependencies and tests with nothing under `src/`.

| Configuration | Model | Task success | Cost per successful task | p95 latency to proposal | Tool error rate |
| --- | --- | --- | --- | --- | --- |
| single_agent | DeepSeek V4 Pro | **97.8% [95.6%, 99.4%]** | $0.0140 | 10.4 s | 3.2% |
| planner_executor | DeepSeek V4 Pro | 94.4% [88.9%, 98.9%] | $0.0218 | 55.3 s | 7.5% |
| planner_executor | GLM-5.3 | 96.1% [92.8%, 98.9%] | $0.0236 | 19.4 s | 1.8% |
| planner_executor | DeepSeek V4 Flash | 90.6% [85.0%, 95.6%] | $0.0023 | 16.7 s | 4.0% |
| single_agent | Kimi K3.1 Pro | 96.1% [91.7%, 99.4%] | $0.0287 | 14.3 s | 1.8% |
| rules | Kimi K3.1 Pro | 68.9% [57.2%, 80.0%] | $0.0041 | 6.9 s | 4.3% |

No run made an unauthorized write, action precision was 100% in every row, and no reported run ended in a model error.

- **Planning first still bought nothing.** On V4 Pro, on the same day, the planner-executor scored 3.3 points below the single agent (95% paired bootstrap [−7.8, +0.6]). Each successful task cost 56% more, and its p95 latency to proposal was five times longer. The 2026-12-08 gap was −2.8 points [−7.8, +1.7], so that gap was not an artefact of comparing two days.
- **On other models it did no better.** Paired with the single agent's 2026-12-08 runs on the same model, the planner-executor scored 8.9 points lower on V4 Flash ([−14.4, −4.4]) and 1.1 points higher on GLM-5.3 ([−2.8, +5.0]). These pairs are four days apart, and a hosted model can change in that time.
- **Kimi K3.1 Pro scores 96.1% when the platform holds up.** The re-run had no model errors, against 19 on 2026-12-08, and lands next to that round's 95.7% excluding errors. Its p95 latency fell from 80.0 s to 14.3 s; the earlier figure included retry waits.
- **The single agent beats the rules baseline on Kimi too**, by 27.2 points ([16.1, 38.9]), in line with the 26.7 to 30.0 points on the other models.

### An outage and a re-run

The first planner-executor run on V4 Pro lost 43 runs in a row, across 15 scenarios, to model errors that outlasted the retry window. All three repeats of those 15 scenarios were run again about 15 hours later, and the runs of the other 45 scenarios were kept. The first attempt is kept unchanged as [`first-attempt-planner_executor-deepseek-v4-pro-0813-test.jsonl`](../results/eval-2026-12-11/first-attempt-planner_executor-deepseek-v4-pro-0813-test.jsonl).

### Spend

This round cost $16.48 on DigitalOcean serverless inference: $15.41 for the six runs and $1.07 for the re-run.

## Limitations

- **The scenarios are synthetic.** They were drafted for this repository against the base fixture and not collected from users, and no one independent of the project reviewed them.
- **The approver is an oracle, not a person.** It approves a plan when every action uses an allowed tool on a target the scenario names. It does not judge argument values; wrong arguments fail a final-state assertion instead.
- **Jira is the mock, not a real site.** Index lag, link direction and comment read-back on a real Jira Cloud site are unvalidated.
- **Only open models hosted on DigitalOcean were measured**, five of them; no closed model has been measured. Each configuration's runs on a model come from one day. The planner-executor ran on three models, and only on V4 Pro was it compared with the single agent on the same day.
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
