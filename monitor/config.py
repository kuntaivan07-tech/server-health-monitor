"""Configuration dataclasses, YAML loader, and environment variable overrides."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import socket
from typing import Any

from dotenv import load_dotenv
import yaml


@dataclass(slots=True)
class AlertPolicy:
    consecutive_failures: int = 2
    cooldown_minutes: float = 30.0
    send_recovery: bool = True
    ssl_expiry_warn_days: int = 14


@dataclass(slots=True)
class Thresholds:
    cpu_percent: float = 85.0
    ram_percent: float = 85.0
    swap_percent: float = 80.0
    disk_percent: float = 85.0
    load_per_core: float = 2.0
    disk_mountpoints: list[str] = field(default_factory=list)


@dataclass(slots=True)
class TcpCheck:
    name: str
    host: str
    port: int
    timeout: float = 3.0


@dataclass(slots=True)
class HttpCheck:
    name: str
    url: str
    expected_status: int = 200
    contains: str = ""
    timeout: float = 8.0
    check_ssl: bool = True


@dataclass(slots=True)
class TelegramConfig:
    enabled: bool = True
    polling: bool = True
    bot_token: str = ""
    chat_id: int = 0
    admin_ids: set[int] = field(default_factory=set)


@dataclass(slots=True)
class MonitorConfig:
    server_name: str = ""
    check_interval_seconds: float = 30.0
    db_path: str = "data/monitor.db"
    log_level: str = "INFO"
    alerts: AlertPolicy = field(default_factory=AlertPolicy)
    thresholds: Thresholds = field(default_factory=Thresholds)
    systemd_services: list[str] = field(default_factory=list)
    tcp_checks: list[TcpCheck] = field(default_factory=list)
    http_checks: list[HttpCheck] = field(default_factory=list)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)

    def validate(self) -> list[str]:
        """Return a list of validation errors (empty list means valid)."""
        errors: list[str] = []
        if self.check_interval_seconds < 5:
            errors.append("check_interval_seconds must be >= 5")
        if self.alerts.consecutive_failures < 1:
            errors.append("alerts.consecutive_failures must be >= 1")
        if self.alerts.cooldown_minutes < 0:
            errors.append("alerts.cooldown_minutes must be >= 0")

        for field_name in ("cpu_percent", "ram_percent", "swap_percent", "disk_percent"):
            val = getattr(self.thresholds, field_name)
            if not (1.0 <= val <= 100.0):
                errors.append(f"thresholds.{field_name} must be between 1 and 100 (got {val})")

        for tcp in self.tcp_checks:
            if not tcp.host:
                errors.append(f"tcp_checks[{tcp.name!r}]: host is required")
            if not (1 <= tcp.port <= 65535):
                errors.append(f"tcp_checks[{tcp.name!r}]: invalid port {tcp.port}")

        for http in self.http_checks:
            if not http.url.startswith(("http://", "https://")):
                errors.append(f"http_checks[{http.name!r}]: url must start with http:// or https://")
            if not (100 <= http.expected_status <= 599):
                errors.append(f"http_checks[{http.name!r}]: invalid expected_status {http.expected_status}")

        if self.telegram.enabled:
            if not self.telegram.bot_token:
                errors.append("telegram.enabled=true but TELEGRAM_BOT_TOKEN is not set")
            if self.telegram.chat_id == 0:
                errors.append("telegram.enabled=true but TELEGRAM_CHAT_ID is not set")

        return errors


def _parse_int_set(raw: Any) -> set[int]:
    if not raw:
        return set()
    if isinstance(raw, (list, tuple, set)):
        items = [str(x).strip() for x in raw]
    else:
        items = [part.strip() for part in str(raw).split(",")]
    out: set[int] = set()
    for item in items:
        if item and item.lstrip("-").isdigit():
            out.add(int(item))
    return out


def _parse_chat_id(raw: Any) -> int:
    text = str(raw or "").strip()
    if text and text.lstrip("-").isdigit():
        return int(text)
    return 0


def load_config(
    config_path: str | Path = "config.yaml",
    *,
    env_path: str | Path | None = ".env",
) -> MonitorConfig:
    """Load YAML configuration and overlay environment variables."""
    if env_path is not None:
        env_file = Path(env_path)
        if env_file.is_file():
            load_dotenv(env_file, override=False)

    path = Path(config_path)
    raw: dict[str, Any] = {}
    if path.is_file():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw = loaded

    alerts_raw = raw.get("alerts") or {}
    alerts = AlertPolicy(
        consecutive_failures=int(alerts_raw.get("consecutive_failures", 2)),
        cooldown_minutes=float(alerts_raw.get("cooldown_minutes", 30.0)),
        send_recovery=bool(alerts_raw.get("send_recovery", True)),
        ssl_expiry_warn_days=int(alerts_raw.get("ssl_expiry_warn_days", 14)),
    )

    th_raw = raw.get("thresholds") or {}
    thresholds = Thresholds(
        cpu_percent=float(th_raw.get("cpu_percent", 85.0)),
        ram_percent=float(th_raw.get("ram_percent", 85.0)),
        swap_percent=float(th_raw.get("swap_percent", 80.0)),
        disk_percent=float(th_raw.get("disk_percent", 85.0)),
        load_per_core=float(th_raw.get("load_per_core", 2.0)),
        disk_mountpoints=[str(m) for m in (th_raw.get("disk_mountpoints") or [])],
    )

    tcp_checks = [
        TcpCheck(
            name=str(item.get("name") or f"{item.get('host')}:{item.get('port')}"),
            host=str(item.get("host", "")).strip(),
            port=int(item.get("port", 0)),
            timeout=float(item.get("timeout", 3.0)),
        )
        for item in (raw.get("tcp_checks") or [])
        if isinstance(item, dict)
    ]

    http_checks = [
        HttpCheck(
            name=str(item.get("name") or item.get("url") or "http"),
            url=str(item.get("url", "")).strip(),
            expected_status=int(item.get("expected_status", 200)),
            contains=str(item.get("contains", "")),
            timeout=float(item.get("timeout", 8.0)),
            check_ssl=bool(item.get("check_ssl", True)),
        )
        for item in (raw.get("http_checks") or [])
        if isinstance(item, dict)
    ]

    tg_raw = raw.get("telegram") or {}
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip() or str(tg_raw.get("bot_token", "")).strip()
    chat_id = _parse_chat_id(os.getenv("TELEGRAM_CHAT_ID")) or _parse_chat_id(tg_raw.get("chat_id"))
    admin_ids = _parse_int_set(os.getenv("ADMIN_IDS")) or _parse_int_set(tg_raw.get("admin_ids"))
    if not admin_ids and chat_id > 0:
        admin_ids = {chat_id}

    telegram = TelegramConfig(
        enabled=bool(tg_raw.get("enabled", True)),
        polling=bool(tg_raw.get("polling", True)),
        bot_token=token,
        chat_id=chat_id,
        admin_ids=admin_ids,
    )

    server_name = (
        os.getenv("SERVER_NAME", "").strip()
        or str(raw.get("server_name", "")).strip()
        or socket.gethostname()
    )

    return MonitorConfig(
        server_name=server_name,
        check_interval_seconds=float(raw.get("check_interval_seconds", 30.0)),
        db_path=str(raw.get("db_path", "data/monitor.db")),
        log_level=str(raw.get("log_level", "INFO")).upper(),
        alerts=alerts,
        thresholds=thresholds,
        systemd_services=[str(s).strip() for s in (raw.get("systemd_services") or []) if str(s).strip()],
        tcp_checks=tcp_checks,
        http_checks=http_checks,
        telegram=telegram,
    )
