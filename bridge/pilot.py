#!/usr/bin/env python3
import argparse
import json
import os
import sys
import tempfile
import tomllib
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import GridPoint, Receipt, ReceiptStage, Role
from bridge.rts.executor import RecordingTransport
from bridge.rts.fast import FastLayer
from bridge.rts.observations import Observation, ObservationStore, UnitObservation
from bridge.rts.persistence import atomic_write_json
from bridge.rts.roster import Roster
from bridge.rts.runtime import RTSRuntime
from bridge.rts.seats import SEAT_CONFIGS, SLOW_ROLES, SeatReply
from bridge.rts.settings import load_settings
from bridge.rts.single_instance import ControlLock


class _OfflineSeat:
    def __init__(self, role):
        self.config = SEAT_CONFIGS[role]
        self.session_id = None
        self.started = False
        self.closed = False

    def start(self, timeout_s=None):
        self.started = True
        self.session_id = f"offline-{self.config.role.value}"
        return self.session_id

    def prompt(self, text, timeout_s=None):
        return SeatReply(self.session_id, "", "offline_no_model")

    def close(self, timeout_s=None):
        self.closed = True
        self.started = False


class _OfflineFastTransport:
    def __init__(self):
        self.calls = []

    def complete(self, payload, timeout_s):
        self.calls.append((payload, timeout_s))
        return "KEEP"


def _unit(unit_id, unit_type, domain, point, *, building=False, progress=1.0):
    return UnitObservation(
        unit_id,
        unit_type,
        domain,
        GridPoint(*point),
        100,
        100,
        building=building,
        progress=progress,
        footprint=(1, 1, 0, 0) if building else None,
    )


def _offline_observation(seq, game_s, own):
    return Observation(
        "offline-match",
        seq,
        game_s,
        1,
        own=tuple(own),
        enemies=(),
        funds=1000,
        income=0,
    )


def _build_task():
    return {
        "task_id": "build-demo",
        "issuer": "build",
        "assignee": "build",
        "created_game_s": 10,
        "start_game_s": 10,
        "due_game_s": 330,
        "target": [4, 5],
        "area": {"left": 0, "top": 0, "right": 20, "bottom": 20},
        "success": [{"name": "work_order_observed_done", "args": ["order-demo"]}],
        "failure": [{"name": "squad_lost", "args": ["B1"]}],
        "squad_ids": ["B1"],
        "base_seq": 1,
        "map_version": 1,
    }


def _production_task():
    return {
        "task_id": "produce-demo",
        "issuer": "land",
        "assignee": "land",
        "created_game_s": 10,
        "start_game_s": 10,
        "due_game_s": 330,
        "target": [10, 10],
        "area": {"left": 0, "top": 0, "right": 20, "bottom": 20},
        "success": [{"name": "production_target_met", "args": ["production-demo"]}],
        "failure": [{"name": "squad_lost", "args": ["L1"]}],
        "squad_ids": ["L1"],
        "base_seq": 1,
        "map_version": 1,
    }


def _work_order():
    return {
        "order_id": "order-demo",
        "request_id": "request-order-demo",
        "task_id": "build-demo",
        "issuer": "build",
        "created_game_s": 10,
        "valid_until_s": 330,
        "base_seq": 1,
        "layout_version": 1,
        "items": [{
            "item_id": "turret-1",
            "kind": "build",
            "action": "b_turret",
            "building": "turret",
            "target": [4, 5],
            "footprint": [1, 1],
        }],
    }


def _production_plan():
    return {
        "production_id": "production-demo",
        "request_id": "request-production-demo",
        "task_id": "produce-demo",
        "issuer": "land",
        "squad_id": "L1",
        "composition": {"land_factory": 1, "tank": 1},
        "priority": 10,
        "created_game_s": 10,
        "valid_until_s": 330,
        "base_seq": 1,
        "items": [{
            "item_id": "tank-1",
            "factory": 10,
            "action": "s_tank",
            "unit_type": "tank",
            "count": 1,
        }],
    }


