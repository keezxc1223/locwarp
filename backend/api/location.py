from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from services.location_service import DeviceLostError
from services.tasks import spawn

from models.schemas import (
    MovementMode,
    TeleportRequest,
    NavigateRequest,
    LoopRequest,
    MultiStopRequest,
    FlowerRequest,
    RandomWalkRequest,
    JoystickStartRequest,
    GoldDittoCycleRequest,
    SimulationState,
    SimulationStatus,
    Coordinate,
    CooldownSettings,
    CooldownStatus,
    CoordFormatRequest,
    CoordinateFormat,
)

router = APIRouter(prefix="/api/location", tags=["location"])


async def _engine(udid: str | None = None):
    """Return the active SimulationEngine for *udid* (or the primary one if
    unspecified), lazily rebuilding when the slot is empty. On the first
    attempt we just rebuild the engine; if that fails we force a full
    disconnect + reconnect + engine rebuild (covers the common iOS 17+ case
    where the RSD tunnel is alive but the DVT channel has silently gone stale)."""
    from main import app_state
    import logging as _logging
    _log = _logging.getLogger("locwarp")

    # Direct hit on the requested udid.
    if udid is not None:
        eng = app_state.get_engine(udid)
        if eng is not None:
            return eng

    if udid is None and app_state.simulation_engine is not None:
        return app_state.simulation_engine

    dm = app_state.device_manager

    # Pick a target UDID — requested udid first, then already-connected, then any discoverable device.
    target_udid = udid or next(iter(dm._connections.keys()), None)
    if target_udid is None:
        import asyncio as _asyncio
        for attempt in range(10):
            try:
                discovered = await dm.discover_devices()
                if discovered:
                    target_udid = discovered[0].udid
                    if attempt > 0:
                        _log.info("discover_devices returned device on attempt %d", attempt + 1)
                    break
            except Exception:
                _log.exception("discover_devices failed during lazy rebuild (attempt %d)", attempt + 1)
            await _asyncio.sleep(1.0)

    if target_udid is None:
        raise HTTPException(
            status_code=400,
            detail={"code": "no_device", "message": "尚未連接任何 iOS 裝置,請先透過 USB 連線"},
        )

    # Attempt 1: rebuild engine on top of existing connection
    _log.info("simulation_engine missing; attempt 1 (rebuild) for %s", target_udid)
    try:
        await app_state.create_engine_for_device(target_udid)
        # This device's engine, never the primary's: in group mode the
        # command would otherwise move a different phone.
        eng = app_state.get_engine(target_udid)
        if eng is not None:
            _log.info("Engine rebuild succeeded on attempt 1")
            return eng
    except Exception:
        _log.exception("Engine rebuild (attempt 1) failed for %s", target_udid)

    # Attempt 2: hard reset — disconnect + reconnect + rebuild
    _log.info("attempt 2 (hard reset) for %s", target_udid)
    try:
        try:
            await dm.disconnect(target_udid)
        except Exception:
            _log.warning("disconnect during hard reset failed; proceeding", exc_info=True)
        await dm.connect(target_udid)
        await app_state.create_engine_for_device(target_udid)
        eng = app_state.get_engine(target_udid)
        if eng is not None:
            _log.info("Engine rebuild succeeded on attempt 2")
            return eng
    except Exception:
        _log.exception("Engine rebuild (attempt 2, hard reset) failed for %s", target_udid)

    raise HTTPException(
        status_code=400,
        detail={
            "code": "no_device",
            "message": "裝置連線已失效,請嘗試重新插拔 USB 或重新啟動 LocWarp(詳見 ~/.locwarp/logs/backend.log)",
        },
    )


def _existing_engine(udid: str | None):
    """The engine for *udid* (or the primary one), or None. For calls that
    make no sense without a device and must not start connecting to one."""
    from main import app_state
    return app_state.get_engine(udid)


