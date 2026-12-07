from __future__ import annotations

import json
from collections.abc import Callable
from urllib.parse import parse_qs

import httpx
import pytest

from lockkeeper.jira.adf import to_text
from lockkeeper.jira.client import (
    ISSUE_KEY,
    JiraAmbiguous,
    JiraBadRequest,
    JiraClient,
    JiraError,
    JiraForbidden,
    JiraNotFound,
    JiraRateLimited,
    JiraUnavailable,
)

BASE = "https://example.atlassian.net"
SECRET = "s3cr3t"
Handler = Callable[[httpx.Request], httpx.Response]
CAUGHT: list[BaseException] = []


def make(handler: Handler, *, sleeps: list[float] | None = None, inject: bool = True) -> JiraClient:
    http = httpx.Client(
        base_url=BASE, transport=httpx.MockTransport(handler), follow_redirects=False
    )
    return JiraClient(
        BASE,
        "me@example.com",
        SECRET,
        http=http,
        sleep=(sleeps.append if sleeps is not None else (lambda _s: None)),
    )


def issue_json(
    key: str = "HR-1", updated: str = "2026-12-05T10:15:30.123+0000"
) -> dict[str, object]:
    return {
        "id": "10001",
        "key": key,
        "fields": {
            "project": {"key": "HR"},
            "issuetype": {"name": "Task"},
            "summary": "Onboard Ana",
            "description": {
                "type": "doc",
                "version": 1,
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": "hi"}]}],
            },
            "status": {"name": "In Progress", "statusCategory": {"key": "indeterminate"}},
            "priority": {"name": "High"},
            "labels": ["a", "b"],
            "components": [{"name": "Payroll"}],
            "duedate": "2026-12-31",
            "assignee": {"accountId": "acc-1"},
            "reporter": {"accountId": "acc-2"},
            "updated": updated,
            "issuelinks": [
                {"type": {"name": "Blocks"}, "inwardIssue": {"key": "HR-2"}},
                {"type": {"name": "Blocks"}, "outwardIssue": {"key": "HR-3"}},
            ],
        },
    }


def err(client_call: Callable[[], object]) -> BaseException:
    with pytest.raises(JiraError) as info:
        client_call()
    CAUGHT.append(info.value)
    return info.value


def test_search_paginates_until_limit() -> None:
    calls: list[dict[str, list[str]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "GET"
        assert req.url.path == "/rest/api/3/search/jql"
        q = parse_qs(req.url.query.decode())
        calls.append(q)
        if "nextPageToken" not in q:
            return httpx.Response(
                200,
                json={
                    "issues": [issue_json("HR-1"), issue_json("HR-2")],
                    "nextPageToken": "tok1",
                    "isLast": False,
                },
            )
        assert q["nextPageToken"] == ["tok1"]
        return httpx.Response(
            200,
            json={
                "issues": [issue_json("HR-3"), issue_json("HR-4")],
                "nextPageToken": "tok2",
                "isLast": False,
            },
        )

    issues = make(handler).search("project = HR", fields=["summary", "status"], limit=3)
    assert [i.key for i in issues] == ["HR-1", "HR-2", "HR-3"]
    assert len(calls) == 2
    assert calls[0]["jql"] == ["project = HR"]
    assert calls[0]["fields"] == ["summary,status"]
    assert calls[0]["maxResults"] == ["3"]
    assert calls[1]["maxResults"] == ["1"]


def test_search_stops_when_last_page() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"issues": [issue_json("HR-1")], "isLast": True})

    assert [i.key for i in make(handler).search("project = HR", fields=["summary"])] == ["HR-1"]


def test_get_issue_maps_fields() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "GET"
        assert req.url.path == "/rest/api/3/issue/HR-1"
        return httpx.Response(200, json=issue_json())

    issue = make(handler).get_issue("HR-1")
    assert issue.key == "HR-1"
    assert issue.project == "HR"
    assert issue.issuetype == "Task"
    assert issue.summary == "Onboard Ana"
    assert issue.description == "hi"
    assert issue.status == "In Progress"
    assert issue.status_category == "indeterminate"
    assert issue.priority == "High"
    assert issue.labels == ("a", "b")
    assert issue.components == ("Payroll",)
    assert issue.duedate == "2026-12-31"
    assert issue.assignee == "acc-1"
    assert issue.reporter == "acc-2"
    assert issue.updated == "2026-12-05T10:15:30.123+0000"
    assert [(link.type, link.direction, link.other_key) for link in issue.links] == [
        ("Blocks", "inward", "HR-2"),
        ("Blocks", "outward", "HR-3"),
    ]


