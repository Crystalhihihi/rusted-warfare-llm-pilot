import json
import socket
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import Command, ReceiptStage, Role
from bridge.rts.game_link import GameLink


HELLO = {"type": "hello", "protocol": 1, "time_unit": "game_seconds", "coordinate_unit": "grid"}
MAP = {
    "type": "map", "complete": True, "match_id": "m1", "seq": 1,
    "game_s": 0, "width": 1, "height": 1, "rows": ["."], "resources": [],
}
SNAPSHOT = {
    "type": "snapshot", "match_id": "m1", "seq": 2, "game_s": 5,
    "team": {"funds": 100}, "own": [{
        "id": 7, "type": "builder", "x": 0, "y": 0, "hp": 100,
        "max_hp": 100, "can_build": True, "building": False,
    }], "visible_enemies": [],
}


class FakeAgent:
    def __init__(self, old=False):
        self.old = old
        self.commands = []
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        client = None
        reader = None
        try:
            client, _ = self.server.accept()
            reader = client.makefile("r", encoding="utf-8")
            if self.old:
                client.sendall((json.dumps(SNAPSHOT) + "\n").encode())
                return
            for message in (HELLO, MAP, SNAPSHOT):
                client.sendall((json.dumps(message) + "\n").encode())
            line = reader.readline()
            if line:
                self.commands.append(json.loads(line))
                receipt = {
                    "type": "receipt", "request_id": self.commands[0]["request_id"],
                    "task_id": "task-1", "stage": "accepted", "game_s": 6,
                    "accepted_count": 1, "detail": {"evidence": "waypoint"},
                }
                client.sendall((json.dumps(receipt) + "\n").encode())
        except (OSError, ValueError):
            pass
        finally:
            if reader is not None:
                reader.close()
            if client is not None:
                client.close()

    def close(self):
        self.server.close()


class GameLinkTests(unittest.TestCase):
    def test_snapshot_preserves_real_footprint_offsets_and_unknown(self):
        link = GameLink()
        raw = {
            "id": 8, "type": "factory", "domain": "build", "x": 5, "y": 6,
            "hp": 100, "max_hp": 100, "building": True,
            "footprint": {"w": 3, "h": 2, "ox": -1, "oy": -1},
            "actions": ["b_turret", "s_builder"],
            "action_details": [{
                "id": "b_turret", "target_type": "turret", "building": True,
                "footprint": {"w": 2, "h": 2, "ox": 0, "oy": 0},
            }],
        }
        observed = link._unit(raw)
        self.assertEqual(observed.footprint, (3, 2, -1, -1))
        self.assertEqual(observed.summary()["footprint"], raw["footprint"])
        self.assertEqual(observed.available_actions, ("b_turret", "s_builder"))
        self.assertEqual(observed.summary()["available_actions"], raw["actions"])
        self.assertEqual(observed.summary()["action_details"], raw["action_details"])
        self.assertFalse(observed.delegated)
        raw["delegated"] = True
        self.assertTrue(link._unit(raw).delegated)
        raw["delegated"] = "yes"
        with self.assertRaises(ValueError):
            link._unit(raw)
        del raw["delegated"]
        raw["footprint"] = "unknown"
        self.assertIsNone(link._unit(raw).footprint)
        raw["footprint"] = {"w": 1, "h": 1}
        with self.assertRaises(ValueError):
            link._unit(raw)

    def test_menu_background_is_not_accepted_as_a_playable_match(self):
        link = GameLink()
        menu_map = dict(MAP, path="maps/menu_background/menu3.tmx")
        link._accept_map(menu_map)
        link._accept_snapshot(SNAPSHOT)
        self.assertTrue(link.menu_background)
        self.assertIsNone(link.observations.latest)
        link._accept_map(dict(MAP, path="maps/skirmish/test.tmx"))
        link._accept_snapshot(SNAPSHOT)
        self.assertFalse(link.menu_background)
        self.assertIsNotNone(link.observations.latest)

    def test_build_target_translation_matches_single_and_multi_builder_contracts(self):
        link = GameLink()
        multi = Command(
            "multi", "task-1", Role.BUILD, "build", 1, 20, 2,
            {"builders": [7, 8], "action": "b_turret", "target": [4, 5]},
        )
        translated = link._command_payload(multi)
        self.assertEqual(translated["target"], [4, 5])
        self.assertNotIn("x", translated)
        self.assertNotIn("y", translated)
        single = Command(
            "single", "task-1", Role.BUILD, "build", 1, 20, 2,
            {"builder": 7, "action": "b_turret", "target": [4, 5]},
        )
        translated = link._command_payload(single)
        self.assertEqual((translated["x"], translated["y"]), (4, 5))
        self.assertNotIn("target", translated)

    def test_delegate_combines_squad_and_explicit_production_facility(self):
        link = GameLink()
        command = Command(
            "delegate", "task-1", Role.BUILD, "delegate", 1, 20, 2,
            {"unit_ids": [7], "infrastructure_ids": [9]},
        )
        translated = link._command_payload(command)
        self.assertEqual(translated["unit_ids"], [7, 9])
        self.assertNotIn("infrastructure_ids", translated)

    def test_real_socket_snapshot_command_and_receipt(self):
        agent = FakeAgent()
        link = GameLink(port=agent.port)
        receipts = []
        link.on_receipt = receipts.append
        link.start()
        try:
            deadline = 20
            while link.observations.latest is None and deadline:
                link.wait_for_update(0.05)
                deadline -= 1
            current = link.observations.latest
            self.assertIsNotNone(current)
            self.assertEqual(current.own[0].domain, "build")
            self.assertIsNone(current.income)
            command = Command(
                "req-1", "task-1", Role.BUILD, "build", 1, 20, 2,
                {"builder": 7, "action": "b_extractorT1", "target": [0, 0]},
            )
            self.assertIsNone(link.send(command))
            deadline = 20
            while not receipts and deadline:
                link.wait_for_update(0.05)
                deadline -= 1
            self.assertEqual(receipts[0].stage, ReceiptStage.ACCEPTED)
            sent = agent.commands[0]
            self.assertEqual(sent["valid_until"], 20)
            self.assertEqual(sent["payload"]["x"], 0)
            self.assertEqual(sent["payload"]["builder"], 7)
            self.assertEqual(sent["match_id"], "m1")
        finally:
            link.stop()
            agent.close()

    def test_old_agent_is_rejected(self):
        agent = FakeAgent(old=True)
        link = GameLink(port=agent.port)
        with self.assertRaises(RuntimeError):
            link.start()
        link.stop()
        agent.close()

    def test_non_positive_or_duplicate_ids_never_reach_socket(self):
        agent = FakeAgent()
        link = GameLink(port=agent.port)
        link.start()
        try:
            while link.observations.latest is None:
                link.wait_for_update(0.05)
            for ids in ([0], [1, 1], []):
                with self.subTest(ids=ids):
                    command = Command(
                        f"bad-{ids}", "task-1", Role.LAND, "move", 1, 20, 2,
                        {"unit_ids": ids, "target": [0, 0]},
                    )
                    with self.assertRaises(ValueError):
                        link.send(command)
        finally:
            link.stop()
            agent.close()


if __name__ == "__main__":
    unittest.main()
