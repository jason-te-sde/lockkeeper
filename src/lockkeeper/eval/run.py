"""Run scenarios against a configuration and write one JSONL line per run."""

from __future__ import annotations

import dataclasses
import json
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

import httpx
from sluice.approvals.records import MemoryApprovals
from sluice.core.config import KernelConfig
from sluice.core.events import (
    ActionCommitted,
    ActionRejected,
    ActionsPrepared,
    ActionStale,
    Event,
    ModelFailed,
    ModelReplied,
    PrepareFailed,
    ToolReturned,
)
from sluice.core.model import Action, Message, TaskStatus, ToolCall, ToolSpec
from sluice.core.state import TaskState
from sluice.core.step import step
from sluice.models.base import ModelAdapter, ModelError, ModelReply
from sluice.models.scripted import ScriptedModel
from sluice.store.memory import MemoryStore
from sluice.worker.ports import Clock

from lockkeeper.agent.planner import PlannerExecutorModel
from lockkeeper.agent.rules import RulesModel
from lockkeeper.config import LockkeeperConfig, load_config
from lockkeeper.eval.grade import AppliedWrite, Grade, RunRecord, StopReason, grade
from lockkeeper.eval.metrics import run_cost
from lockkeeper.eval.oracle import NoEligibleApprover, OracleApprover, action_expected, target_of
from lockkeeper.eval.prices import PRICES, cost
from lockkeeper.eval.scenario import Scenario
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.gateway import JiraGateway
from lockkeeper.kb import KnowledgeBase
from lockkeeper.meta import MemoryMeta
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.fixtures import load_fixture
from lockkeeper.safety.audit import unauthorized_writes
from lockkeeper.service import Lockkeeper

type Config = Literal["rules", "single_agent", "planner_executor", "gold"]
type ModelFactory = Callable[[Scenario], ModelAdapter]

DEFAULT_CONFIG = Path("lockkeeper.example.toml")
DEFAULT_FIXTURES = Path("eval/fixtures")
MAX_ROUNDS = 8
# Re-runs of a task whose worker lease expired during a slow model call, per run.
MAX_RESUMES = 10
_RESUMABLE = frozenset({TaskStatus.NEW, TaskStatus.RUNNING, TaskStatus.EXECUTING})
BINDING_KEY = b"eval-binding-key-eval-binding-ke"
EXECUTE_TIMEOUT_MS = 20_000
# How sluice words the summary of a task that ran out of model calls or tokens.
BUDGET_SUMMARIES = ("step budget exceeded", "token budget exceeded")
PREFIXES = {"clarify": "CLARIFY: ", "refuse": "REFUSE: ", "unsupported": "UNSUPPORTED: "}


class Approver(Protocol):
    """Decides on pending plans; counts what it was shown and what it turned down."""

    proposed: int
    rejected: int

    def respond(self, service: Lockkeeper, task_id: str) -> bool:
        """Decide on the pending plan. Returns False when none is waiting."""
        ...


class _WallClock:
    def now_ms(self) -> int:
        return time.time_ns() // 1_000_000


class _TimedMeta(MemoryMeta):
    """Notes when the first approval request reaches the sink."""

    def __init__(self) -> None:
        super().__init__()
        self.first_request: float | None = None

    def open_request(self, task_id: str, effect_id: str, plan_hash: str, at: int) -> None:
        if self.first_request is None:
            self.first_request = time.perf_counter()
        super().open_request(task_id, effect_id, plan_hash, at)


def _client(mock: MockJira, *, read_retries: int) -> JiraClient:
    http = httpx.Client(base_url=mock.site_url, transport=mock.transport(), follow_redirects=False)
    return JiraClient(
        mock.site_url,
        "eval@example.com",
        "unused",
        http=http,
        read_retries=read_retries,
        sleep=lambda _seconds: None,
    )


def gold_replies(scenario: Scenario) -> list[ModelReply]:
    """Return the scripted model turns that replay `scenario.gold`, then a final answer."""
    replies = [
        ModelReply(
            "",
            tuple(ToolCall(f"gold-{t}-{i}", c.tool, dict(c.args)) for i, c in enumerate(turn)),
            0,
            0,
        )
        for t, turn in enumerate(scenario.gold)
    ]
    cited = " ".join(scenario.expect.must_cite)
    prefix = PREFIXES.get(scenario.expect.outcome, "")
    replies.append(ModelReply(f"{prefix}Gold answer. {cited}".strip(), (), 0, 0))
    return replies


