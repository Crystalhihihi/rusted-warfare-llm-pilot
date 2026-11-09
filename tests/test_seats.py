import json
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import Role
from bridge.rts.seats import (
    ACPConfigurationError,
    ACPError,
    ACPSeat,
    ACPTimeoutError,
    SEAT_CONFIGS,
    SLOW_ROLES,
    SeatConfig,
    SeatPool,
    SubprocessACPTransport,
)


class FakeTransport:
    def __init__(self, role, barrier=None):
        self.role = role
        self.barrier = barrier
        self.start_count = 0
        self.closed = False
        self.requests = []
        self.notifications = []
        self.notification_handler = lambda method, params: None
        self.request_handler = None
        self.current_model = "kimi-code/k3.1-pro"
        self.current_thinking = "high"
        self.current_mode = "default"
        self.available_models = {"kimi-code/k3.1-pro", "kimi-code/kimi-for-coding"}
        self.session_id = f"{role.value}-session"

    def start(self):
        self.start_count += 1

    def set_notification_handler(self, handler):
        self.notification_handler = handler

    def set_request_handler(self, handler):
        self.request_handler = handler

    def request(self, method, params=None, timeout_s=None):
        params = dict(params or {})
        self.requests.append((method, params))
        if method == "initialize":
            return {
                "agentInfo": {"name": "Kimi Code CLI", "version": "fake"},
                "agentCapabilities": {
                    "loadSession": True,
                    "sessionCapabilities": {"resume": {}, "close": {}},
                },
            }
        if method == "session/new":
            return self._session_result(self.session_id)
        if method == "session/resume":
            self.session_id = params["sessionId"]
            return {"configOptions": self._options()}
        if method == "session/set_config_option":
            if params["configId"] == "model":
                self.current_model = params["value"]
            elif params["configId"] == "thinking":
                self.current_thinking = params["value"]
            elif params["configId"] == "mode":
                self.current_mode = params["value"]
            else:
                raise AssertionError("unexpected config id")
            return {"configOptions": self._options()}
        if method == "session/prompt":
            if self.barrier is not None:
                self.barrier.wait(timeout=2)
            text = params["prompt"][0]["text"]
            self.notification_handler("session/update", {
                "sessionId": params["sessionId"],
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"{self.role.value}:{text}"},
                },
            })
            return {"stopReason": "end_turn"}
        if method == "session/close":
            return {}
        raise AssertionError(f"unexpected method {method}")

    def notify(self, method, params=None):
        self.notifications.append((method, dict(params or {})))

    def close(self):
        self.closed = True

    def _session_result(self, session_id):
        return {"sessionId": session_id, "configOptions": self._options()}

    def _options(self):
        return [
            {
                "id": "model",
                "name": "Model",
                "category": "model",
                "type": "select",
                "currentValue": self.current_model,
                "options": [
                    {"value": model, "name": model}
                    for model in sorted(self.available_models)
                ],
            },
            {
                "id": "thinking",
                "name": "Thinking",
                "category": "thought_level",
                "type": "select",
                "currentValue": self.current_thinking,
                "options": [
                    {"value": value, "name": value}
                    for value in ("low", "high", "max")
                ],
            },
            {
                "id": "mode",
                "name": "Session Mode",
                "category": "mode",
                "type": "select",
                "currentValue": self.current_mode,
                "options": [
                    {"value": value, "name": value}
                    for value in ("default", "plan", "auto", "yolo")
                ],
            },
        ]


class TimeoutTransport(FakeTransport):
    def request(self, method, params=None, timeout_s=None):
        if method == "session/prompt":
            self.requests.append((method, dict(params or {})))
            raise ACPTimeoutError("fake timeout")
        return super().request(method, params, timeout_s)


class CloseFailTransport(FakeTransport):
    def request(self, method, params=None, timeout_s=None):
        if method == "session/close":
            self.requests.append((method, dict(params or {})))
            raise ACPError("fake close failure")
        return super().request(method, params, timeout_s)