_DEVICE_LOST_REASON_MESSAGES: dict[str, str] = {
    DeviceLostError.REASON_TUNNEL_DEAD: (
        "WiFi 連線中斷,請確認手機 WiFi 與電腦同網段、解鎖手機後再試"
    ),
    DeviceLostError.REASON_LOCKDOWN_DEAD: (
        "裝置回應停止,請解鎖手機螢幕後再試"
    ),
    DeviceLostError.REASON_DDI_MISSING: (
        "Developer Disk Image 未掛載,請重新插拔 USB 或重新啟動裝置"
    ),
    DeviceLostError.REASON_USB_GONE: (
        "USB 已拔除,請重新插上後再操作"
    ),
    DeviceLostError.REASON_UNKNOWN: (
        "裝置連線中斷(USB 拔除或 Tunnel 死亡),請重新插上 USB 後再操作"
    ),
}


def _device_lost_message(exc: Exception) -> tuple[str, str]:
    """Map a DeviceLostError (or wrapped) to a (reason, message) tuple."""
    cause: Exception | None = exc
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, DeviceLostError):
            reason = getattr(cause, "reason", DeviceLostError.REASON_UNKNOWN) or DeviceLostError.REASON_UNKNOWN
            return reason, _DEVICE_LOST_REASON_MESSAGES.get(
                reason, _DEVICE_LOST_REASON_MESSAGES[DeviceLostError.REASON_UNKNOWN],
            )
        cause = cause.__cause__
    return (
        DeviceLostError.REASON_UNKNOWN,
        _DEVICE_LOST_REASON_MESSAGES[DeviceLostError.REASON_UNKNOWN],
    )


async def _try_with_recovery_retry(udid: str | None, op):
    """Run *op* (a 0-arg async callable). On DeviceLostError, attempt
    one ``device_manager.full_reconnect(udid)``; if that succeeds, retry
    *op* once. Caller is responsible for re-resolving the engine inside
    *op* (full_reconnect rebuilds it, so a captured reference is stale).

    This is the (B) safety net — last-chance recovery on top of the (A)
    factory-driven _reconnect inside the location service. Most failures
    are caught by (A); (B) only matters when the WiFi tunnel watchdog has
    already given up, or USB really did blip and re-enumerate.
    """
    try:
        return await op()
    except DeviceLostError:
        if not udid:
            raise
        from main import app_state
        import logging as _logging
        _log = _logging.getLogger("locwarp")
        _log.warning(
            "DeviceLostError on %s; attempting full_reconnect safety-net retry", udid,
        )
        try:
            recovered = await app_state.device_manager.full_reconnect(udid)
        except Exception:
            _log.exception("full_reconnect raised during safety-net retry")
            recovered = False
        if not recovered:
            _log.warning("full_reconnect failed for %s; surfacing original error", udid)
            raise
        _log.info("full_reconnect succeeded for %s; retrying op once", udid)
        return await op()


async def _handle_device_lost(exc: Exception, udid: str | None = None) -> "HTTPException":
    """Clean up after a DeviceLostError for the SPECIFIC udid that failed.

    Previous behaviour disconnected every currently-connected device, which
    was a dual-device mode bug: unplug A while B is fine → B also gets
    torn down. Now the caller passes the udid of the failing action and
    only that device is cleaned up. When udid is None (legacy callers not
    yet updated), we fall back to disconnecting all as before to preserve
    behaviour, but log a warning.
    """
    from main import app_state
    from api.websocket import broadcast
    import logging as _logging
    _log = _logging.getLogger("locwarp")

    dm = app_state.device_manager
    if udid is not None:
        lost_udids = [udid] if udid in dm._connections else []
        if not lost_udids:
            _log.info("device_lost: udid %s no longer in _connections; nothing to clean", udid)
    else:
        _log.warning("device_lost called without udid; falling back to clearing all devices")
        lost_udids = list(dm._connections.keys())

    for u in lost_udids:
        # Stop any in-flight simulation on THIS engine so random-walk /
        # loop / multi-stop handlers exit cleanly instead of flooding a
        # dead DVT channel with push attempts.
        old_eng = app_state.simulation_engines.get(u)
        if old_eng is not None:
            try:
                await old_eng.abandon()
            except Exception:
                _log.debug("device_lost: failed to stop old engine %s", u, exc_info=True)
        try:
            await dm.disconnect(u)
            _log.info("device_lost cleanup: disconnected %s", u)
        except Exception:
            _log.exception("device_lost cleanup: disconnect failed for %s", u)
        # Only remove this udid's engine; the legacy `= None` setter clears
        # every engine (bad for dual mode).
        app_state.simulation_engines.pop(u, None)
        if app_state._primary_udid == u:
            remaining = next(iter(app_state.simulation_engines.keys()), None)
            app_state._primary_udid = remaining

    try:
        await broadcast("device_disconnected", {
            "udids": lost_udids,
            "reason": "device_lost",
            "error": str(exc),
            "remaining_count": len(dm._connections),
        })
    except Exception:
        _log.exception("Failed to broadcast device_disconnected")

    reason, message = _device_lost_message(exc)
    return HTTPException(
        status_code=503,
        detail={
            "code": "device_lost",
            "reason": reason,
            "message": message,
        },
    )


