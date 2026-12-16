from datetime import datetime, timezone
import json

import codex_sessions
import codex_status_hook
import grange


def _ts(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="milliseconds")


def test_hook_records_only_lifecycle_metadata(tmp_path):
    target = tmp_path / "events.jsonl"
    accepted = codex_status_hook.record({
        "hook_event_name": "PermissionRequest", "session_id": "thr_1", "turn_id": "turn_1",
        "tool_input": {"command": "private command"}, "transcript_path": "/private/transcript",
        "prompt": "private prompt", "cwd": "/private/project",
    }, target)

    assert accepted
    row = json.loads(target.read_text())
    assert set(row) == {"session_id", "turn_id", "event", "source", "received_at"}
    assert row["session_id"] == "thr_1"
    assert row["turn_id"] == "turn_1"
    assert row["event"] == "PermissionRequest"
    assert "private" not in target.read_text()


def test_hook_ignores_malformed_or_unrecognized_input(tmp_path):
    target = tmp_path / "events.jsonl"
    assert not codex_status_hook.record("not an object", target)
    assert not codex_status_hook.record({"hook_event_name": "PreToolUse", "session_id": "thr_1"}, target)
    assert not target.exists()


def test_install_merges_hooks_without_replacing_existing_settings_and_is_idempotent(tmp_path):
    target = tmp_path / "hooks.json"
    target.write_text(json.dumps({
        "description": "my hooks", "hooks": {
            "Stop": [{"hooks": [
                {"type": "command", "command": "echo keep"},
                {"type": "command", "command": "python3 '/tmp/codex-hook-pilot/codex_status_hook.py'"},
            ]}],
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo old agent-farm",
                                                "statusMessage": codex_status_hook.HOOK_MARKER}]}],
        },
    }))

    codex_status_hook.install_config("python3 main.py --codex-hook", target)
    codex_status_hook.install_config("python3 main.py --codex-hook", target)
    config = json.loads(target.read_text())

    assert config["description"] == "my hooks"
    assert config["hooks"]["Stop"][0]["hooks"] == [{"type": "command", "command": "echo keep"}]
    for event in codex_status_hook.HOOK_EVENTS:
        installed = [handler for group in config["hooks"][event] for handler in group["hooks"]
                     if handler.get("statusMessage") == codex_status_hook.HOOK_MARKER]
        assert len(installed) == 1
        assert installed[0]["command"] == "python3 main.py --codex-hook"

    codex_status_hook.remove_config(target)
    removed = json.loads(target.read_text())
    assert removed["hooks"]["Stop"][0]["hooks"][0]["command"] == "echo keep"
    assert "UserPromptSubmit" not in removed["hooks"]


def test_install_refuses_malformed_config_without_overwriting(tmp_path):
    target = tmp_path / "hooks.json"
    target.write_text("{broken")
    try:
        codex_status_hook.install_config("hook", target)
    except ValueError as exc:
        assert "cannot read existing" in str(exc)
    else:
        raise AssertionError("malformed Codex config should be preserved")
    assert target.read_text() == "{broken"


def test_read_events_keeps_latest_valid_event_per_session(tmp_path, monkeypatch):
    pilot = tmp_path / "pilot.jsonl"
    current = tmp_path / "events.jsonl"
    pilot.write_text(json.dumps({"session_id": "thr_1", "event": "Stop", "received_at": _ts(100)}) + "\n")
    current.write_text("malformed\n" + json.dumps({
        "session_id": "thr_1", "event": "PermissionRequest", "turn_id": "turn_2",
        "received_at": _ts(110), "tool_input": "must not be read",
    }) + "\n")
    monkeypatch.setattr(codex_sessions, "PILOT_EVENTS_FILE", pilot)
    monkeypatch.setattr(codex_sessions, "EVENTS_FILE", current)

    got = codex_sessions._read_events()

    assert got["thr_1"]["event"] == "PermissionRequest"
    assert got["thr_1"]["turn_id"] == "turn_2"
    assert "tool_input" not in got["thr_1"]


def test_invalid_event_timestamp_remains_unknown_locally(tmp_path, monkeypatch):
    current = tmp_path / "events.jsonl"
    current.write_text(json.dumps({"session_id": "thr_bad_time", "event": "Stop",
                                   "received_at": "not a timestamp"}) + "\n")
    monkeypatch.setattr(codex_sessions, "PILOT_EVENTS_FILE", tmp_path / "missing.jsonl")
    monkeypatch.setattr(codex_sessions, "EVENTS_FILE", current)
    event = codex_sessions._read_events(now=100)["thr_bad_time"]
    assert codex_sessions._event_status(event, 101)[0] == "unknown"