def test_get_issue_handles_nulls() -> None:
    body = issue_json()
    fields = body["fields"]
    assert isinstance(fields, dict)
    fields.update({"description": None, "priority": None, "assignee": None, "duedate": None})

    issue = make(lambda r: httpx.Response(200, json=body)).get_issue("HR-1")
    assert issue.description == ""
    assert issue.priority is None
    assert issue.assignee is None
    assert issue.duedate is None


def test_create_returns_key() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "POST"
        assert req.url.path == "/rest/api/3/issue"
        assert json.loads(req.content) == {"fields": {"summary": "x"}}
        return httpx.Response(201, json={"id": "1", "key": "HR-9", "self": "ignored"})

    assert make(handler).create_issue({"summary": "x"}) == "HR-9"


def test_edit_sends_fields_only() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "PUT"
        assert req.url.path == "/rest/api/3/issue/HR-1"
        assert req.url.query == b""
        assert json.loads(req.content) == {"fields": {"labels": ["x"]}}
        return httpx.Response(204)

    make(handler).edit_issue("HR-1", {"labels": ["x"]})


def test_comments_lists_and_pages() -> None:
    starts: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        q = parse_qs(req.url.query.decode())
        starts.append(q["startAt"][0])
        c = {
            "id": "7" if q["startAt"] == ["0"] else "8",
            "body": {
                "type": "doc",
                "version": 1,
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": "t"}]}],
            },
            "created": "2026-12-05T10:00:00.000+0000",
        }
        if q["startAt"] == ["0"]:
            c["author"] = {"accountId": "acc-1"}
        return httpx.Response(
            200,
            json={"startAt": int(q["startAt"][0]), "maxResults": 1, "total": 2, "comments": [c]},
        )

    out = make(handler).comments("HR-1")
    assert starts == ["0", "1"]
    assert [(c.id, c.body, c.author, c.created) for c in out] == [
        ("7", "t", "acc-1", "2026-12-05T10:00:00.000+0000"),
        ("8", "t", None, "2026-12-05T10:00:00.000+0000"),
    ]


def test_comment_body_is_adf() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "POST"
        assert req.url.path == "/rest/api/3/issue/HR-1/comment"
        body = json.loads(req.content)
        assert body["body"]["type"] == "doc"
        assert body["body"]["version"] == 1
        assert to_text(body["body"]) == "hello\nthere"
        return httpx.Response(201, json={"id": "55"})

    assert make(handler).add_comment("HR-1", "hello\nthere") == "55"


def test_transitions_maps() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/rest/api/3/issue/HR-1/transitions"
        return httpx.Response(
            200,
            json={
                "transitions": [
                    {
                        "id": "31",
                        "name": "Done",
                        "to": {"name": "Done", "statusCategory": {"key": "done"}},
                    }
                ]
            },
        )

    t = make(handler).transitions("HR-1")
    assert [(x.id, x.name, x.to_status, x.to_category) for x in t] == [
        ("31", "Done", "Done", "done")
    ]


def test_transition_posts_id() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "POST"
        assert req.url.path == "/rest/api/3/issue/HR-1/transitions"
        assert json.loads(req.content) == {"transition": {"id": "31"}}
        return httpx.Response(204)

    make(handler).transition("HR-1", "31")


def test_assign_sets_and_none_unassigns() -> None:
    bodies: list[object] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "PUT"
        assert req.url.path == "/rest/api/3/issue/HR-1/assignee"
        bodies.append(json.loads(req.content))
        return httpx.Response(204)

    c = make(handler)
    c.assign("HR-1", "acc-1")
    c.assign("HR-1", None)
    assert bodies == [{"accountId": "acc-1"}, {"accountId": None}]


def test_link_body() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "POST"
        assert req.url.path == "/rest/api/3/issueLink"
        assert json.loads(req.content) == {
            "type": {"name": "Blocks"},
            "inwardIssue": {"key": "HR-1"},
            "outwardIssue": {"key": "HR-2"},
        }
        return httpx.Response(201)

    make(handler).link("Blocks", "HR-1", "HR-2")