def _cooldown():
    from main import app_state
    return app_state.cooldown_timer


def _coord_fmt():
    from main import app_state
    return app_state.coord_formatter


# ── Simulation modes ─────────────────────────────────────

class ApplySpeedRequest(BaseModel):
    mode: MovementMode = MovementMode.WALKING
    speed_kmh: float | None = None
    speed_min_kmh: float | None = None
    speed_max_kmh: float | None = None
    udid: str | None = None
    seed: int | None = None


@router.post("/apply-speed")
async def apply_speed(req: ApplySpeedRequest):
    """Hot-swap the active navigation's speed profile. The current
    _move_along_route loop re-interpolates from the current position
    with the new speed; already-completed progress is kept."""
    import random
    from config import resolve_speed_profile
    engine = await _engine(req.udid)
    profile = resolve_speed_profile(
        req.mode.value,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh,
        speed_max_kmh=req.speed_max_kmh,
        rng=random.Random(req.seed) if req.seed is not None else None,
    )
    swapped = engine.apply_speed(profile)
    if not swapped:
        raise HTTPException(
            status_code=400,
            detail={"code": "no_active_route",
                    "message": "目前沒有進行中的路線,無法套用新速度"},
        )
    return {"status": "applied", "speed_mps": profile["speed_mps"]}


@router.post("/teleport")
async def teleport(req: TeleportRequest):
    engine = await _engine(req.udid)
    cooldown = _cooldown()

    # Group mode (2+ engines): bypass cooldown entirely. The UI also locks the
    # toggle off, but the saved cooldown_enabled value is preserved so single-
    # device mode restores the user's preference automatically.
    from main import app_state as _app_state
    dual_mode = len(_app_state.simulation_engines) >= 2

    # Enforce cooldown server-side: if enabled and currently active,
    # refuse the teleport so API clients cannot bypass the UI guard.
    if not dual_mode and cooldown.enabled and cooldown.is_active and cooldown.remaining > 0:
        raise HTTPException(
            status_code=429,
            detail={
                "code": "cooldown_active",
                "message": f"冷卻中,還需等待 {int(cooldown.remaining)} 秒",
                "remaining_seconds": cooldown.remaining,
            },
        )

    old_pos = engine.current_position
    # Resolve which udid this action was targeting so device_lost cleanup
    # can be scoped to JUST that device in dual-device mode.
    action_udid = getattr(req, "udid", None) or _app_state._primary_udid

    # The op closure re-resolves the engine each call: full_reconnect
    # rebuilds it, so a captured reference would point at the dead one.
    async def _do_teleport():
        eng = await _engine(action_udid)
        await eng.teleport(req.lat, req.lng)

    try:
        await _try_with_recovery_retry(action_udid, _do_teleport)
    except HTTPException:
        raise
    except DeviceLostError as e:
        raise (await _handle_device_lost(e, action_udid))
    except Exception as e:
        import traceback, logging
        logging.getLogger("locwarp").error("Teleport failed:\n%s", traceback.format_exc())
        # Also inspect the cause — nested DeviceLostError (e.g. re-raised from
        # the simulation engine retry loop) should still trigger cleanup.
        cause = e
        while cause is not None:
            if isinstance(cause, DeviceLostError):
                raise (await _handle_device_lost(cause, action_udid))
            cause = cause.__cause__
        raise HTTPException(status_code=500, detail=str(e))

    # Start cooldown if enabled and there was a previous position.
    # Skipped in dual mode for the same reason the check above is skipped.
    if old_pos and cooldown.enabled and not dual_mode:
        await cooldown.start(old_pos.lat, old_pos.lng, req.lat, req.lng)

    return {"status": "ok", "lat": req.lat, "lng": req.lng}


