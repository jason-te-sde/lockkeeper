from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import Rig, call, reply, todo_key
from test_service import lead_plan, make_rig, self_plan

from lockkeeper.api.app import create_app
from lockkeeper.api.session import COOKIE, sign
from lockkeeper.api.sse import stream_task
from lockkeeper.config import LockkeeperConfig
from lockkeeper.mockjira.core import MockJira

__all__ = ["make_rig"]

SECRET = b"s" * 32
CSRF = {"X-Requested-With": "lockkeeper"}
NOW_S = 1_800_000_000.0


class Env:
    """An API over a rig, with one test client per signed-in user."""

    def __init__(self, rig: Rig, cfg: LockkeeperConfig) -> None:
        self.rig = rig
        self.now = NOW_S
        self.app = create_app(
            rig.lk,
            None,
            session_secret=SECRET,
            cfg=cfg,
            poll_interval_s=0.0,
            ping_interval_s=0.0,
            now_s=lambda: self.now,
        )

    def client(self, user: str | None = None) -> TestClient:
        client = TestClient(self.app)
        if user is not None:
            response = client.post("/api/session", json={"username": user}, headers=CSRF)
            assert response.status_code == 200, response.text
        return client


@pytest.fixture
def make_env(make_rig: Callable[..., Rig], cfg: LockkeeperConfig) -> Callable[..., Env]:
    def build(replies: list[Any]) -> Env:
        return Env(make_rig(replies), cfg)

    return build


def submit(env: Env, client: TestClient, request: str = "do it") -> str:
    response = client.post("/api/tasks", json={"request": request}, headers=CSRF)
    assert response.status_code == 200, response.text
    task_id: str = response.json()["task_id"]
    env.rig.lk.run(task_id)
    return task_id


def decide(
    client: TestClient, task_id: str, plan_hash: str, decision: str = "approve", **extra: Any
) -> Any:
    body = {"plan_hash": plan_hash, "decision": decision, **extra}
    return client.post(f"/api/tasks/{task_id}/decision", json=body, headers=CSRF)


# -- login, cookie, csrf -----------------------------------------------------------------------


def test_login_sets_a_strict_http_only_cookie_and_me_reports_the_user(
    make_env: Callable[..., Env], cfg: LockkeeperConfig
) -> None:
    env = make_env([])
    client = TestClient(env.app)
    response = client.post("/api/session", json={"username": "dana"}, headers=CSRF)
    assert response.status_code == 200
    header = response.headers["set-cookie"].lower()
    assert header.startswith(f"{COOKIE}=")
    for part in ("httponly", "samesite=strict", "path=/", "max-age=43200"):
        assert part in header
    assert client.get("/api/me").json() == {
        "username": "dana",
        "inbox_count": 0,
        "site_url": cfg.site_url,
        "projects": list(cfg.allowed_keys),
    }


def test_login_refuses_a_user_not_in_the_config(make_env: Callable[..., Env]) -> None:
    client = TestClient(make_env([]).app)
    response = client.post("/api/session", json={"username": "mallory"}, headers=CSRF)
    assert response.status_code == 403
    assert "set-cookie" not in response.headers
    assert client.get("/api/me").status_code == 401


def test_login_refuses_a_username_with_a_pipe(make_env: Callable[..., Env]) -> None:
    client = TestClient(make_env([]).app)
    response = client.post("/api/session", json={"username": "dana|1|x"}, headers=CSRF)
    assert response.status_code == 422
    assert "set-cookie" not in response.headers


def test_logout_clears_the_cookie(make_env: Callable[..., Env]) -> None:
    client = make_env([]).client("dana")
    assert client.delete("/api/session", headers=CSRF).status_code == 200
    assert client.get("/api/me").status_code == 401


ROUTES = [
    ("GET", "/api/me"),
    ("GET", "/api/tasks"),
    ("GET", "/api/tasks/lk-x"),
    ("GET", "/api/tasks/lk-x/stream"),
    ("GET", "/api/inbox"),
    ("POST", "/api/tasks"),
    ("POST", "/api/tasks/lk-x/decision"),
    ("POST", "/api/tasks/lk-x/cancel"),
    ("POST", "/api/tasks/lk-x/feedback"),
    ("DELETE", "/api/session"),
]


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_every_route_but_login_needs_a_cookie(
    make_env: Callable[..., Env], method: str, path: str
) -> None:
    client = TestClient(make_env([]).app)
    response = client.request(method, path, headers=CSRF, json={} if method != "GET" else None)
    assert response.status_code == 401
    assert set(response.json()) == {"detail"}