def test_read_retries_429_then_succeeds() -> None:
    n = {"calls": 0}
    sleeps: list[float] = []

    def handler(req: httpx.Request) -> httpx.Response:
        n["calls"] += 1
        if n["calls"] == 1:
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(200, json=issue_json())

    assert make(handler, sleeps=sleeps).get_issue("HR-1").key == "HR-1"
    assert n["calls"] == 2
    assert sleeps == [1.0]


def test_retry_after_is_capped_and_default_backoff() -> None:
    sleeps: list[float] = []
    codes = iter([429, 503, 200])

    def handler(req: httpx.Request) -> httpx.Response:
        code = next(codes)
        if code == 429:
            return httpx.Response(429, headers={"Retry-After": "60"})
        if code == 503:
            return httpx.Response(503)
        return httpx.Response(200, json=issue_json())

    make(handler, sleeps=sleeps).get_issue("HR-1")
    assert sleeps == [5.0, 1.0]


def test_read_gives_up_after_two_retries() -> None:
    n = {"calls": 0}
    sleeps: list[float] = []

    def handler(req: httpx.Request) -> httpx.Response:
        n["calls"] += 1
        return httpx.Response(500, text=f"boom {SECRET}")

    c = make(handler, sleeps=sleeps)
    exc = err(lambda: c.get_issue("HR-1"))
    assert isinstance(exc, JiraUnavailable)
    assert n["calls"] == 3
    assert sleeps == [0.5, 1.0]


def test_read_transport_error_retries_then_unavailable() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    c = make(handler)
    assert isinstance(err(lambda: c.get_issue("HR-1")), JiraUnavailable)


@pytest.mark.parametrize(
    ("status", "exc_type"),
    [(401, JiraForbidden), (403, JiraForbidden), (404, JiraNotFound), (400, JiraBadRequest)],
)
def test_read_status_mapping_no_retry(status: int, exc_type: type[JiraError]) -> None:
    n = {"calls": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        n["calls"] += 1
        return httpx.Response(status, json={"errorMessages": ["nope"], "errors": {}})

    c = make(handler)
    exc = err(lambda: c.get_issue("HR-1"))
    assert isinstance(exc, exc_type)
    assert exc.status == status
    assert n["calls"] == 1


def test_write_500_is_ambiguous() -> None:
    n = {"calls": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        n["calls"] += 1
        return httpx.Response(500)

    c = make(handler)
    exc = err(lambda: c.create_issue({"summary": "x"}))
    assert isinstance(exc, JiraAmbiguous)
    assert n["calls"] == 1


def test_write_timeout_is_ambiguous() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=req)

    c = make(handler)
    assert isinstance(err(lambda: c.add_comment("HR-1", "x")), JiraAmbiguous)


def test_write_429_is_ambiguous() -> None:
    n = {"calls": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        n["calls"] += 1
        return httpx.Response(429, headers={"Retry-After": "1"})

    c = make(handler)
    exc = err(lambda: c.transition("HR-1", "31"))
    assert isinstance(exc, JiraAmbiguous)
    assert isinstance(exc, JiraRateLimited)
    assert n["calls"] == 1


def test_write_400_is_bad_request_with_jira_messages() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "errorMessages": ["Issue type is invalid."],
                "errors": {"summary": "You must specify a summary."},
            },
        )

    c = make(handler)
    exc = err(lambda: c.create_issue({}))
    assert isinstance(exc, JiraBadRequest)
    assert not isinstance(exc, JiraAmbiguous)
    assert "Issue type is invalid." in str(exc)
    assert "You must specify a summary." in str(exc)
    assert exc.status == 400


def test_write_404_and_403_are_definite() -> None:
    c404 = make(lambda r: httpx.Response(404, json={"errorMessages": ["gone"]}))
    assert isinstance(err(lambda: c404.assign("HR-1", None)), JiraNotFound)
    c403 = make(lambda r: httpx.Response(403, json={"errorMessages": ["no"]}))
    assert isinstance(err(lambda: c403.link("Blocks", "HR-1", "HR-2")), JiraForbidden)


