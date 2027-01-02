"""CLI entrypoint for Server Health & Uptime Monitor Bot."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys

from monitor.collectors import format_duration
from monitor.config import load_config
from monitor.engine import MonitorEngine
from monitor.notifier import TelegramClient, esc
from monitor.state import MonitorStore
from monitor.bot import CommandBot


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Server Health & Uptime Monitor with Telegram alerts and interactive commands."
    )
    parser.add_argument(
        "-c",
        "--config",
        default="config.yaml",
        help="Path to YAML configuration file (default: config.yaml)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single health check cycle, print summary to stdout, and exit.",
    )
    parser.add_argument(
        "--send-alerts",
        action="store_true",
        help="When used with --once, also send Telegram alerts if any check breaches.",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate configuration file and exit (0 = valid, 1 = invalid).",
    )
    return parser


def _print_console_report(report) -> None:
    s = report.snapshot
    print(f"=== Server Health Report: {s.hostname} ({s.os_label}) ===")
    print(f"Uptime : {format_duration(s.uptime_seconds)}")
    print(f"CPU    : {s.cpu_percent:.1f}% ({s.cpu_cores} cores)")
    if s.load_avg is not None:
        print(f"Load   : {s.load_avg[0]:.2f}, {s.load_avg[1]:.2f}, {s.load_avg[2]:.2f}")
    print(f"RAM    : {s.ram_percent:.1f}% ({s.ram_used_gb:.1f}/{s.ram_total_gb:.1f} GB)")
    if s.swap_total_gb > 0:
        print(f"Swap   : {s.swap_percent:.1f}% ({s.swap_used_gb:.1f}/{s.swap_total_gb:.1f} GB)")
    for d in s.disks:
        print(f"Disk   : {d.mountpoint} -> {d.percent:.1f}% ({d.free_gb:.1f} GB free)")
    if report.probes:
        print("\nProbes:")
        for p in report.probes:
            tag = "OK  " if p.ok else "FAIL"
            print(f"  [{tag}] [{p.kind.upper():7}] {p.name}: {p.detail}")


async def _run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)

    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )

    if args.check_config:
        errors = cfg.validate()
        if errors:
            print("Configuration errors:")
            for err in errors:
                print(f"  - {err}")
            return 1
        print(f"Configuration OK (server={cfg.server_name}, interval={cfg.check_interval_seconds}s)")
        return 0

    store = MonitorStore(cfg.db_path, cfg.alerts)
    store.connect()

    notifier = (
        TelegramClient(cfg.telegram.bot_token, cfg.telegram.chat_id)
        if cfg.telegram.enabled and cfg.telegram.bot_token
        else None
    )
    engine = MonitorEngine(cfg, store, notifier)

    try:
        if args.once:
            report = await engine.run_once(send_alerts=args.send_alerts)
            _print_console_report(report)
            all_ok = all(p.ok for p in report.probes)
            return 0 if all_ok else 2

        if cfg.telegram.enabled:
            errors = cfg.validate()
            if errors:
                for err in errors:
                    logging.error("Config error: %s", err)
                return 1

        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                # Windows event loop does not support add_signal_handler
                pass

        if notifier and cfg.telegram.enabled:
            await notifier.send_message(
                f"🚀 <b>Monitor started on {esc(cfg.server_name)}</b> "
                f"(interval: {cfg.check_interval_seconds:g}s)"
            )

        tasks = [asyncio.create_task(engine.run_forever(stop_event), name="monitor-loop")]
        if notifier and cfg.telegram.enabled and cfg.telegram.polling:
            bot = CommandBot(cfg, engine, store, notifier)
            tasks.append(asyncio.create_task(bot.run_forever(stop_event), name="telegram-bot"))

        try:
            await stop_event.wait()
        except asyncio.CancelledError:
            pass
        finally:
            stop_event.set()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        return 0
    finally:
        await engine.close()
        if notifier:
            await notifier.close()
        store.close()


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        code = asyncio.run(_run(args))
    except KeyboardInterrupt:
        print("\nMonitor stopped.")
        code = 0
    raise SystemExit(code)


if __name__ == "__main__":
    main()