@router.post("/navigate")
async def navigate(req: NavigateRequest):
    engine = await _engine(req.udid)
    engine._sync_seed = req.seed
    spawn(engine.navigate(
        Coordinate(lat=req.lat, lng=req.lng), req.mode,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh, speed_max_kmh=req.speed_max_kmh,
        straight_line=req.straight_line,
        route_engine=req.route_engine,
    ))
    return {"status": "started", "destination": {"lat": req.lat, "lng": req.lng}, "mode": req.mode}


@router.post("/loop")
async def loop(req: LoopRequest):
    engine = await _engine(req.udid)
    engine._sync_seed = req.seed
    spawn(engine.start_loop(
        req.waypoints, req.mode,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh, speed_max_kmh=req.speed_max_kmh,
        pause_enabled=req.pause_enabled, pause_min=req.pause_min, pause_max=req.pause_max,
        straight_line=req.straight_line,
        route_engine=req.route_engine,
        lap_count=req.lap_count,
        jump_mode=req.jump_mode, jump_pre_delay=req.jump_pre_delay, jump_post_delay=req.jump_post_delay,
    ))
    return {"status": "started", "waypoints": len(req.waypoints), "mode": req.mode}


@router.post("/multistop")
async def multi_stop(req: MultiStopRequest):
    engine = await _engine(req.udid)
    engine._sync_seed = req.seed
    spawn(engine.multi_stop(
        req.waypoints, req.mode, req.stop_duration, req.loop,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh, speed_max_kmh=req.speed_max_kmh,
        pause_enabled=req.pause_enabled, pause_min=req.pause_min, pause_max=req.pause_max,
        straight_line=req.straight_line,
        route_engine=req.route_engine,
        jump_mode=req.jump_mode, jump_pre_delay=req.jump_pre_delay, jump_post_delay=req.jump_post_delay,
    ))
    return {"status": "started", "stops": len(req.waypoints), "mode": req.mode}


@router.post("/flower")
async def flower(req: FlowerRequest):
    engine = await _engine(req.udid)
    engine._sync_seed = req.seed
    spawn(engine.flower(
        req.waypoints, req.mode,
        radius_m=req.radius_m, segments=req.segments,
        circles=req.circles, rounds=req.rounds,
        pre_wait=req.pre_wait, post_wait=req.post_wait,
        teleport=req.teleport,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh, speed_max_kmh=req.speed_max_kmh,
        straight_line=req.straight_line,
        route_engine=req.route_engine,
    ))
    return {"status": "started", "flowers": len(req.waypoints), "mode": req.mode}


class InsertWaypointRequest(BaseModel):
    after_index: int
    lat: float
    lng: float
    udid: str | None = None


@router.post("/insert_waypoint")
async def insert_waypoint(req: InsertWaypointRequest):
    """Insert a new waypoint into the running multi-stop / loop route at
    after_index+1 without requiring the user to Stop+Start. See
    SimulationEngine.live_insert_waypoint for the splice / resume contract."""
    engine = await _engine(req.udid)
    try:
        result = await engine.live_insert_waypoint(req.after_index, req.lat, req.lng)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return result


