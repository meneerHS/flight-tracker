from __future__ import annotations

import argparse
import logging
import os
import re
import signal
import sys
import time
from pathlib import Path

import yaml

from .diff import evaluate_update, format_snapshot_card
from .map_render import render_flight_map
from .models import FlightConfig, FlightSnapshot, TrackerConfig
from .provider import FR24Provider
from .state import StateStore
from .telegram import TelegramNotifier, discover_chat_ids

logger = logging.getLogger("flight_tracker")

_TAG_RE = re.compile(r"<[^>]+>")


def load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def load_config(config_path: Path) -> TrackerConfig:
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    flights = [
        FlightConfig(
            flight_number=str(item["flight_number"]),
            date=str(item.get("date") or ""),
            label=str(item.get("label") or ""),
            callsign=str(item.get("callsign") or ""),
        )
        for item in (raw.get("flights") or [])
    ]
    for f in flights:
        if not f.date.strip():
            logger.warning(
                "Flight %s has no 'date' set; using 'auto' (nearest/live flight). "
                "Set date: 'YYYY-MM-DD' in flights.yaml to target a specific day.",
                f.normalized_flight_number,
            )
    return TrackerConfig(
        poll_interval_seconds=max(30, int(raw.get("poll_interval_seconds", 120))),
        inflight_checkin_minutes=int(raw.get("inflight_checkin_minutes", 30)),
        delay_threshold_minutes=max(1, int(raw.get("delay_threshold_minutes", 10))),
        approaching_minutes=max(5, int(raw.get("approaching_minutes", 30))),
        send_map_images=bool(raw.get("send_map_images", True)),
        flights=flights,
    )


def _strip_html(text: str) -> str:
    return _TAG_RE.sub("", text)


def _handle_get_chat_id() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("Error: TELEGRAM_BOT_TOKEN is not set. Add it to .env first.", file=sys.stderr)
        return 1
    chats = discover_chat_ids(token)
    if not chats:
        print(
            "No messages found yet. Open your bot in Telegram, send 'hi', and run this command again."
        )
        return 1
    print("Found Telegram chat(s):")
    for c in chats:
        user_part = f" (@{c['username']})" if c["username"] else ""
        print(f"  TELEGRAM_CHAT_ID={c['chat_id']}   # {c['name']}{user_part} ({c['type']})")
    return 0


def _maybe_render_map(
    snap: FlightSnapshot,
    save_path: Path | None = None,
) -> bytes | None:
    try:
        photo_bytes = render_flight_map(snap)
    except Exception as exc:
        logger.warning("Map render failed for %s: %s", snap.key, exc)
        return None
    if photo_bytes and save_path is not None:
        save_path.parent.mkdir(parents=True, exist_ok=True)
        save_path.write_bytes(photo_bytes)
        logger.info("Saved live map image to %s (%d bytes)", save_path, len(photo_bytes))
    return photo_bytes


