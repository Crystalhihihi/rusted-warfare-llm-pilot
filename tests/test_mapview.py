import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import GridArea, GridPoint
from bridge.rts.mapview import (
    Cell,
    EngagementEstimate,
    GridMap,
    MapView,
    PlaceAlias,
    Visibility,
    estimate_engagement,
    find_route,
)


def cell(terrain="land", passable=True, buildable=True, visibility=Visibility.CURRENT,
         observed=10, enemies=()):
    return Cell(
        terrain=terrain,
        passable=passable,
        buildable=buildable,
        visibility=visibility,
        last_observed_game_s=observed,
        enemies=enemies,
    )


def uniform_map(width, height, **kwargs):
    return GridMap(width, height, [[cell(**kwargs) for _ in range(width)] for _ in range(height)])


class RouteTests(unittest.TestCase):
    def bridge_map(self):
        grid = uniform_map(5, 3, terrain="water", passable=False, buildable=False)
        for x in (0, 4):
            for y in range(3):
                grid.set_cell(GridPoint(x, y), cell())
        for x in range(1, 4):
            grid.set_cell(
                GridPoint(x, 1), cell(terrain="bridge", buildable=False)
            )
        return grid

    def test_route_uses_real_bridge_cells_and_four_way_adjacency(self):
        route = self.bridge_map().find_route(GridPoint(0, 0), GridPoint(4, 0))
        self.assertTrue(route.reachable)
        self.assertEqual(
            route.path,
            (
                GridPoint(0, 0), GridPoint(0, 1), GridPoint(1, 1),
                GridPoint(2, 1), GridPoint(3, 1), GridPoint(4, 1),
                GridPoint(4, 0),
            ),
        )
        for first, second in zip(route.path, route.path[1:]):
            self.assertEqual(
                abs(first.x - second.x) + abs(first.y - second.y), 1
            )

    def test_broken_bridge_is_explicitly_unreachable_without_alternate_target(self):
        grid = self.bridge_map()
        grid.set_cell(
            GridPoint(2, 1), cell(terrain="water", passable=False, buildable=False)
        )
        route = find_route(grid, GridPoint(0, 0), GridPoint(4, 0))
        self.assertFalse(route.reachable)
        self.assertEqual(route.path, ())
        self.assertEqual(route.reason, "unreachable")
        self.assertEqual(route.blocked_cell, GridPoint(4, 0))

    def test_route_cannot_jump_diagonally_between_two_water_cells(self):
        grid = uniform_map(2, 2)
        water = cell(terrain="water", passable=False, buildable=False)
        grid.set_cell(GridPoint(1, 0), water)
        grid.set_cell(GridPoint(0, 1), water)
        route = grid.find_route(GridPoint(0, 0), GridPoint(1, 1))
        self.assertFalse(route.reachable)
        self.assertEqual(route.reason, "unreachable")

    def test_unknown_cell_is_not_passable_or_a_route_shortcut(self):
        grid = uniform_map(3, 1)
        grid.set_cell(GridPoint(1, 0), Cell(terrain="land", passable=True, buildable=True))
        self.assertFalse(grid.cell(GridPoint(1, 0)).known_passable)
        self.assertFalse(grid.cell(GridPoint(1, 0)).known_buildable)
        route = grid.find_route(GridPoint(0, 0), GridPoint(2, 0))
        self.assertFalse(route.reachable)
        unknown_destination = grid.find_route(GridPoint(0, 0), GridPoint(1, 0))
        self.assertEqual(unknown_destination.reason, "destination_unknown")

    def test_terrain_passability_and_enemy_visibility_are_independent(self):
        grid = uniform_map(3, 1)
        grid.set_cell(GridPoint(1, 0), cell(enemies=("enemy-7",)))
        route = grid.find_route(GridPoint(0, 0), GridPoint(2, 0))
        self.assertTrue(route.reachable)
        self.assertEqual(grid.cell(GridPoint(1, 0)).current_enemies, ("enemy-7",))
        grid.set_visible((GridPoint(0, 0), GridPoint(2, 0)))
        remembered = grid.cell(GridPoint(1, 0))
        self.assertEqual(remembered.visibility, Visibility.PREVIOUS)
        self.assertEqual(remembered.current_enemies, ())
        self.assertEqual(remembered.enemies, ("enemy-7",))
        self.assertEqual(remembered.last_observed_game_s, 10)


class MapViewTests(unittest.TestCase):
    def test_alias_binds_exact_cell_or_area_and_views_report_reading_volume(self):
        grid = uniform_map(4, 3)
        grid.set_cell(GridPoint(3, 2), Cell())
        view = MapView(grid)
        view.bind_alias("东桥", GridPoint(2, 1))
        view.bind_alias(PlaceAlias("厂区", GridArea(0, 0, 1, 1)))

        places = json.loads(view.exact_place_list())
        self.assertEqual(places[0]["cell"], [2, 1])
        self.assertEqual(places[1]["area"], [0, 0, 1, 1])
        detail = json.loads(view.task_area_detail(GridArea(3, 2, 3, 2)))
        self.assertEqual(detail["cells"][0]["visibility"], "never")
        self.assertIsNone(detail["cells"][0]["last_observed_game_s"])
        self.assertIn("?", view.coarse_full_map())

        volumes = view.compare_reading(GridArea(0, 0, 1, 1))
        self.assertEqual(set(volumes), {
            "coarse_full_map", "task_area_detail", "exact_place_list"
        })
        self.assertEqual(
            volumes["coarse_full_map"].characters, len(view.coarse_full_map())
        )
        self.assertEqual(volumes["task_area_detail"].cells, 4)
        self.assertEqual(volumes["exact_place_list"].places, 2)

    def test_detail_separates_current_and_last_known_enemies(self):
        grid = uniform_map(2, 1)
        grid.observe(
            GridPoint(0, 0), game_s=12, terrain="land", passable=True,
            buildable=True, enemies=("e-1",),
        )
        grid.observe(
            GridPoint(1, 0), game_s=11, terrain="land", passable=True,
            buildable=True, enemies=("e-old",), visible=False,
        )
        detail = MapView(grid).task_area_detail(GridArea(0, 0, 1, 0))
        cells = json.loads(detail)["cells"]
        self.assertEqual(cells[0]["current_enemies"], ["e-1"])
        self.assertEqual(cells[1]["last_known_enemies"], ["e-old"])
        self.assertEqual(cells[1]["last_observed_game_s"], 11)


class EngagementTests(unittest.TestCase):
    def test_estimate_contains_observation_and_absolute_event_times(self):
        estimate = estimate_engagement(
            observed_game_s=461,
            distance_cells=16,
            closing_speed_cells_per_s=2,
            uncertainty_cells=4,
        )
        self.assertIsInstance(estimate, EngagementEstimate)
        self.assertEqual(estimate.observed_game_s, 461)
        self.assertEqual(estimate.expected_game_s, 469)
        self.assertEqual(estimate.earliest_game_s, 467)
        self.assertEqual(estimate.latest_game_s, 471)
        self.assertEqual(estimate.expected_delay_s, 8)


if __name__ == "__main__":
    unittest.main()
