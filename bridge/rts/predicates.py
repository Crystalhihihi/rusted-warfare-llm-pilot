from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping

from .contracts import GridArea, Predicate, ReceiptStage, Role, Task, TaskStatus
from .observations import Observation, ObservationStore, UnitObservation
from .roster import Roster


SUPPORTED_PREDICATES = frozenset({
    "observation_available", "observation_ready", "observation_seq_at_least",
    "arrived", "at_point", "squad_arrived", "all_arrived",
    "built", "building_built", "build_complete", "building_complete", "built_at",
    "unit_count", "own_unit_count", "squad_unit_count", "unit_count_at_least",
    "visible_enemy", "enemy_visible", "visible_enemies", "no_visible_enemy",
    "squad_lost", "squad_wiped", "all_units_lost",
    "task_stalled", "task_stuck", "no_progress",
    "work_order_observed_done", "work_order_done",
    "work_order_failed", "work_order_has_failed",
    "production_target_met", "composition_met", "production_done",
})

PREDICATE_GUIDE = {
    "arrived": "arrived(squad_id, x, y, optional_radius); the squad must be named in task squad_ids",
    "built": "built(building_unit_id) or built(building_type, x, y); requires observed construction progress 1",
    "unit_count_at_least": "unit_count_at_least(unit_type, absolute_count); counts current owned units",
    "squad_unit_count": "squad_unit_count(squad_id, unit_type, comparison, absolute_count)",
    "visible_enemy": "visible_enemy(optional_type_or_area); current vision only, never treats unknown as safe",
    "no_visible_enemy": "no_visible_enemy(optional_type_or_area); current vision only",
    "squad_lost": "squad_lost(squad_id); requires earlier observed living membership",
    "task_stalled": "task_stalled(timeout_game_seconds) or task_stalled(task_id, timeout_game_seconds)",
    "work_order_observed_done": "work_order_observed_done(order_id); accepted is not completion",
    "work_order_failed": "work_order_failed(order_id)",
    "production_target_met": "production_target_met(production_id); checks the explicit squad composition",
}


class PredicateTruth(str, Enum):
    TRUE = "true"
    FALSE = "false"
    UNKNOWN = "unknown"


class UnknownObservationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class PredicateResult:
    predicate: Predicate
    truth: PredicateTruth
    reason: str
    observed_seq: int | None = None

    @property
    def known(self) -> bool:
        return self.truth is not PredicateTruth.UNKNOWN

    def require_bool(self) -> bool:
        if self.truth is PredicateTruth.UNKNOWN:
            raise UnknownObservationError(f"{self.predicate.name}: {self.reason}")
        return self.truth is PredicateTruth.TRUE


@dataclass(frozen=True, slots=True)
class _World:
    own: tuple[UnitObservation, ...]
    enemies: tuple[UnitObservation, ...]
    game_s: int
    seq: int
    map_version: int


@dataclass(slots=True)
class _Progress:
    signature: str
    changed_game_s: int


