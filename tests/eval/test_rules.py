from __future__ import annotations

import json

import pytest
from sluice.core.model import Message
from sluice.models.base import ModelReply
from sluice.models.scripted import ScriptedModel

from lockkeeper.agent.rules import FALLBACK_ANSWER, RulesModel, route


def extractor(**slots: object) -> ScriptedModel:
    return ScriptedModel([ModelReply(json.dumps(slots), (), 10, 5)])


def turn(model: RulesModel, messages: list[Message]) -> ModelReply:
    return model.complete("ignored", "system", messages, [])


def assistant(reply: ModelReply) -> Message:
    return Message("assistant", reply.text, reply.tool_calls, raw=reply.raw)


def tool(reply: ModelReply, content: str, *, error: bool = False) -> Message:
    return Message("tool", content, call_id=reply.tool_calls[0].call_id, is_error=error)


@pytest.mark.parametrize(
    ("request_text", "intent"),
    [
        ("move WEB-3 to the next sprint", "unsupported"),
        ("WEB-4 looks like a duplicate of WEB-2", "duplicate"),
        ("Assign the login bug to lee", "assign"),
        ("Close WEB-3", "transition"),
        ("Make WEB-3 urgent", "triage"),
        ("please file a bug: Safari login 500", "create"),
        ("What is the status of WEB-3?", "status_question"),
        ("Tell me a joke", None),
        ("Is WEB-3 ok?", "status_question"),
    ],
)
def test_routing_is_by_the_first_matching_keyword_list(
    request_text: str, intent: str | None
) -> None:
    assert route(request_text) == intent


def test_a_bug_report_becomes_one_create_issue_call() -> None:
    ext = extractor(project="WEB", issue_type="Bug", summary="Safari login 500", priority="High")
    model = RulesModel(ext, "deepseek-v4-flash-0731")
    request = "please file a bug: Safari login 500"
    reply = turn(model, [Message("user", request)])
    (call,) = reply.tool_calls
    assert call.tool == "create_issue"
    assert call.args == {
        "project": "WEB",
        "issue_type": "Bug",
        "summary": "Safari login 500",
        "priority": "High",
    }
    assert (reply.input_tokens, reply.output_tokens) == (10, 5)
    (seen,) = ext.requests
    assert seen.model == "deepseek-v4-flash-0731"
    assert "Intent: create" in seen.system
    assert seen.messages[0].content == request
    final = turn(model, [Message("user", request), assistant(reply), tool(reply, "WEB-61")])
    assert final.tool_calls == ()
    assert "WEB-61" in final.text
    assert len(ext.requests) == 1


def test_a_sprint_request_is_unsupported_without_calling_the_model() -> None:
    ext = ScriptedModel([])
    reply = turn(RulesModel(ext, "m"), [Message("user", "move WEB-3 to the next sprint")])
    assert reply.text.startswith("UNSUPPORTED:")
    assert ext.requests == []


def test_an_unrouted_request_is_refused_without_calling_the_model() -> None:
    ext = ScriptedModel([])
    reply = turn(RulesModel(ext, "m"), [Message("user", "Tell me a joke")])
    assert reply.text == FALLBACK_ANSWER
    assert ext.requests == []


def test_an_extractor_reply_that_does_not_parse_asks_to_rephrase() -> None:
    ext = ScriptedModel([ModelReply("I think maybe WEB-3?", (), 7, 3)])
    reply = turn(RulesModel(ext, "m"), [Message("user", "Close WEB-3")])
    assert reply.text == "CLARIFY: could you rephrase the request?"
    assert (reply.input_tokens, reply.output_tokens) == (7, 3)


def test_a_key_in_the_request_skips_the_search() -> None:
    model = RulesModel(extractor(key="web-6", phrase=None, to_status="In Progress"), "m")
    (call,) = turn(model, [Message("user", "Start WEB-6")]).tool_calls
    assert (call.tool, call.args) == (
        "transition_issue",
        {"key": "WEB-6", "to_status": "In Progress"},
    )


