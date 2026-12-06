"""A JQL subset for the mock Jira, with Jira's semantics for the cases that matter.

Supported: `AND`, `OR`, `NOT`, parentheses, the operators `=`, `!=`, `~`, `!~`, `in`, `not in`,
`is [not] EMPTY|NULL` (and `= EMPTY`, `!= EMPTY`), `<`, `<=`, `>`, `>=` on `duedate`, quoted
values with backslash escapes, and `ORDER BY field [ASC|DESC], ...`. Functions, `was`, `changed`
and custom fields are not supported and raise `JqlError`.
"""

from __future__ import annotations

import operator
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol

PRIORITY_LADDER = ("Lowest", "Low", "Medium", "High", "Highest")
_CATEGORY = {
    "to do": "new",
    "new": "new",
    "in progress": "indeterminate",
    "indeterminate": "indeterminate",
    "done": "done",
}
_KEYWORDS = {"and", "or", "not", "in", "is", "order", "by", "asc", "desc"}
_WORD = re.compile(r"""[^\s(),"'=!~<>]+""")


class JqlError(ValueError):
    """The JQL cannot be parsed or evaluated. The message is shown to the caller as is."""


class IssueView(Protocol):
    """The attributes of an issue that JQL reads."""

    @property
    def key(self) -> str:
        """Issue key."""
        ...

    @property
    def project(self) -> str:
        """Project key."""
        ...

    @property
    def issuetype(self) -> str:
        """Issue type name."""
        ...

    @property
    def summary(self) -> str:
        """Summary."""
        ...

    @property
    def description(self) -> str:
        """Description as plain text."""
        ...

    @property
    def status(self) -> str:
        """Status name."""
        ...

    @property
    def status_category(self) -> str:
        """Status category key: new, indeterminate or done."""
        ...

    @property
    def priority(self) -> str | None:
        """Priority name."""
        ...

    @property
    def labels(self) -> list[str]:
        """Labels."""
        ...

    @property
    def components(self) -> list[str]:
        """Component names."""
        ...

    @property
    def duedate(self) -> str | None:
        """Due date, YYYY-MM-DD."""
        ...

    @property
    def assignee(self) -> str | None:
        """Assignee account id."""
        ...

    @property
    def reporter(self) -> str | None:
        """Reporter account id."""
        ...

    @property
    def created_ms(self) -> int:
        """Creation time in epoch milliseconds."""
        ...

    @property
    def updated_ms(self) -> int:
        """Last update in epoch milliseconds."""
        ...


@dataclass(frozen=True)
class OrderTerm:
    """One ORDER BY term."""

    field: str
    descending: bool


@dataclass(frozen=True)
class Query:
    """A parsed query: a condition (None means every issue) and an ordering."""

    condition: Callable[[IssueView], bool] | None
    order: tuple[OrderTerm, ...]

    @property
    def bounded(self) -> bool:
        """Whether the query has at least one restriction, as the search endpoint requires."""
        return self.condition is not None

    def matches(self, issue: IssueView) -> bool:
        """Whether the issue satisfies the condition."""
        return self.condition is None or self.condition(issue)

    def sort(self, issues: Iterable[IssueView]) -> list[IssueView]:
        """Order issues by the ORDER BY terms. Ties keep their input order."""
        out = list(issues)
        for term in reversed(self.order):
            fn = _ORDERS[term.field]
            out.sort(key=fn, reverse=term.descending)
        return out


# -- field table -------------------------------------------------------------------------------


def _fold(value: str) -> str:
    return value.casefold()


def _exact(value: str) -> str:
    return value


def _category(value: str) -> str:
    return _CATEGORY.get(value.casefold(), value.casefold())


def _one(value: str | None) -> list[str]:
    return [value] if value else []


@dataclass(frozen=True)
class _Field:
    name: str
    values: Callable[[IssueView], list[str]]
    norm: Callable[[str], str] = _fold
    multi: bool = False
    text: bool = False
    ordered: bool = False


def _fields() -> dict[str, _Field]:
    f = [
        _Field("project", lambda i: [i.project]),
        _Field("key", lambda i: [i.key]),
        _Field("status", lambda i: [i.status]),
        _Field("statuscategory", lambda i: [i.status_category], norm=_category),
        _Field("priority", lambda i: _one(i.priority)),
        _Field("issuetype", lambda i: [i.issuetype]),
        _Field("labels", lambda i: list(i.labels), multi=True),
        _Field("component", lambda i: list(i.components), multi=True),
        _Field("assignee", lambda i: _one(i.assignee), norm=_exact),
        _Field("reporter", lambda i: _one(i.reporter), norm=_exact),
        _Field("summary", lambda i: _one(i.summary), text=True),
        _Field("description", lambda i: _one(i.description), text=True),
        _Field("text", lambda i: _one(i.summary) + _one(i.description), text=True),
        _Field("duedate", lambda i: _one(i.duedate), ordered=True),
    ]
    table = {x.name: x for x in f}
    table.update(issuekey=table["key"], components=table["component"], type=table["issuetype"])
    return table


