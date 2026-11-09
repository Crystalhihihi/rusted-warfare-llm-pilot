from __future__ import annotations

import json
import math
from collections import deque
from dataclasses import dataclass, replace
from enum import Enum
from typing import Iterable, Iterator, Sequence

from .contracts import GridArea, GridPoint


class Visibility(str, Enum):
    CURRENT = "current"
    PREVIOUS = "previous"
    NEVER = "never"

    VISIBLE = "current"
    SEEN = "previous"
    UNKNOWN = "never"


@dataclass(frozen=True, slots=True)
class Cell:
    terrain: str = "unknown"
    passable: bool = False
    buildable: bool = False
    visibility: Visibility = Visibility.NEVER
    last_observed_game_s: int | None = None
    enemies: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.terrain:
            raise ValueError("terrain is required")
        if type(self.passable) is not bool or type(self.buildable) is not bool:
            raise ValueError("passable and buildable must be booleans")
        visibility = Visibility(self.visibility)
        object.__setattr__(self, "visibility", visibility)
        enemies = tuple(self.enemies)
        if any(not enemy for enemy in enemies) or len(set(enemies)) != len(enemies):
            raise ValueError("enemy ids must be non-empty and unique within a cell")
        object.__setattr__(self, "enemies", enemies)
        if visibility is Visibility.NEVER:
            if self.last_observed_game_s is not None or enemies:
                raise ValueError("never-observed cells cannot have observations")
        elif type(self.last_observed_game_s) is not int or self.last_observed_game_s < 0:
            raise ValueError("observed cells require a non-negative game second")

    @property
    def known_passable(self) -> bool:
        return self.visibility is not Visibility.NEVER and self.passable

    @property
    def known_buildable(self) -> bool:
        return self.visibility is not Visibility.NEVER and self.buildable

    @property
    def current_enemies(self) -> tuple[str, ...]:
        return self.enemies if self.visibility is Visibility.CURRENT else ()


