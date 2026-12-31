"""Who may call which part of the API.

The server listens on the LAN because the phone page needs it, and any web
page open in a browser on this PC can send requests to 127.0.0.1. So:

* Desktop app: everything, from this PC only, proven by a random token that
  Electron creates per launch and adds to its own requests.
* Phone page: /phone and the phone part of /api/phone, from the LAN; those
  endpoints check the PIN-derived token themselves.
* Cookie-sync Chrome extension: login status and pushing the cookie.

Running from source without Electron there is no token; then requests from
this PC are accepted unless they come from a web page other than the Vite
dev server.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import secrets
import sys
from urllib.parse import urlsplit

logger = logging.getLogger("locwarp")

DESKTOP_HEADER = "x-locwarp-desktop"
DEV_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")

# Parts of /api/phone that belong to the desktop window, not to the phone.
_PHONE_DESKTOP_ONLY = {
    "/api/phone/info", "/api/phone/coord_format", "/api/phone/appearance",
    "/api/phone/map_layer", "/api/phone/firewall_repair", "/api/phone/rotate",
}


def load_desktop_token() -> str | None:
    """The token for this launch, or None when running from source without
    one. A packaged backend started by hand gets a token nobody knows, which
    leaves only the phone part usable."""
    # Removed from the environment so child processes do not inherit it.
    token = os.environ.pop("LOCWARP_DESKTOP_TOKEN", "").strip()
    if token:
        return token
    if getattr(sys, "frozen", False):
        logger.warning("Started without a desktop token; only the phone page is available")
        return secrets.token_hex(32)
    return None


def is_loopback(host: str | None) -> bool:
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return host == "localhost"
    mapped = getattr(ip, "ipv4_mapped", None)
    return (mapped or ip).is_loopback


def host_allowed(host_header: str | None) -> bool:
    """Only an IP address, a bare computer name or name.local. A public
    domain that an attacker points at this PC (DNS rebinding) is refused."""
    if not host_header:
        return False
    try:
        name = urlsplit(f"//{host_header}").hostname
    except ValueError:
        return False
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return "." not in name or name.endswith(".local")


class AccessGuard:
    """ASGI middleware, so it also covers WebSocket handshakes."""

    def __init__(self, app, token: str | None) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        refusal = self.check(scope)
        if refusal is None:
            await self.app(scope, receive, send)
            return
        logger.warning("Refused %s %s: %s", scope.get("method", "WS"), scope["path"], refusal)
        if scope["type"] == "websocket":
            await receive()  # websocket.connect
            await send({"type": "websocket.close", "code": 1008})
            return
        body = json.dumps({"detail": {"code": refusal, "message": "Not allowed"}}).encode()
        await send({"type": "http.response.start", "status": 403, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
        ]})
        await send({"type": "http.response.body", "body": body})

    def check(self, scope) -> str | None:
        """None when allowed, else the reason code."""
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        host = headers.get("host")
        if not host_allowed(host):
            return "bad_host"
        path = scope["path"]
        origin = headers.get("origin")
        local = is_loopback((scope.get("client") or (None,))[0])

        if local and self._is_desktop(headers, origin):
            return None

        if path == "/phone" or path.startswith("/phone/") or (
            path.startswith("/api/phone/") and path not in _PHONE_DESKTOP_ONLY
        ):
            # The page itself only ever calls its own origin.
            if origin is not None and urlsplit(origin).netloc != host:
                return "bad_origin"
            return None

        if local and scope["type"] == "http":
            method = scope["method"]
            from_extension = origin is not None and origin.startswith("chrome-extension://")
            # Chrome leaves Origin out of an extension's GET.
            if path == "/api/pipi/status" and method == "GET" and (origin is None or from_extension):
                return None
            if path == "/api/pipi/cookie" and method == "PUT" and from_extension:
                return None
        return "desktop_only"

    def _is_desktop(self, headers: dict[str, str], origin: str | None) -> bool:
        if self.token is not None:
            given = headers.get(DESKTOP_HEADER, "")
            return secrets.compare_digest(given.encode(), self.token.encode())
        return origin is None or origin in DEV_ORIGINS
