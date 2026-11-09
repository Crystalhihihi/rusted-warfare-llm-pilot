from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Iterable

from .contracts import GridArea, GridPoint
from .mapview import GridMap, Visibility


class Direction(str, Enum):
    NORTH = "north"
    EAST = "east"
    SOUTH = "south"
    WEST = "west"


class LayoutOrder(str, Enum):
    ROW_MAJOR = "row_major"
    COLUMN_MAJOR = "column_major"
    SNAKE = "snake"


class Axis(str, Enum):
    VERTICAL = "vertical"
    HORIZONTAL = "horizontal"


@dataclass(frozen=True, slots=True)
class Footprint:
    width: int
    height: int
    cells: tuple[GridPoint, ...] | None = None

    def __post_init__(self) -> None:
        if type(self.width) is not int or type(self.height) is not int:
            raise ValueError("footprint dimensions must be integers")
        if self.width < 1 or self.height < 1:
            raise ValueError("footprint dimensions must be positive")
        if self.cells is None:
            cells = tuple(
                GridPoint(x, y) for y in range(self.height) for x in range(self.width)
            )
        else:
            cells = tuple(GridPoint.from_value(cell) for cell in self.cells)
        if not cells or len(set(cells)) != len(cells):
            raise ValueError("footprint cells must be non-empty and unique")
        if any(cell.x >= self.width or cell.y >= self.height for cell in cells):
            raise ValueError("footprint cells must fit within its dimensions")
        object.__setattr__(self, "cells", tuple(sorted(cells, key=lambda cell: (cell.y, cell.x))))

    @classmethod
    def rectangle(cls, width: int, height: int) -> Footprint:
        return cls(width, height)

    @property
    def min_x(self) -> int:
        return min(cell.x for cell in self.cells or ())

    @property
    def max_x(self) -> int:
        return max(cell.x for cell in self.cells or ())

    @property
    def min_y(self) -> int:
        return min(cell.y for cell in self.cells or ())

    @property
    def max_y(self) -> int:
        return max(cell.y for cell in self.cells or ())

    def at(self, anchor: GridPoint) -> tuple[GridPoint, ...]:
        return tuple(
            GridPoint(anchor.x + cell.x, anchor.y + cell.y)
            for cell in self.cells or ()
        )


@dataclass(frozen=True, slots=True)
class Corridor:
    axis: Axis
    after: int
    width: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "axis", Axis(self.axis))
        if type(self.after) is not int or self.after < 0:
            raise ValueError("corridor position must be a non-negative integer")
        if type(self.width) is not int or self.width < 1:
            raise ValueError("corridor width must be a positive integer")


@dataclass(frozen=True, slots=True)
class GridLayoutRequest:
    area: GridArea
    footprint: Footprint
    count: int
    rows: int
    columns: int
    spacing_x: int
    spacing_y: int
    corridors: tuple[Corridor, ...]
    facing: Direction
    order: LayoutOrder

    def __post_init__(self) -> None:
        if not isinstance(self.area, GridArea) or not isinstance(self.footprint, Footprint):
            raise ValueError("layout requires an exact area and footprint")
        if any(type(value) is not int for value in (
            self.count, self.rows, self.columns, self.spacing_x, self.spacing_y
        )):
            raise ValueError("layout counts and spacing must be integers")
        if self.rows < 1 or self.columns < 1 or self.count < 1:
            raise ValueError("layout rows, columns and count must be positive")
        if self.count > self.rows * self.columns:
            raise ValueError("layout count exceeds the requested rows and columns")
        if self.spacing_x < 0 or self.spacing_y < 0:
            raise ValueError("layout spacing cannot be negative")
        corridors = tuple(self.corridors)
        if any(not isinstance(corridor, Corridor) for corridor in corridors):
            raise ValueError("layout corridors must be Corridor instances")
        positions = []
        for corridor in corridors:
            limit = self.columns if corridor.axis is Axis.VERTICAL else self.rows
            if corridor.after > limit:
                raise ValueError("corridor position exceeds the layout rows or columns")
            positions.append((corridor.axis, corridor.after))
        if len(set(positions)) != len(positions):
            raise ValueError("duplicate corridor position")
        object.__setattr__(self, "corridors", corridors)
        object.__setattr__(self, "facing", Direction(self.facing))
        object.__setattr__(self, "order", LayoutOrder(self.order))


