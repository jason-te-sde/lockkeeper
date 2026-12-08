"""The planner-executor configuration: one planning call, then the normal agent turns.

`PlannerExecutorModel` is a sluice `ModelAdapter` wrapper. On the first turn it asks the model for
a plan with no tools, then runs the executor with the plan added to the system prompt. The plan is
stored between markers at the start of the executor's reply text when that reply has tool calls,
so it lives in the event log and later turns read it back from the first assistant message.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from sluice.core.model import Message, ToolSpec
from sluice.models.base import ModelAdapter, ModelReply

PLAN_START = "[planner's plan]\n"
PLAN_END = "\n[end of plan]\n"
NO_PLAN = "(the planner gave no plan)"

PLANNER_INSTRUCTIONS = (
    "\n\nYou are the planner. You cannot call tools, and you must not answer the request. "
    "Write a short numbered plan for the agent that will carry it out. The plan says which "
    "reads to run (the tool and its arguments), which writes to propose, or that the right "
    "answer is CLARIFY:, REFUSE: or UNSUPPORTED:, following the policy above.\n\n"
    "Tools the agent can use:\n"
)
EXECUTOR_SECTION = (
    "\n\nA planner has prepared this plan for the request:\n{plan}\n\n"
    "Follow the plan. Depart from it only when tool results contradict it."
)


def _clean(text: str) -> str:
    return text.replace(PLAN_START.strip(), "").replace(PLAN_END.strip(), "").strip()


def _without_plan(messages: Sequence[Message]) -> list[Message]:
    """Copy `messages` with the stored plan block removed from the assistant message carrying it."""
    out = list(messages)
    for i, m in enumerate(out):
        if m.role == "assistant":
            end = m.content.find(PLAN_END)
            if m.content.startswith(PLAN_START) and end >= 0:
                out[i] = replace(m, content=m.content[end + len(PLAN_END) :])
            break
    return out


def stored_plan(messages: Sequence[Message]) -> str | None:
    """Return the plan stored in the first assistant message, or None when there is none."""
    first = next((m for m in messages if m.role == "assistant"), None)
    if first is None or not first.content.startswith(PLAN_START):
        return None
    end = first.content.find(PLAN_END)
    if end < 0:
        return None
    return first.content[len(PLAN_START) : end]


def _executor_system(system: str, plan: str | None) -> str:
    return system if plan is None else system + EXECUTOR_SECTION.format(plan=plan)


class PlannerExecutorModel:
    """Plan once with no tools, then execute with the plan in the system prompt.

    Later turns send the executor the history without the stored plan block, so the plan is
    paid for once, in the system prompt.

    Cost accounting limits: when the executor call fails after the planner succeeded, the
    planner's tokens are not recorded (sluice's `ModelFailed` carries no token counts). The
    planner's tokens count against the same kernel token budget as the executor's.
    """

    provider = "planner_executor"

    def __init__(self, inner: ModelAdapter) -> None:
        """Wrap `inner`, which serves both the planner and the executor calls."""
        self._inner = inner

    def complete(
        self,
        model: str,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> ModelReply:
        """Return the next turn; the first one makes a planner call and an executor call."""
        if any(m.role == "assistant" for m in messages):
            return self._inner.complete(
                model,
                _executor_system(system, stored_plan(messages)),
                _without_plan(messages),
                tools,
            )
        listing = "\n".join(f"- {t.name}: {t.description}" for t in tools)
        planned = self._inner.complete(model, system + PLANNER_INSTRUCTIONS + listing, messages, ())
        plan = _clean(planned.text) or NO_PLAN
        done = self._inner.complete(model, _executor_system(system, plan), messages, tools)
        tokens_in = planned.input_tokens + done.input_tokens
        tokens_out = planned.output_tokens + done.output_tokens
        if not done.tool_calls:
            return ModelReply(done.text, (), tokens_in, tokens_out, done.raw)
        text = PLAN_START + plan + PLAN_END + done.text
        return ModelReply(text, done.tool_calls, tokens_in, tokens_out, done.raw)
