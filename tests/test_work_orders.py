import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import Receipt, ReceiptStage, Role
from bridge.rts.executor import CommandExecutor, RecordingTransport
from bridge.rts.roster import Roster
from bridge.rts.tasks import TaskManager
from bridge.rts.work_orders import (
    Footprint,
    GridPoint,
    WorkItem,
    WorkOrder,
    WorkOrderManager,
    parse_work_order,
)


def make_raw(order_id="order-1", **changes):
    values = {
        "order_id": order_id,
        "request_id": f"request-{order_id}",
        "task_id": "task-1",
        "issuer": "build",
        "created_game_s": 10,
        "valid_until_s": 30,
        "base_seq": 3,
        "layout_version": 1,
        "items": [{
            "item_id": "item-1",
            "kind": "build",
            "action": "b_turret",
            "building": "turret",
            "target": [4, 5],
            "footprint": [2, 1],
        }],
    }
    values.update(changes)
    return values


def accepted(command):
    return Receipt(
        command.request_id,
        ReceiptStage.ACCEPTED,
        command.created_game_s,
        accepted_count=len(command.payload["builders"]),
    )


def building(unit_id=99, kind="turret", x=4, y=5, footprint=(2, 1), prog=1):
    return {
        "id": unit_id,
        "type": kind,
        "target": [x, y],
        "footprint": list(footprint),
        "prog": prog,
    }


