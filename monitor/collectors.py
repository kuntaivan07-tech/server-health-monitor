"""System resource metrics collector (CPU, RAM, Swap, Disk, Load, Network, Top Processes)."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import platform
import time
from typing import Optional

import psutil


@dataclass(slots=True)
class DiskUsage:
    mountpoint: str
    device: str
    fstype: str
    total_gb: float
    used_gb: float
    free_gb: float
    percent: float


@dataclass(slots=True)
class ProcessInfo:
    pid: int
    name: str
    cpu_percent: float
    memory_percent: float
    memory_mb: float


@dataclass(slots=True)
class SystemSnapshot:
    hostname: str
    os_label: str
    uptime_seconds: float
    cpu_percent: float
    cpu_cores: int
    load_avg: Optional[tuple[float, float, float]]
    ram_total_gb: float
    ram_used_gb: float
    ram_percent: float
    swap_total_gb: float
    swap_used_gb: float
    swap_percent: float
    net_sent_mb: float
    net_recv_mb: float
    disks: list[DiskUsage] = field(default_factory=list)
    collected_at: float = field(default_factory=time.time)


_GB = 1024 ** 3
_MB = 1024 ** 2

# Pseudo/virtual filesystems to ignore when auto-discovering Linux mountpoints
_IGNORED_FSTYPES = {
    "squashfs",
    "tmpfs",
    "devtmpfs",
    "overlay",
    "proc",
    "sysfs",
    "cgroup",
    "cgroup2",
    "autofs",
    "debugfs",
    "tracefs",
    "fusectl",
    "mqueue",
    "hugetlbfs",
    "pstore",
}


def format_duration(seconds: float) -> str:
    """Format seconds into a compact human-readable duration (e.g. '3d 4h 12m')."""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if not parts or (days == 0 and hours == 0):
        parts.append(f"{secs}s")
    return " ".join(parts)


def collect_disks(mountpoints: list[str] | None = None) -> list[DiskUsage]:
    """Collect disk usage for specified mountpoints or all physical partitions."""
    disks: list[DiskUsage] = []
    seen_mounts: set[str] = set()

    if mountpoints:
        for mp in mountpoints:
            try:
                usage = psutil.disk_usage(mp)
            except OSError:
                continue
            disks.append(
                DiskUsage(
                    mountpoint=mp,
                    device="",
                    fstype="",
                    total_gb=usage.total / _GB,
                    used_gb=usage.used / _GB,
                    free_gb=usage.free / _GB,
                    percent=float(usage.percent),
                )
            )
        return disks

    for part in psutil.disk_partitions(all=False):
        if part.mountpoint in seen_mounts:
            continue
        if part.fstype.lower() in _IGNORED_FSTYPES:
            continue
        if "cdrom" in part.opts.lower() or not part.fstype:
            continue
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except OSError:
            continue
        if usage.total == 0:
            continue
        seen_mounts.add(part.mountpoint)
        disks.append(
            DiskUsage(
                mountpoint=part.mountpoint,
                device=part.device,
                fstype=part.fstype,
                total_gb=usage.total / _GB,
                used_gb=usage.used / _GB,
                free_gb=usage.free / _GB,
                percent=float(usage.percent),
            )
        )
    return disks


def collect_system_snapshot(
    server_name: str = "",
    disk_mountpoints: list[str] | None = None,
    cpu_sample_interval: float = 0.5,
) -> SystemSnapshot:
    """Collect a full point-in-time snapshot of host health metrics."""
    cpu_pct = float(psutil.cpu_percent(interval=cpu_sample_interval))
    cpu_cores = psutil.cpu_count(logical=True) or 1

    load_avg: Optional[tuple[float, float, float]] = None
    if hasattr(os, "getloadavg"):
        try:
            l1, l5, l15 = os.getloadavg()
            load_avg = (round(l1, 2), round(l5, 2), round(l15, 2))
        except OSError:
            load_avg = None

    vm = psutil.virtual_memory()
    sw = psutil.swap_memory()
    net = psutil.net_io_counters()
    uptime = max(0.0, time.time() - psutil.boot_time())

    return SystemSnapshot(
        hostname=server_name or platform.node(),
        os_label=f"{platform.system()} {platform.release()}",
        uptime_seconds=uptime,
        cpu_percent=cpu_pct,
        cpu_cores=cpu_cores,
        load_avg=load_avg,
        ram_total_gb=vm.total / _GB,
        ram_used_gb=vm.used / _GB,
        ram_percent=float(vm.percent),
        swap_total_gb=sw.total / _GB,
        swap_used_gb=sw.used / _GB,
        swap_percent=float(sw.percent) if sw.total > 0 else 0.0,
        net_sent_mb=(net.bytes_sent / _MB) if net else 0.0,
        net_recv_mb=(net.bytes_recv / _MB) if net else 0.0,
        disks=collect_disks(disk_mountpoints),
    )


def collect_top_processes(limit: int = 8) -> tuple[list[ProcessInfo], list[ProcessInfo]]:
    """Return (top_by_cpu, top_by_ram) process lists."""
    procs: list[psutil.Process] = []
    for p in psutil.process_iter(["pid", "name"]):
        try:
            p.cpu_percent(interval=None)
            procs.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    time.sleep(0.25)

    items: list[ProcessInfo] = []
    for p in procs:
        try:
            cpu = float(p.cpu_percent(interval=None))
            mem_pct = float(p.memory_percent())
            mem_mb = float(p.memory_info().rss) / _MB
            name = p.info.get("name") or str(p.pid)
            if name.lower() == "system idle process":
                continue
            items.append(
                ProcessInfo(
                    pid=p.pid,
                    name=name,
                    cpu_percent=cpu,
                    memory_percent=mem_pct,
                    memory_mb=mem_mb,
                )
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    by_cpu = sorted(items, key=lambda x: x.cpu_percent, reverse=True)[:limit]
    by_ram = sorted(items, key=lambda x: x.memory_mb, reverse=True)[:limit]
    return by_cpu, by_ram
