import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import (
    Command,
    GridArea,
    GridPoint,
    InboxMessage,
    Predicate,
    Receipt,
    ReceiptStage,
    Role,
    Task,
    Urgency,
)


def make_task(**changes):
    values = {
        "task_id": "task-1",
        "issuer": Role.COMMANDER,
        "assignee": Role.LAND,
        "created_game_s": 10,
        "start_game_s": 12,
        "due_game_s": 30,
        "target": GridPoint(8, 8),
        "area": GridArea(0, 0, 10, 10),
        "success": (Predicate("at_point", ("L1", "8", "8", "2")),),
        "base_seq": 3,
        "map_version": 1,
    }
    values.update(changes)
    return Task(**values)


class GridTests(unittest.TestCase):
    def test_point_requires_integer_grid_coordinates(self):
        with self.assertRaises(ValueError):
            GridPoint(1.5, 2)
        self.assertEqual(GridPoint.from_value([3, 4]).as_list(), [3, 4])

    def test_area_contains_target(self):
        area = GridArea(2, 3, 8, 9)
        self.assertTrue(area.contains(GridPoint(2, 9)))
        self.assertFalse(area.contains(GridPoint(1, 9)))
        with self.assertRaises(ValueError):
            make_task(target=GridPoint(20, 20))


class TaskTests(unittest.TestCase):
    def test_task_requires_observable_success_and_time_window(self):
        with self.assertRaises(ValueError):
            make_task(success=())
        with self.assertRaises(ValueError):
            make_task(start_game_s=31)
        self.assertEqual(make_task().status.value, "pending")

    def test_edit_requires_a_new_revision(self):
        task = make_task()
        revised = task.editable_copy(due_game_s=40)
        self.assertEqual(revised.revision, 2)
        self.assertEqual(revised.due_game_s, 40)
        self.assertEqual(task.revision, 1)


class CommandAndReceiptTests(unittest.TestCase):
    def command(self, actor=Role.FAST):
        return Command("req-1", "task-1", actor, "stop", 10, 12, 3, {"units": [1]})

    def test_fast_role_can_only_use_explicit_command_contract(self):
        command = self.command()
        self.assertFalse(command.expired(12))
        self.assertTrue(command.expired(13))
        with self.assertRaises(ValueError):
            self.command(Role.SYSTEM)

    def test_receipt_does_not_turn_received_into_accepted(self):
        received = Receipt("req-1", ReceiptStage.RECEIVED, 10)
        self.assertEqual(received.accepted_count, 0)
        accepted = Receipt("req-1", ReceiptStage.ACCEPTED, 10, accepted_count=1)
        self.assertEqual(accepted.accepted_count, 1)

    def test_zero_accepted_actions_cannot_succeed(self):
        for stage in (ReceiptStage.ACCEPTED, ReceiptStage.STARTED, ReceiptStage.DONE):
            with self.assertRaises(ValueError):
                Receipt("req-1", stage, 10, accepted_count=0)
        failed = Receipt("req-1", ReceiptStage.FAILED, 10, accepted_count=0)
        self.assertTrue(failed.stage.terminal)


class InboxTests(unittest.TestCase):
    def test_message_has_recipient_location_and_expiry(self):
        message = InboxMessage(
            "msg-1", Role.LAND, Role.COMMANDER, "task-1", 10, 15,
            "six units ready", Urgency.URGENT, GridPoint(4, 5),
        )
        self.assertFalse(message.expired(15))
        self.assertTrue(message.expired(16))
        self.assertEqual(message.location.as_list(), [4, 5])


if __name__ == "__main__":
    unittest.main()
