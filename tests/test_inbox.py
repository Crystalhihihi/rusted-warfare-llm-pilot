import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import GridPoint, InboxMessage, Role, Urgency
from bridge.rts.inbox import Inbox, MessageStatus


def message(message_id, urgency=Urgency.NORMAL, task_id="task-1", game_s=1, valid_until_s=20):
    return InboxMessage(
        message_id,
        Role.LAND,
        Role.COMMANDER,
        task_id,
        game_s,
        valid_until_s,
        f"text-{message_id}",
        urgency,
        GridPoint(3, 4),
    )


class InboxDeliveryTests(unittest.TestCase):
    def test_normal_is_read_next_round_and_urgent_only_at_checkpoint(self):
        inbox = Inbox()
        inbox.post(message("normal", task_id="task-normal"))
        inbox.post(message("urgent", Urgency.URGENT, task_id="task-urgent"))
        normal = inbox.read_next_round(Role.COMMANDER, 2)
        self.assertEqual([item.message_id for item in normal], ["normal"])
        self.assertTrue(normal[0].delivered)
        self.assertEqual(inbox.read_next_round(Role.COMMANDER, 3), [])
        self.assertEqual(inbox.read_urgent(Role.COMMANDER, 3, False), [])
        urgent = inbox.read_urgent(Role.COMMANDER, 3, True)
        self.assertEqual([item.message_id for item in urgent], ["urgent"])
        self.assertEqual(inbox.read_urgent(Role.COMMANDER, 4, True), [])
        self.assertEqual(inbox.status("normal"), MessageStatus.READ)
        self.assertEqual(inbox.status("urgent"), MessageStatus.READ)

    def test_same_task_changes_merge_without_resurrecting_read_messages(self):
        inbox = Inbox()
        self.assertTrue(inbox.post(message("first")))
        self.assertTrue(inbox.post(message("second", game_s=2, valid_until_s=30)))
        pending = inbox.pending(Role.COMMANDER, 2)
        self.assertEqual([item.message_id for item in pending], ["second"])
        self.assertEqual(inbox.status("first"), MessageStatus.MERGED)
        self.assertEqual(inbox.update_count("second"), 1)
        self.assertFalse(inbox.post(message("first")))
        delivered = inbox.read_next_round(Role.COMMANDER, 3)
        self.assertEqual([item.message_id for item in delivered], ["second"])
        self.assertEqual(delivered[0].text, "text-second")
        self.assertEqual(inbox.read_next_round(Role.COMMANDER, 4), [])
        inbox.post(message("new-change", game_s=4))
        self.assertEqual(
            [item.message_id for item in inbox.read_next_round(Role.COMMANDER, 5)],
            ["new-change"],
        )

    def test_urgent_message_is_not_overwritten_by_a_later_normal_update(self):
        inbox = Inbox()
        inbox.post(message("urgent-first", Urgency.URGENT))
        inbox.post(message("normal-update", Urgency.NORMAL, game_s=2))
        normal = inbox.read_next_round(Role.COMMANDER, 3)
        self.assertEqual([item.message_id for item in normal], ["normal-update"])
        delivered = inbox.read_urgent(Role.COMMANDER, 3, True)
        self.assertEqual([item.message_id for item in delivered], ["urgent-first"])
        self.assertEqual(delivered[0].text, "text-urgent-first")

    def test_two_urgent_problems_both_remain_unread(self):
        inbox = Inbox()
        inbox.post(message("urgent-first", Urgency.URGENT))
        inbox.post(message("urgent-second", Urgency.URGENT, game_s=2))
        delivered = inbox.read_urgent(Role.COMMANDER, 3, True)
        self.assertEqual(
            [item.message_id for item in delivered],
            ["urgent-first", "urgent-second"],
        )

    def test_expired_and_duplicate_messages_do_not_repeat(self):
        inbox = Inbox()
        inbox.post(message("short", valid_until_s=5))
        self.assertEqual(inbox.read_next_round(Role.COMMANDER, 6), [])
        self.assertEqual(inbox.status("short"), MessageStatus.EXPIRED)
        self.assertFalse(inbox.post(message("short", valid_until_s=50)))
        self.assertEqual(inbox.read_next_round(Role.COMMANDER, 7), [])
        inbox.post(message(
            "urgent-short", Urgency.URGENT, task_id="task-urgent", valid_until_s=5,
        ))
        self.assertEqual(inbox.read_urgent(Role.COMMANDER, 6, False), [])
        self.assertEqual(inbox.status("urgent-short"), MessageStatus.EXPIRED)

    def test_batch_limit_leaves_unread_for_a_later_round(self):
        inbox = Inbox(max_batch_size=1)
        inbox.post(message("one", task_id="task-1"))
        inbox.post(message("two", task_id="task-2"))
        self.assertEqual(len(inbox.read_next_round(Role.COMMANDER, 2)), 1)
        self.assertEqual(len(inbox.read_next_round(Role.COMMANDER, 3)), 1)
        self.assertEqual(inbox.read_next_round(Role.COMMANDER, 4), [])


