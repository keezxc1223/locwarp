import asyncio
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

import config
from models.schemas import Bookmark, Coordinate
from services import geo_extras, json_safe, route_service, secret_store
from services.access import host_allowed
from services.bookmarks import BookmarkManager
from services.gpx_service import GpxError, GpxService, decode_gpx
from services.interpolator import RouteInterpolator, lng_delta, wrap_lng
from services.redact import Redactor, redact_secrets
from services.route_store import RouteManager


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.files = [Path(config.BOOKMARKS_FILE), Path(config.ROUTES_FILE)]
        self.tearDown()

    def tearDown(self):
        for f in self.files:
            for p in f.parent.glob(f.name + "*"):
                p.unlink()
        json_safe._unsaved_originals.clear()

    def test_one_bad_bookmark_does_not_cost_the_others(self):
        original = json.dumps({"categories": [{"id": "x", "name": "X"}], "bookmarks": [
            {"id": "1", "name": "a", "lat": 1, "lng": 2, "category_id": "x"},
            {"id": "2", "name": "b", "lat": 999, "lng": 2},
            {"id": "3", "lat": 1, "lng": 2},
            {"id": "4", "name": "d", "lat": 3, "lng": 4, "country_code": "../x"},
        ]})
        self.files[0].write_text(original, encoding="utf-8")
        m = BookmarkManager()
        self.assertEqual([b.id for b in m.list_bookmarks()], ["1", "4"])
        self.assertEqual(m.list_bookmarks()[1].country_code, "")
        self.assertIn("default", [c.id for c in m.store.categories])
        backups = list(self.files[0].parent.glob("bookmarks.json.bak-*"))
        self.assertEqual(backups[0].read_text(encoding="utf-8"), original)

    def test_one_bad_route_does_not_cost_the_others(self):
        self.files[1].write_text(json.dumps({"routes": [
            {"id": "1", "name": "a", "waypoints": [{"lat": 1, "lng": 1}]},
            {"id": "2", "name": "b", "waypoints": [{"lat": 100, "lng": 1}]},
        ]}), encoding="utf-8")
        self.assertEqual([r.id for r in RouteManager().list_routes()], ["1"])

    def test_unreadable_file_is_never_overwritten(self):
        self.files[0].write_text("{broken", encoding="utf-8")
        with patch.object(Path, "write_bytes", side_effect=PermissionError):
            m = BookmarkManager()
            with self.assertRaises(json_safe.StorageError):
                m.create_bookmark("a", 1, 2)
        self.assertEqual(self.files[0].read_text(encoding="utf-8"), "{broken")
        m.create_bookmark("b", 1, 2)  # a copy can be made now
        self.assertTrue(list(self.files[0].parent.glob("bookmarks.json.bak-*")))

    def test_failed_write_is_reported(self):
        m = BookmarkManager()
        with patch("services.bookmarks.safe_write_json", return_value=False):
            with self.assertRaises(json_safe.StorageError):
                m.create_bookmark("a", 1, 2)

    def test_import_keeps_categories_and_good_entries(self):
        m = BookmarkManager()
        m.import_json(json.dumps({"categories": [{"id": "new", "name": "N"}]}))
        self.assertIn("new", [c.id for c in BookmarkManager().store.categories])
        n = m.import_json(json.dumps({"bookmarks": [
            {"id": "1", "name": "a", "lat": 1, "lng": 2}, {"id": "2", "name": "b", "lat": 91, "lng": 2}]}))
        self.assertEqual(n, 1)

    def test_batch_writes_once(self):
        m = BookmarkManager()
        with patch("services.bookmarks.safe_write_json", return_value=True) as w:
            self.assertEqual(m.create_bookmarks([{"name": str(i), "lat": 1, "lng": 1} for i in range(200)]), 200)
        self.assertEqual(w.call_count, 1)


class GeometryTests(unittest.TestCase):
    def test_crossing_the_date_line_takes_the_short_way(self):
        a, b = Coordinate(lat=0, lng=179.99), Coordinate(lat=0, lng=-179.99)
        pts = RouteInterpolator.interpolate([a, b], 100, 1)
        total = sum(RouteInterpolator.haversine(p["lat"], p["lng"], q["lat"], q["lng"])
                    for p, q in zip(pts, pts[1:]))
        self.assertLess(total, 2300)
        self.assertTrue(all(-180 <= p["lng"] <= 180 for p in pts))
        route = route_service._straight_line_fallback([(0, 179.99), (0, -179.99)])
        self.assertTrue(all(abs(c[1]) > 179.9 for c in route["coords"]))

    def test_helpers(self):
        self.assertEqual(wrap_lng(121.5), 121.5)
        self.assertAlmostEqual(wrap_lng(181), -179)
        self.assertAlmostEqual(lng_delta(-179, 179), -2)
        lat, lng = RouteInterpolator.move_point(0, 179.9999, 90, 1000)
        self.assertLess(lng, 0)