class SeatConfigurationTests(unittest.TestCase):
    def test_five_roles_use_verified_models_thinking_and_mode(self):
        self.assertEqual(
            set(SLOW_ROLES),
            {Role.COMMANDER, Role.LAND, Role.BUILD, Role.AIR, Role.NAVY},
        )
        self.assertEqual(SEAT_CONFIGS[Role.COMMANDER].model_id, "kimi-code/k3.1-pro")
        self.assertEqual(SEAT_CONFIGS[Role.COMMANDER].thinking, "high")
        for role in (Role.LAND, Role.BUILD, Role.AIR, Role.NAVY):
            self.assertEqual(SEAT_CONFIGS[role].model_id, "kimi-code/kimi-for-coding")
            self.assertEqual(SEAT_CONFIGS[role].thinking, "max")
        for role in SLOW_ROLES:
            self.assertEqual(SEAT_CONFIGS[role].mode, "auto")

    def test_seat_mode_rejects_yolo(self):
        with self.assertRaises(ValueError):
            SeatConfig(
                Role.COMMANDER, "kimi-code/k3.1-pro", "high", mode="yolo",
            )

    def test_missing_advertised_model_fails_instead_of_falling_back(self):
        transport = FakeTransport(Role.COMMANDER)
        transport.available_models = {"another-model"}
        seat = ACPSeat(SEAT_CONFIGS[Role.COMMANDER], ".", transport)
        with self.assertRaises(ACPConfigurationError):
            seat.start()
        self.assertNotIn(
            "session/set_model",
            [method for method, params in transport.requests],
        )

    def test_missing_mode_selector_fails_instead_of_using_default(self):
        transport = FakeTransport(Role.COMMANDER)
        original_options = transport._options
        transport._options = lambda: [
            option for option in original_options() if option["category"] != "mode"
        ]
        seat = ACPSeat(SEAT_CONFIGS[Role.COMMANDER], ".", transport)
        with self.assertRaises(ACPConfigurationError):
            seat.start()


