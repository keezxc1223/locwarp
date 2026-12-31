"""Remove private data from text that is stored in, or leaves through, logs.

``redact_secrets`` takes out credentials only and runs on every log line.
``Redactor`` is for the diagnostic report a user hands to someone else: it
also takes out device identifiers, coordinates, addresses, names and paths.
Identifiers become stable aliases (裝置-1, 裝置-2, ...) so the log can still
be followed.
"""

from __future__ import annotations

import logging
import re

MASK = "***"

_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:key|token|t|apikey|api_key|access_token|google_key|arcgis_key|signature)=)[^&\s\"'<>]+"
)
_FIELD_SECRET = re.compile(
    r"(?i)(\b(?:x-locwarp-token|x-locwarp-desktop|authorization|set-cookie|cookie|pipi_cookie|"
    r"google_geocode_key|arcgis_geocode_key|google_key|arcgis_key|x-goog-api-key)\b[\"']?\s*[:=]\s*)"
    r"(\"[^\"\n]*\"|'[^'\n]*'|[^\n]+)"
)


def redact_secrets(text: str) -> str:
    text = _QUERY_SECRET.sub(r"\1" + MASK, text)
    return _FIELD_SECRET.sub(r"\1" + MASK, text)


class RedactingFormatter(logging.Formatter):
    """Formats as usual, traceback included, then removes credentials."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


# May be part of a longer name, such as "pymobiledevice3-tunnel-<udid>".
_UDID = re.compile(r"(?i)(?<![0-9a-f])(?:[0-9a-f]{8}-[0-9a-f]{16}|[0-9a-f]{40})(?![0-9a-f])")
_UUID = re.compile(r"(?i)(?<![0-9a-f-])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![0-9a-f-])")
_MAC = re.compile(r"(?i)(?<![0-9a-f:-])[0-9a-f]{2}(?:([:-])[0-9a-f]{2})(?:\1[0-9a-f]{2}){4}(?![0-9a-f:-])")
# Needs "::" or all eight groups, so clock times never match.
_IPV6 = re.compile(
    r"(?i)(?<![0-9a-f:.])(?:"
    r"(?:[0-9a-f]{1,4}:){7}[0-9a-f]{1,4}"
    r"|(?:[0-9a-f]{1,4}:){1,7}:(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4})*)?"
    r"|::[0-9a-f]{1,4}(?::[0-9a-f]{1,4})+"
    r")(?:%\w+)?(?P<port>:\d{5})?(?![0-9a-f:])"
)
_IPV4 = re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?!\.?\d)")
_HOST_LOCAL = re.compile(r"[^\s\"'<>()\[\],;:/\\=]+\.local\b\.?")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_WIN_USER = re.compile(r"(?i)([a-z]:[\\/]+Users[\\/]+)[^\\/\r\n\"'<>|:*?]+")
_NIX_USER = re.compile(r"(/(?:home|Users)/)[^/\s\"']+")
_QUERY_TEXT = re.compile(r"(?i)([?&](?:q|query|text|address|singleline)=)[^&\s\"'<>]+")
_COORD_FIELD = re.compile(
    r"(?i)((?<![a-z])(?:lat|lng|lon|latitude|longitude|north|south|east|west)[\"']?\s*[=:]\s*[\"']?)-?\d+(?:\.\d+)?"
)
_COORD_PAIR = re.compile(r"(?<![\w.])-?\d{1,3}\.\d+(\s*,\s*|%2C)-?\d{1,3}\.\d+(?!\.?\d)")
# A lone number precise enough to be a coordinate. The lookarounds leave
# versions (0.2.224) alone.
_COORD_NUMBER = re.compile(r"(?<![\w.])-?\d{1,3}\.\d{4,}(?!\.?\d)")

_COORD = "<座標>"


class Redactor:
    """Stateful so that one value keeps one alias across every file."""

    def __init__(
        self,
        *,
        udids: list[str] | None = None,
        names: list[str] | None = None,
        secrets: list[str] | None = None,
        user: str | None = None,
        host: str | None = None,
    ) -> None:
        self._aliases: dict[tuple[str, str], str] = {}
        self._counts: dict[str, int] = {}
        for u in udids or []:
            self._alias("裝置", u)
        # Longest first, so a value contained in another cannot leave a tail.
        self._secrets = sorted({s for s in secrets or [] if s and len(s) >= 6}, key=len, reverse=True)
        literal = {n.strip(): "名稱" for n in names or [] if n and len(n.strip()) >= 2
                   and n.strip().lower() not in ("iphone", "ipad", "ipod touch")}
        if host and len(host) >= 3:
            literal[host] = "電腦"
        self._literal = {k.lower(): v for k, v in literal.items()}
        self._literal_re = (
            re.compile("|".join(re.escape(k) for k in sorted(literal, key=len, reverse=True)), re.I)
            if literal else None
        )
        self._user_re = (
            re.compile(r"(?<![\w])" + re.escape(user) + r"(?![\w])", re.I)
            if user and len(user) >= 3 and user.lower() not in ("user", "users", "admin") else None
        )

    def _alias(self, kind: str, value: str) -> str:
        key = (kind, value.lower())
        if key not in self._aliases:
            self._counts[kind] = self._counts.get(kind, 0) + 1
            self._aliases[key] = f"<{kind}-{self._counts[kind]}>"
        return self._aliases[key]

    def _ipv6(self, m: re.Match) -> str:
        port = m.group("port") or ""
        ip = m.group(0)[:len(m.group(0)) - len(port)]
        return m.group(0) if ip in ("::1", "::") else self._alias("IPv6", ip) + port

    def _ipv4(self, m: re.Match) -> str:
        ip = m.group(0)
        if ip.startswith("127.") or ip in ("0.0.0.0", "255.255.255.255"):
            return ip
        a, b = (int(x) for x in ip.split(".")[:2])
        private = a == 10 or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168)
        return self._alias("區網IP" if private else "IP", ip)

    def __call__(self, text: str) -> str:
        for s in self._secrets:
            text = text.replace(s, MASK)
        text = redact_secrets(text)
        text = _EMAIL.sub("<信箱>", text)
        text = _WIN_USER.sub(r"\1<使用者>", text)
        text = _NIX_USER.sub(r"\1<使用者>", text)
        text = _QUERY_TEXT.sub(r"\1<搜尋文字>", text)
        text = _UUID.sub(lambda m: self._alias("識別碼", m.group(0)), text)
        text = _UDID.sub(lambda m: self._alias("裝置", m.group(0)), text)
        text = _HOST_LOCAL.sub(lambda m: self._alias("主機", m.group(0)), text)
        if self._literal_re is not None:
            text = self._literal_re.sub(
                lambda m: self._alias(self._literal[m.group(0).lower()], m.group(0)), text)
        if self._user_re is not None:
            text = self._user_re.sub("<使用者>", text)
        text = _MAC.sub(lambda m: self._alias("MAC", m.group(0)), text)
        text = _IPV6.sub(self._ipv6, text)
        text = _IPV4.sub(self._ipv4, text)
        text = _COORD_FIELD.sub(r"\1" + _COORD, text)
        text = _COORD_PAIR.sub(_COORD, text)
        return _COORD_NUMBER.sub(_COORD, text)
