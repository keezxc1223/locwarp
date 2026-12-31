import asyncio
import json
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from models.schemas import JoystickInput

router = APIRouter(tags=["websocket"])
logger = logging.getLogger(__name__)

# Active WebSocket connections
_connections: list[WebSocket] = []


# A client that stops reading (suspended window, sleeping PC) must not hold up
# the movement loop, which awaits every broadcast.
_SEND_TIMEOUT = 2.0


async def _send(ws: WebSocket, message: str) -> None:
    try:
        await asyncio.wait_for(ws.send_text(message), _SEND_TIMEOUT)
    except Exception:
        if ws in _connections:
            _connections.remove(ws)
        try:
            await asyncio.wait_for(ws.close(), _SEND_TIMEOUT)
        except Exception:
            pass


async def broadcast(event_type: str, data: dict):
    """Broadcast event to all connected WebSocket clients."""
    if not _connections:
        return
    message = json.dumps({"type": event_type, "data": data})
    await asyncio.gather(*(_send(ws, message) for ws in list(_connections)))


def _engines(udid) -> list:
    """The addressed engine, or every engine when none is named."""
    from main import app_state
    if udid:
        engine = app_state.get_engine(udid)
        return [engine] if engine else []
    return list(app_state.simulation_engines.values())


async def _handle(msg: dict, steering: set) -> None:
    data = msg.get("data")
    if not isinstance(data, dict):
        data = {}
    udid = msg.get("udid") or data.get("udid")
    if msg.get("type") == "joystick_input":
        inp = JoystickInput(direction=data.get("direction", 0), intensity=data.get("intensity", 0))
        for engine in _engines(udid):
            engine.joystick_move(inp)
            if inp.intensity > 0:
                steering.add(engine)
            else:
                steering.discard(engine)
    elif msg.get("type") == "joystick_stop":
        for engine in _engines(udid):
            steering.discard(engine)
            await engine.joystick_stop()


@router.websocket("/ws/status")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    _connections.append(ws)
    logger.info("WebSocket client connected (%d total)", len(_connections))
    # Engines this client is pushing the joystick for right now.
    steering: set = set()

    try:
        while True:
            text = await ws.receive_text()
            try:
                msg = json.loads(text)
                if isinstance(msg, dict):
                    await _handle(msg, steering)
            except ValueError as e:  # not JSON, or not a valid joystick input
                logger.debug("Ignored a malformed WebSocket message: %s", e)

    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.error("WebSocket error: %s", e)
    finally:
        if ws in _connections:
            _connections.remove(ws)
        # Nobody is left to release the stick, so do not keep walking.
        for engine in steering:
            engine.joystick_move(JoystickInput(direction=0, intensity=0))
        logger.info("WebSocket client disconnected (%d remaining)", len(_connections))
