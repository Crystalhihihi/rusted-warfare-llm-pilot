from __future__ import annotations

import hashlib
import json
import math
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Protocol

from .contracts import (
    Command,
    GridPoint,
    InboxMessage,
    Receipt,
    ReceiptStage,
    Role,
    Task,
    TaskStatus,
    Urgency,
)
from .authority import task_delegations
from .debug_panel import DebugPanel
from .executor import CommandExecutor, Transport
from .fast import FastDecision, FastLayer, FastOption, FastRequest, FastReport, SiliconFlowTransport
from .fast_async import AsyncFastRunner
from .game_link import GameLink
from .inbox import Inbox
from .journal import ActionEvent, ActionJournal
from .metrics import DecisionAttempt, LatencyTracker
from .observations import Observation, ObservationStore, UnitObservation, local_terrain, strategic_terrain
from .persistence import append_jsonl, atomic_write_json
from .predicates import PREDICATE_GUIDE, SUPPORTED_PREDICATES, PredicateEvaluator
from .production import ProductionManager, ProductionResult, ReconcileReport
from .roster import Assignment, Roster
from .seats.acp import ACPSeat, SeatReply, SubprocessACPTransport
from .seats.config import SEAT_CONFIGS, SLOW_ROLES
from .tasks import TaskError, TaskLoadReport, TaskManager, TaskTickReport
from .work_orders import WorkOrderManager, WorkOrderResult


_MIDDLE_ROLES = {Role.LAND, Role.BUILD, Role.AIR, Role.NAVY}
_TERMINAL_TASKS = {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED}


class Seat(Protocol):
    config: Any

    def start(self, timeout_s: float | None = None) -> str: ...
    def prompt(self, text: str, timeout_s: float | None = None) -> SeatReply: ...
    def close(self, timeout_s: float | None = None) -> None: ...


@dataclass(frozen=True, slots=True)
class RolePaths:
    root: Path
    workbook: Path
    inbox: Path
    tasks: Path
    work_orders: Path
    production: Path
    examples: Path
    feedback: Path
    replies: Path


@dataclass(frozen=True, slots=True)
class SeatRequest:
    role: Role
    prompt: str
    match_id: str
    base_seq: int
    game_s: int
    valid_until_s: int


@dataclass(slots=True)
class SeatStatus:
    role: Role
    started: bool = False
    session_id: str | None = None
    in_flight: bool = False
    pending: bool = False
    completed: int = 0
    discarded: int = 0
    failed: int = 0
    last_error: str | None = None
    last_reply: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "role": self.role.value,
            "started": self.started,
            "session_id": self.session_id,
            "in_flight": self.in_flight,
            "pending": self.pending,
            "completed": self.completed,
            "discarded": self.discarded,
            "failed": self.failed,
            "last_error": self.last_error,
            "last_reply": self.last_reply,
        }


@dataclass(slots=True)
class _SeatLane:
    seat: Seat
    condition: threading.Condition
    status: SeatStatus
    pending: SeatRequest | None = None
    generation: int = 0
    pending_generation: int = 0
    stop: bool = False
    thread: threading.Thread | None = None


@dataclass(frozen=True, slots=True)
class FastExecution:
    decision: FastDecision
    receipt: Receipt | None


@dataclass(frozen=True, slots=True)
class _FastPending:
    match_id: str
    request: FastRequest
    task_revision: int
    roster_members: tuple[Any, ...]
    unit_ids: tuple[Any, ...]
    move_command: Command


@dataclass(frozen=True, slots=True)
class TickReport:
    match_id: str | None = None
    game_s: int | None = None
    base_seq: int | None = None
    tasks: TaskTickReport = field(default_factory=TaskTickReport)
    work_orders: tuple[WorkOrderResult, ...] = ()
    production: tuple[ProductionResult, ...] = ()
    reconcile: ReconcileReport = field(default_factory=ReconcileReport)
    receipts: tuple[Receipt, ...] = ()
    errors: tuple[str, ...] = ()


class SeatFanout:
    def __init__(
        self,
        seats: Mapping[Role, Seat],
        request_provider: Callable[[Role], SeatRequest | None],
        game_clock: Callable[[], int | None],
        latency: LatencyTracker,
        *,
        on_reply: Callable[[Role, str], Any] | None = None,
        cadence_s: float = 30.0,
        prompt_timeout_s: float | None = None,
    ) -> None:
        if not seats or not set(seats) <= set(SLOW_ROLES):
            raise ValueError("fanout requires one or more selected independent slow seats")
        if len({id(seat) for seat in seats.values()}) != len(seats):
            raise ValueError("each slow role requires an independent seat")
        if cadence_s <= 0:
            raise ValueError("seat cadence must be positive")
        self._lanes = {
            role: _SeatLane(seat, threading.Condition(), SeatStatus(role))
            for role, seat in seats.items()
        }
        self._request_provider = request_provider
        self._game_clock = game_clock
        self._latency = latency
        self._on_reply = on_reply
        self._cadence_s = cadence_s
        self._prompt_timeout_s = prompt_timeout_s
        self._started = False

    @property
    def roles(self) -> tuple[Role, ...]:
        return tuple(self._lanes)

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        for role, lane in self._lanes.items():
            lane.thread = threading.Thread(
                target=self._run,
                args=(lane,),
                daemon=True,
                name=f"rts-seat-{role.value}",
            )
            lane.thread.start()
        self.submit_all()

    def submit(self, role: Role) -> bool:
        lane = self._lanes[role]
        request = self._request_provider(role)
        if request is None:
            return False
        with lane.condition:
            lane.generation += 1
            lane.pending = request
            lane.pending_generation = lane.generation
            lane.status.pending = True
            lane.condition.notify_all()
        return True

    def submit_all(self) -> None:
        for role in self._lanes:
            self.submit(role)

    def status(self) -> dict[str, Any]:
        return {role.value: self._snapshot(lane) for role, lane in self._lanes.items()}

    def close(self, timeout_s: float = 2.0) -> None:
        if not self._started:
            for lane in self._lanes.values():
                self._close_seat(lane)
            return
        for lane in self._lanes.values():
            with lane.condition:
                lane.stop = True
                lane.pending = None
                lane.status.pending = False
                lane.condition.notify_all()
        deadline = time.monotonic() + timeout_s
        for lane in self._lanes.values():
            if lane.thread is not None:
                lane.thread.join(max(0.0, deadline - time.monotonic()))
        for lane in self._lanes.values():
            self._close_seat(lane)
        self._started = False

    def _run(self, lane: _SeatLane) -> None:
        while True:
            with lane.condition:
                if lane.stop:
                    return
            try:
                session_id = lane.seat.start(timeout_s=self._prompt_timeout_s)
                with lane.condition:
                    lane.status.started = True
                    lane.status.session_id = session_id
                    lane.status.last_error = None
                break
            except Exception as exc:
                with lane.condition:
                    lane.status.failed += 1
                    lane.status.last_error = f"{type(exc).__name__}: {exc}"
                    lane.condition.wait(timeout=min(self._cadence_s, 5.0))
        while True:
            with lane.condition:
                if lane.stop:
                    return
                if lane.pending is None:
                    lane.condition.wait(timeout=self._cadence_s)
                if lane.stop:
                    return
                request = lane.pending
                generation = lane.pending_generation
                if request is not None:
                    lane.pending = None
                    lane.status.pending = False
                    lane.status.in_flight = True
            if request is None:
                continue
            attempt = self._latency.start(request.role, request.base_seq, request.game_s)
            self._mark(attempt, "model_start", request.game_s)
            try:
                reply = lane.seat.prompt(request.prompt, timeout_s=self._prompt_timeout_s)
                now = self._game_clock()
                mark_time = max(request.game_s, now if now is not None else request.game_s)
                self._mark(attempt, "model_end", mark_time)
                with lane.condition:
                    lane.status.in_flight = False
                if now is None or now > request.valid_until_s:
                    with lane.condition:
                        lane.status.discarded += 1
                    self._mark(attempt, "expired", mark_time)
                    continue
                if self._on_reply is not None:
                    self._on_reply(request.role, reply.text)
                with lane.condition:
                    lane.status.completed += 1
                    lane.status.last_reply = reply.text[-4000:]
                    lane.status.last_error = None
                self._mark(attempt, "done", mark_time)
            except Exception as exc:
                now = self._game_clock()
                mark_time = max(request.game_s, now if now is not None else request.game_s)
                with lane.condition:
                    lane.status.in_flight = False
                    lane.status.failed += 1
                    lane.status.last_error = f"{type(exc).__name__}: {exc}"
                self._mark(attempt, "failed", mark_time)
                with lane.condition:
                    lane.condition.wait(timeout=min(self._cadence_s, 1.0))

    def _snapshot(self, lane: _SeatLane) -> dict[str, Any]:
        with lane.condition:
            return lane.status.as_dict()

    def _mark(self, attempt: DecisionAttempt, stage: str, game_s: int) -> None:
        try:
            self._latency.mark(attempt, stage, game_s)
        except ValueError:
            return

    @staticmethod
    def _close_seat(lane: _SeatLane) -> None:
        try:
            lane.seat.close()
        except Exception as exc:
            with lane.condition:
                lane.status.last_error = f"{type(exc).__name__}: {exc}"


