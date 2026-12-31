import asyncio
import json
import logging
import sys
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

# `python main.py` (and the packaged exe) run this file as `__main__`. Then
# uvicorn.run("main:app") and every `from main import app_state` in api/*
# import it a second time under the name `main`, which builds a second
# AppState: bookmarks and routes get loaded twice, and the two copies can
# drift apart. Registering this module under its import name first makes
# both names resolve to the same object.
if __name__ == "__main__":
    sys.modules.setdefault("main", sys.modules[__name__])

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from config import API_HOST, API_PORT, APP_VERSION, SETTINGS_FILE, DEFAULT_LOCATION
from core.device_manager import DeviceManager
from services.cooldown import CooldownTimer
from services.bookmarks import BookmarkManager
from services.route_store import RouteManager
from services.coord_format import CoordinateFormatter
from services.reconnect import ReconnectManager
from services.access import DEV_ORIGINS, AccessGuard, load_desktop_token
from services.pipi_mushroom import PipiMushroomClient
from services.json_safe import StorageError
from services.redact import RedactingFormatter
from services.tasks import spawn

# Configure logging — console + rotating file in ~/.locwarp/logs/
_log_fmt = "%(asctime)s [%(name)s] %(levelname)s: %(message)s"
_log_dir = Path.home() / ".locwarp" / "logs"
try:
    _log_dir.mkdir(parents=True, exist_ok=True)
    _file_handler = RotatingFileHandler(
        _log_dir / "backend.log",
        maxBytes=2 * 1024 * 1024,  # 2 MB
        backupCount=3,
        encoding="utf-8",
    )
    _file_handler.setLevel(logging.INFO)
    _handlers = [logging.StreamHandler(), _file_handler]
except Exception:
    _handlers = [logging.StreamHandler()]
for _h in _handlers:
    _h.setFormatter(RedactingFormatter(_log_fmt))
logging.basicConfig(level=logging.INFO, handlers=_handlers, force=True)
# These log every request URL, with coordinates, search text and API keys.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)
logger = logging.getLogger("locwarp")


