import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import GridArea, GridPoint
from bridge.rts.layout import (
    Axis,
    Building,
    Corridor,
    DefenseCorridor,
    DefenseRequest,
    Direction,
    FactoryLayout,
    Footprint,
    GridLayoutRequest,
    LayoutOrder,
    LayoutPlanner,
    StalePreviewError,
    preview_recycle,
)
from bridge.rts.mapview import GridMap


def grid_request(**changes):
    values = {
        "area": GridArea(0, 0, 3, 2),
        "footprint": Footprint.rectangle(1, 1),
        "count": 9,
        "rows": 3,
        "columns": 3,
        "spacing_x": 0,
        "spacing_y": 0,
        "corridors": (),
        "facing": Direction.NORTH,
        "order": LayoutOrder.ROW_MAJOR,
    }
    values.update(changes)
    return GridLayoutRequest(**values)


def factory(version=3, extra=()):
    cells = {GridPoint(x, y) for x in range(2, 5) for y in range(3, 6)}
    cells.update(extra)
    return FactoryLayout("F-01", version, frozenset(cells))


def defense_request(**changes):
    values = {
        "factory_id": "F-01",
        "base_version": 3,
        "directions": (Direction.EAST, Direction.NORTH),
        "counts": (3, 2),
        "distance": 2,
        "footprint": Footprint.rectangle(1, 1),
        "spacing": 1,
        "corridors": (),
        "facing": Direction.WEST,
    }
    values.update(changes)
    return DefenseRequest(**values)


class GridLayoutTests(unittest.TestCase):
    def test_compact_layout_preserves_explicit_vertical_passage(self):
        request = grid_request(corridors=(Corridor(Axis.VERTICAL, after=1, width=1),))
        preview = LayoutPlanner().preview_grid(request)
        self.assertFalse(preview.has_conflicts)
        self.assertEqual(
            tuple(placement.anchor for placement in preview.placements),
            (
                GridPoint(0, 0), GridPoint(2, 0), GridPoint(3, 0),
                GridPoint(0, 1), GridPoint(2, 1), GridPoint(3, 1),
                GridPoint(0, 2), GridPoint(2, 2), GridPoint(3, 2),
            ),
        )
        for y in range(3):
            self.assertNotIn(GridPoint(1, y), preview.occupied_cells)

    def test_actual_non_rectangular_footprint_and_order_are_exact(self):
        footprint = Footprint(2, 2, (
            GridPoint(0, 0), GridPoint(1, 0), GridPoint(0, 1),
        ))
        request = grid_request(
            area=GridArea(0, 0, 3, 3),
            footprint=footprint,
            count=4,
            rows=2,
            columns=2,
            spacing_x=1,
            spacing_y=1,
            order=LayoutOrder.COLUMN_MAJOR,
            facing=Direction.EAST,
        )
        preview = LayoutPlanner().preview_grid(request)
        self.assertEqual(
            tuple(placement.anchor for placement in preview.placements),
            (GridPoint(0, 0), GridPoint(0, 3), GridPoint(3, 0), GridPoint(3, 3)),
        )
        self.assertEqual(preview.placements[0].facing, Direction.EAST)
        self.assertEqual(
            preview.placements[0].cells,
            (GridPoint(0, 0), GridPoint(1, 0), GridPoint(0, 1)),
        )
        self.assertNotIn(GridPoint(1, 1), preview.occupied_cells)

    def test_conflict_is_reported_without_moving_requested_anchor(self):
        request = grid_request(
            area=GridArea(2, 3, 6, 3),
            footprint=Footprint.rectangle(2, 1),
            count=2,
            rows=1,
            columns=2,
            spacing_x=1,
        )
        preview = LayoutPlanner().preview_grid(request, blocked=(GridPoint(3, 3),))
        self.assertEqual(preview.placements[0].anchor, GridPoint(2, 3))
        self.assertEqual(preview.placements[1].anchor, GridPoint(5, 3))
        occupied = next(conflict for conflict in preview.conflicts if conflict.reason == "occupied")
        self.assertEqual(occupied.placements, (1,))
        self.assertEqual(occupied.cells, (GridPoint(3, 3),))

    def test_unknown_map_cell_is_a_buildability_conflict(self):
        request = grid_request(
            area=GridArea(0, 0, 0, 0), count=1, rows=1, columns=1,
        )
        preview = LayoutPlanner(GridMap(1, 1)).preview_grid(request)
        self.assertEqual(preview.placements[0].anchor, GridPoint(0, 0))
        self.assertIn("unknown", {conflict.reason for conflict in preview.conflicts})