def run_offline_demo():
    def accepted(command):
        count = len(command.payload.get("builders", command.payload.get("units", command.payload.get("unit_ids", []))))
        return Receipt(
            command.request_id,
            ReceiptStage.ACCEPTED,
            command.created_game_s,
            accepted_count=count,
            detail={"task_id": command.task_id, "offline": True},
        )

    transport = RecordingTransport(accepted)
    fast_transport = _OfflineFastTransport()
    roster = Roster()
    roster.create_squad(Role.BUILD, {"builder": 1}, squad_id="B1", priority=1)
    seats = {role: _OfflineSeat(role) for role in SLOW_ROLES}
    with tempfile.TemporaryDirectory(prefix="rts-offline-demo-") as directory:
        runtime = RTSRuntime(
            transport=transport,
            observations=ObservationStore(),
            roster=roster,
            fast_layer=FastLayer(fast_transport),
            seats=seats,
            work_root=directory,
        )
        try:
            runtime.start(connect=False, start_seats=True, start_panel=False)
            initial_own = [
                _unit(1, "builder", "build", (2, 2)),
                _unit(10, "land_factory", "land", (10, 10), building=True),
            ]
            runtime.tick(_offline_observation(1, 10, initial_own))
            zero_action = len(transport.commands) == 0
            atomic_write_json(runtime.role_paths[Role.BUILD].tasks / "build.json", _build_task())
            atomic_write_json(runtime.role_paths[Role.BUILD].work_orders / "order.json", _work_order())
            atomic_write_json(runtime.role_paths[Role.LAND].tasks / "produce.json", _production_task())
            atomic_write_json(runtime.role_paths[Role.LAND].production / "production.json", _production_plan())
            runtime.tick()
            initial_own = [replace(unit, delegated=True) for unit in initial_own]
            second_own = initial_own + [
                _unit(20, "turret", "build", (4, 5), building=True),
                _unit(21, "tank", "land", (11, 10)),
            ]
            runtime.tick(_offline_observation(2, 11, second_own))
            second_own = [replace(unit, delegated=True) for unit in second_own]
            runtime.tick(_offline_observation(3, 12, second_own))
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                statuses = runtime.fanout.status()
                if all(status["started"] for status in statuses.values()):
                    break
                time.sleep(0.01)
            summary = runtime.summary()
            result = {
                "offline": True,
                "real_game_connections": 0,
                "real_model_calls": 0,
                "zero_action_without_tasks": zero_action,
                "commands": [command.verb for command in transport.commands],
                "tasks": summary["tasks"],
                "work_order": summary["work_orders"].get("order-demo"),
                "production": summary["production"].get("production-demo"),
                "tank_squad": runtime.roster.squad_of(21),
                "seats": sorted(summary["seats"]),
                "fast_transport_calls": len(fast_transport.calls),
            }
            if not zero_action:
                raise RuntimeError("offline demo produced an action without a model task")
            if result["commands"] != ["delegate", "delegate", "build", "train"]:
                raise RuntimeError(f"offline demo command chain failed: {result['commands']}")
            if summary["tasks"] != {"produce-demo": "done", "build-demo": "done"}:
                raise RuntimeError(f"offline demo observations did not complete tasks: {summary['tasks']}")
            if runtime.roster.squad_of(21) != "L1":
                raise RuntimeError("offline demo did not reconcile the produced tank into L1")
            return result
        finally:
            runtime.close()


def _load_fast_key(root: Path, environment_name: str) -> None:
    if os.environ.get(environment_name):
        return
    path = root / "secret.toml"
    if not path.is_file():
        return
    with path.open("rb") as handle:
        secrets = tomllib.load(handle)
    key = secrets.get("fast", {}).get("api_key")
    if key is not None and (not isinstance(key, str) or not key):
        raise ValueError("secret.toml fast.api_key must be a non-empty string")
    if key:
        os.environ[environment_name] = key


def main() -> int:
    parser = argparse.ArgumentParser(description="Rebuilt RTS controller")
    parser.add_argument("--check", action="store_true", help="validate configuration without connecting")
    parser.add_argument("--offline-demo", action="store_true", help="run the in-memory end-to-end demo")
    parser.add_argument("--lock-port", type=int, default=41235)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=41234)
    parser.add_argument("--debug-port", type=int, default=8322)
    parser.add_argument("--roles", help="comma-separated seats to start; defaults to config.toml")
    parser.add_argument("--objective", default="", help="current human objective; models choose the implementation")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    settings = load_settings(root / "config.toml")
    if args.roles is not None:
        roles = tuple(Role(value.strip()) for value in args.roles.split(",") if value.strip())
        settings = replace(settings, roles=roles)
        if not roles or len(set(roles)) != len(roles):
            parser.error("--roles must select distinct, non-empty seats")
    with ControlLock(port=args.lock_port):
        if args.check:
            roles = ",".join(role.value for role in settings.roles)
            print(f"OK roles={roles} fast={settings.fast_model} interrupt={settings.allow_forced_interrupt}")
            return 0
        if args.offline_demo:
            print(json.dumps(run_offline_demo(), ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        _load_fast_key(root, settings.fast_key_env)
        runtime = RTSRuntime.create_real(
            settings,
            host=args.host,
            port=args.port,
            debug_port=args.debug_port,
            user_directive=args.objective,
        )
        try:
            runtime.run_forever()
        except KeyboardInterrupt:
            runtime.close()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