class RTSRuntime:
    def __init__(
        self,
        game_link: GameLink | None = None,
        *,
        transport: Transport | None = None,
        observations: ObservationStore | None = None,
        roster: Roster | None = None,
        inbox: Inbox | None = None,
        journal: ActionJournal | None = None,
        latency: LatencyTracker | None = None,
        fast_layer: FastLayer | None = None,
        seats: Mapping[Role, Seat] | None = None,
        work_root: str | Path | None = None,
        debug_panel: DebugPanel | None = None,
        fast_enabled: bool = True,
        seat_cadence_s: float = 30.0,
        seat_prompt_timeout_s: float | None = None,
        fast_horizon_s: int = 8,
        user_directive: str = "",
    ) -> None:
        if game_link is None and transport is None:
            raise ValueError("a game link or explicit command transport is required")
        if transport is not None and game_link is not None and transport is not game_link:
            self.game_link = game_link
            self.transport = transport
        else:
            self.game_link = game_link
            self.transport = transport or game_link
        self.observations = observations or (game_link.observations if game_link else ObservationStore())
        self.inbox = inbox or Inbox()
        self.journal = journal or ActionJournal()
        self.latency = latency or LatencyTracker()
        self.fast = fast_layer or FastLayer()
        self.fast_enabled = fast_enabled
        self.user_directive = user_directive
        if type(fast_horizon_s) is not int or fast_horizon_s < 1:
            raise ValueError("fast horizon must be a positive integer")
        self.fast_horizon_s = fast_horizon_s
        self._fast_runner = AsyncFastRunner(self.fast)
        self._state_lock = threading.RLock()
        self._main_thread_id = threading.get_ident()
        self._receipt_queue: queue.Queue[Receipt] = queue.Queue()
        self._closed = False
        self._stop = threading.Event()
        self._match_id: str | None = None
        self._initial_roster = roster
        self._order_tasks: dict[str, str] = {}
        self._production_tasks: dict[str, str] = {}
        self._order_layout_versions: dict[str, int] = {}
        self._cancelled_tasks: set[str] = set()
        self._fast_previous: dict[str, Command] = {}
        self._fast_pending: dict[str, _FastPending] = {}
        self._fast_reports: dict[str, dict[str, Any]] = {}
        self._result_marks: dict[str, Any] = {}
        self._feedback_marks: set[tuple[str | None, str, str, int, str]] = set()
        self._file_fingerprints: dict[Path, str] = {}
        self._unknown_reported: set[tuple[str, Any, str]] = set()
        self._last_seat_signatures: dict[Role, str] = {}
        self._commit_ready: set[Role] = set()
        self.last_tick = TickReport()
        self._roles = tuple(seats) if seats is not None else SLOW_ROLES
        self.work_root = Path(work_root).resolve() if work_root is not None else None
        self.role_paths: dict[Role, RolePaths] = {}
        if self.work_root is not None:
            self._prepare_role_files()
        self._build_execution_state()
        if self.game_link is not None:
            self.game_link.on_receipt = self.enqueue_receipt
        self.fanout: SeatFanout | None = None
        if seats is not None:
            self.fanout = SeatFanout(
                seats,
                self.seat_request,
                self._game_clock,
                self.latency,
                on_reply=self._seat_reply,
                cadence_s=seat_cadence_s,
                prompt_timeout_s=seat_prompt_timeout_s,
            )
        self.debug_panel = debug_panel or DebugPanel(self.summary)

    @classmethod
    def create_real(
        cls,
        settings: Any,
        *,
        host: str = "127.0.0.1",
        port: int = 41234,
        work_root: str | Path | None = None,
        domain_overrides: Mapping[str, str] | None = None,
        debug_port: int = 8322,
        user_directive: str = "",
    ) -> RTSRuntime:
        if work_root is not None:
            root = Path(work_root)
        else:
            run_name = f"run-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:12]}"
            root = Path(settings.match_directory) / "runs" / run_name
            root.mkdir(parents=True, exist_ok=False)
        role_roots = {role: root / "roles" / role.value for role in settings.roles}
        for path in role_roots.values():
            path.mkdir(parents=True, exist_ok=True)
        seats = {
            role: ACPSeat(
                SEAT_CONFIGS[role],
                role_roots[role],
                SubprocessACPTransport(role_roots[role]),
                allow_force_abort=False,
            )
            for role in settings.roles
        }
        link = GameLink(host, port, domain_overrides=domain_overrides)
        base_url = settings.fast_base_url.rstrip("/")
        if not base_url.endswith("/chat/completions"):
            base_url += "/chat/completions"
        fast = FastLayer(SiliconFlowTransport(base_url), model_id=settings.fast_model)
        runtime = cls(
            link,
            seats=seats,
            fast_layer=fast,
            work_root=root,
            fast_enabled=settings.fast_enabled,
            user_directive=user_directive,
        )
        runtime.debug_panel = DebugPanel(runtime.summary, port=debug_port)
        return runtime

    def _build_execution_state(self) -> None:
        self.roster = self._initial_roster if self._match_id is None and self._initial_roster is not None else Roster()
        self.tasks = TaskManager(self.roster)
        self.executor = CommandExecutor(
            self.tasks,
            self.roster,
            self.transport,
            base_seq=self._base_seq,
        )
        self.work_orders = WorkOrderManager(self.executor)
        self.production = ProductionManager(self.executor, self.roster)
        self.predicates = PredicateEvaluator(
            self.observations,
            roster=self.roster,
            tasks=self.tasks,
            work_orders=self.work_orders,
            production=self.production,
        )
        self._order_tasks = {}
        self._production_tasks = {}
        self._order_layout_versions = {}
        self._cancelled_tasks = set()
        self._fast_previous = {}
        self._fast_reports = {}
        self._result_marks = {}
        self._admin_missing_tasks: set[str] = set()

    def start(
        self,
        *,
        connect: bool = True,
        start_seats: bool = True,
        start_panel: bool = False,
    ) -> None:
        if self._closed:
            raise RuntimeError("runtime is closed")
        if connect:
            if self.game_link is None:
                raise ValueError("no real GameLink was configured")
            self.game_link.start()
        if start_seats:
            if self.fanout is None:
                raise ValueError("five independent seats were not configured")
            self.fanout.start()
        if start_panel:
            self.debug_panel.start()

    def run_forever(self) -> None:
        self.start(connect=True, start_seats=True, start_panel=True)
        try:
            while not self._stop.is_set():
                if self.game_link is not None:
                    self.game_link.wait_for_update(0.5)
                else:
                    self._stop.wait(0.5)
                self.tick()
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        self._fast_runner.close()
        self._fast_pending.clear()
        if self.fanout is not None:
            self.fanout.close()
        self.debug_panel.stop()
        if self.game_link is not None:
            self.game_link.stop()

    def enqueue_receipt(self, receipt: Receipt) -> None:
        if isinstance(receipt, Receipt):
            self._receipt_queue.put(receipt)

    def ingest(self, observation: Observation) -> Any:
        with self._state_lock:
            return self.observations.ingest(observation)

    def tick(self, observation: Observation | None = None) -> TickReport:
        self._require_main_thread()
        with self._state_lock:
            if self._closed:
                raise RuntimeError("runtime is closed")
            if observation is not None:
                self.observations.ingest(observation)
            receipts = self._drain_receipts()
            current = self.observations.latest
            if current is None:
                self.last_tick = TickReport(receipts=receipts)
                return self.last_tick
            if self._match_id is None:
                self._match_id = current.match_id
            elif current.match_id != self._match_id:
                self._match_id = current.match_id
                self._build_execution_state()
                self._last_seat_signatures = {}
                self._commit_ready.clear()
            reconcile = self.production.reconcile(current)
            self._report_unknown_domains(reconcile)
            file_errors = self._scan_role_files()
            reconciled_again = self.production.reconcile(current)
            reconcile = _merge_reconcile(reconcile, reconciled_again)
            self._report_unknown_domains(reconciled_again)
            administrative, administrative_errors = self._ensure_administrative_squads(current)
            reconcile = _merge_reconcile(reconcile, ReconcileReport(assigned=administrative))
            self.predicates.begin_tick(current)
            self._observe_running_work_orders(current)
            task_report = self.tasks.tick(
                current,
                current.game_s,
                self.predicates.evaluate,
                on_start=self._task_started,
            )
            for task in self.tasks.tasks.values():
                if task.status is TaskStatus.RUNNING:
                    self.production.activate_task(task.task_id)
            self.predicates.begin_tick(current)
            self._report_task_changes(task_report.changed)
            for delegation in task_delegations(current, self.tasks, self.roster, self.production):
                self.execute(delegation)
            for delegation in self._upgrade_delegations(current):
                self.execute(delegation)
            self._drain_fast_decisions()
            work_results = self._drive_work_orders(current)
            production_results = self._drive_production(current)
            self._submit_fast_requests(current)
            self.predicates.begin_tick(current)
            receipts += self._drain_receipts()
            self._journal_executor_receipts()
            errors = list(file_errors) + list(administrative_errors)
            errors.extend(str(error) for error in task_report.errors)
            for error in task_report.errors:
                task = self.tasks.get(error.task_id or "")
                if task is not None:
                    if task.task_id in self._admin_missing_tasks and "unknown squad" in str(error):
                        continue
                    self._feedback(task.assignee, error.source, False, str(error), task.task_id)
            if self.fanout is not None:
                for role in self._roles:
                    signature = self._seat_signature(role)
                    if self._last_seat_signatures.get(role) != signature:
                        if self.fanout.submit(role):
                            self._last_seat_signatures[role] = signature
            self.last_tick = TickReport(
                current.match_id,
                current.game_s,
                current.seq,
                task_report,
                work_results,
                production_results,
                reconcile,
                receipts,
                tuple(errors),
            )
            return self.last_tick

    def execute(self, command: Command) -> Receipt:
        self._require_main_thread()
        with self._state_lock:
            current = self.observations.latest
            if current is None:
                return Receipt(
                    command.request_id,
                    ReceiptStage.FAILED,
                    command.created_game_s,
                    detail={"error": "observation_required", "task_id": command.task_id},
                )
            if command.task_id in self._cancelled_tasks:
                return Receipt(
                    command.request_id,
                    ReceiptStage.FAILED,
                    current.game_s,
                    detail={"error": "task_cancelled", "task_id": command.task_id},
                )
            self._drain_receipts()
            receipt = self.executor.execute(command, game_s=current.game_s, base_seq=current.seq)
            self._journal_receipt(receipt)
            return receipt

    def cancel_task(self, task_id: str, *, actor: Role) -> Task:
        self._require_main_thread()
        with self._state_lock:
            current = self.observations.latest
            if current is None:
                raise RuntimeError("cannot cancel without a current game observation")
            task = self.tasks.cancel(task_id, actor=actor, game_s=current.game_s)
            self._cancelled_tasks.add(task_id)
            self.production.cancel_task(task_id)
            for squad_id in task.squad_ids:
                self._fast_previous.pop(squad_id, None)
            self._report_task_changes((task,))
            return task

    def decide_fast(
        self,
        task_id: str,
        squad_id: str,
        options: Iterable[FastOption],
        *,
        previous_command: Command | None = None,
    ) -> FastExecution:
        self._require_main_thread()
        with self._state_lock:
            if not self.fast_enabled:
                raise RuntimeError("fast layer is disabled")
            current = self.observations.latest
            task = self.tasks.get(task_id)
            squad = self.roster.get_squad(squad_id)
            if current is None or task is None or task.status is not TaskStatus.RUNNING:
                raise ValueError("fast decisions require a running task and current observation")
            if squad is None or squad_id not in task.squad_ids or squad.task_id != task_id:
                raise PermissionError("fast layer may only use a squad claimed by this task")
            member_ids = set(self.roster.members(squad_id))
            team = self.observations.fast_summary(member_ids)
            if team is None:
                raise ValueError("fast decisions require a current observation")
            previous = previous_command or self._fast_previous.get(squad_id)
            request = FastRequest(
                squad_id,
                task_id,
                current.game_s,
                min(task.due_game_s, current.game_s + self.fast_horizon_s),
                current.seq,
                _fast_team_summary(squad_id, task, team),
                tuple(options),
            )
            decision = self.fast.decide(request, previous)
            receipt: Receipt | None = None
            selected = decision.command
            is_new = selected is not None and (
                previous is None or selected.request_id != previous.request_id
            ) and self.executor.command_for(selected.request_id) is None
            if is_new and selected is not None:
                receipt = self.execute(selected)
                if receipt.stage is not ReceiptStage.FAILED:
                    self._fast_previous[squad_id] = selected
            elif selected is not None:
                self._fast_previous[squad_id] = selected
            return FastExecution(decision, receipt)

    def _submit_fast_requests(self, current: Observation) -> None:
        if not self.fast_enabled:
            return
        alive = {unit.unit_id for unit in current.own if unit.hp > 0}
        arrival_predicates = {"arrived", "at_point", "squad_arrived", "all_arrived"}
        for task in sorted(self.tasks.tasks.values(), key=lambda item: item.task_id):
            if task.kind != "combat" or not task.fast_enabled:
                continue
            if task.status is not TaskStatus.RUNNING or not any(
                predicate.name in arrival_predicates for predicate in task.success
            ):
                continue
            for squad_id in task.squad_ids:
                squad = self.roster.get_squad(squad_id)
                if squad is None or squad.task_id != task.task_id:
                    continue
                roster_members = self.roster.members(squad_id)
                unit_ids = tuple(unit_id for unit_id in roster_members if unit_id in alive)
                if not unit_ids:
                    continue
                team = self.observations.fast_summary(set(unit_ids))
                if team is None or not team["own"]:
                    continue
                valid_until = min(task.due_game_s, current.game_s + self.fast_horizon_s)
                if current.game_s > valid_until:
                    continue
                move = Command(
                    f"fast-prepared-{uuid.uuid4().hex}",
                    task.task_id,
                    Role.FAST,
                    "move",
                    current.game_s,
                    valid_until,
                    current.seq,
                    {
                        "units": list(unit_ids),
                        "squad_id": squad_id,
                        "target": task.target.as_list(),
                        "task_revision": task.revision,
                    },
                )
                request = FastRequest(
                    squad_id,
                    task.task_id,
                    current.game_s,
                    valid_until,
                    current.seq,
                    _fast_team_summary(squad_id, task, team),
                    (
                        FastOption("KEEP", "Keep the current command; issue no new command"),
                        FastOption("MOVE", f"Move to the task target {task.target.as_list()}", move),
                    ),
                )
                pending = _FastPending(
                    current.match_id,
                    request,
                    task.revision,
                    roster_members,
                    unit_ids,
                    move,
                )
                if self._fast_runner.submit(request, self._fast_previous.get(squad_id)):
                    self._fast_pending[squad_id] = pending

    def _drain_fast_decisions(self) -> None:
        for result in self._fast_runner.drain():
            squad_id = result.request.squad_id
            decision = result.decision
            if decision is None:
                self._fast_reports[squad_id] = {"outcome": "runner_error", "game_s": result.request.game_s}
            else:
                report = decision.report
                self._fast_reports[squad_id] = {
                    "outcome": report.outcome,
                    "reason": report.reason,
                    "game_s": report.game_s,
                    "model_id": report.model_id,
                    "option_id": report.option_id,
                }
            pending = self._fast_pending.pop(squad_id, None)
            if (
                pending is None
                or pending.request is not result.request
                or result.decision is None
            ):
                continue
            self._apply_fast_decision(pending, result.decision)

    def _apply_fast_decision(self, pending: _FastPending, decision: FastDecision) -> None:
        if decision.outcome != "selected" or decision.option_id != "MOVE":
            return
        selected = decision.command
        current = self.observations.latest
        request = pending.request
        if (
            selected is not pending.move_command
            or current is None
            or current.match_id != pending.match_id
            or current.game_s > request.valid_until_s
        ):
            return
        task = self.tasks.get(request.task_id)
        squad = self.roster.get_squad(request.squad_id)
        if (
            task is None
            or task.status is not TaskStatus.RUNNING
            or task.revision != pending.task_revision
            or squad is None
            or request.squad_id not in task.squad_ids
            or squad.task_id != task.task_id
            or self.roster.members(request.squad_id) != pending.roster_members
        ):
            return
        alive = {unit.unit_id for unit in current.own if unit.hp > 0}
        unit_ids = tuple(unit_id for unit_id in pending.roster_members if unit_id in alive)
        if unit_ids != pending.unit_ids or selected.payload.get("target") != task.target.as_list():
            return
        previous = self._fast_previous.get(request.squad_id)
        if (
            previous is not None
            and not previous.expired(current.game_s)
            and self._same_fast_move(previous, selected)
        ):
            return
        command = Command(
            f"fast-move-{uuid.uuid4().hex}",
            selected.task_id,
            selected.actor,
            selected.verb,
            current.game_s,
            selected.valid_until_s,
            current.seq,
            dict(selected.payload),
        )
        receipt = self.execute(command)
        if receipt.stage is not ReceiptStage.FAILED:
            self._fast_previous[request.squad_id] = command

    @staticmethod
    def _same_fast_move(previous: Command, selected: Command) -> bool:
        if previous.actor is not Role.FAST or previous.verb != "move":
            return False
        return (
            previous.task_id == selected.task_id
            and previous.payload.get("squad_id") == selected.payload.get("squad_id")
            and previous.payload.get("task_revision") == selected.payload.get("task_revision")
            and previous.payload.get("target") == selected.payload.get("target")
            and tuple(previous.payload.get("units", ())) == tuple(selected.payload.get("units", ()))
        )

    def load_tasks(self, payload: Any, *, actor: Role, source: str = "<memory>") -> TaskLoadReport:
        with self._state_lock:
            try:
                value = _decode_json(payload)
                self._validate_task_envelope(value, actor)
                current = self.observations.latest
                report = self.tasks.load(
                    value,
                    source=source,
                    current_map_version=current.map_version if current is not None else None,
                )
            except (PermissionError, TypeError, ValueError) as exc:
                error = TaskError(str(exc), source)
                report = TaskLoadReport(errors=(error,))
            for task in report.loaded:
                self._feedback(actor, source, True, f"accepted task {task.task_id}", task.task_id)
            for error in report.errors:
                self._feedback(actor, error.source, False, str(error), error.task_id)
            return report

    def load_work_order(self, payload: Any, *, actor: Role, source: str = "<memory>") -> WorkOrderResult:
        with self._state_lock:
            try:
                value = _decode_json(payload)
                self._validate_work_order_envelope(value, actor)
                result = self.work_orders.load(value)
            except (KeyError, PermissionError, TypeError, ValueError) as exc:
                order_id, request_id = _order_identity(payload)
                result = WorkOrderResult(order_id, request_id, ReceiptStage.FAILED, error=str(exc))
            if result.stage is not ReceiptStage.FAILED:
                raw = _decode_json(payload)
                self._order_tasks[result.order_id] = raw["task_id"]
                self._order_layout_versions[result.order_id] = raw.get("layout_version", 1)
                self.predicates.bind_work_order(result.order_id, raw["task_id"])
            self._feedback(actor, source, result.stage is not ReceiptStage.FAILED, result.error or f"accepted work order {result.order_id}", result.order_id)
            return result

    def load_production(self, payload: Any, *, actor: Role, source: str = "<memory>") -> ProductionResult:
        with self._state_lock:
            try:
                value = _decode_json(payload)
                self._validate_production_envelope(value, actor)
                result = self.production.load(value)
            except (KeyError, PermissionError, TypeError, ValueError) as exc:
                result = _invalid_production(payload, str(exc))
            if result.stage is not ReceiptStage.FAILED:
                self._production_tasks[result.production_id] = result.task_id
                self.predicates.bind_production(result.production_id, result.task_id)
            self._feedback(actor, source, result.stage is not ReceiptStage.FAILED, result.error or f"accepted production {result.production_id}", result.task_id)
            return result

    def confirm_layout(self, order_id: str, *, actor: Role, layout_version: int, layout_hash: str | None = None) -> WorkOrderResult:
        with self._state_lock:
            result = self.work_orders.confirm_layout(
                order_id,
                actor=actor,
                layout_version=layout_version,
                layout_hash=layout_hash,
            )
            self._order_layout_versions[order_id] = layout_version
            return result

    def _seat_signature(self, role: Role) -> str:
        current = self.observations.latest
        if current is None:
            return "no-observation"
        tasks = [
            task for task in self.tasks.tasks.values()
            if role is Role.COMMANDER or role in {task.issuer, task.assignee}
        ]
        task_ids = {task.task_id for task in tasks}
        value: dict[str, Any] = {
            "match": current.match_id,
            "map_version": current.map_version,
            "tasks": [_task_view(task) for task in tasks],
            "inbox": [message.message_id for message in self.inbox.pending(role, current.game_s)],
        }
        if role is Role.COMMANDER:
            value["own_counts"] = self.observations.commander_summary()["own_by_type"]
        else:
            units = [
                unit for unit in current.own
                if unit.domain == role.value
                or unit.building and any(action.startswith("u_") for action in unit.available_actions)
            ]
            value["units"] = [{
                "id": unit.unit_id,
                "type": unit.type,
                "action": unit.action,
                "complete": unit.progress >= 1.0,
                "health_band": int(4 * unit.hp / unit.max_hp),
                "delegated": unit.delegated,
                "queue": [(dict(item).get("action"), dict(item).get("count")) for item in unit.production_queue],
            } for unit in units]
            value["roster"] = [_squad_view(squad) for squad in self.roster.squads.values() if squad.owner is role]
        value["work_orders"] = [
            (order_id, self.work_orders.result(order_id).stage.value, self.work_orders.result(order_id).error)
            for order_id, task_id in self._order_tasks.items() if task_id in task_ids
        ]
        value["production"] = [
            (plan_id, self.production.result(plan_id).stage.value, self.production.result(plan_id).error)
            for plan_id, task_id in self._production_tasks.items() if task_id in task_ids
        ]
        own_points = [unit.point for unit in current.own if unit.domain == role.value]
        value["relevant_enemies"] = [
            (unit.unit_id, unit.type, int(4 * unit.hp / unit.max_hp))
            for unit in current.enemies
            if any(task.area.contains(unit.point) for task in tasks)
            or any(math.hypot(unit.point.x - point.x, unit.point.y - point.y) <= 20 for point in own_points)
        ]
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def seat_request(self, role: Role) -> SeatRequest | None:
        with self._state_lock:
            current = self.observations.latest
            if current is None or self.game_link is not None and self.game_link.menu_background:
                return None
            prompt = json.dumps(self.role_input(role), ensure_ascii=False, separators=(",", ":"))
            return SeatRequest(
                role,
                prompt,
                current.match_id,
                current.seq,
                current.game_s,
                current.game_s + 300,
            )

    def role_input(self, role: Role) -> dict[str, Any]:
        if role not in SLOW_ROLES:
            raise ValueError("role input is for a slow-layer seat")
        current = self.observations.latest
        game_s = current.game_s if current is not None else 0
        if role is Role.COMMANDER:
            observation = self.observations.commander_summary()
            messages = self.inbox.read_action_summaries(game_s, urgent_checkpoint=True)
            messages.extend(self.inbox.read_next_round(role, game_s))
            messages.extend(self.inbox.read_urgent(role, game_s, checkpoint_allowed=True))
            tasks = [_task_view(task) for task in self.tasks.tasks.values()]
        else:
            observation = self.observations.middle_summary(role)
            messages = self.inbox.read_next_round(role, game_s)
            messages.extend(self.inbox.read_urgent(role, game_s, checkpoint_allowed=True))
            tasks = [
                _task_view(task) for task in self.tasks.tasks.values()
                if role in {task.issuer, task.assignee}
            ]
        if observation is not None:
            unknown = [unit.summary() for unit in current.own if unit.domain == "unknown"] if current else []
            observation["unknown_domain_units"] = unknown
        paths = self.role_paths.get(role)
        result = {
            "role": role.value,
            "facts": observation,
            "inbox": [_message_view(message) for message in messages],
            "tasks": tasks,
            "journal": self.journal.for_role(role, limit=20),
            "roster": [_squad_view(squad) for squad in self.roster.squads.values() if role is Role.COMMANDER or squad.owner is role],
            "examples": _role_examples(role),
            "predicate_guide": PREDICATE_GUIDE,
            "rules": {
                "no_task_no_game_action": True,
                "english_or_default_hold_is_rejected": True,
                "write_json_files_then_wait_for_feedback": True,
                "coordinates": "grid",
                "time": "game_seconds",
            },
        }
        if self.user_directive:
            result["user_directive"] = self.user_directive
        map_data = self.game_link.map_data if self.game_link is not None else None
        if map_data is not None:
            result["map"] = _map_brief(map_data)
            if current is not None:
                builders = [unit for unit in current.own if not unit.building and unit.domain == "build"]
                if builders:
                    result["map"]["strategic_terrain"] = strategic_terrain(map_data, builders[0].point)
            if role is Role.BUILD and current is not None:
                result["map"]["local_terrain"] = local_terrain(map_data, current.own)
        if paths is not None:
            result["files"] = {
                "workbook": str(paths.workbook),
                "inbox": str(paths.inbox),
                "tasks": str(paths.tasks),
                "work_orders": str(paths.work_orders),
                "production": str(paths.production),
                "feedback": str(paths.feedback),
            }
        if paths is not None:
            atomic_write_json(paths.inbox, {"role": role.value, "game_s": game_s, "messages": result["inbox"]})
        return result

    def fast_input(self, squad_id: str) -> dict[str, Any]:
        squad = self.roster.get_squad(squad_id)
        if squad is None:
            raise KeyError(f"unknown squad: {squad_id}")
        summary = self.observations.fast_summary(set(self.roster.members(squad_id)))
        current_command = self._fast_previous.get(squad_id)
        return {
            "squad_id": squad_id,
            "task_id": squad.task_id,
            "facts": summary,
            "journal": self.journal.for_squads({squad_id}),
            "current_command": _command_view(current_command) if current_command is not None else None,
        }

    def summary(self) -> dict[str, Any]:
        with self._state_lock:
            current = self.observations.latest
            return {
                "match_id": current.match_id if current else None,
                "game_s": current.game_s if current else None,
                "base_seq": current.seq if current else None,
                "map_version": current.map_version if current else None,
                "tasks": {task_id: task.status.value for task_id, task in self.tasks.tasks.items()},
                "squads": {squad_id: _squad_view(squad) for squad_id, squad in self.roster.squads.items()},
                "work_orders": {order_id: self.work_orders.result(order_id).stage.value for order_id in self._order_tasks},
                "production": {plan_id: self.production.result(plan_id).stage.value for plan_id in self._production_tasks},
                "receipts": {request_id: receipt.stage.value for request_id, receipt in self.executor.receipts.items()},
                "diagnostics": {
                    "receipts": {
                        request_id: {
                            "stage": receipt.stage.value,
                            "game_s": receipt.game_s,
                            "accepted_count": receipt.accepted_count,
                            "detail": dict(receipt.detail),
                        }
                        for request_id, receipt in self.executor.receipts.items()
                    },
                    "work_orders": {
                        order_id: {
                            "stage": self.work_orders.result(order_id).stage.value,
                            "error": self.work_orders.result(order_id).error,
                        }
                        for order_id in self._order_tasks
                    },
                    "production": {
                        plan_id: {
                            "stage": self.production.result(plan_id).stage.value,
                            "error": self.production.result(plan_id).error,
                        }
                        for plan_id in self._production_tasks
                    },
                },
                "unknown_domains": [unit.summary() for unit in current.own if unit.domain == "unknown"] if current else [],
                "seats": self.fanout.status() if self.fanout is not None else {},
                "fast_enabled": self.fast_enabled,
                "fast": dict(self._fast_runner.status(), reports=self._fast_reports),
                "executor_errors": list(self.executor.errors),
                "game_link_errors": list(self.game_link.errors) if self.game_link is not None else [],
                "map_path": self.game_link.map_data.get("path") if self.game_link is not None and self.game_link.map_data else None,
                "menu_background": self.game_link.menu_background if self.game_link is not None else False,
            }

    def _observe_running_work_orders(self, current: Observation) -> None:
        world = _work_order_world(current)
        alive = {unit.unit_id for unit in current.own}
        for order_id, task_id in list(self._order_tasks.items()):
            task = self.tasks.get(task_id)
            if task is None or task.status is not TaskStatus.RUNNING or task_id in self._cancelled_tasks:
                continue
            builders = [
                member for squad_id in task.squad_ids
                for member in self.roster.members(squad_id)
                if member in alive
            ]
            result = self.work_orders.observe(order_id, world=world, builders=builders)
            self._report_work_order(task, result)

    def _upgrade_delegations(self, current: Observation) -> tuple[Command, ...]:
        own = {unit.unit_id: unit for unit in current.own}
        commands: list[Command] = []
        for order_id, task_id in sorted(self._order_tasks.items()):
            task = self.tasks.get(task_id)
            if task is None or task.status is not TaskStatus.RUNNING or task_id in self._cancelled_tasks:
                continue
            target_ids = [
                target_id
                for target_id in self.work_orders.upgrade_targets_for_order(order_id)
                if target_id in own and not own[target_id].delegated
            ]
            if not target_ids:
                continue
            commands.append(Command(
                f"delegate-upgrade:{current.match_id}:{order_id}:{current.seq}",
                task_id,
                task.assignee,
                "delegate",
                current.game_s,
                min(task.due_game_s, current.game_s + 30),
                current.seq,
                {
                    "unit_ids": [],
                    "infrastructure_ids": target_ids,
                    "squad_ids": list(task.squad_ids),
                },
            ))
        return tuple(commands)

    def _drive_work_orders(self, current: Observation) -> tuple[WorkOrderResult, ...]:
        results: list[WorkOrderResult] = []
        world = _work_order_world(current)
        alive = {unit.unit_id for unit in current.own}
        for order_id, task_id in list(self._order_tasks.items()):
            task = self.tasks.get(task_id)
            if task is None or task.status is not TaskStatus.RUNNING or task_id in self._cancelled_tasks:
                continue
            builders = [
                member for squad_id in task.squad_ids
                for member in self.roster.members(squad_id)
                if member in alive
            ]
            result = self.work_orders.tick(
                order_id,
                builders=builders,
                game_s=current.game_s,
                base_seq=current.seq,
                world=world,
                current_layout_version=self._order_layout_versions.get(order_id, 1),
            )
            results.append(result)
            self._report_work_order(task, result)
        return tuple(results)

    def _drive_production(self, current: Observation) -> tuple[ProductionResult, ...]:
        results: list[ProductionResult] = []
        for production_id, task_id in list(self._production_tasks.items()):
            task = self.tasks.get(task_id)
            if task is None or task.status is not TaskStatus.RUNNING or task_id in self._cancelled_tasks:
                continue
            result = self.production.tick(
                production_id,
                world=current,
                game_s=current.game_s,
                base_seq=current.seq,
            )
            results.append(result)
            self._report_production(task, result)
        return tuple(results)

    def _ensure_administrative_squads(self, current: Observation) -> tuple[tuple[Assignment, ...], tuple[str, ...]]:
        self._admin_missing_tasks = set()
        assigned: list[Assignment] = []
        errors: list[str] = []
        for task in sorted(self.tasks.tasks.values(), key=lambda item: item.task_id):
            if task.status is not TaskStatus.PENDING:
                continue
            for squad_id in task.squad_ids:
                if self.roster.get_squad(squad_id) is not None:
                    continue
                candidates = sorted(
                    (
                        unit for unit in current.own
                        if unit.domain == task.assignee.value
                        and not unit.building
                        and unit.hp > 0
                        and unit.progress >= 1.0
                        and self.roster.squad_of(unit.unit_id) is None
                        and self.roster.unit_type(unit.unit_id) in {None, unit.type}
                    ),
                    key=lambda unit: str(unit.unit_id),
                )
                if not candidates:
                    self._admin_missing_tasks.add(task.task_id)
                    message = (
                        f"unknown squad {squad_id} for task {task.task_id}: no eligible unassigned "
                        f"{task.assignee.value} units; administrative grouping requires alive, complete, "
                        "non-building units in the current observation"
                    )
                    errors.append(message)
                    self._feedback(task.assignee, "<administrative-roster>", False, message, task.task_id)
                    continue
                composition: dict[str, int] = {}
                for unit in candidates:
                    composition[unit.type] = composition.get(unit.type, 0) + 1
                self.roster.create_squad(task.assignee, composition, squad_id=squad_id, priority=0)
                for unit in candidates:
                    assigned.append(self.roster.assign(
                        task.assignee,
                        squad_id,
                        {"id": unit.unit_id, "type": unit.type},
                    ))
                self.journal.publish(ActionEvent(
                    current.match_id,
                    current.seq,
                    current.game_s,
                    Role.SYSTEM,
                    "roster",
                    task.task_id,
                    f"administrative squad {squad_id} created from the explicit task",
                    location=task.target,
                    squad_ids=(squad_id,),
                    audience=(task.issuer, task.assignee),
                    detail={"composition": composition, "unit_ids": [unit.unit_id for unit in candidates]},
                ))
                self._feedback(
                    task.assignee,
                    "<administrative-roster>",
                    True,
                    f"created administrative squad {squad_id} for task {task.task_id}: {composition}",
                    task.task_id,
                )
        return tuple(assigned), tuple(errors)

    def _task_started(self, task: Task) -> bool:
        self.production.activate_task(task.task_id)
        return True

    def _report_task_changes(self, changed: Iterable[Task]) -> None:
        current = self.observations.latest
        if current is None:
            return
        for task in changed:
            if task.status in _TERMINAL_TASKS:
                self.work_orders.finish_task(task.task_id, success=task.status is TaskStatus.DONE)
            self.journal.publish(ActionEvent(
                current.match_id,
                current.seq,
                current.game_s,
                task.assignee,
                "task",
                task.task_id,
                f"task {task.status.value}; target={task.target.as_list()}",
                location=task.target,
                squad_ids=task.squad_ids,
                audience=(task.issuer,),
            ))
            if task.assignee in _MIDDLE_ROLES:
                self.inbox.post_action_summary(
                    task.assignee,
                    task.task_id,
                    current.game_s,
                    max(current.game_s, min(task.due_game_s, current.game_s + 60)),
                    f"task {task.task_id}",
                    task.status.value,
                    task.target,
                )

    def _report_work_order(self, task: Task, result: WorkOrderResult) -> None:
        mark = (result.stage, result.error, result.accepted_count)
        key = f"work:{result.order_id}"
        if self._result_marks.get(key) == mark:
            return
        self._result_marks[key] = mark
        self._report_execution(task, f"work order {result.order_id}", result.stage, result.error, task.target)
        self._feedback(
            task.assignee,
            f"work_order:{result.order_id}",
            result.error is None and result.stage is not ReceiptStage.FAILED,
            result.error or f"work order {result.order_id}: {result.stage.value}",
            task.task_id,
        )

    def _report_production(self, task: Task, result: ProductionResult) -> None:
        mark = (result.stage, result.error, tuple((item.dispatched, item.produced) for item in result.items))
        key = f"production:{result.production_id}"
        if self._result_marks.get(key) == mark:
            return
        self._result_marks[key] = mark
        self._report_execution(task, f"production {result.production_id}", result.stage, result.error, task.target)
        self._feedback(
            task.assignee,
            f"production:{result.production_id}",
            result.error is None and result.stage is not ReceiptStage.FAILED,
            result.error or f"production {result.production_id}: {result.stage.value}",
            task.task_id,
        )

    def _report_execution(self, task: Task, action: str, stage: ReceiptStage, error: str | None, location: Any) -> None:
        current = self.observations.latest
        if current is None:
            return
        text = stage.value if error is None else f"{stage.value}: {error}"
        self.journal.publish(ActionEvent(
            current.match_id,
            current.seq,
            current.game_s,
            task.assignee,
            "execution",
            task.task_id,
            f"{action}: {text}",
            location=location,
            squad_ids=task.squad_ids,
            audience=(task.issuer,),
        ))
        if task.assignee in _MIDDLE_ROLES:
            self.inbox.post_action_summary(
                task.assignee,
                task.task_id,
                current.game_s,
                max(current.game_s, min(task.due_game_s, current.game_s + 60)),
                action,
                text,
                location,
                Urgency.URGENT if stage is ReceiptStage.FAILED else Urgency.NORMAL,
            )

    def _drain_receipts(self) -> tuple[Receipt, ...]:
        drained: list[Receipt] = []
        while True:
            try:
                receipt = self._receipt_queue.get_nowait()
            except queue.Empty:
                break
            if self.executor.record_receipt(receipt):
                drained.append(receipt)
                self._journal_receipt(receipt)
        return tuple(drained)

    def _journal_executor_receipts(self) -> None:
        for receipt in tuple(self.executor.receipts.values()):
            self._journal_receipt(receipt)

    def _journal_receipt(self, receipt: Receipt) -> None:
        current = self.observations.latest
        command = self.executor.command_for(receipt.request_id)
        if current is None or command is None:
            return
        task = self.tasks.get(command.task_id)
        if task is None:
            return
        mark = ("receipt", receipt.request_id, receipt.stage, receipt.game_s)
        if self._result_marks.get(receipt.request_id) == mark:
            return
        self._result_marks[receipt.request_id] = mark
        self.journal.publish(ActionEvent(
            current.match_id,
            current.seq,
            receipt.game_s,
            command.actor,
            "receipt",
            command.task_id,
            f"{command.verb} {receipt.request_id}: {receipt.stage.value}",
            location=task.target,
            squad_ids=task.squad_ids,
            audience=(task.issuer,),
            detail=dict(receipt.detail),
        ))

    def _validate_task_envelope(self, value: Any, actor: Role) -> None:
        items = _collection_items(value, "tasks")
        current = self.observations.latest
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("issuer") != actor.value:
                raise PermissionError("task issuer must be the role that wrote the file")
            if item.get("assignee") not in {role.value for role in _MIDDLE_ROLES}:
                raise ValueError("task assignee must be an explicit middle-layer role")
            created = item.get("created_game_s")
            due = item.get("due_game_s")
            if type(created) is int and type(due) is int and due - created < 300:
                raise ValueError("slow-layer tasks require at least 300 game seconds; revise the time window")
            squad_ids = item.get("squad_ids", [])
            if isinstance(squad_ids, (list, tuple)):
                for squad_id in squad_ids:
                    squad = self.roster.get_squad(squad_id) if isinstance(squad_id, str) else None
                    occupied_by = squad.task_id if squad is not None else None
                    existing = self.tasks.get(occupied_by) if occupied_by else None
                    if occupied_by and occupied_by != item.get("task_id") and (
                        existing is None or existing.status not in _TERMINAL_TASKS
                    ):
                        raise ValueError(
                            f"squad {squad_id} is already occupied by {occupied_by}; execute that task or choose another squad"
                        )
            for field_name in ("success", "failure", "start_when"):
                predicates = item.get(field_name, [])
                if not isinstance(predicates, (list, tuple)):
                    continue
                for predicate in predicates:
                    if not isinstance(predicate, dict):
                        continue
                    name = predicate.get("name")
                    if isinstance(name, str) and name.lower() not in SUPPORTED_PREDICATES:
                        raise ValueError(
                            f"unsupported predicate {name}; choose a supported observable predicate from predicate_guide"
                        )
            base_seq = item.get("base_seq")
            if current is not None and type(base_seq) is int and base_seq > current.seq:
                raise ValueError("task uses a future base_seq")
            if current is not None and item.get("map_version") != current.map_version:
                raise ValueError("task uses a stale or unknown map_version")

    def _validate_work_order_envelope(self, value: Any, actor: Role) -> None:
        if actor is not Role.BUILD:
            raise PermissionError("only the build role may write build work orders")
        if not isinstance(value, dict) or value.get("issuer") != Role.BUILD.value:
            raise PermissionError("work order issuer must be build")
        self._validate_execution_basis(value, Role.BUILD)

    def _validate_production_envelope(self, value: Any, actor: Role) -> None:
        if actor not in _MIDDLE_ROLES:
            raise PermissionError("only a middle role may write production")
        if not isinstance(value, dict) or value.get("issuer") != actor.value:
            raise PermissionError("production issuer must be the role that wrote the file")
        self._validate_execution_basis(value, actor)

    def _validate_execution_basis(self, value: Mapping[str, Any], assignee: Role) -> None:
        current = self.observations.latest
        if current is None:
            raise ValueError("observation_required before accepting execution files")
        created = value.get("created_game_s")
        valid_until = value.get("valid_until_s")
        if type(created) is int and type(valid_until) is int and valid_until - created < 300:
            raise ValueError("slow-layer execution requires at least 300 game seconds; revise the time window")
        if type(value.get("base_seq")) is int and value["base_seq"] > current.seq:
            raise ValueError("execution file uses a future base_seq")
        task = self.tasks.get(str(value.get("task_id")))
        if task is None:
            raise ValueError("execution file references an unknown task")
        if task.assignee is not assignee:
            raise PermissionError("execution file task belongs to another role")
        if task.status in _TERMINAL_TASKS or task.task_id in self._cancelled_tasks:
            raise ValueError("execution file references a terminal or cancelled task")
        if type(value.get("valid_until_s")) is int and current.game_s > value["valid_until_s"]:
            raise ValueError("execution file has expired")

    def _scan_role_files(self) -> tuple[str, ...]:
        errors: list[str] = []
        commit_roles = set(self._commit_ready) if self.fanout is not None else set(self.role_paths)
        for role, paths in self.role_paths.items():
            if role not in commit_roles:
                continue
            for kind, directory in (("tasks", paths.tasks), ("work_orders", paths.work_orders), ("production", paths.production)):
                try:
                    files = sorted(directory.glob("*.json"))
                except OSError as exc:
                    errors.append(str(exc))
                    continue
                for path in files:
                    try:
                        raw = path.read_bytes()
                    except OSError as exc:
                        errors.append(str(exc))
                        continue
                    digest = hashlib.sha256(raw).hexdigest()
                    if self._file_fingerprints.get(path) == digest:
                        continue
                    self._file_fingerprints[path] = digest
                    try:
                        if kind == "tasks":
                            report = self.load_tasks(raw, actor=role, source=str(path))
                            failed = not report.ok
                            detail = "; ".join(str(error) for error in report.errors)
                        elif kind == "work_orders":
                            result = self.load_work_order(raw, actor=role, source=str(path))
                            failed = result.stage is ReceiptStage.FAILED
                            detail = result.error or ""
                        else:
                            result = self.load_production(raw, actor=role, source=str(path))
                            failed = result.stage is ReceiptStage.FAILED
                            detail = result.error or ""
                        if failed:
                            errors.append(f"{path}: {detail}")
                    except Exception as exc:
                        message = f"{path}: isolated model-file error: {exc}"
                        errors.append(message)
                        self._feedback(role, str(path), False, message)
        self._commit_ready.difference_update(commit_roles)
        return tuple(errors)

    def _prepare_role_files(self) -> None:
        assert self.work_root is not None
        for role in self._roles:
            root = self.work_root / "roles" / role.value
            paths = RolePaths(
                root,
                root / "workbook.json",
                root / "inbox.json",
                root / "tasks",
                root / "work_orders",
                root / "production",
                root / "examples.json",
                root / "feedback.jsonl",
                root / "replies",
            )
            for directory in (paths.root, paths.tasks, paths.work_orders, paths.production, paths.replies):
                directory.mkdir(parents=True, exist_ok=True)
            self.role_paths[role] = paths
            if not paths.workbook.exists():
                atomic_write_json(paths.workbook, {"role": role.value, "session_id": None, "status": "created"})
            if not paths.inbox.exists():
                atomic_write_json(paths.inbox, {"role": role.value, "messages": []})
            atomic_write_json(paths.examples, _role_examples(role))
            (paths.root / "AGENTS.md").write_text(_role_agents(role), encoding="utf-8")

    def _seat_reply(self, role: Role, text: str) -> None:
        paths = self.role_paths.get(role)
        if paths is None:
            return
        with self._state_lock:
            self._commit_ready.add(role)
        reply_id = f"{time.time_ns()}-{uuid.uuid4().hex}.txt"
        (paths.replies / reply_id).write_text(text, encoding="utf-8")
        status = self.fanout.status().get(role.value, {}) if self.fanout is not None else {}
        atomic_write_json(paths.root / "seat_status.json", {
            "role": role.value,
            "session_id": status.get("session_id"),
            "status": "active" if status.get("started") else "offline",
            "last_reply": text[-4000:],
            "completed": status.get("completed", 0),
            "failed": status.get("failed", 0),
            "last_error": status.get("last_error"),
        })

    def _feedback(self, recipient: Role, source: str, ok: bool, text: str, task_id: str | None = None) -> None:
        current = self.observations.latest
        game_s = current.game_s if current is not None else 0
        task_key = task_id or "file-feedback"
        task = self.tasks.get(task_key)
        revision = task.revision if task is not None else 0
        mark = (
            current.match_id if current is not None else None,
            recipient.value,
            task_key,
            revision,
            text,
        )
        if mark in self._feedback_marks:
            return
        self._feedback_marks.add(mark)
        paths = self.role_paths.get(recipient)
        record = {
            "game_s": game_s,
            "source": source,
            "ok": ok,
            "task_id": task_key,
            "revision": revision,
            "text": text,
        }
        if paths is not None:
            append_jsonl(paths.feedback, record)
        self.inbox.post(InboxMessage(
            f"feedback-{uuid.uuid4().hex}",
            Role.SYSTEM,
            recipient,
            task_key,
            game_s,
            game_s + 60,
            text,
            Urgency.NORMAL if ok else Urgency.URGENT,
        ))

    def _report_unknown_domains(self, report: ReconcileReport) -> None:
        current = self.observations.latest
        if current is None:
            return
        for unit in report.unknown_domains:
            key = (current.match_id, unit.unit_id, unit.type)
            if key in self._unknown_reported:
                continue
            self._unknown_reported.add(key)
            text = f"unknown domain for unit {unit.unit_id} type {unit.type}; left unassigned"
            self.journal.publish(ActionEvent(
                current.match_id,
                current.seq,
                current.game_s,
                Role.SYSTEM,
                "observation_warning",
                "observation",
                text,
                location=unit.point,
                audience=(Role.COMMANDER,),
                detail={"unit_id": unit.unit_id, "unit_type": unit.type, "domain": "unknown"},
            ))
            self._feedback(Role.COMMANDER, "observation", False, text, "observation")

    def _base_seq(self) -> int:
        current = self.observations.latest
        return current.seq if current is not None else 0

    def _game_clock(self) -> int | None:
        current = self.observations.latest
        return current.game_s if current is not None else None

    def _require_main_thread(self) -> None:
        if threading.get_ident() != self._main_thread_id:
            raise RuntimeError("game commands and runtime ticks must use the controller main thread")


