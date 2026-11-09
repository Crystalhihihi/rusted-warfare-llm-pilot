import contextlib
import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import Command, Role
from bridge.rts.fast import (
    DEEPSEEK_MANUAL_BACKUP,
    FastConfigurationError,
    FastLayer,
    FastOption,
    FastRequest,
    FastServiceError,
    QWEN_MODEL_ID,
    SiliconFlowTransport,
)


def command(
    request_id="cmd-a",
    verb="hold",
    valid_until_s=30,
    base_seq=7,
    squad_id="L1",
    actor=Role.FAST,
    payload=None,
):
    command_payload = {"squad_id": squad_id}
    command_payload.update(payload or {})
    return Command(
        request_id,
        "task-1",
        actor,
        verb,
        1,
        valid_until_s,
        base_seq,
        command_payload,
    )


def request(*options, game_s=5, valid_until_s=20, base_seq=7):
    return FastRequest(
        "L1",
        "task-1",
        game_s,
        valid_until_s,
        base_seq,
        "L1: six units at [8, 8]; enemy scout at [10, 8]; objective [12, 8]",
        tuple(options),
    )


class FakeTransport:
    def __init__(self, result="A"):
        self.result = result
        self.calls = []

    def complete(self, payload, timeout_s):
        self.calls.append((payload, timeout_s))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class FastSelectionTests(unittest.TestCase):
    def test_sends_task_context_team_summary_and_options_without_thinking(self):
        selected = command()
        other = command("cmd-b", "stop")
        transport = FakeTransport("A")
        reports = []
        layer = FastLayer(transport, reporter=reports.append)
        decision = layer.decide(request(
            FastOption("A", "hold position", selected),
            FastOption("B", "stop", other),
        ))
        self.assertIs(decision.command, selected)
        self.assertEqual(decision.outcome, "selected")
        self.assertEqual(decision.option_id, "A")
        self.assertIsNone(decision.reason)
        payload, timeout_s = transport.calls[0]
        self.assertEqual(payload["model"], QWEN_MODEL_ID)
        self.assertFalse(payload["enable_thinking"])
        self.assertFalse(payload["stream"])
        self.assertLessEqual(payload["max_tokens"], 24)
        self.assertEqual(timeout_s, 8)
        user = json.loads(payload["messages"][1]["content"])
        self.assertEqual(user, {
            "squad_id": "L1",
            "task_id": "task-1",
            "game_s": 5,
            "valid_until_s": 20,
            "base_seq": 7,
            "team_summary": (
                "L1: six units at [8, 8]; enemy scout at [10, 8]; objective [12, 8]"
            ),
            "options": [
                {"id": "A", "text": "hold position"},
                {"id": "B", "text": "stop"},
            ],
        })
        self.assertNotIn("command", json.dumps(user))
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0].outcome, "selected")

    def test_answer_must_be_exactly_one_option_id(self):
        previous = command("previous")
        transport = FakeTransport("A because it looks safer")
        decision = FastLayer(transport).decide(request(
            FastOption("A", "hold", command()),
        ), previous)
        self.assertEqual(decision.reason, "invalid_response")
        self.assertIs(decision.command, previous)
        self.assertEqual(decision.outcome, "maintained")

    def test_explicit_no_new_command_option_never_manufactures_action(self):
        previous = command("previous")
        decision = FastLayer(FakeTransport("KEEP")).decide(request(
            FastOption("KEEP", "continue current command"),
        ), previous)
        self.assertEqual(decision.outcome, "selected")
        self.assertIs(decision.command, previous)
        without_previous = FastLayer(FakeTransport("KEEP")).decide(request(
            FastOption("KEEP", "no new command"),
        ))
        self.assertIsNone(without_previous.command)


