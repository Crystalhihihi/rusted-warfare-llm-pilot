from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping

from .contracts import GridArea, GridPoint, Predicate, Receipt, ReceiptStage, Role, Task, TaskStatus


@dataclass(frozen=True, slots=True)
class TaskError:
    message: str
    source: str = "<memory>"
    task_id: str | None = None

    def __str__(self) -> str:
        task = f" task={self.task_id}" if self.task_id else ""
        return f"{self.source}{task}: {self.message}"


@dataclass(frozen=True, slots=True)
class TaskLoadReport:
    loaded: tuple[Task, ...] = ()
    errors: tuple[TaskError, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def accepted(self) -> tuple[Task, ...]:
        return self.loaded


@dataclass(frozen=True, slots=True)
class TaskTickReport:
    changed: tuple[Task, ...] = ()
    errors: tuple[TaskError, ...] = ()


@dataclass(slots=True)
class _TaskState:
    task: Task
    start_when: tuple[Predicate, ...]
    started_tick: int | None = None


_TASK_FIELDS = {
    "task_id",
    "issuer",
    "assignee",
    "created_game_s",
    "start_game_s",
    "due_game_s",
    "target",
    "area",
    "success",
    "failure",
    "squad_ids",
    "base_seq",
    "map_version",
    "revision",
    "autonomous",
    "kind",
    "fast_enabled",
    "status",
    "start_when",
}
_REQUIRED_FIELDS = {
    "task_id",
    "issuer",
    "assignee",
    "created_game_s",
    "start_game_s",
    "due_game_s",
    "target",
    "area",
    "success",
    "base_seq",
    "map_version",
}
_TERMINAL = {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED}


def _integer(value: Any, name: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _point(value: Any) -> GridPoint:
    if isinstance(value, GridPoint):
        return value
    if isinstance(value, dict):
        if set(value) != {"x", "y"}:
            raise ValueError("target must contain only x and y")
        return GridPoint(_integer(value["x"], "x"), _integer(value["y"], "y"))
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return GridPoint(_integer(value[0], "x"), _integer(value[1], "y"))
    raise ValueError("target must be [x, y] grid coordinates")


def _area(value: Any) -> GridArea:
    if isinstance(value, GridArea):
        return value
    if not isinstance(value, dict) or set(value) != {"left", "top", "right", "bottom"}:
        raise ValueError("area must contain left, top, right and bottom")
    return GridArea(*(_integer(value[key], key) for key in ("left", "top", "right", "bottom")))


def _predicate(value: Any) -> Predicate:
    if isinstance(value, Predicate):
        return value
    if not isinstance(value, dict) or not set(value) <= {"name", "args"}:
        raise ValueError("predicate must contain only name and args")
    name = value.get("name")
    args = value.get("args", [])
    if not isinstance(name, str) or not name.strip():
        raise ValueError("predicate name must be a non-empty string")
    if not isinstance(args, (list, tuple)):
        raise ValueError("predicate args must be an array")
    normalized: list[str] = []
    for arg in args:
        if isinstance(arg, bool) or not isinstance(arg, (str, int, float)) or not str(arg):
            raise ValueError("predicate arguments must be scalar values")
        normalized.append(str(arg))
    return Predicate(name, tuple(normalized))


def _predicates(value: Any, name: str, required: bool = False) -> tuple[Predicate, ...]:
    if not isinstance(value, (list, tuple)) or (required and not value):
        raise ValueError(f"{name} must be a non-empty predicate array" if required else f"{name} must be a predicate array")
    return tuple(_predicate(item) for item in value)


def _role(value: Any, name: str) -> Role:
    if isinstance(value, Role):
        return value
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a role")
    try:
        return Role(value)
    except ValueError as exc:
        raise ValueError(f"unknown {name} role: {value}") from exc


def parse_task(value: Any) -> tuple[Task, tuple[Predicate, ...]]:
    if not isinstance(value, dict):
        raise ValueError("task must be an object")
    unknown = set(value) - _TASK_FIELDS
    if unknown:
        raise ValueError(f"unknown task fields: {', '.join(sorted(unknown))}")
    missing = _REQUIRED_FIELDS - set(value)
    if missing:
        raise ValueError(f"missing task fields: {', '.join(sorted(missing))}")
    task_id = value["task_id"]
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("task_id must be a non-empty string")
    if value.get("status", TaskStatus.PENDING.value) not in {TaskStatus.PENDING, TaskStatus.PENDING.value}:
        raise ValueError("loaded tasks must have pending status")
    success = _predicates(value["success"], "success", required=True)
    failure = _predicates(value.get("failure", []), "failure")
    start_when = _predicates(value.get("start_when", []), "start_when")
    if set(start_when) & set(success):
        raise ValueError("start_when and success must not share a predicate")
    if set(failure) & set(success):
        raise ValueError("failure and success must not share a predicate")
    squad_ids = value.get("squad_ids", [])
    if not isinstance(squad_ids, (list, tuple)) or any(not isinstance(item, str) or not item for item in squad_ids):
        raise ValueError("squad_ids must be an array of non-empty strings")
    autonomous = value.get("autonomous", True)
    if type(autonomous) is not bool:
        raise ValueError("autonomous must be boolean")
    task = Task(
        task_id=task_id,
        issuer=_role(value["issuer"], "issuer"),
        assignee=_role(value["assignee"], "assignee"),
        created_game_s=_integer(value["created_game_s"], "created_game_s"),
        start_game_s=_integer(value["start_game_s"], "start_game_s"),
        due_game_s=_integer(value["due_game_s"], "due_game_s"),
        target=_point(value["target"]),
        area=_area(value["area"]),
        success=success,
        failure=failure,
        squad_ids=tuple(squad_ids),
        base_seq=_integer(value["base_seq"], "base_seq"),
        map_version=_integer(value["map_version"], "map_version"),
        revision=_integer(value.get("revision", 1), "revision", minimum=1),
        autonomous=autonomous,
        kind=value.get("kind", "general"),
        fast_enabled=value.get("fast_enabled", False),
    )
    return task, start_when


class TaskManager:
    def __init__(self, roster: Any = None) -> None:
        self._states: dict[str, _TaskState] = {}
        self._errors: list[TaskError] = []
        self._roster = roster
        self._tick_id = 0

    @property
    def tasks(self) -> Mapping[str, Task]:
        return MappingProxyType({key: state.task for key, state in self._states.items()})

    @property
    def errors(self) -> tuple[TaskError, ...]:
        return tuple(self._errors)

    def get(self, task_id: str) -> Task | None:
        state = self._states.get(task_id)
        return state.task if state else None

    def start_conditions(self, task_id: str) -> tuple[Predicate, ...]:
        state = self._states.get(task_id)
        return state.start_when if state else ()

    def load(
        self,
        payload: Any,
        *,
        source: str = "<memory>",
        current_base_seq: int | None = None,
        current_map_version: int | None = None,
    ) -> TaskLoadReport:
        try:
            value = self._decode(payload)
            items = self._items(value)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
            return self._load_error(source, str(exc))
        loaded: list[Task] = []
        errors: list[TaskError] = []
        for index, item in enumerate(items):
            task_id = item.get("task_id") if isinstance(item, dict) else None
            item_source = f"{source}[{index}]"
            try:
                task, start_when = parse_task(item)
                self._check_basis(task, current_base_seq, current_map_version)
                self._install(task, start_when)
            except (KeyError, TypeError, ValueError) as exc:
                error = TaskError(str(exc), item_source, task_id if isinstance(task_id, str) else None)
                errors.append(error)
                self._errors.append(error)
            else:
                loaded.append(task)
        return TaskLoadReport(tuple(loaded), tuple(errors))

    def load_file(
        self,
        path: str | Path,
        *,
        current_base_seq: int | None = None,
        current_map_version: int | None = None,
    ) -> TaskLoadReport:
        file_path = Path(path)
        try:
            payload = file_path.read_bytes()
        except OSError as exc:
            return self._load_error(str(file_path), str(exc))
        return self.load(
            payload,
            source=str(file_path),
            current_base_seq=current_base_seq,
            current_map_version=current_map_version,
        )

    def load_directory(
        self,
        directory: str | Path,
        *,
        current_base_seq: int | None = None,
        current_map_version: int | None = None,
    ) -> TaskLoadReport:
        try:
            paths = sorted(Path(directory).glob("*.json"))
        except OSError as exc:
            return self._load_error(str(directory), str(exc))
        loaded: list[Task] = []
        errors: list[TaskError] = []
        for path in paths:
            report = self.load_file(
                path,
                current_base_seq=current_base_seq,
                current_map_version=current_map_version,
            )
            loaded.extend(report.loaded)
            errors.extend(report.errors)
        return TaskLoadReport(tuple(loaded), tuple(errors))

    def update(
        self,
        task_id: str,
        *,
        actor: Role,
        expected_revision: int,
        current_base_seq: int | None = None,
        current_map_version: int | None = None,
        **changes: Any,
    ) -> Task:
        state = self._states.get(task_id)
        if state is None:
            raise KeyError(f"unknown task: {task_id}")
        task = state.task
        self._authorize(task, actor)
        if task.status in _TERMINAL:
            raise ValueError("terminal tasks cannot be updated")
        if expected_revision != task.revision:
            raise ValueError(f"stale task revision: expected {task.revision}, got {expected_revision}")
        if not changes:
            raise ValueError("no task changes supplied")
        forbidden = {"task_id", "status", "revision"} & set(changes)
        if forbidden:
            raise ValueError(f"fields must use their dedicated update path: {', '.join(sorted(forbidden))}")
        start_when = changes.pop("start_when", state.start_when) if "start_when" in changes else state.start_when
        raw = self._raw_task(task)
        raw.update(changes)
        raw["revision"] = task.revision + 1
        raw["start_when"] = list(start_when)
        revised, revised_start = parse_task(raw)
        self._check_basis(revised, current_base_seq, current_map_version)
        self._install(revised, revised_start)
        return revised

    def cancel(self, task_id: str, *, actor: Role, game_s: int) -> Task:
        state = self._states.get(task_id)
        if state is None:
            raise KeyError(f"unknown task: {task_id}")
        self._authorize(state.task, actor)
        _integer(game_s, "game_s")
        if state.task.status in _TERMINAL:
            self._release_task(task_id)
            return state.task
        return self._transition(state, TaskStatus.CANCELLED)

    def tick(
        self,
        world: Any,
        game_s: int,
        evaluate: Callable[[Predicate, Any], bool],
        on_start: Callable[[Task], Any] | None = None,
    ) -> TaskTickReport:
        _integer(game_s, "game_s")
        self._tick_id += 1
        changed: list[Task] = []
        errors: list[TaskError] = []
        for task_id, state in list(self._states.items()):
            task = state.task
            if task.status in _TERMINAL:
                continue
            try:
                if game_s > task.due_game_s:
                    changed.append(self._transition(state, TaskStatus.FAILED))
                elif task.status in {TaskStatus.PENDING, TaskStatus.ACCEPTED}:
                    started = self._start(state, world, game_s, evaluate, on_start)
                    if started is not None:
                        changed.append(started)
                elif task.status is TaskStatus.RUNNING and state.started_tick != self._tick_id:
                    completed = self._observe(state, world, evaluate)
                    if completed is not None:
                        changed.append(completed)
            except Exception as exc:
                error = TaskError(f"task tick isolated error: {exc}", "<tick>", task_id)
                errors.append(error)
                self._errors.append(error)
        return TaskTickReport(tuple(changed), tuple(errors))

    def _start(
        self,
        state: _TaskState,
        world: Any,
        game_s: int,
        evaluate: Callable[[Predicate, Any], bool],
        on_start: Callable[[Task], Any] | None,
    ) -> Task | None:
        task = state.task
        if game_s < task.start_game_s:
            return None
        if task.status is TaskStatus.PENDING:
            for predicate in state.start_when:
                if not self._checked_evaluation(evaluate, predicate, world):
                    return None
            if self._roster is not None and task.squad_ids:
                self._roster.claim_task(task.task_id, task.squad_ids, actor=task.assignee)
            state.task = replace(task, status=TaskStatus.ACCEPTED)
            task = state.task
        result = on_start(task) if on_start is not None else True
        if result is False or isinstance(result, Receipt) and result.stage in {ReceiptStage.RECEIVED, ReceiptStage.FAILED}:
            return task
        state.task = replace(task, status=TaskStatus.RUNNING)
        state.started_tick = self._tick_id
        return state.task

    def _observe(
        self,
        state: _TaskState,
        world: Any,
        evaluate: Callable[[Predicate, Any], bool],
    ) -> Task | None:
        for predicate in state.task.failure:
            if self._checked_evaluation(evaluate, predicate, world):
                return self._transition(state, TaskStatus.FAILED)
        for predicate in state.task.success:
            if not self._checked_evaluation(evaluate, predicate, world):
                return None
        return self._transition(state, TaskStatus.DONE)

    @staticmethod
    def _checked_evaluation(
        evaluate: Callable[[Predicate, Any], bool],
        predicate: Predicate,
        world: Any,
    ) -> bool:
        result = evaluate(predicate, world)
        if type(result) is not bool:
            raise ValueError(f"predicate {predicate.name} did not return a boolean")
        return result

    def _transition(self, state: _TaskState, status: TaskStatus) -> Task:
        state.task = replace(state.task, status=status)
        if status in _TERMINAL:
            self._release_task(state.task.task_id)
        return state.task

    def _release_task(self, task_id: str) -> None:
        if self._roster is not None:
            self._roster.release_task(task_id)

    def _install(self, task: Task, start_when: tuple[Predicate, ...]) -> None:
        previous = self._states.get(task.task_id)
        if previous is not None:
            if previous.task.status in _TERMINAL:
                raise ValueError("terminal tasks cannot be replaced")
            if task.revision <= previous.task.revision:
                raise ValueError(
                    f"task revision must increase: current {previous.task.revision}, got {task.revision}"
                )
            if task.base_seq < previous.task.base_seq or task.map_version < previous.task.map_version:
                raise ValueError("task update uses an older battle or map basis")
            self._release_task(task.task_id)
        self._states[task.task_id] = _TaskState(task, start_when)

    @staticmethod
    def _check_basis(
        task: Task,
        current_base_seq: int | None,
        current_map_version: int | None,
    ) -> None:
        if current_base_seq is not None and task.base_seq != current_base_seq:
            raise ValueError(f"stale base_seq: expected {current_base_seq}, got {task.base_seq}")
        if current_map_version is not None and task.map_version != current_map_version:
            raise ValueError(f"stale map_version: expected {current_map_version}, got {task.map_version}")

    @staticmethod
    def _authorize(task: Task, actor: Role) -> None:
        if actor not in {task.issuer, task.assignee} or actor in {Role.SYSTEM, Role.FAST}:
            raise PermissionError("only the task issuer or middle-layer assignee may change it")

    @staticmethod
    def _decode(payload: Any) -> Any:
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8")
        if isinstance(payload, str):
            return json.loads(payload)
        return payload

    @staticmethod
    def _items(value: Any) -> Iterable[Any]:
        if isinstance(value, list):
            return value
        if isinstance(value, dict) and "tasks" in value:
            if set(value) != {"tasks"} or not isinstance(value["tasks"], list):
                raise ValueError("task collection must contain only a tasks array")
            return value["tasks"]
        if isinstance(value, dict):
            return [value]
        raise ValueError("task payload must be an object, an array, or a tasks collection")

    def _load_error(self, source: str, message: str) -> TaskLoadReport:
        error = TaskError(message, source)
        self._errors.append(error)
        return TaskLoadReport(errors=(error,))

    @staticmethod
    def _raw_task(task: Task) -> dict[str, Any]:
        return {
            "task_id": task.task_id,
            "issuer": task.issuer,
            "assignee": task.assignee,
            "created_game_s": task.created_game_s,
            "start_game_s": task.start_game_s,
            "due_game_s": task.due_game_s,
            "target": task.target,
            "area": task.area,
            "success": list(task.success),
            "failure": list(task.failure),
            "squad_ids": list(task.squad_ids),
            "base_seq": task.base_seq,
            "map_version": task.map_version,
            "revision": task.revision,
            "autonomous": task.autonomous,
            "kind": task.kind,
            "fast_enabled": task.fast_enabled,
        }


TaskRegistry = TaskManager
