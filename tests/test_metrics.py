import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import Role
from bridge.rts.metrics import JsonlMetricsSink, LatencyTracker


class FakeClock:
    def __init__(self):
        self.now = 10.0

    def __call__(self):
        return self.now


class MetricsTests(unittest.TestCase):
    def test_model_and_total_latency_are_separate(self):
        clock = FakeClock()
        tracker = LatencyTracker(clock)
        attempt = tracker.start(Role.LAND, base_seq=4, game_s=20)
        clock.now += 0.1
        tracker.mark(attempt, "model_start", 20)
        clock.now += 4.2
        tracker.mark(attempt, "model_end", 24)
        clock.now += 0.3
        tracker.mark(attempt, "command_sent", 24)
        clock.now += 0.4
        tracker.mark(attempt, "done", 25)
        self.assertEqual(attempt.decision_ms, 4200)
        self.assertEqual(attempt.end_to_end_ms, 5000)
        with self.assertRaises(ValueError):
            tracker.mark(attempt, "command_sent", 25)

    def test_metrics_file_only_accepts_completed_attempt(self):
        clock = FakeClock()
        tracker = LatencyTracker(clock)
        attempt = tracker.start(Role.FAST, 1, 2)
        with tempfile.TemporaryDirectory() as tmp:
            sink = JsonlMetricsSink(Path(tmp) / "latency.jsonl")
            with self.assertRaises(ValueError):
                sink.write(attempt)
            tracker.mark(attempt, "expired", 3)
            sink.write(attempt)
            rows = [json.loads(line) for line in (Path(tmp) / "latency.jsonl").read_text().splitlines()]
        self.assertEqual(rows[0]["role"], "fast")
        self.assertEqual(rows[0]["marks"][-1]["stage"], "expired")

    def test_marks_cannot_predate_observation(self):
        tracker = LatencyTracker(FakeClock())
        attempt = tracker.start(Role.BUILD, 1, 20)
        with self.assertRaises(ValueError):
            tracker.mark(attempt, "model_start", 19)


if __name__ == "__main__":
    unittest.main()
