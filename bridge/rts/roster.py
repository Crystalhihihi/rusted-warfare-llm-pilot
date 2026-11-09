from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Iterable, Mapping

from .contracts import Role


UnitId = int | str
_MIDDLE_ROLES = {Role.LAND, Role.BUILD, Role.AIR, Role.NAVY}
_PREFIXES = {Role.LAND: "L", Role.BUILD: "B", Role.AIR: "A", Role.NAVY: "N"}


@dataclass(frozen=True, slots=True)
class Unit:
    unit_id: UnitId
    unit_type: str

    def __post_init__(self) -> None:
        _unit_id(self.unit_id)
        _unit_type(self.unit_type)

    @classmethod
    def from_value(cls, value: Any) -> Unit:
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise ValueError("unit must be an object")
        if "unit_id" in value or "unit_type" in value:
            if set(value) != {"unit_id", "unit_type"}:
                raise ValueError("unit must contain unit_id and unit_type")
            return cls(value["unit_id"], value["unit_type"])
        if set(value) != {"id", "type"}:
            raise ValueError("unit must contain id and type")
        return cls(value["id"], value["type"])


@dataclass(frozen=True, slots=True)
class Squad:
    squad_id: str
    owner: Role
    composition: Mapping[str, int]
    priority: int
    members: tuple[UnitId, ...]
    task_id: str | None = None


@dataclass(frozen=True, slots=True)
class Assignment:
    unit_id: UnitId
    unit_type: str
    squad_id: str
    previous_squad_id: str | None = None


@dataclass(frozen=True, slots=True)
class AssignmentReport:
    assigned: tuple[Assignment, ...] = ()
    skipped: Mapping[UnitId, str] = MappingProxyType({})
    errors: tuple[str, ...] = ()


@dataclass(slots=True)
class _SquadState:
    squad_id: str
    owner: Role
    composition: dict[str, int]
    priority: int
    members: set[UnitId]
    task_id: str | None = None


def _unit_id(value: Any) -> UnitId:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("unit id must be an integer or string")
    if isinstance(value, int) and value <= 0:
        raise ValueError("unit id must be positive")
    if isinstance(value, str) and not value:
        raise ValueError("unit id must not be empty")
    return value


