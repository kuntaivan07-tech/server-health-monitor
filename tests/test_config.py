"""Unit tests for configuration loading and validation."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from monitor.config import load_config


class TestConfig(unittest.TestCase):
    def test_load_and_validate_yaml(self) -> None:
        yaml_text = """
server_name: "prod-eu-01"
check_interval_seconds: 15
alerts:
  consecutive_failures: 3
  cooldown_minutes: 20
thresholds:
  cpu_percent: 80
  ram_percent: 90
systemd_services:
  - nginx
tcp_checks:
  - name: "SSH"
    host: "127.0.0.1"
    port: 22
http_checks:
  - name: "API"
    url: "https://example.com/health"
    expected_status: 200
telegram:
  enabled: false
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.yaml"
            cfg_path.write_text(yaml_text, encoding="utf-8")
            cfg = load_config(cfg_path, env_path=None)

        self.assertEqual(cfg.server_name, "prod-eu-01")
        self.assertEqual(cfg.check_interval_seconds, 15.0)
        self.assertEqual(cfg.alerts.consecutive_failures, 3)
        self.assertEqual(cfg.thresholds.cpu_percent, 80.0)
        self.assertEqual(cfg.systemd_services, ["nginx"])
        self.assertEqual(len(cfg.tcp_checks), 1)
        self.assertEqual(len(cfg.http_checks), 1)
        self.assertEqual(cfg.validate(), [])

    def test_validation_catches_bad_values(self) -> None:
        yaml_text = """
check_interval_seconds: 1
thresholds:
  cpu_percent: 150
tcp_checks:
  - name: "BadPort"
    host: "127.0.0.1"
    port: 99999
http_checks:
  - name: "BadURL"
    url: "ftp://example.com"
telegram:
  enabled: true
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.yaml"
            cfg_path.write_text(yaml_text, encoding="utf-8")
            old_tok = os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            old_chat = os.environ.pop("TELEGRAM_CHAT_ID", None)
            try:
                cfg = load_config(cfg_path, env_path=None)
            finally:
                if old_tok is not None:
                    os.environ["TELEGRAM_BOT_TOKEN"] = old_tok
                if old_chat is not None:
                    os.environ["TELEGRAM_CHAT_ID"] = old_chat

        errors = cfg.validate()
        self.assertTrue(any("check_interval_seconds" in e for e in errors))
        self.assertTrue(any("cpu_percent" in e for e in errors))
        self.assertTrue(any("invalid port" in e for e in errors))
        self.assertTrue(any("http:// or https://" in e for e in errors))
        self.assertTrue(any("TELEGRAM_BOT_TOKEN" in e for e in errors))


if __name__ == "__main__":
    unittest.main()