def test_a_tampered_cookie_is_refused(make_env: Callable[..., Env]) -> None:
    client = TestClient(make_env([]).app)
    cookie = sign("dana", SECRET, int(NOW_S))
    client.cookies.set(COOKIE, cookie[:-1] + ("0" if cookie[-1] != "0" else "1"))
    assert client.get("/api/me").status_code == 401


def test_a_cookie_forged_for_another_user_is_refused(make_env: Callable[..., Env]) -> None:
    env = make_env([])
    client = env.client("dana")
    _, issued, mac = client.cookies[COOKIE].split("|")
    client.cookies.clear()
    client.cookies.set(COOKIE, f"lee|{issued}|{mac}")
    assert client.get("/api/me").status_code == 401
    forged = TestClient(env.app)
    forged.cookies.set(COOKIE, sign("lee", b"guess" * 8, int(NOW_S)))
    assert forged.get("/api/me").status_code == 401


def test_an_expired_cookie_is_refused(make_env: Callable[..., Env]) -> None:
    env = make_env([])
    client = env.client("dana")
    env.now += 43_201
    assert client.get("/api/me").status_code == 401


def test_a_signed_cookie_for_a_user_removed_from_the_config_is_refused(
    make_env: Callable[..., Env],
) -> None:
    client = TestClient(make_env([]).app)
    client.cookies.set(COOKIE, sign("ghost", SECRET, int(NOW_S)))
    assert client.get("/api/me").status_code == 401


@pytest.mark.parametrize(
    ("method", "path"),
    [(m, p) for m, p in ROUTES if m != "GET"] + [("POST", "/api/session")],
)
def test_a_write_without_the_header_is_forbidden_before_the_body_is_read(
    make_env: Callable[..., Env], method: str, path: str
) -> None:
    client = make_env([]).client("dana")
    response = client.request(method, path, content=b"{not json")
    assert response.status_code == 403
    assert set(response.json()) == {"detail"}


def test_a_wrong_header_value_is_forbidden(make_env: Callable[..., Env]) -> None:
    client = make_env([]).client("dana")
    response = client.post(
        "/api/tasks", json={"request": "x"}, headers={"X-Requested-With": "XMLHttpRequest"}
    )
    assert response.status_code == 403


# -- tasks and decisions -----------------------------------------------------------------------


def test_the_self_policy_approve_path_runs_through_http(make_env: Callable[..., Env]) -> None:
    env = make_env(self_plan())
    dana = env.client("dana")
    task_id = submit(env, dana, "Lower WEB-2")
    view = dana.get(f"/api/tasks/{task_id}").json()
    assert view["lifecycle"] == "awaiting_approval"
    assert view["can_approve"] is True
    assert view["plan"][0]["diff"][0]["field"] == "priority"

    response = decide(dana, task_id, view["plan_hash"])
    assert response.status_code == 200
    assert response.json()["lifecycle"] == "committing"
    env.rig.lk.run(task_id)
    done = dana.get(f"/api/tasks/{task_id}").json()
    assert done["lifecycle"] == "notified"
    assert done["answer"] == "Set WEB-2 priority to Low."
    assert env.rig.mock.issues["WEB-2"].priority == "Low"
    assert [t["task_id"] for t in dana.get("/api/tasks").json()] == [task_id]


def test_a_requester_cannot_decide_a_lead_plan_and_nothing_changes(
    make_env: Callable[..., Env], mock: MockJira
) -> None:
    env = make_env(lead_plan(todo_key(mock)))
    dana = env.client("dana")
    task_id = submit(env, dana)
    plan_hash = dana.get(f"/api/tasks/{task_id}").json()["plan_hash"]
    response = decide(dana, task_id, plan_hash)
    assert response.status_code == 403
    assert set(response.json()) == {"detail"}
    after = dana.get(f"/api/tasks/{task_id}").json()
    assert after["lifecycle"] == "awaiting_approval"
    assert after["can_approve"] is False
    assert env.rig.decisions(task_id) == []


