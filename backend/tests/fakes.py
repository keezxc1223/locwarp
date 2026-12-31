import asyncio

from core.simulation_engine import SimulationEngine
from models.schemas import Coordinate

A = Coordinate(lat=25.0, lng=121.5)


def offset(metres: float, base: Coordinate = A) -> Coordinate:
    return Coordinate(lat=base.lat + metres / 111_320, lng=base.lng)


class FakeLocation:
    """Records what reaches the device. `down` makes writes fail."""

    def __init__(self):
        self.sent = []
        self.cleared = 0
        self.down = False
        self.clear_error = None
        self.delay = 0.0

    async def set(self, lat, lng):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.down:
            raise ConnectionError("down")
        self.sent.append((lat, lng))

    async def clear(self):
        if self.clear_error:
            raise self.clear_error
        self.cleared += 1


def make_engine():
    loc, events = FakeLocation(), []

    async def on_event(kind, data):
        events.append((kind, data))

    return SimulationEngine(loc, on_event), loc, events


def kinds(events):
    return [k for k, _ in events]


async def until(cond, timeout=5.0):
    end = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)
