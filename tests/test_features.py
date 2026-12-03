from __future__ import annotations

from io import BytesIO
from unittest.mock import MagicMock

from PIL import Image

from flight_tracker.map_render import _TILE_CACHE, render_flight_map
from flight_tracker.models import FlightConfig, FlightSnapshot
from flight_tracker.provider import FR24Provider


def _make_sample_snapshot(**overrides) -> FlightSnapshot:
    defaults = dict(
        key="PK786@2026-11-30",
        label="Parents — London to Islamabad",
        flight_number="PK786",
        callsign="PIA786",
        icao_hex="7608F9",
        fr24_id="42ca97b1",
        origin_iata="LHR",
        origin_tz_offset=0,
        origin_tz_abbr="GMT",
        origin_lat=51.4716,
        origin_lon=-0.4671,
        dest_iata="ISB",
        dest_tz_offset=18000,
        dest_tz_abbr="PKT",
        dest_lat=33.5491,
        dest_lon=72.8257,
        phase="airborne",
        status_text="Estimated- 06:55",
        is_live=True,
        scheduled_dep=1796061600,
        actual_dep=1796063955,
        scheduled_arr=1796090400,
        estimated_arr=1796090100,
        lat=45.5,
        lon=25.0,
        altitude_ft=37000,
        speed_kt=470,
        heading=115,
        progress_pct=32,
        remaining_km=4200,
        country="Romania",
        country_code="RO",
        trail=[[51.47, -0.47], [48.5, 12.0], [46.8, 19.5], [45.5, 25.0]],
        fetched_at=1796071000,
    )
    defaults.update(overrides)
    return FlightSnapshot(**defaults)


def test_adsb_fallback_when_fr24_unavailable(monkeypatch) -> None:
    provider = FR24Provider()
    monkeypatch.setattr(provider, "_fetch_live_feed", lambda _f: [])
    monkeypatch.setattr(provider, "_fetch_flight_list", lambda _f: [])
    monkeypatch.setattr(provider, "_lookup_country", lambda _lat, _lon: ("Turkey", "TR"))

    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {
        "ac": [
            {
                "hex": "7608f9",
                "flight": "PIA786  ",
                "r": "AP-BGY",
                "t": "B77L",
                "lat": 41.2,
                "lon": 32.5,
                "alt_baro": 37000,
                "gs": 480.2,
                "track": 112.4,
            }
        ]
    }
    monkeypatch.setattr(provider._client, "get", lambda *a, **kw: mock_resp)

    cfg = FlightConfig(flight_number="PK786", callsign="PIA786", date="2026-11-30")
    prev = _make_sample_snapshot()
    snap = provider.fetch_snapshot(cfg, prev_snapshot=prev)

    assert snap is not None
    assert snap.data_source == "adsb.lol"
    assert snap.phase == "airborne"
    assert snap.lat == 41.2
    assert snap.lon == 32.5
    assert snap.altitude_ft == 37000
    assert snap.speed_kt == 480
    assert snap.heading == 112
    assert snap.country == "Turkey"
    assert snap.remaining_km is not None and snap.remaining_km > 0
    assert snap.estimated_arr is not None
    assert snap.trail[-1] == [41.2, 32.5]
    provider.close()


def test_adsb_fallback_detects_landing_near_destination(monkeypatch) -> None:
    provider = FR24Provider()
    monkeypatch.setattr(provider, "_fetch_live_feed", lambda _f: [])
    monkeypatch.setattr(provider, "_fetch_flight_list", lambda _f: [])

    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {
        "ac": [
            {
                "hex": "7608f9",
                "flight": "PIA786",
                "lat": 33.55,
                "lon": 72.83,
                "alt_baro": "ground",
                "gs": 12.0,
                "track": 280.0,
            }
        ]
    }
    monkeypatch.setattr(provider._client, "get", lambda *a, **kw: mock_resp)

    cfg = FlightConfig(flight_number="PK786", callsign="PIA786", date="2026-11-30")
    prev = _make_sample_snapshot()
    snap = provider.fetch_snapshot(cfg, prev_snapshot=prev)

    assert snap is not None
    assert snap.phase == "landed"
    assert snap.is_live is False
    assert snap.progress_pct == 100
    assert snap.remaining_km == 0
    assert snap.actual_arr is not None
    provider.close()


def test_render_flight_map_produces_png_and_handles_missing_coords() -> None:
    _TILE_CACHE.clear()
    tile_img = Image.new("RGBA", (256, 256), (220, 232, 240, 255))
    buf = BytesIO()
    tile_img.save(buf, format="PNG")
    tile_bytes = buf.getvalue()

    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.content = tile_bytes

    mock_client = MagicMock()
    mock_client.get.return_value = mock_resp

    snap = _make_sample_snapshot()
    png_bytes = render_flight_map(snap, client=mock_client)
    assert png_bytes is not None
    assert png_bytes.startswith(b"\x89PNG")

    rendered = Image.open(BytesIO(png_bytes))
    assert rendered.size == (900, 520)

    # Missing coordinates -> returns None cleanly
    no_coords = FlightSnapshot(key="X@1", label="X", flight_number="X1")
    assert render_flight_map(no_coords, client=mock_client) is None
    _TILE_CACHE.clear()


def test_fr24_clickhandler_detects_landing_from_ground_telemetry() -> None:
    provider = FR24Provider()
    payload = {
        "identification": {
            "id": "42d12345",
            "callsign": "WUK5365",
            "number": {"default": "W95365"},
        },
        "status": {
            "live": True,
            "text": "Estimated- 18:29",
            "generic": {"status": {"text": "estimated"}},
        },
        "aircraft": {"hex": "4077aa", "registration": "G-WUKZ", "model": {"text": "Airbus A321"}},
        "airport": {
            "origin": {
                "code": {"iata": "LTN"},
                "name": "London Luton Airport",
                "position": {"latitude": 51.8747, "longitude": -0.3683},
                "timezone": {"offset": 0, "abbr": "GMT"},
                "info": {},
            },
            "destination": {
                "code": {"iata": "SVQ"},
                "name": "Seville Airport",
                "position": {"latitude": 37.418, "longitude": -5.893},
                "timezone": {"offset": 3600, "abbr": "CET"},
                "info": {},
            },
        },
        "time": {
            "scheduled": {"departure": 1796309640, "arrival": 1796319900},
            "real": {"departure": 1796310420, "arrival": None},
            "estimated": {"departure": None, "arrival": 1796318985},
        },
        "trail": [
            {"lat": 37.4178, "lng": -5.9212, "alt": 0, "spd": 117, "hd": 90},
        ],
    }

    cfg = FlightConfig(flight_number="W95365", callsign="WUK5365")
    snap = provider._snapshot_from_clickhandler(cfg, "42d12345", payload)

    assert snap is not None
    assert snap.phase == "landed"
    assert snap.is_live is False
    assert snap.progress_pct == 100
    assert snap.remaining_km == 0
    assert snap.actual_arr is not None
    assert "Landed" in snap.status_text
    provider.close()