def test_a_stale_plan_hash_is_refused(make_env: Callable[..., Env]) -> None:
    env = make_env(self_plan())
    dana = env.client("dana")
    task_id = submit(env, dana)
    assert decide(dana, task_id, "0" * 64).status_code == 403


def edit_plan() -> list[Any]:
    return [
        reply(call("w1", "update_fields", key="WEB-2", priority="High")),
        reply(text="Set WEB-2 priority."),
    ]


def test_an_approval_with_edits_writes_the_edited_args(make_env: Callable[..., Env]) -> None:
    env = make_env(edit_plan())
    dana = env.client("dana")
    task_id = submit(env, dana)
    view = dana.get(f"/api/tasks/{task_id}").json()
    args = {**view["plan"][0]["args"], "priority": "Highest"}
    response = decide(dana, task_id, view["plan_hash"], modified=[{"index": 0, "args": args}])
    assert response.status_code == 200, response.text
    assert response.json()["lifecycle"] == "committing"
    assert env.rig.decisions(task_id)[0].modified is not None
    env.rig.lk.run(task_id)
    assert env.rig.mock.issues["WEB-2"].priority == "Highest"


@pytest.mark.parametrize(
    "edit",
    [
        {"index": 0, "args": {"key": "WEB-2", "priority": "Low"}, "tool": "add_comment"},
        {"index": 0, "args": {"key": "WEB-2", "priority": "Low"}, "target_ref": "issue:WEB-3"},
        {"index": 0, "args": {"key": "WEB-2", "priority": "Low"}, "call_id": "other"},
        {"index": 0, "args": {"key": "WEB-3", "priority": "Low"}},
        {"index": 0, "args": {"priority": "Low"}},
        {"index": 0, "args": {"key": "WEB-2", "project": "API", "priority": "Low"}},
        {"index": 1, "args": {"key": "WEB-2", "priority": "Low"}},
        {"index": -1, "args": {"key": "WEB-2", "priority": "Low"}},
    ],
)
def test_an_edit_that_names_another_tool_target_or_identity_is_unprocessable(
    make_env: Callable[..., Env], edit: dict[str, Any]
) -> None:
    env = make_env(edit_plan())
    dana = env.client("dana")
    task_id = submit(env, dana)
    plan_hash = dana.get(f"/api/tasks/{task_id}").json()["plan_hash"]
    response = decide(dana, task_id, plan_hash, modified=[edit])
    assert response.status_code == 422
    assert set(response.json()) == {"detail"}
    assert env.rig.decisions(task_id) == []


def test_two_edits_of_one_action_are_unprocessable(make_env: Callable[..., Env]) -> None:
    env = make_env(edit_plan())
    dana = env.client("dana")
    task_id = submit(env, dana)
    view = dana.get(f"/api/tasks/{task_id}").json()
    edit = {"index": 0, "args": view["plan"][0]["args"]}
    assert decide(dana, task_id, view["plan_hash"], modified=[edit, edit]).status_code == 422


def test_an_invalid_edited_value_is_unprocessable(make_env: Callable[..., Env]) -> None:
    env = make_env(edit_plan())
    dana = env.client("dana")
    task_id = submit(env, dana)
    view = dana.get(f"/api/tasks/{task_id}").json()
    args = {**view["plan"][0]["args"], "priority": "Urgent-ish"}
    response = decide(dana, task_id, view["plan_hash"], modified=[{"index": 0, "args": args}])
    assert response.status_code == 422
    assert env.rig.decisions(task_id) == []


def test_a_rejection_with_a_reason_sends_the_model_back(make_env: Callable[..., Env]) -> None:
    env = make_env(edit_plan())
    dana = env.client("dana")
    task_id = submit(env, dana)
    plan_hash = dana.get(f"/api/tasks/{task_id}").json()["plan_hash"]
    response = decide(dana, task_id, plan_hash, "reject", reason="wrong issue")
    assert response.status_code == 200
    assert response.json()["lifecycle"] == "rejected"


def test_a_bad_decision_word_is_unprocessable(make_env: Callable[..., Env]) -> None:
    env = make_env(edit_plan())
    dana = env.client("dana")
    task_id = submit(env, dana)
    assert decide(dana, task_id, "x", "maybe").status_code == 422


