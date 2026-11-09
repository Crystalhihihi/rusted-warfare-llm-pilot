import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import Command, GridPoint, Receipt, ReceiptStage, Role, TaskStatus
from bridge.rts.executor import RecordingTransport
from bridge.rts.fast import FastLayer, FastOption
from bridge.rts.observations import Observation, ObservationStore, UnitObservation
from bridge.rts.persistence import atomic_write_json
from bridge.rts.roster import Roster
from bridge.rts.runtime import RTSRuntime
from bridge.rts.seats import SEAT_CONFIGS, SLOW_ROLES, SeatReply


def unit(unit_id, unit_type="tank", domain="land", point=(5, 5), *, building=False, progress=1.0, footprint=None, delegated=True):
    return UnitObservation(
        unit_id, unit_type, domain, GridPoint(*point), 100, 100,
        building=building, progress=progress,
        footprint=(1, 1, 0, 0) if building and footprint is None else footprint,
        delegated=delegated,
    )


def observation(seq=1, game_s=10, own=(), match="m1"):
    return Observation(match, seq, game_s, 1, tuple(own), (), funds=1000)


def task(task_id="task-1", *, issuer="build", assignee="build", squad="B1", success=None, base_seq=1, created=10, due=310, revision=1):
    return {
        "task_id": task_id,
        "issuer": issuer,
        "assignee": assignee,
        "created_game_s": created,
        "start_game_s": created,
        "due_game_s": due,
        "target": [4, 5],
        "area": {"left": 0, "top": 0, "right": 20, "bottom": 20},
        "success": success or [{"name": "work_order_observed_done", "args": ["order-1"]}],
        "failure": [],
        "squad_ids": [squad],
        "base_seq": base_seq,
        "map_version": 1,
        "revision": revision,
    }


def order(items=None, *, valid_until=310, base_seq=1):
    return {
        "order_id": "order-1",
        "request_id": "request-order-1",
        "task_id": "task-1",
        "issuer": "build",
        "created_game_s": 10,
        "valid_until_s": valid_until,
        "base_seq": base_seq,
        "items": items if items is not None else [{
            "item_id": "item-1",
            "kind": "build",
            "action": "b_turret",
            "building": "turret",
            "target": [4, 5],
            "footprint": [1, 1],
        }],
    }


def production_plan():
    return {
        "production_id": "production-1",
        "request_id": "request-production-1",
        "task_id": "task-1",
        "issuer": "land",
        "squad_id": "L1",
        "composition": {"land_factory": 1, "tank": 1},
        "priority": 10,
        "created_game_s": 10,
        "valid_until_s": 310,
        "base_seq": 1,
        "items": [{
            "item_id": "tank-1",
            "factory": 10,
            "action": "s_tank",
            "unit_type": "tank",
            "count": 1,
        }],
    }


def accepted(command):
    count = len(command.payload.get("builders", command.payload.get("units", command.payload.get("unit_ids", []))))
    return Receipt(
        command.request_id,
        ReceiptStage.ACCEPTED,
        command.created_game_s,
        accepted_count=count,
        detail={"task_id": command.task_id},
    )


class FakeFastTransport:
    def __init__(self, answer="A"):
        self.answer = answer
        self.calls = []

    def complete(self, payload, timeout_s):
        self.calls.append((payload, timeout_s))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


