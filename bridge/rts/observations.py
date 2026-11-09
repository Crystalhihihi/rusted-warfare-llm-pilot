from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

from .contracts import GridPoint, Role


@dataclass(frozen=True, slots=True)
class UnitObservation:
    unit_id: int
    type: str
    domain: str
    point: GridPoint
    hp: int
    max_hp: int
    building: bool = False
    progress: float = 1.0
    action: str = "idle"
    footprint: tuple[int, int, int, int] | None = None
    delegated: bool = False
    available_actions: tuple[str, ...] = ()
    production_queue: tuple[Mapping[str, Any], ...] = ()
    action_details: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        for field_name in ("production_queue", "action_details"):
            values = getattr(self, field_name)
            if not isinstance(values, tuple) or any(not isinstance(item, Mapping) for item in values):
                raise ValueError(f"{field_name} must contain objects")
            object.__setattr__(self, field_name, tuple(
                MappingProxyType(dict(item)) for item in values
            ))
        if self.unit_id <= 0 or not self.type or self.domain not in {"land", "build", "air", "navy", "unknown"}:
            raise ValueError("invalid unit identity or domain")
        if self.hp < 0 or self.max_hp <= 0 or self.hp > self.max_hp:
            raise ValueError("invalid unit hp")
        if not 0.0 <= self.progress <= 1.0:
            raise ValueError("invalid construction progress")
        if type(self.delegated) is not bool:
            raise ValueError("delegated must be boolean")
        if not isinstance(self.available_actions, tuple) or any(
            not isinstance(action, str) or not action for action in self.available_actions
        ) or len(set(self.available_actions)) != len(self.available_actions):
            raise ValueError("available actions must be unique non-empty strings")
        if self.footprint is not None and (
            not isinstance(self.footprint, tuple)
            or len(self.footprint) != 4
            or any(type(value) is not int for value in self.footprint)
            or self.footprint[0] < 1
            or self.footprint[1] < 1
        ):
            raise ValueError("invalid building footprint")

    def summary(self) -> dict[str, Any]:
        footprint = "unknown"
        if self.footprint is not None:
            width, height, offset_x, offset_y = self.footprint
            footprint = {"w": width, "h": height, "ox": offset_x, "oy": offset_y}
        return {
            "id": self.unit_id,
            "type": self.type,
            "domain": self.domain,
            "grid": self.point.as_list(),
            "hp": [self.hp, self.max_hp],
            "building": self.building,
            "progress": round(self.progress, 3),
            "action": self.action,
            "footprint": footprint,
            "delegated": self.delegated,
            "available_actions": list(self.available_actions),
            "production_queue": [dict(item) for item in self.production_queue],
            "action_details": [dict(item) for item in self.action_details],
        }


@dataclass(frozen=True, slots=True)
class Observation:
    match_id: str
    seq: int
    game_s: int
    map_version: int
    own: tuple[UnitObservation, ...] = ()
    enemies: tuple[UnitObservation, ...] = ()
    funds: int = 0
    income: int | None = None

    def __post_init__(self) -> None:
        if not self.match_id or self.seq < 0 or self.game_s < 0 or self.map_version < 0:
            raise ValueError("invalid observation version")
        if self.funds < 0:
            raise ValueError("funds cannot be negative")
        own_ids = [unit.unit_id for unit in self.own]
        enemy_ids = [unit.unit_id for unit in self.enemies]
        if len(set(own_ids)) != len(own_ids) or len(set(enemy_ids)) != len(enemy_ids):
            raise ValueError("duplicate unit ids")
        if set(own_ids) & set(enemy_ids):
            raise ValueError("a unit cannot be both own and enemy")


@dataclass(frozen=True, slots=True)
class IngestResult:
    accepted: bool
    reason: str
    reset: bool = False


