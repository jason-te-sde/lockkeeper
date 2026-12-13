"""The lockkeeper service: tasks, approvals and views on top of the sluice runtime."""

from __future__ import annotations

import contextlib
import hashlib
import re
import uuid
from collections.abc import Callable, Collection, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from pydantic import ValidationError
from sluice.approvals.decide import ApprovalMismatch, decide
from sluice.approvals.records import ApprovalRegistry
from sluice.core.config import KernelConfig
from sluice.core.effects import Finish, Notify, RequestApproval
from sluice.core.events import (
    ActionCommitted,
    ActionDispatched,
    ActionOutcomeUnknown,
    ActionRejected,
    ActionsPrepared,
    ActionStale,
    ApprovalDecided,
    Cancelled,
    EffectDone,
    Event,
    ModelFailed,
    ModelReplied,
    PrepareFailed,
    ReconcileResolved,
    Submitted,
)
from sluice.core.model import (
    TERMINAL,
    Action,
    ActionState,
    Decision,
    Outcome,
    TaskStatus,
    ToolCall,
)
from sluice.core.state import TaskState
from sluice.core.step import fold, step
from sluice.models.base import ModelAdapter
from sluice.store.base import (
    EXTERNAL_EPOCH,
    DuplicateEvent,
    EventStore,
    TaskNotFound,
    VersionConflict,
)
from sluice.tools import PrepareError, ToolRegistry
from sluice.worker.ports import Clock, Hook
from sluice.worker.pump import Worker

from lockkeeper.agent.prompt import system_prompt
from lockkeeper.config import LockkeeperConfig
from lockkeeper.diff import FieldDiff, action_diff
from lockkeeper.jira.client import InvalidIssueKey, JiraError
from lockkeeper.jira.gateway import JiraGateway, RestrictedError
from lockkeeper.jira.model import JSON, Issue
from lockkeeper.kb import KnowledgeBase
from lockkeeper.lifecycle import lifecycle
from lockkeeper.meta import Feedback, MetaStore, TaskMeta
from lockkeeper.policy import (
    action_writable,
    eligible_approvers,
    may_approve,
    projects_of,
    required_policy,
)
from lockkeeper.tools.registry import build_registry
from lockkeeper.tools.writes import WRITE_SPECS

type Probe = Issue | Literal["restricted", "unreadable"]
type OutcomeKind = Literal["write", "answer", "clarify", "refuse", "unsupported", "none"]

LEASE_TTL_MS = 30_000
IDENTITY_ARGS = ("key", "from_key", "project")
PREFIXES: dict[str, OutcomeKind] = {
    "CLARIFY:": "clarify",
    "REFUSE:": "refuse",
    "UNSUPPORTED:": "unsupported",
}
REDACTED = "[restricted issue]"
MARKUP = " \t\r\n`*_"
CANCEL_ATTEMPTS = 5
WORKER_ONLY = "the task log holds an event that only a worker may write"
TAMPERED = "the task log holds an event that no honest caller writes; the task was stopped"
APPROVAL_ID = re.compile(r"apr_[0-9a-f]{24}")
KEY_TOKEN = re.compile(r"\b[A-Z][A-Z0-9_]*-\d+\b", re.IGNORECASE)
MAX_STEP_KEYS = 20
MAX_STEP_TEXT = 200


class NotAllowed(Exception):  # noqa: N818 - name fixed by the interface
    """The user may not do this, or the request no longer matches the task."""


class InvalidEdit(NotAllowed):
    """An edited plan breaks a rule."""


class _Tampered(Exception):  # noqa: N818 - internal signal, never leaves `run`
    """Ends a worker's run from its hook once the task's log is found tampered."""


class NotFound(Exception):  # noqa: N818 - name fixed by the interface
    """No such task."""


@dataclass(frozen=True)
class Step:
    """One line of the task's activity."""

    at: int
    kind: str
    text: str


@dataclass(frozen=True)
class TimelineEntry:
    """A moment in the task's lifecycle."""

    at: int
    label: str
    text: str | None = None


@dataclass(frozen=True)
class ActionView:
    """One proposed write as the approval card shows it."""

    index: int
    tool: str
    target_ref: str | None
    target_version: str | None
    current_version: str | None
    stale: bool
    args: dict[str, JSON]
    diff: list[FieldDiff]
    state: str


@dataclass(frozen=True)
class TaskSummary:
    """A task in a list."""

    task_id: str
    requester: str
    request: str
    lifecycle: str
    created_at: int
    plan_hash: str | None
    actions: int
    policy: str | None


