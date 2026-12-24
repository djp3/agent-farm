"""
User settings for agent-farm, persisted as settings.json next to the code, or where the
platform keeps the packaged app's settings (apppaths.data_dir: ~/Library/Application
Support/agent-farm on the Mac, ~/.config/agent-farm on Linux; override the path with
AGENT_FARM_SETTINGS). Command-line flags win for one run
but are not written back. Add a setting by adding a field with a default; unknown or
malformed keys in the file are ignored so an old file never breaks startup.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

import grange
import grange_key
from apppaths import data_dir

log = logging.getLogger("agent_farm.settings")

DEFAULT_PATH = data_dir() / "settings.json"
LEGACY_PATH = data_dir() / "monitor_settings.json"     # the name before the project was agent-farm


@dataclass
class Settings:
    show_status_text: bool = False      # status word + age in rows (colorblind aid); color otherwise
    ordering: str = "attention"         # default instance ordering at launch
    show_usage: bool = False            # usage graph open at launch
    show_projects: bool = False         # project graph open at launch
    align_columns: bool = True          # pad names to a fixed column so activity text lines up
    show_limits: bool = False           # plan limits (/usage) in the usage panel; reads Claude Code's sign-in
    show_expiring: bool = True          # the expiring pane: sessions Claude Code deletes next, with keep
    name_column_width: int = 26         # width of that name column (edit here; not in the panel)
    usage_width: int = 49               # the usage column's width; drag the line beside it
    # Sessions reported to agent-grange: those whose name a pattern that is on matches.
    # Each entry is {"pattern": a Python regular expression, "enabled": bool}; see grange.py.
    grange_patterns: list = field(default_factory=list)
    grange_report: bool = False         # push them to the grange on this Mac (g turns it on and off)
    # The GitHub login sent as their owner; "" uses gh's sign-in. Kept out of repr(), which
    # the settings panel logs on every change: the log carries no login.
    grange_owner: str = field(default="", repr=False)
    grange_port: int = grange.DEFAULT_PORT   # GRANGE_PORT in the grange's .env (edit here; not in the panel)
    # The lead agent these sessions go under, and its group: the names the group's super user
    # made this computer's key for (make new-key in agent-grange). "" sends nothing. The id and
    # the key file's path can hold a person's name, so they stay out of repr() like the login.
    grange_lead_agent: str = field(default="", repr=False)
    grange_group: str = grange_key.DEFAULT_GROUP
    # The key file; "" looks where make new-key leaves one (grange_key.key_file). Its
    # passphrase is never kept here: see Desktop.keep_secret.
    grange_key_file: str = field(default="", repr=False)

    @classmethod
    def path(cls) -> Path:
        override = os.environ.get("AGENT_FARM_SETTINGS") or os.environ.get("CLAUDE_MONITOR_SETTINGS")
        return Path(override or DEFAULT_PATH)

    @classmethod
    def _migrate_legacy(cls, p: Path) -> None:
        """Carry a monitor_settings.json over to settings.json once, so nothing is lost."""
        if p == DEFAULT_PATH and not p.exists() and LEGACY_PATH.exists():
            try:
                os.replace(LEGACY_PATH, p)
                log.info("moved %s to %s", LEGACY_PATH.name, p.name)
            except OSError as e:
                log.warning("could not rename %s: %r", LEGACY_PATH, e)

    @classmethod
    def load(cls) -> "Settings":
        s = cls()
        p = cls.path()
        cls._migrate_legacy(p)
        try:
            data = json.loads(p.read_text())
        except FileNotFoundError:
            return s
        except Exception as e:
            log.warning("could not read %s: %r (using defaults)", p, e)
            return s
        if not isinstance(data, dict):
            return s
        for f in fields(cls):
            if f.name in data and isinstance(data[f.name], type(getattr(s, f.name))):
                setattr(s, f.name, data[f.name])
        s.grange_patterns = grange.clean(s.grange_patterns)
        if s.grange_owner and not grange.LOGIN.fullmatch(s.grange_owner):
            log.warning("grange_owner in %s is not a GitHub login; using gh's sign-in", p.name)
            s.grange_owner = ""
        if isinstance(s.grange_port, bool) or not 0 < s.grange_port < 65536:
            log.warning("grange_port in %s is not a port; using %d", p.name, grange.DEFAULT_PORT)
            s.grange_port = grange.DEFAULT_PORT
        if s.grange_lead_agent and not grange_key.ID.fullmatch(s.grange_lead_agent):
            log.warning("grange_lead_agent in %s is not a lead agent id (%s); nothing is sent without one",
                        p.name, grange_key.ID_WORDS)
            s.grange_lead_agent = ""
        if not grange_key.ID.fullmatch(s.grange_group):
            log.warning("grange_group in %s is not a group's name (%s); using %r",
                        p.name, grange_key.ID_WORDS, grange_key.DEFAULT_GROUP)
            s.grange_group = grange_key.DEFAULT_GROUP
        return s

    def save(self) -> None:
        p = self.path()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(asdict(self), indent=2) + "\n")
            os.replace(tmp, p)
        except Exception as e:
            log.warning("could not write %s: %r", p, e)
