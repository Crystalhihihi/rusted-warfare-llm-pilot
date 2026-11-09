import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import Role
from bridge.rts.runtime import RTSRuntime
from bridge.rts.settings import load_settings
from bridge.rts.single_instance import ControlLock


class SettingsTests(unittest.TestCase):
    def test_config_has_five_roles_and_selected_models(self):
        root = Path(__file__).resolve().parents[1]
        settings = load_settings(root / "config.toml")
        self.assertEqual(len(settings.roles), 5)
        self.assertEqual(settings.models[Role.COMMANDER.value].effort, "high")
        self.assertEqual(settings.models[Role.LAND.value].effort, "max")
        self.assertEqual(settings.fast_model, "Qwen/Qwen3.5-27B")
        self.assertFalse(settings.allow_forced_interrupt)
        self.assertNotIn("key", settings.match_directory.name.lower())

    def test_config_can_select_only_the_seats_needed_for_a_test(self):
        root = Path(__file__).resolve().parents[1]
        config = root.joinpath("config.toml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory(prefix="rts-settings-test-") as directory:
            path = Path(directory) / "config.toml"
            path.write_text(
                config.replace(
                    'roles = ["commander", "land", "build", "air", "navy"]',
                    'roles = ["build"]',
                ),
                encoding="utf-8",
            )
            settings = load_settings(path)
        self.assertEqual(settings.roles, (Role.BUILD,))
        self.assertEqual(set(settings.models), {"build"})

    def test_local_fast_key_loads_without_printing_and_environment_wins(self):
        import os
        from unittest.mock import patch
        from bridge.pilot import _load_fast_key

        with tempfile.TemporaryDirectory(prefix="rts-secret-test-") as directory:
            root = Path(directory)
            root.joinpath("secret.toml").write_text('[fast]\napi_key = "test-only-key"\n', encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True):
                _load_fast_key(root, "SILICONFLOW_API_KEY")
                self.assertEqual(os.environ["SILICONFLOW_API_KEY"], "test-only-key")
                os.environ["SILICONFLOW_API_KEY"] = "existing-key"
                _load_fast_key(root, "SILICONFLOW_API_KEY")
                self.assertEqual(os.environ["SILICONFLOW_API_KEY"], "existing-key")


class RealRunDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="rts-real-run-tests-")
        root = Path(__file__).resolve().parents[1]
        self.settings = replace(
            load_settings(root / "config.toml"),
            match_directory=Path(self.temporary.name) / "matches",
        )
        self.runtimes = []

    def tearDown(self):
        for runtime in self.runtimes:
            runtime.close()
        self.temporary.cleanup()

    def create_runtime(self, **kwargs):
        runtime = RTSRuntime.create_real(self.settings, **kwargs)
        self.runtimes.append(runtime)
        return runtime

    def test_default_start_uses_new_independent_run_directory_every_time(self):
        legacy_build = self.settings.match_directory / "controller" / "roles" / "build"
        (legacy_build / "tasks").mkdir(parents=True)
        (legacy_build / "tasks" / "legacy.json").write_text("{}", encoding="utf-8")
        (legacy_build / "feedback.jsonl").write_text('{"text":"legacy"}\n', encoding="utf-8")

        first = self.create_runtime()
        first_root = first.work_root
        first.role_paths[Role.BUILD].tasks.joinpath("previous.json").write_text("{}", encoding="utf-8")
        first.role_paths[Role.BUILD].feedback.write_text('{"text":"previous run"}\n', encoding="utf-8")
        first.close()

        second = self.create_runtime()
        second_root = second.work_root
        runs_root = (self.settings.match_directory / "runs").resolve()
        self.assertEqual(first_root.parent, runs_root)
        self.assertEqual(second_root.parent, runs_root)
        self.assertTrue(first_root.name.startswith("run-"))
        self.assertTrue(second_root.name.startswith("run-"))
        self.assertNotEqual(first_root, second_root)
        self.assertNotEqual(second_root, self.settings.match_directory / "controller")
        self.assertTrue(second_root.is_dir())
        self.assertEqual(second.tasks.tasks, {})
        self.assertFalse(second.role_paths[Role.BUILD].tasks.joinpath("legacy.json").exists())
        self.assertFalse(second.role_paths[Role.BUILD].tasks.joinpath("previous.json").exists())
        self.assertFalse(second.role_paths[Role.BUILD].feedback.exists())

    def test_explicit_work_root_keeps_existing_directory_behavior(self):
        explicit = self.settings.match_directory / "controller"
        workbook = explicit / "roles" / "build" / "workbook.json"
        workbook.parent.mkdir(parents=True)
        workbook.write_text('{"role":"build","marker":"preserved"}', encoding="utf-8")

        runtime = self.create_runtime(work_root=explicit)

        self.assertEqual(runtime.work_root, explicit.resolve())
        self.assertFalse((self.settings.match_directory / "runs").exists())
        self.assertEqual(json.loads(workbook.read_text(encoding="utf-8"))["marker"], "preserved")

    def test_role_receives_exact_resource_cells_without_full_map_dump(self):
        runtime = self.create_runtime()
        runtime.game_link.map_data = {
            "width": 300, "height": 200,
            "rows": ["not sent to the role"],
            "resources": [{"x": 223, "y": 130}, {"x": 203, "y": 130}],
        }
        brief = runtime.role_input(Role.BUILD)["map"]
        self.assertEqual(brief["width"], 300)
        self.assertEqual(brief["height"], 200)
        self.assertEqual(brief["resource_cells"], [[203, 130], [223, 130]])
        self.assertNotIn("rows", brief)

    def test_run_directory_creation_failure_is_not_hidden_by_legacy_fallback(self):
        match_directory = Path(self.temporary.name) / "blocked-matches"
        legacy = match_directory / "controller"
        legacy.mkdir(parents=True)
        marker = legacy / "marker.txt"
        marker.write_text("must not be used", encoding="utf-8")
        (match_directory / "runs").write_text("not a directory", encoding="utf-8")
        settings = replace(self.settings, match_directory=match_directory)

        with self.assertRaises(OSError):
            RTSRuntime.create_real(settings)

        self.assertEqual(marker.read_text(encoding="utf-8"), "must not be used")


class ControlLockTests(unittest.TestCase):
    def test_second_controller_is_rejected(self):
        first = ControlLock(port=42391)
        second = ControlLock(port=42391)
        first.acquire()
        try:
            with self.assertRaises(RuntimeError):
                second.acquire()
        finally:
            first.release()
        second.acquire()
        second.release()


if __name__ == "__main__":
    unittest.main()