@pytest.mark.parametrize("bad", ["hr-1", "HR-", "HR-1/x", "../HR-1", "HR-1 ", "HR-1\n", "1-1", ""])
def test_bad_key_rejected_before_request(bad: str) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    c = make(handler)
    with pytest.raises(ValueError, match="issue key"):
        c.get_issue(bad)
    with pytest.raises(ValueError, match="issue key"):
        c.edit_issue(bad, {})
    with pytest.raises(ValueError, match="issue key"):
        c.comments(bad)
    with pytest.raises(ValueError, match="issue key"):
        c.add_comment(bad, "x")
    with pytest.raises(ValueError, match="issue key"):
        c.transitions(bad)
    with pytest.raises(ValueError, match="issue key"):
        c.transition(bad, "1")
    with pytest.raises(ValueError, match="issue key"):
        c.assign(bad, None)
    with pytest.raises(ValueError, match="issue key"):
        c.link("Blocks", bad, "HR-2")
    with pytest.raises(ValueError, match="issue key"):
        c.link("Blocks", "HR-1", bad)


def test_issue_key_regex() -> None:
    assert ISSUE_KEY.match("HR-12")
    assert ISSUE_KEY.match("A1_B-3")
    assert not ISSUE_KEY.match("hr-12")


def test_path_params_are_quoted() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.raw_path.decode())
        return httpx.Response(204)

    make(handler).transition("HR-1", "1/2")
    assert seen == ["/rest/api/3/issue/HR-1/transitions"]
    assert seen[0].count("/") == 6


def test_transition_id_is_sent_as_json_not_path() -> None:
    bodies: list[object] = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content))
        return httpx.Response(204)

    make(handler).transition("HR-1", "1/2")
    assert bodies == [{"transition": {"id": "1/2"}}]


def test_no_redirects_followed() -> None:
    other: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "evil.example.net":
            other.append(str(req.url))
            return httpx.Response(200, json={})
        return httpx.Response(302, headers={"Location": "https://evil.example.net/x"})

    c = make(handler)
    exc = err(lambda: c.get_issue("HR-1"))
    assert type(exc) is JiraError
    assert other == []


def test_default_client_is_configured_without_redirects() -> None:
    c = JiraClient(BASE, "me@example.com", SECRET)
    http = c._http
    assert http.follow_redirects is False
    assert str(http.base_url).rstrip("/") == BASE
    assert http.timeout.read == 8.0


def test_injected_client_gets_auth_per_request() -> None:
    seen: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers.get("authorization"))
        return httpx.Response(200, json=issue_json())

    make(handler).get_issue("HR-1")
    assert seen[0] is not None
    assert seen[0].startswith("Basic ")


def test_token_not_in_repr_or_errors() -> None:
    c = make(lambda r: httpx.Response(500, text=SECRET))
    assert SECRET not in repr(c)
    assert SECRET not in str(c)
    assert BASE in repr(c)
    err(lambda: c.get_issue("HR-1"))
    err(lambda: c.create_issue({}))
    d = JiraClient(BASE, "me@example.com", SECRET)
    assert SECRET not in repr(d)
    assert "me@example.com" not in repr(d)
    for exc in CAUGHT:
        assert SECRET not in str(exc)
        assert SECRET not in repr(exc)


@pytest.mark.parametrize("call", ["edit", "transition", "assign", "link", "create", "comment"])
def test_write_2xx_with_unreadable_body_is_ambiguous(call: str) -> None:
    c = make(lambda r: httpx.Response(200, text="<html>proxy</html>"))
    calls: dict[str, Callable[[], object]] = {
        "edit": lambda: c.edit_issue("HR-1", {}),
        "transition": lambda: c.transition("HR-1", "31"),
        "assign": lambda: c.assign("HR-1", None),
        "link": lambda: c.link("Blocks", "HR-1", "HR-2"),
        "create": lambda: c.create_issue({}),
        "comment": lambda: c.add_comment("HR-1", "x"),
    }
    assert isinstance(err(calls[call]), JiraAmbiguous)


def test_write_redirect_is_ambiguous_and_not_followed() -> None:
    other: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "evil.example.net":
            other.append(str(req.url))
            return httpx.Response(200, json={})
        return httpx.Response(302, headers={"Location": "https://evil.example.net/x"})

    c = make(handler)
    assert isinstance(err(lambda: c.edit_issue("HR-1", {})), JiraAmbiguous)
    assert other == []


def test_edit_sends_update_operations_next_to_fields() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert json.loads(req.content) == {
            "fields": {},
            "update": {"labels": [{"add": "a"}, {"remove": "b"}]},
        }
        return httpx.Response(204)

    make(handler).edit_issue("HR-1", {}, {"labels": [{"add": "a"}, {"remove": "b"}]})