@dataclass(slots=True)
class ObservationStore:
    latest: Observation | None = None
    previous: Observation | None = None
    generation: int = 0
    rejections: list[str] = field(default_factory=list)

    def ingest(self, observation: Observation) -> IngestResult:
        current = self.latest
        if current is None:
            self.generation = 1
            self.latest = observation
            return IngestResult(True, "initial", reset=True)
        if observation.match_id != current.match_id:
            self.previous = None
            self.latest = observation
            self.generation += 1
            return IngestResult(True, "new_match", reset=True)
        if observation.map_version != current.map_version:
            self._reject("map_version_changed_without_match_id")
            return IngestResult(False, "map_version_changed_without_match_id")
        if observation.seq <= current.seq:
            self._reject("stale_or_duplicate_seq")
            return IngestResult(False, "stale_or_duplicate_seq")
        if observation.game_s < current.game_s:
            self._reject("game_time_went_backwards")
            return IngestResult(False, "game_time_went_backwards")
        self.previous = current
        self.latest = observation
        return IngestResult(True, "accepted")

    def _reject(self, reason: str) -> None:
        self.rejections.append(reason)
        del self.rejections[:-50]

    def commander_summary(self) -> dict[str, Any] | None:
        current = self.latest
        if current is None:
            return None
        return {
            "match_id": current.match_id,
            "generation": self.generation,
            "seq": current.seq,
            "game_s": current.game_s,
            "map_version": current.map_version,
            "funds": current.funds,
            "income": current.income,
            "own_by_type": _counts(current.own),
            "visible_enemies_by_type": _counts(current.enemies),
            "changes": self.changes(),
        }

    def middle_summary(self, role: Role) -> dict[str, Any] | None:
        current = self.latest
        if current is None:
            return None
        if role not in {Role.LAND, Role.BUILD, Role.AIR, Role.NAVY}:
            raise ValueError("invalid middle role")
        own = [unit.summary() for unit in current.own if unit.domain == role.value]
        facilities = [
            unit.summary() for unit in current.own
            if unit.building and unit.progress >= 1.0
            and any(action.startswith("u_") for action in unit.available_actions)
        ]
        return {
            "match_id": current.match_id,
            "seq": current.seq,
            "game_s": current.game_s,
            "map_version": current.map_version,
            "funds": current.funds,
            "income": current.income,
            "own": own,
            "production_facilities": facilities,
            "visible_enemies": [unit.summary() for unit in current.enemies],
            "changes": self.changes(),
        }

    def fast_summary(self, squad_members: set[int], enemy_radius: int = 80) -> dict[str, Any] | None:
        current = self.latest
        if current is None:
            return None
        if enemy_radius <= 0:
            raise ValueError("enemy_radius must be positive")
        members = [unit for unit in current.own if unit.unit_id in squad_members]
        if not members:
            return {
                "match_id": current.match_id,
                "seq": current.seq,
                "game_s": current.game_s,
                "own": [],
                "visible_enemies": [],
                "warning": "no_owned_squad_members",
            }
        cx = sum(unit.point.x for unit in members) / len(members)
        cy = sum(unit.point.y for unit in members) / len(members)
        nearby = [
            unit for unit in current.enemies
            if math.hypot(unit.point.x - cx, unit.point.y - cy) <= enemy_radius
        ]
        return {
            "match_id": current.match_id,
            "seq": current.seq,
            "game_s": current.game_s,
            "own": [unit.summary() for unit in members],
            "visible_enemies": [unit.summary() for unit in nearby],
        }

    def changes(self) -> dict[str, Any]:
        if self.latest is None or self.previous is None:
            return {"new": [], "lost": [], "enemy_new": [], "enemy_gone": []}
        before = self.previous
        current = self.latest
        before_own = {unit.unit_id: unit for unit in before.own}
        current_own = {unit.unit_id: unit for unit in current.own}
        before_enemy = {unit.unit_id: unit for unit in before.enemies}
        current_enemy = {unit.unit_id: unit for unit in current.enemies}
        return {
            "new": sorted(current_own.keys() - before_own.keys()),
            "lost": sorted(before_own.keys() - current_own.keys()),
            "enemy_new": sorted(current_enemy.keys() - before_enemy.keys()),
            "enemy_gone": sorted(before_enemy.keys() - current_enemy.keys()),
        }