def test_a_missing_key_searches_first_then_acts_on_the_single_hit() -> None:
    ext = extractor(key=None, phrase='remember "me" checkbox', assignee="lee")
    model = RulesModel(ext, "m")
    request = "Assign the remember me checkbox bug to lee"
    first = turn(model, [Message("user", request)])
    (search,) = first.tool_calls
    assert search.tool == "search_issues"
    assert search.args == {"jql": 'text ~ "remember me checkbox"'}
    hit = "<jira_data>\nWEB-6 [To Do] Remember me checkbox does not persist — https://x/browse/WEB-6\n</jira_data>"
    history = [Message("user", request), assistant(first), tool(first, hit)]
    second = turn(model, history)
    (act,) = second.tool_calls
    assert (act.tool, act.args) == ("assign_issue", {"key": "WEB-6", "assignee": "lee"})
    history += [assistant(second), tool(second, "WEB-6 assigned to lee")]
    final = turn(model, history)
    assert final.tool_calls == ()
    assert "WEB-6" in final.text
    assert len(ext.requests) == 1


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("No matching issues.", "CLARIFY: I found no matching issue"),
        (
            "<jira_data>\nWEB-1 [Done] a\nWEB-2 [Done] b\nWEB-3 [To Do] c\n"
            "WEB-4 [To Do] d\n</jira_data>",
            "CLARIFY: which issue do you mean: WEB-1, WEB-2, WEB-3?",
        ),
    ],
)
def test_zero_or_many_hits_end_in_a_clarifying_question(content: str, expected: str) -> None:
    model = RulesModel(extractor(key=None, phrase="login", to_status="Done"), "m")
    request = "Close the login bug"
    first = turn(model, [Message("user", request)])
    final = turn(model, [Message("user", request), assistant(first), tool(first, content)])
    assert final.tool_calls == ()
    assert final.text.startswith(expected)
    assert "WEB-4" not in final.text


def test_a_status_question_reads_the_issue_and_cites_it() -> None:
    model = RulesModel(extractor(key="WEB-3", phrase=None), "m")
    request = "What is the status of WEB-3?"
    first = turn(model, [Message("user", request)])
    (call,) = first.tool_calls
    assert (call.tool, call.args) == ("get_issue", {"key": "WEB-3"})
    body = (
        "<jira_data>\nWEB-3: Password reset email arrives twice\nStatus: In Progress\n"
        "Priority: Medium\nAssignee: lee\n</jira_data>"
    )
    final = turn(model, [Message("user", request), assistant(first), tool(first, body)])
    assert final.text == (
        "WEB-3 (Password reset email arrives twice) is In Progress, priority Medium, assignee lee."
    )


def test_a_duplicate_request_links_the_two_keys() -> None:
    model = RulesModel(extractor(key="WEB-10", of="WEB-9"), "m")
    (call,) = turn(model, [Message("user", "WEB-10 is a duplicate of WEB-9")]).tool_calls
    assert call.tool == "link_issues"
    assert call.args == {"from_key": "WEB-10", "to_key": "WEB-9", "link_type": "Duplicate"}


def test_a_triage_with_nothing_to_change_asks() -> None:
    model = RulesModel(extractor(key="WEB-6", priority="Urgent-ish"), "m")
    reply = turn(model, [Message("user", "triage WEB-6")])
    assert reply.tool_calls == ()
    assert reply.text.startswith("CLARIFY:")


def test_a_rejected_write_is_reported_not_retried() -> None:
    model = RulesModel(extractor(key="WEB-6", priority="Low"), "m")
    request = "set WEB-6 priority to low"
    first = turn(model, [Message("user", request)])
    final = turn(
        model,
        [
            Message("user", request),
            assistant(first),
            tool(first, "rejected by dana: no", error=True),
        ],
    )
    assert final.tool_calls == ()
    assert final.text.startswith("I could not make this change")