@router.post("/randomwalk")
async def random_walk(req: RandomWalkRequest):
    engine = await _engine(req.udid)
    spawn(engine.random_walk(
        req.center, req.radius_m, req.mode,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh, speed_max_kmh=req.speed_max_kmh,
        pause_enabled=req.pause_enabled, pause_min=req.pause_min, pause_max=req.pause_max,
        seed=req.seed,
        straight_line=req.straight_line,
        route_engine=req.route_engine,
        center_mode=req.center_mode,
        forward_enabled=req.forward_enabled,
        forward_turn_deg=req.forward_turn_deg,
    ))
    return {"status": "started", "radius_m": req.radius_m, "mode": req.mode}


@router.post("/joystick/start")
async def joystick_start(req: JoystickStartRequest):
    import random
    from config import resolve_speed_profile
    engine = await _engine(req.udid)
    profile = resolve_speed_profile(
        req.mode.value,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh,
        speed_max_kmh=req.speed_max_kmh,
        rng=random.Random(req.seed) if req.seed is not None else None,
    )
    try:
        await engine.joystick_start(req.mode, profile)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "started", "mode": req.mode}


@router.post("/joystick/stop")
async def joystick_stop(udid: str | None = None):
    engine = _existing_engine(udid)
    if engine is not None:
        await engine.joystick_stop()
    return {"status": "stopped"}


@router.post("/pause")
async def pause(udid: str | None = None):
    engine = _existing_engine(udid)
    if engine is not None:
        await engine.pause()
    return {"status": "paused"}


@router.post("/resume")
async def resume(udid: str | None = None):
    engine = _existing_engine(udid)
    if engine is not None:
        await engine.resume()
    return {"status": "resumed"}


@router.post("/goldditto/cycle")
async def goldditto_cycle(req: GoldDittoCycleRequest):
    from main import app_state as _app_state
    action_udid = req.udid or _app_state._primary_udid

    async def _do_cycle():
        eng = await _engine(action_udid)
        await eng.goldditto_cycle(req.lat, req.lng)

    try:
        await _try_with_recovery_retry(action_udid, _do_cycle)
    except HTTPException:
        raise
    except DeviceLostError as e:
        raise (await _handle_device_lost(e, action_udid))
    except Exception as e:
        import traceback, logging
        logging.getLogger("locwarp").error("Gold Ditto cycle failed:\n%s", traceback.format_exc())
        cause = e
        while cause is not None:
            if isinstance(cause, DeviceLostError):
                raise (await _handle_device_lost(cause, action_udid))
            cause = cause.__cause__
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "ok", "lat": req.lat, "lng": req.lng}


@router.post("/restore")
async def restore(udid: str | None = None):
    from main import app_state as _app_state
    action_udid = udid or _app_state._primary_udid

    async def _do_restore():
        eng = await _engine(action_udid)
        await eng.restore()

    try:
        await _try_with_recovery_retry(action_udid, _do_restore)
    except DeviceLostError as e:
        raise (await _handle_device_lost(e, action_udid))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail={
            "code": "restore_failed",
            "message": f"還原真實位置失敗,裝置可能仍停在模擬位置:{e}",
        })
    return {"status": "restored"}


@router.post("/stop")
async def stop_movement(udid: str | None = None):
    """Stop active movement without clearing the simulated location.
    Keeps the device at its last reported position instead of restoring
    real GPS. restore() is a separate endpoint for that."""
    engine = _existing_engine(udid)
    if engine is not None:
        await engine.stop()
    return {"status": "stopped"}


@router.delete("/simulation")
async def stop_simulation(udid: str | None = None):
    """Legacy endpoint: stop + restore. Kept for backwards compatibility,
    prefer /stop (movement only) or /restore (clear location)."""
    await restore(udid)
    return {"status": "stopped"}


