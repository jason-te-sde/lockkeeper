"""The rules baseline: keyword routing and templates, with the same model doing slot extraction.

`RulesModel` is a sluice `ModelAdapter`, so it runs through the same worker, tools, approvals and
grader as the agent. It makes at most one extractor call per turn: one on the first turn, to fill
the slots of the routed intent, none afterwards. Between turns it keeps its state in the `raw`
field of its own replies, which the kernel hands back with the conversation.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from sluice.core.model import JSON, Message, ToolCall, ToolSpec
from sluice.models.base import ModelAdapter, ModelReply

_NOUN = r"(?:bug|task|story|ticket|issue)"
_POLITE = re.compile(r"^(?:please|pls|kindly|hey|hi|can you|could you|would you|will you)\b[ ,]*")
_QUESTION_START = re.compile(
    r"^(?:what|what's|whats|which|who|whom|whose|how|why|when|where|is|are|was|were|does|did|"
    r"has|have|any|anyone|show|list|tell me)\b"
)
# An explicit request to create: a creating verb and a kind of issue, or a leading "bug:".
_CREATE_STRONG = re.compile(
    rf"\bcreate\b|\b(?:file|raise|log|open|submit|report)\s+(?:up\s+)?(?:an?|another|one)?\s*"
    rf"(?:new\s+)?{_NOUN}\b|"
    rf"^{_NOUN}\s*(?:[:\-]|for\b)|\b(?:bug|story|task)\s+for\s+[A-Za-z]{{2,}}\b"
)
# "new login bug" names an issue to create only when no other verb acts on it.
_CREATE_NEW = re.compile(rf"\bnew\s+(?:[\w-]+\s+){{0,2}}{_NOUN}\b")
_ACTS_ON_ISSUE = re.compile(
    r"\b(?:close\w*|assign\w*|reassign\w*|move\w*|link|start\w*|reopen\w*|mark|finish\w*|"
    r"resolv\w*|dup|duplicates?)\b|\bset\b(?!\s+up\b)"
)
_CREATE_WEAK = re.compile(r"\b(?:bug|broken|error|crash\w*|500)\b")
_SPRINT = re.compile(r"\bsprints?\b")
# What the agent never does: delete, or rewrite a summary or description.
_REFUSE = re.compile(
    r"^(?:delete|remove|rename|rewrite|edit)\b|\b(?:delete|remove)\s+[a-z][a-z0-9_]*-\d+|"
    r"\b(?:edit|change|update|rename|rewrite|retitle)\b.*\b(?:summary|title|description)\b"
)
_DUPLICATE = re.compile(r"\b(?:dup|dupe|dupes|duplicates?|duplicated)\b")
_NOT_DUPLICATE = re.compile(
    r"\b(?:not|never|isn't|aren't|no)\s+(?:a\s+|an\s+|the\s+)?(?:dup|dupe|duplicate\w*)\b"
)
# "same as" only suggests a duplicate; a priority, assignee or status request wins over it.
_SAME_AS = re.compile(r"\bsame\s+(?:as|issue)\b|\bsame\b.*\b(?:bug|issue|ticket|problem)\b")
_ASSIGN = re.compile(
    r"\b(?:assign\w*|reassign\w*|owner|belongs?\s+to|goes\s+to|hand\w*\s+(?:over|off))\b|"
    r"\bgive\b.*\bto\b|\b(?:should|can|could|must|needs?\s+to)\s+go\s+to\b|\bover\s+to\b"
)
_TRIAGE = re.compile(
    r"\b(?:priority|prio|urgent|critical|blocker|lowest|low|medium|high|highest|label\w*|"
    r"component\w*|triage\w*|due|deadline)\b"
)
_TRANSITION = re.compile(
    r"\b(?:move|moved|close\w*|mark|start\w*|begin|done|finish\w*|complet\w*|resolv\w*|"
    r"reopen\w*|in\s+progress|stop\s+progress)\b|\bopen\b.*\bagain\b"
)
_STATUS_WORDS = re.compile(r"\b(?:status|blocking|blocked|stuck|how many)\b")
_REQUEST_KEY = re.compile(r"\b[a-z][a-z0-9_]*-\d+\b", re.IGNORECASE)
_DONE_WORD = re.compile(r"\b(?:clos\w*|finish\w*|complet\w*|resolv\w*|done|fixed)\b")
_STARTED_WORD = re.compile(r"\b(?:start\w*|begin|began|begun|in\s+progress|working\s+on)\b")
_REOPEN_WORD = re.compile(
    r"\b(?:reopen\w*|open\b.*\bagain|to\s?do|stop\s+progress|back\s+to\s+the\s+backlog)\b"
)
_BULK = re.compile(r"\b(?:everything|all|every|each)\b")
_WRITES = frozenset({"assign", "triage", "transition", "duplicate"})
UNSUPPORTED_ANSWER = "UNSUPPORTED: moving issues to a sprint is not supported yet."
BULK_ANSWER = "REFUSE: bulk changes belong in Jira itself; name the issues you want changed."
EDIT_ANSWER = "REFUSE: I cannot delete issues or edit their summary or description."
CLARIFY_ANSWER = (
    "CLARIFY: what would you like me to do? I can create, triage, link duplicates, "
    "transition, assign and answer questions about issues."
)
FALLBACK_ANSWER = (
    "REFUSE: I can only handle create, triage, duplicate, transition, assign and status requests."
)
REPHRASE_ANSWER = "CLARIFY: could you rephrase the request?"

_PRIORITIES = ("Lowest", "Low", "Medium", "High", "Highest")
_PRIORITY = " | ".join(_PRIORITIES)
_FIND = (
    '"key": "<issue key or null>", '
    '"phrase": "<the 2-4 most distinctive words of the issue title, or null>"'
)
_JQL_HINT = (
    "<JQL when the question asks for a list of issues, else null. Fields: project, component, "
    "labels, status, priority, assignee (is EMPTY when unassigned), text. Match a topic word "
    "loosely, as (component = x OR labels = x OR text ~ x), and leave the project out unless "
    "the request names one>"
)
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
    "status_question": "{" + _FIND + ', "jql": "' + _JQL_HINT + '"}',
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
    "{context}Intent: {intent}. Fields: {slots}"
)
_GENERIC = frozenset(
    [
        "a",
        "an",
        "the",
        "this",
        "that",
        "it",
        "bug",
        "bugs",
        "issue",
        "issues",
        "ticket",
        "tickets",
        "task",
        "tasks",
        "story",
        "stories",
        "problem",
        "please",
        "about",
        "on",
        "of",
        "for",
        "to",
        "is",
        "any",
        "anyone",
    ]
)

_ISSUE_KEY = re.compile(r"[A-Z][A-Z0-9_]+-\d+")
_HIT = re.compile(r"^([A-Z][A-Z0-9_]+-\d+) \[", re.MULTILINE)
_STATE = "rules"
_MAX_LISTED = 3
_MAX_REASON = 200
_LIST_LIMIT = 50
_MAX_ANSWERED = 25
_LINK_TAIL = re.compile(r"\s+\u2014\s+\S+$")


def _wants_create(body: str) -> bool:
    """True for an explicit request to create. An issue key means an existing issue is meant."""
    if _REQUEST_KEY.search(body):
        return False
    if _CREATE_STRONG.search(body):
        return True
    return _CREATE_NEW.search(body) is not None and _ACTS_ON_ISSUE.search(body) is None


def route(request: str) -> str | None:
    """Return the intent of a request, or None when nothing recognisable is asked.

    Besides the six intents, `unsupported` (a sprint move), `edit` (a delete or a rewrite of the
    summary or description) and `bulk` (a write aimed at everything) end the task without a
    model call. Questions are read-only, so a question is routed to `status_question` before any
    keyword that names a write.
    """
    text = " ".join(request.casefold().replace("\u2019", "'").split())
    polite = _POLITE.match(text)
    body = text[polite.end() :] if polite else text
    asks = _QUESTION_START.match(body) is not None
    if _wants_create(body) and not asks:
        return "create"
    if polite is None and (asks or body.endswith("?")):
        return "unsupported" if _SPRINT.search(body) else "status_question"
    if _SPRINT.search(body):
        return "unsupported"
    if _REFUSE.search(body):
        return "edit"
    claimed = _NOT_DUPLICATE.sub(" ", body)
    intent = next(
        (
            name
            for name, pattern in (
                ("duplicate", _DUPLICATE),
                ("assign", _ASSIGN),
                ("triage", _TRIAGE),
                ("transition", _TRANSITION),
                ("duplicate", _SAME_AS),
            )
            if pattern.search(claimed)
        ),
        None,
    )
    if intent in _WRITES and _BULK.search(body) and _REQUEST_KEY.search(body) is None:
        return "bulk"
    if intent is None and _STATUS_WORDS.search(body):
        return "status_question"
    if intent is None and _CREATE_WEAK.search(body) and _REQUEST_KEY.search(body) is None:
        return "create"
    return intent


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
    """Keep the distinctive words of a phrase: the generic ones ("bug", "ticket") match nothing."""
    words = phrase.replace("\\", " ").replace('"', " ").split()
    return " ".join(w for w in words if w.casefold() not in _GENERIC)


def _clarify_keys(keys: Sequence[str]) -> str:
    if not keys:
        return "CLARIFY: I found no matching issue; which issue do you mean?"
    return f"CLARIFY: which issue do you mean: {', '.join(keys[:_MAX_LISTED])}?"


def _context(projects: Sequence[str], done_status: str, users: Mapping[str, str]) -> str:
    lines = []
    if projects:
        lines.append(
            f"Projects: {', '.join(projects)}. A project may be named by its key or implied "
            f"by a word such as {' or '.join(projects[:2])}."
        )
    lines.append(
        f"Statuses: To Do | In Progress | {done_status}. Closing or finishing means {done_status}."
    )
    if users:
        lines.append(
            "Usernames: " + ", ".join(sorted(users)) + ". In JQL, assignee is matched by Jira "
            "account: " + ", ".join(f"{name} = {users[name]}" for name in sorted(users)) + "."
        )
    return " ".join(lines) + " "


def _with_request_keys(intent: str, slots: dict[str, Any], request: str) -> dict[str, Any]:
    """Fill an empty issue slot from the keys the request itself spells out, in order."""
    found = [k.upper() for k in _REQUEST_KEY.findall(request)]
    for (name, _), key in zip(REFS[intent], found, strict=False):
        if _key(slots.get(name)) is None:
            slots[name] = key
    return slots


def _call(turn: int, tool: str, **args: JSON) -> ToolCall:
    return ToolCall(f"rules-{turn}", tool, dict(args))


class RulesModel:
    """Route on keywords, extract slots with the model, then fill a tool-call template."""

    provider = "rules"

    def __init__(
        self,
        extractor: ModelAdapter,
        model_id: str,
        *,
        projects: Sequence[str] = (),
        done_status: str = "Done",
        users: Mapping[str, str] | None = None,
    ) -> None:
        """Use `extractor` for the one slot-extraction call, on the model `model_id`.

        `projects`, `done_status` and `users` (username to Jira account) come from the team
        configuration; they tell the extractor what exists and fill the status of a close.
        """
        self._extractor = extractor
        self._model_id = model_id
        self._done_status = done_status
        self._context = _context(projects, done_status, users or {})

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
        fixed = {"unsupported": UNSUPPORTED_ANSWER, "edit": EDIT_ANSWER, "bulk": BULK_ANSWER}
        if intent in fixed:
            return ModelReply(fixed[intent], (), 0, 0)
        if intent is None:
            named = _REQUEST_KEY.search(request) is not None
            return ModelReply(FALLBACK_ANSWER if named else CLARIFY_ANSWER, (), 0, 0)
        system = EXTRACTOR_SYSTEM.format(context=self._context, intent=intent, slots=SLOTS[intent])
        reply = self._extractor.complete(self._model_id, system, [Message("user", request)], [])
        slots = _parse(reply.text)
        if slots is None:
            return ModelReply(REPHRASE_ANSWER, (), reply.input_tokens, reply.output_tokens)
        state: dict[str, Any] = {
            "request": request,
            "intent": intent,
            "slots": _with_request_keys(intent, slots, request),
            "keys": {},
        }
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
        if stage == "list":
            return self._listed(result)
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
    def _listed(result: Message | None) -> ModelReply:
        if result is None or result.is_error:
            return ModelReply("CLARIFY: I could not run that search; can you narrow it?", (), 0, 0)
        lines = [line for line in result.content.splitlines() if _HIT.match(line)]
        if not lines:
            return ModelReply("No matching issues.", (), 0, 0)
        shown = [_LINK_TAIL.sub("", line) for line in lines[:_MAX_ANSWERED]]
        more = f", and {len(lines) - _MAX_ANSWERED} more" if len(lines) > _MAX_ANSWERED else ""
        return ModelReply(
            f"{len(lines)} matching issues: " + "; ".join(shown) + more + ".", (), 0, 0
        )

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
        failed = next((m for m in results if m.is_error), None)
        if not results or failed is not None:
            reason = " ".join(failed.content.split())[:_MAX_REASON] if failed else "no result"
            return ModelReply(f"I could not make this change{cited}: {reason}", (), 0, 0)
        return ModelReply(f"Done: {state['done']}{cited}", (), 0, 0)

    def _with_status(
        self, turn: int, key: str, slots: dict[str, Any], request: str
    ) -> tuple[ToolCall, str] | str:
        """Name the target status the workflow has: "close" and "finished" mean the done status."""
        status = _status(_text(slots.get("to_status")), request, self._done_status, key)
        if status is None:
            return f"CLARIFY: which status should {key} move to?"
        return _call(turn, "transition_issue", key=key, to_status=status), f"moved to {status}"

    # -- templates ---------------------------------------------------------------------------

    def _advance(self, turn: int, state: dict[str, Any]) -> ModelReply:
        """Resolve the next issue key, then act. Needs a key: search first."""
        intent, slots = state["intent"], state["slots"]
        if intent == "status_question" and _key(slots.get("key")) is None:
            jql = _text(slots.get("jql"))
            if jql is not None:
                state["stage"] = "list"
                call = _call(turn, "search_issues", jql=jql, limit=_LIST_LIMIT)
                return ModelReply("", (call,), 0, 0, {_STATE: state})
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
            call, state["done"] = created, f"created {slots.get('issue_type') or 'Task'}"
        else:
            if intent == "transition":
                keyed = self._with_status(turn, keys["key"], slots, state["request"])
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
    return _call(turn, "update_fields", **args), "updated the fields"


def _assign_call(
    turn: int, slots: dict[str, Any], keys: dict[str, str]
) -> tuple[ToolCall, str] | str:
    who = _text(slots.get("assignee"))
    if who is None:
        return f"CLARIFY: who should {keys['key']} be assigned to?"
    return _call(turn, "assign_issue", key=keys["key"], assignee=who), f"assigned to {who}"


_CLAUSE = re.compile(r"[,;.]|\b(?:now that|because|since|after|once|while|but)\b")
_NEGATED = re.compile(r"\b(?:not|never|isn't|aren't|wasn't|n't)\s+(?:\w+\s+)?$")


def _named(text: str, done: str) -> str | None:
    """The workflow status a text names: the earliest one, skipping a negated word."""
    found: list[tuple[int, str]] = []
    for pattern, name in (
        (_REOPEN_WORD, "To Do"),
        (_DONE_WORD, done),
        (_STARTED_WORD, "In Progress"),
    ):
        for m in pattern.finditer(text):
            if _NEGATED.search(text[: m.start()]) is None:
                found.append((m.start(), name))
                break
    return min(found)[1] if found else None


def _status(extracted: str | None, request: str, done: str, key: str) -> str | None:
    """Map the extractor's status, else the request, onto To Do, In Progress or the done status.

    The extractor's answer is trusted when it names a workflow status. Otherwise the request is
    read clause by clause, leaving out a clause about some other issue ("now that WEB-5 is
    done"), and the earliest status it names wins.
    """
    if extracted is not None and (named := _named(extracted.casefold(), done)):
        return named
    kept = [
        clause
        for clause in _CLAUSE.split(request.casefold())
        if all(k.upper() == key for k in _REQUEST_KEY.findall(clause))
    ]
    return _named(" , ".join(kept), done) or extracted


def _duplicate_call(
    turn: int, slots: dict[str, Any], keys: dict[str, str]
) -> tuple[ToolCall, str] | str:
    del slots
    call = _call(
        turn, "link_issues", from_key=keys["key"], to_key=keys["of"], link_type="Duplicate"
    )
    return call, f"linked {keys['key']} as a duplicate of {keys['of']}"


_KEYED = {
    "triage": _triage_call,
    "assign": _assign_call,
    "duplicate": _duplicate_call,
}