def test_an_unknown_task_is_not_found(make_env: Callable[..., Env]) -> None:
    dana = make_env([]).client("dana")
    assert dana.get("/api/tasks/lk-nope").status_code == 404
    assert dana.get("/api/tasks/lk-nope/stream").status_code == 404
    assert decide(dana, "lk-nope", "x").status_code == 404
    response = dana.post("/api/tasks/lk-nope/cancel", json={"reason": "x"}, headers=CSRF)
    assert response.status_code == 404
    assert "Traceback" not in response.text


def test_an_empty_request_is_unprocessable(make_env: Callable[..., Env]) -> None:
    dana = make_env([]).client("dana")
    response = dana.post("/api/tasks", json={"request": ""}, headers=CSRF)
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], str)


def test_cancel_by_the_requester_and_by_a_stranger(make_env: Callable[..., Env]) -> None:
    env = make_env(self_plan())
    dana, sam = env.client("dana"), env.client("sam")
    task_id = submit(env, dana)
    refused = sam.post(f"/api/tasks/{task_id}/cancel", json={"reason": "no"}, headers=CSRF)
    assert refused.status_code == 403
    ok = dana.post(f"/api/tasks/{task_id}/cancel", json={"reason": "changed my mind"}, headers=CSRF)
    assert ok.status_code == 200
    env.rig.lk.run(task_id)
    assert dana.get(f"/api/tasks/{task_id}").json()["lifecycle"] == "cancelled"


def test_the_task_list_is_per_user_even_when_others_filled_the_newest_slots(
    make_env: Callable[..., Env],
) -> None:
    env = make_env([])
    dana, lee = env.client("dana"), env.client("lee")
    first = dana.post("/api/tasks", json={"request": "mine"}, headers=CSRF).json()["task_id"]
    for _ in range(55):
        env.rig.clock.advance(1000)
        lee.post("/api/tasks", json={"request": "theirs"}, headers=CSRF)
    assert [t["task_id"] for t in dana.get("/api/tasks").json()] == [first]
    assert len(lee.get("/api/tasks").json()) == 50


def test_an_unauthorized_edit_is_forbidden_not_unprocessable(
    make_env: Callable[..., Env], mock: MockJira
) -> None:
    env = make_env(lead_plan(todo_key(mock)))
    dana, sam = env.client("dana"), env.client("sam")
    task_id = submit(env, dana)
    plan_hash = dana.get(f"/api/tasks/{task_id}").json()["plan_hash"]
    for edit in (
        {"index": 9, "args": {}},
        {"index": 0, "args": {"key": "WEB-1", "to_status": "Done"}},
    ):
        assert decide(sam, task_id, plan_hash, modified=[edit]).status_code == 403
        assert decide(dana, task_id, plan_hash, modified=[edit]).status_code == 403
    assert decide(sam, task_id, "stale", modified=[{"index": 9, "args": {}}]).status_code == 403


def test_an_edit_on_a_task_no_longer_waiting_is_forbidden(make_env: Callable[..., Env]) -> None:
    env = make_env(self_plan())
    dana = env.client("dana")
    task_id = submit(env, dana)
    plan_hash = dana.get(f"/api/tasks/{task_id}").json()["plan_hash"]
    decide(dana, task_id, plan_hash)
    response = decide(dana, task_id, plan_hash, modified=[{"index": 9, "args": {}}])
    assert response.status_code == 403


def test_an_empty_edit_list_is_unprocessable(make_env: Callable[..., Env]) -> None:
    env = make_env(edit_plan())
    dana = env.client("dana")
    task_id = submit(env, dana)
    plan_hash = dana.get(f"/api/tasks/{task_id}").json()["plan_hash"]
    assert decide(dana, task_id, plan_hash, modified=[]).status_code == 422
    assert env.rig.decisions(task_id) == []