class GridMap:
    def __init__(
        self,
        width: int,
        height: int,
        cells: Sequence[Sequence[Cell]] | None = None,
    ) -> None:
        if type(width) is not int or type(height) is not int or width < 1 or height < 1:
            raise ValueError("map dimensions must be positive integers")
        self.width = width
        self.height = height
        if cells is None:
            self._cells = [[Cell() for _ in range(width)] for _ in range(height)]
        else:
            if len(cells) != height or any(len(row) != width for row in cells):
                raise ValueError("cell rows must exactly match map dimensions")
            if any(not isinstance(cell, Cell) for row in cells for cell in row):
                raise ValueError("map cells must be Cell instances")
            self._cells = [list(row) for row in cells]

    def in_bounds(self, point: GridPoint) -> bool:
        return 0 <= point.x < self.width and 0 <= point.y < self.height

    def cell(self, point: GridPoint) -> Cell:
        point = GridPoint.from_value(point)
        if not self.in_bounds(point):
            raise ValueError("cell is outside the map")
        return self._cells[point.y][point.x]

    def set_cell(self, point: GridPoint, cell: Cell) -> None:
        point = GridPoint.from_value(point)
        if not self.in_bounds(point):
            raise ValueError("cell is outside the map")
        if not isinstance(cell, Cell):
            raise ValueError("cell must be a Cell instance")
        self._cells[point.y][point.x] = cell

    def observe(
        self,
        point: GridPoint,
        *,
        game_s: int,
        terrain: str,
        passable: bool,
        buildable: bool,
        enemies: Iterable[str] = (),
        visible: bool = True,
    ) -> Cell:
        previous = self.cell(point)
        if previous.last_observed_game_s is not None and game_s < previous.last_observed_game_s:
            raise ValueError("an observation cannot predate the last observation")
        observed = Cell(
            terrain=terrain,
            passable=passable,
            buildable=buildable,
            visibility=Visibility.CURRENT if visible else Visibility.PREVIOUS,
            last_observed_game_s=game_s,
            enemies=tuple(enemies),
        )
        self.set_cell(point, observed)
        return observed

    def set_visible(self, visible_points: Iterable[GridPoint]) -> None:
        visible = {GridPoint.from_value(point) for point in visible_points}
        for point in visible:
            if not self.in_bounds(point):
                raise ValueError("visible cell is outside the map")
            if self.cell(point).last_observed_game_s is None:
                raise ValueError("terrain must be observed before a cell becomes visible")
        for y, row in enumerate(self._cells):
            for x, cell in enumerate(row):
                if cell.last_observed_game_s is None:
                    continue
                point = GridPoint(x, y)
                visibility = Visibility.CURRENT if point in visible else Visibility.PREVIOUS
                if cell.visibility is not visibility:
                    self._cells[y][x] = replace(cell, visibility=visibility)

    def points(self) -> Iterator[GridPoint]:
        for y in range(self.height):
            for x in range(self.width):
                yield GridPoint(x, y)

    def area_points(self, area: GridArea) -> Iterator[GridPoint]:
        self._validate_area(area)
        for y in range(area.top, area.bottom + 1):
            for x in range(area.left, area.right + 1):
                yield GridPoint(x, y)

    def find_route(
        self,
        start: GridPoint,
        destination: GridPoint,
        blocked: Iterable[GridPoint] = (),
    ) -> RouteResult:
        start = GridPoint.from_value(start)
        destination = GridPoint.from_value(destination)
        if not self.in_bounds(start) or not self.in_bounds(destination):
            raise ValueError("route endpoints must be inside the map")
        blocked_cells = {GridPoint.from_value(point) for point in blocked}
        if any(not self.in_bounds(point) for point in blocked_cells):
            raise ValueError("blocked cells must be inside the map")

        endpoint_problem = self._route_endpoint_problem(start, destination, blocked_cells)
        if endpoint_problem is not None:
            reason, point = endpoint_problem
            return RouteResult(False, (), reason, point)
        if start == destination:
            return RouteResult(True, (start,))

        queue = deque([start])
        previous: dict[GridPoint, GridPoint | None] = {start: None}
        while queue:
            point = queue.popleft()
            for neighbor in self._neighbors(point):
                if neighbor in previous or neighbor in blocked_cells:
                    continue
                if not self.cell(neighbor).known_passable:
                    continue
                previous[neighbor] = point
                if neighbor == destination:
                    queue.clear()
                    break
                queue.append(neighbor)

        if destination not in previous:
            return RouteResult(False, (), "unreachable", destination)
        path = []
        point: GridPoint | None = destination
        while point is not None:
            path.append(point)
            point = previous[point]
        path.reverse()
        return RouteResult(True, tuple(path))

    def _route_endpoint_problem(
        self,
        start: GridPoint,
        destination: GridPoint,
        blocked: set[GridPoint],
    ) -> tuple[str, GridPoint] | None:
        for label, point in (("start", start), ("destination", destination)):
            cell = self.cell(point)
            if cell.visibility is Visibility.NEVER:
                return f"{label}_unknown", point
            if not cell.passable:
                return f"{label}_not_passable", point
            if point in blocked:
                return f"{label}_blocked", point
        return None

    def _neighbors(self, point: GridPoint) -> Iterator[GridPoint]:
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            x, y = point.x + dx, point.y + dy
            if 0 <= x < self.width and 0 <= y < self.height:
                yield GridPoint(x, y)

    def _validate_area(self, area: GridArea) -> None:
        if not isinstance(area, GridArea):
            raise ValueError("area must be a GridArea")
        if not self.in_bounds(GridPoint(area.left, area.top)) or not self.in_bounds(
            GridPoint(area.right, area.bottom)
        ):
            raise ValueError("area is outside the map")


@dataclass(frozen=True, slots=True)
class RouteResult:
    reachable: bool
    path: tuple[GridPoint, ...] = ()
    reason: str | None = None
    blocked_cell: GridPoint | None = None

    def __post_init__(self) -> None:
        if self.reachable:
            if not self.path or self.reason is not None:
                raise ValueError("a reachable route requires a path and no failure reason")
        elif self.path or not self.reason:
            raise ValueError("an unreachable route requires a reason and no path")

    @property
    def steps(self) -> int:
        return len(self.path) - 1 if self.reachable else 0