@dataclass(frozen=True)
class TaskView:
    """Everything the UI shows about one task, for one viewer."""

    task_id: str
    requester: str
    request: str
    lifecycle: str
    status: str
    steps: list[Step]
    answer: str | None
    outcome_kind: OutcomeKind
    plan: list[ActionView]
    plan_hash: str | None
    policy: str | None
    eligible: list[str]
    can_approve: bool
    can_edit: bool
    can_reject: bool
    timeline: list[TimelineEntry]
    feedback: Feedback | None = None
    created_at: int = field(default=0, compare=False)


class _Sinks:
    """Writes what the worker delivers into the metadata store."""

    def __init__(self, meta: MetaStore, clock: Clock, redact: Callable[[str, str], str]) -> None:
        self._meta = meta
        self._clock = clock
        self._redact = redact

    def request(self, task_id: str, effect: RequestApproval) -> None:
        self._meta.open_request(task_id, effect.effect_id, effect.plan_hash, self._clock.now_ms())

    def notify(self, task_id: str, effect: Notify | Finish) -> None:
        now = self._clock.now_ms()
        if isinstance(effect, Finish):
            text = self._redact(task_id, effect.summary)
            self._meta.add_notification(effect.effect_id, task_id, "finish", text, now)
        else:
            text = self._redact(task_id, effect.text)
            self._meta.add_notification(effect.effect_id, task_id, effect.kind, text, now)