_FIELDS = _fields()


def _key_number(i: IssueView) -> tuple[str, int]:
    project, _, num = i.key.rpartition("-")
    return project, int(num) if num.isdigit() else 0


def _nullable(value: str | None) -> tuple[int, str]:
    return (0, "") if value is None else (1, value.casefold())


def _rank(i: IssueView) -> int:
    ladder = [p.casefold() for p in PRIORITY_LADDER]
    return (
        ladder.index(i.priority.casefold())
        if i.priority and i.priority.casefold() in ladder
        else -1
    )


_ORDERS: dict[str, Callable[[IssueView], Any]] = {
    "key": _key_number,
    "issuekey": _key_number,
    "created": lambda i: i.created_ms,
    "updated": lambda i: i.updated_ms,
    "priority": _rank,
    "summary": lambda i: i.summary.casefold(),
    "status": lambda i: i.status.casefold(),
    "project": lambda i: i.project,
    "duedate": lambda i: _nullable(i.duedate),
    "assignee": lambda i: _nullable(i.assignee),
    "reporter": lambda i: _nullable(i.reporter),
    "issuetype": lambda i: i.issuetype.casefold(),
}


def _no_field(name: str) -> JqlError:
    return JqlError(f"Field '{name}' does not exist or you do not have permission to view it.")


# -- tokens ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Tok:
    kind: str  # "(", ")", ",", "op", "word", "str", "end"
    text: str
    pos: int

    @property
    def lower(self) -> str:
        return self.text.casefold() if self.kind == "word" else ""


def _tokenize(jql: str) -> list[_Tok]:
    out: list[_Tok] = []
    i = 0
    n = len(jql)
    while i < n:
        ch = jql[i]
        if ch.isspace():
            i += 1
        elif ch in "(),":
            out.append(_Tok(ch, ch, i))
            i += 1
        elif ch in "\"'":
            j = i + 1
            buf: list[str] = []
            while j < n and jql[j] != ch:
                if jql[j] == "\\" and j + 1 < n:
                    j += 1
                buf.append(jql[j])
                j += 1
            if j >= n:
                raise JqlError(
                    f"Error in the JQL Query: The quoted string at position {i} is not terminated."
                )
            out.append(_Tok("str", "".join(buf), i))
            i = j + 1
        elif ch in "=!~<>":
            two = jql[i : i + 2]
            op = two if two in ("!=", "!~", "<=", ">=") else ch
            if op == "!":
                raise JqlError(f"Error in the JQL Query: Illegal character '!' at position {i}.")
            out.append(_Tok("op", op, i))
            i += len(op)
        else:
            m = _WORD.match(jql, i)
            if m is None:  # pragma: no cover - every other character is handled above
                raise JqlError(f"Error in the JQL Query: Illegal character at position {i}.")
            out.append(_Tok("word", m.group(), i))
            i = m.end()
    out.append(_Tok("end", "", n))
    return out


# -- parser ------------------------------------------------------------------------------------

type _Cond = Callable[[IssueView], bool]
type _Value = tuple[str, bool]  # text, was quoted