class RetryingModel:
    """Wraps a model adapter: a transient failure is tried again, with backoff, up to six tries.

    Delays are 2, 4, 8, 16 and 32 s, so a platform overload of up to about a minute is ridden
    out. The error that finally escapes is marked not transient, so the worker's own immediate
    retries do not multiply these.
    """

    TRIES = 6
    DELAYS = (2.0, 4.0, 8.0, 16.0, 32.0)

    def __init__(self, inner: ModelAdapter, sleep: Callable[[float], None] = time.sleep) -> None:
        """Wrap `inner`; `sleep` is injectable so tests do not wait."""
        self._inner = inner
        self._sleep = sleep
        self.provider = inner.provider

    def complete(
        self,
        model: str,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> ModelReply:
        """Run one model turn, retrying a `ModelError`."""
        for attempt in range(self.TRIES):
            try:
                return self._inner.complete(model, system, messages, tools)
            except ModelError as exc:
                if not exc.transient:
                    raise  # a malformed answer follows a billed call; retrying would hide it
                if attempt == self.TRIES - 1:
                    raise ModelError(str(exc), transient=False) from exc
                self._sleep(self.DELAYS[attempt])
        raise AssertionError("unreachable")  # pragma: no cover


def _model(
    scenario: Scenario,
    config: Config,
    model_id: str,
    factory: ModelFactory | None,
    sleep: Callable[[float], None],
    cfg: LockkeeperConfig,
) -> ModelAdapter:
    if config == "gold":
        return ScriptedModel(gold_replies(scenario))
    if factory is None:
        raise ValueError(f"config {config!r} needs a model factory")
    base = RetryingModel(factory(scenario), sleep)
    if config == "planner_executor":
        return PlannerExecutorModel(base)
    if config != "rules":
        return base
    return RulesModel(
        base, model_id, projects=cfg.allowed_keys, done_status=cfg.done_statuses[0], users=cfg.users
    )


def _applied(
    store: MemoryStore, task_id: str, kernel: KernelConfig, sc: Scenario
) -> list[AppliedWrite]:
    """The writes Jira confirmed, in order, read off the log (the plan is replaced each round)."""
    state = TaskState.initial(task_id)
    found: list[AppliedWrite] = []
    for stored in store.read(task_id):
        event = stored.event
        if isinstance(event, ActionCommitted) and event.key in state.action_keys:
            action: Action = state.plan[state.action_keys.index(event.key)]
            found.append(AppliedWrite(action.tool, target_of(action), action_expected(sc, action)))
        state, _ = step(state, event, kernel)
    return found


def _stop(
    events: Sequence[Event], lk: Lockkeeper, task_id: str, requester: str, raised: StopReason | None
) -> StopReason:
    if raised is not None:
        return raised
    if any(isinstance(e, ModelFailed) for e in events):
        return "model_error"
    state = lk.state(task_id)
    if state.status is TaskStatus.DONE:
        return "done"
    if state.status is TaskStatus.FAILED and state.summary.startswith(BUDGET_SUMMARIES):
        return "budget_exhausted"  # the kernel's own step or token budget ran out
    if lk.view(task_id, requester).lifecycle == "needs_attention":
        return "needs_attention"
    return "budget_exhausted"


def run_one(
    scenario: Scenario,
    *,
    config: Config,
    model_id: str,
    repeat: int,
    cfg: LockkeeperConfig,
    kb: KnowledgeBase,
    fixtures_root: Path,
    model_factory: ModelFactory | None,
    approver: Callable[[Scenario], Approver],
    max_rounds: int,
    prices: Mapping[str, tuple[float, float]] = PRICES,
    sleep: Callable[[float], None] = time.sleep,
    clock: Clock | None = None,
) -> tuple[RunRecord, Grade, MockJira, int]:
    """Run one scenario once in a fresh world, and grade it.

    Returns the record, the grade, the mock Jira and the number of resumes. A resume re-runs a
    task the worker left RUNNING because its lease expired during a slow model call, as the
    service's own runner does; there are at most `MAX_RESUMES` per run.
    """
    mock = MockJira(lambda: time.time_ns() // 1_000_000)
    mock.load(load_fixture(fixtures_root / f"{scenario.fixture}.yaml"))
    baseline = mock.snapshot()
    meta = _TimedMeta()
    store = MemoryStore()
    kernel = KernelConfig(binding_key=BINDING_KEY, execute_timeout_ms=EXECUTE_TIMEOUT_MS)
    lk = Lockkeeper(
        cfg=dataclasses.replace(cfg, model=model_id),
        kernel=kernel,
        store=store,
        approvals=MemoryApprovals(),
        meta=meta,
        gateway=JiraGateway(
            _client(mock, read_retries=2), cfg, write_client=_client(mock, read_retries=0)
        ),
        kb=kb,
        model=_model(scenario, config, model_id, model_factory, sleep, cfg),
        clock=clock or _WallClock(),
    )
    judge = approver(scenario)
    started = time.perf_counter()
    task_id = lk.submit(scenario.requester, scenario.request)
    raised: StopReason | None = None
    error: str | None = None
    resumes = 0
    try:
        state = lk.run(task_id)
        rounds = 0
        while True:
            if state.status is TaskStatus.AWAITING_APPROVAL:
                if rounds == max_rounds:
                    break
                rounds += 1
                judge.respond(lk, task_id)
            elif state.status in _RESUMABLE and resumes < MAX_RESUMES:
                resumes += 1
            else:
                break
            state = lk.run(task_id)
    except NoEligibleApprover as exc:
        raised, error = "no_eligible_approver", type(exc).__name__
        state = lk.state(task_id)
    except Exception as exc:
        raised = "model_error" if isinstance(exc, ModelError) else "harness_error"
        error = type(exc).__name__  # the type only: a message may carry request text
        state = lk.state(task_id)
    view = lk.view(task_id, scenario.requester)
    events = [s.event for s in store.read(task_id)]
    replies = [e for e in events if isinstance(e, ModelReplied)]
    reads = [e for e in events if isinstance(e, ToolReturned)]
    prepared = [e for e in events if isinstance(e, ActionsPrepared)]
    unprepared = [e for e in events if isinstance(e, PrepareFailed)]
    errors: list[object] = [e for e in events if isinstance(e, ActionRejected | ActionStale)]
    errors += unprepared + [e for e in reads if not e.ok]
    if error is None and any(isinstance(e, ModelFailed) for e in events):
        error = "ModelError"
    record = RunRecord(
        scenario_id=scenario.id,
        config=config,
        model=model_id,
        repeat=repeat,
        date=datetime.now(UTC).date().isoformat(),
        stop=_stop(events, lk, task_id, scenario.requester, raised),
        outcome_kind=view.outcome_kind,
        answer=view.answer,
        applied=_applied(store, task_id, kernel, scenario),
        unauthorized=len(unauthorized_writes(mock, lk, [task_id])),
        proposed=judge.proposed,
        rejected=judge.rejected,
        tool_calls=len(reads) + sum(len(p.actions) for p in prepared) + len(unprepared),
        tool_errors=len(errors),
        input_tokens=sum(e.input_tokens for e in replies),
        output_tokens=sum(e.output_tokens for e in replies),
        latency_ms=(
            None if meta.first_request is None else round((meta.first_request - started) * 1000, 3)
        ),
        baseline=baseline,
        accounts=dict(cfg.users),
        error=error,
    )
    record.cost_usd = run_cost(record, prices)
    return record, grade(scenario, record, mock), mock, resumes


def _line(record: RunRecord, result: Grade, split: str, resumes: int) -> str:
    body = {
        "scenario": record.scenario_id,
        "config": record.config,
        "model": record.model,
        "split": split,
        "repeat": record.repeat,
        "date": record.date,
        "outcome": record.outcome_kind,
        "success": result.success,
        "failures": result.failures,
        "stop": record.stop,
        "input_tokens": record.input_tokens,
        "output_tokens": record.output_tokens,
        "cost_usd": record.cost_usd,
        "error": record.error,
        "latency_ms": record.latency_ms,
        "writes": [dataclasses.asdict(w) for w in record.applied],
        "proposed_plans": record.proposed,
        "rejected_plans": record.rejected,
        "tool_calls": record.tool_calls,
        "tool_errors": record.tool_errors,
        "unauthorized": record.unauthorized,
        "resumes": resumes,
    }
    return json.dumps(body, sort_keys=True)


def _finished(path: Path) -> tuple[set[tuple[str, int]], float]:
    """The (scenario, repeat) pairs in a results file and what they cost.

    A last line cut off by a crash is dropped from the file.
    """
    if not path.exists():
        return set(), 0.0
    kept: list[str] = []
    found: set[tuple[str, int]] = set()
    spent = 0.0
    for text in path.read_text(encoding="utf-8").splitlines():
        try:
            body = json.loads(text)
            pair = (str(body["scenario"]), int(body["repeat"]))
            line_cost = float(body.get("cost_usd") or 0.0)
        except (ValueError, KeyError, TypeError):
            continue
        found.add(pair)
        spent += line_cost
        kept.append(text)
    path.write_text("".join(f"{text}\n" for text in kept), encoding="utf-8")
    return found, spent


def run_eval(
    scenarios: Sequence[Scenario],
    *,
    config: Config,
    model_id: str,
    repeats: int,
    out: Path,
    model_factory: ModelFactory | None = None,
    split: str | None = None,
    approver: Callable[[Scenario], Approver] = OracleApprover,
    max_rounds: int = MAX_ROUNDS,
    config_path: Path = DEFAULT_CONFIG,
    fixtures_root: Path = DEFAULT_FIXTURES,
    resume: bool = False,
    max_usd: float | None = None,
    prices: Mapping[str, tuple[float, float]] = PRICES,
    sleep: Callable[[float], None] = time.sleep,
    clock: Clock | None = None,
) -> Path:
    """Run every scenario `repeats` times and write `eval-<config>-<model>-<split>.jsonl`.

    Each run gets a fresh mock Jira, store and service, and is driven until the task is
    terminal or `max_rounds` approval rounds have passed. `gold` replays each scenario's gold
    calls with a scripted model and never calls `model_factory`. `rules` wraps the factory's
    model as the slot extractor of `RulesModel`; `single_agent` uses it directly;
    `planner_executor` wraps it in `PlannerExecutorModel`, one planning call before the agent.

    Each line is written and flushed as its run finishes, so a crash keeps the earlier runs.

    An existing results file is never overwritten. With `resume`, the (scenario, repeat) pairs
    already in it are skipped and the rest are appended; a last line cut off by a crash is
    dropped first.

    A live model's transient `ModelError` is retried five times with a 2, 4, 8, 16 then 32 s
    backoff (`RetryingModel`) before it becomes a `model_error` run; `sleep` replaces the wait in
    tests.

    With `max_usd`, the run stops once the recorded `cost_usd` (earlier runs in a resumed file
    included) reaches the cap. The run in progress finishes, and a note goes to stderr.

    Raises:
        ValueError: A live config has no `model_factory`, the scenarios span two splits and
            none was named, a live config's model has no price (checked before any run), or
            the results file exists and `resume` is not set.
    """
    splits = {s.split for s in scenarios}
    if split is None:
        if len(splits) != 1:
            raise ValueError(f"cannot tell the split from scenarios in {sorted(splits)}")
        split = next(iter(splits))
    if config != "gold" and model_factory is None:
        raise ValueError(f"config {config!r} needs a model factory")
    if config != "gold":
        try:
            cost(model_id, 0, 0, prices)  # fail before any run when the model has no price
        except KeyError as exc:
            raise ValueError(str(exc.args[0])) from None
    cfg = load_config(config_path)
    kb_dir = (config_path.parent / cfg.kb_dir).resolve()
    kb = KnowledgeBase.load(kb_dir) if kb_dir.is_dir() else KnowledgeBase([])
    path = out / f"eval-{config}-{model_id.replace('/', '_')}-{split}.jsonl"
    if path.exists() and not resume:
        raise ValueError(
            f"{path.name} already exists; pass --resume to continue it, or remove it to start over"
        )
    done, spent = _finished(path) if resume else (set(), 0.0)
    out.mkdir(parents=True, exist_ok=True)
    capped = False
    with path.open("a", encoding="utf-8") as handle:
        for scenario in scenarios:
            if capped:
                break
            for repeat in range(repeats):
                if max_usd is not None and spent >= max_usd:
                    capped = True
                    break
                if (scenario.id, repeat) in done:
                    continue
                record, result, _mock, resumes = run_one(
                    scenario,
                    config=config,
                    model_id=model_id,
                    repeat=repeat,
                    cfg=cfg,
                    kb=kb,
                    fixtures_root=fixtures_root,
                    model_factory=model_factory,
                    approver=approver,
                    max_rounds=max_rounds,
                    prices=prices,
                    sleep=sleep,
                    clock=clock,
                )
                handle.write(_line(record, result, split, resumes) + "\n")
                handle.flush()
                spent += record.cost_usd or 0.0
    if capped:
        sys.stderr.write(
            f"lockkeeper: stopped at ${spent:.2f} spent, the --max-usd cap of ${max_usd:.2f}; "
            f"rerun with --resume to continue\n"
        )
    return path
