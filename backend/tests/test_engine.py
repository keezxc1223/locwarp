import asyncio
import unittest
from unittest.mock import patch

from core.simulation_engine import SimulationEngine
from models.schemas import Coordinate, JoystickInput, MovementMode, SimulationState
from tests.fakes import A, kinds, make_engine, offset, until

WALK = MovementMode.WALKING


class EngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine, self.loc, self.events = make_engine()
        await self.engine.teleport(A.lat, A.lng)
        self.events.clear()

    def slow_planning(self, seconds=0.2):
        original = self.engine.route_service.get_route

        async def slow(*a, **k):
            await asyncio.sleep(seconds)
            k["force_straight"] = True
            return await original(*a, **k)
        self.engine.route_service.get_route = slow

    async def test_teleport_wins_over_a_route_still_being_planned(self):
        self.slow_planning()
        nav = asyncio.create_task(self.engine.navigate(offset(500), WALK))
        await asyncio.sleep(0.05)
        await self.engine.teleport(10.0, 20.0)
        await asyncio.wait_for(nav, 2)
        await asyncio.sleep(0.3)
        self.assertEqual(self.loc.sent[-1], (10.0, 20.0))
        self.assertEqual(self.engine.state, SimulationState.IDLE)

    async def test_restore_wins_over_a_route_still_being_planned(self):
        self.slow_planning()
        nav = asyncio.create_task(self.engine.navigate(offset(500), WALK))
        await asyncio.sleep(0.05)
        n = len(self.loc.sent)
        await self.engine.restore()
        await asyncio.wait_for(nav, 2)
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.loc.sent), n)
        self.assertEqual(self.engine.restore_status, "confirmed")
        self.assertIsNone(self.engine.held_position)

    async def test_only_the_last_of_two_navigations_moves(self):
        self.slow_planning(0.1)
        north, south = offset(500), offset(-500)
        first = asyncio.create_task(self.engine.navigate(north, WALK))
        await asyncio.sleep(0.02)
        second = asyncio.create_task(self.engine.navigate(south, WALK, speed_kmh=200))
        await until(lambda: len(self.loc.sent) > 2)
        await self.engine.stop()
        await asyncio.wait_for(asyncio.gather(first, second), 2)
        self.assertTrue(all(lat <= A.lat + 0.0001 for lat, _ in self.loc.sent))

    async def test_stop_during_planning_reports_idle(self):
        self.slow_planning(1)
        nav = asyncio.create_task(self.engine.navigate(offset(500), WALK))
        await asyncio.sleep(0.05)
        await self.engine.stop()
        await asyncio.wait_for(nav, 1)
        self.assertIn(("state_change", {"state": "idle"}), self.events)

    async def test_failed_restore_is_not_reported_as_restored(self):
        self.loc.clear_error = ConnectionError("gone")
        with self.assertRaises(ConnectionError):
            await self.engine.restore()
        self.assertNotIn("restored", kinds(self.events))
        self.assertIn("restore_failed", kinds(self.events))
        self.assertEqual(self.engine.restore_status, "failed")

    async def test_restore_without_a_sent_location_is_not_called_confirmed(self):
        async def nothing_to_clear():
            return False
        self.loc.clear = nothing_to_clear
        await self.engine.restore()
        self.assertEqual(self.engine.restore_status, "not_needed")

    async def test_write_status(self):
        first = self.engine.last_write_at
        self.assertIsNotNone(first)
        self.loc.down = True
        with self.assertRaises(ConnectionError):
            await self.engine.teleport(1, 1)
        self.assertEqual(self.engine.last_write_at, first)
        self.assertEqual(self.engine.last_write_error, "ConnectionError")
        self.loc.down = False
        await self.engine.teleport(1, 1)
        self.assertIsNone(self.engine.last_write_error)

    async def test_unreachable_device_never_counts_as_arrived(self):
        self.loc.down = True
        with patch.object(SimulationEngine, "_LEG_MAX_RETRIES", 1):
            await asyncio.wait_for(
                self.engine.navigate(offset(100), WALK, straight_line=True), 10)
        self.assertNotIn("navigation_complete", kinds(self.events))
        self.assertIn("simulation_error", kinds(self.events))
        self.assertEqual(self.engine.state, SimulationState.IDLE)

    async def test_leg_continues_where_the_connection_dropped(self):
        real_wait_for = asyncio.wait_for

        async def impatient(aw, timeout):  # skip the 5 s backoff
            return await real_wait_for(aw, min(timeout, 0.05) if timeout and timeout >= 5 else timeout)

        nav = asyncio.create_task(self.engine.navigate(offset(60), WALK, speed_kmh=60, straight_line=True))
        await until(lambda: len(self.loc.sent) >= 4)
        reached = self.loc.sent[-1][0]
        self.loc.down = True
        with patch("core.simulation_engine.asyncio.wait_for", impatient):
            await until(lambda: "connection_lost" in kinds(self.events), 8)
            self.loc.down = False
            n = len(self.loc.sent)
            await real_wait_for(nav, 15)
        self.assertGreater(self.loc.sent[n][0], reached - 0.00003)
        self.assertAlmostEqual(self.loc.sent[-1][0], offset(60).lat, delta=0.00003)
        self.assertIn("navigation_complete", kinds(self.events))

    async def test_flower_resumes_at_the_interrupted_flower(self):
        flowers = [offset(1000 * i) for i in range(4)]
        snap = {
            "kind": "flower", "current_pos": (flowers[2].lat, flowers[2].lng),
            "args": dict(waypoints=flowers, mode=WALK, radius_m=5, segments=4, circles=0.5,
                         rounds=2, pre_wait=0, post_wait=0, teleport=True,
                         speed_kmh=300, straight_line=True),
            "segment_index": 0, "lap_count": 1, "user_waypoint_next": 0,
            "flower_index": 2, "speed_was_applied": False,
        }
        n = len(self.loc.sent)
        await asyncio.wait_for(self.engine.resume_from_snapshot(snap), 20)
        visited = {round((lat - A.lat) * 111_320 / 1000) for lat, _ in self.loc.sent[n:]}
        self.assertEqual(visited, {2, 3})

    async def test_jump_resume_does_not_affect_the_next_run(self):
        pts = [offset(1000 * i) for i in range(5)]
        args = dict(waypoints=pts, mode=WALK, jump_mode=True, jump_pre_delay=0, jump_post_delay=0)
        snap = {"kind": "multi_stop", "args": args, "current_pos": (pts[2].lat, pts[2].lng),
                "segment_index": 2, "user_waypoint_next": 3, "jump_reached": 3}
        n = len(self.loc.sent)
        await asyncio.wait_for(self.engine.resume_from_snapshot(snap), 10)
        self.assertNotIn((pts[0].lat, pts[0].lng), self.loc.sent[n:])
        self.assertEqual(self.loc.sent[-1], (pts[4].lat, pts[4].lng))
        self.assertIsNone(self.engine._resume_snapshot)
        n = len(self.loc.sent)
        await asyncio.wait_for(self.engine.multi_stop(**args), 10)
        self.assertEqual(self.loc.sent[n], (pts[0].lat, pts[0].lng))

    async def test_joystick_starts_during_a_route_and_uses_the_given_speed(self):
        nav = asyncio.create_task(self.engine.navigate(offset(5000), WALK, straight_line=True))
        await until(lambda: self.engine.state == SimulationState.NAVIGATING)
        profile = {"speed_mps": 100.0, "jitter": 0.0, "update_interval": 1.0}
        await asyncio.wait_for(self.engine.joystick_start(WALK, profile), 2)
        await asyncio.wait_for(nav, 1)
        self.assertEqual(self.engine.state, SimulationState.JOYSTICK)
        start = self.engine.current_position.lat
        self.engine.joystick_move(JoystickInput(direction=0, intensity=1))
        await asyncio.sleep(0.7)
        await self.engine.joystick_stop()
        self.assertGreater((self.engine.current_position.lat - start) * 111_320, 35)
        self.assertEqual(self.engine.state, SimulationState.IDLE)

    async def test_joystick_goes_idle_when_the_device_is_lost(self):
        await self.engine.joystick_start(WALK)
        self.loc.down = True
        self.engine.joystick_move(JoystickInput(direction=0, intensity=1))
        await until(lambda: self.engine.state == SimulationState.IDLE)
        self.assertIn("simulation_error", kinds(self.events))

    async def test_abandon_stays_disconnected(self):
        nav = asyncio.create_task(self.engine.navigate(offset(5000), WALK, straight_line=True))
        await until(lambda: self.engine.state == SimulationState.NAVIGATING)
        self.events.clear()
        await self.engine.abandon()
        await asyncio.wait_for(nav, 1)
        self.assertEqual(self.engine.state, SimulationState.DISCONNECTED)
        self.assertNotIn(("state_change", {"state": "idle"}), self.events)

    async def test_stop_after_a_live_insert_is_respected(self):
        pts = [offset(1000 * i) for i in range(4)]
        run = asyncio.create_task(self.engine.multi_stop(pts, WALK, pause_enabled=False, straight_line=True))
        await until(lambda: self.engine.state == SimulationState.MULTI_STOP and len(self.loc.sent) > 1)
        result = await self.engine.live_insert_waypoint(2, 25.05, 121.5)
        self.assertEqual(result["mode"], "live")
        await self.engine.stop()
        await asyncio.wait_for(run, 1)
        await asyncio.sleep(0.3)
        self.assertEqual(self.engine.state, SimulationState.IDLE)


class GroupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import main
        self.main, self.state = main, main.app_state
        self.a, self.la, _ = make_engine()
        self.b, self.lb, _ = make_engine()
        self.state.simulation_engines.update(a=self.a, b=self.b)
        self.state._primary_udid = "a"

    async def asyncTearDown(self):
        for e in (self.a, self.b):
            await e.stop()
        self.state.simulation_engines.clear()
        self.state._primary_udid = None

    async def follow(self):
        await self.a.teleport(A.lat, A.lng)
        self.run_a = asyncio.create_task(self.a.navigate(offset(5000), WALK, straight_line=True))
        await until(lambda: self.a.state == SimulationState.NAVIGATING)
        await self.main._auto_sync_new_device_to_primary("b")
        self.assertIsNotNone(self.b.follow_task)
        await until(lambda: len(self.lb.sent) >= 2)

    async def test_restoring_a_follower_ends_the_mirroring(self):
        await self.follow()
        await self.b.restore()
        n = len(self.lb.sent)
        await asyncio.sleep(1.3)
        self.assertEqual(len(self.lb.sent), n)
        self.assertIsNone(self.b.held_position)

    async def test_primary_restore_is_not_copied_as_a_position(self):
        await self.follow()
        await self.a.restore()
        await asyncio.sleep(0.6)
        n = len(self.lb.sent)
        await asyncio.sleep(1.1)
        self.assertEqual(len(self.lb.sent), n)

    async def test_rebuild_returns_the_requested_device(self):
        from unittest.mock import AsyncMock
        from api.location import _engine
        c, _, _ = make_engine()

        async def create(udid):
            self.state.simulation_engines[udid] = c
        with patch.object(self.state, "create_engine_for_device", create):
            self.assertIs(await _engine("c"), c)
        with patch.object(self.state, "create_engine_for_device", AsyncMock()), \
                patch.object(self.state.device_manager, "connect", AsyncMock()):
            from fastapi import HTTPException
            with self.assertRaises(HTTPException):
                await _engine("d")


