from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .models import FlightSnapshot, TrackerConfig
from .state import FlightRecord

POST_LANDING_GRACE_SECONDS = 2 * 3600  # Keep checking 2h after landing for gate/baggage info


@dataclass
class Alert:
    kind: str  # started | status | gate | delay | approaching | checkin | landed
    title: str
    message_html: str


def _esc(val: str | None) -> str:
    return html.escape(val or "")


def _country_flag(code: str | None) -> str:
    if code and len(code) == 2 and code.isalpha():
        return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in code.upper())
    return "🌍"


def _is_travel_day(snap: FlightSnapshot, now_ts: int) -> bool:
    dep_ts = snap.best_dep_ts
    if not dep_ts:
        return False
    tz = timezone(timedelta(seconds=snap.origin_tz_offset))
    return datetime.fromtimestamp(now_ts, tz).date() >= datetime.fromtimestamp(dep_ts, tz).date()


def _progress_bar(pct: int | None) -> str:
    if pct is None:
        return ""
    filled = round(max(0, min(100, pct)) / 10)
    return "▓" * filled + "░" * (10 - filled) + f" {pct}%"


def _format_gate_info(terminal: str | None, gate: str | None, baggage: str | None = None) -> str:
    parts: list[str] = []
    if terminal:
        parts.append(f"T{terminal}")
    if gate:
        parts.append(f"Gate {gate}")
    if baggage:
        parts.append(f"Bag {baggage}")
    return " · ".join(parts)


def _format_delay_badge(delay_min: int | None) -> str:
    if delay_min is None:
        return ""
    if delay_min >= 5:
        return f" (+{delay_min}m late)"
    if delay_min <= -5:
        return f" ({abs(delay_min)}m early)"
    return " (on time)"


def format_snapshot_card(
    snap: FlightSnapshot,
    header: str,
    highlights: list[str] | None = None,
    now_ts: int | None = None,
) -> str:
    lines: list[str] = [
        f"<b>{_esc(header)}</b>",
        f"<b>{_esc(snap.label)}</b> · <code>{_esc(snap.flight_number)}</code> ({_esc(snap.route)})",
    ]

    if highlights:
        lines.append("")
        for item in highlights:
            lines.append(f"• {_esc(item)}")

    lines.append("")

    # Departure line
    dep_label = "Departed" if snap.actual_dep else ("Est. Dep" if snap.estimated_dep else "Sched. Dep")
    dep_time = snap.format_ts(snap.best_dep_ts, snap.origin_tz_offset, snap.origin_tz_abbr)
    orig_gate = _format_gate_info(snap.origin_terminal, snap.origin_gate)
    dep_extra = f" · {orig_gate}" if orig_gate else ""
    lines.append(
        f"🛫 <b>{dep_label}:</b> {_esc(dep_time)}{_esc(_format_delay_badge(snap.dep_delay_minutes))}{_esc(dep_extra)}"
    )

    # Arrival line
    arr_label = "Landed" if snap.actual_arr else ("ETA" if snap.estimated_arr else "Sched. Arr")
    arr_time = snap.format_ts(snap.best_arr_ts, snap.dest_tz_offset, snap.dest_tz_abbr)
    dest_gate = _format_gate_info(snap.dest_terminal, snap.dest_gate, snap.dest_baggage)
    arr_extra = f" · {dest_gate}" if dest_gate else ""
    lines.append(
        f"🛬 <b>{arr_label}:</b> {_esc(arr_time)}{_esc(_format_delay_badge(snap.arr_delay_minutes))}{_esc(arr_extra)}"
    )

    # In-flight telemetry
    if snap.phase == "airborne":
        rem_min = snap.remaining_minutes(now_ts)
        telemetry_parts: list[str] = []
        if snap.progress_pct is not None:
            telemetry_parts.append(_progress_bar(snap.progress_pct))
        if rem_min is not None:
            telemetry_parts.append(f"~{snap.format_duration(rem_min)} left")
        if snap.remaining_km is not None:
            telemetry_parts.append(f"{snap.remaining_km:,} km")
        if telemetry_parts:
            lines.append(f"📍 {' · '.join(telemetry_parts)}")

        alt_spd: list[str] = []
        if snap.altitude_ft is not None:
            alt_spd.append(f"{snap.altitude_ft:,} ft")
        if snap.speed_kt is not None:
            alt_spd.append(f"{snap.speed_kt} kt")
        if snap.aircraft_model:
            alt_spd.append(snap.aircraft_model)
        if snap.data_source == "adsb.lol":
            alt_spd.append("(ADS-B fallback)")
        if alt_spd:
            lines.append(f"✈️ {_esc(' · '.join(alt_spd))}")
        if snap.country:
            flag = _country_flag(snap.country_code)
            lines.append(f"{flag} <b>Flying over:</b> {_esc(snap.country)}")
    elif snap.status_text:
        lines.append(f"ℹ️ <b>Status:</b> {_esc(snap.status_text)}")

    lines.append(f'🔗 <a href="{_esc(snap.tracking_url)}">Track live on Flightradar24</a>')
    return "\n".join(lines)


