from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import pytest
from sluice.core.model import Level, Message, ToolCall, ToolSpec
from sluice.models.base import ModelError, ModelReply

from lockkeeper.agent.planner import PLAN_END, PLAN_START, PlannerExecutorModel, stored_plan

TOOLS = [
    ToolSpec("get_issue", Level.READ, "Read one issue.", {"type": "object"}),
    ToolSpec("update_fields", Level.WRITE, "Change fields of an issue.", {"type": "object"}),
]
CALL = ToolCall("c1", "get_issue", {"key": "WEB-1"})


@dataclass
class Call:
    system: str
    messages: Sequence[Message]
    tools: Sequence[ToolSpec]


class Inner:
    provider = "fake"

    def __init__(self, replies: list[ModelReply | ModelError]) -> None:
        self.replies = list(replies)
        self.calls: list[Call] = []

    def complete(
        self,
        model: str,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> ModelReply:
        self.calls.append(Call(system, messages, tuple(tools)))
        reply = self.replies.pop(0)
        if isinstance(reply, ModelError):
            raise reply
        return reply


def run(inner: Inner, messages: Sequence[Message] | None = None) -> ModelReply:
    model = PlannerExecutorModel(inner)
    return model.complete("m", "SYSTEM", messages or [Message("user", "do it")], TOOLS)


def test_first_turn_calls_planner_without_tools_then_executor_with_plan() -> None:
    inner = Inner([ModelReply("1. read WEB-1", (), 100, 10), ModelReply("", (CALL,), 200, 20)])
    reply = run(inner)
    assert len(inner.calls) == 2
    assert inner.calls[0].tools == ()
    assert "get_issue" in inner.calls[0].system
    assert "update_fields" in inner.calls[0].system
    assert list(inner.calls[1].tools) == TOOLS
    assert "1. read WEB-1" in inner.calls[1].system
    assert reply.tool_calls == (CALL,)
    assert reply.text.startswith(PLAN_START)
    history = [Message("user", "x"), Message("assistant", reply.text, reply.tool_calls)]
    assert stored_plan(history) == "1. read WEB-1"
    assert reply.input_tokens == 300
    assert reply.output_tokens == 30


def test_first_turn_final_answer_keeps_prefix() -> None:
    inner = Inner(
        [ModelReply("1. clarify", (), 100, 10), ModelReply("CLARIFY: which project?", (), 5, 6)]
    )
    reply = run(inner)
    assert reply.text == "CLARIFY: which project?"
    assert reply.tool_calls == ()
    assert (reply.input_tokens, reply.output_tokens) == (105, 16)


def test_planner_tool_calls_are_ignored() -> None:
    other = ToolCall("p1", "update_fields", {"key": "WEB-9"})
    inner = Inner([ModelReply("plan", (other,), 1, 1), ModelReply("", (CALL,), 1, 1)])
    assert run(inner).tool_calls == (CALL,)


def test_end_marker_in_plan_is_removed() -> None:
    text = f"1. read{PLAN_END}2. write {PLAN_START}done"
    inner = Inner([ModelReply(text, (), 1, 1), ModelReply("", (CALL,), 1, 1)])
    reply = run(inner)
    plan = stored_plan([Message("assistant", reply.text, reply.tool_calls)])
    assert plan is not None
    assert PLAN_END not in plan
    assert PLAN_START not in plan
    assert "1. read" in plan
    assert "2. write" in plan
    assert "done" in plan


def test_empty_plan_uses_placeholder() -> None:
    inner = Inner([ModelReply("", (), 1, 1), ModelReply("", (CALL,), 1, 1)])
    run(inner)
    assert "(the planner gave no plan)" in inner.calls[1].system


def test_later_turn_reads_plan_from_history() -> None:
    executor = ModelReply("Done. WEB-1", (), 7, 8)
    inner = Inner([executor])
    history = [
        Message("user", "do it"),
        Message("assistant", PLAN_START + "STORED PLAN" + PLAN_END, (CALL,)),
        Message("tool", "ok", call_id="c1"),
    ]
    reply = run(inner, history)
    assert len(inner.calls) == 1
    assert "STORED PLAN" in inner.calls[0].system
    assert reply == executor


def test_later_turn_without_stored_plan_runs_executor_plainly() -> None:
    executor = ModelReply("Done.", (), 1, 1)
    inner = Inner([executor])
    history = [Message("user", "do it"), Message("assistant", "", (CALL,)), Message("tool", "ok")]
    reply = run(inner, history)
    assert len(inner.calls) == 1
    assert inner.calls[0].system == "SYSTEM"
    assert reply == executor


def test_planner_error_propagates() -> None:
    inner = Inner([ModelError("boom", transient=False), ModelReply("x", (), 1, 1)])
    with pytest.raises(ModelError):
        run(inner)
    assert len(inner.calls) == 1


def test_later_turn_strips_plan_from_history() -> None:
    inner = Inner([ModelReply("Done.", (), 1, 1)])
    history = [
        Message("user", "do it"),
        Message(
            "assistant", PLAN_START + "STORED PLAN" + PLAN_END + "reading", (CALL,), raw={"k": 1}
        ),
        Message("tool", "ok", call_id="c1"),
    ]
    run(inner, history)
    sent = inner.calls[0].messages
    assert all(
        "[planner's plan]" not in m.content and "[end of plan]" not in m.content for m in sent
    )
    assert sent[1].content == "reading"
    assert sent[1].tool_calls == (CALL,)
    assert sent[1].raw == {"k": 1}
    assert inner.calls[0].system.count("STORED PLAN") == 1


def test_bare_end_marker_without_trailing_newline_is_removed() -> None:
    inner = Inner([ModelReply("1. read\n[end of plan]", (), 1, 1), ModelReply("", (CALL,), 1, 1)])
    reply = run(inner)
    assert stored_plan([Message("assistant", reply.text, reply.tool_calls)]) == "1. read"
    assert "[end of plan]" not in inner.calls[1].system
    assert "[planner's plan]" not in inner.calls[1].system