class TunnelRetryTests(unittest.IsolatedAsyncioTestCase):
    """issue #54: a restart whose set-up failed used to end the retries."""

    async def run_watchdog(self, connect_results):
        import main
        from api import device

        class Runner:
            target_ip, target_port = "10.0.0.2", 1

            def __init__(self):
                self.task = None

            async def start(self, *a, **k):
                self.task = asyncio.create_task(asyncio.sleep(60))
                return {"rsd_address": "fd00::1", "rsd_port": 1}

            async def stop(self):
                if self.task:
                    self.task.cancel()

            def is_running(self):
                return bool(self.task and not self.task.done())

        sent, calls = [], []

        async def broadcast(kind, data):
            sent.append(kind)

        async def connect(*a):
            calls.append(a)
            r = connect_results[min(len(calls), len(connect_results)) - 1]
            if isinstance(r, Exception):
                raise r
            return r

        dead = Runner()
        dead.task = asyncio.create_task(asyncio.sleep(0))
        eng, _, _ = make_engine()
        state = main.app_state

        async def create(udid):
            state.simulation_engines[udid] = make_engine()[0]

        state.simulation_engines["u"], state._primary_udid = eng, "u"
        device._tunnels["u"] = dead
        try:
            with patch.object(device, "TunnelRunner", Runner), \
                    patch.object(device, "_TUNNEL_RESTART_BACKOFF", (0.0, 0.0, 0.0)), \
                    patch.object(state.device_manager, "connect_wifi_tunnel", connect), \
                    patch.object(state, "create_engine_for_device", create), \
                    patch("api.websocket.broadcast", broadcast):
                await asyncio.wait_for(device._per_tunnel_watchdog("u", dead), 5)
            return sent, len(calls), dict(device._tunnels), state._primary_udid
        finally:
            wd = device._tunnel_watchdogs.pop("u", None)
            if wd:
                wd.cancel()
            r = device._tunnels.pop("u", None)
            if r:
                await r.stop()
            state.simulation_engines.clear()
            state._primary_udid = None

    async def test_retries_after_failed_setup(self):
        from models.schemas import DeviceInfo
        ok = DeviceInfo(udid="u", name="n", ios_version="18.0")
        sent, calls, tunnels, _ = await self.run_watchdog([OSError("not yet"), ok])
        self.assertEqual(calls, 2)
        self.assertIn("tunnel_recovered", sent)
        self.assertIn("u", tunnels)

    async def test_cleans_up_when_every_attempt_fails(self):
        sent, calls, tunnels, primary = await self.run_watchdog([OSError("no")])
        self.assertEqual(calls, 3)
        self.assertIn("tunnel_lost", sent)
        self.assertIn("device_disconnected", sent)
        self.assertEqual(tunnels, {})
        self.assertIsNone(primary)


if __name__ == "__main__":
    unittest.main()