class AppState:
    """Central application state — shared across API endpoints."""

    def __init__(self):
        self.device_manager = DeviceManager()
        # Per-udid simulation engines (group mode, max 3). The legacy
        # `simulation_engine` attribute still returns the most-recently-
        # created engine for single-device call sites that have not yet
        # been refactored.
        self.simulation_engines: dict = {}
        self._primary_udid: str | None = None
        self.cooldown_timer = CooldownTimer()
        self.bookmark_manager = BookmarkManager()
        self.route_manager = RouteManager()
        self.coord_formatter = CoordinateFormatter()
        self.reconnect_manager = None
        self._last_position = None
        # User-chosen initial map center (persisted between launches). When
        # None, the frontend falls back to a hardcoded default.
        self._initial_map_position: dict | None = None
        # Which bookmark category ids the user has expanded in the panel.
        # None = never set (first-time install); frontend applies the
        # "auto-collapse when total bookmarks > 30" rule. Empty list means
        # explicitly all-collapsed.
        self._bookmark_expanded_categories: list[str] | None = None
        # Geocode provider preference. Mirrors what the desktop UI saves to
        # its own localStorage, so /api/phone/geocode (which runs against
        # the backend, not the renderer) can honour the same choice.
        self._geocode_provider: str = "arcgis"
        self._google_geocode_key: str = ""
        self._arcgis_geocode_key: str = ""
        # WiFi tunnel keep-alive: re-push the current simulated location to
        # idle Network tunnels so iOS doesn't drop the RSD socket when the
        # phone screen turns off. Default ON; user can toggle in the panel.
        self._wifi_keepalive_enabled: bool = True
        # Mushroom map overlay (pipimushroom.com): the Cookie header from the
        # user's own logged-in browser. Never returned to the frontend.
        self._pipi_cookie: str = ""
        self._pipi_cookie_source: str | None = None  # "manual" | "extension"
        self._pipi_cookie_updated_at: int | None = None  # epoch ms
        # Set when the user clears the login. The Chrome extension would
        # otherwise push the cookie right back within a minute.
        self._pipi_sync_paused: bool = False
        # The running uvicorn server, for /api/system/shutdown.
        self.server = None
        self.pipi_client = PipiMushroomClient(on_cookie_renewed=self._on_pipi_cookie_renewed)
        self._load_settings()

    def _on_pipi_cookie_renewed(self, header: str) -> None:
        """The site renewed the login via Set-Cookie: persist it so a
        restart does not come back with the expired copy. `updated_at`
        stays; it records when the user or the extension last set it."""
        self._pipi_cookie = header
        self.save_settings()

    def _load_settings(self):
        from services.json_safe import safe_load_json
        from services.secret_store import unprotect
        data = safe_load_json(SETTINGS_FILE)
        if not isinstance(data, dict):
            return
        try:
            pos = data.get("last_position")
            if pos:
                self._last_position = pos
            fmt = data.get("coord_format")
            if fmt:
                from models.schemas import CoordinateFormat
                self.coord_formatter.format = CoordinateFormat(fmt)
            imp = data.get("initial_map_position")
            if isinstance(imp, dict) and "lat" in imp and "lng" in imp:
                self._initial_map_position = {"lat": float(imp["lat"]), "lng": float(imp["lng"])}
            bmExp = data.get("bookmark_expanded_categories")
            if isinstance(bmExp, list):
                self._bookmark_expanded_categories = [str(x) for x in bmExp]
            gp = data.get("geocode_provider")
            if isinstance(gp, str) and gp in ("arcgis", "nominatim", "photon", "google"):
                self._geocode_provider = gp
            gk = data.get("google_geocode_key")
            if isinstance(gk, str):
                self._google_geocode_key = unprotect(gk) or ""
            ak = data.get("arcgis_geocode_key")
            if isinstance(ak, str):
                self._arcgis_geocode_key = unprotect(ak) or ""
            ka = data.get("wifi_keepalive_enabled")
            if isinstance(ka, bool):
                self._wifi_keepalive_enabled = ka
            self._pipi_sync_paused = data.get("pipi_sync_paused") is True
            pc = data.get("pipi_cookie")
            pc = unprotect(pc) if isinstance(pc, str) else None
            if pc:
                self._pipi_cookie = pc
                self.pipi_client.set_cookie(pc)
                src = data.get("pipi_cookie_source")
                self._pipi_cookie_source = src if src in ("manual", "extension") else "manual"
                ts = data.get("pipi_cookie_updated_at")
                self._pipi_cookie_updated_at = int(ts) if isinstance(ts, (int, float)) else None
        except (ValueError, KeyError):
            logger.warning("Settings payload field malformed; keeping defaults", exc_info=True)

    def save_settings(self):
        from services.json_safe import safe_write_json
        from services.secret_store import protect
        data = {
            "last_position": self._last_position,
            "coord_format": self.coord_formatter.format.value,
            "initial_map_position": self._initial_map_position,
            "bookmark_expanded_categories": self._bookmark_expanded_categories,
            "geocode_provider": self._geocode_provider,
            "google_geocode_key": protect(self._google_geocode_key),
            "arcgis_geocode_key": protect(self._arcgis_geocode_key),
            "wifi_keepalive_enabled": self._wifi_keepalive_enabled,
            "pipi_cookie": protect(self._pipi_cookie),
            "pipi_cookie_source": self._pipi_cookie_source,
            "pipi_cookie_updated_at": self._pipi_cookie_updated_at,
            "pipi_sync_paused": self._pipi_sync_paused,
        }
        safe_write_json(SETTINGS_FILE, data)

    def get_initial_position(self) -> dict:
        if self._last_position:
            return self._last_position
        # Could try IP geolocation here; fallback to default
        return DEFAULT_LOCATION

    def update_last_position(self, lat: float, lng: float):
        self._last_position = {"lat": lat, "lng": lng}

    @property
    def simulation_engine(self):
        """Legacy accessor: the most-recently-created engine.
        Prefer get_engine(udid) in new code."""
        if self._primary_udid and self._primary_udid in self.simulation_engines:
            return self.simulation_engines[self._primary_udid]
        return None

    @simulation_engine.setter
    def simulation_engine(self, value):
        """Legacy setter. Only `= None` (clear all) is meaningful."""
        if value is None:
            self.simulation_engines.clear()
            self._primary_udid = None
        else:
            # Best-effort: stash under a synthetic key if udid unknown
            self.simulation_engines["__legacy__"] = value
            self._primary_udid = "__legacy__"

    def get_engine(self, udid: str | None):
        """Return the engine for *udid*, or the primary engine if udid is None."""
        if udid is None:
            return self.simulation_engine
        return self.simulation_engines.get(udid)

    async def create_engine_for_device(self, udid: str):
        """Create a SimulationEngine for the connected device.

        Idempotent: if an engine already exists for this udid, we
        reuse it instead of overwriting. The watchdog sometimes calls
        this every second (e.g. when list_devices()'s udid string
        doesn't byte-match our _connections key due to case / separator
        differences in certain pymobiledevice3 versions). Without this
        guard the re-created engine would wipe current_position back to
        None, so the user teleports successfully but any subsequent
        navigate / loop / multi-stop / random-walk raises "Cannot
        navigate: no current position" because the engine they're
        aiming at is a fresh one that never saw the teleport.
        """
        if udid in self.simulation_engines:
            logger.debug("Simulation engine already exists for %s; preserving current_position", udid)
            return
        from core.simulation_engine import SimulationEngine
        from api.websocket import broadcast

        loc_service = await self.device_manager.get_location_service(udid)
        if udid in self.simulation_engines:
            return  # another request built it while we waited

        async def event_callback(event_type: str, data: dict):
            # Always tag emissions with udid so the frontend can route per-device.
            if isinstance(data, dict) and "udid" not in data:
                data = {**data, "udid": udid}
            await broadcast(event_type, data)
            if event_type == "position_update" and "lat" in data:
                self.update_last_position(data["lat"], data["lng"])

        engine = SimulationEngine(loc_service, event_callback)
        self.simulation_engines[udid] = engine
        # Keep the existing primary on additional device connects. If no
        # primary is set (e.g. fresh install, first device), this udid
        # becomes primary. Second device plugging in no longer hijacks
        # the map view away from the first device.
        if self._primary_udid is None:
            self._primary_udid = udid

        # DO NOT push any initial location to the device on connect. The
        # engine's current_position stays None until the user explicitly
        # teleports / navigates / picks a bookmark. iPhone's real GPS is
        # left untouched by merely plugging the phone into LocWarp.
        #
        # The map UI still shows a default center (Taipei or the user's
        # `initial_map_position` setting) — that's purely a visual default
        # for the Leaflet view, not a virtual GPS coordinate.

        # Setup reconnect manager
        self.reconnect_manager = ReconnectManager(self.device_manager)

        logger.info("Simulation engine created for device %s (no initial location pushed)", udid)


