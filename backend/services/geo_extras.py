"""Extra geo services wired up in v0.2.22+.

- Timezone (Open-Meteo)
- OSRM table-based multi-stop waypoint optimization
"""

from __future__ import annotations

import logging
import math
import time
from itertools import permutations

import httpx

from config import APP_USER_AGENT, OSRM_BASE_URL
from models.schemas import (
    Coordinate,
    TimezoneInfo,
)

logger = logging.getLogger(__name__)

_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_HEADERS = {"User-Agent": APP_USER_AGENT}

# ── Timezone (Open-Meteo, no key) ──────────────────────────

TIMEZONE_URL = "https://api.open-meteo.com/v1/forecast"


async def get_timezone(lat: float, lng: float) -> TimezoneInfo | None:
    # Two decimals (about 1 km) are plenty for a time zone.
    params = {"latitude": round(lat, 2), "longitude": round(lng, 2),
              "timezone": "auto", "forecast_days": 1}
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, headers=_HEADERS) as client:
            resp = await client.get(TIMEZONE_URL, params=params)
            resp.raise_for_status()
            data = resp.json()
        return TimezoneInfo(
            zone=data["timezone"],
            gmt_offset_seconds=int(data["utc_offset_seconds"]),
            abbreviation=data.get("timezone_abbreviation", ""),
            timestamp=int(time.time()),
        )
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        logger.warning("Timezone lookup failed: %s", type(e).__name__)
        return None


def _haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    R = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


# ── OSRM Table multi-stop optimize ─────────────────────────

# OSRM official demo at router.project-osrm.org caps /table at 100 coordinates
# per request. Beyond that we skip the call entirely and fall back to a
# straight-line haversine matrix (good enough for dense Pokemon-GO loops where
# adjacent waypoints are already a few hundred metres apart).
OSRM_TABLE_MAX_COORDS = 100

# Typical travel speeds in m/s, used by the haversine fallback to convert
# distance to duration (the TSP helper only reads relative magnitudes so
# absolute accuracy doesn't matter, but we want sensible numbers in the API
# response so the frontend's ETA estimate stays reasonable).
_HAVERSINE_PROFILE_SPEED_MPS = {
    "foot": 1.4,
    "walking": 1.4,
    "running": 3.0,
    "bike": 4.5,
    "cycling": 4.5,
    "car": 11.0,
    "driving": 11.0,
}


def haversine_duration_matrix(coords: list[Coordinate], profile: str = "foot") -> list[list[float]]:
    """Build an NxN duration matrix from straight-line haversine distance.

    Used as a fallback when OSRM /table is unavailable (>100 waypoints, or
    the demo server is down). Speed is profile-derived so the absolute numbers
    are still in a useful ballpark for the frontend's ETA display.
    """
    speed = _HAVERSINE_PROFILE_SPEED_MPS.get(profile, 1.4)
    n = len(coords)
    matrix: list[list[float]] = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            d = _haversine_m(coords[i].lat, coords[i].lng, coords[j].lat, coords[j].lng)
            t = d / speed
            matrix[i][j] = t
            matrix[j][i] = t
    return matrix


async def osrm_table(coords: list[Coordinate], profile: str = "foot") -> list[list[float]] | None:
    """Return duration matrix in seconds from OSRM Table API.

    Returns None when the OSRM call fails OR when there are too many
    coordinates for the public demo server. Callers fall back to
    haversine_duration_matrix() in either case.
    """
    if len(coords) > OSRM_TABLE_MAX_COORDS:
        logger.info(
            "OSRM /table skipped: %d coords exceeds public-demo cap of %d",
            len(coords), OSRM_TABLE_MAX_COORDS,
        )
        return None
    osrm_profile = "foot" if profile in ("foot", "walking", "running") else "car"
    coord_str = ";".join(f"{c.lng},{c.lat}" for c in coords)
    url = f"{OSRM_BASE_URL}/table/v1/{osrm_profile}/{coord_str}?annotations=duration"
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, headers=_HEADERS) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
        if data.get("code") != "Ok":
            return None
        return data.get("durations")
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("OSRM table failed: %s", type(e).__name__)
        return None


