from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from lockkeeper.jira.client import JiraAmbiguous, JiraClient
from lockkeeper.jira.model import JSON
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.faults import Fault, FaultPlan
from lockkeeper.mockjira.http import asgi_app

CREATE: dict[str, JSON] = {
    "project": {"key": "WEB"},
    "issuetype": {"name": "Task"},
    "summary": "New thing",
}


def test_commit_then_timeout_applies_logs_and_raises(mock: MockJira, client: JiraClient) -> None:
    mock.faults.add(Fault("commit_then_timeout", "POST", r"/rest/api/3/issue"))
    before = len(mock.issues)
    with pytest.raises(JiraAmbiguous):
        client.create_issue(CREATE)
    assert len(mock.issues) == before + 1
    assert [(w.method, w.path, w.applied, w.actor) for w in mock.writes] == [
        ("POST", "/rest/api/3/issue", True, "lockkeeper")
    ]
    assert mock.writes[0].issue_key == "WEB-61"


def test_transport_raises_read_timeout_with_request(mock: MockJira) -> None:
    mock.faults.add(Fault("commit_then_timeout", "POST", r"/rest/api/3/issue"))
    http = httpx.Client(transport=mock.transport())
    with pytest.raises(httpx.ReadTimeout) as info:
        http.post(f"{mock.site_url}/rest/api/3/issue", json={"fields": CREATE})
    assert info.value.request.url.path == "/rest/api/3/issue"


@pytest.mark.parametrize("kind", ["error_500", "rate_limit_429"])
def test_error_faults_apply_nothing(kind: str, mock: MockJira, client: JiraClient) -> None:
    mock.faults.add(Fault(kind, "PUT", r"/rest/api/3/issue/WEB-1"))  # type: ignore[arg-type]
    snap = mock.snapshot()
    with pytest.raises(JiraAmbiguous):
        client.edit_issue("WEB-1", {"summary": "changed"})
    assert mock.snapshot() == snap
    assert [(w.applied, w.issue_key) for w in mock.writes] == [(False, "WEB-1")]


def test_concurrent_edit_default_bumps_priority_first(mock: MockJira, client: JiraClient) -> None:
    mock.issues["WEB-1"].priority = "Medium"
    updated = mock.issues["WEB-1"].updated
    mock.faults.add(Fault("concurrent_edit", "PUT", r"/rest/api/3/issue/WEB-1"))
    client.edit_issue("WEB-1", {"labels": ["x"]})
    assert mock.issues["WEB-1"].priority == "High"
    assert mock.issues["WEB-1"].labels == ["x"]
    assert mock.issues["WEB-1"].updated != updated
    assert [(w.actor, w.applied, w.issue_key) for w in mock.writes] == [
        ("other", True, "WEB-1"),
        ("lockkeeper", True, "WEB-1"),
    ]


def test_concurrent_edit_changes_updated_before_the_request(
    mock: MockJira, client: JiraClient
) -> None:
    seen = client.get_issue("WEB-3").updated
    mock.faults.add(Fault("concurrent_edit", "POST", r"/rest/api/3/issue/WEB-3/comment"))
    client.add_comment("WEB-3", "hello")
    assert mock.writes[0].actor == "other"
    assert mock.issues["WEB-3"].comments[0].created != seen


@pytest.mark.parametrize(
    ("edit", "check"),
    [
        ({"priority": "Highest"}, lambda m: m.issues["WEB-1"].priority == "Highest"),
        (
            {"labels_add": ["confidential"]},
            lambda m: "confidential" in m.issues["WEB-1"].labels,
        ),
        (
            {"status": "In Progress"},
            lambda m: (
                (m.issues["WEB-1"].status, m.issues["WEB-1"].status_category)
                == ("In Progress", "indeterminate")
            ),
        ),
    ],
)
def test_concurrent_edit_with_explicit_edit(
    edit: dict[str, object],
    check: Callable[[MockJira], bool],
    mock: MockJira,
    client: JiraClient,
) -> None:
    mock.faults.add(
        Fault("concurrent_edit", "PUT", r"/rest/api/3/issue/WEB-1", edit=edit)  # type: ignore[arg-type]
    )
    client.edit_issue("WEB-1", {"summary": "mine"})
    assert check(mock)
    assert mock.issues["WEB-1"].summary == "mine"
    assert mock.writes[0].actor == "other"