@dataclass(frozen=True, slots=True)
class PlaceAlias:
    name: str
    target: GridPoint | GridArea

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("alias name is required")
        if isinstance(self.target, GridPoint):
            object.__setattr__(
                self,
                "target",
                GridArea(self.target.x, self.target.y, self.target.x, self.target.y),
            )
        if not isinstance(self.target, GridArea):
            raise ValueError("alias target must be an exact cell or area")

    @property
    def area(self) -> GridArea:
        assert isinstance(self.target, GridArea)
        return self.target

    def as_dict(self) -> dict[str, object]:
        area = self.area
        result: dict[str, object] = {
            "name": self.name,
            "kind": "cell" if area.left == area.right and area.top == area.bottom else "area",
            "area": [area.left, area.top, area.right, area.bottom],
        }
        if result["kind"] == "cell":
            result["cell"] = [area.left, area.top]
        return result


@dataclass(frozen=True, slots=True)
class ReadingVolume:
    characters: int
    lines: int
    cells: int
    places: int


class MapView:
    def __init__(self, grid: GridMap, aliases: Iterable[PlaceAlias] = ()) -> None:
        self.grid = grid
        self._aliases: dict[str, PlaceAlias] = {}
        for alias in aliases:
            self.bind_alias(alias)

    def bind_alias(self, alias: PlaceAlias | str, target: GridPoint | GridArea | None = None) -> PlaceAlias:
        if isinstance(alias, str):
            if target is None:
                raise ValueError("an alias target is required")
            alias = PlaceAlias(alias, target)
        if not isinstance(alias, PlaceAlias):
            raise ValueError("alias must be a PlaceAlias")
        self.grid._validate_area(alias.area)
        self._aliases[alias.name] = alias
        return alias

    def coarse_full_map(self) -> str:
        rows = ["".join(self._coarse_symbol(self.grid.cell(point)) for point in self._row(y))
                for y in range(self.grid.height)]
        legend = "? never; uppercase current; lowercase previous; E/e enemies; ~/w water; =/b bridge"
        return f"map {self.grid.width}x{self.grid.height}\n{legend}\n" + "\n".join(rows)

    def task_area_detail(self, area: GridArea) -> str:
        cells = []
        for point in self.grid.area_points(area):
            cell = self.grid.cell(point)
            item: dict[str, object] = {
                "cell": point.as_list(),
                "terrain": cell.terrain,
                "passable": cell.passable,
                "buildable": cell.buildable,
                "visibility": cell.visibility.value,
                "last_observed_game_s": cell.last_observed_game_s,
            }
            if cell.visibility is Visibility.CURRENT:
                item["current_enemies"] = list(cell.enemies)
            elif cell.visibility is Visibility.PREVIOUS:
                item["last_known_enemies"] = list(cell.enemies)
            cells.append(item)
        payload = {
            "area": [area.left, area.top, area.right, area.bottom],
            "cells": cells,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)

    def exact_place_list(self, names: Iterable[str] | None = None) -> str:
        selected = self._select_aliases(names)
        return json.dumps(
            [alias.as_dict() for alias in selected],
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )

    def compare_reading(
        self,
        task_area: GridArea,
        alias_names: Iterable[str] | None = None,
    ) -> dict[str, ReadingVolume]:
        area_count = (
            (task_area.right - task_area.left + 1)
            * (task_area.bottom - task_area.top + 1)
        )
        self.grid._validate_area(task_area)
        place_count = len(self._select_aliases(alias_names))
        views = {
            "coarse_full_map": (self.coarse_full_map(), self.grid.width * self.grid.height, 0),
            "task_area_detail": (self.task_area_detail(task_area), area_count, 0),
            "exact_place_list": (self.exact_place_list(alias_names), 0, place_count),
        }
        return {
            name: ReadingVolume(len(text), len(text.splitlines()), cells, places)
            for name, (text, cells, places) in views.items()
        }

    def _select_aliases(self, names: Iterable[str] | None) -> tuple[PlaceAlias, ...]:
        if names is None:
            return tuple(self._aliases[name] for name in sorted(self._aliases))
        selected = []
        for name in names:
            if name not in self._aliases:
                raise KeyError(f"unknown place alias: {name}")
            selected.append(self._aliases[name])
        return tuple(selected)

    def _row(self, y: int) -> Iterator[GridPoint]:
        for x in range(self.grid.width):
            yield GridPoint(x, y)

    @staticmethod
    def _coarse_symbol(cell: Cell) -> str:
        if cell.visibility is Visibility.NEVER:
            return "?"
        current = cell.visibility is Visibility.CURRENT
        if cell.enemies:
            return "E" if current else "e"
        terrain = cell.terrain.lower()
        if terrain in {"water", "river", "sea"}:
            return "~" if current else "w"
        if terrain in {"bridge", "bridge_deck"}:
            return "=" if current else "b"
        if not cell.passable:
            return "#" if current else "x"
        if cell.buildable:
            return "+" if current else ","
        return "." if current else "'"