app_state = AppState()


# ── Lifespan ─────────────────────────────────────────────

async def _auto_sync_new_device_to_primary(new_udid: str) -> None:
    """Align a freshly-connected second device to whatever the primary
    device is doing, so dual-device mode behaves as one unit without the
    user having to explicitly restart actions.

    Behaviour:
      * No primary yet, or primary is the same as *new_udid* → noop
      * Primary has a ``held_position`` → teleport new device there
      * Primary is running navigate / loop / multi_stop / random_walk →
        replay the same action (with the same args) on the new engine so
        both devices share the target / waypoints / seed
      * Primary is idle / paused / teleport-only → only the position
        sync happens; the user's next action will fan-out to both
    """
    import asyncio
    primary_udid = app_state._primary_udid
    if primary_udid is None or primary_udid == new_udid:
        return
    primary_eng = app_state.simulation_engines.get(primary_udid)
    new_eng = app_state.simulation_engines.get(new_udid)
    if primary_eng is None or new_eng is None:
        return

    pos = primary_eng.held_position
    if pos is None:
        # Primary hasn't been given a position yet, or was restored to its
        # real GPS — nothing to sync.
        logger.info("Auto-sync: primary %s has no position, skipping %s", primary_udid, new_udid)
        return

    # 1) Teleport the new device to match the primary's current virtual
    #    position (keeps the 'one marker' invariant in dual mode).
    epoch = new_eng._command_epoch + 1  # the number teleport() takes
    try:
        await new_eng.teleport(pos.lat, pos.lng)
        logger.info("Auto-sync: %s teleported to primary %s position (%.6f, %.6f)",
                    new_udid, primary_udid, pos.lat, pos.lng)
    except Exception:
        logger.exception("Auto-sync: teleport failed for %s", new_udid)
        return

    # 2) If the primary is running a dynamic sim, attach the new device
    #    as a position-follower instead of replaying the sim from scratch.
    #    Why not replay: each sim mode restarts at its own "beginning"
    #      * loop:      _move_along_route emits coords[0] first → iPhone
    #                   teleports back to waypoint[0] before walking
    #      * multi_stop: routes from current pos back to waypoint[0]
    #                   first if >50m away → iPhone walks back to start
    #      * random_walk: rng resets at walk_count=0 → iPhone walks the
    #                   first random destination from scratch
    #    All three desync the rejoining iPhone from the surviving one and
    #    show up on Google Maps as the rejoining phone going back to the
    #    route's beginning. Following primary's positions instead keeps
    #    both iPhones perfectly in sync.
    if not primary_eng.busy:
        return
    if new_eng._command_epoch != epoch:
        logger.info("Auto-sync: %s got a command of its own meanwhile, not following", new_udid)
        return

    logger.info("Auto-sync: attaching %s as position-follower of primary %s", new_udid, primary_udid)
    _start_following(new_udid, primary_udid)


