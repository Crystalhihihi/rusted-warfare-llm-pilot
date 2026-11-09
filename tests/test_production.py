import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import GridPoint, Receipt, ReceiptStage, Role
from bridge.rts.executor import CommandExecutor, RecordingTransport
from bridge.rts.observations import Observation, UnitObservation
from bridge.rts.production import ProductionManager, ReceiptStage as ProductionReceiptStage
from bridge.rts.roster import Roster
from bridge.rts.tasks import TaskManager


def unit(unit_id, unit_type, domain="land", *, building=False):
    return UnitObservation(unit_id, unit_type, domain, GridPoint(5, 5), 100, 100, building=building)


def world(seq, game_s, own):
    return Observation("m1", seq, game_s, 1, tuple(own), ())


def raw_plan(**changes):
    value = {
        "production_id": "production-1",
        "request_id": "request-production-1",
        "task_id": "task-1",
        "issuer": "land",
        "squad_id": "L1",
        "composition": {"land_factory": 1, "tank": 1},
        "priority": 10,
        "created_game_s": 10,
        "valid_until_s": 30,
        "base_seq": 3,
        "items": [{
            "item_id": "tank-1",
            "factory": 10,
            "action": "s_tank",
            "unit_type": "tank",
            "count": 1,
        }],
    }
    value.update(changes)
    return value


def accepted(command):
    return Receipt(
        command.request_id,
        ReceiptStage.ACCEPTED,
        command.created_game_s,
        accepted_count=1,
        detail={"task_id": command.task_id},
    )


class ProductionTests(unittest.TestCase):
    def setUp(self):
        self.clock = {"base_seq": 3}
        self.roster = Roster()
        self.tasks = TaskManager(self.roster)
        self.tasks.load({
            "task_id": "task-1",
            "issuer": "commander",
            "assignee": "land",
            "created_game_s": 10,
            "start_game_s": 10,
            "due_game_s": 30,
            "target": [5, 5],
            "area": {"left": 0, "top": 0, "right": 10, "bottom": 10},
            "success": [{"name": "production_target_met", "args": ["production-1"]}],
            "squad_ids": ["L1"],
            "base_seq": 3,
            "map_version": 1,
        })
        self.transport = RecordingTransport(accepted)
        self.executor = CommandExecutor(
            self.tasks, self.roster, self.transport,
            base_seq=lambda: self.clock["base_seq"],
        )
        self.manager = ProductionManager(self.executor, self.roster)

    def start_plan(self, payload=None):
        result = self.manager.load(payload or raw_plan())
        self.assertNotEqual(result.stage, ReceiptStage.FAILED, result.error)
        initial = world(3, 10, [unit(10, "land_factory", building=True)])
        self.manager.reconcile(initial)
        self.tasks.tick(initial, 10, lambda predicate, current: False)
        self.manager.activate_task("task-1")
        return initial

    def test_explicit_factory_action_count_and_slow_base_seq_drive_production(self):
        initial = self.start_plan()
        result = self.manager.tick(
            "production-1", world=initial, game_s=10, base_seq=3,
        )
        self.assertEqual(result.stage, ReceiptStage.ACCEPTED)
        self.assertEqual(len(self.transport.commands), 1)
        command = self.transport.commands[0]
        self.assertEqual(command.verb, "train")
        self.assertEqual(command.payload["factory"], 10)
        self.assertEqual(command.payload["action"], "s_tank")
        self.assertEqual(command.payload["unit_type"], "tank")
        self.assertEqual(command.base_seq, 3)

        self.clock["base_seq"] = 5
        produced = world(5, 11, [unit(10, "land_factory", building=True), unit(11, "tank")])
        done = self.manager.tick("production-1", world=produced, game_s=11, base_seq=5)
        self.assertEqual(done.stage, ReceiptStage.DONE)
        self.assertEqual(self.roster.squad_of(11), "L1")
        self.assertEqual(self.transport.commands[0].base_seq, 3)
        self.manager.tick("production-1", world=produced, game_s=12, base_seq=5)
        self.assertEqual(len(self.transport.commands), 1)

    def test_no_items_means_no_default_production(self):
        plan = raw_plan(items=[])
        initial = self.start_plan(plan)
        result = self.manager.tick("production-1", world=initial, game_s=10)
        self.assertNotEqual(result.stage, ReceiptStage.DONE)
        self.assertEqual(self.transport.commands, [])

    def test_ratio_missing_priority_and_illegal_actions_are_rejected(self):
        invalid = []
        ratio = raw_plan()
        ratio["composition"]["tank"] = 0.5
        invalid.append(ratio)
        invalid.append(raw_plan(priority=None))
        invalid.append(raw_plan(items=[{
            "item_id": "bad", "factory": 10, "action": "hold",
            "unit_type": "tank", "count": 1,
        }]))
        invalid.append(raw_plan(items=[{
            "item_id": "bad", "factory": 10, "action": "auto_tank",
            "unit_type": "tank", "count": 1,
        }]))
        invalid.append(raw_plan(items=[{
            "item_id": "bad", "factory": 10, "action": "s_artillery",
            "unit_type": "artillery", "count": 1,
        }]))
        for payload in invalid:
            with self.subTest(payload=payload):
                result = self.manager.load(copy.deepcopy(payload))
                self.assertEqual(result.stage, ReceiptStage.FAILED)
        self.assertEqual(self.transport.commands, [])

    def test_empty_composition_revision_clears_members_without_game_action(self):
        initial = self.start_plan()
        self.manager.tick("production-1", world=initial, game_s=10)
        revised = raw_plan(
            composition={}, items=[], revision=2, base_seq=4,
        )
        result = self.manager.load(revised)
        self.assertNotEqual(result.stage, ReceiptStage.FAILED, result.error)
        self.assertEqual(self.roster.members("L1"), ())
        self.assertEqual(dict(self.roster.get_squad("L1").composition), {})
        self.assertEqual(len(self.transport.commands), 1)

    def test_same_domain_priority_and_unknown_domain_reporting(self):
        self.roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L2", priority=1)
        self.roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L3", priority=20)
        report = self.manager.reconcile(world(3, 10, [
            unit(20, "tank"),
            unit(21, "mystery", "unknown"),
            unit(22, "plane", "air"),
        ]))
        self.assertEqual(self.roster.squad_of(20), "L3")
        self.assertIsNone(self.roster.squad_of(21))
        self.assertIsNone(self.roster.squad_of(22))
        self.assertEqual([item.unit_id for item in report.unknown_domains], [21])
        self.assertIn("unknown_domain", report.skipped[21])

    def test_expired_plan_does_not_execute(self):
        self.start_plan()
        expired = world(6, 31, [unit(10, "land_factory", building=True)])
        result = self.manager.tick("production-1", world=expired, game_s=31, base_seq=6)
        self.assertEqual(result.stage, ReceiptStage.FAILED)
        self.assertEqual(result.error, "production_expired")
        self.assertEqual(self.transport.commands, [])


if __name__ == "__main__":
    unittest.main()