class BlockingFastTransport(FakeFastTransport):
    def __init__(self, answer="MOVE"):
        super().__init__(answer)
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def complete(self, payload, timeout_s):
        self.calls.append((payload, timeout_s))
        self.started.set()
        try:
            self.release.wait(timeout=3)
            if isinstance(self.answer, BaseException):
                raise self.answer
            return self.answer
        finally:
            self.finished.set()


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="rts-runtime-tests-")
        self.runtimes = []

    def tearDown(self):
        for runtime in self.runtimes:
            runtime.close()
        self.temporary.cleanup()

    def runtime(self, *, roster=None, transport=None, seats=None, fast=None, directive=""):
        runtime = RTSRuntime(
            transport=transport or RecordingTransport(accepted),
            observations=ObservationStore(),
            roster=roster,
            seats=seats,
            fast_layer=fast or FastLayer(FakeFastTransport()),
            work_root=Path(self.temporary.name) / f"runtime-{len(self.runtimes)}",
            seat_cadence_s=30,
            user_directive=directive,
        )
        self.runtimes.append(runtime)
        return runtime

    def test_user_directive_is_visible_without_becoming_a_game_action(self):
        runtime = self.runtime(directive="自主选择造厂和升级")
        runtime.tick(observation(own=[]))
        self.assertEqual(runtime.role_input(Role.BUILD)["user_directive"], "自主选择造厂和升级")
        self.assertEqual(runtime.tasks.tasks, {})
        self.assertEqual(runtime.transport.commands, [])

    def build_runtime(self):
        roster = Roster()
        roster.create_squad(Role.BUILD, {"builder": 1}, squad_id="B1", priority=1)
        runtime = self.runtime(roster=roster)
        runtime.tick(observation(own=[unit(1, "builder", "build", (2, 2))]))
        self.assertEqual(runtime.roster.squad_of(1), "B1")
        return runtime

    def fast_runtime(self, fast_transport, *, unit_count=1, success=None):
        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": unit_count}, squad_id="L1")
        runtime = self.runtime(roster=roster, fast=FastLayer(fast_transport))
        own = [unit(unit_id, point=(2, 2)) for unit_id in range(1, unit_count + 1)]
        runtime.tick(observation(own=own))
        combat_task = task(
            issuer="commander", assignee="land", squad="L1",
            success=success or [{"name": "arrived", "args": ["L1", "4", "5"]}],
        )
        combat_task.update({"kind": "combat", "fast_enabled": True})
        loaded = runtime.load_tasks(combat_task, actor=Role.COMMANDER)
        self.assertTrue(loaded.ok)
        runtime.tick()
        return runtime

    def test_missing_build_squad_is_created_from_current_builders_and_claimed(self):
        runtime = self.runtime()
        builder = unit(1, "builder", "build", (2, 2))
        runtime.tick(observation(own=[builder]))
        loaded = runtime.load_tasks(task(issuer="commander"), actor=Role.COMMANDER)
        self.assertTrue(loaded.ok)
        runtime.tick()
        squad = runtime.roster.get_squad("B1")
        self.assertIsNotNone(squad)
        self.assertEqual(dict(squad.composition), {"builder": 1})
        self.assertEqual(squad.members, (1,))
        self.assertEqual(squad.task_id, "task-1")
        self.assertEqual(runtime.tasks.get("task-1").status, TaskStatus.RUNNING)
        self.assertEqual(runtime.transport.commands, [])

        runtime.tick(observation(seq=2, game_s=11, own=[builder]))
        self.assertEqual(runtime.roster.get_squad("B1").members, (1,))
        self.assertEqual(dict(runtime.roster.get_squad("B1").composition), {"builder": 1})

    def test_missing_squad_without_eligible_candidate_is_not_fabricated(self):
        runtime = self.runtime()
        runtime.tick(observation(own=[
            unit(1, "tank", "land"),
            unit(2, "builder", "build", building=True),
        ]))
        runtime.load_tasks(task(issuer="commander"), actor=Role.COMMANDER)
        report = runtime.tick()
        self.assertIsNone(runtime.roster.get_squad("B1"))
        self.assertEqual(runtime.tasks.get("task-1").status, TaskStatus.PENDING)
        self.assertEqual(runtime.transport.commands, [])
        self.assertTrue(any("no eligible unassigned build units" in error for error in report.errors))
        self.assertIsNone(runtime.roster.squad_of(1))
        self.assertIsNone(runtime.roster.squad_of(2))

    def test_existing_squad_is_not_overwritten_or_expanded(self):
        roster = Roster()
        roster.create_squad(Role.BUILD, {"builder": 1}, squad_id="B1", priority=7)
        roster.assign_new_units([{"id": 1, "type": "builder"}])
        runtime = self.runtime(roster=roster)
        builders = [
            unit(1, "builder", "build"),
            unit(2, "builder", "build"),
        ]
        runtime.tick(observation(own=builders))
        runtime.load_tasks(task(issuer="commander"), actor=Role.COMMANDER)
        runtime.tick()
        squad = runtime.roster.get_squad("B1")
        self.assertEqual(squad.members, (1,))
        self.assertEqual(dict(squad.composition), {"builder": 1})
        self.assertEqual(squad.priority, 7)
        self.assertIsNone(runtime.roster.squad_of(2))
        self.assertEqual(runtime.tasks.get("task-1").status, TaskStatus.RUNNING)

    def test_task_feedback_is_deduplicated_by_text_and_revision(self):
        runtime = self.runtime()
        runtime.tick(observation(own=[]))
        runtime.load_tasks(task(), actor=Role.BUILD)
        runtime.tick()
        runtime.tick(observation(seq=2, game_s=11, own=[]))
        runtime.tick(observation(seq=3, game_s=12, own=[]))

        feedback_path = runtime.role_paths[Role.BUILD].feedback

        def records():
            return [json.loads(line) for line in feedback_path.read_text(encoding="utf-8").splitlines()]

        def missing_squad_errors():
            return [
                record for record in records()
                if not record["ok"] and record["task_id"] == "task-1"
                and "unknown squad B1" in record["text"]
            ]

        self.assertEqual(len(missing_squad_errors()), 1)
        self.assertGreaterEqual(
            len([error for error in runtime.tasks.errors if "unknown squad" in str(error)]),
            3,
        )

        malformed = task()
        malformed["unexpected"] = "changed error"
        changed = runtime.load_tasks(malformed, actor=Role.BUILD)
        self.assertFalse(changed.ok)
        self.assertTrue(any("unknown task fields" in record["text"] for record in records() if not record["ok"]))

        revised = runtime.load_tasks(task(base_seq=3, revision=2), actor=Role.BUILD)
        self.assertTrue(revised.ok)
        runtime.tick(observation(seq=4, game_s=13, own=[]))
        runtime.tick(observation(seq=5, game_s=14, own=[]))
        repeated = missing_squad_errors()
        self.assertEqual(len(repeated), 2)
        self.assertEqual({record["revision"] for record in repeated}, {1, 2})

    def test_no_task_produces_zero_game_actions(self):
        runtime = self.build_runtime()
        runtime.tick(observation(seq=2, game_s=11, own=[unit(1, "builder", "build", (2, 2))]))
        self.assertEqual(runtime.transport.commands, [])
        self.assertEqual(runtime.tasks.tasks, {})

    def test_unknown_completion_predicate_is_rejected_before_task_starts(self):
        runtime = self.runtime()
        loaded = runtime.load_tasks(task(success=[{
            "name": "enemy_destroyed", "args": ["339"],
        }]), actor=Role.BUILD)
        self.assertFalse(loaded.ok)
        self.assertIn("unsupported predicate", str(loaded.errors[0]))
        self.assertIn("predicate_guide", str(loaded.errors[0]))
        self.assertEqual(runtime.tasks.tasks, {})
        self.assertIn("arrived", runtime.role_input(Role.LAND)["predicate_guide"])

    def test_expired_task_notification_does_not_crash_controller(self):
        runtime = self.build_runtime()
        runtime.load_tasks(task(), actor=Role.BUILD)
        runtime.tick()
        expired = observation(seq=2, game_s=311, own=[unit(1, "builder", "build")])
        report = runtime.tick(expired)
        self.assertEqual(runtime.tasks.get("task-1").status, TaskStatus.FAILED)
        self.assertEqual(report.game_s, 311)
        messages = runtime.inbox.pending(Role.COMMANDER, 311)
        self.assertTrue(any(message.task_id == "task-1" and message.valid_until_s == 311 for message in messages))

    def test_role_agents_cover_current_round_rules_and_exact_write_permissions(self):
        runtime = self.runtime()
        permissions = {
            Role.COMMANDER: "`tasks/*.json`",
            Role.BUILD: "`tasks/*.json`、`work_orders/*.json`、`production/*.json`",
            Role.LAND: "`tasks/*.json`、`production/*.json`",
            Role.AIR: "`tasks/*.json`、`production/*.json`",
            Role.NAVY: "`tasks/*.json`、`production/*.json`",
        }
        required_rules = (
            "每轮只依据本轮 prompt 的 `facts`、`inbox`、`tasks`、`journal`、`roster`、`examples`",
            "禁止搜索或读取旧运行、设计文档、源码或其他角色目录",
            "没有任务不得产生游戏动作",
            "回复不充当任务或工单",
            "所有游戏时间及 `base_seq`、`map_version` 等版本信息均取当前 `facts`",
            "目标格子坐标和可观察的成功标准",
            "修改同名 `task_id` 时必须将 `revision` 加 1",
            "不要为等待中的任务编造",
            "示例值不是事实",
            "`accepted` 只表示接受，不等于完成",
            "查看 `feedback`",
        )
        for role, allowed in permissions.items():
            with self.subTest(role=role.value):
                path = runtime.role_paths[role].root / "AGENTS.md"
                self.assertTrue(path.is_file())
                text = path.read_text(encoding="utf-8")
                self.assertIn(f"- 文件权限：只能写当前目录的 {allowed}。", text)
                for rule in required_rules:
                    self.assertIn(rule, text)
                self.assertIn("至少预留 300 游戏秒", text)
                example = runtime.role_input(role)["examples"]["task"]
                self.assertGreaterEqual(example["due_game_s"] - example["created_game_s"], 300)
                if role is Role.COMMANDER:
                    self.assertNotIn("自主创建或修改任务", text)
                else:
                    self.assertIn("可在上述权限内自主创建或修改任务", text)
                    self.assertIn("production", runtime.role_input(role)["examples"])

    def test_short_slow_layer_windows_are_rejected_before_execution(self):
        runtime = self.build_runtime()
        loaded = runtime.load_tasks(task(due=30), actor=Role.BUILD)
        self.assertFalse(loaded.ok)
        self.assertIn("at least 300 game seconds", str(loaded.errors[0]))
        self.assertEqual(runtime.tasks.tasks, {})
        runtime.load_tasks(task(), actor=Role.BUILD)
        result = runtime.load_work_order(order(valid_until=30), actor=Role.BUILD)
        self.assertEqual(result.stage, ReceiptStage.FAILED)
        self.assertIn("at least 300 game seconds", result.error)
        self.assertEqual(runtime.transport.commands, [])

    def test_second_task_cannot_occupy_a_squad_already_assigned(self):
        runtime = self.build_runtime()
        runtime.load_tasks(task(
            task_id="commander-task", issuer="commander",
        ), actor=Role.COMMANDER)
        runtime.tick()
        duplicate = runtime.load_tasks(task(task_id="own-task"), actor=Role.BUILD)
        self.assertFalse(duplicate.ok)
        self.assertIn("already occupied by commander-task", str(duplicate.errors[0]))
        self.assertIsNone(runtime.tasks.get("own-task"))

    def test_expired_task_releases_builder_for_a_new_model_order(self):
        runtime = self.build_runtime()
        runtime.load_tasks(task(), actor=Role.BUILD)
        runtime.load_work_order(order(), actor=Role.BUILD)
        runtime.tick()
        self.assertEqual(runtime.work_orders.result("order-1").stage, ReceiptStage.ACCEPTED)
        runtime.tick(observation(seq=2, game_s=311, own=[unit(1, "builder", "build")]))
        self.assertEqual(runtime.tasks.get("task-1").status, TaskStatus.FAILED)

        runtime.load_tasks(task(
            task_id="task-2", created=311, due=611, base_seq=2,
        ), actor=Role.BUILD)
        second_order = order(valid_until=611, base_seq=2)
        second_order.update({
            "order_id": "order-2", "request_id": "request-order-2",
            "task_id": "task-2", "created_game_s": 311,
        })
        runtime.load_work_order(second_order, actor=Role.BUILD)
        runtime.tick()
        self.assertEqual(runtime.work_orders.result("order-2").stage, ReceiptStage.ACCEPTED)
        self.assertEqual([command.verb for command in runtime.transport.commands], ["build", "build"])

    def test_direct_build_success_also_finalizes_observed_work_order(self):
        runtime = self.build_runtime()
        runtime.load_tasks(task(success=[{
            "name": "built", "args": ["turret", 4, 5],
        }]), actor=Role.BUILD)
        runtime.load_work_order(order(), actor=Role.BUILD)
        runtime.tick()
        complete = unit(20, "turret", "build", (4, 5), building=True)
        runtime.tick(observation(seq=2, game_s=11, own=[unit(1, "builder", "build"), complete]))
        self.assertEqual(runtime.work_orders.result("order-1").stage, ReceiptStage.DONE)
        self.assertEqual(runtime.tasks.get("task-1").status, TaskStatus.DONE)

    def test_upgrade_model_order_delegates_target_and_waits_for_real_completion(self):
        runtime = self.build_runtime()
        builder = unit(1, "builder", "build", (2, 2))
        original = unit(
            99, "turret", "build", (4, 5), building=True,
            footprint=(2, 1, 0, 0), delegated=False,
        )
        runtime.ingest(observation(seq=2, game_s=10, own=[builder, original]))
        runtime.load_tasks(task(base_seq=2), actor=Role.BUILD)
        loaded = runtime.load_work_order(order([{
            "item_id": "upgrade-1",
            "kind": "upgrade",
            "action": "u_turret_t2",
            "building": "turretT2",
            "target": [4, 5],
            "footprint": [2, 1],
            "target_unit_id": 99,
        }], base_seq=2), actor=Role.BUILD)
        self.assertNotEqual(loaded.stage, ReceiptStage.FAILED, loaded.error)
        runtime.tick()
        self.assertEqual(
            [command.verb for command in runtime.transport.commands],
            ["delegate", "upgrade"],
        )
        delegation, upgrade = runtime.transport.commands
        self.assertEqual(delegation.payload["infrastructure_ids"], [99])
        self.assertEqual(upgrade.payload["target_unit_id"], 99)
        self.assertEqual(upgrade.payload["builders"], [1])
        upgrade_result = runtime.work_orders.result("order-1")
        self.assertEqual(
            upgrade_result.stage,
            ReceiptStage.ACCEPTED,
            (upgrade_result.error, runtime.executor.errors),
        )
        self.assertNotEqual(runtime.tasks.get("task-1").status, TaskStatus.DONE)

        incomplete = unit(
            99, "turretT2", "build", (4, 5), building=True, progress=0.5,
            footprint=(2, 1, 0, 0),
        )
        runtime.tick(observation(seq=3, game_s=12, own=[builder, incomplete]))
        self.assertNotEqual(runtime.work_orders.result("order-1").stage, ReceiptStage.DONE)
        complete = unit(
            99, "turretT2", "build", (4, 5), building=True,
            footprint=(2, 1, 0, 0),
        )
        runtime.tick(observation(seq=4, game_s=13, own=[builder, complete]))
        self.assertEqual(runtime.work_orders.result("order-1").stage, ReceiptStage.DONE)
        self.assertEqual(runtime.tasks.get("task-1").status, TaskStatus.DONE)
        self.assertEqual(
            [command.verb for command in runtime.transport.commands],
            ["delegate", "upgrade"],
        )

    def test_upgrade_model_instructions_list_all_explicit_fields(self):
        runtime = self.runtime()
        text = (runtime.role_paths[Role.BUILD].root / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("upgrade", text)
        for field in ("kind", "target_unit_id", "target", "footprint", "action", "building"):
            self.assertIn(f"`{field}`", text)
        self.assertIn("施工队", text)
        self.assertIn("不能新建、自动选择目标或挪动位置", text)

    def test_model_files_to_real_construction_completion(self):
        runtime = self.build_runtime()
        atomic_write_json(runtime.role_paths[Role.BUILD].tasks / "task.json", task())
        atomic_write_json(runtime.role_paths[Role.BUILD].work_orders / "order.json", order())
        runtime.tick()
        self.assertEqual([command.verb for command in runtime.transport.commands], ["build"])
        self.assertEqual(runtime.tasks.get("task-1").status, TaskStatus.RUNNING)
        self.assertNotEqual(runtime.tasks.get("task-1").status, TaskStatus.DONE)

        builder = unit(1, "builder", "build", (2, 2))
        incomplete = unit(20, "turret", "build", (4, 5), building=True, progress=0.5)
        runtime.tick(observation(seq=2, game_s=11, own=[builder, incomplete]))
        self.assertEqual(runtime.tasks.get("task-1").status, TaskStatus.RUNNING)
        complete = unit(20, "turret", "build", (4, 5), building=True)
        runtime.tick(observation(seq=3, game_s=12, own=[builder, complete]))
        self.assertEqual(runtime.work_orders.result("order-1").stage, ReceiptStage.DONE)
        self.assertEqual(runtime.tasks.get("task-1").status, TaskStatus.DONE)
        runtime.tick(observation(seq=4, game_s=13, own=[builder, complete]))
        self.assertEqual(runtime.tasks.get("task-1").status, TaskStatus.DONE)
        self.assertEqual(len(runtime.transport.commands), 1)

    def test_multi_cell_building_completion_uses_real_anchor_offsets(self):
        runtime = self.build_runtime()
        items = [{
            "item_id": "factory-1",
            "kind": "build",
            "action": "b_factory",
            "building": "factory",
            "target": [4, 5],
            "footprint": [3, 2],
        }]
        atomic_write_json(runtime.role_paths[Role.BUILD].tasks / "task.json", task())
        atomic_write_json(runtime.role_paths[Role.BUILD].work_orders / "order.json", order(items=items))
        runtime.tick()
        self.assertEqual([command.verb for command in runtime.transport.commands], ["build"])

        builder = unit(1, "builder", "build", (2, 2))
        incomplete = unit(
            20, "factory", "build", (5, 6), building=True,
            progress=0.5, footprint=(3, 2, -1, -1),
        )
        runtime.tick(observation(seq=2, game_s=11, own=[builder, incomplete]))
        self.assertNotEqual(runtime.work_orders.result("order-1").stage, ReceiptStage.DONE)

        complete = unit(
            20, "factory", "build", (5, 6), building=True,
            footprint=(3, 2, -1, -1),
        )
        runtime.tick(observation(seq=3, game_s=12, own=[builder, complete]))
        self.assertEqual(runtime.work_orders.result("order-1").stage, ReceiptStage.DONE)
        runtime.tick(observation(seq=4, game_s=13, own=[builder, complete]))
        self.assertEqual(runtime.tasks.get("task-1").status, TaskStatus.DONE)
        self.assertEqual(len(runtime.transport.commands), 1)

    def test_production_factory_is_infrastructure_not_output_squad_member(self):
        runtime = self.runtime()
        factory = unit(10, "land_factory", "land", (10, 10), building=True)
        runtime.tick(observation(own=[factory]))
        land_task = task(
            issuer="commander", assignee="land", squad="L1",
            success=[{"name": "production_target_met", "args": ["production-1"]}],
        )
        runtime.load_tasks(land_task, actor=Role.COMMANDER)
        plan = production_plan()
        plan["composition"] = {"tank": 1}
        runtime.load_production(plan, actor=Role.LAND)
        runtime.tick()
        self.assertEqual(runtime.production.result("production-1").stage, ReceiptStage.ACCEPTED)
        self.assertIsNone(runtime.roster.squad_of(10))
        produced = unit(11, "tank", "land", (11, 10))
        runtime.tick(observation(seq=2, game_s=11, own=[factory, produced]))
        self.assertEqual(runtime.roster.squad_of(11), "L1")
        self.assertEqual(runtime.tasks.get("task-1").status, TaskStatus.DONE)

    def test_production_is_observed_and_reconciled_into_explicit_squad(self):
        runtime = self.runtime()
        factory = unit(10, "land_factory", "land", (10, 10), building=True)
        runtime.tick(observation(own=[factory]))
        land_task = task(
            issuer="commander", assignee="land", squad="L1",
            success=[{"name": "production_target_met", "args": ["production-1"]}],
        )
        atomic_write_json(runtime.role_paths[Role.COMMANDER].tasks / "task.json", land_task)
        atomic_write_json(runtime.role_paths[Role.LAND].production / "production.json", production_plan())
        runtime.tick()
        self.assertEqual([command.verb for command in runtime.transport.commands], ["train"])
        self.assertEqual(runtime.roster.squad_of(10), "L1")
        produced = unit(11, "tank", "land", (11, 10))
        runtime.tick(observation(seq=2, game_s=11, own=[factory, produced]))
        self.assertEqual(runtime.roster.squad_of(11), "L1")
        self.assertEqual(runtime.tasks.get("task-1").status, TaskStatus.DONE)
        runtime.tick(observation(seq=3, game_s=12, own=[factory, produced]))
        self.assertEqual(len(runtime.transport.commands), 1)

    def test_cancel_releases_claim_and_never_dispatches_remaining_items(self):
        runtime = self.build_runtime()
        items = [
            {
                "item_id": "first", "kind": "build", "action": "b_turret",
                "building": "turret", "target": [4, 5], "footprint": [1, 1],
            },
            {
                "item_id": "second", "kind": "build", "action": "b_factory",
                "building": "factory", "target": [8, 5], "footprint": [1, 1],
            },
        ]
        runtime.load_tasks(task(), actor=Role.BUILD)
        runtime.load_work_order(order(items), actor=Role.BUILD)
        runtime.tick()
        self.assertEqual(len(runtime.transport.commands), 1)
        cancelled = runtime.cancel_task("task-1", actor=Role.BUILD)
        self.assertEqual(cancelled.status, TaskStatus.CANCELLED)
        self.assertIsNone(runtime.roster.get_squad("B1").task_id)
        built = unit(20, "turret", "build", (4, 5), building=True)
        runtime.tick(observation(seq=2, game_s=11, own=[unit(1, "builder", "build"), built]))
        self.assertEqual(len(runtime.transport.commands), 1)
        command = Command(
            "after-cancel", "task-1", Role.BUILD, "build", 10, 30, 1,
            {"builders": [1], "action": "b_factory", "target": [8, 5]},
        )
        receipt = runtime.execute(command)
        self.assertEqual(receipt.stage, ReceiptStage.FAILED)
        self.assertEqual(receipt.detail["error"], "task_cancelled")
        self.assertEqual(len(runtime.transport.commands), 1)

    def test_work_order_failure_detail_returns_to_build_seat(self):
        def reject_build(command):
            if command.verb == "build":
                return Receipt(
                    command.request_id, ReceiptStage.FAILED, command.created_game_s,
                    detail={"task_id": command.task_id, "error": "site_blocked_by_game"},
                )
            return accepted(command)

        roster = Roster()
        roster.create_squad(Role.BUILD, {"builder": 1}, squad_id="B1")
        runtime = self.runtime(roster=roster, transport=RecordingTransport(reject_build))
        runtime.tick(observation(own=[unit(1, "builder", "build")]))
        runtime.load_tasks(task(), actor=Role.BUILD)
        runtime.load_work_order(order(), actor=Role.BUILD)
        runtime.tick()
        self.assertEqual(runtime.work_orders.result("order-1").stage, ReceiptStage.FAILED)
        feedback = runtime.role_paths[Role.BUILD].feedback.read_text(encoding="utf-8")
        self.assertIn("site_blocked_by_game", feedback)
        diagnostic = runtime.summary()["diagnostics"]["receipts"]["request-order-1:item-1"]
        self.assertEqual(diagnostic["detail"]["error"], "site_blocked_by_game")

    def test_bad_model_file_is_rejected_and_returned_to_its_seat(self):
        runtime = self.build_runtime()
        malformed = task()
        malformed["task"] = "hold somewhere"
        atomic_write_json(runtime.role_paths[Role.BUILD].tasks / "bad.json", malformed)
        report = runtime.tick()
        self.assertTrue(report.errors)
        self.assertIsNone(runtime.tasks.get("task-1"))
        self.assertEqual(runtime.transport.commands, [])
        feedback = runtime.role_paths[Role.BUILD].feedback.read_text(encoding="utf-8")
        self.assertIn("unknown task fields", feedback)
        inbox = runtime.role_input(Role.BUILD)["inbox"]
        self.assertTrue(any("unknown task fields" in message["text"] for message in inbox))

    def test_expired_order_and_command_never_reach_transport(self):
        runtime = self.build_runtime()
        current = observation(seq=2, game_s=11, own=[unit(1, "builder", "build")])
        runtime.ingest(current)
        loaded = runtime.load_tasks(task(base_seq=2), actor=Role.BUILD)
        self.assertTrue(loaded.ok)
        expired = runtime.load_work_order(order(valid_until=10, base_seq=2), actor=Role.BUILD)
        self.assertEqual(expired.stage, ReceiptStage.FAILED)
        runtime.tick()
        self.assertEqual(runtime.transport.commands, [])
        command = Command(
            "expired-command", "task-1", Role.BUILD, "build", 10, 10, 2,
            {"builders": [1], "action": "b_turret", "target": [4, 5]},
        )
        receipt = runtime.execute(command)
        self.assertEqual(receipt.stage, ReceiptStage.FAILED)
        self.assertIn(receipt.detail["error"], {"task_not_running", "command_expired"})
        self.assertEqual(runtime.transport.commands, [])

    def test_reader_receipt_is_correlated_only_on_main_thread(self):
        class AsyncTransport:
            def __init__(self):
                self.commands = []

            def send(self, command):
                self.commands.append(command)
                return None

        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L1")
        transport = AsyncTransport()
        runtime = self.runtime(roster=roster, transport=transport)
        runtime.tick(observation(own=[unit(1, point=(0, 0))]))
        move_task = task(
            issuer="commander", assignee="land", squad="L1",
            success=[{"name": "arrived", "args": ["L1", "8", "8"]}],
        )
        self.assertTrue(runtime.load_tasks(move_task, actor=Role.COMMANDER).ok)
        runtime.tick()
        command = Command(
            "request-move", "task-1", Role.LAND, "move", 10, 30, 1,
            {"units": [1], "squad_id": "L1", "target": [8, 8]},
        )
        received = runtime.execute(command)
        self.assertEqual(received.stage, ReceiptStage.RECEIVED)
        started = Receipt(
            "request-move", ReceiptStage.STARTED, 11, 1,
            {"task_id": "task-1", "evidence": "waypoint"},
        )
        reader = threading.Thread(target=runtime.enqueue_receipt, args=(started,))
        reader.start()
        reader.join()
        self.assertEqual(runtime.executor.receipt_for("request-move").stage, ReceiptStage.RECEIVED)
        runtime.tick(observation(seq=2, game_s=11, own=[unit(1, point=(0, 0))]))
        self.assertEqual(runtime.executor.receipt_for("request-move").stage, ReceiptStage.STARTED)
        self.assertEqual(runtime.executor.command_for("request-move"), command)
        failures = []

        def illegal_write():
            try:
                runtime.execute(command)
            except RuntimeError as exc:
                failures.append(str(exc))

        thread = threading.Thread(target=illegal_write)
        thread.start()
        thread.join()
        self.assertIn("main thread", failures[0])
        self.assertEqual(len(transport.commands), 1)

    def test_noncombat_arrival_never_uses_fast_execution(self):
        transport = FakeFastTransport("MOVE")
        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L1")
        runtime = self.runtime(roster=roster, fast=FastLayer(transport))
        runtime.tick(observation(own=[unit(1)]))
        normal = task(issuer="commander", assignee="land", squad="L1")
        self.assertTrue(runtime.load_tasks(normal, actor=Role.COMMANDER).ok)
        runtime.tick()
        self.assertEqual(transport.calls, [])
        invalid = task("invalid-fast", issuer="commander", assignee="land", squad="L1")
        invalid["fast_enabled"] = True
        self.assertFalse(runtime.load_tasks(invalid, actor=Role.COMMANDER).ok)

    def test_fast_automation_without_task_eligibility_or_live_members_does_nothing(self):
        no_task_transport = FakeFastTransport("MOVE")
        no_task = self.runtime(fast=FastLayer(no_task_transport))
        no_task.tick(observation(own=[unit(1, point=(2, 2))]))
        no_task.tick(observation(seq=2, game_s=11, own=[unit(1, point=(2, 2))]))
        self.assertEqual(no_task_transport.calls, [])
        self.assertEqual(no_task.transport.commands, [])

        other_task_transport = FakeFastTransport("MOVE")
        other_task = self.fast_runtime(
            other_task_transport,
            success=[{"name": "unit_count_at_least", "args": ["tank", 1]}],
        )
        self.assertEqual(other_task_transport.calls, [])
        self.assertEqual(other_task.transport.commands, [])

        empty_transport = FakeFastTransport("MOVE")
        empty = self.fast_runtime(empty_transport, unit_count=0)
        self.assertEqual(empty_transport.calls, [])
        self.assertEqual(empty.transport.commands, [])

    def test_arrival_tasks_trigger_two_options_and_rebase_selected_move(self):
        for predicate in ("arrived", "at_point", "squad_arrived", "all_arrived"):
            with self.subTest(predicate=predicate):
                fast_transport = FakeFastTransport("MOVE")
                runtime = self.fast_runtime(
                    fast_transport,
                    success=[{"name": predicate, "args": ["L1", "4", "5"]}],
                )
                self.assertTrue(_wait_for(lambda: len(fast_transport.calls) == 1))
                payload = fast_transport.calls[0][0]
                prompt = json.loads(payload["messages"][1]["content"])
                self.assertEqual(prompt["base_seq"], 1)
                self.assertEqual(
                    [option["id"] for option in prompt["options"]],
                    ["KEEP", "MOVE"],
                )
                self.assertEqual(runtime.transport.commands, [])

                runtime.tick(observation(
                    seq=2, game_s=11, own=[unit(1, point=(2, 2))],
                ))
                moves = [command for command in runtime.transport.commands if command.actor is Role.FAST]
                self.assertEqual(len(moves), 1)
                move = moves[0]
                self.assertEqual(move.verb, "move")
                self.assertEqual(move.payload, {
                    "units": [1],
                    "squad_id": "L1",
                    "target": [4, 5],
                    "task_revision": 1,
                })
                self.assertEqual(move.base_seq, 2)
                self.assertEqual(move.created_game_s, 11)
                self.assertEqual(move.valid_until_s, 18)
                self.assertTrue(move.request_id.startswith("fast-move-"))
                fast_status = runtime.summary()["fast"]
                self.assertGreaterEqual(fast_status["submitted"], 1)
                self.assertGreaterEqual(fast_status["completed"], 1)
                self.assertEqual(fast_status["reports"]["L1"]["option_id"], "MOVE")

    def test_slow_fast_answer_does_not_block_ticks_or_accumulate_squad_requests(self):
        fast_transport = BlockingFastTransport("MOVE")
        runtime = self.fast_runtime(fast_transport)
        self.assertTrue(fast_transport.started.wait(timeout=1))
        self.assertFalse(fast_transport.finished.is_set())

        runtime.tick(observation(seq=2, game_s=11, own=[unit(1, point=(2, 2))]))
        runtime.tick(observation(seq=3, game_s=12, own=[unit(1, point=(2, 2))]))
        self.assertFalse(fast_transport.finished.is_set())
        self.assertEqual(len(fast_transport.calls), 1)
        self.assertEqual(runtime.transport.commands, [])

        fast_transport.release.set()
        self.assertTrue(fast_transport.finished.wait(timeout=1))
        runtime.tick(observation(seq=4, game_s=13, own=[unit(1, point=(2, 2))]))
        moves = [command for command in runtime.transport.commands if command.actor is Role.FAST]
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0].base_seq, 4)
        self.assertEqual(moves[0].created_game_s, 13)

    def test_fast_automation_discards_expired_match_task_and_member_changes(self):
        for case in ("expired", "match", "revision", "members"):
            with self.subTest(case=case):
                fast_transport = BlockingFastTransport("MOVE")
                runtime = self.fast_runtime(
                    fast_transport,
                    unit_count=2 if case == "members" else 1,
                )
                self.assertTrue(fast_transport.started.wait(timeout=1))
                if case == "revision":
                    revised = runtime.load_tasks(task(
                        issuer="commander", assignee="land", squad="L1", revision=2,
                        success=[{"name": "arrived", "args": ["L1", "4", "5"]}],
                    ), actor=Role.COMMANDER)
                    self.assertTrue(revised.ok)
                elif case == "members":
                    runtime.roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L2")
                    runtime.roster.transfer(Role.LAND, 2, "L2")
                fast_transport.release.set()
                self.assertTrue(fast_transport.finished.wait(timeout=1))

                own = [
                    unit(unit_id, point=(2, 2))
                    for unit_id in range(1, 3 if case == "members" else 2)
                ]
                if case == "expired":
                    changed = observation(seq=2, game_s=19, own=own)
                elif case == "match":
                    changed = observation(match="m2", seq=1, game_s=10, own=own)
                else:
                    changed = observation(seq=2, game_s=11, own=own)
                runtime.tick(changed)
                self.assertEqual(runtime.transport.commands, [])

    def test_fast_automation_keep_invalid_answer_and_service_failure_add_no_action(self):
        for answer in ("KEEP", "not-an-option", RuntimeError("offline")):
            with self.subTest(answer=answer):
                fast_transport = FakeFastTransport(answer)
                runtime = self.fast_runtime(fast_transport)
                self.assertTrue(_wait_for(lambda: len(fast_transport.calls) == 1))
                runtime.tick(observation(
                    seq=2, game_s=11, own=[unit(1, point=(2, 2))],
                ))
                self.assertEqual(runtime.transport.commands, [])

    def test_fast_automation_deduplicates_repeated_move(self):
        fast_transport = FakeFastTransport("MOVE")
        runtime = self.fast_runtime(fast_transport)
        self.assertTrue(_wait_for(lambda: len(fast_transport.calls) == 1))
        for seq, game_s in ((2, 11), (3, 12), (4, 13)):
            runtime.tick(observation(
                seq=seq, game_s=game_s, own=[unit(1, point=(2, 2))],
            ))
        moves = [command for command in runtime.transport.commands if command.actor is Role.FAST]
        self.assertEqual(len(moves), 1)

    def test_close_waits_for_fast_call_and_never_applies_late_answer(self):
        fast_transport = BlockingFastTransport("MOVE")
        runtime = self.fast_runtime(fast_transport)
        self.assertTrue(fast_transport.started.wait(timeout=1))
        closer = threading.Thread(target=runtime.close)
        closer.start()
        self.assertTrue(_wait_for(lambda: runtime._closed))
        self.assertTrue(closer.is_alive())
        fast_transport.release.set()
        closer.join(timeout=3)
        self.assertFalse(closer.is_alive())
        self.assertTrue(fast_transport.finished.is_set())
        self.assertEqual(len(fast_transport.calls), 1)
        self.assertEqual(runtime.transport.commands, [])
        with self.assertRaises(RuntimeError):
            runtime.tick()

    def test_fast_layer_controls_only_the_allocated_squad(self):
        roster = Roster()
        roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L1")
        roster.create_squad(Role.LAND, {"tank": 1}, squad_id="L2")
        transport = RecordingTransport(accepted)
        fast_transport = FakeFastTransport()
        runtime = self.runtime(
            roster=roster, transport=transport,
            fast=FastLayer(fast_transport),
        )
        runtime.tick(observation(own=[unit(1), unit(2)]))
        move_task = task(
            issuer="commander", assignee="land", squad="L1",
            success=[{"name": "arrived", "args": ["L1", "8", "8"]}],
        )
        runtime.load_tasks(move_task, actor=Role.COMMANDER)
        runtime.tick()
        valid = Command(
            "fast-1", "task-1", Role.FAST, "move", 10, 20, 1,
            {"units": [1], "squad_id": "L1", "target": [8, 8]},
        )
        result = runtime.decide_fast("task-1", "L1", [FastOption("A", "move", valid)])
        self.assertEqual(result.receipt.stage, ReceiptStage.ACCEPTED)
        self.assertEqual(len(transport.commands), 1)
        self.assertEqual(runtime.fast_input("L1")["facts"]["own"][0]["id"], 1)
        with self.assertRaises(PermissionError):
            runtime.decide_fast("task-1", "L2", [FastOption("A", "move", valid)])
        malicious = Command(
            "fast-2", "task-1", Role.FAST, "move", 10, 20, 1,
            {"units": [2], "squad_id": "L2", "target": [8, 8]},
        )
        rejected = runtime.decide_fast("task-1", "L1", [FastOption("A", "wrong team", malicious)])
        self.assertIsNone(rejected.receipt)
        self.assertEqual(len(transport.commands), 1)

    def test_unknown_domain_is_reported_and_not_guessed_as_land(self):
        roster = Roster()
        roster.create_squad(Role.LAND, {"mystery": 1}, squad_id="L1")
        runtime = self.runtime(roster=roster)
        runtime.tick(observation(own=[unit(1, "mystery", "unknown")]))
        self.assertIsNone(runtime.roster.squad_of(1))
        self.assertEqual(runtime.summary()["unknown_domains"][0]["id"], 1)
        self.assertTrue(any("unknown domain" in event.text for event in runtime.journal.events))