@dataclass(frozen=True, slots=True)
class EngagementEstimate:
    observed_game_s: int
    expected_game_s: int
    earliest_game_s: int
    latest_game_s: int
    distance_cells: float
    closing_speed_cells_per_s: float

    def __post_init__(self) -> None:
        times = (
            self.observed_game_s,
            self.earliest_game_s,
            self.expected_game_s,
            self.latest_game_s,
        )
        if any(type(value) is not int or value < 0 for value in times):
            raise ValueError("engagement times must be non-negative integer game seconds")
        if not self.observed_game_s <= self.earliest_game_s <= self.expected_game_s <= self.latest_game_s:
            raise ValueError("engagement estimate has an invalid time range")
        if not math.isfinite(self.distance_cells) or self.distance_cells < 0:
            raise ValueError("distance must be finite and non-negative")
        if not math.isfinite(self.closing_speed_cells_per_s) or self.closing_speed_cells_per_s <= 0:
            raise ValueError("closing speed must be finite and positive")

    @property
    def expected_delay_s(self) -> int:
        return self.expected_game_s - self.observed_game_s


def estimate_engagement(
    *,
    observed_game_s: int,
    distance_cells: float,
    closing_speed_cells_per_s: float,
    uncertainty_cells: float = 0.0,
) -> EngagementEstimate:
    if type(observed_game_s) is not int or observed_game_s < 0:
        raise ValueError("observation time must be a non-negative integer game second")
    values = (distance_cells, closing_speed_cells_per_s, uncertainty_cells)
    if any(isinstance(value, bool) for value in values):
        raise ValueError("distance, speed and uncertainty must be numeric")
    distance = float(distance_cells)
    speed = float(closing_speed_cells_per_s)
    uncertainty = float(uncertainty_cells)
    if not all(math.isfinite(value) for value in (distance, speed, uncertainty)):
        raise ValueError("engagement inputs must be finite")
    if distance < 0 or uncertainty < 0 or speed <= 0:
        raise ValueError("invalid engagement distance, speed or uncertainty")
    expected_delay = math.ceil(distance / speed)
    earliest_delay = math.ceil(max(0.0, distance - uncertainty) / speed)
    latest_delay = math.ceil((distance + uncertainty) / speed)
    return EngagementEstimate(
        observed_game_s=observed_game_s,
        expected_game_s=observed_game_s + expected_delay,
        earliest_game_s=observed_game_s + earliest_delay,
        latest_game_s=observed_game_s + latest_delay,
        distance_cells=distance,
        closing_speed_cells_per_s=speed,
    )


def find_route(
    grid: GridMap,
    start: GridPoint,
    destination: GridPoint,
    blocked: Iterable[GridPoint] = (),
) -> RouteResult:
    return grid.find_route(start, destination, blocked)
