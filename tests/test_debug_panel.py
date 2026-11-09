import json
import sys
import unittest
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.debug_panel import DebugPanel


class DebugPanelTests(unittest.TestCase):
    def test_read_only_summary_is_served_over_loopback(self):
        panel = DebugPanel(lambda: {"game_s": 20, "task": "task-1", "status": "failed"}, port=0)
        panel.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{panel.port}/api/summary", timeout=2) as response:
                self.assertEqual(json.loads(response.read())["status"], "failed")
            with urllib.request.urlopen(f"http://127.0.0.1:{panel.port}/", timeout=2) as response:
                self.assertIn(b"Internal verification only", response.read())
        finally:
            panel.stop()
        self.assertIsNone(panel.server)


if __name__ == "__main__":
    unittest.main()
