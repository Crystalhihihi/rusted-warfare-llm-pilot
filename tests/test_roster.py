import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import Role
from bridge.rts.roster import Roster


class CompositionTests(unittest.TestCase):
    def test_fractional_composition_is_rejected_not_int_truncated(self):
        roster = Roster()
        for value in (0.35, 1.0, -1, True, "2"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "absolute integers"):
                roster.create_squad(Role.LAND, {"tank": value})
        squad = roster.create_squad(Role.LAND, {"tank": 2, "aa": 0})
        self.assertEqual(dict(squad.composition), {"tank": 2, "aa": 0})

    def test_empty_composition_clears_vacancies_and_releases_members(self):
        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": 2}, squad_id="L1")
        roster.assign_new_units([
            {"id": 1, "type": "tank"},
            {"id": 2, "type": "tank"},
        ])
        self.assertEqual(roster.members("L1"), (1, 2))

        cleared = roster.set_composition(Role.LAND, "L1", {})
        self.assertEqual(dict(cleared.composition), {})
        self.assertEqual(cleared.members, ())
        self.assertIsNone(roster.squad_of(1))
        report = roster.assign_new_units([{"id": 3, "type": "tank"}])
        self.assertEqual(report.assigned, ())
        self.assertEqual(report.skipped[3], "no explicit composition vacancy")

    def test_reducing_composition_releases_only_explicit_excess(self):
        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": 3}, squad_id="L1")
        roster.assign_new_units([{"id": unit, "type": "tank"} for unit in (1, 2, 3)])
        roster.set_composition(Role.LAND, "L1", {"tank": 1})
        self.assertEqual(roster.members("L1"), (1,))
        self.assertIsNone(roster.squad_of(2))
        self.assertIsNone(roster.squad_of(3))


class AssignmentTests(unittest.TestCase):
    def test_new_units_follow_explicit_priority_and_never_duplicate(self):
        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L1", priority=1)
        roster.create_squad(Role.LAND, {"tank": 2}, squad_id="L2", priority=5)
        units = [{"id": unit, "type": "tank"} for unit in (1, 2, 3)]

        report = roster.assign_new_units(units)
        self.assertEqual([(item.unit_id, item.squad_id) for item in report.assigned], [(1, "L2"), (2, "L2"), (3, "L1")])
        retry = roster.assign_new_units(units)
        self.assertEqual(retry.assigned, ())
        self.assertEqual(len(roster.assignments), 3)
        self.assertEqual(roster.members("L1"), (3,))
        self.assertEqual(roster.members("L2"), (1, 2))

    def test_fast_layer_cannot_capture_or_reassign_units(self):
        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L1")
        unit = {"id": 1, "type": "tank"}
        with self.assertRaises(PermissionError):
            roster.create_squad(Role.FAST, {"tank": 1})
        with self.assertRaises(PermissionError):
            roster.assign(Role.FAST, "L1", unit)
        with self.assertRaises(PermissionError):
            roster.assign_new_units([unit], actor=Role.FAST)
        roster.assign_new_units([unit])
        with self.assertRaises(PermissionError):
            roster.release_unit(Role.FAST, 1)
        self.assertEqual(roster.squad_of(1), "L1")

    def test_transfer_releases_source_then_assigns_target(self):
        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L1")
        roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L2")
        roster.assign_new_units([{"id": 1, "type": "tank"}])

        moved = roster.transfer(Role.LAND, 1, "L2")
        self.assertEqual(moved.previous_squad_id, "L1")
        self.assertEqual(roster.squad_of(1), "L2")
        self.assertEqual(roster.members("L1"), ())

        roster.create_squad(Role.LAND, {"aa": 1}, squad_id="L3")
        with self.assertRaisesRegex(ValueError, "no explicit composition vacancy"):
            roster.transfer(Role.LAND, 1, "L3")
        self.assertEqual(roster.squad_of(1), "L2")

    def test_disbanded_squad_number_is_not_reused(self):
        roster = Roster()
        first = roster.create_squad(Role.LAND, {})
        self.assertEqual(first.squad_id, "L1")
        roster.disband_squad(Role.LAND, "L1")
        second = roster.create_squad(Role.LAND, {})
        self.assertEqual(second.squad_id, "L2")
        with self.assertRaisesRegex(ValueError, "already been used"):
            roster.create_squad(Role.LAND, {}, squad_id="L1")

    def test_task_release_allows_new_claim_without_losing_squad(self):
        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L1")
        roster.assign_new_units([{"id": 1, "type": "tank"}])
        roster.claim_task("old-task", ["L1"], actor=Role.LAND)
        with self.assertRaisesRegex(ValueError, "already occupied"):
            roster.claim_task("new-task", ["L1"], actor=Role.LAND)

        self.assertEqual(roster.release_task("old-task"), ("L1",))
        roster.claim_task("new-task", ["L1"], actor=Role.LAND)
        self.assertEqual(roster.get_squad("L1").task_id, "new-task")
        self.assertEqual(roster.squad_of(1), "L1")

    def test_bad_new_unit_is_isolated(self):
        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L1")
        report = roster.assign_new_units([
            {"id": "bad", "type": 4},
            {"id": 1, "type": "tank"},
        ])
        self.assertEqual(len(report.errors), 1)
        self.assertEqual(roster.squad_of(1), "L1")

    def test_zero_integer_unit_id_is_rejected_but_string_id_is_preserved(self):
        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": 2}, squad_id="L1")
        report = roster.assign_new_units([
            {"id": 0, "type": "tank"},
            {"id": "0", "type": "tank"},
        ])
        self.assertEqual(len(report.errors), 1)
        self.assertIsNone(roster.squad_of(0))
        self.assertEqual(roster.squad_of("0"), "L1")
        with self.assertRaisesRegex(ValueError, "positive"):
            roster.assign(Role.LAND, "L1", {"id": 0, "type": "tank"})

    def test_cross_middle_transfer_requires_release_before_target_assignment(self):
        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L1", priority=1)
        roster.create_squad(Role.BUILD, {"tank": 1}, squad_id="B1")
        roster.assign_new_units([{"id": 1, "type": "tank"}])
        with self.assertRaisesRegex(ValueError, "release it before reassignment"):
            roster.assign(Role.BUILD, "B1", {"id": 1, "type": "tank"})

        roster.release_unit(Role.LAND, 1)
        roster.assign(Role.BUILD, "B1", {"id": 1, "type": "tank"})
        self.assertEqual(roster.squad_of(1), "B1")
        self.assertEqual(roster.members("L1"), ())


if __name__ == "__main__":
    unittest.main()