Runtime = RTSRuntime
RuntimeController = RTSRuntime
IndependentSeatScheduler = SeatFanout


def _decode_json(payload: Any) -> Any:
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8")
    if isinstance(payload, str):
        return json.loads(payload)
    return payload


def _collection_items(value: Any, name: str) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict) and name in value:
        if set(value) != {name} or not isinstance(value[name], list):
            raise ValueError(f"{name} collection must contain only a {name} array")
        return value[name]
    return [value]


def _order_identity(payload: Any) -> tuple[str, str]:
    try:
        value = _decode_json(payload)
    except Exception:
        value = None
    if isinstance(value, dict):
        return str(value.get("order_id", "<invalid>")), str(value.get("request_id", "<invalid>"))
    return "<invalid>", "<invalid>"


def _invalid_production(payload: Any, error: str) -> ProductionResult:
    try:
        value = _decode_json(payload)
    except Exception:
        value = None
    value = value if isinstance(value, dict) else {}
    return ProductionResult(
        str(value.get("production_id", "<invalid>")),
        str(value.get("request_id", "<invalid>")),
        str(value.get("task_id", "<invalid>")),
        str(value.get("squad_id", "<invalid>")),
        ReceiptStage.FAILED,
        error=error,
    )


def _merge_reconcile(first: ReconcileReport, second: ReconcileReport) -> ReconcileReport:
    assigned = {item.unit_id: item for item in first.assigned + second.assigned}
    skipped = dict(first.skipped)
    skipped.update(second.skipped)
    unknown = {unit.unit_id: unit for unit in first.unknown_domains + second.unknown_domains}
    return ReconcileReport(
        tuple(assigned.values()),
        tuple(dict.fromkeys(first.removed + second.removed)),
        MappingProxyType(skipped),
        tuple(unknown.values()),
    )


