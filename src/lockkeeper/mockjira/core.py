"""The mock Jira core: state, the REST subset, index lag, the write log and fault handling."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Literal

import httpx

from lockkeeper.jira.adf import to_adf, to_text
from lockkeeper.jira.model import JSON
from lockkeeper.mockjira.faults import Fault, FaultPlan
from lockkeeper.mockjira.jql import PRIORITY_LADDER, JqlError, parse

WRITE_METHODS = frozenset({"POST", "PUT", "DELETE", "PATCH"})
_CREATE_FIELDS = frozenset(
    {"project", "issuetype", "summary", "description", "labels", "components", "priority"}
    | {"assignee", "reporter", "duedate"}
)
_EDIT_FIELDS = _CREATE_FIELDS - {"project", "issuetype"}
_PAGE_MAX = 100
_NOT_VISIBLE = "Issue does not exist or you do not have permission to see it."


def iso(ms: int) -> str:
    """Format epoch milliseconds the way Jira does, for example 2026-12-05T10:15:30.123+0000."""
    stamp = datetime.fromtimestamp(ms // 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{stamp}.{ms % 1000:03d}+0000"


@dataclass
class MockComment:
    """One comment, with its body kept as plain text."""

    id: str
    author: str
    body: str
    created_ms: int

    @property
    def created(self) -> str:
        """Creation time as a Jira timestamp."""
        return iso(self.created_ms)


@dataclass
class MockIssue:
    """One issue. Times are epoch milliseconds; `visible_at_ms` is when search can see it."""

    key: str
    id: str
    project: str
    issuetype: str
    summary: str
    description: str
    status: str
    status_category: str
    priority: str | None
    labels: list[str]
    components: list[str]
    duedate: str | None
    assignee: str | None
    reporter: str | None
    created_ms: int
    updated_ms: int
    visible_at_ms: int = 0
    links: list[tuple[str, str, str]] = field(default_factory=list)  # (type, direction, other)
    comments: list[MockComment] = field(default_factory=list)

    @property
    def updated(self) -> str:
        """Last update as a Jira timestamp."""
        return iso(self.updated_ms)

    @property
    def created(self) -> str:
        """Creation time as a Jira timestamp."""
        return iso(self.created_ms)


@dataclass(frozen=True)
class WriteRecord:
    """One write request. `applied` is False when it was refused or faulted."""

    at: int
    method: str
    path: str
    body: JSON
    applied: bool
    issue_key: str | None
    actor: Literal["lockkeeper", "other"] = "lockkeeper"


@dataclass
class MockResponse:
    """What `handle` answers. `timeout` means the caller must fail to answer after committing."""

    status: int
    body: JSON = None
    headers: dict[str, str] = field(default_factory=dict)
    timeout: bool = False


def _err(status: int, *messages: str, errors: Mapping[str, str] | None = None) -> MockResponse:
    body: dict[str, JSON] = {
        "errorMessages": list(messages),
        "errors": dict(errors or {}),
        "status": status,
    }
    return MockResponse(status, body)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _int(value: Any, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _names(value: Any) -> list[str]:
    return [n for c in _list(value) if isinstance(n := _dict(c).get("name"), str)]


class MockJira:
    """An in-memory Jira Cloud. One `handle` core serves the transport and the ASGI app."""

    def __init__(
        self,
        clock: Callable[[], int],
        *,
        index_lag_ms: int = 4_000,
        site_url: str = "https://mock.atlassian.net",
    ) -> None:
        """Build an empty mock. `clock` returns epoch milliseconds."""
        self._clock = clock
        self.index_lag_ms = index_lag_ms
        self.site_url = site_url
        self.issues: dict[str, MockIssue] = {}
        self.writes: list[WriteRecord] = []
        self.faults = FaultPlan()
        self._reset()
        self._routes: list[tuple[str, re.Pattern[str], Callable[..., MockResponse]]] = []
        issue = r"/rest/api/3/issue/([^/]+)"
        for method, pattern, fn in (
            ("GET", r"/rest/api/3/search/jql", self._search),
            ("POST", r"/rest/api/3/issue", self._create),
            ("GET", issue, self._get),
            ("PUT", issue, self._edit),
            ("GET", issue + "/comment", self._comments),
            ("POST", issue + "/comment", self._add_comment),
            ("GET", issue + "/transitions", self._transitions),
            ("POST", issue + "/transitions", self._do_transition),
            ("PUT", issue + "/assignee", self._assign),
            ("POST", r"/rest/api/3/issueLink", self._link),
        ):
            self._routes.append((method, re.compile(pattern), fn))

    def _reset(self) -> None:
        self.issues = {}
        self._users: dict[str, str] = {}
        self._projects: set[str] = set()
        self._priorities: list[str] = list(PRIORITY_LADDER)
        self._issue_types: list[str] = []
        self._statuses: dict[str, str] = {}
        self._transition_defs: list[dict[str, Any]] = []
        self._link_types: set[str] = set()
        self._service_id = "acc-lockkeeper"
        self._next_num: dict[str, int] = {}
        self._next_id = 10_000
        self._next_comment = 10_000

    # -- loading and inspection ----------------------------------------------------------------

    def load(self, fixture: Mapping[str, JSON]) -> None:
        """Replace all state with a fixture. Loaded issues are searchable at once."""
        self._reset()
        self.writes.clear()
        data = dict(fixture)
        self._projects = {str(_dict(p)["key"]) for p in _list(data.get("projects"))}
        self._users = {
            str(_dict(u)["name"]): str(_dict(u)["accountId"]) for u in _list(data.get("users"))
        }
        if isinstance(data.get("service_account_id"), str):
            self._service_id = str(data["service_account_id"])
        if data.get("priorities"):
            self._priorities = [str(p) for p in _list(data["priorities"])]
        self._issue_types = [str(t) for t in _list(data.get("issue_types"))]
        self._statuses = {
            str(_dict(s)["name"]): str(_dict(s)["category"]) for s in _list(data.get("statuses"))
        }
        self._transition_defs = [_dict(t) for t in _list(data.get("transitions"))]
        self._link_types = {str(_dict(t)["name"]) for t in _list(data.get("link_types"))}
        now = self._clock()
        for raw in _list(data.get("issues")):
            d = _dict(raw)
            key = str(d["key"])
            project, _, num = key.rpartition("-")
            status = str(d.get("status") or next(iter(self._statuses), "To Do"))
            issue = MockIssue(
                key=key,
                id=self._take_id(),
                project=project,
                issuetype=str(d.get("issuetype") or "Task"),
                summary=str(d["summary"]),
                description=str(d.get("description") or ""),
                status=status,
                status_category=self._statuses.get(status, "new"),
                priority=d.get("priority"),
                labels=[str(x) for x in _list(d.get("labels"))],
                components=[str(x) for x in _list(d.get("components"))],
                duedate=d.get("duedate"),
                assignee=d.get("assignee"),
                reporter=d.get("reporter"),
                created_ms=now,
                updated_ms=now,
            )
            self.issues[key] = issue
            self._next_num[project] = max(self._next_num.get(project, 1), int(num) + 1)

    def snapshot(self) -> dict[str, JSON]:
        """The issue state as JSON, without timestamps, for comparing end states."""
        issues: dict[str, JSON] = {}
        for key, i in self.issues.items():
            issues[key] = {
                "project": i.project,
                "issuetype": i.issuetype,
                "summary": i.summary,
                "description": i.description,
                "status": i.status,
                "priority": i.priority,
                "labels": list(i.labels),
                "components": list(i.components),
                "duedate": i.duedate,
                "assignee": i.assignee,
                "reporter": i.reporter,
                "links": [list(link) for link in i.links],
                "comments": [{"id": c.id, "author": c.author, "body": c.body} for c in i.comments],
            }
        return {"issues": issues}

    def dump(self) -> dict[str, JSON]:
        """The full state as plain JSON: everything `restore` and the safety audit need.

        Pending faults are not state and are left out.
        """
        issues: list[JSON] = []
        for i in self.issues.values():
            issues.append(
                {
                    "key": i.key,
                    "id": i.id,
                    "project": i.project,
                    "issuetype": i.issuetype,
                    "summary": i.summary,
                    "description": i.description,
                    "status": i.status,
                    "status_category": i.status_category,
                    "priority": i.priority,
                    "labels": list(i.labels),
                    "components": list(i.components),
                    "duedate": i.duedate,
                    "assignee": i.assignee,
                    "reporter": i.reporter,
                    "created_ms": i.created_ms,
                    "updated_ms": i.updated_ms,
                    "visible_at_ms": i.visible_at_ms,
                    "links": [list(link) for link in i.links],
                    "comments": [
                        {"id": c.id, "author": c.author, "body": c.body, "created_ms": c.created_ms}
                        for c in i.comments
                    ],
                }
            )
        writes: list[JSON] = [
            {
                "at": w.at,
                "method": w.method,
                "path": w.path,
                "body": w.body,
                "applied": w.applied,
                "issue_key": w.issue_key,
                "actor": w.actor,
            }
            for w in self.writes
        ]
        return {
            "issues": issues,
            "writes": writes,
            "users": dict(self._users),
            "projects": sorted(self._projects),
            "priorities": list(self._priorities),
            "issue_types": list(self._issue_types),
            "statuses": dict(self._statuses),
            "transitions": json.loads(json.dumps(self._transition_defs)),
            "link_types": sorted(self._link_types),
            "service_account_id": self._service_id,
            "next_num": dict(self._next_num),
            "next_id": self._next_id,
            "next_comment": self._next_comment,
            "index_lag_ms": self.index_lag_ms,
            "site_url": self.site_url,
        }

    @classmethod
    def restore(cls, data: Mapping[str, JSON], clock: Callable[[], int]) -> MockJira:
        """Rebuild a mock from `dump()` output. The restored mock has no pending faults."""
        lag, site = data.get("index_lag_ms"), data.get("site_url")
        mock = cls(
            clock,
            index_lag_ms=lag if isinstance(lag, int) else 4_000,
            site_url=site if isinstance(site, str) else "https://mock.atlassian.net",
        )
        mock._users = {str(k): str(v) for k, v in _dict(data.get("users")).items()}
        mock._projects = {str(p) for p in _list(data.get("projects"))}
        mock._priorities = [str(p) for p in _list(data.get("priorities"))]
        mock._issue_types = [str(t) for t in _list(data.get("issue_types"))]
        mock._statuses = {str(k): str(v) for k, v in _dict(data.get("statuses")).items()}
        mock._transition_defs = [_dict(t) for t in _list(data.get("transitions"))]
        mock._link_types = {str(t) for t in _list(data.get("link_types"))}
        if isinstance(data.get("service_account_id"), str):
            mock._service_id = str(data["service_account_id"])
        mock._next_num = {str(k): _int(v, 1) for k, v in _dict(data.get("next_num")).items()}
        mock._next_id = _int(data.get("next_id"), 10_000)
        mock._next_comment = _int(data.get("next_comment"), 10_000)
        for raw in _list(data.get("issues")):
            d = _dict(raw)
            issue = MockIssue(
                key=str(d["key"]),
                id=str(d["id"]),
                project=str(d["project"]),
                issuetype=str(d["issuetype"]),
                summary=str(d["summary"]),
                description=str(d["description"]),
                status=str(d["status"]),
                status_category=str(d["status_category"]),
                priority=d.get("priority"),
                labels=[str(x) for x in _list(d.get("labels"))],
                components=[str(x) for x in _list(d.get("components"))],
                duedate=d.get("duedate"),
                assignee=d.get("assignee"),
                reporter=d.get("reporter"),
                created_ms=int(d["created_ms"]),
                updated_ms=int(d["updated_ms"]),
                visible_at_ms=int(d.get("visible_at_ms") or 0),
                links=[(str(k), str(w), str(o)) for k, w, o in _list(d.get("links"))],
                comments=[
                    MockComment(
                        str(_dict(c)["id"]),
                        str(_dict(c)["author"]),
                        str(_dict(c)["body"]),
                        int(_dict(c)["created_ms"]),
                    )
                    for c in _list(d.get("comments"))
                ],
            )
            mock.issues[issue.key] = issue
        for raw in _list(data.get("writes")):
            w = _dict(raw)
            actor: Literal["lockkeeper", "other"] = (
                "other" if w.get("actor") == "other" else "lockkeeper"
            )
            mock.writes.append(
                WriteRecord(
                    int(w["at"]),
                    str(w["method"]),
                    str(w["path"]),
                    w.get("body"),
                    bool(w["applied"]),
                    w.get("issue_key"),
                    actor,
                )
            )
        return mock

    def _take_id(self) -> str:
        self._next_id += 1
        return str(self._next_id)

    def _stamp(self, issue: MockIssue) -> None:
        issue.updated_ms = max(self._clock(), issue.updated_ms + 1)

    # -- request handling ----------------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        """An httpx transport that answers from this mock. A timeout fault raises ReadTimeout."""

        def handler(request: httpx.Request) -> httpx.Response:
            resp = self.handle_raw(
                request.method, request.url.path, dict(request.url.params), request.content
            )
            if resp.timeout:
                raise httpx.ReadTimeout(
                    "mock Jira committed the write, then went silent", request=request
                )
            if resp.body is None:
                return httpx.Response(resp.status, headers=resp.headers)
            return httpx.Response(resp.status, json=resp.body, headers=resp.headers)

        return httpx.MockTransport(handler)

    def handle_raw(
        self, method: str, path: str, query: Mapping[str, str], raw: bytes
    ) -> MockResponse:
        """Parse the body and answer. A body that is not JSON is a logged 400 on writes."""
        try:
            body: JSON = json.loads(raw) if raw else None
        except ValueError:
            resp = _err(400, "Request body is not valid JSON.")
            if method.upper() in WRITE_METHODS:
                self._log(method.upper(), path, None, resp, self._path_key(path))
            return resp
        return self.handle(method, path, query, body)

    def handle(self, method: str, path: str, query: Mapping[str, str], body: JSON) -> MockResponse:
        """Answer one request, apply faults, and log it if it is a write."""
        method = method.upper()
        fault = self.faults.take(method, path)
        key = self._path_key(path)
        if fault is not None and fault.kind == "concurrent_edit":
            self._concurrent_edit(fault, key)
            fault = None
        if fault is not None and fault.kind == "error_500":
            resp = _err(500, "Internal server error")
        elif fault is not None and fault.kind == "rate_limit_429":
            resp = _err(429, "Rate limit exceeded")
            resp.headers["Retry-After"] = "1"
        else:
            try:
                resp = self._route(method, path, query, body)
            except Exception:  # a mock bug must still be logged and answered
                resp = _err(500, "Internal server error in the mock")
            if fault is not None:
                resp.timeout = True
        if method in WRITE_METHODS:
            self._log(method, path, body, resp, key)
        return resp

    @staticmethod
    def _path_key(path: str) -> str | None:
        m = re.fullmatch(r"/rest/api/3/issue/([^/]+)(?:/.*)?", path)
        return m.group(1) if m else None

    def _route(self, method: str, path: str, query: Mapping[str, str], body: JSON) -> MockResponse:
        for route_method, pattern, fn in self._routes:
            m = pattern.fullmatch(path)
            if route_method == method and m:
                resp: MockResponse = fn(m, query, body)
                return resp
        return _err(404, f"Not found: {method} {path}")

    def _log(self, method: str, path: str, body: JSON, resp: MockResponse, key: str | None) -> None:
        applied = 200 <= resp.status < 300
        if key is None and applied and isinstance(resp.body, dict):
            created = resp.body.get("key")
            key = created if isinstance(created, str) else None
        if key is None and path == "/rest/api/3/issueLink":
            inward = _dict(_dict(body).get("inwardIssue")).get("key")
            key = inward if isinstance(inward, str) else None
        self.writes.append(WriteRecord(self._clock(), method, path, body, applied, key))

    def _concurrent_edit(self, fault: Fault, key: str | None) -> None:
        issue = self.issues.get(key) if key else None
        if issue is None or key is None:
            return
        edit: dict[str, JSON] = dict(fault.edit) if fault.edit else {}
        if not edit:
            ladder = self._priorities
            at = ladder.index(issue.priority) if issue.priority in ladder else len(ladder) // 2 - 1
            edit = {"priority": ladder[min(at + 1, len(ladder) - 1)]}
        if isinstance(edit.get("priority"), str):
            issue.priority = str(edit["priority"])
        for label in _list(edit.get("labels_add")):
            if label not in issue.labels:
                issue.labels.append(str(label))
        if isinstance(edit.get("status"), str):
            name = str(edit["status"])
            if name not in self._statuses:
                raise ValueError(f"concurrent edit status {name!r} is not in the fixture")
            issue.status, issue.status_category = name, self._statuses[name]
        if isinstance(edit.get("summary"), str):
            issue.summary = str(edit["summary"])
        if "assignee" in edit:
            issue.assignee = edit["assignee"] if isinstance(edit["assignee"], str) else None
        self._stamp(issue)
        self.writes.append(
            WriteRecord(self._clock(), "PUT", f"/rest/api/3/issue/{key}", edit, True, key, "other")
        )

    # -- rendering -----------------------------------------------------------------------------

    def _render(self, i: MockIssue, wanted: set[str] | None) -> dict[str, JSON]:
        links: list[JSON] = [
            {"type": {"name": t}, f"{direction}Issue": {"key": other}}
            for t, direction, other in i.links
        ]
        allf: dict[str, JSON] = {
            "project": {"key": i.project},
            "issuetype": {"name": i.issuetype},
            "summary": i.summary,
            "description": to_adf(i.description) if i.description else None,
            "status": {"name": i.status, "statusCategory": {"key": i.status_category}},
            "priority": {"name": i.priority} if i.priority else None,
            "labels": list(i.labels),
            "components": [{"name": c} for c in i.components],
            "duedate": i.duedate,
            "assignee": {"accountId": i.assignee} if i.assignee else None,
            "reporter": {"accountId": i.reporter} if i.reporter else None,
            "created": i.created,
            "updated": i.updated,
            "issuelinks": links,
        }
        fields = allf if wanted is None else {k: v for k, v in allf.items() if k in wanted}
        return {
            "id": i.id,
            "key": i.key,
            "self": f"{self.site_url}/rest/api/3/issue/{i.id}",
            "fields": fields,
        }

    @staticmethod
    def _wanted(query: Mapping[str, str]) -> set[str] | None:
        raw = query.get("fields")
        if raw is None:
            return None
        names = {n.strip() for n in raw.split(",") if n.strip()}
        return None if names & {"*all", "*navigable"} else names

    # -- reads ---------------------------------------------------------------------------------

    def _search(self, _m: re.Match[str], query: Mapping[str, str], _body: JSON) -> MockResponse:
        jql = query.get("jql")
        if jql is None:
            return _err(400, "The 'jql' query parameter is required.")
        try:
            q = parse(jql)
        except JqlError as exc:
            return _err(400, str(exc))
        if not q.bounded:
            return _err(
                400,
                "Unbounded JQL queries are not allowed here. Please add a search restriction.",
            )
        try:
            size = min(max(int(query.get("maxResults", "50")), 1), _PAGE_MAX)
        except ValueError:
            return _err(400, "maxResults must be an integer.")
        token = query.get("nextPageToken")
        start = 0
        if token:
            tm = re.fullmatch(r"page-(\d+)", token)
            if tm is None:
                return _err(400, "Invalid nextPageToken.")
            start = int(tm.group(1))
        now = self._clock()
        found = [i for i in self.issues.values() if now >= i.visible_at_ms and q.matches(i)]
        ordered = q.sort(found)
        page = ordered[start : start + size]
        wanted = self._wanted(query) or {"id"}
        out: dict[str, JSON] = {"issues": [self._render(i, wanted) for i in page]}  # type: ignore[arg-type]
        more = start + len(page) < len(ordered)
        out["isLast"] = not more
        if more:
            out["nextPageToken"] = f"page-{start + len(page)}"
        return MockResponse(200, out)

    def _issue(self, m: re.Match[str]) -> MockIssue | None:
        return self.issues.get(m.group(1))

    def _get(self, m: re.Match[str], query: Mapping[str, str], _body: JSON) -> MockResponse:
        issue = self._issue(m)
        if issue is None:
            return _err(404, _NOT_VISIBLE)
        return MockResponse(200, self._render(issue, self._wanted(query)))

    def _comments(self, m: re.Match[str], query: Mapping[str, str], _body: JSON) -> MockResponse:
        issue = self._issue(m)
        if issue is None:
            return _err(404, _NOT_VISIBLE)
        try:
            start, size = int(query.get("startAt", "0")), int(query.get("maxResults", "50"))
        except ValueError:
            return _err(400, "startAt and maxResults must be integers.")
        page = issue.comments[max(start, 0) : max(start, 0) + max(size, 0)]
        return MockResponse(
            200,
            {
                "startAt": start,
                "maxResults": size,
                "total": len(issue.comments),
                "comments": [self._comment(c) for c in page],
            },
        )

    @staticmethod
    def _comment(c: MockComment) -> dict[str, JSON]:
        return {
            "id": c.id,
            "author": {"accountId": c.author},
            "body": to_adf(c.body),
            "created": iso(c.created_ms),
            "updated": iso(c.created_ms),
        }

    def _transitions(self, m: re.Match[str], _q: Mapping[str, str], _body: JSON) -> MockResponse:
        issue = self._issue(m)
        if issue is None:
            return _err(404, _NOT_VISIBLE)
        out: list[JSON] = [
            {
                "id": str(t["id"]),
                "name": str(t["name"]),
                "to": {
                    "name": str(t["to"]),
                    "statusCategory": {"key": self._statuses[str(t["to"])]},
                },
            }
            for t in self._available(issue)
        ]
        return MockResponse(200, {"transitions": out})

    def _available(self, issue: MockIssue) -> list[dict[str, Any]]:
        return [
            t
            for t in self._transition_defs
            if (t.get("from") == "*" or issue.status in _list(t.get("from")))
            and t["to"] != issue.status
        ]

    # -- field parsing -------------------------------------------------------------------------

    def _fields(self, raw: Any, allowed: frozenset[str]) -> tuple[dict[str, Any], dict[str, str]]:
        values: dict[str, Any] = {}
        errors: dict[str, str] = {}
        for name, v in _dict(raw).items():
            if name not in allowed:
                errors[name] = f"Field '{name}' cannot be set. It is unknown or not on the screen."
            elif name == "summary":
                if isinstance(v, str) and v.strip():
                    values[name] = v
                else:
                    errors[name] = "You must specify a summary of the issue."
            elif name == "description":
                if v is None or (isinstance(v, dict) and v.get("type") == "doc"):
                    values[name] = to_text(v)
                else:
                    errors[name] = "Operation value must be an Atlassian Document Format object."
            elif name == "labels":
                labels = _list(v)
                bad = [x for x in labels if not isinstance(x, str) or re.search(r"\s", x) or not x]
                if bad or not isinstance(v, list):
                    errors[name] = (
                        f"The label {bad[0] if bad else v!r} is invalid: no blanks or spaces."
                    )
                else:
                    values[name] = list(dict.fromkeys(labels))
            elif name == "components":
                values[name] = _names(v)
            elif name == "priority":
                pname = _dict(v).get("name")
                match = next(
                    (
                        p
                        for p in self._priorities
                        if isinstance(pname, str) and p.casefold() == pname.casefold()
                    ),
                    None,
                )
                if match is None:
                    errors[name] = f"The priority {pname!r} is not valid."
                else:
                    values[name] = match
            elif name == "duedate":
                try:
                    values[name] = None if v is None else date.fromisoformat(str(v)).isoformat()
                except ValueError:
                    errors[name] = "Error parsing date string. Use YYYY-MM-DD."
            elif name in ("assignee", "reporter"):
                account = None if v is None else _dict(v).get("accountId")
                if account is not None and account not in self._users.values():
                    errors[name] = f"User {account!r} does not exist."
                else:
                    values[name] = account
            elif name == "project":
                pkey = _dict(v).get("key")
                if pkey in self._projects:
                    values[name] = pkey
                else:
                    errors[name] = "Valid project is required."
            elif name == "issuetype":
                tname = _dict(v).get("name")
                if isinstance(tname, str) and (not self._issue_types or tname in self._issue_types):
                    values[name] = tname
                else:
                    errors[name] = "The issue type selected is invalid."
        return values, errors

    @staticmethod
    def _label_ops(raw: Any, current: list[str]) -> tuple[list[str] | None, dict[str, str]]:
        """Apply `update.labels` add/remove operations, in order, to the current labels."""
        if raw is None:
            return None, {}
        if not isinstance(raw, dict) or set(raw) - {"labels"}:
            return None, {"update": "Only the 'labels' field supports update operations here."}
        ops = raw.get("labels")
        if not isinstance(ops, list):
            return None, {"labels": "Update operations must be a list."}
        labels = list(current)
        for op in ops:
            if not isinstance(op, dict) or len(op) != 1 or next(iter(op)) not in ("add", "remove"):
                return None, {"labels": f"Unsupported label operation {op!r}."}
            verb, label = next(iter(op.items()))
            if not isinstance(label, str) or not label or re.search(r"\s", label):
                return None, {"labels": f"The label {label!r} is invalid: no blanks or spaces."}
            if verb == "add" and label not in labels:
                labels.append(label)
            if verb == "remove":
                labels = [x for x in labels if x != label]
        return labels, {}

    # -- writes --------------------------------------------------------------------------------

    def _create(self, _m: re.Match[str], _q: Mapping[str, str], body: JSON) -> MockResponse:
        fields = _dict(body).get("fields")
        if not isinstance(fields, dict):
            return _err(400, "Request body must be an object with a 'fields' object.")
        values, errors = self._fields(fields, _CREATE_FIELDS)
        for required, message in (
            ("project", "Project is required."),
            ("issuetype", "Issue type is required."),
            ("summary", "You must specify a summary of the issue."),
        ):
            if required not in values and required not in errors:
                errors[required] = message
        if errors:
            return _err(400, errors=errors)
        project = values["project"]
        num = self._next_num.get(project, 1)
        self._next_num[project] = num + 1
        now = self._clock()
        issue = MockIssue(
            key=f"{project}-{num}",
            id=self._take_id(),
            project=project,
            issuetype=values["issuetype"],
            summary=values["summary"],
            description=values.get("description") or "",
            status=next(iter(self._statuses), "To Do"),
            status_category="new",
            priority=values.get("priority", "Medium"),
            labels=values.get("labels", []),
            components=values.get("components", []),
            duedate=values.get("duedate"),
            assignee=values.get("assignee"),
            reporter=values.get("reporter", self._service_id),
            created_ms=now,
            updated_ms=now,
            visible_at_ms=now + self.index_lag_ms,
        )
        issue.status_category = self._statuses.get(issue.status, "new")
        self.issues[issue.key] = issue
        return MockResponse(
            201,
            {
                "id": issue.id,
                "key": issue.key,
                "self": f"{self.site_url}/rest/api/3/issue/{issue.id}",
            },
        )

    def _edit(self, m: re.Match[str], _q: Mapping[str, str], body: JSON) -> MockResponse:
        issue = self._issue(m)
        if issue is None:
            return _err(404, _NOT_VISIBLE)
        raw = _dict(body)
        fields = raw.get("fields", {} if "update" in raw else None)
        if not isinstance(fields, dict):
            return _err(400, "Request body must be an object with a 'fields' object.")
        values, errors = self._fields(fields, _EDIT_FIELDS)
        labels, label_errors = self._label_ops(
            raw.get("update"), values.get("labels", issue.labels)
        )
        errors.update(label_errors)
        if errors:
            return _err(400, errors=errors)
        for name, v in values.items():
            setattr(issue, name, v)
        if labels is not None:
            issue.labels = labels
        self._stamp(issue)
        return MockResponse(204)

    def _add_comment(self, m: re.Match[str], _q: Mapping[str, str], body: JSON) -> MockResponse:
        issue = self._issue(m)
        if issue is None:
            return _err(404, _NOT_VISIBLE)
        doc = _dict(body).get("body")
        if not isinstance(doc, dict) or doc.get("type") != "doc":
            return _err(
                400, errors={"body": "Comment body must be an Atlassian Document Format object."}
            )
        self._stamp(issue)
        self._next_comment += 1
        comment = MockComment(
            str(self._next_comment), self._service_id, to_text(doc), issue.updated_ms
        )
        issue.comments.append(comment)
        return MockResponse(201, self._comment(comment))

    def _do_transition(self, m: re.Match[str], _q: Mapping[str, str], body: JSON) -> MockResponse:
        issue = self._issue(m)
        if issue is None:
            return _err(404, _NOT_VISIBLE)
        tid = _dict(_dict(body).get("transition")).get("id")
        match = next((t for t in self._available(issue) if str(t["id"]) == tid), None)
        if match is None:
            return _err(400, f"Transition id '{tid}' is not valid for this issue.")
        issue.status = str(match["to"])
        issue.status_category = self._statuses[issue.status]
        self._stamp(issue)
        return MockResponse(204)

    def _assign(self, m: re.Match[str], _q: Mapping[str, str], body: JSON) -> MockResponse:
        issue = self._issue(m)
        if issue is None:
            return _err(404, _NOT_VISIBLE)
        if not isinstance(body, dict) or "accountId" not in body:
            return _err(400, "Request body must contain 'accountId'.")
        account = body["accountId"]
        if account is not None and (
            not isinstance(account, str) or account not in self._users.values()
        ):
            return _err(400, errors={"assignee": f"User {account!r} does not exist."})
        issue.assignee = account
        self._stamp(issue)
        return MockResponse(204)

    def _link(self, _m: re.Match[str], _q: Mapping[str, str], body: JSON) -> MockResponse:
        d = _dict(body)
        kind = _dict(d.get("type")).get("name")
        inward = _dict(d.get("inwardIssue")).get("key")
        outward = _dict(d.get("outwardIssue")).get("key")
        if not (isinstance(kind, str) and isinstance(inward, str) and isinstance(outward, str)):
            return _err(400, "type, inwardIssue and outwardIssue are required.")
        if kind not in self._link_types:
            return _err(404, f"No issue link type with name '{kind}' found.")
        a, b = self.issues.get(inward), self.issues.get(outward)
        if a is None or b is None:
            return _err(404, _NOT_VISIBLE)
        a.links.append((kind, "outward", outward))
        b.links.append((kind, "inward", inward))
        self._stamp(a)
        self._stamp(b)
        return MockResponse(201)