def test_times_two_fires_twice_then_stops(mock: MockJira, client: JiraClient) -> None:
    mock.faults.add(Fault("error_500", "PUT", r"/rest/api/3/issue/WEB-2", times=2))
    for _ in range(2):
        with pytest.raises(JiraAmbiguous):
            client.edit_issue("WEB-2", {"summary": "a"})
    client.edit_issue("WEB-2", {"summary": "b"})
    assert mock.issues["WEB-2"].summary == "b"
    assert [w.applied for w in mock.writes] == [False, False, True]


def test_take_matches_method_and_full_path() -> None:
    plan = FaultPlan()
    plan.add(Fault("error_500", "POST", r"/rest/api/3/issue"))
    assert plan.take("PUT", "/rest/api/3/issue") is None
    assert plan.take("POST", "/rest/api/3/issue/WEB-1/comment") is None
    taken = plan.take("post", "/rest/api/3/issue")
    assert taken is not None
    assert taken.kind == "error_500"
    assert plan.take("POST", "/rest/api/3/issue") is None


def test_refused_write_is_logged_not_applied(mock: MockJira, client: JiraClient) -> None:
    from lockkeeper.jira.client import JiraBadRequest

    with pytest.raises(JiraBadRequest):
        client.create_issue(
            {"project": {"key": "NOPE"}, "issuetype": {"name": "Task"}, "summary": "x"}
        )
    assert [(w.applied, w.issue_key) for w in mock.writes] == [(False, None)]


def test_fault_rejects_unknown_edit_key() -> None:
    with pytest.raises(ValueError, match="bogus"):
        Fault("concurrent_edit", "PUT", r".*", edit={"bogus": 1})


def test_asgi_commit_then_timeout_sleeps_ten_seconds_after_commit(mock: MockJira) -> None:
    from starlette.testclient import TestClient

    slept: list[float] = []
    applied_when_slept: list[int] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        applied_when_slept.append(len(mock.writes))

    mock.faults.add(Fault("commit_then_timeout", "POST", r"/rest/api/3/issue"))
    app = asgi_app(mock, sleep=fake_sleep)
    resp = TestClient(app).post("/rest/api/3/issue", json={"fields": CREATE})
    assert slept == [10.0]
    assert applied_when_slept == [1]
    assert resp.status_code == 201
    assert resp.json()["key"] == "WEB-61"


def test_asgi_serves_reads_and_errors(mock: MockJira) -> None:
    from starlette.testclient import TestClient

    c = TestClient(asgi_app(mock))
    ok = c.get("/rest/api/3/issue/WEB-1", params={"fields": "summary"})
    assert ok.status_code == 200
    assert ok.json()["fields"]["summary"]
    bad = c.get("/rest/api/3/search/jql", params={"jql": "foo = 1", "fields": "summary"})
    assert bad.status_code == 400
    assert "foo" in bad.json()["errorMessages"][0]
    assert c.get("/nope").status_code == 404


def test_put_with_a_field_named_status_is_a_logged_400(mock: MockJira) -> None:
    resp = mock.handle(
        "PUT", "/rest/api/3/issue/WEB-1", {}, {"fields": {"status": {"name": "Done"}}}
    )
    assert resp.status == 400
    assert isinstance(resp.body, dict)
    assert "status" in resp.body["errors"]  # type: ignore[operator]
    assert [(w.applied, w.issue_key) for w in mock.writes] == [(False, "WEB-1")]


def test_a_route_that_raises_is_logged_and_answered_500(
    mock: MockJira, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(mock, "_edit", boom)
    mock._routes = [(m, p, boom if m == "PUT" else fn) for m, p, fn in mock._routes]  # type: ignore[misc]
    resp = mock.handle("PUT", "/rest/api/3/issue/WEB-1", {}, {"fields": {}})
    assert resp.status == 500
    assert [w.applied for w in mock.writes] == [False]


def test_invalid_json_write_is_logged_on_the_transport(mock: MockJira) -> None:
    http = httpx.Client(transport=mock.transport())
    resp = http.post(f"{mock.site_url}/rest/api/3/issue", content=b"{nope")
    assert resp.status_code == 400
    assert [(w.method, w.applied) for w in mock.writes] == [("POST", False)]


def test_invalid_json_write_is_logged_on_asgi(mock: MockJira) -> None:
    from starlette.testclient import TestClient

    resp = TestClient(asgi_app(mock)).post("/rest/api/3/issue", content=b"{nope")
    assert resp.status_code == 400
    assert [(w.method, w.applied) for w in mock.writes] == [("POST", False)]