class PredicateEvaluator:
    def __init__(
        self,
        observations: ObservationStore | None = None,
        *,
        roster: Roster | None = None,
        tasks: Any = None,
        work_orders: Any = None,
        production: Any = None,
    ) -> None:
        self.observations = observations
        self.roster = roster
        self.tasks = tasks
        self.work_orders = work_orders
        self.production = production
        self._order_tasks: dict[str, str] = {}
        self._production_tasks: dict[str, str] = {}
        self._progress: dict[str, _Progress] = {}
        self._squad_seen_alive: set[str] = set()

    def bind_work_order(self, order_id: str, task_id: str) -> None:
        self._order_tasks[order_id] = task_id

    def bind_production(self, production_id: str, task_id: str) -> None:
        self._production_tasks[production_id] = task_id

    def begin_tick(self, world: Any, tasks: Mapping[str, Task] | None = None) -> None:
        view = _world(world)
        if view is None:
            return
        self._remember_squads(view)
        task_values = tasks if tasks is not None else getattr(self.tasks, "tasks", {})
        for task_id, task in task_values.items():
            if task.status is not TaskStatus.RUNNING:
                continue
            signature = self._task_signature(task, view)
            previous = self._progress.get(task_id)
            if previous is None or previous.signature != signature:
                self._progress[task_id] = _Progress(signature, view.game_s)

    def evaluate(self, predicate: Predicate, world: Any = None) -> bool:
        return self.evaluate_result(predicate, world).require_bool()

    def __call__(self, predicate: Predicate, world: Any = None) -> bool:
        return self.evaluate(predicate, world)

    def evaluate_result(self, predicate: Predicate, world: Any = None) -> PredicateResult:
        if not isinstance(predicate, Predicate):
            raise TypeError("predicate evaluation requires contracts.Predicate")
        view = _world(world) if world is not None else _world(self.observations)
        seq = view.seq if view is not None else None
        if view is not None:
            self._remember_squads(view)
        try:
            value = self._evaluate(predicate, view)
        except UnknownObservationError as exc:
            return PredicateResult(predicate, PredicateTruth.UNKNOWN, str(exc), seq)
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            return PredicateResult(predicate, PredicateTruth.UNKNOWN, f"invalid predicate: {exc}", seq)
        return PredicateResult(
            predicate,
            PredicateTruth.TRUE if value else PredicateTruth.FALSE,
            "observed",
            seq,
        )

    def _evaluate(self, predicate: Predicate, world: _World | None) -> bool:
        name = predicate.name.lower()
        args = predicate.args
        if name in {"observation_available", "observation_ready"}:
            _arity(name, args, 0)
            return world is not None
        if world is None:
            raise UnknownObservationError("no current real observation")
        if name == "observation_seq_at_least":
            _arity(name, args, 1)
            return world.seq >= _integer(args[0], "seq")
        if name in {"arrived", "at_point", "squad_arrived", "all_arrived"}:
            return self._arrived(name, args, world)
        if name in {"built", "building_built", "build_complete", "building_complete", "built_at"}:
            return self._built(name, args, world)
        if name in {"unit_count", "own_unit_count", "squad_unit_count", "unit_count_at_least"}:
            return self._unit_count(name, args, world)
        if name in {"visible_enemy", "enemy_visible", "visible_enemies", "no_visible_enemy"}:
            return self._visible_enemy(name, args, world)
        if name in {"squad_lost", "squad_wiped", "all_units_lost"}:
            return self._squad_lost(name, args, world)
        if name in {"task_stalled", "task_stuck", "no_progress"}:
            return self._task_stalled(name, args, world)
        if name in {"work_order_observed_done", "work_order_done"}:
            return self._work_order_done(name, args)
        if name in {"work_order_failed", "work_order_has_failed"}:
            return self._work_order_failed(name, args)
        if name in {"production_target_met", "composition_met", "production_done"}:
            return self._production_done(name, args)
        raise UnknownObservationError(f"unsupported predicate {predicate.name}")

    def _arrived(self, name: str, args: tuple[str, ...], world: _World) -> bool:
        if len(args) not in {3, 4}:
            raise ValueError(f"{name} requires squad_id, x, y and optional radius")
        roster = self._require_roster()
        squad_id = args[0]
        if roster.get_squad(squad_id) is None:
            raise UnknownObservationError(f"unknown squad {squad_id}")
        x, y = _integer(args[1], "x"), _integer(args[2], "y")
        radius = _number(args[3], "radius") if len(args) == 4 else 0.0
        if radius < 0:
            raise ValueError("radius must be non-negative")
        members = roster.members(squad_id)
        if not members:
            if squad_id in self._squad_seen_alive:
                return False
            raise UnknownObservationError(f"squad {squad_id} has no observed membership history")
        own = {unit.unit_id: unit for unit in world.own}
        observed = [own[member] for member in members if member in own]
        if len(observed) != len(members):
            return False
        return all(math.hypot(unit.point.x - x, unit.point.y - y) <= radius for unit in observed)

    @staticmethod
    def _built(name: str, args: tuple[str, ...], world: _World) -> bool:
        if len(args) == 1:
            unit_id = _id(args[0])
            candidates = [unit for unit in world.own if unit.unit_id == unit_id and unit.building]
        elif len(args) == 3:
            unit_type = args[0]
            if not unit_type:
                raise ValueError("building type is required")
            x, y = _integer(args[1], "x"), _integer(args[2], "y")
            candidates = [
                unit for unit in world.own
                if unit.building and unit.type == unit_type and unit.footprint is not None
                and unit.point.x + unit.footprint[2] == x
                and unit.point.y + unit.footprint[3] == y
            ]
        else:
            raise ValueError(f"{name} requires a building unit id or type, x, y")
        return any(unit.progress >= 1.0 and unit.hp > 0 for unit in candidates)

    def _unit_count(self, name: str, args: tuple[str, ...], world: _World) -> bool:
        default_at_least = name == "unit_count_at_least"
        squad_id: str | None = None
        if name == "squad_unit_count" or len(args) in {3, 4} and self.roster is not None and self.roster.get_squad(args[0]) is not None:
            squad_id = args[0]
            args = args[1:]
        if default_at_least:
            if len(args) != 2:
                raise ValueError("unit_count_at_least requires unit_type and absolute target")
            unit_type, operator, target = args[0], ">=", _integer(args[1], "target")
        else:
            if len(args) != 3:
                raise ValueError("unit_count requires unit_type, comparison and absolute target")
            unit_type, operator, target = args[0], args[1], _integer(args[2], "target")
        if not unit_type:
            raise ValueError("unit type is required")
        if squad_id is None:
            units = [unit for unit in world.own if unit.type == unit_type]
        else:
            roster = self._require_roster()
            if roster.get_squad(squad_id) is None:
                raise UnknownObservationError(f"unknown squad {squad_id}")
            member_types = {roster.unit_type(member) for member in roster.members(squad_id)}
            if unit_type not in member_types and roster.get_squad(squad_id).composition.get(unit_type, 0) == 0:
                return _compare(0, operator, target)
            own = {unit.unit_id: unit for unit in world.own}
            units = [
                own[member] for member in roster.members(squad_id)
                if member in own and own[member].type == unit_type
            ]
        return _compare(len(units), operator, target)

    @staticmethod
    def _visible_enemy(name: str, args: tuple[str, ...], world: _World) -> bool:
        unit_type: str | None = None
        area: GridArea | None = None
        if len(args) == 1:
            unit_type = args[0]
        elif len(args) == 4:
            area = GridArea(*(_integer(value, "area") for value in args))
        elif len(args) == 5:
            unit_type = args[0]
            area = GridArea(*(_integer(value, "area") for value in args[1:]))
        elif len(args) != 0:
            raise ValueError("visible enemy predicate accepts type and/or exact area")
        enemies = [
            unit for unit in world.enemies
            if (unit_type is None or unit.type == unit_type) and (area is None or area.contains(unit.point))
        ]
        found = bool(enemies)
        return not found if name == "no_visible_enemy" else found

    def _squad_lost(self, name: str, args: tuple[str, ...], world: _World) -> bool:
        _arity(name, args, 1)
        roster = self._require_roster()
        squad_id = args[0]
        if roster.get_squad(squad_id) is None:
            raise UnknownObservationError(f"unknown squad {squad_id}")
        members = roster.members(squad_id)
        alive = {unit.unit_id for unit in world.own}
        if any(member in alive for member in members):
            return False
        if squad_id in self._squad_seen_alive:
            return True
        raise UnknownObservationError(f"squad {squad_id} was never observed alive")

    def _task_stalled(self, name: str, args: tuple[str, ...], world: _World) -> bool:
        if len(args) not in {1, 2}:
            raise ValueError(f"{name} requires optional task_id and a positive timeout")
        if len(args) == 2:
            task_id, timeout = args[0], _integer(args[1], "timeout", 1)
        else:
            task_id = self._single_running_task()
            timeout = _integer(args[0], "timeout", 1)
        progress = self._progress.get(task_id)
        if progress is None:
            raise UnknownObservationError(f"no running-task progress baseline for {task_id}")
        return world.game_s - progress.changed_game_s >= timeout

    def _work_order_done(self, name: str, args: tuple[str, ...]) -> bool:
        order_id = self._select_bound_id(name, args, self._order_tasks)
        if self.work_orders is None:
            raise UnknownObservationError("work order observations are unavailable")
        result = self.work_orders.result(order_id)
        return result.stage is ReceiptStage.DONE

    def _work_order_failed(self, name: str, args: tuple[str, ...]) -> bool:
        order_id = self._select_bound_id(name, args, self._order_tasks)
        if self.work_orders is None:
            raise UnknownObservationError("work order observations are unavailable")
        result = self.work_orders.result(order_id)
        return result.stage in {ReceiptStage.FAILED, ReceiptStage.PARTIAL} and bool(result.error)

    def _production_done(self, name: str, args: tuple[str, ...]) -> bool:
        production_id = self._select_bound_id(name, args, self._production_tasks)
        if self.production is None:
            raise UnknownObservationError("production observations are unavailable")
        met = self.production.target_met(production_id)
        if met is None:
            raise UnknownObservationError(f"unknown production plan {production_id}")
        return met

    @staticmethod
    def _select_bound_id(name: str, args: tuple[str, ...], bindings: Mapping[str, str]) -> str:
        _arity(name, args, 0, 1)
        if args:
            identifier = args[0]
            if identifier in bindings:
                return identifier
            matches = [key for key, task_id in bindings.items() if task_id == identifier]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise UnknownObservationError(f"{identifier} has multiple bound execution plans; use an explicit id")
            raise UnknownObservationError(f"unknown execution plan {identifier}")
        if len(bindings) != 1:
            raise UnknownObservationError(f"{name} requires an explicit id when multiple plans exist")
        return next(iter(bindings))

    def _single_running_task(self) -> str:
        tasks = getattr(self.tasks, "tasks", {})
        running = [task_id for task_id, task in tasks.items() if task.status is TaskStatus.RUNNING]
        if len(running) != 1:
            raise UnknownObservationError("task_id is required unless exactly one task is running")
        return running[0]

    def _task_signature(self, task: Task, world: _World) -> str:
        own = {unit.unit_id: unit for unit in world.own}
        units: list[str] = []
        if self.roster is not None:
            for squad_id in task.squad_ids:
                try:
                    members = self.roster.members(squad_id)
                except KeyError:
                    continue
                for member in members:
                    unit = own.get(member)
                    units.append(repr(unit.summary() if unit is not None else (member, "missing")))
        enemies = [
            repr(unit.summary()) for unit in world.enemies
            if task.area.contains(unit.point)
        ]
        orders = []
        if self.work_orders is not None:
            for order_id, task_id in self._order_tasks.items():
                if task_id == task.task_id:
                    result = self.work_orders.result(order_id)
                    orders.append(repr((order_id, result.stage.value, result.error, result.accepted_count)))
        production = []
        if self.production is not None:
            for production_id, task_id in self._production_tasks.items():
                if task_id == task.task_id:
                    result = self.production.result(production_id)
                    production.append(repr((production_id, result.stage.value, result.error)))
        return repr((sorted(units), sorted(enemies), sorted(orders), sorted(production)))

    def _remember_squads(self, world: _World) -> None:
        if self.roster is None:
            return
        alive = {unit.unit_id for unit in world.own}
        for squad in self.roster.squads.values():
            if any(member in alive for member in squad.members):
                self._squad_seen_alive.add(squad.squad_id)

    def _require_roster(self) -> Roster:
        if self.roster is None:
            raise UnknownObservationError("unit roster is unavailable")
        return self.roster


