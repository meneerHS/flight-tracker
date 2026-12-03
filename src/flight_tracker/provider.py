from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from .models import FlightConfig, FlightSnapshot

logger = logging.getLogger(__name__)

FR24_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Origin": "https://www.flightradar24.com",
    "Referer": "https://www.flightradar24.com/",
}


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _ts_matches_date(ts: int | None, target_date: str, tz_offset: int = 0) -> bool:
    if not target_date or not ts:
        return False
    utc_date = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
    local_tz = timezone(timedelta(seconds=tz_offset))
    local_date = datetime.fromtimestamp(ts, local_tz).strftime("%Y-%m-%d")
    return target_date in (utc_date, local_date)


def _classify_phase(
    status_text: str,
    generic_text: str,
    is_live: bool,
    actual_dep: int | None,
    actual_arr: int | None,
    scheduled_dep: int | None,
    estimated_dep: int | None,
) -> str:
    combined = f"{status_text} {generic_text}".lower()
    if "cancel" in combined:
        return "canceled"
    if "divert" in combined:
        return "diverted"
    if actual_arr is not None or "landed" in combined:
        return "landed"
    if is_live or (actual_dep is not None and actual_arr is None):
        return "airborne"
    if "delay" in combined:
        return "delayed"
    if estimated_dep and scheduled_dep and (estimated_dep - scheduled_dep) >= 600:
        return "delayed"
    if "sched" in combined or scheduled_dep is not None:
        return "scheduled"
    return "unknown"