def run_cycle(
    config: TrackerConfig,
    provider: FR24Provider,
    store: StateStore,
    notifier: TelegramNotifier | None,
    *,
    dry_run: bool = False,
    force_summary: bool = False,
    save_map_path: Path | None = None,
) -> bool:
    """Run one polling cycle across all configured flights. Returns True if any active flights remain."""
    now_ts = int(time.time())
    any_active = False

    for fcfg in config.flights:
        prev = store.get(fcfg.key)
        if prev and prev.completed and not force_summary:
            logger.info("[%s] Completed (>2h post-landing); skipping.", fcfg.key)
            continue

        any_active = True
        prev_snap = prev.snapshot if prev else None
        snap = provider.fetch_snapshot(fcfg, prev_snapshot=prev_snap)
        if snap is None:
            logger.warning(
                "[%s] Flight not found yet on Flightradar24 or adsb.lol (will retry on next poll).",
                fcfg.key,
            )
            continue

        logger.info(
            "[%s] %s | phase=%s | status=%r | eta=%s | progress=%s%% | src=%s",
            fcfg.key,
            snap.route,
            snap.phase,
            snap.status_text,
            snap.format_ts(snap.best_arr_ts, snap.dest_tz_offset, snap.dest_tz_abbr),
            snap.progress_pct if snap.progress_pct is not None else "?",
            snap.data_source,
        )

        if force_summary:
            msg = format_snapshot_card(snap, "✈️ Flight Status Snapshot", now_ts=now_ts)
            photo_bytes = None
            if save_map_path is not None or (config.send_map_images and snap.phase == "airborne"):
                photo_bytes = _maybe_render_map(snap, save_path=save_map_path)
            _deliver(msg, notifier, dry_run=dry_run, photo_bytes=photo_bytes)
            continue

        alerts, updated_record = evaluate_update(prev, snap, config, now_ts)
        cached_map: bytes | None = None
        map_rendered = False
        all_sent = True
        for alert in alerts:
            photo_bytes = None
            if (
                config.send_map_images
                and snap.phase == "airborne"
                and alert.kind in ("started", "checkin", "country", "approaching")
            ):
                if not map_rendered:
                    cached_map = _maybe_render_map(snap)
                    map_rendered = True
                photo_bytes = cached_map
            ok = _deliver(alert.message_html, notifier, dry_run=dry_run, photo_bytes=photo_bytes)
            if not ok:
                all_sent = False

        # Only persist new state if alerts succeeded (or dry-run) so failed sends retry next cycle
        if all_sent and not dry_run:
            store.set(fcfg.key, updated_record)
            store.save()

    return any_active


def _deliver(
    message_html: str,
    notifier: TelegramNotifier | None,
    *,
    dry_run: bool,
    photo_bytes: bytes | None = None,
) -> bool:
    if dry_run or notifier is None:
        print("\n" + "=" * 54)
        if photo_bytes:
            print(f"[Map image attached: {len(photo_bytes):,} bytes]")
        print(_strip_html(message_html))
        print("=" * 54 + "\n")
        return True
    if photo_bytes:
        ok = notifier.send_photo(photo_bytes, message_html)
        if ok:
            logger.info("Sent Telegram photo alert.")
            return True
        logger.warning("sendPhoto failed; falling back to text alert.")
    ok = notifier.send_html(message_html)
    if ok:
        logger.info("Sent Telegram alert.")
    return ok


def _handle_user_message(
    text: str,
    config_path: Path,
    provider: FR24Provider,
    store: StateStore,
    notifier: TelegramNotifier,
) -> None:
    raw_cmd = text.strip().lower().split()[0] if text.strip() else ""
    cmd = raw_cmd.split("@", 1)[0]
    if cmd in ("/help", "help"):
        notifier.send_html(
            "<b>✈️ Flight Tracker Commands</b>\n"
            "• /status — get a live flight update right now\n"
            "• /map — send a live route map + current status\n"
            "• /help — show this help message"
        )
        return

    if cmd not in ("/status", "/update", "/map", "/start"):
        return

    want_map_explicit = cmd == "/map"
    logger.info("Manual update requested via Telegram (%r).", text)
    config = load_config(config_path)
    if not config.flights:
        notifier.send_html("ℹ️ No flights are configured in <code>flights.yaml</code>.")
        return

    now_ts = int(time.time())
    for fcfg in config.flights:
        prev = store.get(fcfg.key)
        prev_snap = prev.snapshot if prev else None
        snap = provider.fetch_snapshot(fcfg, prev_snapshot=prev_snap)
        if snap is None:
            notifier.send_html(
                f"⏳ <b>{fcfg.display_label}</b> (<code>{fcfg.normalized_flight_number}</code>): "
                "not found on Flightradar24 or adsb.lol yet."
            )
            continue
        if want_map_explicit:
            photo_bytes = _maybe_render_map(snap)
            eta_str = snap.format_ts(snap.best_arr_ts, snap.dest_tz_offset, snap.dest_tz_abbr)
            pct_str = f" · {snap.progress_pct}%" if snap.progress_pct is not None else ""
            country_str = f" · Over {snap.country}" if snap.country and snap.phase == "airborne" else ""
            caption = (
                f"<b>{snap.label}</b> · <code>{snap.flight_number}</code> ({snap.route})"
                f"{pct_str} · ETA {eta_str}{country_str}"
            )
            _deliver(caption, notifier, dry_run=False, photo_bytes=photo_bytes)
            continue

        msg = format_snapshot_card(snap, "✈️ Live Flight Update", now_ts=now_ts)
        photo_bytes = None
        if config.send_map_images and snap.phase == "airborne":
            photo_bytes = _maybe_render_map(snap)
        _deliver(msg, notifier, dry_run=False, photo_bytes=photo_bytes)


