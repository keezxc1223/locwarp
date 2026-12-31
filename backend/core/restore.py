"""Restore handler -- stop simulation and clear device location."""

from __future__ import annotations

import logging

from models.schemas import SimulationState

logger = logging.getLogger(__name__)


class RestoreHandler:
    """Stops all active simulation and clears the simulated location
    on the device, restoring the real GPS signal."""

    def __init__(self, engine):
        self.engine = engine

    async def restore(self) -> None:
        """Stop everything and clear the location service.

        1. Stop any active movement task.
        2. Clear the simulated location on the device.
        3. Reset engine state to IDLE.

        Raises whatever clearing the location raised.
        """
        engine = self.engine

        # Stop any running movement
        if engine.busy:
            await engine.stop_active()

        # Clear the simulated location on the device
        engine._position_held = False
        engine.restore_status = "pending"
        error: Exception | None = None
        try:
            async with engine._position_lock:
                # Again under the lock: a push that was still in flight marks
                # the position as held when it completes.
                engine._position_held = False
                sent = await engine.location_service.clear()
                # "not_needed": nothing was sent, so nothing was confirmed.
                engine.restore_status = "not_needed" if sent is False else "confirmed"
            logger.info("Device location simulation cleared (restored real GPS)")
        except Exception as exc:
            logger.exception("Failed to clear device location")
            engine.restore_status = "failed"
            error = exc

        # Reset engine state (keep current_position so user can restart without teleporting)
        engine.distance_traveled = 0.0
        engine.distance_remaining = 0.0
        engine.lap_count = 0
        engine.segment_index = 0
        engine.total_segments = 0
        engine.state = SimulationState.IDLE

        await engine._emit("state_change", {"state": engine.state.value})
        if error is not None:
            # The device may still be showing the simulated location, so this
            # must not look like a success.
            await engine._emit("restore_failed", {})
            raise error
        await engine._emit("restored", {})

        logger.info("Simulation fully restored")
