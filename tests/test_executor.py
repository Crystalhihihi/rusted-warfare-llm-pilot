import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import Command, Receipt, ReceiptStage, Role, TaskStatus
from bridge.rts.executor import CommandExecutor, RecordingTransport
from bridge.rts.roster import Roster
from bridge.rts.tasks import TaskManager


def accepted_receipt(command):
    units = command.payload.get("units", command.payload.get("builders", []))
    return Receipt(
        command.request_id,
        ReceiptStage.ACCEPTED,
        command.created_game_s,
        accepted_count=len(units),
        detail={"task_id": command.task_id},
    )


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.roster = Roster()
        self.roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L1")
        self.roster.assign_new_units([{"id": 1, "type": "tank"}])
        self.tasks = TaskManager(self.roster)
        self.tasks.load({
            "task_id": "task-1",
            "issuer": "commander",
            "assignee": "land",
            "created_game_s": 10,
            "start_game_s": 10,
            "due_game_s": 30,
            "target": [8, 8],
            "area": {"left": 0, "top": 0, "right": 10, "bottom": 10},
            "success": [{"name": "arrived"}],
            "squad_ids": ["L1"],
            "base_seq": 3,
            "map_version": 1,
        })
        self.tasks.tick(False, 10, lambda predicate, world: False)
        self.transport = RecordingTransport(accepted_receipt)
        self.executor = CommandExecutor(self.tasks, self.roster, self.transport, base_seq=3)

    def command(self, request_id="req-1", **changes):
        values = {
            "request_id": request_id,
            "task_id": "task-1",
            "actor": Role.LAND,
            "verb": "move",
            "created_game_s": 10,
            "valid_until_s": 20,
            "base_seq": 3,
            "payload": {"units": [1], "squad_id": "L1"},
        }
        values.update(changes)
        return Command(**values)

    def test_only_command_contract_is_accepted(self):
        with self.assertRaises(TypeError):
            self.executor.execute({"cmd": "move"}, game_s=10)
        self.assertEqual(self.transport.commands, [])

    def test_execute_checks_and_deduplicates_by_request_id(self):
        command = self.command()
        first = self.executor.execute(command, game_s=10)
        retry = self.executor.execute(command, game_s=11)

        self.assertEqual(first.stage, ReceiptStage.ACCEPTED)
        self.assertEqual(first.accepted_count, 1)
        self.assertIs(retry, first)
        self.assertEqual(len(self.transport.commands), 1)
        self.assertEqual(self.executor.command_for("req-1"), command)

    def test_conflicting_reuse_does_not_replace_original_correlation(self):
        command = self.command()
        original = self.executor.execute(command, game_s=10)
        conflict = self.executor.execute(self.command(verb="stop"), game_s=10)
        self.assertEqual(conflict.stage, ReceiptStage.FAILED)
        self.assertEqual(conflict.detail["error"], "request_id_conflict")
        self.assertIs(self.executor.receipt_for("req-1"), original)
        self.assertEqual(len(self.transport.commands), 1)

    def test_expired_and_not_yet_valid_commands_fail_without_transport(self):
        cases = [
            (self.command("expired"), 21, 3, "command_expired"),
            (self.command("future"), 9, 3, "command_not_yet_valid"),
        ]
        for command, game_s, base_seq, error in cases:
            with self.subTest(error=error):
                receipt = self.executor.execute(command, game_s=game_s, base_seq=base_seq)
                self.assertEqual(receipt.stage, ReceiptStage.FAILED)
                self.assertEqual(receipt.detail["error"], error)
        self.assertEqual(self.transport.commands, [])

    def test_slow_layer_old_base_seq_can_execute(self):
        receipt = self.executor.execute(self.command("slow-old"), game_s=10, base_seq=4)
        self.assertEqual(receipt.stage, ReceiptStage.ACCEPTED)
        self.assertEqual(len(self.transport.commands), 1)

    def test_fast_layer_old_base_seq_is_rejected(self):
        command = self.command("fast-old", actor=Role.FAST)
        receipt = self.executor.execute(command, game_s=10, base_seq=4)
        self.assertEqual(receipt.stage, ReceiptStage.FAILED)
        self.assertEqual(receipt.detail["error"], "stale_base_seq")
        self.assertEqual(self.transport.commands, [])

    def test_future_base_seq_is_rejected_for_fast_and_slow_layers(self):
        for actor in (Role.LAND, Role.FAST):
            with self.subTest(actor=actor):
                command = self.command(f"future-{actor.value}", actor=actor)
                receipt = self.executor.execute(command, game_s=10, base_seq=2)
                self.assertEqual(receipt.stage, ReceiptStage.FAILED)
                self.assertEqual(receipt.detail["error"], "future_base_seq")
        self.assertEqual(self.transport.commands, [])

    def test_pending_cancelled_and_wrong_actor_cannot_execute(self):
        pending_tasks = TaskManager(self.roster)
        pending_tasks.load({
            "task_id": "task-1",
            "issuer": "commander",
            "assignee": "land",
            "created_game_s": 10,
            "start_game_s": 20,
            "due_game_s": 30,
            "target": [8, 8],
            "area": {"left": 0, "top": 0, "right": 10, "bottom": 10},
            "success": [{"name": "arrived"}],
            "squad_ids": ["L1"],
            "base_seq": 3,
            "map_version": 1,
        })
        pending_executor = CommandExecutor(pending_tasks, self.roster, self.transport, base_seq=3)
        pending = pending_executor.execute(self.command("pending"), game_s=10)
        self.assertEqual(pending.detail["error"], "task_not_running")

        wrong_actor = self.executor.execute(self.command("actor", actor=Role.BUILD), game_s=10)
        self.assertEqual(wrong_actor.detail["error"], "actor_not_task_assignee")

        self.tasks.cancel("task-1", actor=Role.LAND, game_s=11)
        cancelled = self.executor.execute(self.command("cancelled"), game_s=11)
        self.assertEqual(cancelled.detail["error"], "task_not_running")
        self.assertEqual(self.transport.commands, [])

    def test_every_unit_must_belong_to_a_squad_claimed_by_task(self):
        wrong_unit = self.executor.execute(self.command("wrong-unit", payload={"units": [999]}), game_s=10)
        self.assertEqual(wrong_unit.stage, ReceiptStage.FAILED)
        self.assertEqual(wrong_unit.detail["error"], "unit_not_in_task_squad")
        self.assertEqual(self.transport.commands, [])

        self.roster.release_task("task-1")
        unclaimed = self.executor.execute(self.command("unclaimed"), game_s=10)
        self.assertEqual(unclaimed.detail["error"], "squad_not_claimed_by_task")

    def test_fast_layer_can_command_only_one_owned_squad_and_cannot_build(self):
        fast = self.executor.execute(self.command("fast", actor=Role.FAST), game_s=10)
        self.assertEqual(fast.stage, ReceiptStage.ACCEPTED)

        build = self.executor.execute(self.command("fast-build", actor=Role.FAST, verb="build"), game_s=10)
        self.assertEqual(build.stage, ReceiptStage.FAILED)
        self.assertEqual(build.detail["error"], "fast_role_forbidden_verb")
        self.assertEqual(len(self.transport.commands), 1)

    def test_transport_failure_has_no_automatic_alternative_or_retry(self):
        def fail(command):
            raise RuntimeError("link unavailable")

        transport = RecordingTransport(fail)
        executor = CommandExecutor(self.tasks, self.roster, transport, base_seq=3)
        command = self.command()
        first = executor.execute(command, game_s=10)
        retry = executor.execute(command, game_s=11)
        self.assertEqual(first.stage, ReceiptStage.FAILED)
        self.assertEqual(first.detail["error"], "transport_error")
        self.assertIs(retry, first)
        self.assertEqual(len(transport.commands), 1)

    def test_unknown_or_mismatched_receipt_does_not_update_original(self):
        original = self.executor.execute(self.command(), game_s=10)
        self.assertFalse(self.executor.record_receipt(Receipt("other", ReceiptStage.DONE, 10, 1)))
        self.assertFalse(self.executor.record_receipt(Receipt(
            "req-1",
            ReceiptStage.DONE,
            11,
            1,
            {"task_id": "another-task"},
        )))
        self.assertFalse(self.executor.record_receipt({"request_id": "req-1", "stage": "done"}))
        self.assertIs(self.executor.receipt_for("req-1"), original)

    def test_receipt_regression_does_not_hide_progress(self):
        self.executor.execute(self.command(), game_s=10)
        started = Receipt("req-1", ReceiptStage.STARTED, 11, 1)
        self.assertTrue(self.executor.record_receipt(started))
        self.assertFalse(self.executor.record_receipt(Receipt("req-1", ReceiptStage.ACCEPTED, 12, 1)))
        self.assertIs(self.executor.receipt_for("req-1"), started)

    def test_partial_receipt_is_not_done(self):
        transport = RecordingTransport(lambda command: Receipt(
            command.request_id,
            ReceiptStage.PARTIAL,
            command.created_game_s,
            accepted_count=1,
        ))
        executor = CommandExecutor(self.tasks, self.roster, transport, base_seq=3)
        receipt = executor.execute(self.command(), game_s=10)
        self.assertEqual(receipt.stage, ReceiptStage.PARTIAL)
        self.assertNotEqual(receipt.stage, ReceiptStage.DONE)


    def test_malformed_receipt_detail_is_rejected_without_losing_correlation(self):
        original = self.executor.execute(self.command(), game_s=10)
        malformed = Receipt("req-1", ReceiptStage.DONE, 11, 1, [])
        self.assertFalse(self.executor.record_receipt(malformed))
        self.assertIs(self.executor.receipt_for("req-1"), original)

    def test_unknown_task_has_a_stable_error_code(self):
        receipt = self.executor.execute(self.command("missing", task_id="missing"), game_s=10)
        self.assertEqual(receipt.stage, ReceiptStage.FAILED)
        self.assertEqual(receipt.detail["error"], "unknown_task")
        self.assertEqual(self.transport.commands, [])

    def test_zero_integer_unit_id_is_rejected_before_transport(self):
        command = self.command("zero-unit", payload={"units": [0]})
        receipt = self.executor.execute(command, game_s=10)
        self.assertEqual(receipt.stage, ReceiptStage.FAILED)
        self.assertEqual(receipt.detail["error"], "invalid_unit_ids")
        self.assertIn("positive", receipt.detail["message"])
        self.assertEqual(self.transport.commands, [])


if __name__ == "__main__":
    unittest.main()
