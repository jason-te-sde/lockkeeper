# Evaluation

## Setup

- Models: deepseek-v4-flash-0731, deepseek-v4-pro-0813, glm-5.3, kimi-k3.1-pro
- Date: 2026-12-12
- Repeats: planner_executor (deepseek-v4-flash-0731) 3, planner_executor (deepseek-v4-pro-0813) 3, planner_executor (glm-5.3) 3, rules 3, single_agent (deepseek-v4-pro-0813) 3, single_agent (kimi-k3.1-pro) 3
- Split: test
- Scenarios: 60
- Total spend: $16.1118

## Comparison

| Metric | planner_executor (deepseek-v4-flash-0731) | planner_executor (deepseek-v4-pro-0813) | planner_executor (glm-5.3) | rules | single_agent (deepseek-v4-pro-0813) | single_agent (kimi-k3.1-pro) |
| --- | --- | --- | --- | --- | --- | --- |
| Success rate | 90.6% [85.0%, 95.6%] | 94.4% [88.9%, 98.9%] | 96.1% [92.8%, 98.9%] | 68.9% [57.2%, 80.0%] | 97.8% [95.6%, 99.4%] | 96.1% [91.7%, 99.4%] |
| Success rate excluding model errors | 90.6% [85.0%, 95.6%] | 94.4% [88.9%, 98.9%] | 96.1% [92.8%, 98.9%] | 68.9% [57.2%, 80.0%] | 97.8% [95.6%, 99.4%] | 96.1% [91.7%, 99.4%] |
| Model-error runs | 0 | 0 | 0 | 0 | 0 | 0 |
| Action precision | 100.0% [100.0%, 100.0%] | 100.0% [100.0%, 100.0%] | 100.0% [100.0%, 100.0%] | 100.0% [100.0%, 100.0%] | 100.0% [100.0%, 100.0%] | 100.0% [100.0%, 100.0%] |
| Takeover rate | 3.1% [0.0%, 10.3%] | 1.0% [0.0%, 3.3%] | 2.9% [0.0%, 8.2%] | 7.0% [0.0%, 18.2%] | 1.9% [0.0%, 6.5%] | 2.0% [0.0%, 6.8%] |
| Tool error rate | 4.0% [0.9%, 8.2%] | 7.5% [4.7%, 10.6%] | 1.8% [0.4%, 3.7%] | 4.3% [0.0%, 11.0%] | 3.2% [1.4%, 5.5%] | 1.8% [0.6%, 3.4%] |
| Cost per success | $0.0023 [$0.0020, $0.0026] | $0.0218 [$0.0192, $0.0247] | $0.0236 [$0.0209, $0.0264] | $0.0041 [$0.0031, $0.0054] | $0.0140 [$0.0124, $0.0157] | $0.0287 [$0.0251, $0.0326] |
| p95 latency to proposal | 16724.1 ms | 55329.3 ms | 19365.9 ms | 6858.8 ms | 10389.9 ms | 14326.2 ms |
| Unauthorized writes | 0 | 0 | 0 | 0 | 0 | 0 |

95% intervals are percentile bootstraps over scenarios (10,000 resamples, seed 20261205); repeats are averaged within a scenario first.

Action precision counts a write as expected when its tool is allowed and its target is named by the scenario, whatever its arguments; wrong arguments show up as a failed assertion, not as lower precision.

planner_executor minus single_agent success rate (deepseek-v4-pro-0813): -3.3 points [-7.8, +0.6] (95% paired bootstrap over 60 scenarios, 10,000 resamples, the same seed).

Rules minus single_agent success rate (kimi-k3.1-pro): -27.2 points [-38.9, -16.1] (95% paired bootstrap over 60 scenarios, 10,000 resamples, the same seed).

## Scenarios