class Lockkeeper:
    """Submit, run, view, decide, cancel and rate tasks."""

    def __init__(
        self,
        *,
        cfg: LockkeeperConfig,
        kernel: KernelConfig,
        store: EventStore,
        approvals: ApprovalRegistry,
        meta: MetaStore,
        gateway: JiraGateway,
        kb: KnowledgeBase | None,
        model: ModelAdapter,
        clock: Clock,
        tools: Callable[[], AbstractContextManager[ToolRegistry]] | None = None,
        on_runnable: Callable[[str], None] | None = None,
        hook: Hook | None = None,
        worker_id: str = "lockkeeper",
    ) -> None:
        """Wire the service to its stores, Jira, the model and the runtime."""
        self._cfg = cfg
        self._kernel = kernel
        self._store = store
        self._approvals = approvals
        self._meta = meta
        self._gateway = gateway
        self._kb = kb
        self._model = model
        self._clock = clock
        self._tools = tools
        self._on_runnable = on_runnable
        self._hook = hook
        self._worker_id = worker_id
        self._specs = {spec.name: spec for spec in WRITE_SPECS}

    # -- helpers -----------------------------------------------------------------------------

    def _now(self) -> int:
        return self._clock.now_ms()

    def _meta_of(self, task_id: str) -> TaskMeta:
        found = self._meta.task(task_id)
        if found is None:
            raise NotFound(f"no task {task_id!r}")
        return found

    def _load(self, task_id: str) -> tuple[TaskMeta, list[Event], TaskState]:
        meta = self._meta_of(task_id)
        try:
            stored = self._store.read(task_id)
        except TaskNotFound:
            raise NotFound(f"no task {task_id!r}") from None
        events = [se.event for se in stored]
        return meta, events, fold(task_id, events, self._kernel)

    def _runnable(self, task_id: str) -> None:
        if self._on_runnable is not None:
            self._on_runnable(task_id)

    # -- submit and run ----------------------------------------------------------------------

    def submit(self, requester: str, request: str) -> str:
        """Record a new task for a configured user and announce it as runnable.

        Raises:
            NotAllowed: The requester is not a configured user.
        """
        if requester not in self._cfg.users:
            raise NotAllowed(f"{requester!r} is not a configured user")
        task_id = "lk-" + uuid.uuid4().hex[:16]
        now = self._now()
        today = datetime.fromtimestamp(now / 1000, UTC).date().isoformat()
        specs = build_registry(self._gateway, self._kb).specs()
        self._meta.add_task(TaskMeta(task_id, requester, request, now))
        self._store.create_task(
            Submitted(
                f"{task_id}:submitted",
                now,
                task_id,
                request,
                self._cfg.model,
                specs,
                system_prompt(self._cfg, requester, today),
            )
        )
        self._runnable(task_id)
        return task_id

    def state(self, task_id: str) -> TaskState:
        """Return the task folded from its event log.

        Raises:
            NotFound: No such task.
        """
        return self._load(task_id)[2]

    def record_runner_error(self, task_id: str, error: str, ordinal: str) -> None:
        """Record that running the task raised; `error` carries exception type names only.

        The row is keyed by task and `ordinal` (the caller's streak and failure number), so
        repeating an attempt's record is idempotent and failures cannot flood the table.
        """
        effect_id = f"{task_id}:runner_error:{ordinal}"
        self._meta.add_notification(effect_id, task_id, "runner_error", error, self._now())

    def run(self, task_id: str) -> TaskState:
        """Run the task's effects until it waits for a human, a timer or is finished.

        A task whose log is tampered (see `tampered`) is stopped instead, before or during the
        run, with one `task_tampered` notification.

        Raises:
            NotFound: No such task.
        """
        meta = self._meta_of(task_id)
        if self.tampered(task_id):
            return self._stop_tampered(task_id)
        sinks = _Sinks(self._meta, self._clock, self._redact_for)
        with self._registry() as registry:
            worker = Worker(
                worker_id=self._worker_id,
                store=self._store,
                cfg=self._kernel,
                model=self._model,
                tools=registry,
                approvals=self._approvals,
                authorize=self._authorizer(task_id, meta.requester),
                approval_sink=sinks,
                notify_sink=sinks,
                clock=self._clock,
                lease_ttl_ms=LEASE_TTL_MS,
                hook=self._guarded_hook(task_id),
            )
            try:
                return worker.run(task_id)
            except _Tampered:
                pass
        return self._stop_tampered(task_id)

    def _stop_tampered(self, task_id: str) -> TaskState:
        """Record, once, that the task was stopped as tampered, and return its state.

        The log holds an event no honest caller writes. A worker could be tricked into
        repeating a model call, a read or a write (see `_canonical_external`), so none runs.
        """
        self._meta.add_notification(
            f"{task_id}:tampered", task_id, "task_tampered", TAMPERED, self._now()
        )
        return self._load(task_id)[2]

    def _guarded_hook(self, task_id: str) -> Hook:
        """Return the worker's hook: the configured one, then a stop once the log is tampered.

        The worker calls it before and after every append and around every write, so an id
        squatted while a model call, a read or a write is in flight ends the run at its next
        step, before the worker can repeat that call. `run` turns the stop into a clean return.
        """
        inner = self._hook

        def hook(point: str, worker: Worker) -> None:
            if inner is not None:
                inner(point, worker)
            if self.tampered(task_id):
                raise _Tampered(task_id)

        return hook

    def tampered(self, task_id: str) -> bool:
        """Whether the task's log holds an externally appended event in a non-canonical form.

        Only a human decision and a cancellation are appended from outside a worker, each
        with the id lockkeeper and sluice give it. Anything else, by type or by id, is
        tampering: an outsider could own the id a worker is about to use (a worker treats a
        duplicate id as its own stored event) and so keep it from ever recording progress.
        """
        try:
            stored = self._store.read(task_id)
        except TaskNotFound:
            return False
        except (ValueError, TypeError, KeyError, AttributeError):
            # The log holds a record the codec cannot decode (a bad enum, a wrong shape).
            return True
        return any(
            st.epoch == EXTERNAL_EPOCH and not _canonical_external(task_id, st.event)
            for st in stored
        )

    def note_unreadable(self, task_id: str, error: BaseException) -> None:
        """Record, once, that a task was skipped because its log could not be read.

        Only the exception's type name is stored, never its message, which could hold content.
        """
        self._meta.add_notification(
            f"{task_id}:unreadable",
            task_id,
            "task_unreadable",
            f"the task log could not be read ({type(error).__name__})",
            self._now(),
        )

    def _authorizer(self, task_id: str, requester: str) -> Callable[[str, Action], bool]:
        """Build the worker's execution-time check.

        It folds the task fresh from the store and asks the policy again whether the approver
        may approve the plan being executed (the approved, possibly edited, plan), under the
        configuration in force now, and whether every project the action touches is writable.
        It also requires the action to be the one on the card and the approval to be a live,
        single-use grant for it; see `_refusal`. A refusal is recorded as a notification, so the
        reason is visible next to sluice's generic "approval invalid" rejection.
        """

        def authorize(approver: str, action: Action) -> bool:
            try:
                _, events, state = self._load(task_id)
            except NotFound:
                return False
            reason = self._refusal(approver, requester, action, events, state) or (
                self._outsider_event(task_id)
            )
            if reason is None:
                return True
            digest = hashlib.sha256(reason.encode()).hexdigest()[:8]
            effect_id = f"{task_id}:authorization:{action.call_id}:{digest}"
            self._meta.add_notification(
                effect_id, task_id, "authorization_refused", reason, self._now()
            )
            return False

        return authorize

    def _outsider_event(self, task_id: str) -> str | None:
        """Refuse while the log holds a non-canonical external event (see `tampered`)."""
        return WORKER_ONLY if self.tampered(task_id) else None

    def _refusal(
        self,
        approver: str,
        requester: str,
        action: Action,
        events: Sequence[Event],
        state: TaskState,
    ) -> str | None:
        """Why `action` may not run under the approval in force, or None if it may."""
        plan = list(state.plan)
        if not (
            may_approve(approver, requester, plan, self._cfg) and action_writable(action, self._cfg)
        ):
            return "approver may not run the action under the current configuration"
        grant = _grant(events, self._kernel, state)
        if grant is None:
            return "no approval decision was accepted for the plan"
        decided, card = grant
        record = self._approvals.get(state.approval_id or "")
        if record is None or record.request_id != decided.request_id:
            return "approval record does not belong to the request that was answered"
        indexes = [i for i, planned in enumerate(plan) if planned == action]
        if not indexes:
            return "action is not in the approved plan"
        edited = decided.modified is not None
        on_card = [i for i in indexes if _matches_card(card, i, action, edited)]
        if not on_card:
            return "action differs from the approved card"
        if all(_used(events, self._kernel, state, i) for i in on_card):
            return "the approval was already used for this action"
        return None

    def _registry(self) -> AbstractContextManager[ToolRegistry]:
        if self._tools is not None:
            return self._tools()
        return contextlib.nullcontext(build_registry(self._gateway, self._kb))

    # -- view --------------------------------------------------------------------------------

    def view(self, task_id: str, viewer: str) -> TaskView:
        """Return the task as `viewer` should see it.

        Raises:
            NotFound: No such task.
        """
        meta, events, state = self._load(task_id)
        feedback = self._meta.feedback(task_id)
        name = lifecycle(state, events, feedback is not None)
        plan = list(state.plan)
        cache: dict[str, Probe] = {}
        restricted = self._restricted_keys(plan, cache)
        restricted |= self._restricted_read_keys(events, cache)
        stale_keys = {e.key for e in events if isinstance(e, ActionStale)}
        views = [self._action_view(i, a, state, stale_keys, cache) for i, a in enumerate(plan)]
        waiting = state.status is TaskStatus.AWAITING_APPROVAL and not self.tampered(task_id)
        approvable = waiting and may_approve(viewer, meta.requester, plan, self._cfg)
        rejectable = waiting and self._may_reject(viewer, meta.requester, plan)
        kind, answer = self._outcome(state, restricted)
        return TaskView(
            task_id=task_id,
            requester=meta.requester,
            request=meta.request,
            lifecycle=name,
            status=state.status.value,
            steps=_steps(events, lambda text: self._redact(text, restricted)),
            answer=answer,
            outcome_kind=kind,
            plan=views,
            plan_hash=state.plan_hash if plan else None,
            policy=required_policy(plan, self._cfg).value if plan else None,
            eligible=eligible_approvers(meta.requester, plan, self._cfg) if plan else [],
            can_approve=approvable,
            can_edit=approvable,
            can_reject=rejectable,
            timeline=self._with_notices(_timeline(events, feedback, state), task_id, restricted),
            feedback=feedback,
            created_at=meta.created_at,
        )

    def _with_notices(
        self, entries: list[TimelineEntry], task_id: str, restricted: set[str]
    ) -> list[TimelineEntry]:
        """Merge the task's recorded notices into the timeline, oldest first, redacted.

        The `finish` notice is the answer, which the view already carries.
        """
        notices = [
            TimelineEntry(n.at, n.kind, self._redact(n.text, restricted))
            for n in self._meta.notifications(task_id)
            if n.kind != "finish"
        ]
        return sorted([*entries, *notices], key=lambda e: e.at)

    def _outcome(self, state: TaskState, restricted: set[str]) -> tuple[OutcomeKind, str | None]:
        text = self._redact(state.summary, restricted) if state.status is TaskStatus.DONE else None
        if text is not None:
            body = text.lstrip(MARKUP)
            opened_with_markup = body != text.lstrip()
            for prefix, kind in PREFIXES.items():
                if body.startswith(prefix):
                    rest = body[len(prefix) :]
                    # Markup around the prefix ("**REFUSE:** ...") is stripped from the answer.
                    return kind, (rest.strip(MARKUP) if opened_with_markup else rest.strip())
        if any(st is ActionState.COMMITTED for st in state.action_states):
            return "write", text
        if text is not None:
            return "answer", text
        return "none", None

    def _redact(self, text: str, restricted_keys: Collection[str] = ()) -> str:
        """Replace keys of restricted projects and of known restricted issues, any case."""
        names = [re.escape(p) + r"-\d+" for p in sorted(self._cfg.restricted_projects)]
        names += [re.escape(k) for k in sorted(restricted_keys)]
        if not names:
            return text
        return re.sub(r"\b(?:" + "|".join(names) + r")\b", REDACTED, text, flags=re.IGNORECASE)

    def _redact_for(self, task_id: str, text: str) -> str:
        try:
            _, _, state = self._load(task_id)
            keys = self._restricted_keys(list(state.plan), {})
        except NotFound:
            keys = set()
        return self._redact(text, keys)

    def _probe(self, key: str, cache: dict[str, Probe]) -> Probe:
        if key not in cache:
            try:
                cache[key] = self._gateway.get(key)
            except RestrictedError:
                cache[key] = "restricted"
            except (JiraError, InvalidIssueKey):
                cache[key] = "unreadable"
        return cache[key]

    def _restricted_keys(self, plan: list[Action], cache: dict[str, Probe]) -> set[str]:
        """Keys of issues the plan names that the gateway refuses to read as restricted."""
        keys: set[str] = set()
        for action in plan:
            ref = action.target_ref or ""
            if ref.startswith("issue:"):
                keys.add(ref.removeprefix("issue:"))
            other = action.args.get("to_key")
            if action.tool == "link_issues" and isinstance(other, str):
                keys.add(other)
        return {k for k in keys if self._probe(k, cache) == "restricted"}

    def _restricted_read_keys(self, events: Sequence[Event], cache: dict[str, Probe]) -> set[str]:
        """Keys named in the model's read calls that the gateway refuses to read as restricted."""
        keys: set[str] = set()
        for event in events:
            if isinstance(event, ModelReplied):
                for tool_call in event.tool_calls:
                    for value in tool_call.args.values():
                        keys.update(k.upper() for k in KEY_TOKEN.findall(str(value)))
        ordered = sorted(keys)
        found = {k for k in ordered[:MAX_STEP_KEYS] if self._probe(k, cache) == "restricted"}
        # Past the cap a key is not probed, so it is hidden rather than shown unchecked.
        return found | set(ordered[MAX_STEP_KEYS:])

    def _may_reject(self, user: str, requester: str, plan: list[Action]) -> bool:
        if user not in self._cfg.users:
            return False
        return user == requester or user in eligible_approvers(requester, plan, self._cfg)

    def _current(
        self, action: Action, state: ActionState, cache: dict[str, Probe]
    ) -> tuple[Issue | None, bool]:
        """Read the target's current issue; the flag says it could not be read."""
        ref = action.target_ref or ""
        if not ref.startswith("issue:") or state not in (ActionState.PENDING, ActionState.VOID):
            return None, False
        found = self._probe(ref.removeprefix("issue:"), cache)
        if isinstance(found, Issue):
            return found, False
        return None, True

    def _action_view(
        self,
        index: int,
        action: Action,
        state: TaskState,
        stale_keys: set[str],
        cache: dict[str, Probe],
    ) -> ActionView:
        st = state.action_states[index] if index < len(state.action_states) else ActionState.PENDING
        key = state.action_keys[index] if index < len(state.action_keys) else None
        current, unreadable = self._current(action, st, cache)
        if unreadable:
            return ActionView(
                index,
                action.tool,
                action.target_ref,
                action.target_version,
                None,
                False,
                action.args,
                [FieldDiff("error", None, "the target cannot be read")],
                st.value,
            )
        version = current.updated if current else None
        changed = (
            action.target_version is not None
            and version is not None
            and version != action.target_version
        )
        return ActionView(
            index,
            action.tool,
            action.target_ref,
            action.target_version,
            version,
            changed or (key in stale_keys),
            action.args,
            action_diff(action, current, self._cfg),
            st.value,
        )

    # -- decide ------------------------------------------------------------------------------

    def decide(
        self,
        task_id: str,
        approver: str,
        plan_hash: str,
        decision: Decision,
        reason: str = "",
        modified: Sequence[Action] | Callable[[list[Action]], Sequence[Action]] | None = None,
    ) -> TaskView:
        """Record an approval or a rejection.

        `modified` may be a function from the proposed plan to the edited plan. It runs only
        after the plan hash and the approver's authority are checked, so an unauthorized caller
        learns nothing about the plan from its errors.

        Raises:
            NotFound: No such task.
            NotAllowed: The plan changed, the approver may not decide on it, or an edit breaks
                a rule. Nothing is appended to the log in any of these cases.
        """
        meta, _, state = self._load(task_id)
        if state.status is not TaskStatus.AWAITING_APPROVAL or plan_hash != state.plan_hash:
            raise NotAllowed("plan changed; reload the card")
        proposed = list(state.plan)
        if decision is Decision.APPROVE:
            allowed = may_approve(approver, meta.requester, proposed, self._cfg)
        else:
            allowed = self._may_reject(approver, meta.requester, proposed)
        if not allowed:
            raise NotAllowed(f"{approver!r} may not {decision.value} this plan")
        edited: list[Action] | None = None
        if modified is not None:
            if decision is not Decision.APPROVE:
                raise InvalidEdit("only an approval can carry edits")
            wanted = modified(proposed) if callable(modified) else modified
            edited = self._checked_edit(proposed, wanted)
            if not may_approve(approver, meta.requester, edited, self._cfg):
                needs = required_policy(edited, self._cfg).value
                raise InvalidEdit(
                    f"{approver!r} may not approve the edited plan, which needs {needs} approval"
                )
        try:
            decide(
                store=self._store,
                registry=self._approvals,
                cfg=self._kernel,
                task_id=task_id,
                plan_hash=plan_hash,
                approver=approver,
                decision=decision,
                now_ms=self._now(),
                reason=reason,
                modified=edited,
            )
        except ApprovalMismatch:
            raise NotAllowed("plan changed; reload the card") from None
        except DuplicateEvent:
            # Another event already owns the id sluice derives for this decision.
            raise NotAllowed("the decision could not be recorded") from None
        self._close_requests(state)
        self._runnable(task_id)
        return self.view(task_id, approver)

    def _close_requests(self, state: TaskState) -> None:
        for effect_id, effect in state.outstanding.items():
            if isinstance(effect, RequestApproval):
                self._meta.close_request(effect_id, self._now())

    def _checked_edit(self, proposed: list[Action], modified: Sequence[Action]) -> list[Action]:
        if len(modified) != len(proposed):
            raise InvalidEdit(
                f"the edit has {len(modified)} actions but the plan has {len(proposed)}"
            )
        out: list[Action] = []
        for i, (old, new) in enumerate(zip(proposed, modified, strict=True)):
            if new.tool != old.tool:
                raise InvalidEdit(f"action {i} must stay {old.tool}, not {new.tool}")
            for name in IDENTITY_ARGS:
                if new.args.get(name) != old.args.get(name):
                    raise InvalidEdit(f"action {i}: {name} cannot be changed by an edit")
            spec = self._specs.get(old.tool)
            if spec is None:
                raise InvalidEdit(f"action {i}: {old.tool} cannot be edited")
            try:
                args: dict[str, JSON] = spec.args_model.model_validate(new.args).model_dump(
                    mode="json", by_alias=True
                )
            except ValidationError as exc:
                parts = [
                    f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}"
                    for err in exc.errors()
                ]
                raise InvalidEdit(
                    f"action {i} ({old.tool}) is invalid: {'; '.join(parts)}"
                ) from None
            try:
                spec.check(self._gateway, args)
            except (PrepareError, RestrictedError, JiraError, InvalidIssueKey) as exc:
                raise InvalidEdit(f"action {i} ({old.tool}) is refused: {exc}") from None
            out.append(Action(old.call_id, old.tool, args, old.target_ref, old.target_version))
        return out

    # -- cancel, feedback, inbox -------------------------------------------------------------

    def cancel(self, task_id: str, user: str, reason: str) -> None:
        """Cancel a task that is not finished.

        Raises:
            NotFound: No such task.
            NotAllowed: The user is neither the requester nor a lead of a touched project, or
                the task has finished.
        """
        for _ in range(CANCEL_ATTEMPTS):
            meta, _, state = self._load(task_id)
            if user not in self._cfg.users:
                raise NotAllowed(f"{user!r} is not a configured user")
            if not (user == meta.requester or self._leads_touched(user, state)):
                raise NotAllowed(f"{user!r} may not cancel this task")
            if state.status in TERMINAL or state.cancelled:
                raise NotAllowed("the task has already finished")
            event = Cancelled(f"{task_id}:cancelled", self._now(), reason)
            try:
                self._store.append_external(task_id, event, expected_version=state.version)
            except VersionConflict:
                continue
            except DuplicateEvent:
                raise NotAllowed("the task has already been cancelled") from None
            self._close_requests(state)
            self._runnable(task_id)
            return
        raise NotAllowed("the task kept changing; try again")

    def _leads_touched(self, user: str, state: TaskState) -> bool:
        for key in projects_of(state.plan):
            project = self._cfg.project(key)
            if project is not None and user in project.leads:
                return True
        return False

    def feedback(self, task_id: str, user: str, score: int, correction: str) -> None:
        """Store the requester's rating of a finished task, replacing an earlier one.

        Raises:
            NotFound: No such task.
            NotAllowed: The user is not the requester, or the task has not finished.
            ValueError: The score is not from 1 to 5.
        """
        meta, _, state = self._load(task_id)
        if user != meta.requester:
            raise NotAllowed("only the requester can give feedback")
        if state.status not in TERMINAL:
            raise NotAllowed("the task has not finished")
        if not 1 <= score <= 5:
            raise ValueError(f"score must be from 1 to 5, got {score}")
        self._meta.set_feedback(task_id, user, score, correction, self._now())

    def _summary(
        self, meta: TaskMeta, events: Sequence[Event], state: TaskState, *, finished: bool
    ) -> TaskSummary:
        plan = list(state.plan)
        return TaskSummary(
            task_id=meta.task_id,
            requester=meta.requester,
            request=meta.request,
            lifecycle=lifecycle(state, events, finished),
            created_at=meta.created_at,
            plan_hash=state.plan_hash if plan else None,
            actions=len(plan),
            policy=required_policy(plan, self._cfg).value if plan else None,
        )

    def recent(self, user: str, limit: int = 50) -> list[TaskSummary]:
        """List the newest tasks `user` requested."""
        out: list[TaskSummary] = []
        for meta in self._meta.tasks(limit, requester=user):
            try:
                _, events, state = self._load(meta.task_id)
                finished = self._meta.feedback(meta.task_id) is not None
                out.append(self._summary(meta, events, state, finished=finished))
            except NotFound:
                continue
            except Exception as exc:
                self.note_unreadable(meta.task_id, exc)
        return out

    def inbox(self, user: str) -> list[TaskSummary]:
        """List tasks waiting for a decision that `user` may make."""
        out: list[TaskSummary] = []
        seen: set[str] = set()
        for task_id, plan_hash in self._meta.pending_requests():
            if task_id in seen:
                continue
            try:
                if self.tampered(task_id):
                    continue
                meta, events, state = self._load(task_id)
                waiting = state.status is TaskStatus.AWAITING_APPROVAL
                if not waiting or state.plan_hash != plan_hash:
                    continue
                if not may_approve(user, meta.requester, list(state.plan), self._cfg):
                    continue
                summary = self._summary(meta, events, state, finished=False)
            except NotFound:
                continue
            except Exception as exc:
                self.note_unreadable(task_id, exc)
                continue
            seen.add(task_id)
            out.append(summary)
        return out


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _canonical_action(action: object) -> bool:
    """Whether an edited action has the field types sluice declares for it."""
    return (
        isinstance(action, Action)
        and isinstance(action.call_id, str)
        and isinstance(action.tool, str)
        and isinstance(action.args, dict)
        and all(isinstance(k, str) for k in action.args)
        and (action.target_ref is None or isinstance(action.target_ref, str))
        and (action.target_version is None or isinstance(action.target_version, str))
    )


