from __future__ import annotations

from flight_tracker.diff import POST_LANDING_GRACE_SECONDS, evaluate_update
from flight_tracker.models import FlightSnapshot, TrackerConfig
from flight_tracker.state import StateStore


def _base_config() -> TrackerConfig:
    return TrackerConfig(
        poll_interval_seconds=120,
        inflight_checkin_minutes=30,
        delay_threshold_minutes=10,
        approaching_minutes=30,
    )


def _snap(**overrides) -> FlightSnapshot:
    defaults = dict(
        key="PK786@2026-11-30",
        label="Parents — London to Islamabad",
        flight_number="PK786",
        fr24_id="42ca97b1",
        origin_iata="LHR",
        origin_tz_offset=0,
        origin_tz_abbr="GMT",
        origin_terminal="4",
        origin_gate="2",
        dest_iata="ISB",
        dest_tz_offset=18000,
        dest_tz_abbr="PKT",
        phase="scheduled",
        status_text="Scheduled",
        scheduled_dep=1796061600,
        scheduled_arr=1796090400,
        fetched_at=1796050000,
    )
    defaults.update(overrides)
    return FlightSnapshot(**defaults)


def test_initial_tracking_emits_started_alert() -> None:
    cfg = _base_config()
    snap = _snap(phase="airborne", is_live=True, actual_dep=1796063955, estimated_arr=1796089807)
    alerts, rec = evaluate_update(None, snap, cfg, now_ts=1796070000)

    assert len(alerts) == 1
    assert alerts[0].kind == "started"
    assert "Currently In Air" in alerts[0].title
    assert rec.last_checkin_at == 1796070000
    assert not rec.completed


def test_small_eta_jitter_is_suppressed_and_large_shift_alerts() -> None:
    cfg = _base_config()
    now = 1796070000
    snap1 = _snap(phase="airborne", is_live=True, actual_dep=1796063955, estimated_arr=1796089800)
    _, rec1 = evaluate_update(None, snap1, cfg, now_ts=now)

    # 5-minute shift (< 10m threshold) -> no alert
    snap2 = _snap(phase="airborne", is_live=True, actual_dep=1796063955, estimated_arr=1796089800 + 300)
    alerts2, rec2 = evaluate_update(rec1, snap2, cfg, now_ts=now + 120)
    assert alerts2 == []

    # 15-minute shift (>= 10m threshold) -> alert!
    snap3 = _snap(phase="airborne", is_live=True, actual_dep=1796063955, estimated_arr=1796089800 + 1200)
    alerts3, _ = evaluate_update(rec2, snap3, cfg, now_ts=now + 240)
    assert len(alerts3) == 1
    assert alerts3[0].kind == "delay"
    assert "ETA shifted" in alerts3[0].message_html


def test_gate_and_baggage_updates_trigger_alert() -> None:
    cfg = _base_config()
    now = 1796055000
    snap1 = _snap(origin_gate="2", dest_baggage=None)
    _, rec1 = evaluate_update(None, snap1, cfg, now_ts=now)

    snap2 = _snap(origin_gate="7B", dest_baggage="4")
    alerts, _ = evaluate_update(rec1, snap2, cfg, now_ts=now + 120)
    assert len(alerts) == 1
    assert alerts[0].kind == "gate"
    assert "2 → 7B" in alerts[0].message_html
    assert "Baggage carousel assigned: 4" in alerts[0].message_html


def test_periodic_inflight_checkin_and_approaching_and_landing() -> None:
    cfg = _base_config()
    eta = 1796090000
    t0 = eta - 7200  # 2h out

    snap_air = _snap(
        phase="airborne",
        is_live=True,
        actual_dep=eta - 25000,
        estimated_arr=eta,
        progress_pct=65,
        remaining_km=1800,
        altitude_ft=37000,
        speed_kt=475,
    )
    _, rec = evaluate_update(None, snap_air, cfg, now_ts=t0)

    # 10 min later -> no check-in yet
    alerts, rec = evaluate_update(rec, snap_air, cfg, now_ts=t0 + 600)
    assert alerts == []

    # 30 min later -> periodic check-in fires
    alerts, rec = evaluate_update(rec, snap_air, cfg, now_ts=t0 + 1800)
    assert len(alerts) == 1
    assert alerts[0].kind == "checkin"
    assert "37,000 ft" in alerts[0].message_html

    # 20 min before landing -> approaching alert fires once
    alerts, rec = evaluate_update(rec, snap_air, cfg, now_ts=eta - 1200)
    assert len(alerts) == 1
    assert alerts[0].kind == "approaching"
    assert rec.approaching_sent is True

    # 15 min before landing -> approaching does NOT refire
    alerts, rec = evaluate_update(rec, snap_air, cfg, now_ts=eta - 900)
    assert alerts == []

    # Touchdown -> landed alert fires
    snap_landed = _snap(
        phase="landed",
        is_live=False,
        actual_dep=eta - 25000,
        actual_arr=eta - 60,
        progress_pct=100,
        remaining_km=0,
    )
    alerts, rec = evaluate_update(rec, snap_landed, cfg, now_ts=eta)
    assert len(alerts) == 1
    assert alerts[0].kind == "landed"
    assert rec.completed is False  # Still in 2h grace period for baggage belt updates

    # After 2h post-landing grace period -> marked completed
    alerts, rec = evaluate_update(rec, snap_landed, cfg, now_ts=eta + POST_LANDING_GRACE_SECONDS + 10)
    assert alerts == []
    assert rec.completed is True