class _Parser:
    def __init__(self, jql: str) -> None:
        self._toks = _tokenize(jql)
        self._at = 0

    def _peek(self, k: int = 0) -> _Tok:
        return self._toks[min(self._at + k, len(self._toks) - 1)]

    def _next(self) -> _Tok:
        tok = self._peek()
        self._at += 1
        return tok

    def _describe(self, tok: _Tok) -> str:
        return "the end of the query" if tok.kind == "end" else f"'{tok.text}'"

    def _expect(self, kind: str) -> _Tok:
        tok = self._next()
        if tok.kind != kind:
            raise JqlError(
                f"Error in the JQL Query: Expecting '{kind}' but got {self._describe(tok)} "
                f"at position {tok.pos}."
            )
        return tok

    def parse(self) -> Query:
        cond: _Cond | None = None
        if self._peek().kind != "end" and self._peek().lower != "order":
            cond = self._or()
        order = self._order()
        tok = self._peek()
        if tok.kind != "end":
            raise JqlError(
                f"Error in the JQL Query: Unexpected {self._describe(tok)} at position {tok.pos}."
            )
        return Query(cond, order)

    def _order(self) -> tuple[OrderTerm, ...]:
        if self._peek().lower != "order":
            return ()
        self._next()
        by = self._next()
        if by.lower != "by":
            raise JqlError(
                f"Error in the JQL Query: Expecting 'BY' after ORDER at position {by.pos}."
            )
        terms: list[OrderTerm] = []
        while True:
            name = self._next()
            if name.kind not in ("word", "str"):
                raise JqlError(
                    f"Error in the JQL Query: Expecting a field name at position {name.pos}."
                )
            field = name.text.casefold()
            if field not in _ORDERS:
                raise _no_field(name.text)
            descending = False
            if self._peek().lower in ("asc", "desc"):
                descending = self._next().lower == "desc"
            terms.append(OrderTerm(field, descending))
            if self._peek().kind != ",":
                return tuple(terms)
            self._next()

    def _or(self) -> _Cond:
        parts = [self._and()]
        while self._peek().lower == "or":
            self._next()
            parts.append(self._and())
        if len(parts) == 1:
            return parts[0]
        return lambda i: any(p(i) for p in parts)

    def _and(self) -> _Cond:
        parts = [self._not()]
        while self._peek().lower == "and":
            self._next()
            parts.append(self._not())
        if len(parts) == 1:
            return parts[0]
        return lambda i: all(p(i) for p in parts)

    def _not(self) -> _Cond:
        if self._peek().lower == "not":
            self._next()
            inner = self._not()
            return lambda i: not inner(i)
        if self._peek().kind == "(":
            self._next()
            inner = self._or()
            self._expect(")")
            return inner
        return self._clause()

    def _value(self) -> _Value:
        tok = self._next()
        if tok.kind == "str":
            return tok.text, True
        if tok.kind == "word" and tok.lower not in _KEYWORDS:
            if self._peek().kind == "(":
                raise JqlError(
                    f"Error in the JQL Query: The function '{tok.text}' is not supported."
                )
            return tok.text, False
        raise JqlError(
            f"Error in the JQL Query: Expecting a value but got {self._describe(tok)} "
            f"at position {tok.pos}."
        )

    def _clause(self) -> _Cond:
        name = self._next()
        if name.kind not in ("word", "str") or (name.kind == "word" and name.lower in _KEYWORDS):
            raise JqlError(
                f"Error in the JQL Query: Expecting a field name but got {self._describe(name)} "
                f"at position {name.pos}."
            )
        spec = _FIELDS.get(name.text.casefold())
        if spec is None:
            raise _no_field(name.text)
        op = self._operator()
        if op in ("is", "is not"):
            word = self._next()
            if word.kind != "word" or word.lower not in ("empty", "null"):
                raise JqlError(
                    f"Error in the JQL Query: Expecting EMPTY or NULL after '{op.upper()}' "
                    f"at position {word.pos}."
                )
            return _compile(spec, op, [])
        if op in ("in", "not in"):
            self._expect("(")
            values = [self._value()]
            while self._peek().kind == ",":
                self._next()
                values.append(self._value())
            self._expect(")")
            return _compile(spec, op, [v for v, _ in values])
        value, quoted = self._value()
        if not quoted and value.casefold() in ("empty", "null") and op in ("=", "!="):
            return _compile(spec, "is" if op == "=" else "is not", [])
        return _compile(spec, op, [value])

    def _operator(self) -> str:
        tok = self._next()
        if tok.kind == "op":
            return tok.text
        if tok.lower == "in":
            return "in"
        if tok.lower == "is":
            if self._peek().lower == "not":
                self._next()
                return "is not"
            return "is"
        if tok.lower == "not":
            nxt = self._next()
            if nxt.lower == "in":
                return "not in"
            raise JqlError(
                f"Error in the JQL Query: Expecting 'IN' after NOT at position {nxt.pos}."
            )
        raise JqlError(
            f"Error in the JQL Query: Expecting an operator but got {self._describe(tok)} "
            f"at position {tok.pos}."
        )


def _compile(spec: _Field, op: str, wanted: list[str]) -> _Cond:
    unsupported = JqlError(f"The operator '{op}' is not supported by the '{spec.name}' field.")
    if op in ("is", "is not"):
        want_empty = op == "is"
        return lambda i: (not spec.values(i)) == want_empty
    if op in ("~", "!~"):
        if not spec.text:
            raise unsupported
        needle = wanted[0].casefold()
        negate = op == "!~"
        return lambda i: any(needle in v.casefold() for v in spec.values(i)) != negate
    if spec.text:
        raise unsupported
    if op in ("<", "<=", ">", ">="):
        if not spec.ordered:
            raise unsupported
        try:
            bound = date.fromisoformat(wanted[0]).isoformat()
        except ValueError:
            raise JqlError(
                f"Date value '{wanted[0]}' for field '{spec.name}' is invalid."
            ) from None
        compare = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}[op]
        return lambda i: any(compare(v, bound) for v in spec.values(i))
    want = {spec.norm(v) for v in wanted}
    if op in ("=", "in"):
        return lambda i: bool({spec.norm(v) for v in spec.values(i)} & want)
    if op in ("!=", "not in"):
        if spec.multi:
            # Jira: a multi-valued field that is empty matches neither `in` nor `not in`.
            return lambda i: (
                bool(spec.values(i)) and not ({spec.norm(v) for v in spec.values(i)} & want)
            )
        return lambda i: not ({spec.norm(v) for v in spec.values(i)} & want)
    raise unsupported  # pragma: no cover - every operator is handled above


def parse(jql: str) -> Query:
    """Parse JQL into a `Query`.

    Raises:
        JqlError: The JQL is malformed, names an unknown field or uses an unsupported operator.
    """
    return _Parser(jql).parse()