async def valhalla_matrix(coords: list[Coordinate], profile: str = "foot") -> list[list[float]] | None:
    """Return duration matrix in seconds from Valhalla /sources_to_targets.

    Valhalla's costing names differ from OSRM's profile names. Returns
    None on any failure so callers can fall back to haversine.
    """
    from config import VALHALLA_BASE_URL  # late import — config must be on path
    costing = "pedestrian" if profile in ("foot", "walking", "running") else (
        "bicycle" if profile in ("bike", "cycling") else "auto"
    )
    locations = [{"lat": c.lat, "lon": c.lng} for c in coords]
    body = {
        "sources": locations,
        "targets": locations,
        "costing": costing,
    }
    url = f"{VALHALLA_BASE_URL}/sources_to_targets"
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, headers=_HEADERS) as client:
            resp = await client.post(url, json=body)
            resp.raise_for_status()
            data = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("Valhalla matrix failed: %s", type(e).__name__)
        return None
    rows = data.get("sources_to_targets") or []
    if not rows:
        return None
    n = len(coords)
    # None until the server answers for that pair: 0 would read as "no
    # distance at all" and pull unreachable points to the front.
    matrix: list[list[float | None]] = [[None] * n for _ in range(n)]
    for i in range(n):
        matrix[i][i] = 0.0
    try:
        for i, row in enumerate(rows):
            for cell in row:
                j = cell.get("to_index")
                t = cell.get("time")
                if j is None or t is None or i >= n or j >= n:
                    continue
                matrix[i][j] = float(t)
    except (TypeError, KeyError, ValueError) as e:
        logger.warning("Valhalla matrix parse failed: %s", e)
        return None
    return matrix


def complete_matrix(
    durations: list | None, coords: list[Coordinate], profile: str = "foot",
) -> tuple[list[list[float]] | None, bool]:
    """Check a server's matrix and fill its gaps.

    A pair without a road between it comes back as null; those get a
    straight-line estimate, scaled up so a real road is preferred. Returns
    ``(matrix, had_gaps)``, or ``(None, False)`` when the shape is unusable.
    """
    n = len(coords)
    if not isinstance(durations, list) or len(durations) != n or any(
        not isinstance(row, list) or len(row) != n for row in durations
    ):
        return None, False
    estimate = haversine_duration_matrix(coords, profile)
    gaps = False
    out: list[list[float]] = []
    for i, row in enumerate(durations):
        new_row: list[float] = []
        for j, d in enumerate(row):
            if isinstance(d, (int, float)) and math.isfinite(d) and d >= 0:
                new_row.append(float(d))
            else:
                gaps = gaps or i != j
                new_row.append(estimate[i][j] * _NO_ROAD_FACTOR)
        out.append(new_row)
    return out, gaps


_NO_ROAD_FACTOR = 3.0


def optimize_order(durations: list[list[float]], keep_first: bool) -> list[int]:
    """A short visiting order over all points. Expects a matrix without gaps.
    Exact up to 8 points; beyond that nearest neighbour, then 2-opt."""
    n = len(durations)
    if n <= 2:
        return list(range(n))
    if n <= 8:
        rest = list(range(1, n)) if keep_first else list(range(n))
        head = [0] if keep_first else []
        return min((head + list(p) for p in permutations(rest)),
                   key=lambda o: _route_total(durations, o))
    order = _nearest_neighbor(durations, keep_first)
    return _two_opt(durations, order, 1 if keep_first else 0)


def _nearest_neighbor(durations: list[list[float]], keep_first: bool) -> list[int]:
    n = len(durations)
    order = [0 if keep_first else min(range(n), key=lambda i: sum(durations[i]))]
    left = set(range(n)) - set(order)
    while left:
        row = durations[order[-1]]
        nxt = min(left, key=lambda j: (row[j], j))
        order.append(nxt)
        left.remove(nxt)
    return order


def _route_total(durations: list[list[float]], order: list[int]) -> float:
    return sum(durations[a][b] for a, b in zip(order, order[1:]))


# Keeps the search short on slow PCs with a hundred points or more.
_TWO_OPT_SECONDS = 1.0


def _two_opt(durations: list[list[float]], order: list[int], first: int) -> list[int]:
    """Undo crossings by reversing stretches while that shortens the route.
    Positions before *first* stay put. Uses forward and backward sums, since
    one-way roads make the two directions differ."""
    n = len(order)
    deadline = time.monotonic() + _TWO_OPT_SECONDS
    improved = True
    while improved:
        improved = False
        for i in range(first, n - 1):
            if time.monotonic() > deadline:
                return order
            before = order[i - 1] if i > 0 else None
            forward = backward = 0.0
            for j in range(i + 1, n):
                a, b = order[j - 1], order[j]
                forward += durations[a][b]
                backward += durations[b][a]
                after = order[j + 1] if j + 1 < n else None
                old, new = forward, backward
                if before is not None:
                    old += durations[before][order[i]]
                    new += durations[before][order[j]]
                if after is not None:
                    old += durations[order[j]][after]
                    new += durations[order[i]][after]
                if new < old - 1e-9:
                    order[i:j + 1] = order[i:j + 1][::-1]
                    improved = True
                    break
    return order
