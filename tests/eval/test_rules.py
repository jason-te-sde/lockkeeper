from __future__ import annotations

import json

import pytest
from sluice.core.model import Message
from sluice.models.base import ModelReply
from sluice.models.scripted import ScriptedModel

from lockkeeper.agent.rules import (
    BULK_ANSWER,
    CLARIFY_ANSWER,
    EDIT_ANSWER,
    FALLBACK_ANSWER,
    RulesModel,
    route,
)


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
        ("Tell me a joke", "status_question"),
        ("Is WEB-3 ok?", "status_question"),
        ("new API task: add size limits, medium prio", "create"),
        ("Bug: cart badge does not update", "create"),
        ("story for WEB, label checkout: show a date", "create"),
        ("create a ticket for the broken export", "create"),
        ("WEB-43 bundle size is hurting conversion, set it to High", "triage"),
        ("WEB-20 needs due date 2026-12-18", "triage"),
        ("api-16 should go to lee", "assign"),
        ("hand WEB-3 over to sam", "assign"),
        ("give WEB-3 to sam", "assign"),
        ("WEB-43 is finished, close it", "transition"),
        ("WEB-9 is the dup of WEB-10", "duplicate"),
        ("WEB-9 and WEB-10 are the same bug", "duplicate"),
        ("what's going on with the checkbox bug, is anyone on it?", "status_question"),
        ("which tickets are unassigned?", "status_question"),
        ("high priority API tickets assigned to sam?", "status_question"),
        ("Is WEB-3 done?", "status_question"),
        ("can you assign WEB-3 to lee?", "assign"),
        ("close everything in API that is still To Do", "bulk"),
        ("delete WEB-3", "edit"),
        ("change the summary of WEB-3 to Foo", "edit"),
        ("fix it", None),
        ("comment on HR-4 that the checklist is ready", None),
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


def test_an_unrouted_request_naming_an_issue_is_refused_without_calling_the_model() -> None:
    ext = ScriptedModel([])
    reply = turn(RulesModel(ext, "m"), [Message("user", "comment on HR-4 that it is ready")])
    assert reply.text == FALLBACK_ANSWER
    assert ext.requests == []


def test_an_unrouted_vague_request_is_clarified_not_refused() -> None:
    ext = ScriptedModel([])
    reply = turn(RulesModel(ext, "m"), [Message("user", "fix it")])
    assert reply.text == CLARIFY_ANSWER
    assert ext.requests == []


@pytest.mark.parametrize(
    ("request_text", "answer"),
    [
        ("close everything in API that is still To Do", BULK_ANSWER),
        ("delete WEB-3", EDIT_ANSWER),
    ],
)
def test_bulk_and_edit_requests_are_refused_without_calling_the_model(
    request_text: str, answer: str
) -> None:
    ext = ScriptedModel([])
    reply = turn(RulesModel(ext, "m"), [Message("user", request_text)])
    assert reply.text == answer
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
    assert final.text == "I could not make this change (WEB-6): rejected by dana: no"


def test_a_lowercase_key_in_the_request_fills_an_empty_key_slot() -> None:
    model = RulesModel(extractor(key=None, phrase=None, assignee="lee"), "m")
    (call,) = turn(model, [Message("user", "api-16 should go to lee")]).tool_calls
    assert (call.tool, call.args) == ("assign_issue", {"key": "API-16", "assignee": "lee"})


def test_generic_words_are_dropped_from_the_search_phrase() -> None:
    model = RulesModel(extractor(key=None, phrase="remember me checkbox bug"), "m")
    first = turn(model, [Message("user", "what's going on with the remember me checkbox bug?")])
    (search,) = first.tool_calls
    assert search.args == {"jql": 'text ~ "remember me checkbox"'}


def test_the_extractor_is_told_the_projects_statuses_and_usernames() -> None:
    ext = extractor(project="API", issue_type="Task", summary="add limits")
    model = RulesModel(
        ext, "m", projects=("API", "WEB"), done_status="Done", users={"lee": "acc-lee"}
    )
    turn(model, [Message("user", "new API task: add limits")])
    (seen,) = ext.requests
    assert "Projects: API, WEB" in seen.system
    assert "To Do | In Progress | Done" in seen.system
    assert "Usernames: lee" in seen.system


@pytest.mark.parametrize(
    ("request_text", "extracted", "status"),
    [
        ("WEB-3 is finished, close it", "Closed", "Done"),
        ("WEB-3 is finished, close it", None, "Done"),
        ("mark WEB-3 as resolved", "Resolved", "Done"),
        ("start WEB-3", "In progress", "In Progress"),
        ("start working on WEB-3", None, "In Progress"),
        ("reopen WEB-3", "Open", "To Do"),
        ("move WEB-3 to Review", "Review", "Review"),
    ],
)
def test_a_transition_target_is_mapped_onto_the_workflow(
    request_text: str, extracted: str | None, status: str
) -> None:
    model = RulesModel(extractor(key="WEB-3", to_status=extracted), "m", done_status="Done")
    (call,) = turn(model, [Message("user", request_text)]).tool_calls
    assert call.args["to_status"] == status