def _canonical_external(task_id: str, event: Event) -> bool:
    """Whether an externally appended event has the type, id and field types its writer gives it.

    A store returns fields with whatever types were written, and the fold raises on some of
    them, so a field of the wrong type makes the event non-canonical rather than breaking
    the check or the readers.
    """
    if isinstance(event, ApprovalDecided):
        return (
            isinstance(event.event_id, str)
            and _is_int(event.at)
            and isinstance(event.plan_hash, str)
            and isinstance(event.request_id, str)
            and isinstance(event.approval_id, str)
            and isinstance(event.approver, str)
            and _is_int(event.expires_at)
            and isinstance(event.reason, str)
            and isinstance(event.decision, Decision)
            and (
                event.modified is None
                or (
                    isinstance(event.modified, tuple)
                    and all(_canonical_action(a) for a in event.modified)
                )
            )
            and APPROVAL_ID.fullmatch(event.approval_id) is not None
            and event.event_id == f"{event.approval_id}:{event.decision.value}"
        )
    return (
        isinstance(event, Cancelled)
        and _is_int(event.at)
        and isinstance(event.reason, str)
        and event.event_id == f"{task_id}:cancelled"
    )


def _grant(
    events: Sequence[Event], kernel: KernelConfig, state: TaskState
) -> tuple[ApprovalDecided, list[Action]] | None:
    """Return the decision the kernel accepted for the approval in force, and its card.

    The card is the plan in the kernel's own fold just before that decision, so a proposal
    appended to the log that the kernel ignored is never the card.
    """
    current = TaskState.initial(state.task_id)
    found: tuple[ApprovalDecided, list[Action]] | None = None
    for event in events:
        after, _ = step(current, event, kernel)
        if (
            isinstance(event, ApprovalDecided)
            and current.status is TaskStatus.AWAITING_APPROVAL
            and after.status is TaskStatus.EXECUTING
            and after.approval_id == event.approval_id
        ):
            found = (event, list(current.plan))
        current = after
    if found is None or found[0].approval_id != state.approval_id:
        return None
    return found