class OptimiseTests(unittest.TestCase):
    def test_keeps_unreachable_points(self):
        pts = [Coordinate(lat=25 + i * 0.001, lng=121) for i in range(10)]
        m = geo_extras.haversine_duration_matrix(pts)
        for i in range(10):
            if i != 7:
                m[i][7] = m[7][i] = None
        full, gaps = geo_extras.complete_matrix(m, pts)
        self.assertTrue(gaps)
        self.assertEqual(sorted(geo_extras.optimize_order(full, True)), list(range(10)))

    def test_two_opt_improves_and_is_a_permutation(self):
        import random
        rng = random.Random(4)
        for keep in (True, False):
            pts = [Coordinate(lat=25 + rng.random() / 50, lng=121 + rng.random() / 50) for _ in range(40)]
            m = geo_extras.haversine_duration_matrix(pts)
            for i in range(40):  # one-way streets
                m[i] = [d * rng.uniform(1, 1.3) for d in m[i]]
            nn = geo_extras._nearest_neighbor(m, keep)
            best = geo_extras.optimize_order(m, keep)
            self.assertEqual(sorted(best), list(range(40)))
            self.assertLess(geo_extras._route_total(m, best), geo_extras._route_total(m, nn))
            if keep:
                self.assertEqual(best[0], 0)

    def test_small_sets_are_exact(self):
        pts = [Coordinate(lat=25 + x * 0.01, lng=121) for x in (0, 3, 1, 2)]
        m = geo_extras.haversine_duration_matrix(pts)
        self.assertEqual(geo_extras.optimize_order(m, True), [0, 2, 3, 1])

    def test_bad_matrix_shape(self):
        pts = [Coordinate(lat=1, lng=1)] * 3
        self.assertEqual(geo_extras.complete_matrix([[0, 1]], pts), (None, False))
        self.assertEqual(geo_extras.complete_matrix(None, pts), (None, False))


class RouteCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        route_service._cache.clear()
        route_service._next_slot.clear()
        self.calls = 0

    def respond(self, status=200, body=None):
        def handler(request):
            self.calls += 1
            return httpx.Response(status, json=body if body is not None else {
                "code": "Ok", "routes": [{"geometry": {"coordinates": [[121, 25], [121, 25.01]]},
                                          "legs": [{"duration": 5}], "duration": 5, "distance": 9}]})
        real = httpx.AsyncClient
        return patch.object(route_service.httpx, "AsyncClient",
                            lambda **k: real(transport=httpx.MockTransport(handler), **k))

    async def test_group_and_laps_share_one_request(self):
        with self.respond():
            services = [route_service.RouteService() for _ in range(5)]
            routes = await asyncio.gather(*(s.get_route(25, 121, 25.01, 121) for s in services))
            routes[0]["coords"].clear()
            again = await services[0].get_route(25, 121, 25.01, 121)
        self.assertEqual(self.calls, 1)
        self.assertEqual(len(again["coords"]), 2)

    async def test_failures_fall_back_and_are_not_cached(self):
        for status, body in ((502, {}), (200, {"code": "Ok", "routes": []}), (200, [1])):
            with self.respond(status, body):
                r = await route_service.RouteService().get_route(25, 121, 25.01, 121)
                self.assertTrue(r.get("fallback"), body)
            route_service._next_slot.clear()
        with self.respond():
            r = await route_service.RouteService().get_route(25, 121, 25.01, 121)
        self.assertNotIn("fallback", r)

    async def test_requests_are_spaced(self):
        with self.respond():
            t = asyncio.get_running_loop().time()
            s = route_service.RouteService()
            await asyncio.gather(*(s.get_route(25, 121, 25.01 + i, 121) for i in range(3)))
            self.assertGreater(asyncio.get_running_loop().time() - t, 1.8)

    async def test_stopping_one_caller_does_not_fail_the_other(self):
        with self.respond():
            route_service._next_slot["osrm"] = __import__("time").monotonic() + 0.2
            s = route_service.RouteService()
            one = asyncio.create_task(s.get_route(25, 121, 25.01, 121))
            two = asyncio.create_task(s.get_route(25, 121, 25.01, 121))
            await asyncio.sleep(0.05)
            one.cancel()
            self.assertNotIn("fallback", await two)