class WorkOrderTests(unittest.TestCase):
    def setUp(self):
        self.roster = Roster()
        self.roster.create_squad(Role.BUILD, {"builder": 2}, squad_id="B1")
        self.roster.assign_new_units([
            {"id": 1, "type": "builder"},
            {"id": 2, "type": "builder"},
        ])
        self.tasks = TaskManager(self.roster)
        self.tasks.load({
            "task_id": "task-1",
            "issuer": "build",
            "assignee": "build",
            "created_game_s": 10,
            "start_game_s": 10,
            "due_game_s": 30,
            "target": [4, 5],
            "area": {"left": 0, "top": 0, "right": 20, "bottom": 20},
            "success": [{"name": "work_order_observed_done"}],
            "squad_ids": ["B1"],
            "base_seq": 3,
            "map_version": 1,
        })
        self.tasks.tick(False, 10, lambda predicate, world: False)
        self.transport = RecordingTransport(accepted)
        self.executor = CommandExecutor(self.tasks, self.roster, self.transport, base_seq=3)
        self.manager = WorkOrderManager(self.executor, large_layout_threshold=8)

    def order(self, order_id="order-1", **changes):
        return parse_work_order(make_raw(order_id, **changes))

    def test_x0_order_and_empty_batch_must_fail(self):
        result = self.manager.load(make_raw(items=[]))
        self.assertEqual(result.stage, ReceiptStage.FAILED)
        self.assertEqual(result.accepted_count, 0)
        self.assertIn("x0", result.error)

        batch = self.manager.load_many([])
        self.assertEqual(len(batch), 1)
        self.assertEqual(batch[0].stage, ReceiptStage.FAILED)

    def test_bad_item_is_isolated_from_valid_order(self):
        bad = make_raw("bad")
        bad["items"][0]["slot"] = "auto-nearby"
        results = self.manager.load_many([make_raw("good"), bad])
        self.assertEqual([result.stage for result in results], [ReceiptStage.RECEIVED, ReceiptStage.FAILED])
        self.assertIn("unknown work item fields", results[1].error)
        self.assertEqual(self.transport.commands, [])

    def test_duplicate_retry_does_not_copy_or_redispatch_order(self):
        raw = make_raw()
        received = self.manager.load(raw)
        duplicate = self.manager.load(raw)
        self.assertEqual(received.stage, ReceiptStage.RECEIVED)
        self.assertEqual(duplicate.stage, ReceiptStage.RECEIVED)

        self.manager.start("order-1", builders=[1], game_s=10)
        self.manager.start("order-1", builders=[1], game_s=10)
        self.manager.load(raw)
        self.assertEqual(len(self.transport.commands), 1)
        self.assertEqual(self.transport.commands[0].request_id, "request-order-1:item-1")

    def test_exact_footprint_is_reserved_and_occupied_site_is_not_relocated(self):
        order = self.order()
        self.manager.submit(order)
        conflict = self.manager.submit(self.order("overlap", items=[{
            "item_id": "item-1",
            "kind": "build",
            "action": "b_turret",
            "building": "turret",
            "target": [5, 5],
            "footprint": [1, 1],
        }]))
        self.assertEqual(conflict.stage, ReceiptStage.FAILED)
        self.assertIn("already reserved", conflict.error)

        occupied = self.manager.start(
            "order-1",
            builders=[1],
            game_s=10,
            world=[building(kind="wall", x=4, y=5, footprint=(1, 1))],
        )
        self.assertEqual(occupied.stage, ReceiptStage.FAILED)
        self.assertIn("relocation is forbidden", occupied.error)
        self.assertEqual(self.transport.commands, [])

    def test_successful_command_preserves_model_type_position_and_footprint(self):
        self.manager.submit(self.order())
        result = self.manager.start("order-1", builders=[1], game_s=10, world=[])
        self.assertEqual(result.stage, ReceiptStage.ACCEPTED)
        command = self.transport.commands[0]
        self.assertEqual(command.verb, "build")
        self.assertEqual(command.payload["action"], "b_turret")
        self.assertEqual(command.payload["building"], "turret")
        self.assertEqual(command.payload["target"], [4, 5])
        self.assertEqual(command.payload["footprint"], [2, 1])

    def test_large_layout_requires_matching_confirmed_version(self):
        self.manager.submit(self.order(large=True))
        blocked = self.manager.start("order-1", builders=[1], game_s=10, current_layout_version=1)
        self.assertEqual(blocked.stage, ReceiptStage.RECEIVED)
        self.assertIn("layout_confirmation_required", blocked.error)
        self.assertEqual(self.transport.commands, [])

        with self.assertRaises(ValueError):
            self.manager.confirm_layout("order-1", actor=Role.BUILD, layout_version=2)
        layout_hash = self.manager.result("order-1").layout_hash
        with self.assertRaises(ValueError):
            self.manager.confirm_layout(
                "order-1",
                actor=Role.BUILD,
                layout_version=1,
                layout_hash="wrong",
            )
        self.manager.confirm_layout(
            "order-1",
            actor=Role.BUILD,
            layout_version=1,
            layout_hash=layout_hash,
        )
        stale = self.manager.start("order-1", builders=[1], game_s=10, current_layout_version=2)
        self.assertIn("stale_layout_version", stale.error)
        self.assertEqual(self.transport.commands, [])
        started = self.manager.start("order-1", builders=[1], game_s=10, current_layout_version=1)
        self.assertEqual(started.stage, ReceiptStage.ACCEPTED)

    def test_zero_builders_and_zero_accepted_are_failed(self):
        self.manager.submit(self.order("no-builders"))
        zero_builders = self.manager.start("no-builders", builders=[], game_s=10)
        self.assertEqual(zero_builders.stage, ReceiptStage.FAILED)
        self.assertEqual(zero_builders.accepted_count, 0)

        failing_transport = RecordingTransport(lambda command: Receipt(
            command.request_id,
            ReceiptStage.FAILED,
            command.created_game_s,
            accepted_count=0,
        ))
        executor = CommandExecutor(self.tasks, self.roster, failing_transport, base_seq=3)
        manager = WorkOrderManager(executor)
        manager.submit(self.order("zero-accepted"))
        zero_accepted = manager.start("zero-accepted", builders=[1], game_s=10)
        self.assertEqual(zero_accepted.stage, ReceiptStage.FAILED)
        self.assertEqual(zero_accepted.accepted_count, 0)

    def test_partial_builder_acceptance_is_not_full_success(self):
        transport = RecordingTransport(lambda command: Receipt(
            command.request_id,
            ReceiptStage.PARTIAL,
            command.created_game_s,
            accepted_count=1,
            detail={"rejected_builders": [2]},
        ))
        executor = CommandExecutor(self.tasks, self.roster, transport, base_seq=3)
        manager = WorkOrderManager(executor)
        manager.submit(self.order())
        result = manager.start("order-1", builders=[1, 2], game_s=10)
        self.assertEqual(result.stage, ReceiptStage.PARTIAL)
        self.assertEqual(result.accepted_count, 1)
        self.assertNotEqual(result.stage, ReceiptStage.DONE)

    def test_started_and_done_are_based_on_real_progress(self):
        started_transport = RecordingTransport(lambda command: Receipt(
            command.request_id,
            ReceiptStage.STARTED,
            command.created_game_s,
            accepted_count=1,
        ))
        executor = CommandExecutor(self.tasks, self.roster, started_transport, base_seq=3)
        manager = WorkOrderManager(executor)
        manager.submit(self.order())
        started = manager.start("order-1", builders=[1], game_s=10)
        self.assertEqual(started.stage, ReceiptStage.STARTED)

        incomplete = manager.observe("order-1", world=[building(prog=0.5)], builders=[1])
        self.assertNotEqual(incomplete.stage, ReceiptStage.DONE)
        done = manager.observe("order-1", world=[building(prog=1)], builders=[1])
        self.assertEqual(done.stage, ReceiptStage.DONE)
        self.assertEqual(done.accepted_count, 1)

    def test_done_receipt_does_not_bypass_observation_step(self):
        done_transport = RecordingTransport(lambda command: Receipt(
            command.request_id,
            ReceiptStage.DONE,
            command.created_game_s,
            accepted_count=1,
        ))
        executor = CommandExecutor(self.tasks, self.roster, done_transport, base_seq=3)
        manager = WorkOrderManager(executor)
        manager.submit(self.order())
        handed_off = manager.start("order-1", builders=[1], game_s=10)
        self.assertNotEqual(handed_off.stage, ReceiptStage.DONE)
        mismatch = manager.observe("order-1", world=[], builders=[1])
        self.assertEqual(mismatch.stage, ReceiptStage.PARTIAL)
        self.assertIn("not confirmed", mismatch.error)

    def test_done_receipt_requires_world_and_later_real_completion(self):
        done_transport = RecordingTransport(lambda command: Receipt(
            command.request_id,
            ReceiptStage.DONE,
            command.created_game_s,
            accepted_count=1,
        ))
        executor = CommandExecutor(self.tasks, self.roster, done_transport, base_seq=3)
        manager = WorkOrderManager(executor)
        manager.submit(self.order())
        manager.start("order-1", builders=[1], game_s=10)

        required = manager.observe("order-1", world=None, builders=[1])
        self.assertNotEqual(required.stage, ReceiptStage.DONE)
        self.assertIn("observation_required", required.error)
        done = manager.observe("order-1", world=[building()], builders=[1])
        self.assertEqual(done.stage, ReceiptStage.DONE)

    def test_multi_tick_order_keeps_original_slow_layer_base_seq(self):
        items = [
            {
                "item_id": "first",
                "kind": "build",
                "action": "b_turret",
                "building": "turret",
                "target": [4, 5],
                "footprint": [1, 1],
            },
            {
                "item_id": "second",
                "kind": "build",
                "action": "b_factory",
                "building": "factory",
                "target": [8, 5],
                "footprint": [1, 1],
            },
        ]
        clock = {"game_s": 10, "base_seq": 3}

        def respond(command):
            return Receipt(
                command.request_id,
                ReceiptStage.ACCEPTED,
                clock["game_s"],
                accepted_count=len(command.payload["builders"]),
            )

        transport = RecordingTransport(respond)
        executor = CommandExecutor(
            self.tasks,
            self.roster,
            transport,
            base_seq=lambda: clock["base_seq"],
        )
        manager = WorkOrderManager(executor)
        manager.submit(self.order(items=items))
        manager.start("order-1", builders=[1], game_s=10, world=[])
        first_world = building(x=4, y=5, footprint=(1, 1))
        manager.observe("order-1", world=[first_world], builders=[1])

        clock.update(game_s=11, base_seq=4)
        second = manager.tick("order-1", builders=[1], game_s=11, world=[first_world])
        self.assertEqual(len(transport.commands), 2)
        self.assertEqual(second.items[1].stage, ReceiptStage.ACCEPTED)
        self.assertEqual(executor.receipt_for("request-order-1:second").stage, ReceiptStage.ACCEPTED)
        second_world = building(kind="factory", x=8, y=5, footprint=(1, 1))
        done = manager.observe("order-1", world=[first_world, second_world], builders=[1])
        self.assertEqual(done.stage, ReceiptStage.DONE)

    def test_order_is_sequential_and_partial_construction_is_partial(self):
        items = [
            {
                "item_id": "first",
                "kind": "build",
                "action": "b_turret",
                "building": "turret",
                "target": [4, 5],
                "footprint": [1, 1],
            },
            {
                "item_id": "second",
                "kind": "build",
                "action": "b_factory",
                "building": "factory",
                "target": [8, 5],
                "footprint": [2, 2],
            },
        ]
        self.manager.submit(self.order(items=items))
        self.manager.start("order-1", builders=[1], game_s=10, world=[])
        self.assertEqual(len(self.transport.commands), 1)
        self.assertEqual(self.transport.commands[0].payload["item_id"], "first")

        partial = self.manager.observe("order-1", world=[building(x=4, y=5, footprint=(1, 1))])
        self.assertEqual(partial.stage, ReceiptStage.PARTIAL)
        self.manager.tick(
            "order-1",
            builders=[1],
            game_s=10,
            world=[building(x=4, y=5, footprint=(1, 1))],
        )
        self.assertEqual(len(self.transport.commands), 2)
        self.assertEqual(self.transport.commands[1].payload["item_id"], "second")

    def test_recycle_then_build_is_explicit_and_ordered(self):
        items = [
            {
                "item_id": "remove",
                "kind": "recycle",
                "action": "recycle",
                "building": "turret",
                "target": [4, 5],
                "footprint": [1, 1],
                "target_unit_id": 99,
            },
            {
                "item_id": "replace",
                "kind": "build",
                "action": "b_factory",
                "building": "factory",
                "target": [4, 5],
                "footprint": [1, 1],
            },
        ]
        self.manager.submit(self.order(items=items))
        self.manager.start(
            "order-1",
            builders=[1],
            game_s=10,
            world=[building(x=4, y=5, footprint=(1, 1))],
        )
        self.assertEqual(self.transport.commands[0].verb, "recycle")
        self.assertEqual(self.transport.commands[0].payload["recycle_target"], 99)

        self.manager.observe("order-1", world=[], builders=[1])
        self.manager.tick("order-1", builders=[1], game_s=10, world=[])
        self.assertEqual([command.verb for command in self.transport.commands], ["recycle", "build"])
        self.assertEqual(self.transport.commands[1].payload["item_id"], "replace")

    def test_builder_death_fails_without_automatic_replacement(self):
        self.manager.submit(self.order())
        self.manager.start("order-1", builders=[1], game_s=10, world=[])
        failed = self.manager.observe("order-1", world=[], builders=[])
        self.assertEqual(failed.stage, ReceiptStage.PARTIAL)
        self.assertIn("no automatic replacement", failed.error)
        self.manager.tick("order-1", builders=[2], game_s=10, world=[])
        self.assertEqual(len(self.transport.commands), 1)


    def test_failed_revision_keeps_original_reservations(self):
        self.manager.submit(self.order())
        other_items = [{
            "item_id": "other",
            "kind": "build",
            "action": "b_turret",
            "building": "turret",
            "target": [10, 10],
            "footprint": [1, 1],
        }]
        self.manager.submit(self.order("other", items=other_items))
        revised = self.order(revision=2, items=other_items)
        self.assertEqual(self.manager.submit(revised).stage, ReceiptStage.FAILED)

        overlapping_original = self.order("third")
        self.assertEqual(self.manager.submit(overlapping_original).stage, ReceiptStage.FAILED)

    def test_non_rectangular_cells_survive_dispatch_and_observation(self):
        footprint = {"width": 2, "height": 2, "cells": [[0, 0], [1, 1]]}
        self.manager.submit(self.order(items=[{
            "item_id": "l-shape",
            "kind": "build",
            "action": "b_special",
            "building": "special",
            "target": [4, 5],
            "footprint": footprint,
        }]))
        cells = self.manager.layout_cells("order-1")["l-shape"]
        self.assertEqual({tuple(cell.as_list()) for cell in cells}, {(4, 5), (5, 6)})

        self.manager.start(
            "order-1",
            builders=[1],
            game_s=10,
            world=[building(kind="wall", x=5, y=5, footprint=(1, 1))],
        )
        command = self.transport.commands[0]
        self.assertEqual(command.payload["footprint"], footprint)
        self.assertEqual(command.payload["footprint_cells"], [[4, 5], [5, 6]])
        observed = building(kind="special", x=4, y=5, footprint=(1, 1))
        observed["footprint"] = footprint
        done = self.manager.observe("order-1", world=[observed], builders=[1])
        self.assertEqual(done.stage, ReceiptStage.DONE)

    def test_explicit_incomplete_flag_is_not_overridden_by_default_progress(self):
        self.manager.submit(self.order())
        self.manager.start("order-1", builders=[1], game_s=10, world=[])
        observed = building()
        observed["complete"] = False
        del observed["prog"]
        result = self.manager.observe("order-1", world=[observed], builders=[1])
        self.assertNotEqual(result.stage, ReceiptStage.DONE)

    def test_unknown_observed_footprint_never_defaults_to_one_cell(self):
        self.manager.submit(self.order())
        self.manager.start("order-1", builders=[1], game_s=10, world=[])
        observed = building(footprint=(1, 1))
        observed["footprint"] = "unknown"
        result = self.manager.observe("order-1", world=[observed], builders=[1])
        self.assertEqual(result.stage, ReceiptStage.PARTIAL)
        self.assertIn("footprint is unknown", result.error)
        self.assertNotEqual(result.stage, ReceiptStage.DONE)

    def test_bad_observation_is_reported_without_crashing_the_loop(self):
        self.manager.submit(self.order())
        self.manager.start("order-1", builders=[1], game_s=10, world=[])
        result = self.manager.observe("order-1", world={"own": [None]}, builders=[1])
        self.assertEqual(result.stage, ReceiptStage.PARTIAL)
        self.assertIn("invalid observation", result.error)


    def test_upgrade_requires_explicit_existing_target_and_dispatches_to_it(self):
        item = {
            "item_id": "upgrade-1",
            "kind": "upgrade",
            "action": "u_turret_t2",
            "building": "turretT2",
            "target": [4, 5],
            "footprint": [2, 1],
        }
        missing = self.manager.load(make_raw("missing-target", items=[item]))
        self.assertEqual(missing.stage, ReceiptStage.FAILED)
        self.assertIn("target_unit_id", missing.error)

        item["target_unit_id"] = 99
        self.manager.submit(self.order(items=[item]))
        result = self.manager.start(
            "order-1",
            builders=[1],
            game_s=10,
            world=[building(unit_id=99, kind="turret", footprint=(2, 1))],
        )
        self.assertEqual(result.stage, ReceiptStage.ACCEPTED, result.error)
        command = self.transport.commands[0]
        self.assertEqual(command.verb, "upgrade")
        self.assertEqual(command.payload["target_unit_id"], 99)
        self.assertEqual(command.payload["builders"], [1])
        self.assertEqual(command.payload["action"], "u_turret_t2")
        self.assertEqual(command.payload["building"], "turretT2")
        self.assertEqual(command.payload["target"], [4, 5])
        self.assertEqual(command.payload["footprint"], [2, 1])
        self.assertNotIn("recycle_target", command.payload)

    def test_upgrade_rejects_moved_or_mismatched_target_without_substitution(self):
        for order_id, observed in (
            ("moved", building(unit_id=99, kind="turret", x=5, y=5, footprint=(2, 1))),
            ("footprint", building(unit_id=99, kind="turret", footprint=(1, 1))),
            ("incomplete", building(unit_id=99, kind="turret", footprint=(2, 1), prog=0.5)),
        ):
            with self.subTest(order_id=order_id):
                self.manager.submit(self.order(order_id, items=[{
                    "item_id": "upgrade-1",
                    "kind": "upgrade",
                    "action": "u_turret_t2",
                    "building": "turretT2",
                    "target": [4, 5],
                    "footprint": [2, 1],
                    "target_unit_id": 99,
                }]))
                result = self.manager.start(
                    order_id,
                    builders=[1],
                    game_s=10,
                    world=[observed],
                )
                self.assertEqual(result.stage, ReceiptStage.FAILED)
                self.assertIn("explicit upgrade target", result.error)
        self.assertEqual(self.transport.commands, [])

    def test_upgrade_queue_acceptance_does_not_bypass_type_identity_and_progress(self):
        transport = RecordingTransport(lambda command: Receipt(
            command.request_id,
            ReceiptStage.ACCEPTED,
            command.created_game_s,
            accepted_count=1,
            detail={
                "evidence": "upgrade_queue",
                "queue_count_before": 0,
                "queue_count_after": 1,
                "accepted_unit_ids": [99],
            },
        ))
        executor = CommandExecutor(self.tasks, self.roster, transport, base_seq=3)
        manager = WorkOrderManager(executor)
        manager.submit(self.order(items=[{
            "item_id": "upgrade-1",
            "kind": "upgrade",
            "action": "u_turret_t2",
            "building": "turretT2",
            "target": [4, 5],
            "footprint": [2, 1],
            "target_unit_id": 99,
        }]))
        original = building(unit_id=99, kind="turret", footprint=(2, 1))
        accepted_result = manager.start(
            "order-1", builders=[1], game_s=10, world=[original],
        )
        self.assertEqual(accepted_result.stage, ReceiptStage.ACCEPTED)
        receipt = executor.receipt_for("request-order-1:upgrade-1")
        self.assertEqual(receipt.detail["evidence"], "upgrade_queue")
        self.assertEqual(receipt.detail["queue_count_after"], 1)
        self.assertNotEqual(accepted_result.stage, ReceiptStage.DONE)

        still_original = manager.observe("order-1", world=[original], builders=[1])
        self.assertNotEqual(still_original.stage, ReceiptStage.DONE)
        incomplete = building(unit_id=99, kind="turretT2", footprint=(2, 1), prog=0.75)
        upgrading = manager.observe("order-1", world=[incomplete], builders=[1])
        self.assertNotEqual(upgrading.stage, ReceiptStage.DONE)
        replacement = building(unit_id=100, kind="turretT2", footprint=(2, 1))
        substituted = manager.observe("order-1", world=[replacement], builders=[1])
        self.assertNotEqual(substituted.stage, ReceiptStage.DONE)
        moved = building(unit_id=99, kind="turretT2", x=5, y=5, footprint=(2, 1))
        relocated = manager.observe("order-1", world=[moved], builders=[1])
        self.assertNotEqual(relocated.stage, ReceiptStage.DONE)
        resized = building(unit_id=99, kind="turretT2", footprint=(1, 1))
        wrong_footprint = manager.observe("order-1", world=[resized], builders=[1])
        self.assertNotEqual(wrong_footprint.stage, ReceiptStage.DONE)
        complete = building(unit_id=99, kind="turretT2", footprint=(2, 1), prog=1)
        done = manager.observe("order-1", world=[complete], builders=[1])
        self.assertEqual(done.stage, ReceiptStage.DONE)


if __name__ == "__main__":
    unittest.main()