@router.get("/debug")
async def debug_info():
    """Debug endpoint to check engine and location service state."""
    from main import app_state
    engine = app_state.simulation_engine
    if engine is None:
        return {"engine": None}
    loc_svc = engine.location_service
    return {
        "engine": type(engine).__name__,
        "state": engine.state.value if engine.state else None,
        "current_position": {"lat": engine.current_position.lat, "lng": engine.current_position.lng} if engine.current_position else None,
        "location_service": type(loc_svc).__name__ if loc_svc else None,
        "location_service_active": getattr(loc_svc, '_active', None),
    }


@router.get("/status", response_model=SimulationStatus)
async def get_status(udid: str | None = None):
    # Read only: asking for the status must not start connecting a device.
    engine = _existing_engine(udid)
    status = (
        engine.get_status() if engine is not None
        else SimulationStatus(state=SimulationState.DISCONNECTED)
    )
    cooldown = _cooldown()
    cs = cooldown.get_status()
    status.cooldown_remaining = cs["remaining_seconds"]
    return status


@router.get("/devices")
async def devices_status():
    """Per-device state for the status panel: when a location last reached
    each device and whether its last restore was accepted."""
    import time
    from main import app_state
    out = []
    for udid, conn in list(app_state.device_manager._connections.items()):
        eng = app_state.simulation_engines.get(udid)
        out.append({
            "udid": udid,
            "connection_type": getattr(conn, "connection_type", "USB"),
            "ios_version": getattr(conn, "ios_version", ""),
            "is_primary": udid == app_state._primary_udid,
            "following": bool(eng and eng.follow_task and not eng.follow_task.done()),
            "state": eng.state.value if eng else "disconnected",
            "holding": bool(eng and eng.held_position),
            "last_write_at": eng.last_write_at if eng else None,
            "last_write_error": eng.last_write_error if eng else None,
            "restore_status": eng.restore_status if eng else None,
        })
    return {"now": time.time(), "devices": out}


# ── Cooldown ──────────────────────────────────────────────

@router.get("/cooldown/status", response_model=CooldownStatus, tags=["cooldown"])
async def cooldown_status():
    cd = _cooldown()
    s = cd.get_status()
    return CooldownStatus(**s)


@router.put("/cooldown/settings", tags=["cooldown"])
async def cooldown_settings(req: CooldownSettings):
    cd = _cooldown()
    cd.enabled = req.enabled
    if not req.enabled:
        await cd.dismiss()
    return {"enabled": cd.enabled}


@router.post("/cooldown/dismiss", tags=["cooldown"])
async def cooldown_dismiss():
    cd = _cooldown()
    await cd.dismiss()
    return {"status": "dismissed"}


# ── Coordinate format ────────────────────────────────────

@router.get("/settings/coord-format", tags=["settings"])
async def get_coord_format():
    fmt = _coord_fmt()
    return {"format": fmt.format.value}


@router.put("/settings/coord-format", tags=["settings"])
async def set_coord_format(req: CoordFormatRequest):
    fmt = _coord_fmt()
    fmt.format = req.format
    return {"format": fmt.format.value}


# --- Initial map position (persisted in settings.json) ---

class _InitialPosRequest(BaseModel):
    lat: float | None = None
    lng: float | None = None


@router.get("/settings/initial-position", tags=["settings"])
async def get_initial_position():
    from main import app_state
    pos = app_state._initial_map_position
    return {"position": pos}  # {"position": null} or {"position": {"lat","lng"}}


@router.put("/settings/initial-position", tags=["settings"])
async def set_initial_position(req: _InitialPosRequest):
    """Pass `{lat: null, lng: null}` (or omit) to clear the custom initial
    map center and fall back to the default on next launch."""
    from main import app_state
    if req.lat is None or req.lng is None:
        app_state._initial_map_position = None
    else:
        if not (-90 <= req.lat <= 90) or not (-180 <= req.lng <= 180):
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_coord", "message": "lat must be in [-90, 90], lng in [-180, 180]"},
            )
        app_state._initial_map_position = {"lat": float(req.lat), "lng": float(req.lng)}
    app_state.save_settings()
    return {"position": app_state._initial_map_position}
