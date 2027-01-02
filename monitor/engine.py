"""Core monitoring engine: evaluates thresholds, runs probes, formats reports & alerts."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
import logging
import time
from typing import Optional

import aiohttp

from .collectors import (
    SystemSnapshot,
    collect_system_snapshot,
    collect_top_processes,
    format_duration,
)
from .config import MonitorConfig
from .notifier import TelegramClient, esc
from .probes import ProbeResult, probe_http, probe_systemd_service, probe_tcp
from .state import AlertTransition, MonitorStore

log = logging.getLogger("monitor.engine")


@dataclass(slots=True)
class CheckCycleReport:
    snapshot: SystemSnapshot
    probes: list[ProbeResult] = field(default_factory=list)
    transitions: list[AlertTransition] = field(default_factory=list)


class MonitorEngine:
    def __init__(
        self,
        config: MonitorConfig,
        store: MonitorStore,
        notifier: Optional[TelegramClient] = None,
    ) -> None:
        self.config = config
        self.store = store
        self.notifier = notifier
        self._http_session: Optional[aiohttp.ClientSession] = None
        self._last_prune_at: float = 0.0
        self.last_report: Optional[CheckCycleReport] = None

    async def start(self) -> None:
        if self._http_session is None or self._http_session.closed:
            self._http_session = aiohttp.ClientSession(
                headers={"User-Agent": "ServerHealthMonitor/1.0"},
            )

    async def close(self) -> None:
        if self._http_session is not None and not self._http_session.closed:
            await self._http_session.close()
        self._http_session = None

    # ------------------------------------------------------------------ #
    # Full check cycle
    # ------------------------------------------------------------------ #
    async def run_once(self, *, send_alerts: bool = True) -> CheckCycleReport:
        """Collect system metrics + run all probes + evaluate alert transitions."""
        await self.start()
        assert self._http_session is not None

        snapshot_task = asyncio.to_thread(
            collect_system_snapshot,
            self.config.server_name,
            self.config.thresholds.disk_mountpoints or None,
        )

        probe_coros = []
        for svc in self.config.systemd_services:
            probe_coros.append(probe_systemd_service(svc))
        for tcp in self.config.tcp_checks:
            probe_coros.append(probe_tcp(tcp))
        for http in self.config.http_checks:
            probe_coros.append(
                probe_http(
                    http,
                    self._http_session,
                    ssl_warn_days=self.config.alerts.ssl_expiry_warn_days,
                )
            )

        snapshot, raw_probe_results = await asyncio.gather(
            snapshot_task,
            asyncio.gather(*probe_coros, return_exceptions=True),
        )

        probes: list[ProbeResult] = []
        for res in raw_probe_results:
            if isinstance(res, Exception):
                log.error("Probe execution error: %s", res)
                continue
            if res is None:
                continue
            if isinstance(res, list):
                probes.extend(res)
            else:
                probes.append(res)

        transitions: list[AlertTransition] = []
        now = time.time()

        # 1. System resource threshold checks
        for key, label, ok, detail in self._evaluate_system_checks(snapshot):
            tr = self.store.record_check(key, label, ok, detail, now=now)
            if tr is not None:
                transitions.append(tr)

        # 2. Service / TCP / HTTP / SSL probes
        for p in probes:
            tr = self.store.record_check(p.key, p.name, p.ok, p.detail, now=now)
            if tr is not None:
                transitions.append(tr)

        # Periodic retention cleanup (once every 6h)
        if now - self._last_prune_at > 21600:
            self.store.prune_old_samples(retention_days=7, now=now)
            self._last_prune_at = now

        report = CheckCycleReport(snapshot=snapshot, probes=probes, transitions=transitions)
        self.last_report = report

        if send_alerts and transitions and self.notifier and self.config.telegram.enabled:
            for tr in transitions:
                msg = self.format_transition(tr)
                await self.notifier.send_message(msg)

        return report

    def _evaluate_system_checks(
        self, snap: SystemSnapshot
    ) -> list[tuple[str, str, bool, str]]:
        th = self.config.thresholds
        checks: list[tuple[str, str, bool, str]] = []

        checks.append(
            (
                "sys:cpu",
                "CPU Usage",
                snap.cpu_percent < th.cpu_percent,
                f"{snap.cpu_percent:.1f}% (threshold {th.cpu_percent:.0f}%)",
            )
        )
        checks.append(
            (
                "sys:ram",
                "RAM Usage",
                snap.ram_percent < th.ram_percent,
                f"{snap.ram_percent:.1f}% ({snap.ram_used_gb:.1f}/{snap.ram_total_gb:.1f} GB, threshold {th.ram_percent:.0f}%)",
            )
        )
        if snap.swap_total_gb > 0:
            checks.append(
                (
                    "sys:swap",
                    "Swap Usage",
                    snap.swap_percent < th.swap_percent,
                    f"{snap.swap_percent:.1f}% ({snap.swap_used_gb:.1f}/{snap.swap_total_gb:.1f} GB, threshold {th.swap_percent:.0f}%)",
                )
            )
        if snap.load_avg is not None and th.load_per_core > 0:
            l1 = snap.load_avg[0]
            limit = th.load_per_core * snap.cpu_cores
            checks.append(
                (
                    "sys:load",
                    "Load Average (1m)",
                    l1 < limit,
                    f"{l1:.2f} across {snap.cpu_cores} cores (threshold {limit:.1f})",
                )
            )
        for disk in snap.disks:
            checks.append(
                (
                    f"sys:disk:{disk.mountpoint}",
                    f"Disk {disk.mountpoint}",
                    disk.percent < th.disk_percent,
                    f"{disk.percent:.1f}% used ({disk.free_gb:.1f} GB free, threshold {th.disk_percent:.0f}%)",
                )
            )

        return checks

    # ------------------------------------------------------------------ #
    # Formatting helpers (HTML for Telegram)
    # ------------------------------------------------------------------ #
    def format_transition(self, tr: AlertTransition) -> str:
        host = esc(self.config.server_name)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if tr.event_type == "RESOLVED":
            down = format_duration(tr.downtime_seconds or 0.0)
            return (
                f"🟢 <b>[RESOLVED] {host}</b>\n\n"
                f"<b>Check:</b> {esc(tr.label)}\n"
                f"<b>Status:</b> {esc(tr.detail)}\n"
                f"<b>Downtime:</b> {esc(down)}\n"
                f"🕒 {stamp}"
            )
        prefix = "🔴 <b>[ALERT]" if tr.event_type == "ALERT" else "🟠 <b>[ONGOING ALERT]"
        extra = (
            f"\n<b>Duration:</b> {esc(format_duration(tr.downtime_seconds))}"
            if tr.downtime_seconds
            else ""
        )
        return (
            f"{prefix} {host}</b>\n\n"
            f"<b>Check:</b> {esc(tr.label)}\n"
            f"<b>Detail:</b> {esc(tr.detail)}{extra}\n"
            f"🕒 {stamp}"
        )

    def format_status_report(self, report: CheckCycleReport) -> str:
        s = report.snapshot
        th = self.config.thresholds
        cpu_icon = "🔴" if s.cpu_percent >= th.cpu_percent else "🟢"
        ram_icon = "🔴" if s.ram_percent >= th.ram_percent else "🟢"

        lines = [
            f"🖥 <b>Server Status — {esc(s.hostname)}</b>",
            f"<i>{esc(s.os_label)} • Uptime: {esc(format_duration(s.uptime_seconds))}</i>",
            "",
            f"{cpu_icon} <b>CPU:</b> {s.cpu_percent:.1f}% ({s.cpu_cores} cores)",
        ]
        if s.load_avg is not None:
            lines.append(
                f"📈 <b>Load avg:</b> {s.load_avg[0]:.2f}, {s.load_avg[1]:.2f}, {s.load_avg[2]:.2f}"
            )
        lines.append(
            f"{ram_icon} <b>RAM:</b> {s.ram_percent:.1f}% ({s.ram_used_gb:.1f} / {s.ram_total_gb:.1f} GB)"
        )
        if s.swap_total_gb > 0:
            sw_icon = "🔴" if s.swap_percent >= th.swap_percent else "🟢"
            lines.append(
                f"{sw_icon} <b>Swap:</b> {s.swap_percent:.1f}% ({s.swap_used_gb:.1f} / {s.swap_total_gb:.1f} GB)"
            )

        if s.disks:
            lines.append("")
            lines.append("💾 <b>Disks:</b>")
            for d in s.disks[:8]:
                d_icon = "🔴" if d.percent >= th.disk_percent else "🟢"
                lines.append(
                    f"  {d_icon} <code>{esc(d.mountpoint)}</code>: {d.percent:.1f}% "
                    f"({d.used_gb:.1f}/{d.total_gb:.1f} GB, free {d.free_gb:.1f} GB)"
                )

        if report.probes:
            lines.append("")
            lines.append("🔌 <b>Services &amp; Endpoints:</b>")
            for p in report.probes:
                icon = "🟢" if p.ok else "🔴"
                lines.append(f"  {icon} <b>{esc(p.name)}</b> — {esc(p.detail)}")

        if self.store.is_muted():
            rem = format_duration(self.store.get_mute_until() - time.time())
            lines.append("")
            lines.append(f"🔇 <i>Alerts muted for {esc(rem)}</i>")

        return "\n".join(lines)

    async def format_top_report(self) -> str:
        by_cpu, by_ram = await asyncio.to_thread(collect_top_processes, 6)
        lines = [f"📊 <b>Top Processes — {esc(self.config.server_name)}</b>", "", "<b>🔥 By CPU:</b>"]
        for p in by_cpu:
            lines.append(f"  <code>{p.pid:>6}</code> {esc(p.name[:24]):24} — {p.cpu_percent:.1f}% CPU ({p.memory_mb:.0f} MB)")
        lines.append("")
        lines.append("<b>🧠 By RAM:</b>")
        for p in by_ram:
            lines.append(f"  <code>{p.pid:>6}</code> {esc(p.name[:24]):24} — {p.memory_mb:.0f} MB ({p.memory_percent:.1f}%)")
        return "\n".join(lines)

    def format_services_report(self, report: CheckCycleReport) -> str:
        if not report.probes:
            return "ℹ️ No systemd services, TCP ports, or HTTP endpoints are configured."
        lines = [f"🔌 <b>Services &amp; Endpoints — {esc(self.config.server_name)}</b>", ""]
        for p in report.probes:
            icon = "🟢" if p.ok else "🔴"
            lines.append(f"{icon} <b>[{esc(p.kind.upper())}] {esc(p.name)}</b>\n    {esc(p.detail)}")
        return "\n".join(lines)

    def format_uptime_report(self, hours: float = 24.0) -> str:
        items = self.store.get_uptime_summary(window_hours=hours)
        if not items:
            return "ℹ️ No monitoring history recorded yet."
        lines = [f"⏱ <b>Availability (last {hours:g}h) — {esc(self.config.server_name)}</b>", ""]
        for u in items:
            icon = "🟢" if u.current_ok else "🔴"
            lines.append(
                f"{icon} <b>{esc(u.label)}</b>: <code>{u.percent:.2f}%</code> ({u.ok_samples}/{u.total_samples})"
            )
        return "\n".join(lines)

    def format_incidents_report(self, limit: int = 10) -> str:
        records = self.store.get_recent_incidents(limit=limit)
        if not records:
            return f"🟢 <b>No incidents recorded on {esc(self.config.server_name)}</b>"
        lines = [f"🚨 <b>Recent Incidents — {esc(self.config.server_name)}</b>", ""]
        for r in records:
            icon = "🟢" if r.event_type == "RESOLVED" else "🔴"
            stamp = datetime.fromtimestamp(r.ts).strftime("%d.%m %H:%M")
            down = f" (down {format_duration(r.downtime_seconds)})" if r.downtime_seconds else ""
            lines.append(
                f"{icon} <b>{stamp}</b> [{esc(r.event_type)}] {esc(r.label)}{esc(down)}\n"
                f"    <i>{esc(r.detail)}</i>"
            )
        return "\n".join(lines)

    # ------------------------------------------------------------------ #
    # Background polling loop
    # ------------------------------------------------------------------ #
    async def run_forever(self, stop_event: asyncio.Event) -> None:
        log.info(
            "Monitoring loop started for '%s' (interval=%.0fs, tcp=%d, http=%d, systemd=%d)",
            self.config.server_name,
            self.config.check_interval_seconds,
            len(self.config.tcp_checks),
            len(self.config.http_checks),
            len(self.config.systemd_services),
        )
        while not stop_event.is_set():
            started = time.monotonic()
            try:
                await self.run_once(send_alerts=True)
            except Exception:
                log.exception("Unexpected error during monitoring cycle")

            elapsed = time.monotonic() - started
            wait_s = max(1.0, self.config.check_interval_seconds - elapsed)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
            except asyncio.TimeoutError:
                pass