class FastFailureTests(unittest.TestCase):
    def setUp(self):
        self.previous = command("previous", valid_until_s=50)
        self.options = (FastOption("A", "hold", command()),)

    def test_timeout_service_failure_and_invalid_answer_maintain_and_report(self):
        cases = [
            (TimeoutError("late"), "timeout"),
            (RuntimeError("offline"), "service_error"),
            ("not-a-choice", "invalid_response"),
        ]
        for result, reason in cases:
            with self.subTest(reason=reason):
                reports = []
                transport = FakeTransport(result)
                decision = FastLayer(transport, reporter=reports.append).decide(
                    request(*self.options), self.previous,
                )
                self.assertIs(decision.command, self.previous)
                self.assertEqual(decision.reason, reason)
                self.assertEqual(decision.outcome, "maintained")
                self.assertEqual(reports[-1].reason, reason)
                self.assertEqual(len(transport.calls), 1)
                self.assertEqual(transport.calls[0][0]["model"], QWEN_MODEL_ID)

    def test_wall_clock_timeout_ignores_late_valid_answer(self):
        times = iter((0.0, 9.0))
        decision = FastLayer(
            FakeTransport("A"), timeout_s=8, monotonic=lambda: next(times),
        ).decide(request(*self.options), self.previous)
        self.assertEqual(decision.reason, "timeout")
        self.assertIs(decision.command, self.previous)

    def test_game_time_expiry_ignores_answer_but_keeps_valid_previous(self):
        game_times = iter((5, 21))
        decision = FastLayer(
            FakeTransport("A"), game_clock=lambda: next(game_times),
        ).decide(request(*self.options), self.previous)
        self.assertEqual(decision.reason, "expired")
        self.assertIs(decision.command, self.previous)

    def test_expired_selected_command_is_not_returned(self):
        expired = command("expired", valid_until_s=4)
        decision = FastLayer(FakeTransport("A")).decide(request(
            FastOption("A", "expired", expired),
        ), self.previous)
        self.assertEqual(decision.reason, "expired")
        self.assertIs(decision.command, self.previous)

    def test_no_valid_previous_means_no_command_not_a_scripted_stop(self):
        expired = command("expired", valid_until_s=4)
        for previous in (None, expired):
            with self.subTest(previous=previous):
                decision = FastLayer(FakeTransport("bad")).decide(
                    request(*self.options), previous,
                )
                self.assertIsNone(decision.command)
                self.assertEqual(decision.outcome, "no_valid_command")

    def test_previous_command_with_older_base_seq_can_be_maintained(self):
        previous = command("previous-old-state", valid_until_s=50, base_seq=6)
        decision = FastLayer(FakeTransport(RuntimeError("offline"))).decide(
            request(*self.options, base_seq=7), previous,
        )
        self.assertEqual(decision.reason, "service_error")
        self.assertEqual(decision.outcome, "maintained")
        self.assertIs(decision.command, previous)

    def test_new_option_with_older_base_seq_is_rejected(self):
        stale = command("stale-new-option", base_seq=6)
        decision = FastLayer(FakeTransport("A")).decide(request(
            FastOption("A", "stale option", stale), base_seq=7,
        ), self.previous)
        self.assertEqual(decision.reason, "invalid_command")
        self.assertIs(decision.command, self.previous)

    def test_forbidden_or_mismatched_commands_are_rejected(self):
        invalid_commands = [
            command(verb="train"),
            command(verb="produce_tank"),
            command(verb="set-production"),
            command(verb="transfer_units"),
            command(verb="coordinate_squads"),
            command(verb="set_task"),
            command(verb="modify_task"),
            command(verb="hold", payload={"production": "tank"}),
            command(verb="hold", squad_id="OTHER"),
            command(verb="hold", payload={"squad_ids": ["L1", "L2"]}),
            command(verb="hold", base_seq=6),
            command(verb="hold", actor=Role.LAND),
        ]
        for invalid in invalid_commands:
            with self.subTest(invalid=invalid):
                decision = FastLayer(FakeTransport("A")).decide(request(
                    FastOption("A", "invalid", invalid),
                ), self.previous)
                self.assertEqual(decision.reason, "invalid_command")
                self.assertIs(decision.command, self.previous)

    def test_deepseek_is_never_an_automatic_failure_fallback(self):
        self.assertEqual(
            DEEPSEEK_MANUAL_BACKUP, "deepseek-ai/DeepSeek-V3.1-Terminus",
        )
        with self.assertRaises(ValueError):
            FastLayer(FakeTransport("A"), model_id=DEEPSEEK_MANUAL_BACKUP)
        transport = FakeTransport(RuntimeError("offline"))
        decision = FastLayer(transport).decide(request(*self.options), self.previous)
        self.assertEqual(decision.reason, "service_error")
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0][0]["model"], QWEN_MODEL_ID)
        self.assertEqual(decision.report.model_id, QWEN_MODEL_ID)


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        pass

    def read(self, size):
        return self.body


class SiliconFlowTransportTests(unittest.TestCase):
    def test_key_comes_only_from_environment_and_nothing_is_printed(self):
        calls = []

        def opener(http_request, timeout):
            calls.append((http_request, timeout))
            return FakeResponse(json.dumps({
                "choices": [{"message": {"content": "A"}}],
            }).encode("utf-8"))

        transport = SiliconFlowTransport(
            environ={"SILICONFLOW_API_KEY": "test-secret"}, opener=opener,
        )
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            answer = transport.complete({"model": QWEN_MODEL_ID}, 3)
        self.assertEqual(answer, "A")
        self.assertEqual(stdout.getvalue(), "")
        self.assertNotIn("test-secret", stdout.getvalue())
        http_request, timeout = calls[0]
        self.assertEqual(timeout, 3)
        self.assertEqual(http_request.get_header("Authorization"), "Bearer test-secret")

    def test_missing_key_does_not_call_network(self):
        def opener(*args, **kwargs):
            raise AssertionError("network must not be called")

        transport = SiliconFlowTransport(environ={}, opener=opener)
        with self.assertRaises(FastConfigurationError):
            transport.complete({}, 1)

    def test_transport_error_does_not_echo_sensitive_details(self):
        def opener(*args, **kwargs):
            raise urllib.error.URLError("test-secret")

        transport = SiliconFlowTransport(
            environ={"SILICONFLOW_API_KEY": "test-secret"}, opener=opener,
        )
        with self.assertRaises(FastServiceError) as caught:
            transport.complete({}, 1)
        self.assertNotIn("test-secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
