# server-health-monitor

[![CI](https://github.com/kuntaivan07-tech/server-health-monitor/actions/workflows/ci.yml/badge.svg)](https://github.com/kuntaivan07-tech/server-health-monitor/actions/workflows/ci.yml)

Small Python monitoring daemon for Linux/Windows VPS hosts that sends Telegram alerts when resources spike or a service/port goes down.

I made this as a lightweight alternative when you don't want to spin up a full monitoring stack on a small server.

## What it checks

- Host metrics via `psutil`: CPU, load average, RAM, Swap, disk partitions, top processes (`/top`).
- Linux `systemd` units (`systemctl show`), TCP ports (with latency), HTTP/HTTPS endpoints (status code + optional text match), and HTTPS SSL certificate expiry.
- Stores check history and incident state in SQLite (WAL mode):
  - waits for `consecutive_failures` breaches before alerting (avoids flapping alerts),
  - respects a cooldown before repeating alerts,
  - sends a `RESOLVED` message with downtime when the check recovers,
  - supports `/mute <minutes>` for maintenance windows.

## Setup

```bash
git clone https://github.com/kuntaivan07-tech/server-health-monitor.git
cd server-health-monitor

python3 -m venv .venv
source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env
cp config.example.yaml config.yaml
```

Fill in `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env`, then adjust thresholds and checks in `config.yaml`.

```bash
# Validate config
python main.py --config config.yaml --check-config

# Run one check in terminal
python main.py --config config.yaml --once

# Run continuously + Telegram bot commands
python main.py --config config.yaml
```

## Telegram commands

`/status`, `/top`, `/services`, `/uptime [hours]`, `/incidents`, `/check`, `/mute <minutes>`, `/unmute`, `/help`.

## Running as a systemd service (Linux) or Docker

```bash
# systemd helper
sudo bash deploy/install-systemd.sh

# or Docker Compose
docker compose up -d --build
```

## Tests

```bash
python -m unittest discover -s tests -v
```