class OfflineEntryTests(unittest.TestCase):
    def test_offline_demo_runs_the_real_controller_chain_without_external_services(self):
        from bridge.pilot import run_offline_demo

        result = run_offline_demo()
        self.assertTrue(result["zero_action_without_tasks"])
        self.assertEqual(result["commands"], ["delegate", "delegate", "build", "train"])
        self.assertEqual(result["tasks"], {"build-demo": "done", "produce-demo": "done"})
        self.assertEqual(result["tank_squad"], "L1")
        self.assertEqual(result["real_game_connections"], 0)
        self.assertEqual(result["real_model_calls"], 0)


class FakeSeat:
    def __init__(self, role, gate=None, fail_start=False):
        self.config = SEAT_CONFIGS[role]
        self.gate = gate
        self.fail_start = fail_start
        self.transport = object()
        self.started = False
        self.closed = False
        self.start_count = 0
        self.prompt_calls = []
        self.cancel_count = 0
        self.session_id = None

    def start(self, timeout_s=None):
        self.start_count += 1
        if self.fail_start:
            raise RuntimeError("fake start failure")
        self.started = True
        self.session_id = f"fake-{self.config.role.value}"
        return self.session_id

    def prompt(self, text, timeout_s=None):
        self.prompt_calls.append(text)
        if self.gate is not None:
            self.gate.wait(timeout=3)
        return SeatReply(self.session_id, self.config.role.value, "end_turn")

    def close(self, timeout_s=None):
        self.closed = True
        self.started = False

    def cancel(self):
        self.cancel_count += 1
        return False


class SeatFanoutTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="rts-seat-tests-")
        self.runtimes = []

    def tearDown(self):
        for runtime in self.runtimes:
            runtime.close()
        self.temporary.cleanup()

    def runtime(self, *, seats):
        runtime = RTSRuntime(
            transport=RecordingTransport(accepted),
            observations=ObservationStore(),
            seats=seats,
            fast_layer=FastLayer(FakeFastTransport()),
            work_root=Path(self.temporary.name) / f"runtime-{len(self.runtimes)}",
            seat_cadence_s=30,
        )
        self.runtimes.append(runtime)
        return runtime

    def test_only_selected_seat_starts_and_receives_prompts(self):
        build = FakeSeat(Role.BUILD)
        runtime = self.runtime(seats={Role.BUILD: build})
        runtime.start(connect=False, start_seats=True)
        runtime.tick(observation(own=[]))
        self.assertTrue(_wait_for(lambda: len(build.prompt_calls) >= 1))
        self.assertEqual(set(runtime.role_paths), {Role.BUILD})
        self.assertEqual(set(runtime.fanout.status()), {"build"})

    def test_new_snapshot_does_not_discard_a_completed_reply(self):
        gate = threading.Event()
        seat = FakeSeat(Role.BUILD, gate)
        runtime = self.runtime(seats={Role.BUILD: seat})
        runtime.start(connect=False, start_seats=True)
        runtime.tick(observation(own=[]))
        self.assertTrue(_wait_for(lambda: runtime.fanout.status()["build"]["in_flight"]))
        runtime.tick(observation(seq=2, game_s=11, own=[]))
        runtime.fanout.submit(Role.BUILD)
        gate.set()
        self.assertTrue(
            _wait_for(lambda: runtime.fanout.status()["build"]["completed"] >= 1),
            runtime.fanout.status(),
        )
        self.assertEqual(runtime.fanout.status()["build"]["discarded"], 0)

    def test_unchanged_snapshot_does_not_start_another_round(self):
        seat = FakeSeat(Role.BUILD)
        runtime = self.runtime(seats={Role.BUILD: seat})
        runtime.fanout._cadence_s = 0.01
        runtime.start(connect=False, start_seats=True)
        runtime.tick(observation(own=[]))
        self.assertTrue(_wait_for(lambda: runtime.fanout.status()["build"]["completed"] == 1))
        runtime.tick(observation(seq=2, game_s=11, own=[]))
        runtime.tick(observation(seq=3, game_s=12, own=[]))
        time.sleep(0.05)
        self.assertEqual(len(seat.prompt_calls), 1)

    def test_model_draft_is_not_executed_until_the_round_completes(self):
        gate = threading.Event()
        seat = FakeSeat(Role.BUILD)
        runtime = self.runtime(seats={Role.BUILD: seat})

        def write_draft(text, timeout_s=None):
            seat.prompt_calls.append(text)
            atomic_write_json(
                runtime.role_paths[Role.BUILD].tasks / "draft.json",
                task(success=[{"name": "observation_ready"}]),
            )
            gate.wait(timeout=3)
            return SeatReply(seat.session_id, "done", "end_turn")

        seat.prompt = write_draft
        runtime.start(connect=False, start_seats=True)
        runtime.tick(observation(own=[unit(1, "builder", "build")]))
        self.assertTrue(_wait_for(lambda: len(seat.prompt_calls) == 1))
        runtime.tick(observation(seq=2, game_s=11, own=[unit(1, "builder", "build")]))
        self.assertEqual(runtime.tasks.tasks, {})
        gate.set()
        self.assertTrue(_wait_for(lambda: runtime.fanout.status()["build"]["completed"] == 1))
        runtime.tick(observation(seq=3, game_s=12, own=[unit(1, "builder", "build")]))
        self.assertIn("task-1", runtime.tasks.tasks)

    def test_five_seats_start_and_slow_seat_does_not_block_air(self):
        gate = threading.Event()
        seats = {role: FakeSeat(role, gate if role is Role.LAND else None) for role in SLOW_ROLES}
        runtime = self.runtime(seats=seats)
        workbook = runtime.role_paths[Role.LAND].workbook
        atomic_write_json(workbook, {"role": "land", "model_notes": "preserve me"})
        runtime.start(connect=False, start_seats=True)
        runtime.tick(observation(own=[]))
        self.assertTrue(_wait_for(lambda: len(seats[Role.AIR].prompt_calls) >= 1))
        self.assertTrue(_wait_for(lambda: len(seats[Role.LAND].prompt_calls) >= 1))
        runtime.tick(observation(seq=2, game_s=11, own=[]))
        time.sleep(0.05)
        self.assertEqual(len(seats[Role.AIR].prompt_calls), 1)
        self.assertEqual(len(seats[Role.LAND].prompt_calls), 1)
        self.assertTrue(all(seat.start_count == 1 for seat in seats.values()))
        gate.set()
        self.assertTrue(_wait_for(lambda: not runtime.fanout.status()["land"]["in_flight"]))
        runtime.close()
        self.assertTrue(all(seat.closed for seat in seats.values()))
        self.assertTrue(all(seat.cancel_count == 0 for seat in seats.values()))
        self.assertEqual(json.loads(workbook.read_text(encoding="utf-8"))["model_notes"], "preserve me")

    def test_start_failure_retries_without_blocking_other_roles(self):
        seats = {role: FakeSeat(role) for role in SLOW_ROLES}
        build = seats[Role.BUILD]
        normal_start = build.start

        def flaky_start(timeout_s=None):
            if build.start_count == 0:
                build.start_count += 1
                raise RuntimeError("temporary start failure")
            return normal_start(timeout_s=timeout_s)

        build.start = flaky_start
        runtime = self.runtime(seats=seats)
        runtime.fanout._cadence_s = 0.05
        runtime.start(connect=False, start_seats=True)
        runtime.tick(observation(own=[]))
        self.assertTrue(_wait_for(lambda: len(build.prompt_calls) >= 1))
        self.assertGreaterEqual(build.start_count, 2)
        self.assertTrue(runtime.fanout.status()["build"]["started"])
        self.assertTrue(seats[Role.AIR].started)

    def test_failed_seat_does_not_prevent_other_sessions(self):
        seats = {role: FakeSeat(role, fail_start=role is Role.BUILD) for role in SLOW_ROLES}
        runtime = self.runtime(seats=seats)
        runtime.start(connect=False, start_seats=True)
        runtime.tick(observation(own=[]))
        self.assertTrue(_wait_for(lambda: len(seats[Role.NAVY].prompt_calls) >= 1))
        self.assertTrue(_wait_for(lambda: runtime.fanout.status()["build"]["failed"] >= 1))
        self.assertFalse(seats[Role.BUILD].started)
        self.assertTrue(seats[Role.AIR].started)


def _wait_for(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


if __name__ == "__main__":
    unittest.main()
