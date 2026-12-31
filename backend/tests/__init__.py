"""Run from backend/:  python -m unittest discover -s tests -t .

Everything here works without a device, a network or the real ~/.locwarp.
"""
import os
import tempfile

# Before anything imports config: it derives the data folder from the home
# directory, and the tests must never touch the user's own files.
_home = tempfile.mkdtemp(prefix="locwarp-test-")
os.environ["USERPROFILE"] = os.environ["HOME"] = _home
os.environ["LOCWARP_DESKTOP_TOKEN"] = "test-desktop-token"
