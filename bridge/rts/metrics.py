from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .contracts import Role


@dataclass(frozen=True, slots=True)
class TimedMark:
    stage: str
    wall_s: float
    game_s: int


@dataclass(slots=True)
class DecisionAttempt:
    role: Role
    base_seq: int
    observed_game_s: int
    attempt_id: str
    marks: list[TimedMark] = field(default_factory=list)
    usage: dict[str, int | float | str] = field(default_factory=dict)

    def mark(self, name: str) -> TimedMark:
        if not self.marks:
            raise ValueError("observation mark is required")
        return self.marks[-1]

    @property
    def decision_ms(self) -> int | None:
        return self._between("model_start", "model_end")

    @property
    def end_to_end_ms(self) -> int | None:
        if self.marks and self.marks[-1].stage in {"done", "failed", "expired"}:
            return round((self.marks[-1].wall_s - self.marks[0].wall_s) * 1000)
        return None

    def _between(self, start: str, end: str) -> int | None:
        first = next((mark for mark in self.marks if mark.stage == start), None)
        last = next((mark for mark in self.marks if mark.stage == end), None)
        if first is None or last is None:
            return None
        return round((last.wall_s - first.wall_s) * 1000)

    def as_dict(self) -> dict:
        return {
            "attempt_id": self.attempt_id,
            "role": self.role.value,
            "base_seq": self.base_seq,
            "observed_game_s": self.observed_game_s,
            "decision_ms": self.decision_ms,
            "end_to_end_ms": self.end_to_end_ms,
            "usage": self.usage,
            "marks": [
                {"stage": mark.stage, "wall_s": mark.wall_s, "game_s": mark.game_s}
                for mark in self.marks
            ],
        }


class LatencyTracker:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock

    def start(self, role: Role, base_seq: int, game_s: int) -> DecisionAttempt:
        if base_seq < 0 or game_s < 0:
            raise ValueError("invalid observation version")
        attempt = DecisionAttempt(role, base_seq, game_s, uuid.uuid4().hex)
        self.mark(attempt, "observed", game_s)
        return attempt

    def mark(self, attempt: DecisionAttempt, stage: str, game_s: int) -> None:
        if not stage:
            raise ValueError("stage is required")
        if game_s < attempt.observed_game_s:
            raise ValueError("mark cannot predate the observation")
        if attempt.marks and attempt.marks[-1].stage in {"done", "failed", "expired"}:
            raise ValueError("attempt is already complete")
        attempt.marks.append(TimedMark(stage, self.clock(), game_s))


class JsonlMetricsSink:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def write(self, attempt: DecisionAttempt) -> None:
        if not attempt.marks or attempt.marks[-1].stage not in {"done", "failed", "expired"}:
            raise ValueError("only completed attempts can be written")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(attempt.as_dict(), ensure_ascii=False) + "\n")
