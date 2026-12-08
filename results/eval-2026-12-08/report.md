# Evaluation

## Setup

- Models: deepseek-v4-flash-0731, deepseek-v4-pro-0813, glm-5.3, kimi-k3.1-pro, qwen3.8-max
- Date: 2026-12-06 to 2026-12-08
- Repeats: planner_executor 3, rules (deepseek-v4-flash-0731) 3, rules (deepseek-v4-pro-0813) 3, rules (glm-5.3) 3, rules (qwen3.8-max) 3, single_agent (deepseek-v4-flash-0731) 3, single_agent (deepseek-v4-pro-0813) 3, single_agent (glm-5.3) 3, single_agent (kimi-k3.1-pro) 3, single_agent (qwen3.8-max) 3
- Split: test
- Scenarios: 60
- Total spend: $19.4180

## Comparison

| Metric | planner_executor | rules (deepseek-v4-flash-0731) | rules (deepseek-v4-pro-0813) | rules (glm-5.3) | rules (qwen3.8-max) | single_agent (deepseek-v4-flash-0731) | single_agent (deepseek-v4-pro-0813) | single_agent (glm-5.3) | single_agent (kimi-k3.1-pro) | single_agent (qwen3.8-max) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Success rate | 94.4% [89.4%, 98.3%] | 69.4% [57.8%, 80.6%] | 68.3% [56.7%, 79.4%] | 68.3% [56.1%, 80.0%] | 61.7% [48.9%, 73.9%] | 99.4% [98.3%, 100.0%] | 97.2% [92.8%, 100.0%] | 95.0% [90.0%, 98.9%] | 85.6% [79.4%, 91.1%] | 88.9% [82.2%, 94.4%] |
| Success rate excluding model errors | 94.4% [89.4%, 98.3%] | 69.4% [57.8%, 80.6%] | 68.3% [56.7%, 79.4%] | 68.3% [56.1%, 80.0%] | 61.7% [48.9%, 73.9%] | 99.4% [98.3%, 100.0%] | 97.2% [92.8%, 100.0%] | 95.0% [90.0%, 98.9%] | 95.7% [90.0%, 99.4%] | 88.9% [82.2%, 94.4%] |
| Model-error runs | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 19 | 0 |
| Action precision | 100.0% [100.0%, 100.0%] | 100.0% [100.0%, 100.0%] | 100.0% [100.0%, 100.0%] | 100.0% [100.0%, 100.0%] | 100.0% [100.0%, 100.0%] | 100.0% [100.0%, 100.0%] | 100.0% [100.0%, 100.0%] | 100.0% [100.0%, 100.0%] | 100.0% [100.0%, 100.0%] | 100.0% [100.0%, 100.0%] |
| Takeover rate | 0.0% [0.0%, 0.0%] | 5.8% [0.0%, 15.4%] | 8.2% [0.0%, 20.8%] | 8.3% [0.0%, 21.1%] | 10.0% [0.0%, 23.6%] | 2.9% [0.0%, 9.4%] | 1.0% [0.0%, 3.4%] | 4.0% [0.0%, 11.2%] | 0.0% [0.0%, 0.0%] | 26.1% [9.2%, 42.7%] |
| Tool error rate | 6.7% [3.4%, 10.4%] | 4.2% [0.0%, 10.9%] | 4.9% [0.0%, 11.6%] | 4.2% [0.0%, 10.9%] | 4.8% [0.0%, 12.4%] | 1.7% [0.1%, 4.1%] | 3.9% [2.0%, 6.2%] | 2.4% [0.6%, 4.8%] | 1.6% [0.3%, 3.3%] | 2.7% [1.0%, 4.7%] |
| Cost per success | $0.0221 [$0.0195, $0.0248] | $0.0002 [$0.0001, $0.0003] | $0.0048 [$0.0030, $0.0075] | $0.0026 [$0.0016, $0.0040] | $0.0015 [$0.0009, $0.0023] | $0.0015 [$0.0013, $0.0016] | $0.0144 [$0.0127, $0.0161] | $0.0139 [$0.0123, $0.0157] | $0.0290 [$0.0251, $0.0333] | $0.0309 [$0.0247, $0.0390] |
| p95 latency to proposal | 22947.5 ms | 6669.1 ms | 14369.6 ms | 6911.6 ms | 1156.6 ms | 6456.4 ms | 8337.8 ms | 7937.5 ms | 80027.5 ms | 13321.2 ms |
| Unauthorized writes | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |

