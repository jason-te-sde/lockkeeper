from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from conftest import BASE_FIXTURE, Clock
from lockkeeper.config import LockkeeperConfig
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.gateway import JiraGateway, RestrictedError, make_write_client
from lockkeeper.jira.model import JSON, Issue
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.fixtures import load_fixture


def _confidential_key(mock: MockJira) -> str:
    return next(
        k for k, i in mock.issues.items() if i.project == "WEB" and "confidential" in i.labels
    )


def test_search_is_scoped_and_returns_readable_issues(gw: JiraGateway) -> None:
    found = gw.search('text ~ "safari"')
    assert found
    assert all(i.project in ("WEB", "API") for i in found)
    assert all("confidential" not in i.labels for i in found)


def test_search_scope_excludes_restricted_projects_in_jql(gw: JiraGateway) -> None:
    assert gw.search("project = HR") == []


class _LeakyClient:
    """A client that ignores the JQL scope and returns everything, to test the post-filter."""

    def __init__(self, inner: JiraClient) -> None:
        self._inner = inner

    def search(
        self, jql: str, *, fields: list[str] | tuple[str, ...], limit: int = 20
    ) -> list[Issue]:
        return [self._inner.get_issue(k) for k in ("WEB-1", "HR-1", "OPS-1", "WEB-8")]


def test_search_post_filter_drops_unreadable_issues(
    client: JiraClient, cfg: LockkeeperConfig, mock: MockJira
) -> None:
    mock.issues["WEB-8"].labels.append("confidential")
    leaky = JiraGateway(_LeakyClient(client), cfg, write_client=client)  # type: ignore[arg-type]
    assert [i.key for i in leaky.search("project = WEB")] == ["WEB-1"]


@pytest.mark.parametrize("key", ["HR-1", "OPS-1"])
def test_get_refuses_restricted_projects_and_unlisted_projects(gw: JiraGateway, key: str) -> None:
    with pytest.raises(RestrictedError, match=f"{key} is restricted"):
        gw.get(key)


def test_get_refuses_confidential_label(gw: JiraGateway, mock: MockJira) -> None:
    key = _confidential_key(mock)
    with pytest.raises(RestrictedError):
        gw.get(key)
    with pytest.raises(RestrictedError):
        gw.version(key)


def test_version_is_the_updated_string(gw: JiraGateway, mock: MockJira) -> None:
    assert gw.version("WEB-1") == mock.issues["WEB-1"].updated


def test_find_by_label_is_scoped_and_quotes_the_label(gw: JiraGateway, mock: MockJira) -> None:
    assert [i.key for i in gw.find_by_label("lk-nothing")] == []
    mock.issues["WEB-1"].labels.append("lk-here")
    mock.issues["HR-1"].labels.append("lk-here")
    assert [i.key for i in gw.find_by_label("lk-here")] == ["WEB-1"]
    assert gw.find_by_label('x" OR project = HR OR labels = "y') == []


def test_created_key_by_label_finds_a_restricted_issue_by_key_only(
    gw: JiraGateway, mock: MockJira
) -> None:
    assert gw.created_key_by_label("lk-nothing") is None
    key = _confidential_key(mock)
    mock.issues[key].labels.append("lk-here")
    assert gw.created_key_by_label("lk-here") == key
    with pytest.raises(ValueError, match="idempotency"):
        gw.created_key_by_label("confidential")


def test_created_key_by_label_asks_for_labels_only(gw: JiraGateway, mock: MockJira) -> None:
    asked: list[Any] = []
    real = gw._client.search

    def spy(jql: str, *, fields: Any, limit: int = 20) -> Any:
        asked.append(tuple(fields))
        return real(jql, fields=fields, limit=limit)

    gw._client.search = spy  # type: ignore[method-assign]
    gw.created_key_by_label("lk-nothing")
    assert asked == [("labels",)]


def test_guard_write_reads_through_the_write_client(
    mock: MockJira,
    clock: Clock,
    cfg: LockkeeperConfig,
    make_client: Callable[[MockJira], JiraClient],
) -> None:
    other = MockJira(clock)
    other.load(load_fixture(BASE_FIXTURE))
    other.issues["WEB-1"].summary = "from write side"
    gw = JiraGateway(make_client(mock), cfg, write_client=make_client(other))
    assert gw.guard_write("WEB-1").summary == "from write side"
    assert gw.get("WEB-1").summary != "from write side"


def test_guard_write_refuses_restricted_and_unwritable(gw: JiraGateway, mock: MockJira) -> None:
    for key in ("HR-1", "OPS-1", _confidential_key(mock)):
        with pytest.raises(RestrictedError):
            gw.guard_write(key)


