from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Iterable, Mapping

from .contracts import Command, ReceiptStage, Role, TaskStatus
from .executor import CommandExecutor
from .observations import Observation, UnitObservation
from .roster import Assignment, Roster, UnitId


_ACTION_ID = re.compile(r"[A-Za-z0-9_.:-]+")
_RESERVED_ACTIONS = {
    "attack",
    "auto",
    "build",
    "default",
    "hold",
    "move",
    "produce",
    "recycle",
    "repair",
    "stop",
    "train",
    "upgrade",
}
_MIDDLE_ROLES = {Role.LAND, Role.BUILD, Role.AIR, Role.NAVY}


@dataclass(frozen=True, slots=True)
class ProductionItem:
    item_id: str
    factory: UnitId
    action: str
    unit_type: str
    count: int

    def __post_init__(self) -> None:
        _identifier(self.item_id, "item_id")
        _unit_id(self.factory)
        if not isinstance(self.action, str) or not _ACTION_ID.fullmatch(self.action):
            raise ValueError("action must be one explicit game action id")
        if self.action.lower() in _RESERVED_ACTIONS or self.action.lower().startswith("auto"):
            raise ValueError("action is not an explicit unit-production action")
        _identifier(self.unit_type, "unit_type")
        if type(self.count) is not int or self.count < 0:
            raise ValueError("production count must be a non-negative absolute integer")


