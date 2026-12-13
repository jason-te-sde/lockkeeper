"""The FastAPI application."""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from sluice.core.model import Action, Decision
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Receive, Scope, Send

from lockkeeper.api.schemas import (
    CancelBody,
    DecisionBody,
    Edit,
    FeedbackBody,
    LoginBody,
    TaskBody,
)
from lockkeeper.api.session import COOKIE, MAX_AGE_S, SEPARATOR, sign, verify
from lockkeeper.api.sse import stream_task
from lockkeeper.config import LockkeeperConfig
from lockkeeper.qrunner import QueueRunner
from lockkeeper.runner import Runner
from lockkeeper.service import IDENTITY_ARGS, InvalidEdit, Lockkeeper, NotAllowed, NotFound

CSRF_HEADER = b"x-requested-with"
CSRF_VALUE = b"lockkeeper"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class _RequireHeader:
    """Refuse every state-changing request that lacks the custom header, before its body is read."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] not in SAFE_METHODS:
            headers = dict(scope["headers"])
            if headers.get(CSRF_HEADER) != CSRF_VALUE:
                response = JSONResponse(
                    {"detail": "missing header X-Requested-With: lockkeeper"}, status_code=403
                )
                await response(scope, receive, send)
                return
        await self._app(scope, receive, send)


def current_user(request: Request) -> str:
    """Return the signed-in user from the session cookie, or answer 401."""
    state = request.app.state
    cookie = request.cookies.get(COOKIE)
    name = verify(cookie, state.session_secret, int(state.now_s())) if cookie else None
    if name is None or name not in state.cfg.users:
        raise HTTPException(status_code=401, detail="sign in required")
    return str(name)


User = Annotated[str, Depends(current_user)]


def _unprocessable(detail: str) -> InvalidEdit:
    return InvalidEdit(detail)


def _rebuild(proposed: list[Action], edits: list[Edit]) -> list[Action]:
    """Return the plan with each edited action's `args` replaced and nothing else."""
    by_index: dict[int, Edit] = {}
    for edit in edits:
        if not 0 <= edit.index < len(proposed):
            raise _unprocessable(
                f"edit names action {edit.index}, but the plan has {len(proposed)}"
            )
        if edit.index in by_index:
            raise _unprocessable(f"action {edit.index} is edited twice")
        by_index[edit.index] = edit
    out: list[Action] = []
    for i, old in enumerate(proposed):
        chosen = by_index.get(i)
        if chosen is None:
            out.append(old)
            continue
        for name in IDENTITY_ARGS:
            if chosen.args.get(name) != old.args.get(name):
                raise _unprocessable(f"action {i}: {name} cannot be changed by an edit")
        out.append(dataclasses.replace(old, args=dict(chosen.args)))
    return out


def _json(value: Any) -> Any:
    return jsonable_encoder(value)


def create_app(
    service: Lockkeeper,
    runner: Runner | QueueRunner | None,
    *,
    session_secret: bytes,
    cfg: LockkeeperConfig,
    poll_interval_s: float = 0.25,
    ping_interval_s: float = 15.0,
    max_stream_s: float = 600.0,
    now_s: Callable[[], float] = time.time,
) -> FastAPI:
    """Build the API over a service.

    Tasks announce themselves to the runner through the service's own hook, so `runner` is only
    kept for the app's owner.
    """
    app = FastAPI(title="lockkeeper", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.session_secret = session_secret
    app.state.cfg = cfg
    app.state.now_s = now_s
    app.state.runner = runner
    app.add_middleware(_RequireHeader)

    @app.exception_handler(RequestValidationError)
    async def invalid(_request: Request, exc: RequestValidationError) -> JSONResponse:
        parts = []
        for err in exc.errors():
            where = ".".join(str(p) for p in err["loc"][1:])
            parts.append(f"{where}: {err['msg']}" if where else str(err["msg"]))
        return JSONResponse({"detail": "; ".join(parts) or "invalid request"}, status_code=422)

    @app.exception_handler(InvalidEdit)
    async def invalid_edit(_request: Request, exc: InvalidEdit) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(NotAllowed)
    async def not_allowed(_request: Request, exc: NotAllowed) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(NotFound)
    async def not_found(_request: Request, exc: NotFound) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(ValueError)
    async def bad_value(_request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(Exception)
    async def failed(_request: Request, _exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": "internal error"}, status_code=500)

    @app.get("/healthz")
    def healthz() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/api/session")
    def login(body: LoginBody) -> JSONResponse:
        if SEPARATOR in body.username:
            raise _unprocessable(f"a username cannot contain {SEPARATOR!r}")
        if body.username not in cfg.users:
            raise HTTPException(status_code=403, detail="unknown user")
        response = JSONResponse({"username": body.username})
        response.set_cookie(
            COOKIE,
            sign(body.username, session_secret, int(now_s())),
            max_age=MAX_AGE_S,
            path="/",
            httponly=True,
            samesite="strict",
        )
        return response

    @app.delete("/api/session")
    def logout(_user: User) -> JSONResponse:
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, path="/", httponly=True, samesite="strict")
        return response

    @app.get("/api/me")
    def me(user: User) -> dict[str, Any]:
        return {
            "username": user,
            "inbox_count": len(service.inbox(user)),
            "site_url": cfg.site_url,
            "projects": list(cfg.allowed_keys),
        }

    @app.post("/api/tasks")
    def create_task(body: TaskBody, user: User) -> dict[str, str]:
        return {"task_id": service.submit(user, body.request)}

    @app.get("/api/tasks")
    def list_tasks(user: User) -> Any:
        return _json(service.recent(user))

    @app.get("/api/tasks/{task_id}")
    def get_task(task_id: str, user: User) -> Any:
        return _json(service.view(task_id, user))

    @app.get("/api/tasks/{task_id}/stream")
    async def stream(task_id: str, request: Request, user: User) -> StreamingResponse:
        await run_in_threadpool(service.view, task_id, user)
        return StreamingResponse(
            stream_task(
                service,
                task_id,
                request.is_disconnected,
                poll_interval_s=poll_interval_s,
                ping_interval_s=ping_interval_s,
                max_duration_s=max_stream_s,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/tasks/{task_id}/decision")
    def decide(task_id: str, body: DecisionBody, user: User) -> Any:
        edits = body.modified
        modified = (lambda plan: _rebuild(plan, edits)) if edits is not None else None
        service.decide(
            task_id,
            user,
            body.plan_hash,
            Decision(body.decision),
            reason=body.reason,
            modified=modified,
        )
        return _json(service.view(task_id, user))

    @app.post("/api/tasks/{task_id}/cancel")
    def cancel(task_id: str, body: CancelBody, user: User) -> Any:
        service.cancel(task_id, user, body.reason)
        return _json(service.view(task_id, user))

    @app.post("/api/tasks/{task_id}/feedback")
    def feedback(task_id: str, body: FeedbackBody, user: User) -> Any:
        service.feedback(task_id, user, body.score, body.correction)
        return _json(service.view(task_id, user))

    @app.get("/api/inbox")
    def inbox(user: User) -> Any:
        return _json(service.inbox(user))

    return app