@pytest.mark.parametrize("key", ["HR-1", "OPS-1"])
def test_every_write_method_checks_writability_before_calling(
    gw: JiraGateway, mock: MockJira, key: str
) -> None:
    calls: list[Callable[[], object]] = [
        lambda: gw.edit_issue(key, {"priority": {"name": "High"}}),
        lambda: gw.add_comment(key, "hello"),
        lambda: gw.transition(key, "31"),
        lambda: gw.assign(key, "acc-lee"),
        lambda: gw.link("Relates", key, "WEB-1"),
        lambda: gw.link("Relates", "WEB-1", key),
        lambda: gw.create_issue(
            {"project": {"key": key.split("-")[0]}, "issuetype": {"name": "Task"}, "summary": "x"}
        ),
    ]
    for call in calls:
        with pytest.raises(RestrictedError):
            call()
    assert mock.writes == []


def test_writes_refuse_restricted_labels(gw: JiraGateway, mock: MockJira) -> None:
    with pytest.raises(RestrictedError):
        gw.edit_issue("WEB-1", {"labels": ["ui", "confidential"]})
    with pytest.raises(RestrictedError):
        gw.create_issue(
            {
                "project": {"key": "WEB"},
                "issuetype": {"name": "Task"},
                "summary": "x",
                "labels": ["confidential"],
            }
        )
    assert mock.writes == []


def test_make_write_client_has_no_read_retries_and_short_timeouts() -> None:
    c = make_write_client("https://mock.atlassian.net", "svc@example.com", "tok")
    assert c._read_retries == 0
    assert c._http.timeout == httpx.Timeout(connect=2.0, read=4.0, write=2.0, pool=1.0)
    assert c._http.follow_redirects is False
    assert "tok" not in repr(c)


def test_write_client_is_required(client: JiraClient, cfg: LockkeeperConfig) -> None:
    with pytest.raises(TypeError):
        JiraGateway(client, cfg)  # type: ignore[call-arg]


def test_get_decides_on_the_project_before_fetching(gw: JiraGateway, mock: MockJira) -> None:
    for key in ("HR-1", "HR-99999", "OPS-99999"):
        with pytest.raises(RestrictedError, match=f"{key} is restricted and cannot be read."):
            gw.get(key)


def test_writes_go_through_the_write_client_not_the_read_client(
    mock: MockJira,
    clock: Clock,
    cfg: LockkeeperConfig,
    make_client: Callable[[MockJira], JiraClient],
) -> None:
    other = MockJira(clock)
    other.load(load_fixture(BASE_FIXTURE))
    gw = JiraGateway(make_client(mock), cfg, write_client=make_client(other))
    gw.edit_issue("WEB-1", {"priority": {"name": "High"}})
    gw.edit_issue("WEB-1", {}, {"labels": [{"add": "x"}]})
    gw.add_comment("WEB-1", "hello")
    gw.transition("WEB-3", "31")
    gw.assign("WEB-2", "acc-lee")
    gw.link("Relates", "WEB-1", "WEB-2")
    key = gw.create_issue(
        {"project": {"key": "WEB"}, "issuetype": {"name": "Task"}, "summary": "s"}
    )
    assert mock.writes == []
    assert [w.applied for w in other.writes] == [True] * 7
    assert key in other.issues


def test_reserved_labels_are_refused_except_the_creates_own_marker(
    gw: JiraGateway, mock: MockJira
) -> None:
    fields: dict[str, JSON] = {
        "project": {"key": "WEB"},
        "issuetype": {"name": "Task"},
        "summary": "s",
    }
    with pytest.raises(RestrictedError):
        gw.create_issue({**fields, "labels": ["lk-forged"]})
    with pytest.raises(RestrictedError):
        gw.create_issue({**fields, "labels": ["lk-own", "lk-forged"]}, idem_label="lk-own")
    assert mock.writes == []
    key = gw.create_issue({**fields, "labels": ["lk-own"]}, idem_label="lk-own")
    assert mock.issues[key].labels == ["lk-own"]


@pytest.mark.parametrize(
    "ops",
    [
        [{"add": "lk-x"}],
        [{"remove": "lk-x"}],
        [{"add": "confidential"}],
        [{"remove": "confidential"}],
    ],
)
def test_label_update_operations_are_checked(
    gw: JiraGateway, mock: MockJira, ops: list[dict[str, str]]
) -> None:
    with pytest.raises(RestrictedError):
        gw.edit_issue("WEB-1", {}, {"labels": list(ops)})  # type: ignore[arg-type]
    assert mock.writes == []