def _start_following(follower_udid: str, primary_udid: str) -> None:
    """Make one device mirror another. The task lives on the follower's
    engine: any command aimed at that device cancels it, so a restore or a
    stop is not undone by the next mirrored position."""
    eng = app_state.simulation_engines.get(follower_udid)
    if eng is None:
        return
    if eng.follow_task is not None:
        eng.follow_task.cancel()
    eng.follow_task = asyncio.create_task(_follow_primary_positions(follower_udid, primary_udid))


async def _follow_primary_positions(follower_udid: str, primary_udid: str) -> None:
    """Mirror the primary engine's held position onto the follower device,
    until the primary changes or either engine goes away. Commands to the
    follower cancel the task (see _start_following)."""
    poll_interval = 0.5  # 500ms: the primary's own updates run ~1 Hz
    follower_eng = app_state.simulation_engines.get(follower_udid)
    last_pushed = None
    while True:
        if app_state._primary_udid != primary_udid:
            logger.info("Follower %s: primary changed (%s → %s), stopping follow",
                        follower_udid, primary_udid, app_state._primary_udid)
            return
        if follower_eng is None or app_state.simulation_engines.get(follower_udid) is not follower_eng:
            logger.info("Follower %s: engine gone, stopping follow", follower_udid)
            return
        primary_eng = app_state.simulation_engines.get(primary_udid)
        if primary_eng is None:
            logger.info("Follower %s: primary engine gone, stopping follow", follower_udid)
            return

        # None once the primary is back on its real GPS: nothing to mirror.
        pos = primary_eng.held_position
        if pos is not None and (pos.lat, pos.lng) != last_pushed:
            try:
                await follower_eng._set_position(pos.lat, pos.lng)
                last_pushed = (pos.lat, pos.lng)
            except Exception:
                logger.debug("Follower %s: _set_position failed", follower_udid, exc_info=True)
        await asyncio.sleep(poll_interval)