class DefenseLayoutTests(unittest.TestCase):
    def test_two_direction_alignment_uses_versioned_factory_and_no_implicit_corner(self):
        planner = LayoutPlanner(factories=(factory(),))
        preview = planner.preview_defense(defense_request())
        self.assertFalse(preview.has_conflicts)
        self.assertEqual(
            tuple(placement.anchor for placement in preview.placements),
            (
                GridPoint(6, 3), GridPoint(6, 5), GridPoint(6, 7),
                GridPoint(2, 1), GridPoint(4, 1),
            ),
        )
        self.assertNotIn(GridPoint(6, 1), preview.occupied_cells)
        self.assertEqual(preview.base_factory_id, "F-01")
        self.assertEqual(preview.base_version, 3)
        self.assertTrue(preview.is_current(planner))

    def test_defense_passage_inserts_only_the_requested_gap(self):
        planner = LayoutPlanner(factories=(factory(),))
        request = defense_request(
            directions=(Direction.EAST,),
            counts=(3,),
            distance=1,
            spacing=0,
            corridors=(DefenseCorridor(Direction.EAST, after=1, width=2),),
        )
        preview = planner.preview_defense(request)
        self.assertEqual(
            tuple(placement.anchor for placement in preview.placements),
            (GridPoint(5, 3), GridPoint(5, 6), GridPoint(5, 7)),
        )
        self.assertNotIn(GridPoint(5, 4), preview.occupied_cells)
        self.assertNotIn(GridPoint(5, 5), preview.occupied_cells)

    def test_corner_overlap_is_a_conflict_and_is_not_deduplicated_or_moved(self):
        planner = LayoutPlanner(factories=(factory(),))
        request = defense_request(
            directions=(Direction.SOUTH, Direction.EAST),
            counts=(4, 4),
            distance=1,
            spacing=0,
        )
        preview = planner.preview_defense(request)
        self.assertEqual(len(preview.placements), 8)
        self.assertEqual(preview.placements[3].anchor, GridPoint(5, 6))
        self.assertEqual(preview.placements[7].anchor, GridPoint(5, 6))
        overlap = next(conflict for conflict in preview.conflicts if conflict.reason == "overlap")
        self.assertEqual(overlap.placements, (4, 8))
        self.assertEqual(overlap.cells, (GridPoint(5, 6),))
        self.assertEqual(len(preview.occupied_cells), 7)

    def test_factory_version_change_invalidates_old_preview_and_request(self):
        planner = LayoutPlanner(factories=(factory(),))
        request = defense_request(directions=(Direction.EAST,), counts=(1,), spacing=0)
        preview = planner.preview_defense(request)
        planner.assert_current(preview)
        original_anchor = preview.placements[0].anchor

        planner.register_factory(factory(version=4, extra=(GridPoint(5, 3),)))
        self.assertFalse(preview.is_current(planner))
        with self.assertRaises(StalePreviewError):
            planner.assert_current(preview)
        with self.assertRaises(StalePreviewError):
            planner.preview_defense(request)
        self.assertEqual(preview.placements[0].anchor, original_anchor)


class RecycleTests(unittest.TestCase):
    def test_only_explicit_targets_are_marked_and_their_actual_cells_released(self):
        first = Building("A", GridPoint(1, 1), Footprint.rectangle(2, 2))
        second = Building("B", GridPoint(5, 5), Footprint.rectangle(1, 1))
        third = Building("C", GridPoint(7, 5), Footprint.rectangle(1, 1))
        preview = preview_recycle((first, second, third), ("B",))
        self.assertEqual(preview.marked_target_ids, ("B",))
        self.assertEqual(preview.released_cells, frozenset({GridPoint(5, 5)}))
        self.assertFalse(hasattr(preview, "refund"))
        with self.assertRaises(KeyError):
            preview_recycle((first, second), ("missing",))


if __name__ == "__main__":
    unittest.main()
