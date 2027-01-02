"""Async service, TCP port, HTTP/HTTPS endpoint, and TLS certificate probes."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import platform
import shutil
import socket
import ssl
import time
from typing import Optional
from urllib.parse import urlparse

import aiohttp

from .config import HttpCheck, TcpCheck


@dataclass(slots=True)
class ProbeResult:
    key: str                  # Unique stable identifier (e.g. "tcp:Local SSH", "systemd:nginx")
    kind: str                 # "systemd" | "tcp" | "http" | "ssl"
    name: str                 # Human-readable label
    ok: bool
    detail: str               # Summary message (e.g. "active (running)", "200 OK in 42ms")
    latency_ms: Optional[float] = None


async def probe_tcp(check: TcpCheck) -> ProbeResult:
    """Attempt an async TCP connection to host:port and measure latency."""
    key = f"tcp:{check.name}"
    started = time.monotonic()
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(check.host, check.port),
            timeout=check.timeout,
        )
        latency = (time.monotonic() - started) * 1000.0
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        del reader
        return ProbeResult(
            key=key,
            kind="tcp",
            name=f"{check.name} ({check.host}:{check.port})",
            ok=True,
            detail=f"open ({latency:.0f} ms)",
            latency_ms=latency,
        )
    except asyncio.TimeoutError:
        return ProbeResult(
            key=key,
            kind="tcp",
            name=f"{check.name} ({check.host}:{check.port})",
            ok=False,
            detail=f"connection timeout after {check.timeout:.1f}s",
        )
    except OSError as exc:
        return ProbeResult(
            key=key,
            kind="tcp",
            name=f"{check.name} ({check.host}:{check.port})",
            ok=False,
            detail=f"unreachable ({exc.strerror or exc})",
        )


def _fetch_ssl_days_remaining(hostname: str, port: int, timeout: float) -> tuple[bool, str, Optional[int]]:
    """Inspect TLS certificate expiry date on hostname:port (runs in worker thread)."""
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((hostname, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=hostname) as ssock:
                cert = ssock.getpeercert()
        not_after = cert.get("notAfter") if cert else None
        if not not_after:
            return False, "certificate has no expiry date", None
        expiry = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
        days_left = int((expiry - datetime.now(timezone.utc)).total_seconds() // 86400)
        return True, f"expires in {days_left}d ({expiry.strftime('%Y-%m-%d')})", days_left
    except Exception as exc:
        return False, f"TLS check error: {exc}", None


async def probe_http(
    check: HttpCheck,
    session: aiohttp.ClientSession,
    *,
    ssl_warn_days: int = 14,
) -> list[ProbeResult]:
    """Run an HTTP/HTTPS healthcheck and optional TLS certificate expiry probe."""
    results: list[ProbeResult] = []
    key = f"http:{check.name}"
    started = time.monotonic()
    timeout = aiohttp.ClientTimeout(total=check.timeout)

    try:
        async with session.get(check.url, timeout=timeout, allow_redirects=True) as resp:
            latency = (time.monotonic() - started) * 1000.0
            status = resp.status
            body = ""
            if check.contains:
                body = await resp.text(errors="ignore")

        if status != check.expected_status:
            results.append(
                ProbeResult(
                    key=key,
                    kind="http",
                    name=check.name,
                    ok=False,
                    detail=f"HTTP {status} (expected {check.expected_status}) in {latency:.0f} ms",
                    latency_ms=latency,
                )
            )
        elif check.contains and check.contains not in body:
            results.append(
                ProbeResult(
                    key=key,
                    kind="http",
                    name=check.name,
                    ok=False,
                    detail=f"HTTP {status}, missing expected text {check.contains!r}",
                    latency_ms=latency,
                )
            )
        else:
            results.append(
                ProbeResult(
                    key=key,
                    kind="http",
                    name=check.name,
                    ok=True,
                    detail=f"HTTP {status} ({latency:.0f} ms)",
                    latency_ms=latency,
                )
            )
    except asyncio.TimeoutError:
        results.append(
            ProbeResult(
                key=key,
                kind="http",
                name=check.name,
                ok=False,
                detail=f"timeout after {check.timeout:.1f}s",
            )
        )
    except aiohttp.ClientError as exc:
        results.append(
            ProbeResult(
                key=key,
                kind="http",
                name=check.name,
                ok=False,
                detail=f"request failed ({type(exc).__name__}: {exc})",
            )
        )

    parsed = urlparse(check.url)
    if check.check_ssl and parsed.scheme == "https" and parsed.hostname:
        port = parsed.port or 443
        ok_tls, detail_tls, days_left = await asyncio.to_thread(
            _fetch_ssl_days_remaining,
            parsed.hostname,
            port,
            min(check.timeout, 8.0),
        )
        ssl_ok = ok_tls and (days_left is not None and days_left >= ssl_warn_days)
        if ok_tls and days_left is not None and days_left < ssl_warn_days:
            detail_tls = f"certificate expiring soon: {days_left}d left (threshold {ssl_warn_days}d)"
        results.append(
            ProbeResult(
                key=f"ssl:{check.name}",
                kind="ssl",
                name=f"SSL {check.name}",
                ok=ssl_ok,
                detail=detail_tls,
            )
        )

    return results


def parse_systemd_show(stdout: str) -> tuple[bool, str]:
    """Parse `systemctl show -p ActiveState -p SubState` output."""
    props: dict[str, str] = {}
    for line in stdout.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            props[k.strip()] = v.strip()
    active = props.get("ActiveState", "unknown")
    sub = props.get("SubState", "")
    is_ok = active == "active"
    detail = f"{active} ({sub})" if sub else active
    return is_ok, detail


async def probe_systemd_service(service_name: str, timeout: float = 5.0) -> Optional[ProbeResult]:
    """Check Linux systemd unit status. Returns None on non-Linux hosts without systemctl."""
    if platform.system() != "Linux" or not shutil.which("systemctl"):
        return None

    key = f"systemd:{service_name}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "systemctl",
            "show",
            service_name,
            "-p",
            "ActiveState",
            "-p",
            "SubState",
            "--no-pager",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        stdout = stdout_b.decode("utf-8", errors="replace").strip()
        stderr = stderr_b.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0 and not stdout:
            return ProbeResult(
                key=key,
                kind="systemd",
                name=service_name,
                ok=False,
                detail=stderr or f"systemctl exited with code {proc.returncode}",
            )
        ok, detail = parse_systemd_show(stdout)
        return ProbeResult(key=key, kind="systemd", name=service_name, ok=ok, detail=detail)
    except asyncio.TimeoutError:
        return ProbeResult(
            key=key,
            kind="systemd",
            name=service_name,
            ok=False,
            detail=f"systemctl timed out after {timeout:.0f}s",
        )
    except OSError as exc:
        return ProbeResult(
            key=key,
            kind="systemd",
            name=service_name,
            ok=False,
            detail=f"failed to run systemctl: {exc}",
        )