def _work_order_world(observation: Observation) -> dict[str, Any]:
    own = []
    for unit in observation.own:
        value = unit.summary()
        value.pop("building")
        value["x"], value["y"] = unit.point.x, unit.point.y
        value["bld"] = unit.building
        value["prog"] = unit.progress
        own.append(value)
    return {"own": own}


def _task_view(task: Task) -> dict[str, Any]:
    return {
        "task_id": task.task_id,
        "issuer": task.issuer.value,
        "assignee": task.assignee.value,
        "status": task.status.value,
        "created_game_s": task.created_game_s,
        "start_game_s": task.start_game_s,
        "due_game_s": task.due_game_s,
        "target": task.target.as_list(),
        "area": [task.area.left, task.area.top, task.area.right, task.area.bottom],
        "success": [{"name": predicate.name, "args": list(predicate.args)} for predicate in task.success],
        "failure": [{"name": predicate.name, "args": list(predicate.args)} for predicate in task.failure],
        "squad_ids": list(task.squad_ids),
        "base_seq": task.base_seq,
        "map_version": task.map_version,
        "revision": task.revision,
        "kind": task.kind,
        "fast_enabled": task.fast_enabled,
    }


def _command_view(command: Command) -> dict[str, Any]:
    return {
        "request_id": command.request_id,
        "task_id": command.task_id,
        "actor": command.actor.value,
        "verb": command.verb,
        "created_game_s": command.created_game_s,
        "valid_until_s": command.valid_until_s,
        "base_seq": command.base_seq,
        "payload": command.payload,
    }


