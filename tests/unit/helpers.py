from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from sluice.approvals.records import MemoryApprovals
from sluice.core.config import KernelConfig
from sluice.core.events import ApprovalDecided
from sluice.core.model import Action, ToolCall
from sluice.models.base import ModelAdapter, ModelReply
from sluice.models.scripted import ScriptedModel
from sluice.tools import ToolRegistry

from conftest import Clock
from direct_store import DirectWriteStore
from lockkeeper.config import LockkeeperConfig
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.gateway import JiraGateway
from lockkeeper.kb import KnowledgeBase
from lockkeeper.meta import MemoryMeta
from lockkeeper.mockjira.core import MockJira
from lockkeeper.service import Lockkeeper

KB_DIR = Path(__file__).resolve().parents[2] / "kb"
KERNEL = KernelConfig(binding_key=b"k" * 32, execute_timeout_ms=20_000)

IDEM = "abcdef0123456789-key"
LABEL = "lk-abcdef012345"
MARKER = "[lockkeeper:lk-abcdef012345]"


def prepare(registry: ToolRegistry, tool: str, **args: Any) -> Action:
    (action,) = registry.prepare([ToolCall("c1", tool, args)])
    return action


def confidential_key(mock: MockJira) -> str:
    return next(
        k for k, i in mock.issues.items() if i.project == "WEB" and "confidential" in i.labels
    )


def todo_key(mock: MockJira) -> str:
    """A readable WEB issue in To Do."""
    return next(
        k
        for k, i in mock.issues.items()
        if i.project == "WEB" and i.status == "To Do" and "confidential" not in i.labels
    )


def ours(mock: MockJira) -> list[Any]:
    return [w for w in mock.writes if w.actor == "lockkeeper"]


class Now:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock

    def now_ms(self) -> int:
        return self._clock()


def call(call_id: str, tool: str, **args: Any) -> ToolCall:
    return ToolCall(call_id, tool, args)


def reply(*calls: ToolCall, text: str = "") -> ModelReply:
    return ModelReply(text, calls, 10, 5)


class Rig:
    def __init__(
        self,
        mock: MockJira,
        make_client: Callable[[MockJira], JiraClient],
        cfg: LockkeeperConfig,
        clock: Clock,
        replies: list[ModelReply] | None = None,
        hook: Callable[[str, Any], None] | None = None,
        *,
        model: ModelAdapter | None = None,
        kernel: KernelConfig = KERNEL,
        tools: Callable[[], AbstractContextManager[ToolRegistry]] | None = None,
    ) -> None:
        self.mock = mock
        self.clock = clock
        self.store = DirectWriteStore()
        self.approvals = MemoryApprovals()
        self.meta = MemoryMeta()
        self.model: ModelAdapter = model if model is not None else ScriptedModel(replies or [])
        self.kernel = kernel
        self.tools = tools
        self.runnable: list[str] = []
        self.gateway = JiraGateway(make_client(mock), cfg, write_client=make_client(mock))
        self.hook = hook
        self.lk = self.service(cfg)

    def service(self, cfg: LockkeeperConfig) -> Lockkeeper:
        """A service over the same store, meta, approvals and gateway, under another config."""
        return Lockkeeper(
            cfg=cfg,
            kernel=self.kernel,
            store=self.store,
            approvals=self.approvals,
            meta=self.meta,
            gateway=self.gateway,
            kb=KnowledgeBase.load(KB_DIR),
            model=self.model,
            clock=Now(self.clock),
            on_runnable=self.runnable.append,
            hook=self.hook,
            tools=self.tools,
        )

    def propose(self, requester: str = "dana", request: str = "do it") -> str:
        task_id = self.lk.submit(requester, request)
        self.lk.run(task_id)
        return task_id

    def decisions(self, task_id: str) -> list[ApprovalDecided]:
        return [
            se.event for se in self.store.read(task_id) if isinstance(se.event, ApprovalDecided)
        ]
