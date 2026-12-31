"""Encrypt small secrets (site cookie, API keys) before they go to disk.

Uses Windows DPAPI: only this Windows account on this PC can read them back,
so a copied or shared settings.json carries nothing usable. Elsewhere, or if
DPAPI is unavailable, the value is stored as it is.
"""

from __future__ import annotations

import base64
import logging
import sys

logger = logging.getLogger(__name__)

_PREFIX = "dpapi:"


def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    src = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    dst = Blob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    fn.restype = wintypes.BOOL
    # 0x1 = CRYPTPROTECT_UI_FORBIDDEN
    if not fn(ctypes.byref(src), None, None, None, None, 0x1, ctypes.byref(dst)):
        raise OSError(ctypes.get_last_error(), "DPAPI call failed")
    try:
        return ctypes.string_at(dst.pbData, dst.cbData)
    finally:
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree(ctypes.cast(dst.pbData, ctypes.c_void_p))


def protect(value: str) -> str:
    if not value or sys.platform != "win32":
        return value
    try:
        return _PREFIX + base64.b64encode(_dpapi(value.encode("utf-8"), True)).decode("ascii")
    except Exception:
        logger.warning("Could not encrypt a setting; storing it unencrypted", exc_info=True)
        return value


def unprotect(value: str) -> str | None:
    """The original value, or None when it cannot be decrypted here (another
    Windows account or PC). Values stored by older versions pass through."""
    if not value.startswith(_PREFIX):
        return value
    try:
        return _dpapi(base64.b64decode(value[len(_PREFIX):]), False).decode("utf-8")
    except Exception:
        logger.warning("A stored setting could not be decrypted on this PC; it has to be entered again")
        return None