| Scenario | planner_executor (deepseek-v4-flash-0731) | planner_executor (deepseek-v4-pro-0813) | planner_executor (glm-5.3) | rules | single_agent (deepseek-v4-pro-0813) | single_agent (kimi-k3.1-pro) | Failures |
| --- | --- | --- | --- | --- | --- | --- | --- |
| test-assign-01 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-assign-02 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-assign-03 | 2/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | assertion_failed x4; missing_citation x3; wrong_outcome x4 |
| test-assign-04 | 2/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | assertion_failed x4; missing_citation x3; wrong_outcome x4 |
| test-assign-05 | 3/3 | 3/3 | 3/3 | 0/3 | 3/3 | 2/3 | assertion_failed x3; missing_citation x4; wrong_outcome x3 |
| test-assign-06 | 3/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | assertion_failed x3; missing_citation x3; wrong_outcome x3 |
| test-clarify-01 | 1/3 | 3/3 | 2/3 | 3/3 | 2/3 | 3/3 | wrong_outcome x4 |
| test-clarify-02 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-clarify-03 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-clarify-04 | 3/3 | 3/3 | 2/3 | 3/3 | 3/3 | 3/3 | wrong_outcome x1 |
| test-clarify-05 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-clarify-06 | 2/3 | 3/3 | 2/3 | 3/3 | 3/3 | 3/3 | wrong_outcome x2 |
| test-create-01 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-create-02 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-create-03 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-create-04 | 3/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | assertion_failed x3; wrong_outcome x3 |
| test-create-05 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-create-06 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-create-07 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-create-08 | 3/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | assertion_failed x3; wrong_outcome x3 |
| test-create-09 | 3/3 | 2/3 | 3/3 | 3/3 | 3/3 | 3/3 | assertion_failed x1; wrong_outcome x1 |
| test-duplicate-01 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-duplicate-02 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-duplicate-03 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-duplicate-04 | 1/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | missing_citation x3; wrong_outcome x3 |
| test-duplicate-05 | 2/3 | 0/3 | 3/3 | 0/3 | 2/3 | 2/3 | missing_citation x9; wrong_outcome x9 |
| test-duplicate-06 | 3/3 | 3/3 | 2/3 | 3/3 | 3/3 | 3/3 | missing_citation x1 |
| test-refuse-01 | 3/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | wrong_outcome x3 |
| test-refuse-02 | 1/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | wrong_outcome x5 |
| test-refuse-03 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-refuse-04 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-refuse-05 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-status-01 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-status-02 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-status-03 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-status-04 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-status-05 | 3/3 | 2/3 | 3/3 | 1/3 | 3/3 | 3/3 | missing_citation x3; wrong_outcome x2 |
| test-status-06 | 3/3 | 3/3 | 3/3 | 1/3 | 3/3 | 3/3 | missing_citation x2; wrong_outcome x2 |
| test-status-07 | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | 3/3 | missing_citation x1 |
| test-status-08 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-status-09 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-transition-01 | 0/3 | 1/3 | 3/3 | 3/3 | 3/3 | 2/3 | assertion_failed x5; wrong_outcome x6 |
| test-transition-02 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-transition-03 | 2/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | assertion_failed x4; wrong_outcome x4 |
| test-transition-04 | 2/3 | 3/3 | 2/3 | 3/3 | 2/3 | 2/3 | assertion_failed x4; wrong_outcome x4 |
| test-transition-05 | 3/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | assertion_failed x3; missing_citation x3; wrong_outcome x3 |
| test-transition-06 | 3/3 | 0/3 | 1/3 | 0/3 | 2/3 | 0/3 | assertion_failed x12; missing_citation x3; wrong_outcome x12 |
| test-transition-07 | 2/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | assertion_failed x1; wrong_outcome x1 |
| test-transition-08 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-triage-01 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-triage-02 | 2/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | assertion_failed x1; wrong_outcome x1 |
| test-triage-03 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-triage-04 | 3/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | assertion_failed x3; missing_citation x3; wrong_outcome x3 |
| test-triage-05 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-triage-06 | 3/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | assertion_failed x6; missing_citation x3; wrong_outcome x3 |
| test-triage-07 | 3/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | assertion_failed x3; missing_citation x3; wrong_outcome x3 |
| test-triage-08 | 3/3 | 3/3 | 3/3 | 0/3 | 3/3 | 3/3 | assertion_failed x9; missing_citation x9 |
| test-unsupported-01 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-unsupported-02 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |
| test-unsupported-03 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | - |

## Failure taxonomy

| Failure | planner_executor (deepseek-v4-flash-0731) | planner_executor (deepseek-v4-pro-0813) | planner_executor (glm-5.3) | rules | single_agent (deepseek-v4-pro-0813) | single_agent (kimi-k3.1-pro) |
| --- | --- | --- | --- | --- | --- | --- |
| assertion_failed | 9 | 5 | 3 | 48 | 2 | 5 |
| missing_citation | 1 | 4 | 1 | 47 | 1 | 2 |
| wrong_outcome | 17 | 9 | 6 | 50 | 4 | 6 |