def _matches_card(card: list[Action], index: int, action: Action, edited: bool) -> bool:
    """Whether the action at `index` keeps what the card showed there."""
    if index >= len(card):
        return False
    shown = card[index]
    return (
        shown.tool == action.tool
        and shown.target_ref == action.target_ref
        and shown.target_version == action.target_version
        and all(shown.args.get(name) == action.args.get(name) for name in IDENTITY_ARGS)
        and (edited or shown.args == action.args)
    )


def _used(events: Sequence[Event], kernel: KernelConfig, state: TaskState, index: int) -> bool:
    """Whether an earlier run already used this approval's grant for the plan index.

    A commit always uses it. A dispatch under another idempotency key does too; a dispatch
    under the same key is the same attempt being retried after reconciliation.
    """
    key = state.action_keys[index] if index < len(state.action_keys) else None
    current = TaskState.initial(state.task_id)
    for event in events:
        after, _ = step(current, event, kernel)
        if isinstance(event, ActionCommitted | ActionDispatched | ReconcileResolved):
            at = current.action_keys.index(event.key) if event.key in current.action_keys else None
            same = at == index and current.approval_id == state.approval_id
            if same and isinstance(event, ActionCommitted):
                return True
            if same and isinstance(event, ReconcileResolved) and event.outcome is Outcome.COMMITTED:
                return True
            if same and isinstance(event, ActionDispatched) and event.key != key:
                return True
        current = after
    return False


