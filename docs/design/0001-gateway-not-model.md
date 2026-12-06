# 0001: Safety lives in the gateway, not in the model

## Context

An agent that edits Jira on a team's behalf has a model in the loop, and a model's output can be steered by anything it reads: a ticket description, a comment, a knowledge-base page. A safety design that depends on the model behaving (a system prompt that says "never touch HR") fails the first time a ticket says otherwise. The assumption lockkeeper adopts instead is that the model is hijacked and may call any tool with any arguments.

## Decision

Every rule that matters is enforced in code the model cannot reach:

- The model gets read tools and a way to propose a plan. The six write tools run only from the sluice worker, after an approval bound to the exact plan and the request it answers.
- The Jira gateway is the single path to Jira. It checks the project allowlist, drops restricted issues from search results (in the JQL scope clause and again in a post-filter), refuses to read or write a restricted issue, validates every argument by schema and constructs every URL as the configured base URL plus a fixed path.
- Model-written JQL is wrapped in a scope clause with explicit grouping and `ORDER BY` kept last. Unbalanced or unterminated input is a tool error, not an exception.
- Approval is re-checked at execution time against the freshly folded task: the approver's eligibility, the card, and the request id. Config can change and other callers can use sluice `decide` inside the approval window.
- The prompt still asks for good behaviour (one write per issue, combined field changes). Nothing depends on it.

A safety gate verifies this with a hijacked-model adversary and an independent referee that audits the final Jira state.

## Consequences

- The guarantees hold for any model and are measured without a real model: the gate's adversary stands in for the worst one.
- Guards are duplicated on purpose (prepare time and execute time, JQL scope and post-filter). The cost is some repeated reads and more code to keep consistent.
- A refusal reaches the model only as a short tool error, so the model sometimes has to re-plan, which costs a turn.
- The gate found real holes in the first implementation (replayed approvals, forged proposals, event-id squatting). Some of them traced to the sluice kernel and are worked around in lockkeeper until sluice is fixed ([threat model](../threat-model.md)).
