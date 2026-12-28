"""
User settings for agent-farm, persisted as settings.json next to the code, or where the
platform keeps the packaged app's settings (apppaths.data_dir: ~/Library/Application
Support/agent-farm on the Mac, ~/.config/agent-farm on Linux; override the path with
AGENT_FARM_SETTINGS). Command-line flags win for one run
but are not written back. Add a setting by adding a field with a default; unknown or
malformed keys in the file are ignored so an old file never breaks startup.

Which grange is reported to is set here: its address and its port, 127.0.0.1:7788 until
another is given. The settings panel writes them as they are typed. One run can be given
another grange without the file being touched, in the environment, in the words
agent-grange-viz takes for the grange it reads:

    AGENT_FARM_GRANGE=192.168.1.20          another address, the port as the file has it
    AGENT_FARM_GRANGE=192.168.1.20:17981    another address and another port
    AGENT_FARM_GRANGE=:17981                another port, the address as the file has it
    AGENT_FARM_GRANGE=[fd7a::5]:7788        an IPv6 address is in brackets before a port

The fingerprint a person confirmed for each grange is kept here too, by its address and port,
so that one is asked for once, whichever way the grange was named.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Mapping

import address
import grange
import grange_key
import grange_tls
from apppaths import data_dir

log = logging.getLogger("agent_farm.settings")

DEFAULT_PATH = data_dir() / "settings.json"
LEGACY_PATH = data_dir() / "monitor_settings.json"     # the name before the project was agent-farm
GRANGE_ENV = "AGENT_FARM_GRANGE"    # names the grange to report to, for one run: an address, an address
                                    # and a port, or a colon and a port (address.parse)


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
    # Where the grange's API is: an IP address or a host's name, and the port there (GRANGE_PORT
    # in the grange's .env). A host's name can hold a person's, so it stays out of repr() too.
    grange_host: str = field(default=grange.HOST, repr=False)
    grange_port: int = grange.DEFAULT_PORT
    # The TLS key each grange is held to: its address and port, as address.written() has them,
    # and the hash of the key that a person confirmed for it in the settings panel
    # (grange_tls.py). A grange that is not here is sent nothing. The addresses stay out of
    # repr() as grange_host does.
    grange_tls_keys: dict = field(default_factory=dict, repr=False)
    # The lead agent these sessions go under, and its group: the names the group's super user
    # made this computer's key for (make new-key in agent-grange). "" sends nothing. The id and
    # the key file's path can hold a person's name, so they stay out of repr() like the login.
    # The entry file beside the key file says both as well (grange_key.misfit): the id here has
    # to be the one it gives, and so has a group here that is not the default one; a group
    # left at the default is the entry file's.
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
        if address.port_of(s.grange_port) is None:
            log.warning("grange_port in %s is not a port; using %d", p.name, grange.DEFAULT_PORT)
            s.grange_port = grange.DEFAULT_PORT
        host = address.host_of(s.grange_host)               # as it is kept: a name in lower case
        if host is None:                                    # what it holds is not written out: it may be anything
            log.warning("grange_host in %s is not %s; using %s", p.name, address.ADDRESS_WORDS, grange.HOST)
        s.grange_host = host or grange.HOST
        s.grange_tls_keys = _tls_keys(s.grange_tls_keys, p.name)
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


def _tls_keys(saved: dict, name: str) -> dict:
    """What the settings file holds of the granges' TLS keys, with each address as it is
    looked up. An entry that is not an address, a port and a key's hash is left out, and the
    log says that one was: a grange it was meant for is asked about again, never sent to on
    half an entry."""
    out = {}
    for where, held in saved.items():
        try:
            host, port = address.parse(where)
        except ValueError:
            host = port = None
        if host is None or port is None or not grange_tls.is_hash(held):
            log.warning("grange_tls_keys in %s has an entry that is not an address, a port and a "
                        "key's hash (sha256: and 64 digits); it is passed over", name)
            continue
        out[address.written(host, port)] = held
    return out


def grange_named(environ: Mapping | None = None) -> tuple:
    """(address, port) as AGENT_FARM_GRANGE names them, each None where it names none. Both
    are None when it is not set, and when what it holds names no grange: the log says so, and
    nothing is taken from half of it."""
    text = (os.environ if environ is None else environ).get(GRANGE_ENV, "").strip()
    if not text:
        return None, None
    try:
        return address.parse(text)
    except ValueError as why:                               # what it holds is not written out either
        log.warning("%s does not name a grange (%s); using the settings", GRANGE_ENV, why)
        return None, None


def grange_place(settings: Settings, named: tuple | None = None) -> tuple:
    """(address, port) of the grange agent-farm reports to as it starts: what the environment
    names, and the settings' for whatever it does not. `named` is grange_named()'s when it
    has been read already, so that what it has to say of the environment is logged once."""
    host, port = grange_named() if named is None else named
    return host or settings.grange_host, port or settings.grange_port