def _unit_type(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("unit type must be a non-empty string")
    return value


def _composition(value: Any) -> dict[str, int]:
    if not isinstance(value, Mapping):
        raise ValueError("composition must be an object of absolute unit counts")
    result: dict[str, int] = {}
    for unit_type, count in value.items():
        _unit_type(unit_type)
        if type(count) is not int or count < 0:
            raise ValueError("composition counts must be non-negative absolute integers; ratios are not accepted")
        result[unit_type] = count
    return result


def _task_id(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("task_id must be a non-empty string")
    return value


class Roster:
    def __init__(self) -> None:
        self._squads: dict[str, _SquadState] = {}
        self._assignments: dict[UnitId, str] = {}
        self._unit_types: dict[UnitId, str] = {}
        self._used_squad_ids: set[str] = set()
        self._next_numbers = {role: 1 for role in _MIDDLE_ROLES}

    @property
    def squads(self) -> Mapping[str, Squad]:
        return MappingProxyType({key: self._view(state) for key, state in self._squads.items()})

    @property
    def assignments(self) -> Mapping[UnitId, str]:
        return MappingProxyType(self._assignments)

    def create_squad(
        self,
        actor: Role,
        composition: Mapping[str, int],
        *,
        squad_id: str | None = None,
        priority: int = 0,
        task_id: str | None = None,
    ) -> Squad:
        self._middle(actor)
        target = _composition(composition)
        if type(priority) is not int:
            raise ValueError("priority must be an integer")
        if squad_id is None:
            squad_id = self._new_squad_id(actor)
        elif not isinstance(squad_id, str) or not squad_id:
            raise ValueError("squad_id must be a non-empty string")
        if squad_id in self._used_squad_ids:
            raise ValueError(f"squad id has already been used: {squad_id}")
        if task_id is not None:
            _task_id(task_id)
        self._used_squad_ids.add(squad_id)
        state = _SquadState(squad_id, actor, target, priority, set(), task_id)
        self._squads[squad_id] = state
        return self._view(state)

    def set_composition(
        self,
        actor: Role,
        squad_id: str,
        composition: Mapping[str, int],
        *,
        priority: int | None = None,
    ) -> Squad:
        state = self._owned_squad(actor, squad_id)
        target = _composition(composition)
        if priority is not None and type(priority) is not int:
            raise ValueError("priority must be an integer")
        state.composition = target
        if priority is not None:
            state.priority = priority
        for unit_type in set(target) | {self._unit_types[unit] for unit in state.members}:
            members = sorted(
                (unit for unit in state.members if self._unit_types[unit] == unit_type),
                key=str,
            )
            for unit in members[target.get(unit_type, 0):]:
                self._release(unit, state)
        return self._view(state)

    def set_priority(self, actor: Role, squad_id: str, priority: int) -> Squad:
        state = self._owned_squad(actor, squad_id)
        if type(priority) is not int:
            raise ValueError("priority must be an integer")
        state.priority = priority
        return self._view(state)

    def assign_new_units(self, units: Iterable[Any], *, actor: Role = Role.SYSTEM) -> AssignmentReport:
        if actor is not Role.SYSTEM and actor not in _MIDDLE_ROLES:
            raise PermissionError("new units can only be reconciled against middle-layer compositions")
        assigned: list[Assignment] = []
        skipped: dict[UnitId, str] = {}
        errors: list[str] = []
        for index, raw in enumerate(units):
            try:
                unit = Unit.from_value(raw)
                previous_type = self._unit_types.get(unit.unit_id)
                if previous_type is not None and previous_type != unit.unit_type:
                    raise ValueError(f"unit id {unit.unit_id} changed type from {previous_type} to {unit.unit_type}")
                self._unit_types[unit.unit_id] = unit.unit_type
                if unit.unit_id in self._assignments:
                    skipped[unit.unit_id] = f"already assigned to {self._assignments[unit.unit_id]}"
                    continue
                state = self._next_squad(unit.unit_type)
                if state is None:
                    skipped[unit.unit_id] = "no explicit composition vacancy"
                    continue
                state.members.add(unit.unit_id)
                self._assignments[unit.unit_id] = state.squad_id
                assigned.append(Assignment(unit.unit_id, unit.unit_type, state.squad_id))
            except (TypeError, ValueError) as exc:
                errors.append(f"unit[{index}]: {exc}")
        return AssignmentReport(tuple(assigned), MappingProxyType(skipped), tuple(errors))

    def assign(self, actor: Role, squad_id: str, unit: Any) -> Assignment:
        state = self._owned_squad(actor, squad_id)
        parsed = Unit.from_value(unit)
        previous_type = self._unit_types.get(parsed.unit_id)
        if previous_type is not None and previous_type != parsed.unit_type:
            raise ValueError("unit type does not match the known unit")
        if parsed.unit_id in self._assignments:
            owner = self._assignments[parsed.unit_id]
            if owner == squad_id:
                return Assignment(parsed.unit_id, parsed.unit_type, squad_id)
            raise ValueError(f"unit already belongs to {owner}; release it before reassignment")
        if self._deficit(state, parsed.unit_type) <= 0:
            raise ValueError("squad has no explicit composition vacancy for this unit type")
        self._unit_types[parsed.unit_id] = parsed.unit_type
        state.members.add(parsed.unit_id)
        self._assignments[parsed.unit_id] = squad_id
        return Assignment(parsed.unit_id, parsed.unit_type, squad_id)

    def transfer(self, actor: Role, unit_id: UnitId, target_squad_id: str) -> Assignment:
        unit_id = _unit_id(unit_id)
        source_id = self._assignments.get(unit_id)
        if source_id is None:
            raise ValueError("cannot transfer an unassigned unit")
        source = self._owned_squad(actor, source_id)
        target = self._owned_squad(actor, target_squad_id)
        if source_id == target_squad_id:
            return Assignment(unit_id, self._unit_types[unit_id], target_squad_id, source_id)
        unit_type = self._unit_types[unit_id]
        if self._deficit(target, unit_type) <= 0:
            raise ValueError("target squad has no explicit composition vacancy for this unit type")
        self._release(unit_id, source)
        target.members.add(unit_id)
        self._assignments[unit_id] = target_squad_id
        return Assignment(unit_id, unit_type, target_squad_id, source_id)

    def release_unit(self, actor: Role, unit_id: UnitId) -> str:
        unit_id = _unit_id(unit_id)
        squad_id = self._assignments.get(unit_id)
        if squad_id is None:
            raise ValueError("unit is not assigned")
        state = self._owned_squad(actor, squad_id)
        self._release(unit_id, state)
        return squad_id

    def remove_unit(self, unit_id: UnitId) -> str | None:
        unit_id = _unit_id(unit_id)
        squad_id = self._assignments.get(unit_id)
        if squad_id is not None:
            self._release(unit_id, self._squads[squad_id])
        self._unit_types.pop(unit_id, None)
        return squad_id

    def disband_squad(self, actor: Role, squad_id: str) -> Squad:
        state = self._owned_squad(actor, squad_id)
        view = self._view(state)
        for unit_id in list(state.members):
            self._release(unit_id, state)
        del self._squads[squad_id]
        return view

    def claim_task(self, task_id: str, squad_ids: Iterable[str], *, actor: Role) -> tuple[Squad, ...]:
        _task_id(task_id)
        ids = tuple(squad_ids)
        if not ids or len(set(ids)) != len(ids):
            raise ValueError("a task claim needs distinct squad ids")
        states = [self._owned_squad(actor, squad_id) for squad_id in ids]
        for state in states:
            if state.task_id not in {None, task_id}:
                raise ValueError(f"squad {state.squad_id} is already occupied by {state.task_id}")
        for state in states:
            state.task_id = task_id
        return tuple(self._view(state) for state in states)

    def release_task(self, task_id: str) -> tuple[str, ...]:
        _task_id(task_id)
        released: list[str] = []
        for state in self._squads.values():
            if state.task_id == task_id:
                state.task_id = None
                released.append(state.squad_id)
        return tuple(released)

    def get_squad(self, squad_id: str) -> Squad | None:
        state = self._squads.get(squad_id)
        return self._view(state) if state else None

    def squad_of(self, unit_id: UnitId) -> str | None:
        return self._assignments.get(unit_id)

    def task_squads(self, task_id: str) -> tuple[Squad, ...]:
        return tuple(self._view(state) for state in self._squads.values() if state.task_id == task_id)

    def members(self, squad_id: str) -> tuple[UnitId, ...]:
        state = self._squads.get(squad_id)
        if state is None:
            raise KeyError(f"unknown squad: {squad_id}")
        return tuple(sorted(state.members, key=str))

    def unit_type(self, unit_id: UnitId) -> str | None:
        return self._unit_types.get(unit_id)

    def _next_squad(self, unit_type: str) -> _SquadState | None:
        candidates = sorted(self._squads.values(), key=lambda state: (-state.priority, state.squad_id))
        for state in candidates:
            if self._deficit(state, unit_type) > 0:
                return state
        return None

    def _deficit(self, state: _SquadState, unit_type: str) -> int:
        current = sum(self._unit_types.get(unit) == unit_type for unit in state.members)
        return max(0, state.composition.get(unit_type, 0) - current)

    def _new_squad_id(self, actor: Role) -> str:
        number = self._next_numbers[actor]
        prefix = _PREFIXES[actor]
        squad_id = f"{prefix}{number}"
        while squad_id in self._used_squad_ids:
            number += 1
            squad_id = f"{prefix}{number}"
        self._next_numbers[actor] = number + 1
        return squad_id

    def _owned_squad(self, actor: Role, squad_id: str) -> _SquadState:
        self._middle(actor)
        state = self._squads.get(squad_id)
        if state is None:
            raise KeyError(f"unknown squad: {squad_id}")
        if state.owner is not actor:
            raise PermissionError(f"{actor.value} does not own squad {squad_id}")
        return state

    @staticmethod
    def _middle(actor: Role) -> None:
        if actor not in _MIDDLE_ROLES:
            raise PermissionError("only a middle-layer role may change unit ownership or compositions")

    def _release(self, unit_id: UnitId, state: _SquadState) -> None:
        state.members.discard(unit_id)
        self._assignments.pop(unit_id, None)

    @staticmethod
    def _view(state: _SquadState) -> Squad:
        return Squad(
            state.squad_id,
            state.owner,
            MappingProxyType(dict(state.composition)),
            state.priority,
            tuple(sorted(state.members, key=str)),
            state.task_id,
        )


UnitRoster = Roster
