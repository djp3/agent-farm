"""
Where agent-farm keeps its own files.

Run from a checkout (the supervisor / `python main.py` flow) everything stays next to
the code: logs/ and settings.json. Run as the packaged app (PyInstaller sets sys.frozen) the
code is read-only, so the platform says where they go (desktop.py): on the Mac
~/Library/Logs/agent-farm and ~/Library/Application Support/agent-farm, on Linux the XDG
state and config folders.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import desktop

APP_NAME = "agent-farm"
FROZEN = bool(getattr(sys, "frozen", False))
CODE_DIR = Path(__file__).resolve().parent


def log_dir() -> Path:
    if FROZEN:
        return desktop.current().app_log_dir(APP_NAME)
    return CODE_DIR / "logs"


def data_dir() -> Path:
    if FROZEN:
        return desktop.current().app_data_dir(APP_NAME)
    return CODE_DIR


def codex_events_file() -> Path:
    """Where the Codex hook records events and codex_sessions reads them. Codex has one set of
    hooks per user, so a checkout shares the packaged app's file rather than keep its own."""
    chosen = os.environ.get("AGENT_FARM_CODEX_EVENTS_FILE")
    return Path(chosen) if chosen else desktop.current().app_data_dir(APP_NAME) / "codex-events.jsonl"


def opencode_db() -> Path:
    """Where OpenCode keeps its session database, which agent-farm only reads. OpenCode 2.x
    uses the XDG data root on every platform; AGENT_FARM_OPENCODE_DB moves it."""
    chosen = os.environ.get("AGENT_FARM_OPENCODE_DB")
    if chosen:
        return Path(chosen)
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg and os.path.isabs(xdg):
        return Path(xdg) / "opencode" / "opencode.db"
    return Path.home() / ".local" / "share" / "opencode" / "opencode.db"


def app_version() -> str:
    """The release number without a leading v, or "" if unknown. The Mac app passes its
    bundle version in AGENT_FARM_VERSION; a run from a checkout reads the VERSION file."""
    v = os.environ.get("AGENT_FARM_VERSION", "").strip()
    if not v:
        try:
            v = (CODE_DIR / "VERSION").read_text().strip()
        except OSError:
            v = ""
    return v.removeprefix("v")
