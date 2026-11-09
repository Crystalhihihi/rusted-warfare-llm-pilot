from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .contracts import GridPoint, Role
from .persistence import append_jsonl


@dataclass(frozen=True, slots=True)
class ActionEvent:
    match_id: str
    seq: int
    game_s: int
    actor: Role
    kind: str
    task_id: str
    text: str
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    location: GridPoint | None = None
    squad_ids: tuple[str, ...] = ()
    audience: tuple[Role, ...] = ()
    detail: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.match_id or not self.kind or not self.task_id or not self.text:
            raise ValueError("match, kind, task and text are required")
        if self.seq < 0 or self.game_s < 0:
            raise ValueError("invalid event version")
        if self.actor == Role.SYSTEM and self.kind in {"decision", "task"}:
            raise ValueError("system cannot originate model decisions")

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "match_id": self.match_id,
            "seq": self.seq,
            "game_s": self.game_s,
            "actor": self.actor.value,
            "kind": self.kind,
            "task_id": self.task_id,
            "text": self.text,
            "location": self.location.as_list() if self.location else None,
            "squad_ids": list(self.squad_ids),
            "audience": [role.value for role in self.audience],
            "detail": self.detail,
        }

    def summary(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "seq": self.seq,
            "game_s": self.game_s,
            "actor": self.actor.value,
            "kind": self.kind,
            "task_id": self.task_id,
            "text": self.text,
            "location": self.location.as_list() if self.location else None,
            "squad_ids": list(self.squad_ids),
        }


class ActionJournal:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else None
        self.events: list[ActionEvent] = []
        self._ids: set[str] = set()

    def publish(self, event: ActionEvent) -> None:
        if event.event_id in self._ids:
            return
        self._ids.add(event.event_id)
        self.events.append(event)
        if self.path:
            append_jsonl(self.path, event.as_dict())

    def for_role(self, role: Role, limit: int = 50) -> list[dict[str, Any]]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        if role == Role.COMMANDER:
            visible = self.events
        else:
            visible = [
                event for event in self.events
                if event.actor == role or role in event.audience
            ]
        return [event.summary() for event in visible[-limit:]]

    def for_squads(self, squad_ids: set[str], limit: int = 20) -> list[dict[str, Any]]:
        visible = [
            event for event in self.events
            if squad_ids.intersection(event.squad_ids)
        ]
        return [event.summary() for event in visible[-limit:]]

    def task_timeline(self, task_id: str) -> list[dict[str, Any]]:
        return [
            event.summary() for event in self.events
            if event.task_id == task_id
        ]
