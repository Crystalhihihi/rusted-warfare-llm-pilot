import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import GridPoint, Predicate, Role, TaskStatus
from bridge.rts.observations import Observation, ObservationStore, UnitObservation
from bridge.rts.predicates import PredicateEvaluator, PredicateTruth, UnknownObservationError
from bridge.rts.roster import Roster
from bridge.rts.tasks import TaskManager


def unit(unit_id, unit_type="tank", domain="land", point=(5, 5), *, building=False, progress=1.0):
    return UnitObservation(
        unit_id, unit_type, domain, GridPoint(*point), 100, 100,
        building=building, progress=progress,
        footprint=(1, 1, 0, 0) if building else None,
    )


def observation(seq=1, game_s=10, own=(), enemies=()):
    return Observation("m1", seq, game_s, 1, tuple(own), tuple(enemies))


class PredicateObservationTests(unittest.TestCase):
    def setUp(self):
        self.roster = Roster()
        self.roster.create_squad(Role.LAND, {"tank": 2}, squad_id="L1")
        self.roster.assign_new_units([{"id": 1, "type": "tank"}, {"id": 2, "type": "tank"}])
        self.store = ObservationStore()
        self.evaluator = PredicateEvaluator(self.store, roster=self.roster)

    def test_unknown_is_not_false_or_safe(self):
        result = self.evaluator.evaluate_result(Predicate("visible_enemy"), None)
        self.assertEqual(result.truth, PredicateTruth.UNKNOWN)
        with self.assertRaises(UnknownObservationError):
            self.evaluator.evaluate(Predicate("visible_enemy"), None)
        unsupported = self.evaluator.evaluate_result(Predicate("probably_safe"), observation())
        self.assertEqual(unsupported.truth, PredicateTruth.UNKNOWN)

    def test_arrival_requires_every_living_assigned_unit(self):
        world = observation(own=[unit(1, point=(8, 8)), unit(2, point=(8, 9))])
        arrived = Predicate("arrived", ("L1", "8", "8", "1"))
        self.assertTrue(self.evaluator.evaluate(arrived, world))
        self.assertFalse(self.evaluator.evaluate(arrived, observation(
            seq=2, own=[unit(1, point=(8, 8)), unit(2, point=(20, 20))],
        )))
        self.assertFalse(self.evaluator.evaluate(arrived, observation(
            seq=3, own=[unit(1, point=(8, 8))],
        )))

    def test_building_completion_uses_real_progress(self):
        predicate = Predicate("built", ("turret", "4", "5"))
        incomplete = observation(own=[unit(9, "turret", "build", (4, 5), building=True, progress=0.5)])
        complete = observation(seq=2, own=[unit(9, "turret", "build", (4, 5), building=True)])
        self.assertFalse(self.evaluator.evaluate(predicate, incomplete))
        self.assertTrue(self.evaluator.evaluate(predicate, complete))

    def test_built_at_uses_the_real_footprint_anchor_not_the_center(self):
        factory = UnitObservation(
            20, "factory", "build", GridPoint(5, 6), 100, 100,
            building=True, footprint=(3, 2, -1, -1),
        )
        world = observation(own=[factory])
        self.assertTrue(self.evaluator.evaluate(Predicate("built", ("factory", "4", "5")), world))
        self.assertFalse(self.evaluator.evaluate(Predicate("built", ("factory", "5", "6")), world))

    def test_absolute_unit_counts_and_visible_enemies(self):
        world = observation(
            own=[unit(1), unit(2), unit(3, "artillery")],
            enemies=[unit(50, "scout", point=(7, 7))],
        )
        self.assertTrue(self.evaluator.evaluate(Predicate("unit_count", ("tank", ">=", "2")), world))
        self.assertTrue(self.evaluator.evaluate(Predicate("unit_count", ("tank", "==", "2")), world))
        self.assertFalse(self.evaluator.evaluate(Predicate("unit_count", ("tank", ">", "2")), world))
        self.assertTrue(self.evaluator.evaluate(Predicate("visible_enemy", ("scout",)), world))
        self.assertFalse(self.evaluator.evaluate(Predicate("visible_enemy", ("bomber",)), world))
        self.assertFalse(self.evaluator.evaluate(Predicate("no_visible_enemy"), world))

    def test_squad_lost_requires_previous_real_membership(self):
        predicate = Predicate("squad_lost", ("L1",))
        with self.assertRaises(UnknownObservationError):
            self.evaluator.evaluate(predicate, observation(own=[]))
        alive = observation(own=[unit(1), unit(2)])
        self.evaluator.begin_tick(alive)
        self.assertFalse(self.evaluator.evaluate(predicate, alive))
        self.roster.remove_unit(1)
        self.roster.remove_unit(2)
        dead = observation(seq=2, game_s=11, own=[])
        self.evaluator.begin_tick(dead)
        self.assertTrue(self.evaluator.evaluate(predicate, dead))

    def test_unknown_domain_does_not_change_unit_identity(self):
        unknown = unit(7, "mystery", "unknown")
        world = observation(own=[unknown])
        self.assertTrue(self.evaluator.evaluate(Predicate("unit_count", ("mystery", "==", "1")), world))


class TaskProgressPredicateTests(unittest.TestCase):
    def test_stall_uses_elapsed_game_time_and_real_changes(self):
        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L1")
        roster.assign_new_units([{"id": 1, "type": "tank"}])
        tasks = TaskManager(roster)
        tasks.load({
            "task_id": "task-1",
            "issuer": "commander",
            "assignee": "land",
            "created_game_s": 10,
            "start_game_s": 10,
            "due_game_s": 30,
            "target": [8, 8],
            "area": {"left": 0, "top": 0, "right": 10, "bottom": 10},
            "success": [{"name": "arrived", "args": ["L1", "8", "8"]}],
            "squad_ids": ["L1"],
            "base_seq": 1,
            "map_version": 1,
        })
        world = observation(own=[unit(1)])
        evaluator = PredicateEvaluator(roster=roster, tasks=tasks)
        tasks.tick(world, 10, evaluator)
        self.assertEqual(tasks.get("task-1").status, TaskStatus.RUNNING)
        evaluator.begin_tick(world)
        stalled = Predicate("task_stalled", ("task-1", "3"))
        later = observation(seq=2, game_s=12, own=[unit(1)])
        evaluator.begin_tick(later)
        self.assertFalse(evaluator.evaluate(stalled, later))
        moved = observation(seq=3, game_s=13, own=[unit(1, point=(6, 6))])
        evaluator.begin_tick(moved)
        self.assertFalse(evaluator.evaluate(stalled, moved))
        unchanged = observation(seq=4, game_s=16, own=[unit(1, point=(6, 6))])
        evaluator.begin_tick(unchanged)
        self.assertTrue(evaluator.evaluate(stalled, unchanged))


if __name__ == "__main__":
    unittest.main()