class CommanderSummaryTests(unittest.TestCase):
    def test_commander_reads_middle_layer_actions_and_results(self):
        inbox = Inbox()
        inbox.post_action_summary(
            Role.LAND, "task-land", 2, 20,
            "L1 moved to [8, 8]", "accepted; execution pending",
            GridPoint(8, 8), message_id="land-summary-1",
        )
        inbox.post_action_summary(
            Role.AIR, "task-air", 3, 20,
            "A1 held at [4, 6]", "completed",
            GridPoint(4, 6), message_id="air-summary-1",
        )
        summaries = inbox.read_action_summaries(4)
        self.assertEqual({item.sender for item in summaries}, {Role.LAND, Role.AIR})
        self.assertTrue(all(item.recipient == Role.COMMANDER for item in summaries))
        self.assertIn("accepted; execution pending", summaries[0].text)
        self.assertEqual(summaries[0].location, GridPoint(8, 8))
        self.assertEqual(inbox.read_action_summaries(5), [])

    def test_joint_task_merges_per_sender_without_erasing_other_roles(self):
        inbox = Inbox()
        inbox.post_action_summary(
            Role.LAND, "joint-task", 1, 20,
            "L1 moving", "started", message_id="land-joint-1",
        )
        inbox.post_action_summary(
            Role.AIR, "joint-task", 1, 20,
            "A1 scouting", "started", message_id="air-joint-1",
        )
        inbox.post_action_summary(
            Role.LAND, "joint-task", 2, 20,
            "L1 moving", "done", message_id="land-joint-2",
        )
        pending = inbox.pending(Role.COMMANDER, 2)
        self.assertEqual(
            [item.message_id for item in pending], ["air-joint-1", "land-joint-2"],
        )
        self.assertEqual(inbox.status("land-joint-1"), MessageStatus.MERGED)
        self.assertEqual(inbox.status("air-joint-1"), MessageStatus.PENDING)
        summaries = inbox.read_action_summaries(3)
        self.assertEqual(
            [item.message_id for item in summaries], ["air-joint-1", "land-joint-2"],
        )
        self.assertEqual({item.sender for item in summaries}, {Role.LAND, Role.AIR})
        self.assertIn("result: done", summaries[1].text)

    def test_summary_updates_merge_and_urgent_summary_waits_for_checkpoint(self):
        inbox = Inbox()
        inbox.post_action_summary(
            Role.BUILD, "task-build", 1, 20,
            "placed foundation", "started", message_id="build-summary-1",
        )
        inbox.post_action_summary(
            Role.BUILD, "task-build", 2, 20,
            "placed foundation", "done",
            urgency=Urgency.URGENT, message_id="build-summary-2",
        )
        self.assertEqual(inbox.read_action_summaries(3), [])
        summaries = inbox.read_action_summaries(3, urgent_checkpoint=True)
        self.assertEqual([item.message_id for item in summaries], ["build-summary-2"])
        self.assertIn("result: done", summaries[0].text)
        self.assertEqual(inbox.status("build-summary-1"), MessageStatus.MERGED)


if __name__ == "__main__":
    unittest.main()