class FR24Provider:
    """Zero-signup Flightradar24 public endpoint provider."""

    FEED_URL = "https://data-cloud.flightradar24.com/zones/fcgi/feed.js"
    CLICKHANDLER_URL = "https://data-live.flightradar24.com/clickhandler/"
    FLIGHT_LIST_URL = "https://api.flightradar24.com/common/v1/flight/list.json"
    GEOCODE_URL = "https://api.bigdatacloud.net/data/reverse-geocode-client"
    ADSB_CALLSIGN_URL = "https://api.adsb.lol/v2/callsign/{callsign}"
    ADSB_HEX_URL = "https://api.adsb.lol/v2/hex/{icao_hex}"

    def __init__(self, timeout: float = 15.0) -> None:
        self._client = httpx.Client(headers=FR24_HEADERS, timeout=timeout, follow_redirects=True)
        self._country_cache: dict[tuple[float, float], tuple[str | None, str | None]] = {}

    def _lookup_country(self, lat: float, lon: float) -> tuple[str | None, str | None]:
        key = (round(lat, 2), round(lon, 2))
        if key in self._country_cache:
            return self._country_cache[key]
        try:
            resp = self._client.get(
                self.GEOCODE_URL,
                params={"latitude": lat, "longitude": lon, "localityLanguage": "en"},
                timeout=5.0,
            )
            resp.raise_for_status()
            data = resp.json()
            country = _clean_str(data.get("countryName"))
            code = _clean_str(data.get("countryCode"))
            result = (country, code)
            if len(self._country_cache) > 500:
                self._country_cache.clear()
            self._country_cache[key] = result
            return result
        except Exception as exc:
            logger.debug("Reverse geocode failed for (%s, %s): %s", lat, lon, exc)
            return None, None

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> FR24Provider:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _get_json(self, url: str, params: dict[str, Any]) -> dict[str, Any] | None:
        try:
            resp = self._client.get(url, params=params)
            if resp.status_code == 429:
                logger.warning("FR24 rate limited (429) on %s", url)
                return None
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            logger.warning("FR24 request failed for %s (%s): %s", url, params, exc)
            return None

    def fetch_snapshot(
        self, cfg: FlightConfig, prev_snapshot: FlightSnapshot | None = None
    ) -> FlightSnapshot | None:
        flight_num = cfg.normalized_flight_number
        target_date = cfg.date.strip()

        # 1. Check live feed first — fastest and catches currently airborne flights immediately
        live_candidates = self._fetch_live_feed(flight_num)
        for fr24_id, feed_row in live_candidates:
            detail = self._fetch_clickhandler(fr24_id)
            if not detail:
                continue
            snap = self._snapshot_from_clickhandler(cfg, fr24_id, detail, feed_row)
            if not target_date or self._snapshot_matches_date(snap, target_date):
                return snap

        # 2. Fall back to flight schedule/history list (handles scheduled, delayed, and landed flights)
        list_items = self._fetch_flight_list(flight_num)
        matched = self._select_from_list(list_items, target_date)
        if matched:
            fr24_id = (matched.get("identification") or {}).get("id")
            if fr24_id:
                detail = self._fetch_clickhandler(fr24_id)
                if detail:
                    feed_row = dict(live_candidates).get(fr24_id)
                    return self._snapshot_from_clickhandler(cfg, fr24_id, detail, feed_row)
            return self._snapshot_from_list_item(cfg, matched)

        # 3. Fallback to adsb.lol if FR24 is rate-limited or temporarily unavailable
        return self._fetch_adsb_fallback(cfg, prev_snapshot)

    def _fetch_adsb_fallback(
        self, cfg: FlightConfig, prev_snapshot: FlightSnapshot | None
    ) -> FlightSnapshot | None:
        callsign = cfg.normalized_callsign or (
            prev_snapshot.callsign.strip().upper() if prev_snapshot and prev_snapshot.callsign else ""
        )
        icao_hex = (
            prev_snapshot.icao_hex.strip().lower()
            if prev_snapshot and prev_snapshot.icao_hex
            else ""
        )
        if not callsign and not icao_hex:
            return None

        ac_list: list[dict[str, Any]] = []
        for url in [
            self.ADSB_CALLSIGN_URL.format(callsign=callsign) if callsign else None,
            self.ADSB_HEX_URL.format(icao_hex=icao_hex) if icao_hex else None,
        ]:
            if not url:
                continue
            try:
                resp = self._client.get(
                    url,
                    headers={"User-Agent": "FlightTracker/0.1", "Accept": "application/json"},
                    timeout=8.0,
                )
                resp.raise_for_status()
                ac_list = (resp.json() or {}).get("ac") or []
                if ac_list:
                    break
            except Exception as exc:
                logger.debug("adsb.lol request failed for %s: %s", url, exc)

        if not ac_list:
            return None

        ac = ac_list[0]
        lat = _to_float(ac.get("lat"))
        lon = _to_float(ac.get("lon"))
        if lat is None or lon is None:
            return None

        now_ts = int(time.time())
        alt_raw = ac.get("alt_baro")
        on_ground = alt_raw == "ground"
        altitude_ft = 0 if on_ground else _to_int(alt_raw)
        speed_kt = _to_int(ac.get("gs"))
        heading = _to_int(ac.get("track"))
        hex_code = (_clean_str(ac.get("hex")) or "").upper() or (
            prev_snapshot.icao_hex if prev_snapshot else None
        )
        callsign_val = (_clean_str(ac.get("flight")) or "").upper() or callsign or None
        reg = _clean_str(ac.get("r")) or (prev_snapshot.registration if prev_snapshot else None)
        ac_type = _clean_str(ac.get("t")) or (
            prev_snapshot.aircraft_model if prev_snapshot else None
        )

        orig_lat = prev_snapshot.origin_lat if prev_snapshot else None
        orig_lon = prev_snapshot.origin_lon if prev_snapshot else None
        dest_lat = prev_snapshot.dest_lat if prev_snapshot else None
        dest_lon = prev_snapshot.dest_lon if prev_snapshot else None
        dep_ts = (
            (prev_snapshot.actual_dep or prev_snapshot.scheduled_dep) if prev_snapshot else None
        )
        prev_arr_ts = prev_snapshot.best_arr_ts if prev_snapshot else None

        progress_pct, remaining_km = _compute_progress(
            phase="airborne",
            lat=lat,
            lon=lon,
            orig_lat=orig_lat,
            orig_lon=orig_lon,
            dest_lat=dest_lat,
            dest_lon=dest_lon,
            dep_ts=dep_ts,
            arr_ts=prev_arr_ts,
        )

        if (
            on_ground
            and prev_snapshot is not None
            and prev_snapshot.phase == "airborne"
            and remaining_km is not None
            and remaining_km < 35
        ):
            phase = "landed"
            is_live = False
            actual_arr = now_ts
            estimated_arr = prev_snapshot.estimated_arr
            progress_pct = 100
            remaining_km = 0
            status_text = "Landed (ADS-B)"
        else:
            phase = "airborne"
            is_live = True
            actual_arr = prev_snapshot.actual_arr if prev_snapshot else None
            if remaining_km is not None and speed_kt and speed_kt > 100:
                estimated_arr = now_ts + int((remaining_km / (speed_kt * 1.852)) * 3600)
            else:
                estimated_arr = prev_snapshot.estimated_arr if prev_snapshot else None
            status_text = "In Air (ADS-B fallback)"

        trail = list(prev_snapshot.trail) if prev_snapshot and prev_snapshot.trail else []
        if not trail or abs(trail[-1][0] - lat) > 1e-4 or abs(trail[-1][1] - lon) > 1e-4:
            trail.append([round(lat, 5), round(lon, 5)])
        trail = _downsample_trail(trail, max_points=120)

        country = country_code = None
        if phase == "airborne":
            country, country_code = self._lookup_country(lat, lon)

        logger.info("[%s] Using adsb.lol fallback (%s).", cfg.key, callsign_val or hex_code)
        return FlightSnapshot(
            key=cfg.key,
            label=cfg.display_label,
            flight_number=(
                prev_snapshot.flight_number if prev_snapshot else cfg.normalized_flight_number
            ),
            callsign=callsign_val,
            icao_hex=hex_code,
            fr24_id=prev_snapshot.fr24_id if prev_snapshot else None,
            data_source="adsb.lol",
            aircraft_model=(
                prev_snapshot.aircraft_model
                if prev_snapshot and prev_snapshot.aircraft_model
                else ac_type
            ),
            registration=reg,
            origin_iata=prev_snapshot.origin_iata if prev_snapshot else None,
            origin_name=prev_snapshot.origin_name if prev_snapshot else None,
            origin_city=prev_snapshot.origin_city if prev_snapshot else None,
            origin_tz_offset=prev_snapshot.origin_tz_offset if prev_snapshot else 0,
            origin_tz_abbr=prev_snapshot.origin_tz_abbr if prev_snapshot else "UTC",
            origin_lat=orig_lat,
            origin_lon=orig_lon,
            origin_terminal=prev_snapshot.origin_terminal if prev_snapshot else None,
            origin_gate=prev_snapshot.origin_gate if prev_snapshot else None,
            dest_iata=prev_snapshot.dest_iata if prev_snapshot else None,
            dest_name=prev_snapshot.dest_name if prev_snapshot else None,
            dest_city=prev_snapshot.dest_city if prev_snapshot else None,
            dest_tz_offset=prev_snapshot.dest_tz_offset if prev_snapshot else 0,
            dest_tz_abbr=prev_snapshot.dest_tz_abbr if prev_snapshot else "UTC",
            dest_lat=dest_lat,
            dest_lon=dest_lon,
            dest_terminal=prev_snapshot.dest_terminal if prev_snapshot else None,
            dest_gate=prev_snapshot.dest_gate if prev_snapshot else None,
            dest_baggage=prev_snapshot.dest_baggage if prev_snapshot else None,
            phase=phase,
            status_text=status_text,
            is_live=is_live,
            scheduled_dep=prev_snapshot.scheduled_dep if prev_snapshot else None,
            estimated_dep=prev_snapshot.estimated_dep if prev_snapshot else None,
            actual_dep=prev_snapshot.actual_dep if prev_snapshot else None,
            scheduled_arr=prev_snapshot.scheduled_arr if prev_snapshot else None,
            estimated_arr=estimated_arr,
            actual_arr=actual_arr,
            lat=lat,
            lon=lon,
            altitude_ft=altitude_ft,
            speed_kt=speed_kt,
            heading=heading,
            progress_pct=progress_pct,
            remaining_km=remaining_km,
            country=country,
            country_code=country_code,
            trail=trail,
            fetched_at=now_ts,
        )

    def _fetch_live_feed(self, flight_num: str) -> list[tuple[str, list[Any]]]:
        data = self._get_json(self.FEED_URL, {"flight": flight_num})
        if not data:
            return []
        matches: list[tuple[str, list[Any]]] = []
        for k, v in data.items():
            if isinstance(v, list) and len(v) >= 14:
                item_flight = str(v[13] or "").strip().upper()
                if item_flight == flight_num:
                    matches.append((k, v))
        return matches

    def _fetch_clickhandler(self, fr24_id: str) -> dict[str, Any] | None:
        return self._get_json(self.CLICKHANDLER_URL, {"flight": fr24_id})

    def _fetch_flight_list(self, flight_num: str) -> list[dict[str, Any]]:
        data = self._get_json(
            self.FLIGHT_LIST_URL,
            {"query": flight_num, "fetchBy": "flight", "page": 1, "limit": 25},
        )
        if not data:
            return []
        return ((data.get("result") or {}).get("response") or {}).get("data") or []

    def _select_from_list(
        self, items: list[dict[str, Any]], target_date: str
    ) -> dict[str, Any] | None:
        if not items:
            return None

        if target_date:
            for item in items:
                dep_ts = ((item.get("time") or {}).get("scheduled") or {}).get("departure")
                tz_off = (
                    (((item.get("airport") or {}).get("origin") or {}).get("timezone") or {}).get(
                        "offset"
                    )
                    or 0
                )
                if _ts_matches_date(dep_ts, target_date, tz_off):
                    return item
            return None

        # Auto-select: prefer a live flight, otherwise the flight closest to current time
        for item in items:
            if (item.get("status") or {}).get("live"):
                return item

        now = int(time.time())
        scored: list[tuple[int, dict[str, Any]]] = []
        for item in items:
            dep_ts = ((item.get("time") or {}).get("scheduled") or {}).get("departure")
            if dep_ts:
                scored.append((abs(dep_ts - now), item))
        if scored:
            scored.sort(key=lambda pair: pair[0])
            return scored[0][1]
        return items[0]

    @staticmethod
    def _snapshot_matches_date(snap: FlightSnapshot, target_date: str) -> bool:
        if _ts_matches_date(snap.scheduled_dep, target_date, snap.origin_tz_offset):
            return True
        if _ts_matches_date(snap.actual_dep, target_date, snap.origin_tz_offset):
            return True
        # Also tolerate matching by destination arrival date if user typed arrival date
        if _ts_matches_date(snap.scheduled_arr, target_date, snap.dest_tz_offset):
            return True
        return False

    def _snapshot_from_clickhandler(
        self,
        cfg: FlightConfig,
        fr24_id: str,
        d: dict[str, Any],
        feed_row: list[Any] | None = None,
    ) -> FlightSnapshot:
        ident = d.get("identification") or {}
        status = d.get("status") or {}
        generic_status = ((status.get("generic") or {}).get("status") or {}).get("text") or ""
        aircraft = d.get("aircraft") or {}
        airports = d.get("airport") or {}
        origin = airports.get("origin") or {}
        dest = airports.get("destination") or {}
        times = d.get("time") or {}

        sched = times.get("scheduled") or {}
        real = times.get("real") or {}
        est = times.get("estimated") or {}
        other = times.get("other") or {}

        scheduled_dep = sched.get("departure")
        scheduled_arr = sched.get("arrival")
        actual_dep = real.get("departure")
        actual_arr = real.get("arrival")
        estimated_dep = est.get("departure")
        estimated_arr = est.get("arrival") or other.get("eta")

        is_live = bool(status.get("live"))
        status_text = str(status.get("text") or "").strip()

        phase = _classify_phase(
            status_text=status_text,
            generic_text=str(generic_status),
            is_live=is_live,
            actual_dep=actual_dep,
            actual_arr=actual_arr,
            scheduled_dep=scheduled_dep,
            estimated_dep=estimated_dep,
        )

        # Telemetry: prefer fresh feed_row, fall back to latest trail point
        lat = lon = None
        altitude_ft = speed_kt = heading = None
        if feed_row and len(feed_row) >= 6:
            lat = _to_float(feed_row[1])
            lon = _to_float(feed_row[2])
            heading = _to_int(feed_row[3])
            altitude_ft = _to_int(feed_row[4])
            speed_kt = _to_int(feed_row[5])
        else:
            trail = d.get("trail") or []
            if trail and isinstance(trail[0], dict):
                latest = trail[0]
                lat = _to_float(latest.get("lat"))
                lon = _to_float(latest.get("lng"))
                altitude_ft = _to_int(latest.get("alt"))
                speed_kt = _to_int(latest.get("spd"))
                heading = _to_int(latest.get("hd"))

        orig_pos = origin.get("position") or {}
        dest_pos = dest.get("position") or {}
        orig_lat, orig_lon = _to_float(orig_pos.get("latitude")), _to_float(orig_pos.get("longitude"))
        dest_lat, dest_lon = _to_float(dest_pos.get("latitude")), _to_float(dest_pos.get("longitude"))

        progress_pct, remaining_km = _compute_progress(
            phase=phase,
            lat=lat,
            lon=lon,
            orig_lat=orig_lat,
            orig_lon=orig_lon,
            dest_lat=dest_lat,
            dest_lon=dest_lon,
            dep_ts=actual_dep or scheduled_dep,
            arr_ts=actual_arr or estimated_arr or scheduled_arr,
        )

        # FR24 often lags several minutes before flipping status.live / actual_arr
        # after touchdown; detect on-ground at destination from telemetry.
        if (
            phase == "airborne"
            and altitude_ft is not None
            and altitude_ft <= 0
            and remaining_km is not None
            and remaining_km <= 10
            and (actual_dep is not None or (progress_pct is not None and progress_pct >= 90))
        ):
            phase = "landed"
            is_live = False
            actual_arr = actual_arr or int(datetime.now(timezone.utc).timestamp())
            progress_pct = 100
            remaining_km = 0
            if not status_text or "landed" not in status_text.lower():
                status_text = "Landed (telemetry)"

        orig_info = origin.get("info") or {}
        dest_info = dest.get("info") or {}
        orig_tz = origin.get("timezone") or {}
        dest_tz = dest.get("timezone") or {}

        country = country_code = None
        if phase == "airborne" and lat is not None and lon is not None:
            country, country_code = self._lookup_country(lat, lon)

        raw_hex = _clean_str(aircraft.get("hex")) or (
            _clean_str(feed_row[0]) if feed_row and len(feed_row) > 0 else None
        )
        icao_hex = raw_hex.upper() if raw_hex else None

        trail_points: list[list[float]] = []
        raw_trail = d.get("trail") or []
        if isinstance(raw_trail, list):
            for pt in reversed(raw_trail):
                if isinstance(pt, dict):
                    pt_lat = _to_float(pt.get("lat"))
                    pt_lon = _to_float(pt.get("lng"))
                    if pt_lat is not None and pt_lon is not None:
                        trail_points.append([round(pt_lat, 5), round(pt_lon, 5)])
        trail_points = _downsample_trail(trail_points, max_points=120)
        if lat is not None and lon is not None:
            if (
                not trail_points
                or abs(trail_points[-1][0] - lat) > 1e-4
                or abs(trail_points[-1][1] - lon) > 1e-4
            ):
                trail_points.append([round(lat, 5), round(lon, 5)])
                trail_points = _downsample_trail(trail_points, max_points=120)

        return FlightSnapshot(
            key=cfg.key,
            label=cfg.display_label,
            flight_number=(ident.get("number") or {}).get("default") or cfg.normalized_flight_number,
            callsign=ident.get("callsign"),
            icao_hex=icao_hex,
            fr24_id=fr24_id,
            data_source="fr24",
            aircraft_model=(aircraft.get("model") or {}).get("text")
            or (aircraft.get("model") or {}).get("code"),
            registration=aircraft.get("registration"),
            origin_iata=(origin.get("code") or {}).get("iata"),
            origin_name=origin.get("name"),
            origin_city=(orig_pos.get("region") or {}).get("city"),
            origin_tz_offset=int(orig_tz.get("offset") or 0),
            origin_tz_abbr=str(orig_tz.get("abbr") or "UTC"),
            origin_lat=orig_lat,
            origin_lon=orig_lon,
            origin_terminal=_clean_str(orig_info.get("terminal")),
            origin_gate=_clean_str(orig_info.get("gate")),
            dest_iata=(dest.get("code") or {}).get("iata"),
            dest_name=dest.get("name"),
            dest_city=(dest_pos.get("region") or {}).get("city"),
            dest_tz_offset=int(dest_tz.get("offset") or 0),
            dest_tz_abbr=str(dest_tz.get("abbr") or "UTC"),
            dest_lat=dest_lat,
            dest_lon=dest_lon,
            dest_terminal=_clean_str(dest_info.get("terminal")),
            dest_gate=_clean_str(dest_info.get("gate")),
            dest_baggage=_clean_str(dest_info.get("baggage")),
            phase=phase,
            status_text=status_text,
            is_live=is_live,
            scheduled_dep=scheduled_dep,
            estimated_dep=estimated_dep,
            actual_dep=actual_dep,
            scheduled_arr=scheduled_arr,
            estimated_arr=estimated_arr,
            actual_arr=actual_arr,
            lat=lat,
            lon=lon,
            altitude_ft=altitude_ft,
            speed_kt=speed_kt,
            heading=heading,
            progress_pct=progress_pct,
            remaining_km=remaining_km,
            country=country,
            country_code=country_code,
            trail=trail_points,
            fetched_at=int(time.time()),
        )

    def _snapshot_from_list_item(self, cfg: FlightConfig, item: dict[str, Any]) -> FlightSnapshot:
        ident = item.get("identification") or {}
        status = item.get("status") or {}
        generic_status = ((status.get("generic") or {}).get("status") or {}).get("text") or ""
        aircraft = item.get("aircraft") or {}
        airports = item.get("airport") or {}
        origin = airports.get("origin") or {}
        dest = airports.get("destination") or {}
        times = item.get("time") or {}

        sched = times.get("scheduled") or {}
        real = times.get("real") or {}
        est = times.get("estimated") or {}
        other = times.get("other") or {}

        scheduled_dep = sched.get("departure")
        scheduled_arr = sched.get("arrival")
        actual_dep = real.get("departure")
        actual_arr = real.get("arrival")
        estimated_dep = est.get("departure")
        estimated_arr = est.get("arrival") or other.get("eta")

        is_live = bool(status.get("live"))
        status_text = str(status.get("text") or "").strip()

        phase = _classify_phase(
            status_text=status_text,
            generic_text=str(generic_status),
            is_live=is_live,
            actual_dep=actual_dep,
            actual_arr=actual_arr,
            scheduled_dep=scheduled_dep,
            estimated_dep=estimated_dep,
        )

        orig_info = origin.get("info") or {}
        dest_info = dest.get("info") or {}
        orig_tz = origin.get("timezone") or {}
        dest_tz = dest.get("timezone") or {}

        country = country_code = None
        if phase == "airborne" and lat is not None and lon is not None:
            country, country_code = self._lookup_country(lat, lon)
        orig_pos = origin.get("position") or {}
        dest_pos = dest.get("position") or {}

        return FlightSnapshot(
            key=cfg.key,
            label=cfg.display_label,
            flight_number=(ident.get("number") or {}).get("default") or cfg.normalized_flight_number,
            callsign=ident.get("callsign"),
            fr24_id=ident.get("id"),
            aircraft_model=(aircraft.get("model") or {}).get("text")
            or (aircraft.get("model") or {}).get("code"),
            registration=aircraft.get("registration"),
            origin_iata=(origin.get("code") or {}).get("iata"),
            origin_name=origin.get("name"),
            origin_city=(orig_pos.get("region") or {}).get("city"),
            origin_tz_offset=int(orig_tz.get("offset") or 0),
            origin_tz_abbr=str(orig_tz.get("abbr") or "UTC"),
            origin_terminal=_clean_str(orig_info.get("terminal")),
            origin_gate=_clean_str(orig_info.get("gate")),
            dest_iata=(dest.get("code") or {}).get("iata"),
            dest_name=dest.get("name"),
            dest_city=(dest_pos.get("region") or {}).get("city"),
            dest_tz_offset=int(dest_tz.get("offset") or 0),
            dest_tz_abbr=str(dest_tz.get("abbr") or "UTC"),
            dest_terminal=_clean_str(dest_info.get("terminal")),
            dest_gate=_clean_str(dest_info.get("gate")),
            dest_baggage=_clean_str(dest_info.get("baggage")),
            phase=phase,
            status_text=status_text,
            is_live=is_live,
            scheduled_dep=scheduled_dep,
            estimated_dep=estimated_dep,
            actual_dep=actual_dep,
            scheduled_arr=scheduled_arr,
            estimated_arr=estimated_arr,
            actual_arr=actual_arr,
            fetched_at=int(time.time()),
        )


