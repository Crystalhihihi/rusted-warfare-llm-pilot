import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts import persistence
from bridge.rts.contracts import GridPoint, Role
from bridge.rts.journal import ActionEvent, ActionJournal
from bridge.rts.persistence import append_jsonl, atomic_write_json, read_json


class PersistenceTests(unittest.TestCase):
    def test_concurrent_writes_never_leave_partial_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "task.json"
            errors = []

            def write(value):
                try:
                    for _ in range(20):
                        atomic_write_json(path, {"value": value, "text": "x" * 1000})
                        read_json(path)
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=write, args=(i,)) for i in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            self.assertIn(read_json(path)["value"], range(6))
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

    @unittest.skipUnless(os.name == "nt", "Windows sharing retry")
    def test_atomic_write_retries_replace_permission(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "task.json"
            real_replace = persistence.os.replace
            attempts = 0

            def locked_then_replace(source, target):
                nonlocal attempts
                attempts += 1
                if attempts <= 2:
                    raise PermissionError(13, "sharing violation")
                real_replace(source, target)

            with mock.patch.object(persistence.os, "replace", side_effect=locked_then_replace), \
                    mock.patch.object(persistence.time, "sleep"):
                atomic_write_json(path, {"value": 3})

            self.assertEqual(attempts, 3)
            self.assertEqual(read_json(path), {"value": 3})

    @unittest.skipUnless(os.name == "nt", "Windows sharing retry")
    def test_read_json_retries_open_permission(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "task.json"
            path.write_text('{"value": 3}\n', encoding="utf-8")
            real_open = Path.open
            attempts = 0

            def locked_then_open(target, *args, **kwargs):
                nonlocal attempts
                if target == path and not args and attempts < 2:
                    attempts += 1
                    raise PermissionError(13, "sharing violation")
                return real_open(target, *args, **kwargs)

            with mock.patch.object(Path, "open", new=locked_then_open), \
                    mock.patch.object(persistence.time, "sleep"):
                self.assertEqual(read_json(path), {"value": 3})

            self.assertEqual(attempts, 2)

    @unittest.skipUnless(os.name == "nt", "Windows sharing retry")
    def test_append_jsonl_retries_open_permission(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            real_open = Path.open
            attempts = 0

            def locked_then_open(target, *args, **kwargs):
                nonlocal attempts
                if target == path and args == ("a",) and attempts < 2:
                    attempts += 1
                    raise PermissionError(13, "sharing violation")
                return real_open(target, *args, **kwargs)

            with mock.patch.object(Path, "open", new=locked_then_open), \
                    mock.patch.object(persistence.time, "sleep"):
                append_jsonl(path, {"value": 3})

            self.assertEqual(attempts, 2)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"value": 3})

    @unittest.skipUnless(os.name == "nt", "Windows sharing retry")
    def test_persistent_replace_permission_is_not_swallowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "task.json"
            with mock.patch.object(
                    persistence.os, "replace", side_effect=PermissionError(13, "denied")
            ) as replace, mock.patch.object(persistence.time, "sleep"):
                with self.assertRaises(PermissionError):
                    atomic_write_json(path, {"value": 3})

            self.assertEqual(replace.call_count, persistence._WINDOWS_PERMISSION_ATTEMPTS)
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])


class JournalTests(unittest.TestCase):
    def event(self, actor=Role.LAND, squads=("L1",), audience=()):
        return ActionEvent(
            "m1", 3, 20, actor, "task", "task-1", "advance to grid 8,8",
            location=GridPoint(8, 8), squad_ids=squads, audience=audience,
        )

    def test_commander_can_see_middle_actions(self):
        journal = ActionJournal()
        event = self.event()
        journal.publish(event)
        self.assertEqual(journal.for_role(Role.COMMANDER)[0]["text"], "advance to grid 8,8")
        self.assertEqual(journal.task_timeline("task-1")[0]["location"], [8, 8])

    def test_roles_only_get_their_own_or_addressed_events(self):
        journal = ActionJournal()
        journal.publish(self.event())
        self.assertEqual(len(journal.for_role(Role.LAND)), 1)
        self.assertEqual(journal.for_role(Role.AIR), [])
        journal.publish(self.event(actor=Role.AIR, squads=("A1",), audience=(Role.LAND,)))
        self.assertEqual(len(journal.for_role(Role.LAND)), 2)

    def test_fast_view_is_limited_to_its_squads(self):
        journal = ActionJournal()
        journal.publish(self.event())
        journal.publish(self.event(squads=("L2",)))
        self.assertEqual(len(journal.for_squads({"L1"})), 1)

    def test_duplicate_delivery_is_idempotent(self):
        journal = ActionJournal()
        event = self.event()
        journal.publish(event)
        journal.publish(event)
        self.assertEqual(len(journal.events), 1)

    def test_system_cannot_invent_model_decisions(self):
        with self.assertRaises(ValueError):
            self.event(actor=Role.SYSTEM)


if __name__ == "__main__":
    unittest.main()
