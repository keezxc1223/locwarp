import io
import json
import logging
import unittest
import zipfile
from unittest.mock import AsyncMock, patch

from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import main
from api import phone_control
from services.redact import RedactingFormatter
from tests.fakes import make_engine

TOKEN = {"X-LocWarp-Desktop": "test-desktop-token"}
EXT = {"Origin": "chrome-extension://abcdef"}
PC, LAN = ("127.0.0.1", 5000), ("192.168.1.50", 5000)


def client(addr=PC, host="127.0.0.1:8777", **kw):
    return TestClient(main.app, client=addr, base_url=f"http://{host}",
                      raise_server_exceptions=False, **kw)


class AccessTests(unittest.TestCase):
    def test_desktop_needs_the_token(self):
        self.assertEqual(client().get("/api/bookmarks").status_code, 403)
        self.assertEqual(client().get("/api/bookmarks", headers={"X-LocWarp-Desktop": "x"}).status_code, 403)
        self.assertEqual(client().get("/api/bookmarks", headers=TOKEN).status_code, 200)

    def test_lan_only_gets_the_phone_part(self):
        lan = client(LAN, "192.168.1.2:8777")
        for path in ("/api/bookmarks", "/docs", "/openapi.json", "/", "/api/phone/info", "/api/location/status"):
            self.assertEqual(lan.get(path, headers=TOKEN).status_code, 403, path)
        self.assertEqual(lan.post("/api/phone/rotate").status_code, 403)
        self.assertEqual(lan.get("/phone").status_code, 200)
        self.assertEqual(lan.get("/api/phone/status").status_code, 401)

    def test_phone_pairing(self):
        lan = client(LAN, "192.168.1.2:8777")
        token = lan.post("/api/phone/auth", json={"pin": phone_control._auth.pin}).json()["token"]
        self.assertEqual(lan.get("/api/phone/status", headers={"X-LocWarp-Token": token}).status_code, 200)
        self.assertEqual(lan.get(f"/api/phone/status?t={token}").status_code, 401)
        with patch.object(phone_control, "_TOKEN_IDLE_SECONDS", -1):
            self.assertEqual(lan.get("/api/phone/status", headers={"X-LocWarp-Token": token}).status_code, 401)

    def test_rebinding_and_foreign_pages(self):
        self.assertEqual(client(host="evil.com:8777").get("/api/bookmarks", headers=TOKEN).status_code, 403)
        self.assertEqual(client(host="evil.com:8777").get("/phone").status_code, 403)
        r = client().post("/api/phone/auth", json={"pin": "000000"}, headers={"Origin": "https://evil.com"})
        self.assertEqual(r.status_code, 403)
        r = client().get("/api/pipi/status", headers={"Origin": "https://evil.com"})
        self.assertEqual(r.status_code, 403)
        self.assertNotIn("access-control-allow-origin", r.headers)

    def test_packaged_ui_preflight(self):
        r = client().options("/api/bookmarks", headers={
            "Origin": "null", "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["access-control-allow-origin"], "null")

    def test_websocket(self):
        for c, h in ((client(), {}), (client(LAN, "192.168.1.2:8777"), TOKEN)):
            with self.assertRaises(WebSocketDisconnect):
                with c.websocket_connect("/ws/status", headers=h):
                    pass
        with client().websocket_connect("/ws/status", headers=TOKEN):
            pass

    def test_dev_mode_without_a_token(self):
        from services.access import AccessGuard
        guard = AccessGuard(None, None)

        def check(origin=None, addr=PC):
            headers = [(b"host", b"127.0.0.1:8777")] + ([(b"origin", origin)] if origin else [])
            return guard.check({"type": "http", "method": "GET", "path": "/api/bookmarks",
                                "headers": headers, "client": addr})
        self.assertIsNone(check())
        self.assertIsNone(check(b"http://localhost:5173"))
        self.assertEqual(check(b"https://evil.com"), "desktop_only")
        self.assertEqual(check(b"null"), "desktop_only")
        self.assertEqual(check(addr=LAN), "desktop_only")


class ExtensionTests(unittest.TestCase):
    """The published Chrome extension cannot be updated together with the app."""

    def tearDown(self):
        main.app_state._pipi_sync_paused = False
        main.app_state.pipi_client.set_cookie("")

    def push(self):
        return client().put("/api/pipi/cookie", headers=EXT, json={"cookie": "a=b", "source": "extension"})

    def test_clear_stays_cleared_until_resumed(self):
        with patch("api.pipi._verify", AsyncMock(return_value=(None, "a=b"))) as verify:
            self.assertEqual(client().get("/api/pipi/status").status_code, 200)
            self.assertTrue(self.push().json()["logged_in"])
            self.assertEqual(client().delete("/api/pipi/cookie", headers=EXT).status_code, 403)
            client().delete("/api/pipi/cookie", headers=TOKEN)
            verify.reset_mock()
            self.assertEqual(self.push().json()["error"], "pipi_login_required")
            verify.assert_not_called()
            self.assertTrue(client().get("/api/pipi/status", headers=EXT).json()["sync_paused"])
            client().post("/api/pipi/resume-sync", headers=TOKEN)
            self.assertTrue(self.push().json()["adopted"])


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.c = client()
        self.c.headers.update(TOKEN)

    def tearDown(self):
        main.app_state.simulation_engines.clear()
        main.app_state._primary_udid = None

    def test_status_does_not_connect_a_device(self):
        with patch.object(main.app_state.device_manager, "discover_devices", AsyncMock()) as d:
            self.assertEqual(self.c.get("/api/location/status").json()["state"], "disconnected")
            self.assertEqual(self.c.post("/api/location/stop").status_code, 200)
            d.assert_not_called()

    def test_failed_restore_is_an_error(self):
        eng, loc, _ = make_engine()
        loc.clear_error = RuntimeError("no")
        main.app_state.simulation_engines["u"], main.app_state._primary_udid = eng, "u"
        r = self.c.post("/api/location/restore?udid=u")
        self.assertEqual((r.status_code, r.json()["detail"]["code"]), (500, "restore_failed"))
        ok, _, _ = make_engine()
        main.app_state.simulation_engines["v"] = ok
        r = client(LAN, "192.168.1.2:8777").post(
            "/api/phone/restore", headers={"X-LocWarp-Token": phone_control._auth.token})
        self.assertEqual((r.json()["failed"], r.json()["total"]), (1, 2))

    def test_device_panel(self):
        from types import SimpleNamespace
        eng, _, _ = make_engine()
        eng.last_write_at, eng.restore_status = 123.0, "confirmed"
        main.app_state.simulation_engines["u"] = eng
        with patch.dict(main.app_state.device_manager._connections,
                        u=SimpleNamespace(connection_type="Network", ios_version="18.1")):
            d = self.c.get("/api/location/devices").json()["devices"][0]
        self.assertEqual((d["last_write_at"], d["restore_status"], d["connection_type"]),
                         (123.0, "confirmed", "Network"))

    def test_bad_input(self):
        r = self.c.post("/api/bookmarks", json={"name": "x", "lat": 999, "lng": 1})
        self.assertEqual(r.status_code, 422)
        for path in ("/api/bookmarks/gpx/import", "/api/route/gpx/import"):
            for raw in (b"\xa5\x78\xa5\x5f", b"<oops", b"<gpx></gpx>"):
                r = self.c.post(path, files={"file": ("a.gpx", raw)})
                self.assertEqual(r.status_code, 400, (path, raw))

    def test_save_failure_reaches_the_user(self):
        with patch("services.bookmarks.safe_write_json", return_value=False):
            r = self.c.post("/api/bookmarks", json={"name": "x", "lat": 1, "lng": 1})
        self.assertEqual((r.status_code, r.json()["detail"]["code"]), (500, "save_failed"))

    def test_google_key_can_be_cleared(self):
        put = lambda **k: self.c.put("/api/geocode/provider-pref", json={"provider": "arcgis", **k})
        put(google_key="AIzaKEY")
        put()
        self.assertEqual(main.app_state._google_geocode_key, "AIzaKEY")
        raw = main.SETTINGS_FILE.read_text(encoding="utf-8")
        if __import__("sys").platform == "win32":
            self.assertNotIn("AIzaKEY", raw)
        put(google_key="")
        self.assertEqual(main.app_state._google_geocode_key, "")

    def test_diagnostics_are_redacted(self):
        state = main.app_state
        udid = "00008140-000A1B2C3D4E5F60"
        eng, _, _ = make_engine()
        state.simulation_engines[udid] = eng
        state._google_geocode_key = "AIzaVerySecret"
        state.bookmark_manager.create_bookmark("祕密基地", 25.123456, 121.654321)
        logging.getLogger("locwarp").info("%s 祕密基地 25.123456, 121.654321 AIzaVerySecret", udid)
        try:
            with patch("services.firewall.query_state", return_value={"status": "ok", "networks": []}):
                r = self.c.post("/api/system/diagnostics", json={"electron": "45"})
        finally:
            state._google_geocode_key = ""
        self.assertEqual(r.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            self.assertIn("backend.log", z.namelist())
            everything = "".join(z.read(n).decode("utf-8") for n in z.namelist())
            report = json.loads(z.read("report.json"))
        for secret in (udid, "祕密基地", "25.123456", "121.654321", "AIzaVerySecret",
                       phone_control._auth.pin, phone_control._auth.token):
            self.assertNotIn(secret, everything)
        self.assertEqual(report["app_version"], main.APP_VERSION)

    def test_joystick_is_released_when_the_window_disappears(self):
        import time
        eng, _, _ = make_engine()
        main.app_state.simulation_engines["u"], main.app_state._primary_udid = eng, "u"
        with self.c.websocket_connect("/ws/status", headers=TOKEN) as ws:
            for bad in ("nope", "[]", '{"type":"joystick_input","data":{"direction":"x"}}',
                        '{"type":"joystick_input","data":5}'):
                ws.send_text(bad)
            ws.send_json({"type": "joystick_input", "data": {"direction": 90, "intensity": 1}})
            for _ in range(100):
                if eng._joystick._current_input.intensity:
                    break
                time.sleep(0.02)
            self.assertEqual(eng._joystick._current_input.intensity, 1)
        for _ in range(100):
            if not eng._joystick._current_input.intensity:
                break
            time.sleep(0.02)
        self.assertEqual(eng._joystick._current_input.intensity, 0)

    def test_log_filter_covers_tracebacks(self):
        try:
            raise RuntimeError("GET https://x/?key=AIzaSECRET")
        except RuntimeError:
            import sys
            rec = logging.LogRecord("x", 40, "f", 1, "failed", (), sys.exc_info())
        self.assertNotIn("AIzaSECRET", RedactingFormatter("%(message)s").format(rec))


if __name__ == "__main__":
    unittest.main()