@dataclass(frozen=True, slots=True)
class Placement:
    sequence: int
    anchor: GridPoint
    footprint: Footprint
    facing: Direction

    def __post_init__(self) -> None:
        if type(self.sequence) is not int or self.sequence < 1:
            raise ValueError("placement sequence must be a positive integer")
        if not isinstance(self.anchor, GridPoint) or not isinstance(self.footprint, Footprint):
            raise ValueError("placement requires a grid anchor and footprint")
        object.__setattr__(self, "facing", Direction(self.facing))

    @property
    def cells(self) -> tuple[GridPoint, ...]:
        return self.footprint.at(self.anchor)


@dataclass(frozen=True, slots=True)
class Conflict:
    reason: str
    placements: tuple[int, ...]
    cells: tuple[GridPoint, ...]

    def __post_init__(self) -> None:
        if not self.reason or not self.placements or not self.cells:
            raise ValueError("conflict requires a reason, placements and cells")


@dataclass(frozen=True, slots=True)
class FactoryLayout:
    factory_id: str
    version: int
    cells: frozenset[GridPoint]

    def __post_init__(self) -> None:
        if not self.factory_id:
            raise ValueError("factory id is required")
        if type(self.version) is not int or self.version < 1:
            raise ValueError("factory version must be a positive integer")
        cells = frozenset(GridPoint.from_value(cell) for cell in self.cells)
        if not cells:
            raise ValueError("factory must occupy at least one cell")
        object.__setattr__(self, "cells", cells)

    @property
    def area(self) -> GridArea:
        return GridArea(
            min(cell.x for cell in self.cells),
            min(cell.y for cell in self.cells),
            max(cell.x for cell in self.cells),
            max(cell.y for cell in self.cells),
        )


@dataclass(frozen=True, slots=True)
class DefenseCorridor:
    direction: Direction
    after: int
    width: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "direction", Direction(self.direction))
        if type(self.after) is not int or self.after < 0:
            raise ValueError("defense corridor position must be non-negative")
        if type(self.width) is not int or self.width < 1:
            raise ValueError("defense corridor width must be positive")


@dataclass(frozen=True, slots=True)
class DefenseRequest:
    factory_id: str
    base_version: int
    directions: tuple[Direction, ...]
    counts: tuple[int, ...]
    distance: int
    footprint: Footprint
    spacing: int
    corridors: tuple[DefenseCorridor, ...]
    facing: Direction

    def __post_init__(self) -> None:
        if not self.factory_id or type(self.base_version) is not int or self.base_version < 1:
            raise ValueError("defense requires a factory id and positive base version")
        directions = tuple(Direction(direction) for direction in self.directions)
        counts = tuple(self.counts)
        if not 1 <= len(directions) <= 2 or len(set(directions)) != len(directions):
            raise ValueError("defense requires one or two distinct directions")
        if len(counts) != len(directions) or any(
            type(count) is not int or count < 1 for count in counts
        ):
            raise ValueError("each defense direction requires a positive count")
        if type(self.distance) is not int or self.distance < 1:
            raise ValueError("defense distance must be a positive integer")
        if not isinstance(self.footprint, Footprint):
            raise ValueError("defense footprint is required")
        if type(self.spacing) is not int or self.spacing < 0:
            raise ValueError("defense spacing must be a non-negative integer")
        corridors = tuple(self.corridors)
        if any(not isinstance(corridor, DefenseCorridor) for corridor in corridors):
            raise ValueError("defense corridors must be DefenseCorridor instances")
        positions = []
        for corridor in corridors:
            if corridor.direction not in directions:
                raise ValueError("corridor direction is not part of the defense request")
            count = counts[directions.index(corridor.direction)]
            if corridor.after > count:
                raise ValueError("defense corridor position exceeds its building count")
            positions.append((corridor.direction, corridor.after))
        if len(set(positions)) != len(positions):
            raise ValueError("duplicate defense corridor position")
        object.__setattr__(self, "directions", directions)
        object.__setattr__(self, "counts", counts)
        object.__setattr__(self, "corridors", corridors)
        object.__setattr__(self, "facing", Direction(self.facing))


@dataclass(frozen=True, slots=True)
class LayoutPreview:
    placements: tuple[Placement, ...]
    conflicts: tuple[Conflict, ...] = ()
    base_factory_id: str | None = None
    base_version: int | None = None

    def __post_init__(self) -> None:
        if (self.base_factory_id is None) != (self.base_version is None):
            raise ValueError("base factory id and version must be recorded together")

    @property
    def occupied_cells(self) -> frozenset[GridPoint]:
        return frozenset(cell for placement in self.placements for cell in placement.cells)

    @property
    def has_conflicts(self) -> bool:
        return bool(self.conflicts)

    def is_current(self, planner: LayoutPlanner) -> bool:
        return planner.is_current(self)