def _squad_view(squad: Any) -> dict[str, Any]:
    return {
        "squad_id": squad.squad_id,
        "owner": squad.owner.value,
        "composition": dict(squad.composition),
        "priority": squad.priority,
        "members": list(squad.members),
        "task_id": squad.task_id,
    }


def _message_view(message: InboxMessage) -> dict[str, Any]:
    return {
        "message_id": message.message_id,
        "sender": message.sender.value,
        "recipient": message.recipient.value,
        "task_id": message.task_id,
        "game_s": message.game_s,
        "valid_until_s": message.valid_until_s,
        "text": message.text,
        "urgency": message.urgency.value,
        "location": message.location.as_list() if message.location else None,
    }


def _fast_team_summary(squad_id: str, task: Task, summary: Mapping[str, Any]) -> str:
    compact = {
        "squad_id": squad_id,
        "objective": task.target.as_list(),
        "due_game_s": task.due_game_s,
        "own": summary.get("own", []),
        "visible_enemies": summary.get("visible_enemies", []),
    }
    encoded = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) <= 1200:
        return encoded
    compact["visible_enemies"] = [
        {"id": unit["id"], "type": unit["type"], "grid": unit["grid"]}
        for unit in compact["visible_enemies"]
    ]
    compact["own"] = [
        {"id": unit["id"], "type": unit["type"], "grid": unit["grid"]}
        for unit in compact["own"]
    ]
    encoded = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) <= 1200:
        return encoded
    return json.dumps({
        "squad_id": squad_id,
        "objective": task.target.as_list(),
        "own_unit_ids": [unit["id"] for unit in summary.get("own", [])],
        "enemy_unit_ids": [unit["id"] for unit in summary.get("visible_enemies", [])],
    }, separators=(",", ":"))