def test_a_value_error_from_the_service_is_unprocessable(
    make_env: Callable[..., Env], monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_env(self_plan())
    dana = env.client("dana")
    task_id = submit(env, dana)

    def refuse(*_args: Any, **_kw: Any) -> None:
        raise ValueError("score must be from 1 to 5, got 9")

    monkeypatch.setattr(env.rig.lk, "feedback", refuse)
    response = dana.post(
        f"/api/tasks/{task_id}/feedback", json={"score": 3, "correction": ""}, headers=CSRF
    )
    assert response.status_code == 422
    assert response.json() == {"detail": "score must be from 1 to 5, got 9"}


def test_the_inbox_count_falls_when_the_lead_decides(
    make_env: Callable[..., Env], mock: MockJira
) -> None:
    env = make_env(lead_plan(todo_key(mock)))
    dana, lee = env.client("dana"), env.client("lee")
    task_id = submit(env, dana)
    assert lee.get("/api/me").json()["inbox_count"] == 1
    assert [t["task_id"] for t in lee.get("/api/inbox").json()] == [task_id]
    assert dana.get("/api/inbox").json() == []
    view = lee.get(f"/api/tasks/{task_id}").json()
    assert view["can_approve"] is True
    assert decide(lee, task_id, view["plan_hash"]).status_code == 200
    assert lee.get("/api/me").json()["inbox_count"] == 0
    assert lee.get("/api/inbox").json() == []


def test_feedback_is_stored_and_validated(make_env: Callable[..., Env]) -> None:
    env = make_env(self_plan())
    dana, sam = env.client("dana"), env.client("sam")
    task_id = submit(env, dana)
    url = f"/api/tasks/{task_id}/feedback"
    early = dana.post(url, json={"score": 4, "correction": ""}, headers=CSRF)
    assert early.status_code == 403
    plan_hash = dana.get(f"/api/tasks/{task_id}").json()["plan_hash"]
    decide(dana, task_id, plan_hash)
    env.rig.lk.run(task_id)

    assert dana.post(url, json={"score": 9, "correction": ""}, headers=CSRF).status_code == 422
    assert dana.post(url, json={"score": 0, "correction": ""}, headers=CSRF).status_code == 422
    assert sam.post(url, json={"score": 3, "correction": ""}, headers=CSRF).status_code == 403
    ok = dana.post(url, json={"score": 5, "correction": "perfect"}, headers=CSRF)
    assert ok.status_code == 200
    body = dana.get(f"/api/tasks/{task_id}").json()
    assert body["lifecycle"] == "feedback_collected"
    assert body["feedback"]["score"] == 5
    assert body["feedback"]["correction"] == "perfect"


def test_error_bodies_carry_only_a_detail(make_env: Callable[..., Env]) -> None:
    env = make_env([])
    client = env.client("dana")
    for response in (
        client.get("/api/tasks/lk-nope"),
        client.post("/api/tasks", json={}, headers=CSRF),
        TestClient(env.app).get("/api/me"),
    ):
        assert set(response.json()) == {"detail"}
        assert "Traceback" not in response.text
        assert SECRET.decode() not in response.text


# -- server-sent events ------------------------------------------------------------------------


def events(text: str) -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    for block in text.strip().split("\n\n"):
        lines = block.split("\n")
        if lines[0].startswith(":"):
            out.append(("comment", lines[0]))
            continue
        name = lines[0].removeprefix("event: ")
        out.append((name, json.loads(lines[1].removeprefix("data: "))))
    return out


def test_the_stream_yields_steps_then_the_waiting_state_and_ends(
    make_env: Callable[..., Env],
) -> None:
    env = make_env(self_plan())
    dana = env.client("dana")
    task_id = submit(env, dana)
    with dana.stream("GET", f"/api/tasks/{task_id}/stream") as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        text = "".join(response.iter_text())
    seen = [(n, p) for n, p in events(text) if n != "comment"]
    names = [n for n, _ in seen]
    assert names[-1] == "state"
    assert set(names[:-1]) == {"step"}
    assert seen[-1][1] == {"lifecycle": "awaiting_approval"}
    steps = dana.get(f"/api/tasks/{task_id}").json()["steps"]
    assert [p for n, p in seen if n == "step"] == steps
    assert set(steps[0]) == {"at", "kind", "text"}


def test_the_stream_ends_at_a_terminal_lifecycle(make_env: Callable[..., Env]) -> None:
    env = make_env(self_plan())
    dana = env.client("dana")
    task_id = submit(env, dana)
    dana.post(f"/api/tasks/{task_id}/cancel", json={"reason": "x"}, headers=CSRF)
    env.rig.lk.run(task_id)
    with dana.stream("GET", f"/api/tasks/{task_id}/stream") as response:
        text = "".join(response.iter_text())
    assert events(text)[-1] == ("state", {"lifecycle": "cancelled"})


def drive(env: Env, task_id: str, *, disconnect_after: int, ping_s: float) -> list[str]:
    """Collect a stream's chunks for a task that never finishes, hanging up after some polls."""
    polls = 0

    async def gone() -> bool:
        nonlocal polls
        polls += 1
        return polls > disconnect_after

    async def collect() -> list[str]:
        chunks: AsyncIterator[str] = stream_task(
            env.rig.lk, task_id, gone, poll_interval_s=0.0, ping_interval_s=ping_s
        )
        return [chunk async for chunk in chunks]

    return asyncio.run(collect())


def test_the_stream_stops_when_the_client_disconnects(make_env: Callable[..., Env]) -> None:
    env = make_env(self_plan())
    task_id = env.rig.lk.submit("dana", "do it")
    chunks = drive(env, task_id, disconnect_after=3, ping_s=1000.0)
    names = [c.split("\n")[0] for c in chunks]
    assert names == ["event: step", "event: state"]
    assert json.loads(chunks[1].split("\n")[1].removeprefix("data: ")) == {
        "lifecycle": "researching"
    }


def test_idle_streams_send_a_ping_comment(make_env: Callable[..., Env]) -> None:
    env = make_env(self_plan())
    task_id = env.rig.lk.submit("dana", "do it")
    chunks = drive(env, task_id, disconnect_after=4, ping_s=0.0)
    assert chunks.count(": ping\n\n") >= 2


def test_a_stream_that_stays_open_is_closed_after_its_maximum_duration(
    make_env: Callable[..., Env],
) -> None:
    env = make_env(self_plan())
    task_id = env.rig.lk.submit("dana", "do it")
    clock = iter(range(1000))

    async def never() -> bool:
        return False

    async def collect() -> list[str]:
        gen = stream_task(
            env.rig.lk,
            task_id,
            never,
            poll_interval_s=0.0,
            ping_interval_s=1000.0,
            max_duration_s=5.0,
            monotonic=lambda: float(next(clock)),
        )
        return [chunk async for chunk in gen]

    chunks = asyncio.run(collect())
    assert chunks[-1] == 'event: state\ndata: {"lifecycle":"researching"}\n\n'


def test_new_steps_and_changes_arrive_while_the_stream_is_open(
    make_env: Callable[..., Env],
) -> None:
    env = make_env(self_plan())
    task_id = env.rig.lk.submit("dana", "do it")
    polls = 0

    async def gone() -> bool:
        nonlocal polls
        polls += 1
        if polls == 3:
            env.rig.lk.run(task_id)
        return polls > 6

    async def collect() -> list[str]:
        gen = stream_task(env.rig.lk, task_id, gone, poll_interval_s=0.0, ping_interval_s=1000.0)
        return [chunk async for chunk in gen]

    chunks = asyncio.run(collect())
    states = [
        json.loads(c.split("\n")[1].removeprefix("data: "))["lifecycle"]
        for c in chunks
        if c.startswith("event: state")
    ]
    assert states[0] == "researching"
    assert states[-1] == "awaiting_approval"
    assert re.search(r"proposed 1 change", "".join(chunks))


def test_a_poisoned_task_does_not_break_me_or_the_lists(make_env: Callable[..., Env]) -> None:
    from sluice.core.effects import RequestApproval
    from sluice.core.events import ApprovalDecided
    from sluice.core.model import Decision

    env = make_env([self_plan()[0], self_plan()[0]])
    client = env.client("dana")
    bad = submit(env, client, "one")
    good = submit(env, client, "two")
    rig = env.rig
    state = rig.lk.state(bad)
    request = next(e for e in state.outstanding.values() if isinstance(e, RequestApproval))
    apr = "apr_" + "0" * 24
    poison = ApprovalDecided(
        f"{apr}:approve", rig.clock(), state.plan_hash or "", request.effect_id,
        Decision.APPROVE, apr, "dana", "soon",  # type: ignore[arg-type]
    )  # fmt: skip
    rig.store.inject(bad, poison, expected_version=state.version)
    me = client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["inbox_count"] == 1
    assert [t["task_id"] for t in client.get("/api/inbox").json()] == [good]
    assert [t["task_id"] for t in client.get("/api/tasks").json()] == [good]


def test_healthz_needs_no_session(make_env: Callable[..., Env]) -> None:
    client = make_env([]).client()
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"ok": True}
