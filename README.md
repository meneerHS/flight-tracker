# Flight Tracker

A lightweight local Python flight tracker using zero-signup public Flightradar24 data (with automatic **adsb.lol** ADS-B fallback) that sends **smart event alerts**, **country border-crossing alerts**, **live route map images**, and **periodic in-flight ETA check-ins** straight to your Telegram.

---

## 2-Minute Setup

### 1. Create your Telegram Bot
1. Open Telegram and message **[@BotFather](https://t.me/BotFather)**.
2. Send `/newbot`, choose a name & username, and copy the **bot token**.
3. Open a chat with your new bot and send `hi`.

### 2. Configure `.env`
Copy `.env.example` to `.env` and paste your token:

```bash
cp .env.example .env
# Edit .env and set TELEGRAM_BOT_TOKEN=...
```

Then auto-detect your `TELEGRAM_CHAT_ID`:

```bash
uv run flight-tracker --get-chat-id
```

Paste the printed `TELEGRAM_CHAT_ID=...` line into `.env`.

### 3. Configure your flights (`flights.yaml`)
```yaml
poll_interval_seconds: 120
inflight_checkin_minutes: 30
delay_threshold_minutes: 10
approaching_minutes: 30
send_map_images: true

flights:
  - label: "London to New York"
    flight_number: "BA117"
    callsign: "BAW117"   # Optional ICAO callsign for adsb.lol fallback
    date: "2026-12-01"
```

---

## Telegram Bot Commands
Message your bot anytime:
- `/status` (or `update`, `eta`, `where`) — get a live flight update right now
- `/map` — send a live route map + current status
- `/help` — show available commands

---

## Running & Auto-Start (`systemd`)

Preview in your terminal (with optional map PNG export):
```bash
uv run flight-tracker --dry-run --once --save-map /tmp/map.png
```

Send a one-shot status update to Telegram:
```bash
uv run flight-tracker --once
```

Install & start as a persistent `systemd --user` background service (survives closing this app or rebooting):
```bash
./scripts/install-service.sh
```

Manage the service:
```bash
systemctl --user status flight-tracker.service
journalctl --user -u flight-tracker -f
systemctl --user restart flight-tracker.service
systemctl --user stop flight-tracker.service
```