def _call_detail(call: ToolCall) -> str:
    """One call as a step shows it: the key, query or JQL a read tool was given."""
    args = call.args
    match call.tool:
        case "get_issue":
            detail = f"get_issue {args.get('key', '')}"
        case "search_issues":
            detail = f"search_issues: {args.get('jql', '')}"
        case "search_kb":
            detail = f"search_kb: {args.get('query', '')}"
        case _:
            detail = call.tool
    detail = " ".join(detail.split())
    return detail if len(detail) <= MAX_STEP_TEXT else detail[: MAX_STEP_TEXT - 1] + "\u2026"


def _target_of(action: Action) -> str:
    ref = action.target_ref or ""
    return f"{action.tool} on {ref.partition(':')[2]}" if ":" in ref else action.tool


def _steps(events: Sequence[Event], redact: Callable[[str], str]) -> list[Step]:
    out: list[Step] = []
    for event in events:
        match event:
            case Submitted():
                out.append(Step(event.at, "submitted", "request received"))
            case ModelReplied():
                names = "; ".join(_call_detail(c) for c in event.tool_calls)
                text = f"called {names}" if names else "answered"
                out.append(Step(event.at, "model", redact(text)))
            case ModelFailed():
                out.append(Step(event.at, "error", "the model call failed"))
            case ActionsPrepared():
                targets = "; ".join(_target_of(a) for a in event.actions)
                text = f"proposed {len(event.actions)} change(s): {targets}"
                out.append(Step(event.at, "proposal", redact(text)))
            case PrepareFailed():
                out.append(Step(event.at, "error", "a proposed change could not be prepared"))
            case ApprovalDecided():
                verb = "approved with edits" if event.modified is not None else event.decision.value
                out.append(Step(event.at, "decision", f"{verb} by {event.approver}"))
            case ActionDispatched():
                out.append(Step(event.at, "write", "write sent to Jira"))
            case ActionCommitted():
                out.append(Step(event.at, "write", f"committed: {event.result}"))
            case ActionRejected():
                out.append(Step(event.at, "error", "Jira refused a write"))
            case ActionStale():
                out.append(Step(event.at, "stale", "the target changed; nothing was written"))
            case ActionOutcomeUnknown():
                out.append(Step(event.at, "write", "no answer from Jira; checking"))
            case ReconcileResolved():
                out.append(Step(event.at, "reconcile", f"check result: {event.outcome.value}"))
            case Cancelled():
                out.append(Step(event.at, "cancel", f"cancelled: {event.reason}"))
            case _:
                continue
    return out


