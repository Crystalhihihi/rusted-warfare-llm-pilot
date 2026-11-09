import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import GridPoint, Role
from bridge.rts.observations import Observation, ObservationStore, UnitObservation, local_terrain, strategic_terrain


def unit(unit_id, domain="land", point=(5, 5), hp=100):
    return UnitObservation(unit_id, "tank", domain, GridPoint(*point), hp, 100)


def observation(seq=1, game_s=10, match="m1", own=(), enemies=()):
    return Observation(match, seq, game_s, 2, own, enemies, funds=500, income=8)


class ObservationStoreTests(unittest.TestCase):
    def test_old_snapshot_cannot_replace_newer_snapshot(self):
        store = ObservationStore()
        self.assertTrue(store.ingest(observation(seq=2, game_s=11)).accepted)
        self.assertFalse(store.ingest(observation(seq=1, game_s=10)).accepted)
        self.assertEqual(store.latest.seq, 2)
        self.assertFalse(store.ingest(observation(seq=2, game_s=10)).accepted)

    def test_new_match_clears_previous_match(self):
        store = ObservationStore()
        store.ingest(observation(own=(unit(1),)))
        result = store.ingest(observation(seq=1, game_s=0, match="m2"))
        self.assertTrue(result.reset)
        self.assertIsNone(store.previous)
        self.assertEqual(store.changes()["lost"], [])

    def test_map_change_requires_new_match(self):
        store = ObservationStore()
        store.ingest(observation())
        changed = Observation("m1", 2, 11, 3)
        self.assertFalse(store.ingest(changed).accepted)
        self.assertEqual(store.latest.map_version, 2)

    def test_commander_gets_counts_not_every_unit_record(self):
        store = ObservationStore()
        store.ingest(observation(own=tuple(unit(i) for i in range(1, 101))))
        summary = store.commander_summary()
        self.assertEqual(summary["own_by_type"], {"tank": 100})
        self.assertNotIn("own", summary)

    def test_middle_sees_usable_factories_without_taking_ownership(self):
        store = ObservationStore()
        factory = UnitObservation(
            9, "landFactory", "build", GridPoint(8, 8), 100, 100,
            building=True, available_actions=("u_c_tank",),
            production_queue=({"action": "u_c_tank", "count": 1, "progress": 0.5},),
        )
        store.ingest(observation(own=(unit(1, "land"), factory)))
        summary = store.middle_summary(Role.LAND)
        self.assertEqual([item["id"] for item in summary["own"]], [1])
        self.assertEqual([item["id"] for item in summary["production_facilities"]], [9])
        self.assertEqual(summary["production_facilities"][0]["production_queue"][0]["action"], "u_c_tank")
        self.assertEqual(factory.domain, "build")

    def test_middle_only_gets_its_domain(self):
        store = ObservationStore()
        store.ingest(observation(own=(unit(1, "land"), unit(2, "air"))))
        summary = store.middle_summary(Role.LAND)
        self.assertEqual([u["id"] for u in summary["own"]], [1])

    def test_strategic_terrain_reports_connectivity_without_choosing_strategy(self):
        map_data = {
            "width": 5, "height": 3,
            "rows": ["...~~", "###~~", "...~~"],
            "resources": [{"x": 0, "y": 0}, {"x": 2, "y": 2}],
        }
        result = strategic_terrain(map_data, GridPoint(0, 0))
        self.assertEqual(result["land_region_count"], 2)
        self.assertEqual(result["water_region_count"], 1)
        self.assertEqual(result["resources_reachable_by_land"], [[0, 0]])
        self.assertEqual(result["resources_beyond_base_land"], [[2, 2]])
        self.assertEqual(result["nearest_water"]["cell"], [3, 0])
        self.assertNotIn("rows", result)

    def test_local_terrain_is_a_small_exact_window_not_the_whole_map(self):
        map_data = {
            "width": 5, "height": 3,
            "rows": [".....", ".~#..", "..=.."],
            "legend": {"~": "water"},
        }
        result = local_terrain(map_data, (unit(1, point=(2, 1)),), radius=1)
        self.assertEqual(result["origin"], [1, 0])
        self.assertEqual(result["rows"], ["...", "~#.", ".=."])
        self.assertIn("outside is unknown", result["note"])

    def test_fast_only_gets_assigned_squad_and_nearby_enemies(self):
        store = ObservationStore()
        store.ingest(observation(
            own=(unit(1, point=(10, 10)), unit(2, point=(200, 200))),
            enemies=(unit(3, point=(12, 10)), unit(4, point=(100, 100))),
        ))
        summary = store.fast_summary({1}, enemy_radius=10)
        self.assertEqual([u["id"] for u in summary["own"]], [1])
        self.assertEqual([u["id"] for u in summary["visible_enemies"]], [3])
        summary = store.fast_summary({2}, enemy_radius=10)
        self.assertEqual(summary["visible_enemies"], [])

    def test_fast_cannot_use_another_squads_units(self):
        store = ObservationStore()
        store.ingest(observation(own=(unit(1),)))
        summary = store.fast_summary({999})
        self.assertEqual(summary["own"], [])
        self.assertEqual(summary["warning"], "no_owned_squad_members")


if __name__ == "__main__":
    unittest.main()
