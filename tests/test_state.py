"""Unit tests for SQLite store & anti-flapping alert state machine."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from monitor.config import AlertPolicy
from monitor.state import MonitorStore


class TestAlertStateMachine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = MonitorStore(
            Path(self._tmp.name) / "test.db",
            AlertPolicy(consecutive_failures=2, cooldown_minutes=10.0, send_recovery=True),
        )
        self.store.connect()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_hysteresis_cooldown_and_recovery(self) -> None:
        t0 = 1_700_000_000.0

        # Healthy sample -> no alert
        self.assertIsNone(self.store.record_check("tcp:db", "PostgreSQL", True, "open", now=t0))

        # 1st failure -> below consecutive_failures=2 -> suppressed (anti-flapping)
        self.assertIsNone(
            self.store.record_check("tcp:db", "PostgreSQL", False, "timeout", now=t0 + 30)
        )

        # 2nd consecutive failure -> opens ALERT
        tr = self.store.record_check("tcp:db", "PostgreSQL", False, "timeout", now=t0 + 60)
        self.assertIsNotNone(tr)
        assert tr is not None
        self.assertEqual(tr.event_type, "ALERT")

        # 3rd failure within cooldown (10 min = 600s) -> no spam
        self.assertIsNone(
            self.store.record_check("tcp:db", "PostgreSQL", False, "timeout", now=t0 + 300)
        )

        # Still failing after cooldown expires -> REPEAT alert
        tr2 = self.store.record_check("tcp:db", "PostgreSQL", False, "timeout", now=t0 + 700)
        self.assertIsNotNone(tr2)
        assert tr2 is not None
        self.assertEqual(tr2.event_type, "REPEAT")
        self.assertAlmostEqual(tr2.downtime_seconds or 0.0, 640.0, places=1)

        # Recovers -> RESOLVED with exact downtime (760 - 60 = 700s)
        tr3 = self.store.record_check("tcp:db", "PostgreSQL", True, "open (4 ms)", now=t0 + 760)
        self.assertIsNotNone(tr3)
        assert tr3 is not None
        self.assertEqual(tr3.event_type, "RESOLVED")
        self.assertAlmostEqual(tr3.downtime_seconds or 0.0, 700.0, places=1)

        # Incidents logged in DB
        incidents = self.store.get_recent_incidents(limit=10)
        self.assertEqual([i.event_type for i in incidents], ["RESOLVED", "ALERT"])

        # Uptime summary: 2 OK out of 6 total samples
        summary = self.store.get_uptime_summary(window_hours=24.0, now=t0 + 800)
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0].ok_samples, 2)
        self.assertEqual(summary[0].total_samples, 6)
        self.assertAlmostEqual(summary[0].percent, 33.33, places=1)

    def test_maintenance_mute_silences_notifications(self) -> None:
        t0 = 1_700_000_000.0
        self.store.set_mute_until(t0 + 600)
        self.assertTrue(self.store.is_muted(now=t0 + 100))

        self.store.record_check("sys:cpu", "CPU", False, "95%", now=t0 + 10)
        tr = self.store.record_check("sys:cpu", "CPU", False, "96%", now=t0 + 40)
        # Incident is recorded in DB, but Telegram notification is muted
        self.assertIsNone(tr)
        self.assertEqual(len(self.store.get_recent_incidents()), 1)

        # Unmute
        self.store.set_mute_until(0.0)
        self.assertFalse(self.store.is_muted(now=t0 + 50))
        tr_rec = self.store.record_check("sys:cpu", "CPU", True, "20%", now=t0 + 100)
        self.assertIsNotNone(tr_rec)
        assert tr_rec is not None
        self.assertEqual(tr_rec.event_type, "RESOLVED")


if __name__ == "__main__":
    unittest.main()