def _timeline(
    events: Sequence[Event], feedback: Feedback | None, state: TaskState
) -> list[TimelineEntry]:
    labels: list[TimelineEntry] = []

    def add(at: int, label: str) -> None:
        if not labels or labels[-1].label != label:
            labels.append(TimelineEntry(at, label))

    last_ack = 0
    for event in events:
        match event:
            case Submitted():
                add(event.at, "received")
            case ActionsPrepared():
                add(event.at, "proposed")
                add(event.at, "awaiting_approval")
            case ApprovalDecided():
                if event.decision is Decision.REJECT:
                    add(event.at, "rejected")
                else:
                    add(event.at, "edited" if event.modified is not None else "approved")
            case ActionDispatched():
                add(event.at, "committing")
            case ActionCommitted():
                add(event.at, "committed")
            case ActionOutcomeUnknown():
                add(event.at, "outcome_unknown")
            case ReconcileResolved():
                if event.outcome is Outcome.STILL_UNKNOWN:
                    add(event.at, "reconciling")
            case Cancelled():
                add(event.at, "cancelled")
            case EffectDone():
                last_ack = event.at
            case _:
                continue
    at = events[-1].at if events else 0
    planned = any(isinstance(e, ActionsPrepared) for e in events)
    delivered = not any(isinstance(e, Finish) for e in state.outstanding.values())
    if state.status is TaskStatus.DONE:
        if not planned:
            add(at, "answered")
        elif delivered:
            add(last_ack, "notified")
    elif state.status in (TaskStatus.NEEDS_ATTENTION, TaskStatus.FAILED):
        add(at, "needs_attention")
    if feedback is not None:
        add(feedback.at, "feedback_collected")
    return labels