class SeatSessionTests(unittest.TestCase):
    def test_new_session_sets_and_verifies_auto_mode(self):
        transport = FakeTransport(Role.COMMANDER)
        seat = ACPSeat(SEAT_CONFIGS[Role.COMMANDER], ".", transport)
        seat.start()
        mode_changes = [
            params for method, params in transport.requests
            if method == "session/set_config_option" and params["configId"] == "mode"
        ]
        self.assertEqual(len(mode_changes), 1)
        self.assertEqual(mode_changes[0]["value"], "auto")
        self.assertEqual(transport.current_mode, "auto")

    def test_prompt_reuses_one_process_and_explicit_session(self):
        transport = FakeTransport(Role.LAND)
        seat = ACPSeat(SEAT_CONFIGS[Role.LAND], ".", transport)
        session_id = seat.start()
        first = seat.prompt("first")
        second = seat.prompt("second")
        self.assertEqual(first.session_id, session_id)
        self.assertEqual(second.session_id, session_id)
        self.assertEqual(first.text, "land:first")
        self.assertEqual(second.text, "land:second")
        self.assertEqual(transport.start_count, 1)
        methods = [method for method, params in transport.requests]
        self.assertEqual(methods.count("session/new"), 1)
        self.assertEqual(methods.count("session/prompt"), 2)
        self.assertNotIn("session/list", methods)

    def test_resume_uses_explicit_id_and_restores_auto_mode(self):
        transport = FakeTransport(Role.AIR)
        transport.current_model = "kimi-code/kimi-for-coding"
        transport.current_thinking = "max"
        seat = ACPSeat(SEAT_CONFIGS[Role.AIR], ".", transport)
        self.assertEqual(seat.start("air-explicit-id"), "air-explicit-id")
        methods = [method for method, params in transport.requests]
        self.assertIn("session/resume", methods)
        self.assertNotIn("session/new", methods)
        self.assertNotIn("session/list", methods)
        resume = next(params for method, params in transport.requests if method == "session/resume")
        self.assertEqual(resume["sessionId"], "air-explicit-id")
        mode_changes = [
            params for method, params in transport.requests
            if method == "session/set_config_option" and params["configId"] == "mode"
        ]
        self.assertEqual(len(mode_changes), 1)
        self.assertEqual(mode_changes[0]["value"], "auto")
        self.assertEqual(transport.current_mode, "auto")

    def test_timeout_does_not_force_cancel_or_stack_another_prompt(self):
        transport = TimeoutTransport(Role.NAVY)
        transport.current_model = "kimi-code/kimi-for-coding"
        transport.current_thinking = "max"
        seat = ACPSeat(SEAT_CONFIGS[Role.NAVY], ".", transport)
        seat.start()
        with self.assertRaises(ACPTimeoutError):
            seat.prompt("slow", timeout_s=0.01)
        self.assertFalse(seat.cancel())
        self.assertEqual(transport.notifications, [])
        with self.assertRaises(ACPError):
            seat.prompt("must not stack")

    def test_force_cancel_requires_explicit_opt_in(self):
        transport = FakeTransport(Role.COMMANDER)
        seat = ACPSeat(
            SEAT_CONFIGS[Role.COMMANDER],
            ".",
            transport,
            allow_force_abort=True,
        )
        seat.start()
        self.assertTrue(seat.cancel())
        self.assertEqual(transport.notifications, [
            ("session/cancel", {"sessionId": "commander-session"}),
        ])

    def test_close_failure_still_closes_transport(self):
        transport = CloseFailTransport(Role.COMMANDER)
        seat = ACPSeat(SEAT_CONFIGS[Role.COMMANDER], ".", transport)
        seat.start()
        with self.assertRaises(ACPError):
            seat.close()
        self.assertTrue(transport.closed)
        self.assertFalse(seat.started)
        self.assertEqual(transport.notifications, [])

    def test_pool_prompts_all_roles_in_parallel_without_sharing_sessions(self):
        barrier = threading.Barrier(5)
        seats = [
            ACPSeat(SEAT_CONFIGS[role], ".", FakeTransport(role, barrier))
            for role in SLOW_ROLES
        ]
        pool = SeatPool(seats)
        try:
            started = pool.start_all()
            self.assertTrue(all(result.ok for result in started.values()))
            prompts = {role: f"work-{role.value}" for role in SLOW_ROLES}
            results = pool.prompt_all(prompts, timeout_s=2)
            self.assertTrue(all(result.ok for result in results.values()), results)
            self.assertEqual(
                {result.session_id for result in results.values()},
                {f"{role.value}-session" for role in SLOW_ROLES},
            )
            for role in SLOW_ROLES:
                self.assertEqual(results[role].text, f"{role.value}:work-{role.value}")
                self.assertEqual(seats[list(SLOW_ROLES).index(role)].transport.start_count, 1)
        finally:
            pool.close()

    def test_pool_rejects_shared_or_empty_resume_ids_before_starting(self):
        seats = [
            ACPSeat(SEAT_CONFIGS[role], ".", FakeTransport(role))
            for role in SLOW_ROLES
        ]
        for ids in (
            {Role.LAND: "shared", Role.BUILD: "shared"},
            {Role.AIR: ""},
        ):
            with self.subTest(ids=ids):
                pool = SeatPool(seats)
                try:
                    with self.assertRaises(ValueError):
                        pool.start_all(ids)
                    self.assertTrue(all(seat.transport.start_count == 0 for seat in seats))
                finally:
                    pool.close()


class FakeStdout:
    def __init__(self):
        self.lines = queue.Queue()

    def __iter__(self):
        return self

    def __next__(self):
        line = self.lines.get()
        if line == "":
            raise StopIteration
        return line


class FakeStdin:
    def __init__(self, process):
        self.process = process
        self.closed = False

    def write(self, line):
        if self.closed:
            raise OSError("closed")
        self.process.respond(json.loads(line))

    def flush(self):
        pass

    def close(self):
        if not self.closed:
            self.closed = True
            self.process.finish()