def _world(value: Any) -> _World | None:
    if value is None:
        return None
    if isinstance(value, ObservationStore):
        return _world(value.latest)
    if isinstance(value, Observation):
        return _World(value.own, value.enemies, value.game_s, value.seq, value.map_version)
    if isinstance(value, _World):
        return value
    if isinstance(value, dict):
        from .contracts import GridPoint

        own = tuple(_dict_unit(unit, GridPoint) for unit in value.get("own", ()))
        enemies = tuple(_dict_unit(unit, GridPoint) for unit in value.get("enemies", value.get("visible_enemies", ())))
        return _World(
            own,
            enemies,
            _integer(value.get("game_s", 0), "game_s"),
            _integer(value.get("seq", 0), "seq"),
            _integer(value.get("map_version", 0), "map_version"),
        )
    raise UnknownObservationError("unsupported world observation")


def _dict_unit(value: Any, grid_point: Any) -> UnitObservation:
    if isinstance(value, UnitObservation):
        return value
    if not isinstance(value, dict):
        raise ValueError("observed unit must be an object")
    building = bool(value.get("building", value.get("bld", False)))
    domain = value.get("domain") or ("build" if building or value.get("can_build") else "unknown")
    return UnitObservation(
        value.get("id", value.get("unit_id")),
        value.get("type", value.get("unit_type")),
        domain,
        grid_point.from_value(value.get("grid", value.get("target", [value.get("x"), value.get("y")]))),
        value.get("hp", 1),
        value.get("max_hp", 1),
        building,
        value.get("progress", value.get("prog", 1.0)),
        value.get("action", "idle"),
        delegated=value.get("delegated", False),
        available_actions=tuple(value.get("actions", ())),
    )