def evaluate_update(
    prev_record: FlightRecord | None,
    curr: FlightSnapshot,
    config: TrackerConfig,
    now_ts: int,
) -> tuple[list[Alert], FlightRecord]:
    """Compare previous state against current snapshot and return alerts + updated record."""
    alerts: list[Alert] = []

    # First time seeing this flight
    if prev_record is None:
        header_map = {
            "airborne": "✈️ Tracking Started — Currently In Air",
            "landed": "🛬 Tracking Started — Already Landed",
            "delayed": "⏰ Tracking Started — Flight Delayed",
            "canceled": "🚫 Tracking Started — Flight Canceled",
            "diverted": "⚠️ Tracking Started — Flight Diverted",
        }
        header = header_map.get(curr.phase, "🛫 Tracking Started")
        alerts.append(
            Alert(
                kind="started",
                title=header,
                message_html=format_snapshot_card(curr, header, now_ts=now_ts),
            )
        )
        landed_at = (curr.actual_arr or now_ts) if curr.phase == "landed" else None
        completed = bool(landed_at and (now_ts - landed_at) >= POST_LANDING_GRACE_SECONDS)
        is_active_checkin = curr.phase == "airborne" or (
            curr.phase in ("scheduled", "delayed") and _is_travel_day(curr, now_ts)
        )
        record = FlightRecord(
            snapshot=curr,
            last_checkin_at=now_ts if is_active_checkin else 0,
            approaching_sent=(
                curr.phase == "airborne"
                and (curr.remaining_minutes(now_ts) or 9999) <= config.approaching_minutes
            ),
            landed_at=landed_at,
            completed=completed,
            last_country=curr.country,
        )
        return alerts, record

    prev = prev_record.snapshot
    record = FlightRecord(
        snapshot=curr,
        last_checkin_at=prev_record.last_checkin_at,
        approaching_sent=prev_record.approaching_sent,
        landed_at=prev_record.landed_at,
        completed=prev_record.completed,
        last_country=prev_record.last_country,
    )

    highlights: list[str] = []
    primary_kind: str | None = None
    header: str | None = None

    # 1. Phase transition
    if curr.phase != prev.phase:
        if curr.phase == "airborne":
            primary_kind = "status"
            header = "🛫 Flight Departed!"
            highlights.append("Aircraft is now airborne.")
            record.last_checkin_at = now_ts
        elif curr.phase == "landed":
            primary_kind = "landed"
            header = "🛬 Flight Landed Safely!"
            highlights.append("Touchdown confirmed.")
            record.landed_at = curr.actual_arr or now_ts
        elif curr.phase == "canceled":
            primary_kind = "status"
            header = "🚫 Flight Canceled"
            highlights.append(f"Status changed from {prev.phase} to canceled.")
        elif curr.phase == "diverted":
            primary_kind = "status"
            header = "⚠️ Flight Diverted"
            highlights.append(f"Status changed from {prev.phase} to diverted.")
        elif curr.phase == "delayed":
            primary_kind = "delay"
            header = "⏰ Flight Delayed"
            if curr.dep_delay_minutes and curr.dep_delay_minutes > 0:
                highlights.append(f"Departure delayed by ~{curr.dep_delay_minutes} min.")
            elif curr.arr_delay_minutes and curr.arr_delay_minutes > 0:
                highlights.append(f"Arrival delayed by ~{curr.arr_delay_minutes} min.")
            else:
                highlights.append("Flight status changed to delayed.")

    # 1b. Route / airport change (e.g. origin or destination airport switched)
    if prev.origin_iata and curr.origin_iata and prev.origin_iata != curr.origin_iata:
        highlights.append(f"Departure airport changed: {prev.origin_iata} → {curr.origin_iata}")
        if primary_kind is None:
            primary_kind = "status"
            header = "⚠️ Route / Airport Changed"
    if prev.dest_iata and curr.dest_iata and prev.dest_iata != curr.dest_iata:
        highlights.append(f"Destination airport changed: {prev.dest_iata} → {curr.dest_iata}")
        if primary_kind is None:
            primary_kind = "status"
            header = "⚠️ Route / Airport Changed"

    # 2. Gate / Terminal / Baggage changes
    gate_changes = _detect_facility_changes(prev, curr)
    if gate_changes:
        highlights.extend(gate_changes)
        if primary_kind is None:
            primary_kind = "gate"
            header = "🚪 Gate / Terminal Update"

    # 3. Significant departure or arrival time shift (>= delay_threshold_minutes)
    threshold_sec = config.delay_threshold_minutes * 60
    if prev.best_dep_ts and curr.best_dep_ts and curr.phase in ("scheduled", "delayed"):
        diff_sec = curr.best_dep_ts - prev.best_dep_ts
        if abs(diff_sec) >= threshold_sec:
            diff_min = round(diff_sec / 60)
            direction = "pushed back" if diff_min > 0 else "moved earlier"
            highlights.append(f"Departure {direction} by {abs(diff_min)} min.")
            if primary_kind is None:
                primary_kind = "delay"
                header = "⏰ Departure Time Changed"

    if prev.best_arr_ts and curr.best_arr_ts and curr.phase in ("scheduled", "delayed", "airborne"):
        diff_sec = curr.best_arr_ts - prev.best_arr_ts
        if abs(diff_sec) >= threshold_sec:
            diff_min = round(diff_sec / 60)
            direction = "delayed" if diff_min > 0 else "earlier"
            highlights.append(f"ETA shifted {abs(diff_min)} min {direction}.")
            if primary_kind is None:
                primary_kind = "delay"
                header = "⏰ ETA Updated"

    # 4. Approaching destination alert (fires once)
    rem_min = curr.remaining_minutes(now_ts)
    if (
        curr.phase == "airborne"
        and not record.approaching_sent
        and rem_min is not None
        and 0 < rem_min <= config.approaching_minutes
    ):
        record.approaching_sent = True
        highlights.append(f"Landing in ~{rem_min} minutes!")
        if primary_kind is None:
            primary_kind = "approaching"
            header = "🛬 Approaching Destination!"

    # 5. Country border-crossing alert
    if curr.phase == "airborne" and curr.country and curr.country != record.last_country:
        flag = _country_flag(curr.country_code)
        if record.last_country:
            highlights.append(f"Crossed from {record.last_country} into {curr.country} {flag}")
        else:
            highlights.append(f"Now flying over {curr.country} {flag}")
        record.last_country = curr.country
        if primary_kind is None:
            primary_kind = "country"
            header = f"{flag} Entered {curr.country}"

    # Emit consolidated event alert if anything significant changed
    is_active_checkin = curr.phase == "airborne" or (
        curr.phase in ("scheduled", "delayed") and _is_travel_day(curr, now_ts)
    )
    if primary_kind and header:
        alerts.append(
            Alert(
                kind=primary_kind,
                title=header,
                message_html=format_snapshot_card(curr, header, highlights=highlights, now_ts=now_ts),
            )
        )
        if is_active_checkin:
            record.last_checkin_at = now_ts
    # 5. Periodic check-in (in-flight or on travel day before departure; skipped if another alert fired)
    elif is_active_checkin and config.inflight_checkin_minutes > 0:
        elapsed = now_ts - record.last_checkin_at
        if elapsed >= config.inflight_checkin_minutes * 60:
            record.last_checkin_at = now_ts
            checkin_header = "✈️ In-Flight Update" if curr.phase == "airborne" else "🛫 Pre-Flight Update"
            alerts.append(
                Alert(
                    kind="checkin",
                    title=checkin_header,
                    message_html=format_snapshot_card(curr, checkin_header, now_ts=now_ts),
                )
            )

    # Mark completed after post-landing grace period
    if curr.phase == "landed":
        if record.landed_at is None:
            record.landed_at = curr.actual_arr or now_ts
        if (now_ts - record.landed_at) >= POST_LANDING_GRACE_SECONDS:
            record.completed = True

    return alerts, record


def _detect_facility_changes(prev: FlightSnapshot, curr: FlightSnapshot) -> list[str]:
    changes: list[str] = []
    checks = [
        ("Departure terminal", prev.origin_terminal, curr.origin_terminal),
        ("Departure gate", prev.origin_gate, curr.origin_gate),
        ("Arrival terminal", prev.dest_terminal, curr.dest_terminal),
        ("Arrival gate", prev.dest_gate, curr.dest_gate),
        ("Baggage carousel", prev.dest_baggage, curr.dest_baggage),
    ]
    for label, old_val, new_val in checks:
        if new_val and new_val != old_val:
            if old_val:
                changes.append(f"{label} changed: {old_val} → {new_val}")
            else:
                changes.append(f"{label} assigned: {new_val}")
    return changes
