from __future__ import annotations

import logging
import math
from io import BytesIO
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont

from .models import FlightSnapshot

logger = logging.getLogger(__name__)

TILE_SIZE = 256
TILE_URLS = [
    "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
    "https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}",
]
_TILE_CACHE: dict[tuple[int, int, int], Image.Image] = {}
_MAX_CACHE_TILES = 256

_FONT_BOLD_PATH = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
_FONT_REG_PATH = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")


def _load_font(path: Path, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        if path.exists():
            return ImageFont.truetype(str(path), size)
    except Exception:
        pass
    return ImageFont.load_default()


def _latlon_to_world_px(lat: float, lon: float, zoom: int) -> tuple[float, float]:
    lat_clamped = max(-85.05112878, min(85.05112878, lat))
    n = 2**zoom
    x = (lon + 180.0) / 360.0 * n * TILE_SIZE
    lat_rad = math.radians(lat_clamped)
    y = (
        (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi)
        / 2.0
        * n
        * TILE_SIZE
    )
    return x, y


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _great_circle_points(
    lat1: float, lon1: float, lat2: float, lon2: float, steps: int = 60
) -> list[tuple[float, float]]:
    p1, l1 = math.radians(lat1), math.radians(lon1)
    p2, l2 = math.radians(lat2), math.radians(lon2)

    def to_vec(lat_r: float, lon_r: float) -> tuple[float, float, float]:
        return (
            math.cos(lat_r) * math.cos(lon_r),
            math.cos(lat_r) * math.sin(lon_r),
            math.sin(lat_r),
        )

    v1 = to_vec(p1, l1)
    v2 = to_vec(p2, l2)
    dot = max(-1.0, min(1.0, v1[0] * v2[0] + v1[1] * v2[1] + v1[2] * v2[2]))
    omega = math.acos(dot)
    if omega < 1e-6:
        return [(lat1, lon1), (lat2, lon2)]

    sin_omega = math.sin(omega)
    pts: list[tuple[float, float]] = []
    for i in range(steps + 1):
        t = i / steps
        a = math.sin((1 - t) * omega) / sin_omega
        b = math.sin(t * omega) / sin_omega
        x = a * v1[0] + b * v2[0]
        y = a * v1[1] + b * v2[1]
        z = a * v1[2] + b * v2[2]
        lat_r = math.atan2(z, math.hypot(x, y))
        lon_r = math.atan2(y, x)
        pts.append((math.degrees(lat_r), math.degrees(lon_r)))
    return pts


def _initial_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def _fetch_tile(client: httpx.Client, zoom: int, x: int, y: int) -> Image.Image | None:
    key = (zoom, x, y)
    if key in _TILE_CACHE:
        return _TILE_CACHE[key]
    for template in TILE_URLS:
        url = template.format(z=zoom, x=x, y=y)
        try:
            resp = client.get(
                url,
                headers={"User-Agent": "PersonalFlightTracker/0.1"},
                timeout=6.0,
            )
            resp.raise_for_status()
            img = Image.open(BytesIO(resp.content)).convert("RGBA")
            if len(_TILE_CACHE) >= _MAX_CACHE_TILES:
                _TILE_CACHE.clear()
            _TILE_CACHE[key] = img
            return img
        except Exception as exc:
            logger.debug("Tile fetch failed %s: %s", url, exc)
    return None


def _draw_dashed_polyline(
    draw: ImageDraw.ImageDraw,
    pts: list[tuple[float, float]],
    color: tuple[int, int, int, int],
    width: int = 2,
    dash_len: float = 10.0,
    gap_len: float = 7.0,
) -> None:
    if len(pts) < 2:
        return
    draw_on = True
    rem = dash_len
    for idx in range(len(pts) - 1):
        x0, y0 = pts[idx]
        x1, y1 = pts[idx + 1]
        seg_len = math.hypot(x1 - x0, y1 - y0)
        if seg_len < 0.5:
            continue
        dx = (x1 - x0) / seg_len
        dy = (y1 - y0) / seg_len
        pos = 0.0
        while pos < seg_len:
            step = min(rem, seg_len - pos)
            if draw_on:
                sx, sy = x0 + dx * pos, y0 + dy * pos
                ex, ey = x0 + dx * (pos + step), y0 + dy * (pos + step)
                draw.line([(sx, sy), (ex, ey)], fill=color, width=width)
            pos += step
            rem -= step
            if rem <= 1e-6:
                draw_on = not draw_on
                rem = dash_len if draw_on else gap_len


def _draw_airport_badge(
    draw: ImageDraw.ImageDraw,
    px: float,
    py: float,
    iata: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    dot_color: tuple[int, int, int, int],
) -> None:
    r = 6
    draw.ellipse(
        [px - r - 2, py - r - 2, px + r + 2, py + r + 2],
        fill=(255, 255, 255, 245),
    )
    draw.ellipse([px - r, py - r, px + r, py + r], fill=dot_color)

    if not iata:
        return
    bbox = draw.textbbox((0, 0), iata, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad_x, pad_y = 7, 4
    bx = px - (tw + pad_x * 2) / 2
    by = py - r - th - pad_y * 2 - 6
    if by < 8:
        by = py + r + 6
    draw.rounded_rectangle(
        [bx, by, bx + tw + pad_x * 2, by + th + pad_y * 2],
        radius=6,
        fill=(15, 23, 42, 225),
        outline=(255, 255, 255, 180),
        width=1,
    )
    draw.text((bx + pad_x - bbox[0], by + pad_y - bbox[1]), iata, font=font, fill=(255, 255, 255, 255))


def _draw_plane_marker(
    draw: ImageDraw.ImageDraw, px: float, py: float, heading_deg: float
) -> None:
    # Soft outer halo
    draw.ellipse([px - 18, py - 18, px + 18, py + 18], fill=(239, 68, 68, 60))
    draw.ellipse([px - 12, py - 12, px + 12, py + 12], fill=(239, 68, 68, 95))

    # Plane silhouette pointing North (0 deg) in local coords, rotated clockwise by heading
    local_poly = [
        (0, -15),   # nose
        (3, -5),
        (14, 3),    # right wingtip
        (14, 6),
        (3, 2),
        (2, 10),
        (6, 13),    # right tail
        (6, 15),
        (0, 12),
        (-6, 15),   # left tail
        (-6, 13),
        (-2, 10),
        (-3, 2),
        (-14, 6),   # left wingtip
        (-14, 3),
        (-3, -5),
    ]
    rad = math.radians(heading_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    rotated = [
        (px + x * cos_a - y * sin_a, py + x * sin_a + y * cos_a)
        for x, y in local_poly
    ]
    draw.polygon(rotated, fill=(239, 68, 68, 255), outline=(255, 255, 255, 255), width=2)


def render_flight_map(
    snap: FlightSnapshot,
    client: httpx.Client | None = None,
    width: int = 900,
    height: int = 520,
) -> bytes | None:
    """Render a live route map PNG for the given FlightSnapshot."""
    anchors: list[tuple[float, float]] = []
    if snap.origin_lat is not None and snap.origin_lon is not None:
        anchors.append((snap.origin_lat, snap.origin_lon))
    if snap.dest_lat is not None and snap.dest_lon is not None:
        anchors.append((snap.dest_lat, snap.dest_lon))
    if snap.lat is not None and snap.lon is not None:
        anchors.append((snap.lat, snap.lon))
    for pt in snap.trail:
        if len(pt) >= 2:
            anchors.append((float(pt[0]), float(pt[1])))

    if not anchors:
        return None
    if snap.lat is None and len(anchors) < 2:
        return None

    hud_height = 58
    usable_w = max(200, width - 140)
    usable_h = max(160, height - hud_height - 110)

    chosen_zoom = 2
    for z in range(9, 1, -1):
        xs_ys = [_latlon_to_world_px(lat, lon, z) for lat, lon in anchors]
        min_x = min(p[0] for p in xs_ys)
        max_x = max(p[0] for p in xs_ys)
        min_y = min(p[1] for p in xs_ys)
        max_y = max(p[1] for p in xs_ys)
        if (max_x - min_x) <= usable_w and (max_y - min_y) <= usable_h:
            chosen_zoom = z
            break

    world_anchors = [_latlon_to_world_px(lat, lon, chosen_zoom) for lat, lon in anchors]
    center_wx = (min(p[0] for p in world_anchors) + max(p[0] for p in world_anchors)) / 2.0
    center_wy = (min(p[1] for p in world_anchors) + max(p[1] for p in world_anchors)) / 2.0
    # Shift viewport center down slightly in world coords -> pushes route slightly up away from bottom HUD
    vp_origin_x = center_wx - width / 2.0
    vp_origin_y = center_wy - (height - hud_height) / 2.0

    def to_canvas(lat: float, lon: float) -> tuple[float, float]:
        wx, wy = _latlon_to_world_px(lat, lon, chosen_zoom)
        return wx - vp_origin_x, wy - vp_origin_y

    canvas = Image.new("RGBA", (width, height), (212, 228, 239, 255))

    min_tx = math.floor(vp_origin_x / TILE_SIZE)
    max_tx = math.floor((vp_origin_x + width - 1) / TILE_SIZE)
    min_ty = math.floor(vp_origin_y / TILE_SIZE)
    max_ty = math.floor((vp_origin_y + height - 1) / TILE_SIZE)
    n_tiles = 2**chosen_zoom

    owns_client = client is None
    http = client or httpx.Client(timeout=6.0)
    try:
        for tx in range(min_tx, max_tx + 1):
            wrapped_tx = tx % n_tiles
            for ty in range(min_ty, max_ty + 1):
                if ty < 0 or ty >= n_tiles:
                    continue
                tile_img = _fetch_tile(http, chosen_zoom, wrapped_tx, ty)
                if tile_img is not None:
                    paste_x = round(tx * TILE_SIZE - vp_origin_x)
                    paste_y = round(ty * TILE_SIZE - vp_origin_y)
                    canvas.paste(tile_img, (paste_x, paste_y))
    finally:
        if owns_client:
            http.close()

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # 1. Planned great-circle route (origin -> dest)
    if None not in (snap.origin_lat, snap.origin_lon, snap.dest_lat, snap.dest_lon):
        gc_coords = _great_circle_points(
            snap.origin_lat,  # type: ignore[arg-type]
            snap.origin_lon,  # type: ignore[arg-type]
            snap.dest_lat,    # type: ignore[arg-type]
            snap.dest_lon,    # type: ignore[arg-type]
            steps=60,
        )
        gc_px = [to_canvas(lat, lon) for lat, lon in gc_coords]
        _draw_dashed_polyline(draw, gc_px, color=(100, 116, 139, 195), width=2)

    # 2. Flown trail
    trail_coords: list[tuple[float, float]] = [
        (float(pt[0]), float(pt[1])) for pt in snap.trail if len(pt) >= 2
    ]
    if (
        snap.origin_lat is not None
        and snap.origin_lon is not None
        and trail_coords
        and _haversine_km(snap.origin_lat, snap.origin_lon, trail_coords[0][0], trail_coords[0][1])
        <= 250.0
    ):
        trail_coords.insert(0, (snap.origin_lat, snap.origin_lon))
    if snap.lat is not None and snap.lon is not None:
        if not trail_coords or (
            abs(trail_coords[-1][0] - snap.lat) > 1e-4
            or abs(trail_coords[-1][1] - snap.lon) > 1e-4
        ):
            trail_coords.append((snap.lat, snap.lon))

    if len(trail_coords) >= 2:
        trail_px = [to_canvas(lat, lon) for lat, lon in trail_coords]
        draw.line(trail_px, fill=(37, 99, 235, 240), width=4, joint="curve")

    font_iata = _load_font(_FONT_BOLD_PATH, 12)
    font_title = _load_font(_FONT_BOLD_PATH, 17)
    font_sub = _load_font(_FONT_REG_PATH, 13)

    # 3. Origin & destination markers
    if snap.origin_lat is not None and snap.origin_lon is not None:
        ox, oy = to_canvas(snap.origin_lat, snap.origin_lon)
        _draw_airport_badge(draw, ox, oy, snap.origin_iata or "DEP", font_iata, (16, 185, 129, 255))

    if snap.dest_lat is not None and snap.dest_lon is not None:
        dx, dy = to_canvas(snap.dest_lat, snap.dest_lon)
        _draw_airport_badge(draw, dx, dy, snap.dest_iata or "ARR", font_iata, (245, 158, 11, 255))

    # 4. Aircraft marker
    if snap.lat is not None and snap.lon is not None:
        ax, ay = to_canvas(snap.lat, snap.lon)
        if snap.heading is not None:
            hdg = float(snap.heading)
        elif snap.dest_lat is not None and snap.dest_lon is not None:
            hdg = _initial_bearing(snap.lat, snap.lon, snap.dest_lat, snap.dest_lon)
        else:
            hdg = 90.0
        _draw_plane_marker(draw, ax, ay, hdg)

    # 5. Bottom HUD bar (plain ASCII/text only; no emoji glyphs)
    hud_top = height - hud_height
    draw.rectangle([0, hud_top, width, height], fill=(15, 23, 42, 224))
    draw.line([(0, hud_top), (width, hud_top)], fill=(51, 65, 85, 255), width=1)

    orig = snap.origin_iata or "???"
    dest = snap.dest_iata or "???"
    title_parts = [snap.flight_number, f"{orig} -> {dest}"]
    if snap.progress_pct is not None:
        title_parts.append(f"{snap.progress_pct}%")
    eta_str = snap.format_ts(snap.best_arr_ts, snap.dest_tz_offset, snap.dest_tz_abbr)
    if eta_str != "—":
        lbl = "Landed" if snap.phase == "landed" else "ETA"
        title_parts.append(f"{lbl} {eta_str}")
    title_text = "  |  ".join(title_parts)

    sub_parts: list[str] = []
    if snap.altitude_ft is not None:
        sub_parts.append(f"{snap.altitude_ft:,} ft")
    if snap.speed_kt is not None:
        sub_parts.append(f"{snap.speed_kt} kt")
    if snap.remaining_km is not None and snap.phase == "airborne":
        sub_parts.append(f"{snap.remaining_km:,} km left")
    rem_min = snap.remaining_minutes()
    if rem_min is not None:
        sub_parts.append(f"{snap.format_duration(rem_min)} remaining")
    if snap.country and snap.phase == "airborne":
        sub_parts.append(f"Over {snap.country}")
    if snap.data_source == "adsb.lol":
        sub_parts.append("ADS-B")
    sub_text = "  ·  ".join(sub_parts) if sub_parts else (snap.status_text or snap.phase.title())

    draw.text((16, hud_top + 10), title_text, font=font_title, fill=(255, 255, 255, 255))
    draw.text((16, hud_top + 34), sub_text, font=font_sub, fill=(203, 213, 225, 255))

    composited = Image.alpha_composite(canvas, overlay).convert("RGB")
    out = BytesIO()
    composited.save(out, format="PNG", optimize=True)
    return out.getvalue()