def _map_brief(map_data: Mapping[str, Any]) -> dict[str, Any]:
    resources = sorted(
        GridPoint.from_value([item["x"], item["y"]]).as_list()
        for item in map_data.get("resources", [])
    )
    return {
        "width": map_data["width"],
        "height": map_data["height"],
        "resource_cells": resources,
        "terrain_note": "terrain rows are not included; do not infer passability from this resource brief",
    }


def _role_agents(role: Role) -> str:
    labels = {
        Role.COMMANDER: "总指挥",
        Role.LAND: "陆军中层",
        Role.BUILD: "建造中层",
        Role.AIR: "空军中层",
        Role.NAVY: "海军中层",
    }
    permissions = {
        Role.COMMANDER: "`tasks/*.json`",
        Role.BUILD: "`tasks/*.json`、`work_orders/*.json`、`production/*.json`",
        Role.LAND: "`tasks/*.json`、`production/*.json`",
        Role.AIR: "`tasks/*.json`、`production/*.json`",
        Role.NAVY: "`tasks/*.json`、`production/*.json`",
    }
    if role is Role.COMMANDER:
        autonomy = "没有任务不得产生游戏动作；你只通过 tasks 表达指挥意图。"
    else:
        autonomy = "没有任务不得产生游戏动作；可在上述权限内自主创建或修改任务，不必等待总指挥逐项批准。"
    return f"""# {labels[role]}岗位纪律

- 每轮只依据本轮 prompt 的 `facts`、`inbox`、`tasks`、`journal`、`roster`、`examples`；禁止搜索或读取旧运行、设计文档、源码或其他角色目录。
- 文件权限：只能写当前目录的 {permissions[role]}。
- {autonomy}
- 需要行动时必须写当前角色目录下有权限的 JSON 文件；写完本轮全部文件再回复，回复前的内容只是草稿，不会执行；回复只简述已写内容，回复不充当任务或工单。
- 新建工单的 `target` 是实际占地左上角格子；从施工单位的 `action_details` 中找到动作对应的真实 `target_type` 和 `footprint`，`building` 必须与 `target_type` 一致，`footprint` 复制真实 `[w,h]`，不得猜测。局部地形与真实占地逐格核对，海厂必须完整落在水域，陆厂必须完整落在可建陆地。
- 所有游戏时间及 `base_seq`、`map_version` 等版本信息均取当前 `facts`，不得沿用示例或旧轮次。
- 慢层写入可能耗时数十秒；非紧急任务、工单和生产至少预留 300 游戏秒，路程或施工更久时应继续增加，不得因示例较短而缩短。
- 任务必须写清目标格子坐标和可观察的成功标准；修改同名 `task_id` 时必须将 `revision` 加 1。
- 只能使用本轮 `predicate_guide` 中列出的完成或失败条件，不得自造名称；需要单位行动时必须在 `squad_ids` 写明执行队伍。
- 同一战队同一时间只能执行一个任务；多项建造按顺序写进同一工单，不要并行创建多个占用同一战队的任务。
- 快速层只管战斗：只有任务明确写 `kind: "combat"` 且 `fast_enabled: true` 才可启用；生产、集结和普通移动禁止启用。建设席只能生产建造、施工或运输支援单位，战斗兵种归对应军种中层负责。
- 中层收到总指挥分配给本角色的任务时优先执行该任务；执行文件的 `task_id` 必须使用该任务编号，不得另建重复任务。若成功条件指定了工单编号，`order_id` 必须一致。
- 生产单位只能写 `production/*.json`；`work_orders/*.json` 只用于建筑建造、原建筑升级或回收。已失败或完成的任务不能复活，需要新行动时使用新的 `task_id`。
- `upgrade` 工单的每项必须明确 `kind` 为 `upgrade`、`target_unit_id`（现有建筑 id）、`target`（建筑当前格子）、`footprint`（当前占地）、`action`（该建筑的升级动作 id）和 `building`（升级后的建筑类型）。任务战队提供的 builders 只是负责该工单的施工队，实际动作只选中 `target_unit_id`；不能新建、自动选择目标或挪动位置。
- `upgrade` 的队列回执 `accepted` 不等于完成；必须继续观察同一 `target_unit_id` 在原 `target` 和 `footprint` 上变为指定 `building`，且完工进度达到 1，才可完成工单。
- 采集器必须选择本轮 `map.resource_cells` 中的精确资源格子；没有资源信息时不得猜矿点，也不能把普通空格当作资源。
- 不要为等待中的任务编造 `work_orders` 或 `production` 执行文件；`examples` 仅说明格式，示例值不是事实，禁止照抄。
- 任务或执行文件被接受后查看 `feedback` 和后续任务状态；`accepted` 只表示接受，不等于完成。
"""