def _arity(name: str, args: tuple[str, ...], minimum: int, maximum: int | None = None) -> None:
    maximum = minimum if maximum is None else maximum
    if not minimum <= len(args) <= maximum:
        raise ValueError(f"{name} has an invalid argument count")


def _integer(value: Any, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if isinstance(value, float) and not value.is_integer() or str(parsed) != str(value) and not isinstance(value, int):
        if str(value).strip() != str(parsed):
            raise ValueError(f"{name} must be an integer")
    if parsed < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return parsed


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be numeric")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite")
    return parsed


def _id(value: Any) -> int | str:
    if isinstance(value, str) and not value.isdigit():
        if not value:
            raise ValueError("unit id must not be empty")
        return value
    return _integer(value, "unit_id", 1)


def _compare(actual: int, operator: str, target: int) -> bool:
    operations = {
        ">": lambda: actual > target,
        ">=": lambda: actual >= target,
        "<": lambda: actual < target,
        "<=": lambda: actual <= target,
        "=": lambda: actual == target,
        "==": lambda: actual == target,
        "!=": lambda: actual != target,
    }
    if operator not in operations:
        raise ValueError(f"unsupported comparison {operator}")
    return operations[operator]()


def evaluate_predicate(predicate: Predicate, world: Any, **dependencies: Any) -> PredicateResult:
    return PredicateEvaluator(**dependencies).evaluate_result(predicate, world)


Truth = PredicateTruth
Evaluation = PredicateResult
RealPredicateEvaluator = PredicateEvaluator
