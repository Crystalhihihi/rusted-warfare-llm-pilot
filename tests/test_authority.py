import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.authority import task_delegations
from bridge.rts.contracts import GridPoint, Receipt, ReceiptStage, Role
from bridge.rts.executor import RecordingTransport
from bridge.rts.observations import Observation, ObservationStore, UnitObservation
from bridge.rts.roster import Roster
from bridge.rts.runtime import RTSRuntime
from bridge.rts.tasks import TaskManager


def unit(unit_id, domain="land", *, delegated=False):
    return UnitObservation(
        unit_id, "tank", domain, GridPoint(5, 5), 100, 100,
        delegated=delegated,
    )


def task(task_id="task-1", squad="L1", assignee="land"):
    return {
        "task_id": task_id,
        "issuer": assignee,
        "assignee": assignee,
        "created_game_s": 10,
        "start_game_s": 10,
        "due_game_s": 310,
        "target": [5, 5],
        "area": {"left": 0, "top": 0, "right": 10, "bottom": 10},
        "success": [{"name": "arrived", "args": [squad, "5", "5"]}],
        "squad_ids": [squad],
        "base_seq": 1,
        "map_version": 1,
    }


class AuthorityTests(unittest.TestCase):
    def test_only_running_task_members_need_delegation(self):
        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": 2}, squad_id="L1")
        roster.assign_new_units([{"id": 1, "type": "tank"}, {"id": 2, "type": "tank"}])
        tasks = TaskManager(roster)
        tasks.load(task())
        observation = Observation("m1", 2, 10, 1, (unit(1), unit(2, delegated=True), unit(3)))
        self.assertEqual(task_delegations(observation, tasks, roster), ())
        tasks.tick(observation, 10, lambda predicate, world: False)
        commands = task_delegations(observation, tasks, roster)
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0].actor, Role.LAND)
        self.assertEqual(commands[0].payload["unit_ids"], [1])
        self.assertEqual(commands[0].task_id, "task-1")
        self.assertEqual(commands[0].valid_until_s, 40)

    def test_separate_running_tasks_keep_their_own_units(self):
        roster = Roster()
        for squad_id, role, unit_id in (("L1", Role.LAND, 1), ("B1", Role.BUILD, 2)):
            roster.create_squad(role, {"tank": 1}, squad_id=squad_id)
            roster.assign_new_units([{"id": unit_id, "type": "tank"}])
        tasks = TaskManager(roster)
        tasks.load({"tasks": [
            task("land-task", "L1", "land"),
            task("build-task", "B1", "build"),
        ]})
        observation = Observation("m1", 2, 10, 1, (unit(1), unit(2, "build")))
        tasks.tick(observation, 10, lambda predicate, world: False)
        commands = task_delegations(observation, tasks, roster)
        self.assertEqual([command.actor for command in commands], [Role.BUILD, Role.LAND])
        self.assertEqual([command.payload["unit_ids"] for command in commands], [[2], [1]])
        self.assertTrue(all(command.verb == "delegate" for command in commands))

    def test_production_facility_is_delegated_without_joining_output_squad(self):
        from types import SimpleNamespace

        roster = Roster()
        roster.create_squad(Role.BUILD, {"tank": 1}, squad_id="B2")
        roster.assign_new_units([{"id": 2, "type": "tank"}])
        tasks = TaskManager(roster)
        tasks.load(task("build-task", "B2", "build"))
        observation = Observation("m1", 2, 10, 1, (unit(2, "build"), unit(9, "build")))
        tasks.tick(observation, 10, lambda predicate, world: False)
        plan = SimpleNamespace(items=(SimpleNamespace(factory=9),))
        production = SimpleNamespace(plans_for_task=lambda task_id: (plan,))
        commands = task_delegations(observation, tasks, roster, production)
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0].payload["unit_ids"], [2])
        self.assertEqual(commands[0].payload["infrastructure_ids"], [9])
        self.assertIsNone(roster.squad_of(9))

    def test_runtime_delegates_before_dispatching_model_work_order(self):
        import tempfile

        roster = Roster()
        roster.create_squad(Role.BUILD, {"builder": 1}, squad_id="B1")
        transport = RecordingTransport(lambda command: Receipt(
            command.request_id, ReceiptStage.ACCEPTED, command.created_game_s,
            len(command.payload.get("unit_ids", command.payload.get("builders", []))),
            {"task_id": command.task_id},
        ))
        with tempfile.TemporaryDirectory(prefix="rts-authority-runtime-") as directory:
            runtime = RTSRuntime(
                transport=transport, observations=ObservationStore(),
                roster=roster, work_root=directory, fast_enabled=False,
            )
            try:
                builder = UnitObservation(1, "builder", "build", GridPoint(5, 5), 100, 100)
                runtime.tick(Observation("m1", 1, 10, 1, (builder,)))
                runtime.load_tasks(task("build-task", "B1", "build"), actor=Role.BUILD)
                runtime.load_work_order({
                    "order_id": "order-1", "request_id": "request-1", "task_id": "build-task",
                    "issuer": "build", "created_game_s": 10, "valid_until_s": 310,
                    "base_seq": 1, "items": [{
                        "item_id": "item-1", "kind": "build", "action": "b_turret",
                        "building": "turret", "target": [5, 5], "footprint": [1, 1],
                    }],
                }, actor=Role.BUILD)
                runtime.tick()
                self.assertEqual([command.verb for command in transport.commands], ["delegate", "build"])
                self.assertEqual(transport.commands[0].payload["unit_ids"], [1])
                self.assertEqual(transport.commands[1].payload["builders"], [1])
            finally:
                runtime.close()


if __name__ == "__main__":
    unittest.main()