def test_event_state_transitions_and_expiry():
    assert codex_sessions._event_status({"event": "UserPromptSubmit", "_received_ts": 100}, 101) == ("busy", 100)
    assert codex_sessions._event_status({"event": "PreModelRequest", "_received_ts": 100}, 100 + 901)[0] == "unknown"
    assert codex_sessions._event_status({"event": "PermissionRequest", "_received_ts": 100}, 100 + 1799)[0] == "waiting"
    assert codex_sessions._event_status({"event": "PermissionRequest", "_received_ts": 100}, 100 + 1801)[0] == "unknown"
    assert codex_sessions._event_status({"event": "Stop", "_received_ts": 100}, 10_000)[0] == "idle"
    assert codex_sessions._event_status({"event": "Interrupt", "_received_ts": 100}, 101)[0] == "idle"
    assert codex_sessions._event_status({"event": "SessionEnd", "_received_ts": 100}, 101)[0] == "dead"
    assert codex_sessions._event_status({"event": "SessionStart", "_received_ts": 100}, 101)[0] == "unknown"


def test_exact_thread_metadata_maps_into_existing_instance_contract(monkeypatch):
    class FakeAppServer:
        def __init__(self):
            self.requested = []

        def metadata(self, session_id):
            self.requested.append(session_id)
            return {"id": session_id, "name": "agent-farm #42", "cwd": "/Users/me/agent-farm",
                    "status": {"type": "notLoaded"}, "preview": "must not be copied"}

    fake = FakeAppServer()
    monkeypatch.setattr(codex_sessions, "_metadata_cache", {})
    monkeypatch.setattr(codex_sessions, "_app_server", lambda: fake)
    event = {"event": "PermissionRequest", "turn_id": "turn_1", "_received_ts": 200}
    metadata = codex_sessions._read_metadata("thr_codex_1", 201)
    inst = codex_sessions._as_instance("thr_codex_1", event, metadata, 201)

    assert fake.requested == ["thr_codex_1"]
    assert (inst.name, inst.status, inst.cwd, inst.entrypoint) == (
        "agent-farm #42", "waiting", "/Users/me/agent-farm", "codex-desktop"
    )
    assert not hasattr(inst, "preview")
    payload, count = grange.report([inst], [{"pattern": "agent-farm #42", "enabled": True}], "joao")
    assert count == 1
    assert payload == [{"owner": "joao", "name": "agent-farm #42", "state": "waiting"}]


def test_unknown_or_missing_metadata_is_visible_locally_but_never_shared():
    event = {"event": "PermissionRequest", "turn_id": "turn_1", "_received_ts": 200}
    inst = codex_sessions._as_instance("thr_codex_2", event, None, 201)

    assert inst.status == "unknown"
    assert inst.name == "Codex session codex_2"
    payload, count = grange.report([inst], [{"pattern": ".*", "enabled": True}], "joao")
    assert count == 0
    assert payload == []


def test_snapshot_combines_hook_state_with_metadata_without_listing_threads(tmp_path, monkeypatch):
    events = tmp_path / "events.jsonl"
    events.write_text(json.dumps({
        "session_id": "thr_codex_3", "event": "Stop", "received_at": _ts(100),
    }) + "\n")
    monkeypatch.setattr(codex_sessions, "EVENTS_FILE", events)
    monkeypatch.setattr(codex_sessions, "PILOT_EVENTS_FILE", tmp_path / "missing.jsonl")
    monkeypatch.setattr(codex_sessions, "_read_metadata", lambda sid, now: {
        "id": sid, "name": "Codex review #5", "cwd": "/repo", "status": {"type": "notLoaded"},
    })

    sessions = codex_sessions.snapshot(now=101)

    assert len(sessions) == 1
    assert (sessions[0].name, sessions[0].status, sessions[0].cwd) == ("Codex review #5", "idle", "/repo")
    assert sessions[0].alive

    ended = codex_sessions._as_instance("thr_codex_3", {
        "event": "SessionEnd", "_received_ts": 100,
    }, {"name": "Codex review #5", "cwd": "/repo"}, 101)
    assert ended.status == "dead"
    assert not ended.alive
