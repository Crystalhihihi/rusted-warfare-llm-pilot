from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Role(str, Enum):
    SYSTEM = "system"
    COMMANDER = "commander"
    LAND = "land"
    BUILD = "build"
    AIR = "air"
    NAVY = "navy"
    FAST = "fast"


class TaskStatus(str, Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    RUNNING = "running"
    PARTIAL = "partial"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ReceiptStage(str, Enum):
    RECEIVED = "received"
    ACCEPTED = "accepted"
    STARTED = "started"
    PARTIAL = "partial"
    DONE = "done"
    FAILED = "failed"

    @property
    def terminal(self) -> bool:
        return self in {ReceiptStage.DONE, ReceiptStage.FAILED}


class Urgency(str, Enum):
    NORMAL = "normal"
    URGENT = "urgent"


@dataclass(frozen=True, slots=True)
class GridPoint:
    x: int
    y: int

    def __post_init__(self) -> None:
        if type(self.x) is not int or type(self.y) is not int:
            raise ValueError("grid coordinates must be integers")
        if self.x < 0 or self.y < 0:
            raise ValueError("grid coordinates must be non-negative")

    @classmethod
    def from_value(cls, value: Any) -> GridPoint:
        if isinstance(value, cls):
            return value
        if isinstance(value, dict):
            return cls(value["x"], value["y"])
        if isinstance(value, (list, tuple)) and len(value) == 2:
            return cls(value[0], value[1])
        raise ValueError("expected [x, y] grid coordinates")

    def as_list(self) -> list[int]:
        return [self.x, self.y]


@dataclass(frozen=True, slots=True)
class GridArea:
    left: int
    top: int
    right: int
    bottom: int

    def __post_init__(self) -> None:
        values = (self.left, self.top, self.right, self.bottom)
        if any(type(v) is not int or v < 0 for v in values):
            raise ValueError("area coordinates must be non-negative integers")
        if self.right < self.left or self.bottom < self.top:
            raise ValueError("invalid area bounds")

    def contains(self, point: GridPoint) -> bool:
        return self.left <= point.x <= self.right and self.top <= point.y <= self.bottom


@dataclass(frozen=True, slots=True)
class Predicate:
    name: str
    args: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.name or any(not str(arg) for arg in self.args):
            raise ValueError("predicate name and arguments are required")

    @classmethod
    def from_value(cls, value: Any) -> Predicate:
        if isinstance(value, cls):
            return value
        if isinstance(value, dict):
            return cls(str(value["name"]), tuple(str(v) for v in value.get("args", ())))
        raise ValueError("predicate must be an object")


@dataclass(frozen=True, slots=True)
class Task:
    task_id: str
    issuer: Role
    assignee: Role
    created_game_s: int
    start_game_s: int
    due_game_s: int
    target: GridPoint
    area: GridArea
    success: tuple[Predicate, ...]
    failure: tuple[Predicate, ...] = ()
    squad_ids: tuple[str, ...] = ()
    base_seq: int = 0
    map_version: int = 0
    revision: int = 1
    autonomous: bool = True
    kind: str = "general"
    fast_enabled: bool = False
    status: TaskStatus = field(default=TaskStatus.PENDING, compare=False)

    def __post_init__(self) -> None:
        if not self.task_id:
            raise ValueError("task_id is required")
        if self.issuer == Role.FAST or self.assignee in {Role.SYSTEM, Role.FAST, Role.COMMANDER}:
            raise ValueError("invalid task roles")
        if min(self.created_game_s, self.start_game_s, self.due_game_s) < 0:
            raise ValueError("game time must be non-negative")
        if not self.created_game_s <= self.start_game_s <= self.due_game_s:
            raise ValueError("invalid task time window")
        if not self.area.contains(self.target):
            raise ValueError("target must be inside the allowed area")
        if not self.success:
            raise ValueError("success conditions are required")
        if self.base_seq < 0 or self.map_version < 0 or self.revision < 1:
            raise ValueError("invalid task version")
        if len(set(self.squad_ids)) != len(self.squad_ids):
            raise ValueError("duplicate squad ids")
        if not self.kind or type(self.fast_enabled) is not bool:
            raise ValueError("invalid task kind or fast permission")
        if self.fast_enabled and self.kind != "combat":
            raise ValueError("fast execution requires an explicit combat task")

    def editable_copy(self, **changes: Any) -> Task:
        values = {
            "task_id": self.task_id,
            "issuer": self.issuer,
            "assignee": self.assignee,
            "created_game_s": self.created_game_s,
            "start_game_s": self.start_game_s,
            "due_game_s": self.due_game_s,
            "target": self.target,
            "area": self.area,
            "success": self.success,
            "failure": self.failure,
            "squad_ids": self.squad_ids,
            "base_seq": self.base_seq,
            "map_version": self.map_version,
            "revision": self.revision + 1,
            "autonomous": self.autonomous,
            "kind": self.kind,
            "fast_enabled": self.fast_enabled,
            "status": self.status,
        }
        values.update(changes)
        values["revision"] = max(self.revision + 1, values.get("revision", 1))
        return Task(**values)


@dataclass(frozen=True, slots=True)
class Command:
    request_id: str
    task_id: str
    actor: Role
    verb: str
    created_game_s: int
    valid_until_s: int
    base_seq: int
    payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.request_id or not self.task_id or not self.verb:
            raise ValueError("request_id, task_id and verb are required")
        if self.actor == Role.SYSTEM:
            raise ValueError("commands must originate from an authorized model role")
        if self.created_game_s < 0 or self.valid_until_s < self.created_game_s:
            raise ValueError("invalid command validity window")
        if self.base_seq < 0:
            raise ValueError("base_seq must be non-negative")

    def expired(self, game_s: int) -> bool:
        return game_s > self.valid_until_s


@dataclass(frozen=True, slots=True)
class Receipt:
    request_id: str
    stage: ReceiptStage
    game_s: int
    accepted_count: int = 0
    detail: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.request_id or self.game_s < 0 or self.accepted_count < 0:
            raise ValueError("invalid receipt")
        if self.stage == ReceiptStage.DONE and self.accepted_count == 0:
            raise ValueError("zero accepted actions cannot be done")
        if self.stage in {ReceiptStage.RECEIVED, ReceiptStage.FAILED}:
            return
        if self.accepted_count == 0 and self.stage != ReceiptStage.FAILED:
            raise ValueError("non-failed receipts require an accepted action")


@dataclass(frozen=True, slots=True)
class InboxMessage:
    message_id: str
    sender: Role
    recipient: Role
    task_id: str
    game_s: int
    valid_until_s: int
    text: str
    urgency: Urgency = Urgency.NORMAL
    location: GridPoint | None = None
    delivered: bool = field(default=False, compare=False)

    def __post_init__(self) -> None:
        if not self.message_id or not self.task_id or not self.text:
            raise ValueError("message id, task and text are required")
        if self.sender == self.recipient:
            raise ValueError("sender and recipient must differ")
        if self.game_s < 0 or self.valid_until_s < self.game_s:
            raise ValueError("invalid message validity window")

    def expired(self, game_s: int) -> bool:
        return game_s > self.valid_until_s