def test_state_store_roundtrip(tmp_path) -> None:
    path = tmp_path / "state.json"
    cfg = _base_config()
    snap = _snap(phase="airborne", is_live=True, actual_dep=1796063955, estimated_arr=1796089807)
    _, rec = evaluate_update(None, snap, cfg, now_ts=1796070000)

    store1 = StateStore(path)
    store1.set(snap.key, rec)
    store1.save()

    store2 = StateStore(path)
    loaded = store2.get(snap.key)
    assert loaded is not None
    assert loaded.snapshot.flight_number == "PK786"
    assert loaded.last_checkin_at == 1796070000


def test_country_border_crossing_alerts_and_ignores_international_waters() -> None:
    cfg = _base_config()
    now = 1796070000
    snap1 = _snap(
        phase="airborne",
        is_live=True,
        actual_dep=now - 3600,
        estimated_arr=now + 14400,
        country="Hungary",
        country_code="HU",
    )
    _, rec = evaluate_update(None, snap1, cfg, now_ts=now)
    assert rec.last_country == "Hungary"

    # Over international waters (country=None) -> no alert, keeps last_country
    snap_sea = _snap(
        phase="airborne",
        is_live=True,
        actual_dep=now - 3600,
        estimated_arr=now + 14400,
        country=None,
        country_code=None,
    )
    alerts, rec = evaluate_update(rec, snap_sea, cfg, now_ts=now + 120)
    assert alerts == []
    assert rec.last_country == "Hungary"

    # Entering Romania -> country alert fires!
    snap_ro = _snap(
        phase="airborne",
        is_live=True,
        actual_dep=now - 3600,
        estimated_arr=now + 14400,
        country="Romania",
        country_code="RO",
    )
    alerts, rec = evaluate_update(rec, snap_ro, cfg, now_ts=now + 240)
    assert len(alerts) == 1
    assert alerts[0].kind == "country"
    assert "Entered Romania" in alerts[0].title
    assert "Flying over:" in alerts[0].message_html
    assert rec.last_country == "Romania"


def test_airport_route_change_triggers_alert() -> None:
    cfg = _base_config()
    now = 1796055000
    snap1 = _snap(origin_iata="LHR", dest_iata="ISB")
    _, rec1 = evaluate_update(None, snap1, cfg, now_ts=now)

    snap2 = _snap(origin_iata="LHR", dest_iata="PEW")
    alerts, _ = evaluate_update(rec1, snap2, cfg, now_ts=now + 120)
    assert len(alerts) == 1
    assert alerts[0].kind == "status"
    assert "Route / Airport Changed" in alerts[0].title
    assert "ISB → PEW" in alerts[0].message_html


def test_travel_day_preflight_periodic_checkins() -> None:
    cfg = _base_config()
    # scheduled_dep in _snap() is 1796061600 (2026-11-30 18:00:00 UTC)
    day_before = 1796061600 - 24 * 3600
    snap_before = _snap(phase="scheduled")
    _, rec = evaluate_update(None, snap_before, cfg, now_ts=day_before)
    assert rec.last_checkin_at == 0

    # Day before travel: even after 60 min, no periodic pre-flight check-in
    alerts, rec = evaluate_update(rec, snap_before, cfg, now_ts=day_before + 3600)
    assert alerts == []

    # On the day of travel (2026-11-30 12:00:00 UTC): periodic check-ins start!
    travel_day = 1796061600 - 6 * 3600
    alerts, rec = evaluate_update(rec, snap_before, cfg, now_ts=travel_day)
    assert len(alerts) == 1
    assert alerts[0].kind == "checkin"
    assert "Pre-Flight Update" in alerts[0].title

    # 10 min later (< 30m): no check-in
    alerts, rec = evaluate_update(rec, snap_before, cfg, now_ts=travel_day + 600)
    assert alerts == []

    # 30 min later (>= 30m): next pre-flight check-in fires
    alerts, _ = evaluate_update(rec, snap_before, cfg, now_ts=travel_day + 1800)
    assert len(alerts) == 1
    assert alerts[0].kind == "checkin"
    assert "Pre-Flight Update" in alerts[0].title