def _role_examples(role: Role) -> dict[str, Any]:
    task = {
        "task_id": f"{role.value}-task-1",
        "issuer": role.value,
        "assignee": Role.BUILD.value if role is Role.COMMANDER else role.value,
        "created_game_s": 10,
        "start_game_s": 10,
        "due_game_s": 360,
        "target": [4, 5],
        "area": {"left": 0, "top": 0, "right": 20, "bottom": 20},
        "success": [{"name": "work_order_observed_done", "args": ["order-1"]}] if role in {Role.COMMANDER, Role.BUILD} else [{"name": "arrived", "args": [f"{role.value[0].upper()}1", "4", "5", "1"]}],
        "failure": [],
        "squad_ids": ["B1"] if role in {Role.COMMANDER, Role.BUILD} else [f"{role.value[0].upper()}1"],
        "base_seq": 1,
        "map_version": 1,
        "revision": 1,
    }
    result = {"task": task, "note": "Replace every example value with explicit current battle facts."}
    if role in {Role.COMMANDER, Role.BUILD}:
        result["work_order"] = {
            "order_id": "order-1",
            "request_id": "request-order-1",
            "task_id": task["task_id"],
            "issuer": "build",
            "created_game_s": 10,
            "valid_until_s": 360,
            "base_seq": 1,
            "layout_version": 1,
            "items": [{
                "item_id": "item-1",
                "kind": "build",
                "action": "b_turret",
                "building": "turret",
                "target": [4, 5],
                "footprint": [1, 1],
            }],
        }
        if role is Role.COMMANDER:
            result["work_order"]["issuer"] = "build (only the build seat may write this file)"
            result["work_order"] = {"written_by": "build", "schema": "See the build seat examples; commander writes tasks only."}
    if role is not Role.COMMANDER:
        result["production"] = {
            "production_id": "production-1",
            "request_id": "request-production-1",
            "task_id": task["task_id"],
            "issuer": role.value,
            "squad_id": task["squad_ids"][0],
            "composition": {"tank": 2},
            "priority": 10,
            "created_game_s": 10,
            "valid_until_s": 360,
            "base_seq": 1,
            "items": [{
                "item_id": "tank-1",
                "factory": 10,
                "action": "s_tank",
                "unit_type": "tank",
                "count": 2,
            }],
            "revision": 1,
        }
    return result