class RedactionTests(unittest.TestCase):
    def test_log_lines_lose_credentials_only(self):
        s = redact_secrets("GET https://x/y?key=AIzaSECRET&lat=25.1 t=5s Cookie: a=b; c=d")
        self.assertNotIn("AIzaSECRET", s)
        self.assertNotIn("c=d", s)
        self.assertIn("lat=25.1", s)

    def test_report_hides_private_data(self):
        udid = "00008140-000A1B2C3D4E5F60"
        r = Redactor(udids=[udid], names=["小明的手機", "祕密基地"], secrets=["supersecretvalue"],
                     user="wang", host="WANG-PC")
        text = r(
            f"2026-12-31 15:13:02,123 [x] INFO: {udid} at 192.168.1.23:62078 ({udid.lower()}) pymobiledevice3-tunnel-{udid} fd12:3456::1 RSD at fd12:3456:789a::1:49152\n"
            "Teleported to (25.033964, 121.564468) center (25.0, 121.5) lat=25 'lng': -3.5\n"
            "GET https://a/route/v1/foot/121.5,25.0;121.6,25.1?q=台北101 supersecretvalue\n"
            r'File "C:\Users\wang\AppData\x.py", line 12 on WANG-PC iPhone-3.local 小明的手機 祕密基地'
            "\nversion 0.2.224 pymobiledevice3 11.85.0 os 10.0.26300 127.0.0.1:8777 mail me@example.com "
            "id 12345678-1234-1234-1234-123456789abc aa:bb:cc:dd:ee:ff 8.8.8.8"
        )
        for secret in (udid, udid.lower(), "192.168.1.23", "fd12", "25.03", "121.5", "-3.5", "台北101",
                       "supersecret", "wang", "WANG", "iPhone-3", "小明", "祕密", "me@example",
                       "12345678-1234", "aa:bb", "8.8.8.8"):
            self.assertNotIn(secret, text)
        for kept in ("2026-12-31 15:13:02,123", "0.2.224", "11.85.0", "10.0.26300", "127.0.0.1:8777",
                     "line 12", "<裝置-1>", ":62078", ":49152"):
            self.assertIn(kept, text)
        self.assertEqual(text.count("<裝置-1>"), 3)


class MiscTests(unittest.TestCase):
    def test_secrets_round_trip(self):
        v = secret_store.protect("cookie=äöü")
        self.assertEqual(secret_store.unprotect(v), "cookie=äöü")
        self.assertEqual(secret_store.unprotect("old plain value"), "old plain value")
        if __import__("sys").platform == "win32":
            self.assertNotIn("cookie", v)
            with self.assertLogs(secret_store.logger, "WARNING"):
                self.assertIsNone(secret_store.unprotect("dpapi:AAAA"))

    def test_hosts(self):
        for ok in ("127.0.0.1:8777", "192.168.1.5:8777", "localhost:8777", "MYPC:8777", "mypc.local:8777", "[::1]:8777"):
            self.assertTrue(host_allowed(ok), ok)
        for bad in (None, "", "evil.com:8777", "127.0.0.1.nip.io", "a.b.local.evil.com"):
            self.assertFalse(host_allowed(bad), bad)

    def test_gpx_encodings(self):
        body = '<gpx version="1.1" creator="x"><wpt lat="25" lon="121"><name>台北</name></wpt><wpt lat="95" lon="1"/></gpx>'
        for enc, raw in {
            "utf-8": body.encode(), "bom": b"\xef\xbb\xbf" + body.encode(),
            "big5": ('<?xml version="1.0" encoding="big5"?>' + body).encode("big5"),
            "utf-16": ('<?xml version="1.0" encoding="utf-16"?>' + body).encode("utf-16"),
        }.items():
            pts = GpxService.parse_gpx_named(decode_gpx(raw))
            self.assertEqual([p["name"] for p in pts], ["台北"], enc)
        with self.assertRaises(GpxError):
            decode_gpx("台北".encode("big5"))
        with self.assertRaises(GpxError):
            GpxService.parse_gpx("<not xml")


if __name__ == "__main__":
    unittest.main()
