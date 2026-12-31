"""GPX import / export service using *gpxpy*."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

import gpxpy
import gpxpy.gpx

from models.schemas import Coordinate

logger = logging.getLogger(__name__)


MAX_GPX_BYTES = 20 * 1024 * 1024


class GpxError(ValueError):
    """The uploaded file is not a readable GPX file."""


def decode_gpx(raw: bytes) -> str:
    """Bytes to text, honouring a BOM or the encoding named in the XML
    declaration. Files from older Windows tools are often not UTF-8."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        encodings = ["utf-16"]
    else:
        encodings = ["utf-8-sig"]
        m = re.match(rb"\s*<\?xml[^>]*encoding=[\"']([\w.-]+)[\"']", raw[:200])
        if m:
            encodings.append(m.group(1).decode("ascii"))
    for enc in encodings:
        try:
            # The declaration no longer applies once decoded, and some
            # parsers refuse text that carries one.
            return re.sub(r"^\s*<\?xml[^>]*\?>", "", raw.decode(enc), count=1)
        except (UnicodeDecodeError, LookupError):
            continue
    raise GpxError("unreadable text encoding")


async def read_upload(file) -> str:
    """The text of an uploaded GPX file, or an HTTP error the UI can show."""
    from fastapi import HTTPException
    raw = await file.read(MAX_GPX_BYTES + 1)
    if len(raw) > MAX_GPX_BYTES:
        raise HTTPException(status_code=413, detail={
            "code": "gpx_too_large", "message": "GPX 檔案太大 (上限 20 MB)"})
    try:
        return decode_gpx(raw)
    except GpxError:
        raise invalid_gpx()


def invalid_gpx():
    from fastapi import HTTPException
    return HTTPException(status_code=400, detail={
        "code": "gpx_invalid", "message": "無法讀取這個 GPX 檔案,格式或編碼不正確"})


def _parse(content: str):
    try:
        return gpxpy.parse(content)
    except Exception as exc:
        raise GpxError(str(exc)) from exc


def _valid(pt) -> bool:
    return (pt.latitude is not None and pt.longitude is not None
            and -90 <= pt.latitude <= 90 and -180 <= pt.longitude <= 180)


class GpxService:
    """Parse and generate GPX files."""

    # ------------------------------------------------------------------
    # Import
    # ------------------------------------------------------------------

    @staticmethod
    def parse_gpx(gpx_content: str) -> list[Coordinate]:
        """Parse raw GPX XML into a flat list of :class:`Coordinate`.

        The method looks at tracks first, then routes, then waypoints --
        whichever source has points wins.
        """
        gpx = _parse(gpx_content)
        coords: list[Coordinate] = []

        # 1. Track points
        for track in gpx.tracks:
            for segment in track.segments:
                for pt in filter(_valid, segment.points):
                    coords.append(Coordinate(lat=pt.latitude, lng=pt.longitude))

        if coords:
            logger.info("Parsed %d track points from GPX", len(coords))
            return coords

        # 2. Route points
        for route in gpx.routes:
            for pt in filter(_valid, route.points):
                coords.append(Coordinate(lat=pt.latitude, lng=pt.longitude))

        if coords:
            logger.info("Parsed %d route points from GPX", len(coords))
            return coords

        # 3. Waypoints
        for pt in filter(_valid, gpx.waypoints):
            coords.append(Coordinate(lat=pt.latitude, lng=pt.longitude))

        logger.info("Parsed %d waypoints from GPX", len(coords))
        return coords

    @staticmethod
    def parse_gpx_named(gpx_content: str) -> list[dict]:
        """Parse GPX into points that keep their name (for bookmark import).

        Prefers ``<wpt>`` waypoints (named POIs, e.g. exported coordinates);
        if there are none, falls back to track then route points (unnamed).
        Each dict has ``lat``, ``lng``, ``name`` and ``description``.
        """
        gpx = _parse(gpx_content)
        points: list[dict] = []

        for pt in filter(_valid, gpx.waypoints):
            points.append({
                "lat": pt.latitude, "lng": pt.longitude,
                "name": pt.name or "", "description": pt.description or "",
            })
        if points:
            logger.info("Parsed %d named waypoints from GPX", len(points))
            return points

        for track in gpx.tracks:
            for segment in track.segments:
                for pt in filter(_valid, segment.points):
                    points.append({"lat": pt.latitude, "lng": pt.longitude,
                                   "name": "", "description": ""})
        if points:
            return points

        for route in gpx.routes:
            for pt in filter(_valid, route.points):
                points.append({"lat": pt.latitude, "lng": pt.longitude,
                               "name": "", "description": ""})
        return points

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------

    @staticmethod
    def generate_gpx(
        coords: list[dict],
        name: str = "LocWarp Route",
    ) -> str:
        """Generate a GPX XML string from a list of point dicts.

        Each dict should contain at least ``lat`` and ``lng``.  An optional
        ``timestamp`` field (ISO-8601 string or :class:`datetime`) is written
        as the point's time element.

        Parameters
        ----------
        coords:
            Ordered points, e.g. ``[{"lat": 25.0, "lng": 121.5, "timestamp": ...}, ...]``
        name:
            Human-readable name embedded in the GPX ``<trk><name>`` element.

        Returns
        -------
        str
            Well-formed GPX 1.1 XML document.
        """
        gpx = gpxpy.gpx.GPX()

        track = gpxpy.gpx.GPXTrack(name=name)
        gpx.tracks.append(track)

        segment = gpxpy.gpx.GPXTrackSegment()
        track.segments.append(segment)

        for pt in coords:
            lat = pt["lat"]
            lng = pt["lng"]
            time = pt.get("timestamp")

            if isinstance(time, str):
                try:
                    time = datetime.fromisoformat(time)
                except (ValueError, TypeError):
                    time = None

            if time is not None and time.tzinfo is None:
                time = time.replace(tzinfo=timezone.utc)

            elevation = pt.get("elevation") or pt.get("ele")
            track_point = gpxpy.gpx.GPXTrackPoint(
                latitude=lat,
                longitude=lng,
                elevation=float(elevation) if elevation is not None else None,
                time=time,
            )
            segment.points.append(track_point)

        return gpx.to_xml()

    @staticmethod
    def generate_gpx_waypoints(
        points: list[dict],
        name: str = "LocWarp Bookmarks",
    ) -> str:
        """Generate a GPX XML string of named waypoints from point dicts.

        Unlike :meth:`generate_gpx` (which emits a ``<trk>`` path), this emits
        standalone ``<wpt>`` elements -- the correct representation for saved
        coordinates / POIs, which are individual locations rather than a route.

        Each dict should contain ``lat`` and ``lng``; optional ``name`` and
        ``description`` are written as the waypoint's name/desc elements.
        """
        gpx = gpxpy.gpx.GPX()
        gpx.name = name

        for pt in points:
            waypoint = gpxpy.gpx.GPXWaypoint(
                latitude=pt["lat"],
                longitude=pt["lng"],
                name=pt.get("name") or None,
                description=pt.get("description") or None,
            )
            gpx.waypoints.append(waypoint)

        return gpx.to_xml()