def _compute_progress(
    *,
    phase: str,
    lat: float | None,
    lon: float | None,
    orig_lat: float | None,
    orig_lon: float | None,
    dest_lat: float | None,
    dest_lon: float | None,
    dep_ts: int | None,
    arr_ts: int | None,
) -> tuple[int | None, int | None]:
    if phase == "landed":
        return 100, 0
    if phase != "airborne":
        return None, None

    remaining_km: int | None = None
    progress_pct: int | None = None

    if None not in (lat, lon, dest_lat, dest_lon):
        rem = _haversine_km(lat, lon, dest_lat, dest_lon)  # type: ignore[arg-type]
        remaining_km = round(rem)
        if None not in (orig_lat, orig_lon):
            total = _haversine_km(orig_lat, orig_lon, dest_lat, dest_lon)  # type: ignore[arg-type]
            if total > 10:
                flown = max(0.0, total - rem)
                progress_pct = max(0, min(99, round((flown / total) * 100)))

    if progress_pct is None and dep_ts and arr_ts and arr_ts > dep_ts:
        now = time.time()
        pct = ((now - dep_ts) / (arr_ts - dep_ts)) * 100
        progress_pct = max(0, min(99, round(pct)))

    return progress_pct, remaining_km


def _downsample_trail(points: list[list[float]], max_points: int = 120) -> list[list[float]]:
    if len(points) <= max_points:
        return points
    if max_points <= 2:
        return [points[0], points[-1]]
    step = (len(points) - 1) / (max_points - 1)
    sampled = [points[round(i * step)] for i in range(max_points - 1)]
    sampled.append(points[-1])
    return sampled


def _to_float(val: Any) -> float | None:
    try:
        return float(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def _to_int(val: Any) -> int | None:
    try:
        return int(round(float(val))) if val is not None else None
    except (TypeError, ValueError):
        return None


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None
