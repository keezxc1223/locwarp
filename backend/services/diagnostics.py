"""Build the diagnostic report users attach to a bug report.

A ZIP with a summary and the recent backend logs, passed through
services.redact first: no keys, cookies, coordinates, device identifiers,
names, addresses or Windows user names. Nothing is uploaded; the user saves
the file and decides what to do with it.
"""

from __future__ import annotations

import getpass
import io
import json
import logging
import platform
import socket
import sys
import time
import zipfile
from datetime import datetime
from pathlib import Path

from services.redact import Redactor

logger = logging.getLogger("locwarp")

_STARTED = time.time()
# Newest last. The older rotations rarely matter and only add size.
_LOG_FILES = ("backend.log.1", "backend.log")

_README = """LocWarp 診斷報告

內容:
  report.json      版本、系統、連線與設定摘要
  backend.log(.1)  背景服務最近的記錄

以下資料已在你的電腦上遮掉,檔案裡看不到原本的值:
  API 金鑰、登入 Cookie、手機控制的 PIN 與權杖
  座標、搜尋文字、收藏與路線的名稱
  裝置識別碼 (UDID)、裝置名稱、IP 位址、電腦與使用者名稱
同一台裝置在整份報告裡會用同一個代號,例如 <裝置-1>。

這個檔案只存在你的電腦上,LocWarp 不會自動上傳。傳給別人之前,可以先打開來看。

----

LocWarp diagnostic report

Already removed on your PC: API keys, the login cookie, the phone PIN and
token, coordinates, search text, names of saved places and routes, device
identifiers and names, IP addresses, computer and user names. One device
keeps one alias (<裝置-1>) throughout. LocWarp does not upload this file.
"""


def _package_version(name: str) -> str | None:
    try:
        from importlib.metadata import version
        return version(name)
    except Exception:
        return None


def _names(app_state) -> list[str]:
    """Free text the user typed or named that a log line could contain."""
    out: list[str] = []
    for b in app_state.bookmark_manager.store.bookmarks:
        out += [b.name, b.address]
    out += [c.name for c in app_state.bookmark_manager.store.categories if c.id != "default"]
    out += [r.name for r in app_state.route_manager.store.routes]
    out += [c.name for c in app_state.route_manager.store.categories if c.id != "default"]
    try:
        from services.recent import get_manager
        out += [str(e.get("name") or "") for e in get_manager().list()]
    except Exception:
        logger.debug("diagnostics: recent places unavailable", exc_info=True)
    # One or two characters, or plain ASCII words such as "log" or "home",
    # would only punch holes into ordinary log text.
    return [n for n in out if n and (len(n) >= 5 or (len(n) >= 3 and not n.isascii()))]


def _device_names() -> dict[str, str]:
    from config import DEVICE_NAMES_FILE
    try:
        data = json.loads(Path(DEVICE_NAMES_FILE).read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except Exception:
        return {}


def _secrets(app_state) -> list[str]:
    from api.phone_control import _auth
    from services.pipi_mushroom import parse_cookie_header
    out = [app_state._google_geocode_key, app_state._arcgis_geocode_key,
           app_state._pipi_cookie, _auth.token, _auth.pin]
    try:
        # Short values ("1", "zh-TW") would match unrelated text.
        out += [v for v in parse_cookie_header(app_state._pipi_cookie).values() if len(v) >= 12]
    except Exception:
        pass
    return [s for s in out if s]


def _summary(app_state, client: dict[str, str], firewall_state: dict | None) -> dict:
    from api.device import _tunnels
    from config import APP_VERSION
    from services.firewall import is_admin

    dm = app_state.device_manager
    devices = []
    for udid in sorted(set(dm._connections) | set(app_state.simulation_engines)):
        conn = dm._connections.get(udid)
        eng = app_state.simulation_engines.get(udid)
        devices.append({
            "device": udid,
            "ios_version": getattr(conn, "ios_version", None),
            "connection_type": getattr(conn, "connection_type", None),
            "is_primary": udid == app_state._primary_udid,
            "state": eng.state.value if eng else None,
            "last_sim_kind": eng._last_sim_kind if eng else None,
            "last_write_at": _iso(eng.last_write_at) if eng else None,
            "last_write_error": eng.last_write_error if eng else None,
            "restore_status": eng.restore_status if eng else None,
        })
    return {
        "created_at": _iso(time.time()),
        "app_version": APP_VERSION,
        "packaged": bool(getattr(sys, "frozen", False)),
        "backend_uptime_s": round(time.time() - _STARTED),
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "arch": platform.machine(),
        "python": platform.python_version(),
        "pymobiledevice3": _package_version("pymobiledevice3"),
        "admin": is_admin(),
        "client": client,
        "devices": devices,
        "wifi_tunnels": [
            {"device": u, "running": bool(r.is_running())} for u, r in list(_tunnels.items())
        ],
        "firewall_mdns": firewall_state,
        "settings": {
            "geocode_provider": app_state._geocode_provider,
            "has_google_key": bool(app_state._google_geocode_key),
            "has_arcgis_key": bool(app_state._arcgis_geocode_key),
            "wifi_keepalive": app_state._wifi_keepalive_enabled,
            "mushroom_map": {
                "configured": app_state.pipi_client.configured,
                "source": app_state._pipi_cookie_source,
                "logged_in": app_state.pipi_client.login_ok,
                "sync_paused": app_state._pipi_sync_paused,
            },
        },
        "counts": {
            "bookmarks": len(app_state.bookmark_manager.store.bookmarks),
            "routes": len(app_state.route_manager.store.routes),
        },
    }


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds") if ts else None


def build_report(app_state, client: dict[str, str], log_dir: Path) -> bytes:
    """Blocking (PowerShell, file reading, regexes): call via to_thread."""
    from services import firewall

    fw: dict | None = None
    if sys.platform == "win32":
        state = firewall.query_state()
        fw = {"status": state["status"],
              "networks": [{"profile": n.get("profile"), "status": n.get("status")}
                           for n in state["networks"]]}

    names = _device_names()
    redact = Redactor(
        udids=[*app_state.device_manager._connections, *names],
        names=[*names.values(), *_names(app_state)],
        secrets=_secrets(app_state),
        user=getpass.getuser(),
        host=socket.gethostname(),
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("README.txt", _README)
        report = json.dumps(_summary(app_state, client, fw), ensure_ascii=False, indent=2)
        zf.writestr("report.json", redact(report))
        for name in _LOG_FILES:
            path = log_dir / name
            if path.exists():
                zf.writestr(name, redact(path.read_text(encoding="utf-8", errors="replace")))
    return buf.getvalue()
