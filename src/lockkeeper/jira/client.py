"""Jira Cloud REST v3 client. Shapes are recorded in docs/design/jira-rest-notes.md."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from urllib.parse import quote

import httpx

from lockkeeper.jira.adf import to_adf, to_text
from lockkeeper.jira.model import JSON, Comment, Issue, Link, Transition

ISSUE_KEY = re.compile(r"^[A-Z][A-Z0-9_]+-\d+$")

_BACKOFF_S = (0.5, 1.0)
_RETRY_AFTER_CAP_S = 5.0
_PAGE_MAX = 100


class JiraError(Exception):
    """A Jira request failed."""

    def __init__(self, message: str, status: int | None = None) -> None:
        """Keep the HTTP status, if any, next to the message."""
        super().__init__(message)
        self.status = status


class JiraNotFound(JiraError):  # noqa: N818 - names fixed by the interface
    """404: the issue does not exist or is not visible."""


class JiraForbidden(JiraError):  # noqa: N818
    """401 or 403: the credentials are missing, wrong or not allowed."""


class JiraBadRequest(JiraError):  # noqa: N818
    """400, 409 or 422: Jira rejected the request."""


class JiraRateLimited(JiraError):  # noqa: N818
    """429: Jira asked the caller to slow down."""


class JiraUnavailable(JiraError):  # noqa: N818
    """A read failed with a 5xx, a transport error or a persistent 429."""


class JiraAmbiguous(JiraError):  # noqa: N818
    """A write was sent and its outcome is unknown."""


class JiraAmbiguousRateLimited(JiraRateLimited, JiraAmbiguous):
    """A write answered 429: Jira may or may not have applied it."""


class InvalidIssueKey(ValueError):  # noqa: N818 - subclass of ValueError, name is the contract
    """A key failed validation. Raised before any request is built, so nothing was sent."""


def _check_key(key: str) -> str:
    if not ISSUE_KEY.fullmatch(key):
        raise InvalidIssueKey(f"invalid issue key {key!r}: must match {ISSUE_KEY.pattern}")
    return key


def _obj(value: JSON) -> dict[str, JSON]:
    return value if isinstance(value, dict) else {}


def _str(value: JSON) -> str | None:
    return value if isinstance(value, str) else None


def _name(value: JSON) -> str | None:
    return _str(_obj(value).get("name"))


def _messages(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return f"HTTP {resp.status_code}"
    parts: list[str] = []
    if isinstance(body, dict):
        msgs = body.get("errorMessages")
        if isinstance(msgs, list):
            parts += [m for m in msgs if isinstance(m, str)]
        errs = body.get("errors")
        if isinstance(errs, dict):
            parts += [f"{k}: {v}" for k, v in errs.items() if isinstance(v, str)]
    return "; ".join(parts) or f"HTTP {resp.status_code}"


def _parse_issue(data: JSON) -> Issue:
    d = _obj(data)
    f = _obj(d.get("fields"))
    status = _obj(f.get("status"))
    links: list[Link] = []
    raw_links = f.get("issuelinks")
    for item in raw_links if isinstance(raw_links, list) else []:
        li = _obj(item)
        kind = _name(li.get("type")) or ""
        for direction in ("inward", "outward"):
            other = _str(_obj(li.get(f"{direction}Issue")).get("key"))
            if other:
                links.append(Link(kind, "inward" if direction == "inward" else "outward", other))
    labels = f.get("labels")
    components = f.get("components")
    return Issue(
        key=_str(d.get("key")) or "",
        project=_str(_obj(f.get("project")).get("key")) or "",
        issuetype=_name(f.get("issuetype")) or "",
        summary=_str(f.get("summary")) or "",
        description=to_text(f.get("description")),
        status=_str(status.get("name")) or "",
        status_category=_str(_obj(status.get("statusCategory")).get("key")) or "",
        priority=_name(f.get("priority")),
        labels=tuple(x for x in labels if isinstance(x, str)) if isinstance(labels, list) else (),
        components=tuple(n for c in components if (n := _name(c)) is not None)
        if isinstance(components, list)
        else (),
        duedate=_str(f.get("duedate")),
        assignee=_str(_obj(f.get("assignee")).get("accountId")),
        reporter=_str(_obj(f.get("reporter")).get("accountId")),
        updated=_str(f.get("updated")) or "",
        links=tuple(links),
    )


class JiraClient:
    """Talks to one Jira Cloud site. Reads retry; writes never do."""

    def __init__(
        self,
        base_url: str,
        email: str,
        token: str,
        *,
        http: httpx.Client | None = None,
        timeout_s: float = 8.0,
        read_retries: int = 2,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Build a client. An injected `http` is used as is and gets auth on every request."""
        self._base_url = base_url
        auth = httpx.BasicAuth(email, token)
        self._request_auth: httpx.BasicAuth | None = None
        if http is None:
            http = httpx.Client(
                base_url=base_url, auth=auth, timeout=timeout_s, follow_redirects=False
            )
        else:
            self._request_auth = auth
        self._http = http
        self._read_retries = read_retries
        self._sleep = sleep

    def __repr__(self) -> str:
        """Show the base URL only."""
        return f"JiraClient(base_url={self._base_url!r})"

    # -- transport ---------------------------------------------------------------------------

    def _send(
        self,
        method: str,
        path: str,
        params: dict[str, str] | None,
        body: JSON,
    ) -> httpx.Response:
        kwargs: dict[str, object] = {"headers": {"Accept": "application/json"}}
        if params:
            kwargs["params"] = params
        if body is not None or method in ("POST", "PUT"):
            kwargs["json"] = body
        if self._request_auth is not None:
            kwargs["auth"] = self._request_auth
        return self._http.request(method, path, **kwargs)  # type: ignore[arg-type]

    def _definite_error(self, resp: httpx.Response) -> JiraError:
        code = resp.status_code
        msg = f"Jira answered {code}: {_messages(resp)}"
        if code in (400, 409, 422):
            return JiraBadRequest(msg, code)
        if code in (401, 403):
            return JiraForbidden(msg, code)
        if code == 404:
            return JiraNotFound(msg, code)
        if 300 <= code < 400:
            return JiraError(f"Jira answered {code}: redirects are not followed", code)
        return JiraError(msg, code)

    def _read(self, path: str, params: dict[str, str] | None = None) -> JSON:
        attempts = self._read_retries + 1
        for attempt in range(attempts):
            last = attempt == attempts - 1
            delay = _BACKOFF_S[min(attempt, len(_BACKOFF_S) - 1)]
            try:
                resp = self._send("GET", path, params, None)
            except httpx.HTTPError as exc:
                if last:
                    raise JiraUnavailable(f"Jira GET {path} failed: {type(exc).__name__}") from exc
                self._sleep(delay)
                continue
            code = resp.status_code
            if code == 429 or code >= 500:
                if last:
                    raise JiraUnavailable(f"Jira GET {path} answered {code}", code)
                if code == 429:
                    delay = self._retry_after(resp, delay)
                self._sleep(delay)
                continue
            if 200 <= code < 300:
                return self._json(resp)
            raise self._definite_error(resp)
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _retry_after(resp: httpx.Response, default: float) -> float:
        raw = resp.headers.get("Retry-After")
        try:
            return min(max(float(raw), 0.0), _RETRY_AFTER_CAP_S) if raw is not None else default
        except ValueError:
            return default

    @staticmethod
    def _json(resp: httpx.Response) -> JSON:
        if not resp.content:
            return None
        try:
            data: JSON = resp.json()
        except ValueError as exc:
            raise JiraError(
                f"Jira answered {resp.status_code} with a body that is not JSON"
            ) from exc
        return data

    def _write(self, method: str, path: str, body: JSON) -> JSON:
        try:
            resp = self._send(method, path, None, body)
        except httpx.HTTPError as exc:
            raise JiraAmbiguous(
                f"Jira {method} {path} outcome unknown: {type(exc).__name__}"
            ) from exc
        code = resp.status_code
        if code == 429:
            raise JiraAmbiguousRateLimited(f"Jira {method} {path} answered 429", 429)
        if code >= 500:
            raise JiraAmbiguous(f"Jira {method} {path} answered {code}; outcome unknown", code)
        if 200 <= code < 300:
            try:
                return self._json(resp)
            except JiraError as exc:
                raise JiraAmbiguous(
                    f"Jira {method} {path} answered {code} with an unreadable body",
                    code,
                ) from exc
        if 300 <= code < 400:
            raise JiraAmbiguous(
                f"Jira {method} {path} answered {code}; redirect refused, outcome unknown",
                code,
            )
        raise self._definite_error(resp)

    # -- reads -------------------------------------------------------------------------------

    def search(
        self, jql: str, *, fields: list[str] | tuple[str, ...], limit: int = 20
    ) -> list[Issue]:
        """Run a JQL search and return up to `limit` issues, following `nextPageToken`."""
        out: list[Issue] = []
        token: str | None = None
        while len(out) < limit:
            params = {
                "jql": jql,
                "fields": ",".join(fields),
                "maxResults": str(min(limit - len(out), _PAGE_MAX)),
            }
            if token:
                params["nextPageToken"] = token
            page = _obj(self._read("/rest/api/3/search/jql", params))
            raw = page.get("issues")
            issues = raw if isinstance(raw, list) else []
            out.extend(_parse_issue(i) for i in issues[: limit - len(out)])
            token = _str(page.get("nextPageToken"))
            if not token or page.get("isLast") is True or not issues:
                break
        return out

    def get_issue(self, key: str, *, fields: list[str] | tuple[str, ...] | None = None) -> Issue:
        """Fetch one issue."""
        params = {"fields": ",".join(fields)} if fields else None
        return _parse_issue(
            self._read(f"/rest/api/3/issue/{quote(_check_key(key), safe='')}", params)
        )

    def comments(self, key: str) -> list[Comment]:
        """List all comments on an issue, oldest first."""
        path = f"/rest/api/3/issue/{quote(_check_key(key), safe='')}/comment"
        out: list[Comment] = []
        start = 0
        while True:
            page = _obj(
                self._read(
                    path,
                    {"startAt": str(start), "maxResults": str(_PAGE_MAX), "orderBy": "created"},
                )
            )
            raw = page.get("comments")
            items = raw if isinstance(raw, list) else []
            for item in items:
                c = _obj(item)
                out.append(
                    Comment(
                        id=_str(c.get("id")) or "",
                        body=to_text(c.get("body")),
                        author=_str(_obj(c.get("author")).get("accountId")),
                        created=_str(c.get("created")) or "",
                    )
                )
            start += len(items)
            total = page.get("total")
            if not items or not isinstance(total, int) or start >= total:
                return out

    def transitions(self, key: str) -> list[Transition]:
        """List the transitions available on an issue."""
        data = _obj(self._read(f"/rest/api/3/issue/{quote(_check_key(key), safe='')}/transitions"))
        raw = data.get("transitions")
        out: list[Transition] = []
        for item in raw if isinstance(raw, list) else []:
            t = _obj(item)
            to = _obj(t.get("to"))
            out.append(
                Transition(
                    id=_str(t.get("id")) or "",
                    name=_str(t.get("name")) or "",
                    to_status=_str(to.get("name")) or "",
                    to_category=_str(_obj(to.get("statusCategory")).get("key")) or "",
                )
            )
        return out

    # -- writes ------------------------------------------------------------------------------

    def create_issue(self, fields: dict[str, JSON]) -> str:
        """Create an issue and return its key."""
        data = _obj(self._write("POST", "/rest/api/3/issue", {"fields": fields}))
        key = _str(data.get("key"))
        if not key:
            raise JiraAmbiguous("Jira accepted the create but returned no issue key")
        return key

    def edit_issue(
        self, key: str, fields: dict[str, JSON], update: dict[str, JSON] | None = None
    ) -> None:
        """Set fields on an issue, and apply `update` operations such as label add/remove."""
        body: dict[str, JSON] = {"fields": fields}
        if update is not None:
            body["update"] = update
        self._write("PUT", f"/rest/api/3/issue/{quote(_check_key(key), safe='')}", body)

    def add_comment(self, key: str, text: str) -> str:
        """Add a comment and return its id."""
        path = f"/rest/api/3/issue/{quote(_check_key(key), safe='')}/comment"
        data = _obj(self._write("POST", path, {"body": to_adf(text)}))
        cid = _str(data.get("id"))
        if not cid:
            raise JiraAmbiguous("Jira accepted the comment but returned no id")
        return cid

    def transition(self, key: str, transition_id: str) -> None:
        """Move an issue through the workflow."""
        path = f"/rest/api/3/issue/{quote(_check_key(key), safe='')}/transitions"
        self._write("POST", path, {"transition": {"id": transition_id}})

    def assign(self, key: str, account_id: str | None) -> None:
        """Assign an issue to an account, or unassign it with None."""
        path = f"/rest/api/3/issue/{quote(_check_key(key), safe='')}/assignee"
        self._write("PUT", path, {"accountId": account_id})

    def link(self, type_name: str, inward_key: str, outward_key: str) -> None:
        """Link two issues with the named link type."""
        _check_key(inward_key)
        _check_key(outward_key)
        body: dict[str, JSON] = {
            "type": {"name": type_name},
            "inwardIssue": {"key": inward_key},
            "outwardIssue": {"key": outward_key},
        }
        self._write("POST", "/rest/api/3/issueLink", body)


__all__ = [
    "ISSUE_KEY",
    "InvalidIssueKey",
    "JiraAmbiguous",
    "JiraAmbiguousRateLimited",
    "JiraBadRequest",
    "JiraClient",
    "JiraError",
    "JiraForbidden",
    "JiraNotFound",
    "JiraRateLimited",
    "JiraUnavailable",
]