def cli(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="flight-tracker",
        description="Track flights via Flightradar24 and send smart updates to Telegram.",
    )
    parser.add_argument("--config", type=Path, default=Path("flights.yaml"), help="Path to flights.yaml")
    parser.add_argument("--state", type=Path, default=Path("state.json"), help="Path to state.json")
    parser.add_argument("--env", type=Path, default=Path(".env"), help="Path to .env file")
    parser.add_argument("--once", action="store_true", help="Fetch current status once and exit")
    parser.add_argument(
        "--save-map",
        type=Path,
        default=None,
        help="Optional PNG path to save the rendered route map when running with --once",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print alerts to terminal instead of sending to Telegram (does not modify state.json)",
    )
    parser.add_argument(
        "--get-chat-id",
        action="store_true",
        help="Auto-detect your TELEGRAM_CHAT_ID after messaging your bot",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    load_dotenv(args.env)

    if args.get_chat_id:
        sys.exit(_handle_get_chat_id())

    notifier: TelegramNotifier | None = None
    if not args.dry_run:
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if not token or not chat_id:
            print(
                "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID in .env.\n"
                "Tip: Run with --dry-run to preview alerts in the terminal, or see README.md for 2-min Telegram setup.",
                file=sys.stderr,
            )
            sys.exit(1)
        notifier = TelegramNotifier(token, chat_id)

    stop_requested = False

    def _handle_signal(signum: int, _frame: object) -> None:
        nonlocal stop_requested
        logger.info("Received signal %s; shutting down cleanly...", signum)
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    store = StateStore(args.state)
    with FR24Provider() as provider:
        try:
            if args.once:
                config = load_config(args.config)
                run_cycle(
                    config,
                    provider,
                    store,
                    notifier,
                    dry_run=args.dry_run,
                    force_summary=True,
                    save_map_path=args.save_map,
                )
                return

            tg_offset = notifier.flush_updates() if notifier else None
            logger.info("Flight tracker started! Press Ctrl+C to stop.")
            while not stop_requested:
                try:
                    config = load_config(args.config)
                    if not config.flights:
                        logger.warning("No flights configured in %s.", args.config)
                    else:
                        any_active = run_cycle(config, provider, store, notifier, dry_run=args.dry_run)
                        if not any_active:
                            logger.info("All configured flights are completed. Exiting.")
                            break
                    sleep_sec = config.poll_interval_seconds
                except Exception as exc:
                    logger.error("Error during polling cycle: %s", exc)
                    sleep_sec = 60

                # Wait until next scheduled poll while listening for manual Telegram requests
                deadline = time.monotonic() + sleep_sec
                while not stop_requested and time.monotonic() < deadline:
                    if notifier:
                        remaining = max(1, min(5, int(deadline - time.monotonic())))
                        messages, tg_offset = notifier.poll_messages(
                            offset=tg_offset, long_poll_seconds=remaining
                        )
                        for msg_text in messages:
                            try:
                                _handle_user_message(
                                    msg_text, args.config, provider, store, notifier
                                )
                            except Exception as exc:
                                logger.error("Error handling Telegram command: %s", exc)
                    else:
                        time.sleep(1)
        finally:
            if notifier:
                notifier.close()


if __name__ == "__main__":
    cli()
