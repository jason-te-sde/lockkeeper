"""Request bodies. Unknown fields are refused, so an edit cannot smuggle in a new tool."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from lockkeeper.jira.model import JSON


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LoginBody(_Body):
    """Sign in as a configured user."""

    username: str = Field(min_length=1, max_length=64)


class TaskBody(_Body):
    """A new request."""

    request: str = Field(min_length=1, max_length=4000)


class Edit(_Body):
    """New arguments for one proposed action."""

    index: int
    args: dict[str, JSON]


class DecisionBody(_Body):
    """An approver's answer to a proposed plan."""

    plan_hash: str = Field(min_length=1, max_length=128)
    decision: Literal["approve", "reject"]
    reason: str = Field(default="", max_length=2000)
    modified: list[Edit] | None = Field(default=None, min_length=1)


class CancelBody(_Body):
    """Why a task is being cancelled."""

    reason: str = Field(default="", max_length=2000)


class FeedbackBody(_Body):
    """A requester's rating of a finished task."""

    score: int = Field(ge=1, le=5)
    correction: str = Field(default="", max_length=4000)
