from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any


@dataclass
class FlightConfig:
    flight_number: str
    date: str = ""  # YYYY-MM-DD (optional; defaults to live/nearest flight)
    label: str = ""
    callsign: str = ""  # Optional ICAO callsign (e.g. PIA786) for ADS-B fallback

    @property
    def normalized_flight_number(self) -> str:
        return self.flight_number.strip().upper().replace(" ", "")

    @property
    def normalized_callsign(self) -> str:
        return self.callsign.strip().upper().replace(" ", "")

    @property
    def key(self) -> str:
        date_part = self.date.strip() or "auto"
        return f"{self.normalized_flight_number}@{date_part}"

    @property
    def display_label(self) -> str:
        return self.label.strip() or self.normalized_flight_number


@dataclass
class TrackerConfig:
    poll_interval_seconds: int = 120
    inflight_checkin_minutes: int = 30
    delay_threshold_minutes: int = 10
    approaching_minutes: int = 30
    send_map_images: bool = True
    flights: list[FlightConfig] = field(default_factory=list)


@dataclass
class FlightSnapshot:
    key: str
    label: str
    flight_number: str
    callsign: str | None = None
    icao_hex: str | None = None
    fr24_id: str | None = None
    data_source: str = "fr24"
    aircraft_model: str | None = None
    registration: str | None = None

    origin_iata: str | None = None
    origin_name: str | None = None
    origin_city: str | None = None
    origin_tz_offset: int = 0
    origin_tz_abbr: str = "UTC"
    origin_lat: float | None = None
    origin_lon: float | None = None
    origin_terminal: str | None = None
    origin_gate: str | None = None

    dest_iata: str | None = None
    dest_name: str | None = None
    dest_city: str | None = None
    dest_tz_offset: int = 0
    dest_tz_abbr: str = "UTC"
    dest_lat: float | None = None
    dest_lon: float | None = None
    dest_terminal: str | None = None
    dest_gate: str | None = None
    dest_baggage: str | None = None

    phase: str = "unknown"  # scheduled | delayed | airborne | landed | canceled | diverted | unknown
    status_text: str = ""
    is_live: bool = False

    scheduled_dep: int | None = None
    estimated_dep: int | None = None
    actual_dep: int | None = None

    scheduled_arr: int | None = None
    estimated_arr: int | None = None
    actual_arr: int | None = None

    lat: float | None = None
    lon: float | None = None
    altitude_ft: int | None = None
    speed_kt: int | None = None
    heading: int | None = None
    progress_pct: int | None = None
    remaining_km: int | None = None
    country: str | None = None
    country_code: str | None = None
    trail: list[list[float]] = field(default_factory=list)

    fetched_at: int = 0

    @property
    def route(self) -> str:
        orig = self.origin_iata or "???"
        dest = self.dest_iata or "???"
        return f"{orig} → {dest}"

    @property
    def tracking_url(self) -> str:
        if self.fr24_id:
            return f"https://www.flightradar24.com/{self.flight_number}/{self.fr24_id}"
        return f"https://www.flightradar24.com/data/flights/{self.flight_number.lower()}"

    @property
    def best_dep_ts(self) -> int | None:
        return self.actual_dep or self.estimated_dep or self.scheduled_dep

    @property
    def best_arr_ts(self) -> int | None:
        return self.actual_arr or self.estimated_arr or self.scheduled_arr

    @property
    def dep_delay_minutes(self) -> int | None:
        if self.scheduled_dep and self.best_dep_ts:
            return round((self.best_dep_ts - self.scheduled_dep) / 60)
        return None

    @property
    def arr_delay_minutes(self) -> int | None:
        if self.scheduled_arr and self.best_arr_ts:
            return round((self.best_arr_ts - self.scheduled_arr) / 60)
        return None

    def remaining_minutes(self, now_ts: int | None = None) -> int | None:
        if self.phase != "airborne" or not self.best_arr_ts:
            return None
        now = now_ts if now_ts is not None else int(datetime.now(timezone.utc).timestamp())
        return max(0, round((self.best_arr_ts - now) / 60))

    @staticmethod
    def format_ts(ts: int | None, offset_sec: int = 0, abbr: str = "UTC") -> str:
        if not ts:
            return "—"
        tz = timezone(timedelta(seconds=offset_sec))
        dt = datetime.fromtimestamp(ts, tz)
        return f"{dt.strftime('%d %b, %H:%M')} {abbr}"

    @staticmethod
    def format_duration(minutes: int | None) -> str:
        if minutes is None:
            return "—"
        h, m = divmod(max(0, minutes), 60)
        if h and m:
            return f"{h}h {m}m"
        if h:
            return f"{h}h"
        return f"{m}m"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FlightSnapshot:
        valid = {f for f in cls.__dataclass_fields__}
        filtered = {k: v for k, v in data.items() if k in valid}
        return cls(**filtered)