class FakeProcess:
    def __init__(self):
        self.stdin = FakeStdin(self)
        self.stdout = FakeStdout()
        self.returncode = None
        self.messages = []

    def respond(self, message):
        self.messages.append(message)
        if "id" not in message:
            return
        method = message["method"]
        params = message.get("params", {})
        if method == "initialize":
            result = {
                "agentInfo": {"name": "Kimi Code CLI", "version": "fake-process"},
                "agentCapabilities": {"sessionCapabilities": {"resume": {}}},
            }
        elif method == "session/new":
            result = {
                "sessionId": "fake-process-session",
                "configOptions": [
                    {
                        "id": "model",
                        "category": "model",
                        "currentValue": "kimi-code/k3.1-pro",
                        "options": [{"value": "kimi-code/k3.1-pro", "name": "K3.1 Pro"}],
                    },
                    {
                        "id": "thinking",
                        "category": "thought_level",
                        "currentValue": "high",
                        "options": [{"value": "high", "name": "High"}],
                    },
                    {
                        "id": "mode",
                        "category": "mode",
                        "currentValue": "auto",
                        "options": [
                            {"value": value, "name": value}
                            for value in ("default", "plan", "auto", "yolo")
                        ],
                    },
                ],
            }
        elif method == "session/prompt":
            self.stdout.lines.put(json.dumps({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": params["sessionId"],
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "fake-process-reply"},
                    },
                },
            }) + "\n")
            result = {"stopReason": "end_turn"}
        elif method == "session/close":
            result = {}
        else:
            raise AssertionError(method)
        self.stdout.lines.put(json.dumps({
            "jsonrpc": "2.0",
            "id": message["id"],
            "result": result,
        }) + "\n")

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.finish()
        return 0

    def finish(self):
        if self.returncode is None:
            self.returncode = 0
            self.stdout.lines.put("")


class StubbornStdin(FakeStdin):
    def close(self):
        self.closed = True


class StubbornProcess(FakeProcess):
    def __init__(self):
        super().__init__()
        self.stdin = StubbornStdin(self)
        self.wait_timeouts = []
        self.terminate_count = 0
        self.kill_count = 0

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        if self.returncode is None:
            raise subprocess.TimeoutExpired("kimi", timeout)
        return self.returncode

    def terminate(self):
        self.terminate_count += 1

    def kill(self):
        self.kill_count += 1
        self.finish()


class SubprocessTransportTests(unittest.TestCase):
    def test_json_rpc_adapter_uses_one_fake_long_lived_process(self):
        process = FakeProcess()
        launches = []

        def popen(*args, **kwargs):
            launches.append((args, kwargs))
            return process

        with tempfile.TemporaryDirectory() as directory:
            transport = SubprocessACPTransport(directory, popen_factory=popen)
            seat = ACPSeat(SEAT_CONFIGS[Role.COMMANDER], directory, transport)
            seat.start()
            self.assertEqual(seat.prompt("one").text, "fake-process-reply")
            self.assertEqual(seat.prompt("two").text, "fake-process-reply")
            seat.close()
        self.assertEqual(len(launches), 1)
        self.assertEqual(launches[0][0][0], ["kimi", "acp"])
        methods = [message["method"] for message in process.messages]
        self.assertEqual(methods.count("session/new"), 1)
        self.assertEqual(methods.count("session/prompt"), 2)

    def test_stubborn_process_is_terminated_then_killed_on_transport_close(self):
        process = StubbornProcess()
        transport = SubprocessACPTransport(
            ".", popen_factory=lambda *args, **kwargs: process,
        )
        transport.start()
        transport.close()
        self.assertTrue(process.stdin.closed)
        self.assertEqual(process.wait_timeouts, [2, 1, 1])
        self.assertEqual(process.terminate_count, 1)
        self.assertEqual(process.kill_count, 1)
        self.assertEqual(process.poll(), 0)

    def test_transport_refuses_cwd_recent_session_shortcuts(self):
        launches = []

        def popen(*args, **kwargs):
            launches.append((args, kwargs))
            return FakeProcess()

        transport = SubprocessACPTransport(
            ".", command=("kimi", "--continue"), popen_factory=popen,
        )
        with self.assertRaises(ValueError):
            transport.start()
        self.assertEqual(launches, [])


if __name__ == "__main__":
    unittest.main()