class StalePreviewError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Building:
    building_id: str
    anchor: GridPoint
    footprint: Footprint

    def __post_init__(self) -> None:
        if not self.building_id:
            raise ValueError("building id is required")
        if not isinstance(self.anchor, GridPoint) or not isinstance(self.footprint, Footprint):
            raise ValueError("building requires an exact anchor and footprint")

    @property
    def cells(self) -> tuple[GridPoint, ...]:
        return self.footprint.at(self.anchor)


@dataclass(frozen=True, slots=True)
class RecyclePreview:
    targets: tuple[Building, ...]
    released_cells: frozenset[GridPoint]

    @property
    def marked_target_ids(self) -> tuple[str, ...]:
        return tuple(building.building_id for building in self.targets)


class LayoutPlanner:
    def __init__(
        self,
        grid: GridMap | None = None,
        factories: Iterable[FactoryLayout] = (),
    ) -> None:
        if grid is not None and not isinstance(grid, GridMap):
            raise ValueError("grid must be a GridMap")
        self.grid = grid
        self._factories: dict[str, FactoryLayout] = {}
        for factory in factories:
            self.register_factory(factory)

    def register_factory(self, factory: FactoryLayout) -> FactoryLayout:
        if not isinstance(factory, FactoryLayout):
            raise ValueError("factory must be a FactoryLayout")
        current = self._factories.get(factory.factory_id)
        if current is not None:
            if factory.version == current.version and factory.cells == current.cells:
                return current
            if factory.version <= current.version:
                raise ValueError("factory changes require a newer version")
        self._factories[factory.factory_id] = factory
        return factory

    def factory(self, factory_id: str, version: int | None = None) -> FactoryLayout:
        if factory_id not in self._factories:
            raise KeyError(f"unknown factory: {factory_id}")
        factory = self._factories[factory_id]
        if version is not None and factory.version != version:
            raise StalePreviewError(
                f"factory {factory_id} version {version} is not current version {factory.version}"
            )
        return factory

    def is_current(self, preview: LayoutPreview) -> bool:
        if preview.base_factory_id is None:
            return True
        factory = self._factories.get(preview.base_factory_id)
        return factory is not None and factory.version == preview.base_version

    def assert_current(self, preview: LayoutPreview) -> None:
        if not self.is_current(preview):
            raise StalePreviewError(
                f"preview base {preview.base_factory_id} version {preview.base_version} is stale"
            )

    def preview_grid(
        self,
        request: GridLayoutRequest,
        blocked: Iterable[GridPoint] = (),
    ) -> LayoutPreview:
        slots = []
        for row in range(request.rows):
            for column in range(request.columns):
                x = request.area.left + column * (
                    request.footprint.width + request.spacing_x
                ) + self._corridor_offset(request.corridors, Axis.VERTICAL, column)
                y = request.area.top + row * (
                    request.footprint.height + request.spacing_y
                ) + self._corridor_offset(request.corridors, Axis.HORIZONTAL, row)
                slots.append((row, column, GridPoint(x, y)))
        by_position = {(row, column): anchor for row, column, anchor in slots}
        positions = self._ordered_positions(request.rows, request.columns, request.order)
        placements = tuple(
            Placement(
                sequence=index,
                anchor=by_position[position],
                footprint=request.footprint,
                facing=request.facing,
            )
            for index, position in enumerate(positions[:request.count], start=1)
        )
        conflicts = self._conflicts(placements, request.area, frozenset(blocked))
        return LayoutPreview(placements, conflicts)

    def preview_defense(
        self,
        request: DefenseRequest,
        blocked: Iterable[GridPoint] = (),
    ) -> LayoutPreview:
        factory = self.factory(request.factory_id, request.base_version)
        base = factory.area
        placements = []
        for direction, count in zip(request.directions, request.counts):
            for index in range(count):
                along = index * (
                    (request.footprint.height if direction in {Direction.EAST, Direction.WEST}
                     else request.footprint.width) + request.spacing
                ) + self._defense_corridor_offset(request.corridors, direction, index)
                if direction is Direction.EAST:
                    anchor = GridPoint(
                        base.right + request.distance - request.footprint.min_x,
                        base.top + along,
                    )
                elif direction is Direction.WEST:
                    anchor = GridPoint(
                        base.left - request.distance - request.footprint.max_x,
                        base.top + along,
                    )
                elif direction is Direction.NORTH:
                    anchor = GridPoint(
                        base.left + along,
                        base.top - request.distance - request.footprint.max_y,
                    )
                else:
                    anchor = GridPoint(
                        base.left + along,
                        base.bottom + request.distance - request.footprint.min_y,
                    )
                placements.append(Placement(
                    len(placements) + 1, anchor, request.footprint, request.facing
                ))
        placement_tuple = tuple(placements)
        conflicts = self._conflicts(
            placement_tuple, None, frozenset(factory.cells) | frozenset(blocked)
        )
        return LayoutPreview(
            placement_tuple,
            conflicts,
            base_factory_id=factory.factory_id,
            base_version=factory.version,
        )

    def preview_recycle(
        self,
        buildings: Iterable[Building],
        target_ids: Iterable[str],
    ) -> RecyclePreview:
        return preview_recycle(buildings, target_ids)

    @staticmethod
    def _ordered_positions(
        rows: int,
        columns: int,
        order: LayoutOrder,
    ) -> list[tuple[int, int]]:
        if order is LayoutOrder.ROW_MAJOR:
            return [(row, column) for row in range(rows) for column in range(columns)]
        if order is LayoutOrder.COLUMN_MAJOR:
            return [(row, column) for column in range(columns) for row in range(rows)]
        return [
            (row, column)
            for row in range(rows)
            for column in (range(columns) if row % 2 == 0 else range(columns - 1, -1, -1))
        ]

    @staticmethod
    def _corridor_offset(
        corridors: tuple[Corridor, ...],
        axis: Axis,
        index: int,
    ) -> int:
        return sum(
            corridor.width
            for corridor in corridors
            if corridor.axis is axis and corridor.after <= index
        )

    @staticmethod
    def _defense_corridor_offset(
        corridors: tuple[DefenseCorridor, ...],
        direction: Direction,
        index: int,
    ) -> int:
        return sum(
            corridor.width
            for corridor in corridors
            if corridor.direction is direction and corridor.after <= index
        )

    def _conflicts(
        self,
        placements: tuple[Placement, ...],
        area: GridArea | None,
        blocked: frozenset[GridPoint],
    ) -> tuple[Conflict, ...]:
        buckets: dict[tuple[str, tuple[int, ...]], set[GridPoint]] = {}

        def add(reason: str, sequences: tuple[int, ...], cells: Iterable[GridPoint]) -> None:
            key = (reason, sequences)
            buckets.setdefault(key, set()).update(cells)

        for placement in placements:
            cells = placement.cells
            sequences = (placement.sequence,)
            if area is not None:
                add("outside_area", sequences, (cell for cell in cells if not area.contains(cell)))
            add("occupied", sequences, (cell for cell in cells if cell in blocked))
            if self.grid is not None:
                outside = tuple(cell for cell in cells if not self.grid.in_bounds(cell))
                add("outside_map", sequences, outside)
                for cell in cells:
                    if self.grid.in_bounds(cell):
                        map_cell = self.grid.cell(cell)
                        if map_cell.visibility is Visibility.NEVER:
                            add("unknown", sequences, (cell,))
                        elif not map_cell.buildable:
                            add("not_buildable", sequences, (cell,))

        for index, first in enumerate(placements):
            first_cells = set(first.cells)
            for second in placements[index + 1:]:
                overlap = first_cells & set(second.cells)
                add("overlap", (first.sequence, second.sequence), overlap)

        return tuple(
            Conflict(
                reason=reason,
                placements=sequences,
                cells=tuple(sorted(cells, key=lambda cell: (cell.y, cell.x))),
            )
            for (reason, sequences), cells in sorted(
                buckets.items(), key=lambda item: (item[0][0], item[0][1])
            )
            if cells
        )


def preview_recycle(
    buildings: Iterable[Building],
    target_ids: Iterable[str],
) -> RecyclePreview:
    building_tuple = tuple(buildings)
    if any(not isinstance(building, Building) for building in building_tuple):
        raise ValueError("recycle candidates must be Building instances")
    by_id = {building.building_id: building for building in building_tuple}
    if len(by_id) != len(building_tuple):
        raise ValueError("duplicate building ids")
    ids = tuple(target_ids)
    if not ids or any(not target_id for target_id in ids):
        raise ValueError("recycle work order requires explicit target ids")
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate recycle target ids")
    missing = tuple(target_id for target_id in ids if target_id not in by_id)
    if missing:
        raise KeyError(f"unknown recycle targets: {', '.join(missing)}")
    targets = tuple(by_id[target_id] for target_id in ids)
    target_set = set(targets)
    remaining_cells = {
        cell for building in building_tuple if building not in target_set for cell in building.cells
    }
    released = frozenset(
        cell for building in targets for cell in building.cells if cell not in remaining_cells
    )
    return RecyclePreview(targets, released)
