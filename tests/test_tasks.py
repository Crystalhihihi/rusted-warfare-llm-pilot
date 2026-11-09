import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import Predicate, Receipt, ReceiptStage, Role, TaskStatus
from bridge.rts.roster import Roster
from bridge.rts.tasks import TaskManager


def make_task(task_id="task-1", **changes):
    value = {
        "task_id": task_id,
        "issuer": "commander",
        "assignee": "land",
        "created_game_s": 10,
        "start_game_s": 10,
        "due_game_s": 30,
        "target": [8, 8],
        "area": {"left": 0, "top": 0, "right": 10, "bottom": 10},
        "success": [{"name": "arrived", "args": ["L1", "8", "8"]}],
        "failure": [{"name": "squad_lost", "args": ["L1"]}],
        "squad_ids": [],
        "base_seq": 3,
        "map_version": 1,
        "revision": 1,
    }
    value.update(changes)
    return value


class TaskLoadTests(unittest.TestCase):
    def test_bad_items_are_isolated_and_english_schema_is_not_hold(self):
        manager = TaskManager()
        good = make_task()
        legacy_hold = {
            "id": "legacy-1",
            "branch": "land",
            "task": "hold somewhere",
            "do": {"mission": {"任务": "hold"}},
        }
        report = manager.load({"tasks": [good, legacy_hold, {"task_id": "broken"}]})

        self.assertEqual([task.task_id for task in report.loaded], ["task-1"])
        self.assertEqual(len(report.errors), 2)
        self.assertIsNone(manager.get("legacy-1"))
        self.assertIn("unknown task fields", str(report.errors[0]))

    def test_malformed_json_returns_an_error(self):
        report = TaskManager().load('{"tasks": [')
        self.assertFalse(report.ok)
        self.assertEqual(report.loaded, ())

    def test_start_and_success_cannot_use_the_same_when(self):
        raw = make_task(start_when=copy.deepcopy(make_task()["success"]))
        report = TaskManager().load(raw)
        self.assertFalse(report.ok)
        self.assertIn("must not share", str(report.errors[0]))

    def test_stale_basis_and_revision_are_rejected(self):
        manager = TaskManager()
        self.assertTrue(manager.load(make_task(), current_base_seq=3, current_map_version=1).ok)
        same_revision = manager.load(make_task(due_game_s=35))
        self.assertIn("revision must increase", str(same_revision.errors[0]))

        older_basis = make_task(revision=2, base_seq=2)
        self.assertIn("older battle or map basis", str(manager.load(older_basis).errors[0]))

        revised = make_task(revision=2, base_seq=4, due_game_s=35)
        self.assertTrue(manager.load(revised, current_base_seq=4).ok)
        updated = manager.update(
            "task-1",
            actor=Role.LAND,
            expected_revision=2,
            current_base_seq=4,
            start_when=[{"name": "ready_for_new_revision"}],
            due_game_s=36,
        )
        self.assertEqual(updated.revision, 3)
        self.assertEqual(updated.due_game_s, 36)
        self.assertEqual(manager.start_conditions("task-1")[0].name, "ready_for_new_revision")
        with self.assertRaises(PermissionError):
            manager.update(
                "task-1",
                actor=Role.FAST,
                expected_revision=3,
                due_game_s=37,
            )


class TaskStateTests(unittest.TestCase):
    def test_handoff_done_receipt_does_not_complete_task(self):
        manager = TaskManager()
        manager.load(make_task())
        evaluations = []

        def evaluate(predicate, world):
            evaluations.append(predicate.name)
            return predicate.name == "arrived" and world

        def handoff(task):
            return Receipt("handoff-1", ReceiptStage.DONE, 10, accepted_count=1)

        first = manager.tick(False, 10, evaluate, handoff)
        self.assertEqual(manager.get("task-1").status, TaskStatus.RUNNING)
        self.assertEqual(evaluations, [])
        self.assertEqual(first.changed[0].status, TaskStatus.RUNNING)

        manager.tick(False, 11, evaluate)
        self.assertEqual(manager.get("task-1").status, TaskStatus.RUNNING)
        manager.tick(True, 12, evaluate)
        self.assertEqual(manager.get("task-1").status, TaskStatus.DONE)

    def test_start_condition_is_distinct_from_completion(self):
        manager = TaskManager()
        manager.load(make_task(start_when=[{"name": "ready"}]))
        manager.tick(set(), 10, lambda predicate, world: predicate.name in world)
        self.assertEqual(manager.get("task-1").status, TaskStatus.PENDING)

        manager.tick({"ready"}, 11, lambda predicate, world: predicate.name in world)
        self.assertEqual(manager.get("task-1").status, TaskStatus.RUNNING)
        manager.tick({"ready", "arrived"}, 12, lambda predicate, world: predicate.name in world)
        self.assertEqual(manager.get("task-1").status, TaskStatus.DONE)

    def test_predicate_failure_isolated_from_other_tasks(self):
        manager = TaskManager()
        manager.load([
            make_task("bad", success=[{"name": "bad_predicate"}]),
            make_task("good", success=[{"name": "observed_done"}]),
        ])

        def evaluate(predicate, world):
            if predicate.name == "squad_lost":
                return False
            if predicate.name == "bad_predicate":
                raise RuntimeError("observation unavailable")
            return True

        manager.tick(None, 10, evaluate)
        report = manager.tick(None, 11, evaluate)
        self.assertEqual(len(report.errors), 1)
        self.assertEqual(manager.get("bad").status, TaskStatus.RUNNING)
        self.assertEqual(manager.get("good").status, TaskStatus.DONE)

    def test_cancel_releases_squad_claim_but_not_middle_ownership(self):
        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L1")
        roster.assign_new_units([{"id": 1, "type": "tank"}])
        manager = TaskManager(roster)
        manager.load(make_task(squad_ids=["L1"]))
        manager.tick(False, 10, lambda predicate, world: False)
        self.assertEqual(roster.task_squads("task-1")[0].squad_id, "L1")

        cancelled = manager.cancel("task-1", actor=Role.LAND, game_s=11)
        self.assertEqual(cancelled.status, TaskStatus.CANCELLED)
        self.assertEqual(roster.task_squads("task-1"), ())
        self.assertEqual(roster.squad_of(1), "L1")
        self.assertIsNone(roster.get_squad("L1").task_id)

    def test_deadline_failure_is_not_completion(self):
        manager = TaskManager()
        manager.load(make_task())
        manager.tick(False, 10, lambda predicate, world: True)
        manager.tick(False, 31, lambda predicate, world: True)
        self.assertEqual(manager.get("task-1").status, TaskStatus.FAILED)

    def test_serialized_task_cannot_inject_done_status(self):
        report = TaskManager().load(make_task(status="done"))
        self.assertFalse(report.ok)
        self.assertIn("pending status", str(report.errors[0]))


if __name__ == "__main__":
    unittest.main()
