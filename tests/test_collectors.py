"""Unit tests for system collectors, duration formatting, and HTML escaping."""

from __future__ import annotations

import unittest

from monitor.collectors import collect_system_snapshot, format_duration
from monitor.notifier import esc


class TestCollectors(unittest.TestCase):
    def test_format_duration(self) -> None:
        self.assertEqual(format_duration(0), "0s")
        self.assertEqual(format_duration(45), "45s")
        self.assertEqual(format_duration(125), "2m 5s")
        self.assertEqual(format_duration(3665), "1h 1m")
        self.assertEqual(format_duration(90061), "1d 1h 1m")

    def test_collect_system_snapshot(self) -> None:
        snap = collect_system_snapshot(server_name="test-host", cpu_sample_interval=0.05)
        self.assertEqual(snap.hostname, "test-host")
        self.assertGreaterEqual(snap.cpu_cores, 1)
        self.assertGreater(snap.ram_total_gb, 0)
        self.assertGreaterEqual(snap.ram_percent, 0)
        self.assertGreater(len(snap.disks), 0)

    def test_html_escaping(self) -> None:
        self.assertEqual(esc('<script>"&"'), "&lt;script&gt;&quot;&amp;&quot;")


if __name__ == "__main__":
    unittest.main()
