#!/usr/bin/env python3
"""Record only Codex lifecycle metadata for agent-farm; never steer the session.

    codex_status_hook.py EVENTS_FILE      (one event, as JSON on standard input)

Codex runs this on every event and waits for it, so it imports nothing of agent-farm's: the
installed command names the file to write. (The packaged app has no Python to run a script
with: there the command is the app's own core with --codex-hook, which main.py sees to first.)
A command installed without a file still works, and asks apppaths for it.
"""
from __future__ import annotations

import fcntl
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ALLOWED = {"SessionStart", "UserPromptSubmit", "PreModelRequest", "PermissionRequest",
           "PostToolUse", "Stop", "Interrupt", "SessionEnd"}
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PreModelRequest", "PermissionRequest",
               "PostToolUse", "Stop", "Interrupt", "SessionEnd")
TRIM_OVER_BYTES = 4 * 1024 * 1024      # an events file larger than this loses its oldest rows,
TRIM_TO_BYTES = 2 * 1024 * 1024        # down to this many bytes: as much as codex_sessions reads
HOOK_MARKER = "Reporting Codex session state to agent-farm"


def record(event: object, path: Path) -> bool:
    if not isinstance(event, dict):
        return False
    name = event.get("hook_event_name")
    session_id = event.get("session_id")
    if name not in ALLOWED or not isinstance(session_id, str) or not session_id:
        return False
    turn_id = event.get("turn_id")
    agent_id = event.get("agent_id")            # set when the event is a subagent's
    source = event.get("source")
    row = {
        "session_id": session_id,
        "turn_id": turn_id if isinstance(turn_id, str) else None,
        "agent_id": agent_id if isinstance(agent_id, str) else None,
        "event": name,
        "source": source if name == "SessionStart" and isinstance(source, str) else None,
        "received_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_APPEND | os.O_RDWR, 0o600), "a+b") as f:
        fcntl.flock(f, fcntl.LOCK_EX)           # until it closes
        f.write((json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8"))
        f.flush()
        if f.seek(0, os.SEEK_END) > TRIM_OVER_BYTES:
            f.seek(-TRIM_TO_BYTES, os.SEEK_END)
            f.readline()                        # the rest of a row cut in two
            recent = f.read()
            f.truncate(0)                       # in place: a hook waiting for the lock has this file open
            f.write(recent)
    return True


def _is_agent_farm_handler(handler: object) -> bool:
    return isinstance(handler, dict) and handler.get("statusMessage") == HOOK_MARKER


def install_config(command: str, config_path: Path | None = None) -> Path:
    """Merge the agent-farm hooks into Codex's user hooks file without replacing other hooks."""
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    config_path = config_path or codex_home / "hooks.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        config = json.loads(config_path.read_text()) if config_path.exists() else {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read existing Codex hooks file: {exc.__class__.__name__}") from exc
    if not isinstance(config, dict):
        raise ValueError("existing Codex hooks file must contain a JSON object")
    hooks = config.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("existing Codex hooks field must contain a JSON object")
    for event in HOOK_EVENTS:
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"existing {event} hooks must be a JSON array")
        kept_groups = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                kept_groups.append(group)
                continue
            handlers = [h for h in group["hooks"] if not _is_agent_farm_handler(h)]
            if handlers:
                kept_groups.append({**group, "hooks": handlers})
        kept_groups.append({"hooks": [{"type": "command", "command": command,
                                       "timeout": 2, "statusMessage": HOOK_MARKER}]})
        hooks[event] = kept_groups
    _write_config(config_path, config)
    return config_path


def remove_config(config_path: Path | None = None) -> Path:
    """Remove only handlers previously marked as agent-farm hooks."""
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    config_path = config_path or codex_home / "hooks.json"
    try:
        config = json.loads(config_path.read_text())
    except FileNotFoundError:
        return config_path
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read existing Codex hooks file: {exc.__class__.__name__}") from exc
    if not isinstance(config, dict) or not isinstance(config.get("hooks", {}), dict):
        raise ValueError("existing Codex hooks file must contain a JSON object")
    hooks = config.get("hooks", {})
    for event in HOOK_EVENTS:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        kept_groups = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                kept_groups.append(group)
                continue
            handlers = [h for h in group["hooks"] if not _is_agent_farm_handler(h)]
            if handlers:
                kept_groups.append({**group, "hooks": handlers})
        if kept_groups:
            hooks[event] = kept_groups
        else:
            hooks.pop(event, None)
    if not hooks:
        config.pop("hooks", None)
    _write_config(config_path, config)
    return config_path


def _write_config(config_path: Path, config: dict) -> None:
    config_path = config_path.resolve()         # a link (into a dotfiles repo, say) stays a link
    content = (json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    fd, temp_name = tempfile.mkstemp(prefix=".hooks.json.", dir=config_path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_name, config_path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def hook_config(command: str) -> dict:
    """Config snippet for manual review/merge, when the user does not install from CLI."""
    return {
        "description": "Agent-farm Codex session status hook (metadata only)",
        "hooks": {event: [{"hooks": [{"type": "command", "command": command,
                                      "timeout": 2, "statusMessage": HOOK_MARKER}]}]
                  for event in HOOK_EVENTS},
    }


def main(events_file: str = "") -> int:
    try:
        event = json.loads(sys.stdin.buffer.read())     # all of it: prompts and tool output can be large
        if not events_file:
            from apppaths import codex_events_file
            events_file = str(codex_events_file())
        record(event, Path(events_file))
    except Exception:
        # A monitoring hook must not interrupt or block the user's Codex session.
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:2]))
