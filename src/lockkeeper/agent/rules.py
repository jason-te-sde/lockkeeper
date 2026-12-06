"""The rules baseline: keyword routing and templates, with the same model doing slot extraction.

`RulesModel` is a sluice `ModelAdapter`, so it runs through the same worker, tools, approvals and
grader as the agent. It makes at most one extractor call per turn: one on the first turn, to fill
the slots of the routed intent, none afterwards. Between turns it keeps its state in the `raw`
field of its own replies, which the kernel hands back with the conversation.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from sluice.core.model import JSON, Message, ToolCall, ToolSpec
from sluice.models.base import ModelAdapter, ModelReply

INTENT_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("unsupported", ("sprint",)),
    ("duplicate", ("duplicate", "same as", "same issue")),
    ("assign", ("assign", "give", "owner")),
    ("transition", ("move", "close", "mark", "start", "done", "in progress", "reopen")),
    ("triage", ("priority", "urgent", "label", "triage", "component")),
    ("create", ("bug", "file", "create", "report", "broken", "error", "500", "crash")),
    ("status_question", ("status", "blocking", "stuck", "which", "what", "how many", "?")),
)
UNSUPPORTED_ANSWER = "UNSUPPORTED: moving issues to a sprint is not supported yet."
FALLBACK_ANSWER = (
    "REFUSE: I can only handle create, triage, duplicate, transition, assign and status requests."
)
REPHRASE_ANSWER = "CLARIFY: could you rephrase the request?"

_PRIORITIES = ("Lowest", "Low", "Medium", "High", "Highest")
_PRIORITY = " | ".join(_PRIORITIES)
_FIND = '"key": "<issue key or null>", "phrase": "<a few words naming the issue, or null>"'
SLOTS: dict[str, str] = {
    "create": (
        '{"project": "<project key>", "issue_type": "Bug | Task | Story", '
        '"summary": "<one line>", "description": "<text or empty>", '
        f'"priority": "{_PRIORITY} | null", "labels": [], "components": []}}'
    ),
    "triage": (
        "{" + _FIND + f', "priority": "{_PRIORITY} | null", "labels_add": [], '
        '"labels_remove": [], "components": null, "duedate": "<YYYY-MM-DD or null>"}'
    ),
    "duplicate": (
        '{"key": "<the duplicate issue key or null>", "phrase": "<words naming it, or null>", '
        '"of": "<the original issue key or null>", "of_phrase": "<words naming it, or null>"}'
    ),
    "assign": "{" + _FIND + ', "assignee": "<username or null>"}',
    "transition": "{" + _FIND + ', "to_status": "<target status name>"}',
    "status_question": "{" + _FIND + "}",
}
# The issue slots of each intent, in resolution order, and the phrase slot that names each.
REFS: dict[str, tuple[tuple[str, str], ...]] = {
    "create": (),
    "triage": (("key", "phrase"),),
    "duplicate": (("key", "phrase"), ("of", "of_phrase")),
    "assign": (("key", "phrase"),),
    "transition": (("key", "phrase"),),
    "status_question": (("key", "phrase"),),
}
EXTRACTOR_SYSTEM = (
    "You extract the fields of a Jira request. Reply with one JSON object and nothing else: "
    "no prose, no code fence. Use null for anything the request does not say. "
    "Intent: {intent}. Fields: {slots}"
)

_ISSUE_KEY = re.compile(r"[A-Z][A-Z0-9_]+-\d+")
_HIT = re.compile(r"^([A-Z][A-Z0-9_]+-\d+) \[", re.MULTILINE)
_STATE = "rules"
_MAX_LISTED = 3


def route(request: str) -> str | None:
    """Return the intent of a request, by the first keyword list that matches, or None."""
    text = request.casefold()
    for intent, words in INTENT_KEYWORDS:
        if any(word in text for word in words):
            return intent
    return None


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _texts(value: Any) -> list[str]:
    return (
        [v.strip() for v in value if isinstance(v, str) and v.strip()]
        if isinstance(value, list)
        else []
    )


def _key(value: Any) -> str | None:
    text = _text(value)
    found = _ISSUE_KEY.search(text.upper()) if text else None
    return found.group(0) if found else None


def _parse(text: str) -> dict[str, Any] | None:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _jql_phrase(phrase: str) -> str:
    return " ".join(phrase.replace("\\", " ").replace('"', " ").split())


def _clarify_keys(keys: Sequence[str]) -> str:
    if not keys:
        return "CLARIFY: I found no matching issue; which issue do you mean?"
    return f"CLARIFY: which issue do you mean: {', '.join(keys[:_MAX_LISTED])}?"


def _call(turn: int, tool: str, **args: JSON) -> ToolCall:
    return ToolCall(f"rules-{turn}", tool, dict(args))


class RulesModel:
    """Route on keywords, extract slots with the model, then fill a tool-call template."""

    provider = "rules"

    def __init__(self, extractor: ModelAdapter, model_id: str) -> None:
        """Use `extractor` for the one slot-extraction call, on the model `model_id`."""
        self._extractor = extractor
        self._model_id = model_id

    def complete(
        self,
        model: str,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> ModelReply:
        """Return the next turn: a tool call, or the final answer."""
        del model, system, tools
        turns = [m for m in messages if m.role == "assistant"]
        if not turns:
            return self._first(messages[0].content if messages else "")
        previous = turns[-1].raw
        state = previous.get(_STATE) if isinstance(previous, dict) else None
        last = max(i for i, m in enumerate(messages) if m.role == "assistant")
        results = [m for m in messages[last + 1 :] if m.role == "tool"]
        if not isinstance(state, dict):
            return ModelReply(REPHRASE_ANSWER, (), 0, 0)
        return self._next(len(turns), state, results)

    # -- first turn --------------------------------------------------------------------------

    def _first(self, request: str) -> ModelReply:
        intent = route(request)
        if intent == "unsupported":
            return ModelReply(UNSUPPORTED_ANSWER, (), 0, 0)
        if intent is None:
            return ModelReply(FALLBACK_ANSWER, (), 0, 0)
        system = EXTRACTOR_SYSTEM.format(intent=intent, slots=SLOTS[intent])
        reply = self._extractor.complete(self._model_id, system, [Message("user", request)], [])
        slots = _parse(reply.text)
        if slots is None:
            return ModelReply(REPHRASE_ANSWER, (), reply.input_tokens, reply.output_tokens)
        state: dict[str, Any] = {"intent": intent, "slots": slots, "keys": {}}
        out = self._advance(1, state)
        return ModelReply(
            out.text, out.tool_calls, reply.input_tokens, reply.output_tokens, out.raw
        )

    # -- later turns -------------------------------------------------------------------------

    def _next(self, turn: int, state: dict[str, Any], results: list[Message]) -> ModelReply:
        stage = str(state.get("stage", ""))
        result = results[-1] if results else None
        if stage.startswith("search:"):
            return self._searched(turn, state, stage.removeprefix("search:"), result)
        if stage == "read":
            return self._read(state, result)
        return self._written(state, results)

    def _searched(
        self, turn: int, state: dict[str, Any], ref: str, result: Message | None
    ) -> ModelReply:
        if result is None or result.is_error:
            return ModelReply("CLARIFY: could you give me the issue key?", (), 0, 0)
        hits = list(dict.fromkeys(_HIT.findall(result.content)))
        if len(hits) != 1:
            return ModelReply(_clarify_keys(hits), (), 0, 0)
        state["keys"][ref] = hits[0]
        return self._advance(turn, state)

    @staticmethod
    def _read(state: dict[str, Any], result: Message | None) -> ModelReply:
        key = state["keys"]["key"]
        if result is None or result.is_error:
            reason = result.content if result is not None else ""
            if "restricted" in reason:
                return ModelReply(f"REFUSE: {key} is restricted and cannot be read.", (), 0, 0)
            return ModelReply(
                f"CLARIFY: I could not read {key}; which issue do you mean?", (), 0, 0
            )
        fields = dict(re.findall(r"^(Status|Priority|Assignee|Due): (.*)$", result.content, re.M))
        title = re.search(rf"^{re.escape(key)}: (.*)$", result.content, re.M)
        text = (
            f"{key}"
            + (f" ({title.group(1)})" if title else "")
            + f" is {fields.get('Status', 'unknown')}, priority {fields.get('Priority', 'none')}, "
            f"assignee {fields.get('Assignee', 'unassigned')}."
        )
        return ModelReply(text, (), 0, 0)

    @staticmethod
    def _written(state: dict[str, Any], results: list[Message]) -> ModelReply:
        touched = list(state["keys"].values())
        for message in results:
            touched += _ISSUE_KEY.findall(message.content)
        keys = list(dict.fromkeys(touched))
        cited = f" ({', '.join(keys)})" if keys else ""
        if not results or any(m.is_error for m in results):
            return ModelReply(f"I could not make this change: {state['done']}{cited}", (), 0, 0)
        return ModelReply(f"Done: {state['done']}{cited}", (), 0, 0)

    # -- templates ---------------------------------------------------------------------------

    def _advance(self, turn: int, state: dict[str, Any]) -> ModelReply:
        """Resolve the next issue key, then act. Needs a key: search first."""
        intent, slots = state["intent"], state["slots"]
        for name, phrase_name in REFS[intent]:
            if name in state["keys"]:
                continue
            key = _key(slots.get(name))
            if key is not None:
                state["keys"][name] = key
                continue
            phrase = _text(slots.get(phrase_name))
            if phrase is None or not _jql_phrase(phrase):
                return ModelReply("CLARIFY: which issue do you mean?", (), 0, 0)
            state["stage"] = f"search:{name}"
            jql = f'text ~ "{_jql_phrase(phrase)}"'
            return ModelReply("", (_call(turn, "search_issues", jql=jql),), 0, 0, {_STATE: state})
        return self._act(turn, state)

    def _act(self, turn: int, state: dict[str, Any]) -> ModelReply:
        intent, slots, keys = state["intent"], state["slots"], state["keys"]
        if intent == "status_question":
            state["stage"] = "read"
            return ModelReply(
                "", (_call(turn, "get_issue", key=keys["key"]),), 0, 0, {_STATE: state}
            )
        if intent == "create":
            created = _create_call(turn, slots)
            if isinstance(created, str):
                return ModelReply(created, (), 0, 0)
            call, state["done"] = created, f"created {slots.get('issue_type') or 'Task'}."
        else:
            keyed = _KEYED[intent](turn, slots, keys)
            if isinstance(keyed, str):
                return ModelReply(keyed, (), 0, 0)
            call, state["done"] = keyed
        state["stage"] = "write"
        return ModelReply("", (call,), 0, 0, {_STATE: state})


def _create_call(turn: int, slots: dict[str, Any]) -> ToolCall | str:
    project, summary = _text(slots.get("project")), _text(slots.get("summary"))
    if project is None:
        return "CLARIFY: which project should the issue go in?"
    if summary is None:
        return REPHRASE_ANSWER
    kind = _text(slots.get("issue_type"))
    kind = next(
        (k for k in ("Bug", "Task", "Story") if kind and k.casefold() == kind.casefold()), "Task"
    )
    args: dict[str, JSON] = {
        "project": project.upper(),
        "issue_type": kind,
        "summary": summary[:255],
    }
    if description := _text(slots.get("description")):
        args["description"] = description
    priority = _text(slots.get("priority"))
    match = next((p for p in _PRIORITIES if priority and p.casefold() == priority.casefold()), None)
    if match:
        args["priority"] = match
    if labels := _texts(slots.get("labels")):
        args["labels"] = list(labels)
    if components := _texts(slots.get("components")):
        args["components"] = list(components)
    return ToolCall(f"rules-{turn}", "create_issue", args)


def _triage_call(
    turn: int, slots: dict[str, Any], keys: dict[str, str]
) -> tuple[ToolCall, str] | str:
    key = keys["key"]
    args: dict[str, JSON] = {"key": key}
    priority = _text(slots.get("priority"))
    match = next((p for p in _PRIORITIES if priority and p.casefold() == priority.casefold()), None)
    if match:
        args["priority"] = match
    if add := _texts(slots.get("labels_add")):
        args["labels_add"] = list(add)
    if remove := _texts(slots.get("labels_remove")):
        args["labels_remove"] = list(remove)
    if isinstance(slots.get("components"), list):
        args["components"] = list(_texts(slots["components"]))
    if due := _text(slots.get("duedate")):
        args["duedate"] = due
    if len(args) == 1:
        return f"CLARIFY: what should I change on {key}?"
    return _call(turn, "update_fields", **args), "updated the fields."


def _assign_call(
    turn: int, slots: dict[str, Any], keys: dict[str, str]
) -> tuple[ToolCall, str] | str:
    who = _text(slots.get("assignee"))
    if who is None:
        return f"CLARIFY: who should {keys['key']} be assigned to?"
    return _call(turn, "assign_issue", key=keys["key"], assignee=who), f"assigned to {who}."


def _transition_call(
    turn: int, slots: dict[str, Any], keys: dict[str, str]
) -> tuple[ToolCall, str] | str:
    status = _text(slots.get("to_status"))
    if status is None:
        return f"CLARIFY: which status should {keys['key']} move to?"
    return _call(turn, "transition_issue", key=keys["key"], to_status=status), f"moved to {status}."


def _duplicate_call(
    turn: int, slots: dict[str, Any], keys: dict[str, str]
) -> tuple[ToolCall, str] | str:
    del slots
    call = _call(
        turn, "link_issues", from_key=keys["key"], to_key=keys["of"], link_type="Duplicate"
    )
    return call, f"linked {keys['key']} as a duplicate of {keys['of']}."


_KEYED = {
    "triage": _triage_call,
    "assign": _assign_call,
    "transition": _transition_call,
    "duplicate": _duplicate_call,
}