def strategic_terrain(map_data: Mapping[str, Any], base: GridPoint) -> dict[str, Any] | None:
    rows = map_data.get("rows")
    width, height = map_data.get("width"), map_data.get("height")
    if not isinstance(rows, list) or type(width) is not int or type(height) is not int:
        return None
    if len(rows) != height or any(not isinstance(row, str) or len(row) != width for row in rows):
        return None

    def terrain(x: int, y: int) -> str | None:
        cell = rows[y][x]
        if cell == "~":
            return "water"
        if cell in ".=":
            return "land"
        return None

    regions: dict[tuple[int, int], tuple[str, int]] = {}
    sizes: dict[str, list[int]] = {"land": [], "water": []}
    for y in range(height):
        for x in range(width):
            kind = terrain(x, y)
            if kind is None or (x, y) in regions:
                continue
            region_id = len(sizes[kind])
            queue = deque([(x, y)])
            regions[x, y] = (kind, region_id)
            size = 0
            while queue:
                cx, cy = queue.popleft()
                size += 1
                for point in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                    px, py = point
                    if 0 <= px < width and 0 <= py < height and point not in regions and terrain(px, py) == kind:
                        regions[point] = (kind, region_id)
                        queue.append(point)
            sizes[kind].append(size)
    base_region = regions.get((base.x, base.y))
    reachable, beyond = [], []
    for resource in map_data.get("resources", []):
        point = [resource["x"], resource["y"]]
        same = base_region is not None and regions.get((point[0], point[1])) == base_region
        (reachable if same else beyond).append(point)
    water = [
        (abs(x - base.x) + abs(y - base.y), x, y)
        for (x, y), (kind, _) in regions.items() if kind == "water"
    ]
    nearest = min(water) if water else None
    return {
        "map_cells": width * height,
        "land_cells": sum(sizes["land"]),
        "water_cells": sum(sizes["water"]),
        "land_region_count": len(sizes["land"]),
        "water_region_count": len(sizes["water"]),
        "largest_water_region": max(sizes["water"], default=0),
        "base_land_region_cells": sizes[base_region[0]][base_region[1]] if base_region and base_region[0] == "land" else 0,
        "resources_reachable_by_land": reachable,
        "resources_beyond_base_land": beyond,
        "nearest_water": {"cell": [nearest[1], nearest[2]], "distance_cells": nearest[0]} if nearest else None,
        "note": "Terrain connectivity only; no safety or enemy position is inferred. The model chooses the strategy.",
    }


def local_terrain(map_data: Mapping[str, Any], units: tuple[UnitObservation, ...], radius: int = 20) -> dict[str, Any] | None:
    rows = map_data.get("rows")
    width, height = map_data.get("width"), map_data.get("height")
    if not isinstance(rows, list) or type(width) is not int or type(height) is not int:
        return None
    centers = [unit.point for unit in units if not unit.building] or [unit.point for unit in units]
    if not centers:
        return None
    center_x = sorted(point.x for point in centers)[len(centers) // 2]
    center_y = sorted(point.y for point in centers)[len(centers) // 2]
    left = max(0, min(width - 1, center_x - radius))
    top = max(0, min(height - 1, center_y - radius))
    right = min(width, left + radius * 2 + 1)
    bottom = min(height, top + radius * 2 + 1)
    left = max(0, right - radius * 2 - 1)
    top = max(0, bottom - radius * 2 - 1)
    return {
        "origin": [left, top],
        "rows": [row[left:right] for row in rows[top:bottom]],
        "legend": map_data.get("legend", {}),
        "note": "Only this exact terrain window is known. Buildings and units are listed separately; outside is unknown.",
    }


def _counts(units: tuple[UnitObservation, ...]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for unit in units:
        counts[unit.type] = counts.get(unit.type, 0) + 1
    return dict(sorted(counts.items()))