@dataclass(frozen=True, slots=True)
class ProductionPlan:
    production_id: str
    request_id: str
    task_id: str
    issuer: Role
    squad_id: str
    composition: Mapping[str, int]
    priority: int
    created_game_s: int
    valid_until_s: int
    base_seq: int
    items: tuple[ProductionItem, ...] = ()
    revision: int = 1

    def __post_init__(self) -> None:
        for name in ("production_id", "request_id", "task_id", "squad_id"):
            _identifier(getattr(self, name), name)
        if self.issuer not in _MIDDLE_ROLES:
            raise ValueError("production must be issued by a middle-layer role")
        normalized = _composition(self.composition)
        object.__setattr__(self, "composition", MappingProxyType(normalized))
        if type(self.priority) is not int:
            raise ValueError("priority is required and must be an integer")
        for name in ("created_game_s", "valid_until_s", "base_seq"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.valid_until_s < self.created_game_s:
            raise ValueError("invalid production validity window")
        if type(self.revision) is not int or self.revision < 1:
            raise ValueError("revision must be a positive integer")
        if len({item.item_id for item in self.items}) != len(self.items):
            raise ValueError("duplicate production item ids")
        for item in self.items:
            if item.count and self.composition.get(item.unit_type, 0) <= 0:
                raise ValueError(
                    f"production item {item.item_id} has no positive explicit composition target"
                )


@dataclass(frozen=True, slots=True)
class ProductionItemResult:
    item_id: str
    dispatched: int = 0
    produced: int = 0
    accepted_count: int = 0
    request_id: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ProductionResult:
    production_id: str
    request_id: str
    task_id: str
    squad_id: str
    stage: ReceiptStage
    composition: Mapping[str, int] = field(default_factory=dict)
    priority: int = 0
    items: tuple[ProductionItemResult, ...] = ()
    assigned: tuple[Assignment, ...] = ()
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.stage is ReceiptStage.DONE


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    assigned: tuple[Assignment, ...] = ()
    removed: tuple[UnitId, ...] = ()
    skipped: Mapping[UnitId, str] = field(default_factory=dict)
    unknown_domains: tuple[UnitObservation, ...] = ()


@dataclass(slots=True)
class _ItemState:
    item: ProductionItem
    dispatched: int = 0
    produced: int = 0
    accepted_count: int = 0
    outstanding: str | None = None
    last_request_id: str | None = None
    error: str | None = None


@dataclass(slots=True)
class _PlanState:
    plan: ProductionPlan
    items: list[_ItemState]
    active: bool = False
    cancelled: bool = False
    error: str | None = None
    sequence: int = 0
    assigned: tuple[Assignment, ...] = ()


_PLAN_FIELDS = {
    "production_id",
    "request_id",
    "task_id",
    "issuer",
    "squad_id",
    "composition",
    "priority",
    "created_game_s",
    "valid_until_s",
    "base_seq",
    "items",
    "revision",
}
_REQUIRED_FIELDS = {
    "production_id",
    "request_id",
    "task_id",
    "issuer",
    "squad_id",
    "composition",
    "priority",
    "created_game_s",
    "valid_until_s",
    "base_seq",
    "items",
}
_ITEM_FIELDS = {"item_id", "factory", "action", "unit_type", "count"}


def _identifier(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _unit_id(value: Any) -> UnitId:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("factory must be an explicit integer or string unit id")
    if isinstance(value, int) and value <= 0 or isinstance(value, str) and not value:
        raise ValueError("factory unit id must be positive and non-empty")
    return value


def _integer(value: Any, name: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _composition(value: Any) -> dict[str, int]:
    if not isinstance(value, Mapping):
        raise ValueError("composition must be an object of absolute integer targets")
    result: dict[str, int] = {}
    for unit_type, count in value.items():
        _identifier(unit_type, "composition unit type")
        if type(count) is not int or count < 0:
            raise ValueError(
                "composition targets must be non-negative absolute integers; ratios are rejected"
            )
        result[unit_type] = count
    return result


def parse_production_item(value: Any) -> ProductionItem:
    if not isinstance(value, dict):
        raise ValueError("production item must be an object")
    unknown = set(value) - _ITEM_FIELDS
    if unknown:
        raise ValueError(f"unknown production item fields: {', '.join(sorted(unknown))}")
    missing = _ITEM_FIELDS - set(value)
    if missing:
        raise ValueError(f"missing production item fields: {', '.join(sorted(missing))}")
    return ProductionItem(
        value["item_id"],
        value["factory"],
        value["action"],
        value["unit_type"],
        value["count"],
    )


def parse_production(value: Any) -> ProductionPlan:
    if not isinstance(value, dict):
        raise ValueError("production plan must be an object")
    unknown = set(value) - _PLAN_FIELDS
    if unknown:
        raise ValueError(f"unknown production fields: {', '.join(sorted(unknown))}")
    missing = _REQUIRED_FIELDS - set(value)
    if missing:
        raise ValueError(f"missing production fields: {', '.join(sorted(missing))}")
    if not isinstance(value["items"], list):
        raise ValueError("production items must be an ordered array")
    issuer = value["issuer"] if isinstance(value["issuer"], Role) else Role(value["issuer"])
    return ProductionPlan(
        production_id=value["production_id"],
        request_id=value["request_id"],
        task_id=value["task_id"],
        issuer=issuer,
        squad_id=value["squad_id"],
        composition=value["composition"],
        priority=value["priority"],
        created_game_s=value["created_game_s"],
        valid_until_s=value["valid_until_s"],
        base_seq=value["base_seq"],
        items=tuple(parse_production_item(item) for item in value["items"]),
        revision=_integer(value.get("revision", 1), "revision", 1),
    )


class ProductionManager:
    def __init__(self, executor: CommandExecutor, roster: Roster) -> None:
        self._executor = executor
        self._roster = roster
        self._plans: dict[str, _PlanState] = {}
        self._request_plans: dict[str, str] = {}
        self._last_reconcile = ReconcileReport()

    @property
    def plans(self) -> Mapping[str, ProductionPlan]:
        return MappingProxyType({key: state.plan for key, state in self._plans.items()})

    @property
    def last_reconcile(self) -> ReconcileReport:
        return self._last_reconcile

    def load(self, payload: Any) -> ProductionResult:
        try:
            if isinstance(payload, bytes):
                payload = payload.decode("utf-8")
            if isinstance(payload, str):
                payload = json.loads(payload)
            plan = parse_production(payload)
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            production_id = payload.get("production_id", "<invalid>") if isinstance(payload, dict) else "<invalid>"
            request_id = payload.get("request_id", "<invalid>") if isinstance(payload, dict) else "<invalid>"
            task_id = payload.get("task_id", "<invalid>") if isinstance(payload, dict) else "<invalid>"
            squad_id = payload.get("squad_id", "<invalid>") if isinstance(payload, dict) else "<invalid>"
            return ProductionResult(
                str(production_id), str(request_id), str(task_id), str(squad_id),
                ReceiptStage.FAILED, error=str(exc),
            )
        return self.submit(plan)

    def submit(self, plan: ProductionPlan) -> ProductionResult:
        if not isinstance(plan, ProductionPlan):
            raise TypeError("submit expects ProductionPlan; use load for raw model data")
        request_owner = self._request_plans.get(plan.request_id)
        if request_owner is not None and request_owner != plan.production_id:
            return ProductionResult(
                plan.production_id, plan.request_id, plan.task_id, plan.squad_id,
                ReceiptStage.FAILED, dict(plan.composition), plan.priority,
                error="request_id already belongs to another production plan",
            )
        existing = self._plans.get(plan.production_id)
        if existing is not None:
            if existing.plan == plan:
                return self.result(plan.production_id)
            if plan.revision <= existing.plan.revision:
                return ProductionResult(
                    plan.production_id, plan.request_id, plan.task_id, plan.squad_id,
                    ReceiptStage.FAILED, dict(plan.composition), plan.priority,
                    error="production update must increase revision",
                )
            if plan.squad_id != existing.plan.squad_id or plan.task_id != existing.plan.task_id:
                return ProductionResult(
                    plan.production_id, plan.request_id, plan.task_id, plan.squad_id,
                    ReceiptStage.FAILED, dict(plan.composition), plan.priority,
                    error="production revision cannot change its task or squad",
                )
            if any(item.outstanding for item in existing.items):
                return ProductionResult(
                    plan.production_id, plan.request_id, plan.task_id, plan.squad_id,
                    ReceiptStage.FAILED, dict(plan.composition), plan.priority,
                    error="production cannot be revised while a request receipt is pending",
                )
        try:
            squad = self._roster.get_squad(plan.squad_id)
            if squad is None:
                self._roster.create_squad(
                    plan.issuer,
                    plan.composition,
                    squad_id=plan.squad_id,
                    priority=plan.priority,
                    task_id=plan.task_id,
                )
            else:
                if squad.owner is not plan.issuer:
                    raise PermissionError("production issuer does not own the squad")
                self._roster.set_composition(
                    plan.issuer,
                    plan.squad_id,
                    plan.composition,
                    priority=plan.priority,
                )
        except (KeyError, PermissionError, TypeError, ValueError) as exc:
            return ProductionResult(
                plan.production_id, plan.request_id, plan.task_id, plan.squad_id,
                ReceiptStage.FAILED, dict(plan.composition), plan.priority, error=str(exc),
            )
        active = existing.active if existing is not None else False
        sequence = existing.sequence if existing is not None else 0
        state = _PlanState(
            plan,
            [_ItemState(item) for item in plan.items],
            active=active,
            sequence=sequence,
        )
        self._plans[plan.production_id] = state
        self._request_plans[plan.request_id] = plan.production_id
        return self._result(state)

    def activate_task(self, task_id: str) -> None:
        for state in self._plans.values():
            if state.plan.task_id == task_id and not state.cancelled:
                state.active = True

    def cancel_task(self, task_id: str) -> None:
        for state in self._plans.values():
            if state.plan.task_id == task_id:
                state.active = False
                state.cancelled = True

    def plans_for_task(self, task_id: str) -> tuple[ProductionPlan, ...]:
        return tuple(state.plan for state in self._plans.values() if state.plan.task_id == task_id)

    def reconcile(self, world: Any) -> ReconcileReport:
        own = _own_units(world)
        alive = {unit.unit_id for unit in own}
        removed: list[UnitId] = []
        for unit_id in list(self._roster.assignments):
            if unit_id not in alive:
                self._roster.remove_unit(unit_id)
                removed.append(unit_id)
        assigned: list[Assignment] = []
        skipped: dict[UnitId, str] = {}
        unknown: list[UnitObservation] = []
        for unit in own:
            if self._roster.squad_of(unit.unit_id) is not None:
                continue
            if unit.domain == "unknown":
                unknown.append(unit)
                skipped[unit.unit_id] = "unknown_domain_requires_explicit_verified_mapping"
                continue
            candidates = []
            for squad in self._roster.squads.values():
                if squad.owner.value != unit.domain:
                    continue
                current = sum(
                    self._roster.unit_type(member) == unit.type
                    for member in squad.members
                )
                if current < squad.composition.get(unit.type, 0):
                    candidates.append(squad)
            if not candidates:
                skipped[unit.unit_id] = "no same-domain explicit composition vacancy"
                continue
            candidates.sort(key=lambda squad: (-squad.priority, squad.squad_id))
            squad = candidates[0]
            try:
                assignment = self._roster.assign(
                    squad.owner,
                    squad.squad_id,
                    {"id": unit.unit_id, "type": unit.type},
                )
            except (KeyError, PermissionError, TypeError, ValueError) as exc:
                skipped[unit.unit_id] = str(exc)
                continue
            assigned.append(assignment)
            self._mark_produced(assignment.squad_id, assignment.unit_type)
        report = ReconcileReport(
            tuple(assigned), tuple(removed), MappingProxyType(skipped), tuple(unknown),
        )
        self._last_reconcile = report
        for state in self._plans.values():
            if state.plan.squad_id in {item.squad_id for item in assigned}:
                state.assigned = tuple(item for item in assigned if item.squad_id == state.plan.squad_id)
        return report

    def tick(
        self,
        production_id: str,
        *,
        world: Any,
        game_s: int,
        base_seq: int | None = None,
    ) -> ProductionResult:
        state = self._plans.get(production_id)
        if state is None:
            raise KeyError(f"unknown production plan: {production_id}")
        self.reconcile(world)
        plan = state.plan
        if state.cancelled:
            state.error = "task_cancelled"
            return self._result(state)
        if game_s > plan.valid_until_s:
            state.active = False
            state.error = "production_expired"
            return self._result(state)
        if game_s < plan.created_game_s or not state.active or not self._task_running(plan.task_id):
            return self._result(state)
        if state.error:
            return self._result(state)
        for item_state in state.items:
            if not self._sync_item(state, item_state):
                continue
            if item_state.error or item_state.dispatched >= item_state.item.count:
                continue
            if not self._factory_observed(item_state.item.factory, world):
                continue
            deficit = self._deficit(state, item_state.item.unit_type)
            if deficit <= 0:
                continue
            self._dispatch(state, item_state, game_s=game_s, base_seq=base_seq)
            if state.error:
                break
        return self._result(state)

    def result(self, production_id: str) -> ProductionResult:
        state = self._plans.get(production_id)
        if state is None:
            raise KeyError(f"unknown production plan: {production_id}")
        for item_state in state.items:
            self._sync_item(state, item_state)
        return self._result(state)

    def results_for_task(self, task_id: str) -> tuple[ProductionResult, ...]:
        return tuple(
            self.result(state.plan.production_id)
            for state in self._plans.values()
            if state.plan.task_id == task_id
        )

    def target_met(self, production_id: str) -> bool | None:
        state = self._plans.get(production_id)
        if state is None:
            return None
        squad = self._roster.get_squad(state.plan.squad_id)
        if squad is None:
            return None
        counts = _squad_counts(self._roster, state.plan.squad_id)
        return all(counts.get(unit_type, 0) >= target for unit_type, target in state.plan.composition.items())

    def _sync_item(self, state: _PlanState, item_state: _ItemState) -> bool:
        request_id = item_state.outstanding
        if request_id is None:
            return True
        receipt = self._executor.receipt_for(request_id)
        if receipt is None or receipt.stage is ReceiptStage.RECEIVED:
            return False
        if receipt.stage is ReceiptStage.FAILED:
            item_state.error = str(receipt.detail.get("error") or "production command failed")
            state.error = item_state.error
            state.active = False
            return False
        item_state.accepted_count += receipt.accepted_count
        item_state.outstanding = None
        if receipt.stage is ReceiptStage.PARTIAL:
            item_state.error = "partial production acceptance is not full success"
            state.error = item_state.error
            state.active = False
            return False
        return True

    def _dispatch(self, state: _PlanState, item_state: _ItemState, *, game_s: int, base_seq: int | None) -> None:
        plan = state.plan
        item = item_state.item
        state.sequence += 1
        request_id = f"{plan.request_id}:{item.item_id}:{state.sequence}"
        task = self._executor._tasks.get(plan.task_id)
        payload = {
            "units": [item.factory],
            "factory": item.factory,
            "action": item.action,
            "unit_type": item.unit_type,
            "squad_id": plan.squad_id,
            "production_id": plan.production_id,
            "item_id": item.item_id,
            "task_revision": task.revision if task is not None else None,
        }
        command = Command(
            request_id,
            plan.task_id,
            plan.issuer,
            "train",
            plan.created_game_s,
            plan.valid_until_s,
            plan.base_seq,
            payload,
        )
        item_state.dispatched += 1
        item_state.outstanding = request_id
        item_state.last_request_id = request_id
        receipt = self._executor.execute(command, game_s=game_s, base_seq=base_seq)
        if receipt.stage is ReceiptStage.FAILED:
            item_state.error = str(receipt.detail.get("error") or "production command failed")
            state.error = item_state.error
            state.active = False
        self._sync_item(state, item_state)

    def _deficit(self, state: _PlanState, unit_type: str) -> int:
        target = state.plan.composition.get(unit_type, 0)
        current = _squad_counts(self._roster, state.plan.squad_id).get(unit_type, 0)
        reserved = 0
        for plan_state in self._plans.values():
            if plan_state.cancelled or plan_state.plan.squad_id != state.plan.squad_id:
                continue
            for item in plan_state.items:
                if item.item.unit_type == unit_type:
                    reserved += max(0, item.dispatched - item.produced)
        return max(0, target - current - reserved)

    def _mark_produced(self, squad_id: str, unit_type: str) -> None:
        for state in self._plans.values():
            if state.plan.squad_id != squad_id:
                continue
            for item in state.items:
                if item.item.unit_type == unit_type and item.produced < item.dispatched:
                    item.produced += 1
                    return

    def _task_running(self, task_id: str) -> bool:
        task = self._executor._tasks.get(task_id)
        return task is not None and task.status is TaskStatus.RUNNING

    @staticmethod
    def _factory_observed(factory: UnitId, world: Any) -> bool:
        return any(
            unit.unit_id == factory and unit.progress >= 1.0 and unit.hp > 0
            for unit in _own_units(world)
        )

    def _result(self, state: _PlanState) -> ProductionResult:
        items = tuple(
            ProductionItemResult(
                item.item.item_id,
                item.dispatched,
                item.produced,
                item.accepted_count,
                item.last_request_id,
                item.error,
            )
            for item in state.items
        )
        met = self.target_met(state.plan.production_id)
        counts = _squad_counts(self._roster, state.plan.squad_id)
        partial = any(counts.get(unit_type, 0) > 0 for unit_type in state.plan.composition)
        error = state.error or next((item.error for item in state.items if item.error), None)
        if state.cancelled or state.error:
            stage = ReceiptStage.FAILED
        elif met is True:
            stage = ReceiptStage.DONE
        elif error is not None or partial and any(item.produced for item in state.items):
            stage = ReceiptStage.PARTIAL
        elif any(item.accepted_count for item in state.items):
            stage = ReceiptStage.ACCEPTED
        elif any(item.dispatched for item in state.items):
            stage = ReceiptStage.STARTED
        else:
            stage = ReceiptStage.RECEIVED
        return ProductionResult(
            state.plan.production_id,
            state.plan.request_id,
            state.plan.task_id,
            state.plan.squad_id,
            stage,
            MappingProxyType(dict(state.plan.composition)),
            state.plan.priority,
            items,
            state.assigned,
            error,
        )


def _squad_counts(roster: Roster, squad_id: str) -> dict[str, int]:
    try:
        members = roster.members(squad_id)
    except KeyError:
        return {}
    counts: dict[str, int] = {}
    for member in members:
        unit_type = roster.unit_type(member)
        if unit_type is not None:
            counts[unit_type] = counts.get(unit_type, 0) + 1
    return counts


def _own_units(world: Any) -> tuple[UnitObservation, ...]:
    if isinstance(world, Observation):
        return world.own
    if hasattr(world, "latest"):
        latest = world.latest
        return _own_units(latest) if latest is not None else ()
    if isinstance(world, dict):
        values = world.get("own", ())
    elif isinstance(world, (list, tuple)):
        values = world
    else:
        raise ValueError("production observation must contain own units")
    if not isinstance(values, (list, tuple)):
        raise ValueError("own units must be an array")
    result: list[UnitObservation] = []
    for value in values:
        if isinstance(value, UnitObservation):
            result.append(value)
            continue
        if not isinstance(value, dict):
            raise ValueError("observed unit must be an object")
        from .contracts import GridPoint

        building = bool(value.get("building", value.get("bld", False)))
        domain = value.get("domain")
        if domain is None:
            domain = "build" if building or value.get("can_build") else "unknown"
        result.append(UnitObservation(
            unit_id=value.get("id", value.get("unit_id")),
            type=value.get("type", value.get("unit_type")),
            domain=domain,
            point=GridPoint.from_value(value.get("grid", value.get("target", [value.get("x"), value.get("y")]))),
            hp=value.get("hp", 1),
            max_hp=value.get("max_hp", 1),
            building=building,
            progress=value.get("progress", value.get("prog", 1.0)),
            action=value.get("action", "idle"),
            delegated=value.get("delegated", False),
            available_actions=tuple(value.get("actions", ())),
        ))
    return tuple(result)


ProductionOrder = ProductionPlan
ProductionOrderManager = ProductionManager
parse_production_plan = parse_production