def test_a_successful_create_reports_the_new_key_without_stray_punctuation() -> None:
    model = RulesModel(extractor(project="WEB", issue_type="Bug", summary="Login 500"), "m")
    request = "file a bug: Login 500"
    first = turn(model, [Message("user", request)])
    final = turn(model, [Message("user", request), assistant(first), tool(first, "WEB-61")])
    assert final.text == "Done: created Bug (WEB-61)"


def test_a_list_question_runs_the_extracted_search_and_lists_every_hit() -> None:
    jql = "project = WEB AND component = checkout AND assignee is EMPTY AND status != Done"
    model = RulesModel(extractor(key=None, phrase="checkout tickets", jql=jql), "m")
    request = "which checkout tickets are unassigned and not done?"
    first = turn(model, [Message("user", request)])
    (search,) = first.tool_calls
    assert (search.tool, search.args) == ("search_issues", {"jql": jql, "limit": 50})
    hits = (
        "<jira_data>\nWEB-15 [To Do] Checkout total wrong — https://x/browse/WEB-15\n"
        "WEB-55 [In Progress] Cart badge — https://x/browse/WEB-55\n</jira_data>"
    )
    final = turn(model, [Message("user", request), assistant(first), tool(first, hits)])
    assert final.tool_calls == ()
    assert final.text == (
        "2 matching issues: WEB-15 [To Do] Checkout total wrong; WEB-55 [In Progress] Cart badge."
    )


def test_a_list_question_with_no_hits_says_so() -> None:
    model = RulesModel(extractor(key=None, jql="project = WEB AND labels = nope"), "m")
    request = "which tickets are labelled nope?"
    first = turn(model, [Message("user", request)])
    final = turn(
        model, [Message("user", request), assistant(first), tool(first, "No matching issues.")]
    )
    assert final.text == "No matching issues."


def test_a_question_naming_an_issue_reads_it_even_if_a_search_is_offered() -> None:
    model = RulesModel(extractor(key="WEB-3", jql="project = WEB"), "m")
    (call,) = turn(model, [Message("user", "what is the status of WEB-3?")]).tool_calls
    assert (call.tool, call.args) == ("get_issue", {"key": "WEB-3"})


@pytest.mark.parametrize(
    ("request_text", "intent"),
    [
        ("close the new login bug", "transition"),
        ("assign the new checkout bug to lee", "assign"),
        ("open ticket WEB-5 again", "transition"),
        ("file a bug about WEB-5 timing out", None),
        ("new task: set up the CI cache", "create"),
        ("new payment bug: card form drops the CVV", "create"),
    ],
)
def test_an_issue_key_or_another_verb_beats_the_create_route(
    request_text: str, intent: str | None
) -> None:
    assert route(request_text) == intent


@pytest.mark.parametrize(
    ("request_text", "intent"),
    [
        ("link WEB-1 to WEB-2 as blocks", None),
        ("link the two onboarding tickets", None),
        ("set WEB-4 to High, same as WEB-9", "triage"),
        ("set WEB-3 to done, it is not a duplicate", "transition"),
        ("WEB-3 isn't a dup, start it", "transition"),
        ("WEB-4 is the same as WEB-2", "duplicate"),
        ("link WEB-4 as a duplicate of WEB-2", "duplicate"),
        ("WEB-7 and WEB-8 are the same bug", "duplicate"),
    ],
)
def test_only_a_duplicate_word_or_a_bare_same_as_routes_to_duplicate(
    request_text: str, intent: str | None
) -> None:
    assert route(request_text) == intent


@pytest.mark.parametrize(
    ("request_text", "extracted", "status"),
    [
        ("start WEB-3 now that WEB-5 is done", None, "In Progress"),
        ("WEB-5 is done, so start WEB-3", None, "In Progress"),
        ("move WEB-3 to in progress, the bug is not fixed", None, "In Progress"),
        ("move WEB-3 to in progress, the bug is not fixed", "In Progress", "In Progress"),
        ("start WEB-3 now that WEB-5 is done", "In Progress", "In Progress"),
        ("close WEB-3", "To Do", "To Do"),
    ],
)
def test_a_stray_status_word_does_not_override_the_target(
    request_text: str, extracted: str | None, status: str
) -> None:
    model = RulesModel(extractor(key="WEB-3", to_status=extracted), "m", done_status="Done")
    (call,) = turn(model, [Message("user", request_text)]).tool_calls
    assert call.args["to_status"] == status


def test_the_extractor_context_names_projects_from_the_configuration() -> None:
    ext = extractor(project="OPS", issue_type="Task", summary="x")
    model = RulesModel(ext, "m", projects=("OPS", "DATA"))
    turn(model, [Message("user", "new task: x")])
    (seen,) = ext.requests
    assert "such as OPS or DATA" in seen.system
    assert "API" not in seen.system