async def _usbmux_presence_watchdog():
    """Poll usbmuxd every 2 s for both directions:

    * **Disappearance** — a UDID present in DeviceManager._connections that
      drops off the usbmux list for 2 consecutive polls is treated as USB
      unplug: disconnect, clear simulation_engine, broadcast device_disconnected.
    * **Appearance** — a USB device showing up while we have no active
      connection triggers an auto-connect + engine rebuild, broadcasting
      device_reconnected when it succeeds. Failed attempts are throttled
      (min 5 s between retries per UDID) so we don't spam connect() while
      the device is still in the "Trust this computer?" dialog.

    WiFi (Network) devices are skipped on both sides — those are covered by
    the WiFi tunnel watchdog. Consecutive-miss debouncing protects against
    usbmuxd re-enumeration hiccups.
    """
    import asyncio
    import time
    from pymobiledevice3.usbmux import list_devices
    from api.websocket import broadcast

    miss_counts: dict[str, int] = {}
    miss_threshold = 3
    last_reconnect_attempt: dict[str, float] = {}
    # Per-udid consecutive failure count. Drives exponential backoff so a
    # device that consistently fails to connect (Trust pending, Windows
    # firewall blocking the RSD loopback, no admin rights, dead USB cable)
    # doesn't get hammered every 5 seconds for the rest of the session and
    # spam the log with hundreds of identical tracebacks. Reset on success
    # OR on disappearance (the user re-plugged after fixing whatever).
    reconnect_failure_count: dict[str, int] = {}
    reconnect_cooldown_base = 5.0  # seconds for first retry
    reconnect_cooldown_max = 300.0  # cap at 5 minutes per UDID

    while True:
        await asyncio.sleep(1.0)
        try:
            dm = app_state.device_manager
            # Build two views: the ORIGINAL-case serials (needed for
            # downstream look-ups into dm._connections /
            # app_state.simulation_engines that use whatever case was
            # originally stored) and a LOWERCASE set used only for the
            # present_usb - connected set difference. Some pymobiledevice3
            # versions return list_devices()'s serial in different casing
            # from what connect() stores, which previously made every
            # tick look like "new device detected" and triggered a
            # (pre-idempotency-fix) engine recreation that wiped the
            # user's teleported current_position.
            connected_original: dict[str, str] = {}  # lowercase → original
            for udid, conn in dm._connections.items():
                if getattr(conn, "connection_type", "USB") == "USB":
                    connected_original[udid.lower()] = udid
            connected = set(connected_original.keys())
            # Every connected device, WiFi included: a phone that is on WiFi
            # and also plugged in must not look new on every tick.
            connected_any = {udid.lower() for udid in dm._connections}

            try:
                raw = await list_devices()
            except Exception:
                logger.debug("usbmux list_devices failed in watchdog", exc_info=True)
                continue
            present_usb_original: dict[str, str] = {}  # lowercase → original
            for r in raw:
                if getattr(r, "connection_type", "USB") == "USB":
                    present_usb_original[r.serial.lower()] = r.serial
            present_usb = set(present_usb_original.keys())

            # --- Disappearance detection ---
            # connected / present_usb are lowercase for set math; map
            # back to original-case when touching simulation_engines /
            # _connections so whichever case was stored in those maps
            # is what we use for look-ups.
            lost_now: list[str] = []
            for udid_lc in connected:
                if udid_lc in present_usb:
                    miss_counts.pop(udid_lc, None)
                else:
                    miss_counts[udid_lc] = miss_counts.get(udid_lc, 0) + 1
                    if miss_counts[udid_lc] >= miss_threshold:
                        lost_now.append(connected_original[udid_lc])

            if lost_now:
                logger.warning("usbmux watchdog: device(s) gone → %s", lost_now)
                # If the leader is among the lost devices, capture its
                # snapshot BEFORE we cancel its task so we can hand the
                # in-flight sim off to whichever follower we promote.
                leader_lost = app_state._primary_udid in lost_now
                handoff_snapshot: dict | None = None
                if leader_lost:
                    leader_eng = app_state.simulation_engines.get(app_state._primary_udid)
                    if leader_eng is not None:
                        try:
                            handoff_snapshot = leader_eng.capture_resumable_snapshot()
                            if handoff_snapshot:
                                logger.info(
                                    "watchdog: captured handoff snapshot from leader %s (kind=%s, segment=%d)",
                                    app_state._primary_udid,
                                    handoff_snapshot.get("kind"),
                                    handoff_snapshot.get("segment_index", 0),
                                )
                        except Exception:
                            logger.exception("watchdog: capture_resumable_snapshot failed")

                for udid in lost_now:
                    miss_counts.pop(udid, None)
                    # Signal any simulation in flight (random-walk / loop /
                    # multi-stop) to exit its inner loop cleanly. Without
                    # this, the handler would keep trying to push positions
                    # through the now-dead DVT channel, silently log fake
                    # 'arrived at destination' events, and leave a zombie
                    # task running against a stale engine reference.
                    old_eng = app_state.simulation_engines.get(udid)
                    if old_eng is not None:
                        try:
                            await old_eng.abandon()
                        except Exception:
                            logger.debug("watchdog: failed to stop old engine %s", udid, exc_info=True)
                    try:
                        await dm.disconnect(udid)
                    except Exception:
                        logger.exception("watchdog: disconnect failed for %s", udid)
                    # Only remove the lost device's engine. The legacy setter
                    # `simulation_engine = None` wipes *all* engines, which
                    # destroys the surviving device's engine in dual mode.
                    app_state.simulation_engines.pop(udid, None)
                    if app_state._primary_udid == udid:
                        remaining = next(iter(app_state.simulation_engines.keys()), None)
                        app_state._primary_udid = remaining

                # Promote: if the leader was among the lost AND there's
                # a successor still connected AND we captured a usable
                # snapshot, kick off resume_from_snapshot on the new
                # leader so the simulation continues seamlessly from the
                # exact segment / lap / walk-count the old leader had
                # reached. Other surviving devices then re-attach as
                # followers of the new leader (their old follower task,
                # if any, self-terminates on _primary_udid change).
                new_leader = app_state._primary_udid
                if leader_lost and new_leader and handoff_snapshot:
                    new_leader_eng = app_state.simulation_engines.get(new_leader)
                    if new_leader_eng is not None:
                        logger.info(
                            "watchdog: promoting %s to leader, resuming sim from snapshot",
                            new_leader,
                        )
                        # Also ends the new leader's own following.
                        spawn(new_leader_eng.resume_from_snapshot(handoff_snapshot))
                        # Re-attach any remaining devices (besides the
                        # new leader) as followers of the new leader.
                        for other_udid in list(app_state.simulation_engines):
                            if other_udid != new_leader:
                                _start_following(other_udid, new_leader)

                try:
                    await broadcast("device_disconnected", {
                        "udids": lost_now,
                        "reason": "usb_unplugged",
                        # Remaining connected count AFTER cleanup. Frontend
                        # suppresses the full-screen banner when > 0 since
                        # the other device(s) are still usable; only the
                        # affected chip in the sidebar needs updating.
                        "remaining_count": len(dm._connections),
                    })
                except Exception:
                    logger.exception("watchdog: broadcast (disconnected) failed")
                continue  # skip appearance logic this tick

            # --- Appearance (auto-connect up to MAX_DEVICES, group mode) ---
            # Auto-connect any USB device not yet connected, up to the multi-
            # device cap. The user environment is assumed to only ever have
            # their own iPhones plugged in.
            from api.device import MAX_DEVICES
            # Reset backoff for any UDID that just disappeared from usbmux:
            # the next time it shows up (re-plug) we want to try immediately,
            # not at the previous slot's accumulated cooldown.
            present_serials = set(present_usb_original.values())
            for u in [u for u in last_reconnect_attempt if u not in present_serials]:
                reconnect_failure_count.pop(u, None)
                last_reconnect_attempt.pop(u, None)

            new_udids_lc = present_usb - connected_any
            if not new_udids_lc or len(dm._connections) >= MAX_DEVICES:
                continue
            # Map back to the original-case serials from list_devices so
            # downstream dm.connect() sees the format pymobiledevice3
            # itself expects.
            new_udids = [present_usb_original[lc] for lc in new_udids_lc]

            now = time.monotonic()
            for udid in new_udids:
                if len(dm._connections) >= MAX_DEVICES:
                    break
                fail_count = reconnect_failure_count.get(udid, 0)
                # 5s, 10s, 20s, 40s, 80s, 160s, 300s, 300s ...
                cooldown = min(
                    reconnect_cooldown_base * (2 ** fail_count),
                    reconnect_cooldown_max,
                )
                last = last_reconnect_attempt.get(udid, 0.0)
                if now - last < cooldown:
                    continue
                last_reconnect_attempt[udid] = now
                logger.info(
                    "usbmux watchdog: new USB device %s detected, auto-connecting (fail_count=%d, cooldown=%.0fs)",
                    udid, fail_count, cooldown,
                )
                try:
                    await dm.connect(udid)
                    await app_state.create_engine_for_device(udid)
                    # Broadcast device_connected so the frontend chip row updates.
                    try:
                        devs = await dm.discover_devices()
                        info = next((d for d in devs if d.udid == udid), None)
                        await broadcast("device_connected", {
                            "udid": udid,
                            "name": info.name if info else "",
                            "ios_version": info.ios_version if info else "",
                            "connection_type": info.connection_type if info else "USB",
                        })
                    except Exception:
                        logger.exception("watchdog: broadcast (connected) failed")
                    logger.info("Auto-connect succeeded for %s", udid)
                    last_reconnect_attempt.pop(udid, None)
                    reconnect_failure_count.pop(udid, None)

                    # Auto-sync the new device to the primary device: if the
                    # primary has a virtual position set, teleport the new
                    # device there; if the primary is running a dynamic
                    # simulation (navigate / loop / multi_stop / random_walk),
                    # also replay that action on the new device so both move
                    # together. Dual-device group mode semantics: one marker,
                    # two phones in lockstep.
                    try:
                        await _auto_sync_new_device_to_primary(udid)
                    except Exception:
                        logger.exception("Auto-sync of new device %s to primary failed", udid)
                except Exception:
                    reconnect_failure_count[udid] = fail_count + 1
                    next_cooldown = min(
                        reconnect_cooldown_base * (2 ** (fail_count + 1)),
                        reconnect_cooldown_max,
                    )
                    # Drop full traceback after the first 3 failures so the
                    # log doesn't fill with identical stacks. Cause is always
                    # the same: Trust pending, no admin rights, or firewall
                    # blocking the RSD loopback handshake.
                    log_with_trace = fail_count < 3
                    logger.warning(
                        "Auto-connect for %s failed (attempt %d, will retry in %.0fs): likely Trust pending / no admin / firewall",
                        udid, fail_count + 1, next_cooldown,
                        exc_info=log_with_trace,
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("usbmux watchdog iteration crashed; continuing")


async def _wifi_tunnel_keepalive():
    """Keep idle WiFi tunnels alive across phone screen-off.

    During active navigation the engine pushes coordinates every cycle,
    which is exactly why a moving WiFi tunnel survives the screen turning
    off while an idle one drops within seconds. This loop mirrors that
    traffic: every KEEPALIVE_INTERVAL it re-pushes the current simulated
    location for each Network-connected device whose engine is idle. The
    re-push doubles as keeping the fake location pinned. Active sims are
    skipped (they already generate traffic). Toggleable via settings —
    issue #33."""
    import asyncio
    from models.schemas import SimulationState
    KEEPALIVE_INTERVAL = 1.0
    # States where the engine is NOT actively pushing on its own, so the
    # socket would otherwise go quiet and iOS could reap it.
    IDLE_STATES = {SimulationState.IDLE, SimulationState.PAUSED}
    while True:
        try:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            if not app_state._wifi_keepalive_enabled:
                continue
            dm = app_state.device_manager
            for udid, conn in list(dm._connections.items()):
                if getattr(conn, "connection_type", "USB") != "Network":
                    continue
                eng = app_state.simulation_engines.get(udid)
                if eng is None or eng.state not in IDLE_STATES:
                    continue
                try:
                    await eng.repush_position()
                except Exception:
                    logger.debug(
                        "WiFi keepalive re-push failed for %s", udid, exc_info=True,
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("WiFi keepalive loop iteration error", exc_info=True)


def _install_windows_connreset_filter() -> None:
    """Drop the harmless WinError 10054 traceback on Windows.

    ProactorEventLoop logs "Exception in callback
    _ProactorBasePipeTransport._call_connection_lost()" with
    ConnectionResetError whenever a client drops a TCP connection abruptly
    (a page reload, Electron quitting, a phone leaving the Wi-Fi). The peer
    is already gone and there is nothing to handle. Only that exact case is
    dropped; everything else goes to the previous handler."""
    if sys.platform != "win32":
        return
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()

    def _handler(loop: asyncio.AbstractEventLoop, context: dict) -> None:
        if (
            isinstance(context.get("exception"), ConnectionResetError)
            and "_call_connection_lost" in context.get("message", "")
        ):
            return
        if previous is not None:
            previous(loop, context)
        else:
            loop.default_exception_handler(context)

    loop.set_exception_handler(_handler)


# The site's login lasts about 15 minutes and is extended each time it is
# used. Left alone (layer off, map zoomed out, user doing something else)
# it simply runs out, and the user has to log in on the site again. One
# small authenticated request every few minutes keeps it alive for as long
# as LocWarp is running.
PIPI_KEEPALIVE_EVERY = 5 * 60.0


async def _pipi_login_keepalive():
    from services.pipi_mushroom import PipiError
    import time as _time
    client = app_state.pipi_client
    first = True
    while True:
        # Soon after start: find out whether the stored login still works,
        # so a dead one is reported (and replaced by the extension) before
        # the user opens the layer.
        await asyncio.sleep(10.0 if first else 60.0)
        first = False
        try:
            if not client.configured or client.login_ok is False:
                continue
            last = client.last_ok_at
            if last is not None and _time.monotonic() - last < PIPI_KEEPALIVE_EVERY:
                continue
            await client.check_login()
        except PipiError:
            pass  # recorded on the client; rate limits and outages just wait
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("pipi keepalive iteration failed", exc_info=True)


async def _ensure_firewall_for_mdns():
    """Make sure Windows Firewall lets mDNS replies reach this exe.

    WiFi discovery finds nothing when it does not, and the only rules there
    used to be came from Windows' first-run prompt (see services.firewall).
    Packaged build only: in development the exe is the shared python.exe.
    """
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    from services import firewall
    try:
        status = await asyncio.to_thread(firewall.ensure_mdns_allowed)
        logger.info("Firewall check for WiFi discovery: %s", status)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("Firewall check for WiFi discovery failed", exc_info=True)


@asynccontextmanager
async def lifespan(application: FastAPI):
    import asyncio
    # ── Startup ──
    _install_windows_connreset_filter()
    logger.info("LocWarp starting — scanning for devices…")
    try:
        devices = await app_state.device_manager.discover_devices()
        if devices:
            target = devices[0]
            logger.info("Found device %s (%s), auto-connecting…", target.name, target.udid)
            await app_state.device_manager.connect(target.udid)
            await app_state.create_engine_for_device(target.udid)
            logger.info("Auto-connected to %s", target.udid)
        else:
            logger.info("No iOS devices found on startup")
    except Exception:
        logger.exception("Auto-connect on startup failed (device may need manual connect)")

    watchdog_task = asyncio.create_task(_usbmux_presence_watchdog())
    keepalive_task = asyncio.create_task(_wifi_tunnel_keepalive())
    pipi_keepalive_task = asyncio.create_task(_pipi_login_keepalive())
    firewall_task = asyncio.create_task(_ensure_firewall_for_mdns())

    yield

    # ── Shutdown ──
    watchdog_task.cancel()
    keepalive_task.cancel()
    pipi_keepalive_task.cancel()
    firewall_task.cancel()
    for _t in (watchdog_task, keepalive_task):
        try:
            await _t
        except (asyncio.CancelledError, Exception):
            pass

    app_state.save_settings()
    await app_state.pipi_client.aclose()
    await app_state.device_manager.disconnect_all()
    logger.info("LocWarp shut down")


# ── FastAPI app ───────────────────────────────────────────

_docs = {} if not getattr(sys, "frozen", False) else {
    "docs_url": None, "redoc_url": None, "openapi_url": None,
}
app = FastAPI(title="LocWarp", version=APP_VERSION, description="iOS Virtual Location Simulator",
              lifespan=lifespan, **_docs)

app.add_middleware(AccessGuard, token=load_desktop_token())
# Added last, so it runs first and answers preflights, which cannot carry
# the desktop token. "null" is the packaged UI (file://); that origin alone
# grants nothing, AccessGuard still wants the token.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["null", *DEV_ORIGINS],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)

# Register routers
from api.device import router as device_router
from api.wifi_diagnose import router as wifi_diagnose_router
from api.location import router as location_router
from api.route import router as route_router
from api.geocode import router as geocode_router
from api.bookmarks import router as bookmarks_router
from api.recent import router as recent_router
from api.websocket import router as ws_router
from api.system import router as system_router
from api.phone_control import router as phone_router
from api.pipi import router as pipi_router

# Before device_router: its /{udid}/... routes are generic.
app.include_router(wifi_diagnose_router)
app.include_router(device_router)
app.include_router(location_router)
app.include_router(route_router)
app.include_router(geocode_router)
app.include_router(system_router)
app.include_router(bookmarks_router)
app.include_router(recent_router)
app.include_router(ws_router)
app.include_router(phone_router)
app.include_router(pipi_router)


@app.exception_handler(StorageError)
async def _storage_error(_request, exc: StorageError):
    logger.error("Saving failed: %s", exc)
    return JSONResponse(status_code=500, content={"detail": {
        "code": "save_failed",
        "message": "變更沒有存進硬碟,請確認磁碟空間與 .locwarp 資料夾的權限",
    }})


@app.get("/")
async def root():
    return {
        "name": "LocWarp",
        "version": APP_VERSION,
        "status": "running",
        "initial_position": app_state.get_initial_position(),
    }



def _end_stale_backend() -> None:
    """Free the port from a backend left behind by a crashed LocWarp. It
    holds another launch's token, so the UI could not talk to it. Only a
    process running this very exe is ended; Electron allows one LocWarp at a
    time, so it cannot belong to another window."""
    if not getattr(sys, "frozen", False):
        return
    import os
    import psutil
    own = os.path.normcase(os.path.abspath(sys.executable))
    try:
        pids = {c.pid for c in psutil.net_connections("tcp")
                if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == API_PORT and c.pid}
    except Exception:
        logger.warning("Could not check who is using port %d", API_PORT, exc_info=True)
        return
    for pid in pids - {os.getpid()}:
        try:
            proc = psutil.Process(pid)
            if os.path.normcase(proc.exe()) != own:
                logger.error("Port %d is used by another program: %s", API_PORT, proc.name())
                continue
            logger.warning("Ending a leftover LocWarp backend (pid %d)", pid)
            proc.kill()
            proc.wait(5)
        except psutil.Error:
            logger.warning("Could not end the leftover backend (pid %d)", pid, exc_info=True)


if __name__ == "__main__":
    _end_stale_backend()
    # log_config=None: uvicorn's lines, access log included, go through the
    # handlers above and therefore through the credential filter.
    app_state.server = uvicorn.Server(uvicorn.Config(
        app, host=API_HOST, port=API_PORT, access_log=True, log_config=None,
        # The UI's WebSocket never closes by itself.
        timeout_graceful_shutdown=2,
    ))
    app_state.server.run()
