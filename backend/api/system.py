"""System utility endpoints — open files / folders for the user."""

import logging
import os
import subprocess
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/system", tags=["system"])

logger = logging.getLogger(__name__)


def _open_native(path: Path) -> None:
    """Open a file or folder with the OS default application.

    On Windows, when the calling process owns the foreground, a freshly
    spawned Explorer window opens *behind* it (Windows foreground lock).
    Call AllowSetForegroundWindow(ASFW_ANY) so the new Explorer process
    can claim foreground itself, then launch via Explorer directly so the
    window genuinely comes to front instead of just blinking in the
    taskbar.
    """
    if sys.platform == "win32":
        try:
            import ctypes
            ASFW_ANY = -1
            ctypes.windll.user32.AllowSetForegroundWindow(ASFW_ANY)
        except Exception:
            logger.debug("AllowSetForegroundWindow failed; explorer may open behind", exc_info=True)
        if path.is_dir():
            # explorer.exe with a folder path foregrounds the window reliably,
            # whereas os.startfile sometimes does not.
            subprocess.Popen(["explorer.exe", str(path)])
        else:
            os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


@router.post("/open-log")
async def open_log():
    """Open backend.log in the OS default text editor (Notepad on Windows)
    so the user can copy it for bug reports. Falls back to opening the
    log folder if the file is missing."""
    log_dir = Path.home() / ".locwarp" / "logs"
    log_file = log_dir / "backend.log"
    target = log_file if log_file.exists() else log_dir
    if not target.exists():
        log_dir.mkdir(parents=True, exist_ok=True)
        target = log_dir
    try:
        _open_native(target)
    except Exception as exc:
        logger.exception("Failed to open log path %s", target)
        raise HTTPException(status_code=500, detail={"code": "open_log_failed",
                                                     "message": f"無法開啟 log:{exc}"})
    return {"status": "opened", "path": str(target)}


@router.post("/open-log-folder")
async def open_log_folder():
    """Open the ~/.locwarp/logs folder in the file manager."""
    log_dir = Path.home() / ".locwarp" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    try:
        _open_native(log_dir)
    except Exception as exc:
        logger.exception("Failed to open log folder %s", log_dir)
        raise HTTPException(status_code=500, detail={"code": "open_log_failed",
                                                     "message": f"無法開啟資料夾:{exc}"})
    return {"status": "opened", "path": str(log_dir)}


class DiagnosticsRequest(BaseModel):
    # Facts only the desktop window knows. Unknown fields are dropped.
    electron: str = Field(default="", max_length=40)
    render_mode: str = Field(default="", max_length=20)
    language: str = Field(default="", max_length=20)


@router.post("/diagnostics")
async def export_diagnostics(req: DiagnosticsRequest):
    """The redacted diagnostic report as a ZIP download."""
    import asyncio
    from datetime import datetime
    from main import app_state
    from services.diagnostics import build_report
    try:
        data = await asyncio.to_thread(
            build_report, app_state, req.model_dump(), Path.home() / ".locwarp" / "logs")
    except Exception as exc:
        logger.exception("Building the diagnostic report failed")
        raise HTTPException(status_code=500, detail={
            "code": "diagnostics_failed", "message": f"無法產生診斷報告:{exc}"})
    name = f"locwarp-diagnostics-{datetime.now():%Y%m%d-%H%M%S}.zip"
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/shutdown")
async def shutdown():
    """Ask the backend to exit cleanly: settings saved, devices released."""
    from main import app_state
    if app_state.server is None:
        raise HTTPException(status_code=409, detail={
            "code": "shutdown_unavailable", "message": "Not running as a server process"})
    app_state.server.should_exit = True
    return {"status": "stopping"}