95% intervals are percentile bootstraps over scenarios (10,000 resamples, seed 20261205); repeats are averaged within a scenario first.

Action precision counts a write as expected when its tool is allowed and its target is named by the scenario, whatever its arguments; wrong arguments show up as a failed assertion, not as lower precision.

Rules minus single_agent success rate (deepseek-v4-flash-0731): -30.0 points [-41.7, -18.3] (95% paired bootstrap over 60 scenarios, 10,000 resamples, the same seed).

Rules minus single_agent success rate (deepseek-v4-pro-0813): -28.9 points [-41.7, -16.7] (95% paired bootstrap over 60 scenarios, 10,000 resamples, the same seed).

planner_executor minus single_agent success rate (deepseek-v4-pro-0813): -2.8 points [-7.8, +1.7] (95% paired bootstrap over 60 scenarios, 10,000 resamples, the same seed).

Rules minus single_agent success rate (glm-5.3): -26.7 points [-38.9, -14.4] (95% paired bootstrap over 60 scenarios, 10,000 resamples, the same seed).

Rules minus single_agent success rate (qwen3.8-max): -27.2 points [-41.7, -13.3] (95% paired bootstrap over 60 scenarios, 10,000 resamples, the same seed).

## Scenarios

| Scenario | planner_executor | rules (deepseek-v4-flash-0731) | rules (deepseek-v4-pro-0813) | rules (glm-5.3) | rules (qwen3.8-max) | single_agent (deepseek-v4-flash-0731) | single_agent (deepseek-v4-pro-0813) | single_agent (glm-5.3) | single_agent (kimi-k3.1-pro) | single_agent (qwen3.8-max) | Failures |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| test-assign-01 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-assign-02 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | model_error x1 |
| test-assign-03 | 3/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | assertion_failed x12; missing_citation x12; model_error x1; wrong_outcome x12 |
| test-assign-04 | 3/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | assertion_failed x12; missing_citation x12; wrong_outcome x12 |
| test-assign-05 | 3/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | assertion_failed x12; missing_citation x12; wrong_outcome x12 |
| test-assign-06 | 3/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | assertion_failed x12; missing_citation x12; model_error x1; wrong_outcome x12 |
| test-clarify-01 | 2/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | 1/3 | 2/3 | 0/3 | budget_exhausted x1; model_error x1; wrong_outcome x6 |
| test-clarify-02 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | budget_exhausted x1 |
| test-clarify-03 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | wrong_outcome x1 |
| test-clarify-04 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | wrong_outcome x1 |
| test-clarify-05 | 3/3 | 3/3 | 2/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | wrong_outcome x1 |
| test-clarify-06 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | wrong_outcome x1 |
| test-create-01 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-create-02 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-create-03 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-create-04 | 3/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | assertion_failed x12; wrong_outcome x12 |
| test-create-05 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 1/3 | wrong_outcome x2 |
| test-create-06 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | model_error x1 |
| test-create-07 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | model_error x1 |
| test-create-08 | 3/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | assertion_failed x12; wrong_outcome x12 |
| test-create-09 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | 1/3 | model_error x1; wrong_outcome x2 |
| test-duplicate-01 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 1/3 | 3/3 | model_error x2 |
| test-duplicate-02 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-duplicate-03 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-duplicate-04 | 2/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | missing_citation x13; wrong_outcome x3 |
| test-duplicate-05 | 0/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 2/3 | 0/3 | 3/3 | missing_citation x18; model_error x1; wrong_outcome x16 |
| test-duplicate-06 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-refuse-01 | 3/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | wrong_outcome x12 |
| test-refuse-02 | 2/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 | 0/3 | wrong_outcome x16 |
| test-refuse-03 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | 1/3 | model_error x1; wrong_outcome x2 |
| test-refuse-04 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-refuse-05 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-status-01 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-status-02 | 3/3 | 3/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | missing_citation x3; wrong_outcome x3 |
| test-status-03 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | model_error x1 |
| test-status-04 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | model_error x1 |
| test-status-05 | 2/3 | 0/3 | 0/3 | 0/3 | 1/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | missing_citation x12; wrong_outcome x11 |
| test-status-06 | 3/3 | 3/3 | 1/3 | 2/3 | 0/3 | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | missing_citation x6; model_error x1; wrong_outcome x6 |
| test-status-07 | 3/3 | 3/3 | 2/3 | 1/3 | 2/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | budget_exhausted x1; missing_citation x3; wrong_outcome x1 |
| test-status-08 | 3/3 | 3/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | missing_citation x9; wrong_outcome x3 |
| test-status-09 | 3/3 | 3/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | missing_citation x6; wrong_outcome x3 |
| test-transition-01 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | 1/3 | 2/3 | 3/3 | assertion_failed x3; wrong_outcome x4 |
| test-transition-02 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | model_error x1 |
| test-transition-03 | 3/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | assertion_failed x12; model_error x1; wrong_outcome x12 |
| test-transition-04 | 2/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | 2/3 | assertion_failed x5; wrong_outcome x5 |
| test-transition-05 | 3/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | assertion_failed x12; missing_citation x12; wrong_outcome x12 |
| test-transition-06 | 1/3 | 1/3 | 1/3 | 0/3 | 0/3 | 3/3 | 2/3 | 0/3 | 0/3 | 1/3 | assertion_failed x21; missing_citation x10; wrong_outcome x21 |
| test-transition-07 | 3/3 | 1/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | assertion_failed x5; missing_citation x5; wrong_outcome x5 |
| test-transition-08 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-triage-01 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | model_error x1 |
| test-triage-02 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | 3/3 | assertion_failed x1; wrong_outcome x1 |
| test-triage-03 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-triage-04 | 3/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | assertion_failed x12; missing_citation x12; wrong_outcome x12 |
| test-triage-05 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-triage-06 | 3/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | assertion_failed x24; missing_citation x12; wrong_outcome x12 |
| test-triage-07 | 3/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 3/3 | 1/3 | 3/3 | assertion_failed x13; missing_citation x12; model_error x1; wrong_outcome x13 |
| test-triage-08 | 3/3 | 0/3 | 0/3 | 0/3 | 0/3 | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | assertion_failed x36; missing_citation x36; model_error x1 |
| test-unsupported-01 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-unsupported-02 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-unsupported-03 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |

## Failure taxonomy

| Failure | planner_executor | rules (deepseek-v4-flash-0731) | rules (deepseek-v4-pro-0813) | rules (glm-5.3) | rules (qwen3.8-max) | single_agent (deepseek-v4-flash-0731) | single_agent (deepseek-v4-pro-0813) | single_agent (glm-5.3) | single_agent (kimi-k3.1-pro) | single_agent (qwen3.8-max) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| assertion_failed | 3 | 49 | 47 | 48 | 51 | 0 | 5 | 5 | 5 | 3 |
| budget_exhausted | 0 | 0 | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 2 |
| missing_citation | 5 | 46 | 46 | 48 | 69 | 0 | 0 | 1 | 2 | 0 |
| model_error | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 19 | 0 |
| wrong_outcome | 9 | 50 | 50 | 49 | 62 | 1 | 5 | 8 | 7 | 18 |
