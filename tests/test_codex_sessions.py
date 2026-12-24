from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

import apppaths
import codex_sessions
import codex_status_hook
import collector
import desktop
import grange
import main

ROOT = Path(__file__).resolve().parent.parent
EVENT = json.dumps({"hook_event_name": "Stop", "session_id": "thr_1"})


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
    assert set(row) == {"session_id", "turn_id", "agent_id", "event", "source", "received_at"}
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
    current = tmp_path / "events.jsonl"
    current.write_text(json.dumps({"session_id": "thr_1", "event": "Stop", "received_at": _ts(100)}) + "\nmalformed\n" + json.dumps({
        "session_id": "thr_1", "event": "PermissionRequest", "turn_id": "turn_2",
        "received_at": _ts(110), "tool_input": "must not be read",
    }) + "\n")
    monkeypatch.setattr(codex_sessions, "EVENTS_FILE", current)

    got = codex_sessions._read_events()

    assert got["thr_1"]["event"] == "PermissionRequest"
    assert got["thr_1"]["turn_id"] == "turn_2"
    assert "tool_input" not in got["thr_1"]


def test_invalid_event_timestamp_remains_unknown_locally(tmp_path, monkeypatch):
    current = tmp_path / "events.jsonl"
    current.write_text(json.dumps({"session_id": "thr_bad_time", "event": "Stop",
                                   "received_at": "not a timestamp"}) + "\n")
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
    metadata = codex_sessions._look_up("thr_codex_1", 201)
    inst = codex_sessions._as_instance("thr_codex_1", event, metadata, 201)

    assert fake.requested == ["thr_codex_1"]
    assert (inst.name, inst.status, inst.cwd, inst.entrypoint) == (
        "agent-farm #42", "waiting", "/Users/me/agent-farm", "codex-desktop"
    )
    assert not hasattr(inst, "preview")
    payload, count = grange.report([inst], [{"pattern": "agent-farm #42", "enabled": True}], "joao")
    assert count == 1
    assert payload == [{"github_account": "joao", "agent_name": "agent-farm #42", "state": "waiting"}]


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


@pytest.mark.parametrize("platform, folder", [
    ("darwin", "Library/Application Support/agent-farm"),
    ("linux", ".config/agent-farm"),
])
def test_the_events_file_is_in_the_platforms_folder_from_a_checkout_too(monkeypatch, tmp_path, platform, folder):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("HOME", str(tmp_path))
    for var in ("AGENT_FARM_CODEX_EVENTS_FILE", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(var, raising=False)
    assert not apppaths.FROZEN
    assert apppaths.codex_events_file() == tmp_path / folder / "codex-events.jsonl"
    monkeypatch.setenv("AGENT_FARM_CODEX_EVENTS_FILE", str(tmp_path / "chosen.jsonl"))
    assert apppaths.codex_events_file() == tmp_path / "chosen.jsonl"


def test_the_hook_writes_where_its_command_says_and_loads_nothing_of_agent_farms(tmp_path):
    """Codex waits for the hook on every event, so it must stay a small program."""
    target = tmp_path / "some folder" / "events.jsonl"
    code = ("import runpy, sys; sys.argv = ['hook', sys.argv[1]]\n"
            "try: runpy.run_path('codex_status_hook.py', run_name='__main__')\n"
            "except SystemExit as done: assert done.code == 0\n"
            "print(sorted({'apppaths', 'desktop', 'mac_desktop', 'linux_desktop', 'collector'} & set(sys.modules)))")
    done = subprocess.run([sys.executable, "-c", code, str(target)], input=EVENT, capture_output=True, text=True, cwd=ROOT)
    assert (done.returncode, done.stdout.strip()) == (0, "[]"), done.stderr
    assert json.loads(target.read_text())["event"] == "Stop"


def test_a_hook_installed_before_its_command_named_the_file_still_records(tmp_path):
    target = tmp_path / "events.jsonl"
    env = {**os.environ, "AGENT_FARM_CODEX_EVENTS_FILE": str(target)}
    for command in (["codex_status_hook.py"], ["main.py", "--codex-hook"]):
        done = subprocess.run([sys.executable, *command], input=EVENT, capture_output=True, text=True, cwd=ROOT, env=env)
        assert (done.returncode, done.stdout) == (0, ""), done.stderr
    assert len(target.read_text().splitlines()) == 2


def test_the_installed_command_names_the_file_the_collector_reads(tmp_path):
    """Run the command exactly as Codex would, through a shell, with a space in the path."""
    target = tmp_path / "Application Support" / "events.jsonl"
    env = {**os.environ, "AGENT_FARM_CODEX_EVENTS_FILE": str(target)}
    printed = subprocess.run([sys.executable, "main.py", "--print-codex-hooks"], capture_output=True, text=True,
                             cwd=ROOT, env=env, check=True).stdout
    command = json.loads(printed)["hooks"]["Stop"][0]["hooks"][0]["command"]
    env.pop("AGENT_FARM_CODEX_EVENTS_FILE")                # the command alone must say where
    subprocess.run(command, shell=True, input=EVENT, text=True, env=env, check=True, cwd=tmp_path)
    assert json.loads(target.read_text())["session_id"] == "thr_1"


def test_without_a_codex_to_ask_the_session_is_still_listed(monkeypatch):
    class NoCodex:
        def codex_executable(self):
            return ""

    monkeypatch.setattr(desktop, "current", NoCodex)
    monkeypatch.setattr(codex_sessions, "_client", None)
    monkeypatch.setattr(codex_sessions, "_metadata_cache", {})
    monkeypatch.setattr(codex_sessions, "_server_retry_after", 0.0)
    monkeypatch.setattr(codex_sessions, "_read_events", lambda now: {"thr_codex_4": {"event": "Stop", "_received_ts": 100}})
    assert codex_sessions._look_up("thr_codex_4", 101) is None
    [inst] = codex_sessions.snapshot(now=101)
    assert (inst.name, inst.status) == ("Codex session codex_4", "unknown")


def test_rows_that_make_no_sense_never_hide_the_other_sessions(tmp_path, monkeypatch):
    events = tmp_path / "events.jsonl"
    rows = [{"session_id": "thr_ok", "event": "Stop", "received_at": _ts(100)},
            {"session_id": "thr_no_time", "event": "Stop"},
            {"session_id": "thr_list", "event": ["Stop"], "received_at": _ts(100)},
            {"session_id": "thr_object", "event": {"name": "Stop"}, "received_at": _ts(100)},
            {"session_id": ["thr_x"], "event": "Stop", "received_at": _ts(100)}, ["not", "an", "object"], 7]
    events.write_text("".join(json.dumps(row) + "\n" for row in rows))
    monkeypatch.setattr(codex_sessions, "EVENTS_FILE", events)
    got = codex_sessions._read_events(now=101)
    assert set(got) == {"thr_ok", "thr_no_time"}
    assert codex_sessions._event_status(got["thr_ok"], 101)[0] == "idle"
    assert codex_sessions._event_status(got["thr_no_time"], 101)[0] == "unknown"


def _write(path, *rows):
    """Event rows as (event, seconds) or (event, seconds, more fields), all for session thr_1."""
    path.write_text("".join(json.dumps({"session_id": "thr_1", "event": row[0], "received_at": _ts(row[1])
                                        if isinstance(row[1], (int, float)) else row[1],
                                        **(row[2] if len(row) > 2 else {})}) + "\n" for row in rows))


@pytest.fixture
def state(tmp_path, monkeypatch):
    """Write these rows as the events file, and say what thr_1's state then is at `now`."""
    target = tmp_path / "events.jsonl"
    monkeypatch.setattr(codex_sessions, "EVENTS_FILE", target)

    def state(*rows, now):
        _write(target, *rows)
        return codex_sessions._event_status(codex_sessions._read_events(now=now)["thr_1"], now)[0]
    return state


def test_the_last_event_written_wins_whatever_its_time_says(state):
    assert state(("PermissionRequest", "garbage"), ("UserPromptSubmit", 100), now=101) == "busy"
    # the clock is set back ten minutes after the approval was asked for
    assert state(("PermissionRequest", 700), ("Stop", 100), now=101) == "idle"


def test_compacting_the_conversation_does_not_change_the_state(state):
    compact = ("SessionStart", 101, {"source": "compact"})
    assert state(("UserPromptSubmit", 100), compact, now=102) == "busy"
    assert state(("Stop", 100), compact, now=102) == "idle"
    assert state(compact, now=102) == "unknown"                     # nothing known before it
    assert state(("Stop", 100), ("SessionStart", 101, {"source": "resume"}), now=102) == "unknown"


def test_an_approval_stays_asked_for_while_other_tools_finish(state):
    asked, done = ("PermissionRequest", 100), ("PostToolUse", 110)
    assert state(asked, done, now=111) == "waiting"
    assert state(asked, done, ("PreModelRequest", 120), now=121) == "busy"     # every tool is done
    for over in ("Stop", "Interrupt"):
        assert state(asked, done, (over, 120), now=121) == "idle"
    assert state(asked, done, ("UserPromptSubmit", 120), now=121) == "busy"
    late = 100 + codex_sessions.WAITING_TTL_S + 1
    assert state(asked, ("PostToolUse", late - 5), now=late) == "busy"         # asked too long ago


def test_one_agents_progress_does_not_answer_for_another(state):
    sub = {"agent_id": "agent_7"}
    asked = ("PermissionRequest", 100, sub)
    assert state(asked, ("PreModelRequest", 110), now=111) == "waiting"        # the main agent goes on
    assert state(asked, ("PreModelRequest", 110, {"agent_id": "agent_8"}), now=111) == "waiting"
    assert state(asked, ("PreModelRequest", 110, sub), now=111) == "busy"
    assert state(asked, ("Stop", 110), now=111) == "idle"                      # the turn is over


def test_waiting_is_counted_from_when_it_was_asked(tmp_path, monkeypatch):
    target = tmp_path / "events.jsonl"
    monkeypatch.setattr(codex_sessions, "EVENTS_FILE", target)
    _write(target, ("PermissionRequest", 100), ("PostToolUse", 160))
    assert codex_sessions._event_status(codex_sessions._read_events(now=200)["thr_1"], 200) == ("waiting", 100)


def test_an_event_with_a_large_prompt_or_tool_output_is_recorded(tmp_path):
    target = tmp_path / "events.jsonl"
    event = {"hook_event_name": "PostToolUse", "session_id": "thr_1", "tool_response": "private " * 500_000}
    subprocess.run([sys.executable, "codex_status_hook.py", str(target)], input=json.dumps(event), text=True, cwd=ROOT, check=True)
    assert json.loads(target.read_text())["event"] == "PostToolUse"
    assert "private" not in target.read_text()


def test_ended_and_silent_sessions_leave_the_list(tmp_path, monkeypatch):
    events, asked = tmp_path / "events.jsonl", []
    now = 1_000_000
    ages = {"ended": ("SessionEnd", codex_sessions.ENDED_KEEP_S - 5), "long_ended": ("SessionEnd", codex_sessions.ENDED_KEEP_S + 5),
            "idle": ("Stop", codex_sessions.QUIET_KEEP_S - 5), "silent": ("Stop", codex_sessions.QUIET_KEEP_S + 5)}
    events.write_text("".join(json.dumps({"session_id": sid, "event": event, "received_at": _ts(now - age)}) + "\n"
                              for sid, (event, age) in ages.items()))
    monkeypatch.setattr(codex_sessions, "EVENTS_FILE", events)
    monkeypatch.setattr(codex_sessions, "_read_metadata", lambda sid, now: asked.append(sid) or {"name": sid, "cwd": "/repo"})
    rows = codex_sessions.snapshot(now=now)
    assert [(i.name, i.status) for i in rows] == [("ended", "dead"), ("idle", "idle")]
    assert asked == ["ended", "idle"]                    # and Codex is not asked about the others


def test_an_ended_session_without_a_title_is_not_shown_as_a_live_one(tmp_path, monkeypatch):
    events = tmp_path / "events.jsonl"
    monkeypatch.setattr(codex_sessions, "EVENTS_FILE", events)
    for thread in (None, {"name": None, "cwd": "/repo"}):          # deleted; never given a title
        monkeypatch.setattr(codex_sessions, "_read_metadata", lambda sid, now: thread)
        _write(events, ("Stop", 100), ("SessionEnd", 110))
        assert codex_sessions.snapshot(now=111) == []
        _write(events, ("Stop", 100))
        assert [(i.status, i.alive) for i in codex_sessions.snapshot(now=111)] == [("unknown", True)]


def test_a_session_of_the_command_line_tool_is_not_called_a_desktop_one():
    event = {"event": "Stop", "_received_ts": 100}
    def made(**thread):
        return codex_sessions._as_instance("thr_1", event, {"name": "orchard", "cwd": "/repo", **thread}, 101)
    for source in ("cli", "exec"):
        inst = made(source=source)
        assert inst.is_codex and not inst.is_codex_app
        assert main.row_glyphs(inst) == []
        assert "Codex in a terminal" in main.detail_text(inst, 101).plain
        host = type("Host", (), {"focus": lambda *a: pytest.fail("focused something")})()
        ok, why = collector.Collector.focus_instance(type("C", (), {"host": host})(), inst)
        assert not ok and "terminal" in why
    for other in ({"source": "vscode"}, {"source": {"custom": "x"}}, {"source": "unknown"}, {}):
        assert made(**other).is_codex_app, other
    # shared with the team like any other
    assert grange.report([made(source="cli")], [{"pattern": "orchard", "enabled": True}], "joao")[1] == 1


def test_a_lookup_that_fails_keeps_the_title_codex_last_gave(monkeypatch):
    class Codex:
        proc = None
        reply: object = {"name": "acme-web-pr-98", "cwd": "/repo"}

        def metadata(self, session_id):
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply

        def close(self):
            pass

    codex = Codex()
    monkeypatch.setattr(codex_sessions, "_metadata_cache", {})
    monkeypatch.setattr(codex_sessions, "_server_retry_after", 0.0)
    monkeypatch.setattr(codex_sessions, "_app_server", lambda: codex)
    step = codex_sessions.METADATA_TTL_S + 1
    assert codex_sessions._look_up("thr_1", 0)["name"] == "acme-web-pr-98"
    codex.reply = TimeoutError()
    assert codex_sessions._look_up("thr_1", step)["name"] == "acme-web-pr-98"
    monkeypatch.setattr(codex_sessions, "_app_server", lambda: None)                 # put off, or not installed
    assert codex_sessions._look_up("thr_1", 2 * step)["name"] == "acme-web-pr-98"
    codex.reply = None                                                              # it answers: no such thread
    monkeypatch.setattr(codex_sessions, "_app_server", lambda: codex)
    assert codex_sessions._look_up("thr_1", 3 * step) is None


def test_a_codex_that_does_not_answer_never_holds_up_the_refresh(tmp_path, monkeypatch):
    asked, answer = threading.Event(), threading.Event()

    class Slow:
        proc = None

        def metadata(self, session_id):
            asked.set()
            answer.wait(10)
            return {"name": f"title of {session_id}", "cwd": "/repo"}

    events = tmp_path / "events.jsonl"
    events.write_text("".join(json.dumps({"session_id": f"thr_{n}", "event": "Stop", "received_at": _ts(100)}) + "\n"
                              for n in range(50)))
    monkeypatch.setattr(codex_sessions, "EVENTS_FILE", events)
    monkeypatch.setattr(codex_sessions, "_metadata_cache", {})
    monkeypatch.setattr(codex_sessions, "_app_server", lambda: slow)
    slow = Slow()
    started = time.monotonic()
    rows = codex_sessions.snapshot(now=101)
    assert time.monotonic() - started < 1
    assert asked.wait(5)                                 # it is being asked, elsewhere
    assert [i.status for i in rows] == ["unknown"] * 50
    assert len(codex_sessions.snapshot(now=102)) == 50   # and the next refresh does not wait either
    resolver = codex_sessions._resolver
    answer.set()
    resolver.join(10)
    rows = codex_sessions.snapshot(now=103)
    assert [(i.name, i.status) for i in rows] == [(f"title of thr_{n}", "idle") for n in range(50)]
    assert codex_sessions._resolver is None              # nothing is due, so no thread is kept


def test_only_what_was_written_since_is_read_again(tmp_path, monkeypatch):
    target, taken = tmp_path / "events.jsonl", []
    take = codex_sessions._Events._take
    monkeypatch.setattr(codex_sessions._Events, "_take", lambda self, line, now: taken.append(line) or take(self, line, now))
    events = codex_sessions._Events(target)
    assert events.read(101) == {}                        # no file yet
    _write(target, ("UserPromptSubmit", 100))
    assert events.read(101)["thr_1"]["event"] == "UserPromptSubmit" and len(taken) == 1
    events.read(102)
    assert len(taken) == 1                               # nothing new, so nothing is parsed
    row = json.dumps({"session_id": "thr_1", "event": "Stop", "received_at": _ts(103)}) + "\n"
    with target.open("a") as f:
        f.write(row[:30])
    assert events.read(104)["thr_1"]["event"] == "UserPromptSubmit"    # half a row waits for its end
    with target.open("a") as f:
        f.write(row[30:])
    assert events.read(105)["thr_1"]["event"] == "Stop" and len(taken) == 2
    _write(target, ("PermissionRequest", 100), ("Interrupt", 101), ("SessionEnd", 102), ("SessionStart", 106))
    assert events.read(107)["thr_1"]["event"] == "SessionStart"        # another file in its place
    target.unlink()
    assert events.read(108) == {}


def test_the_hook_trims_the_file_and_the_reader_carries_on(tmp_path, monkeypatch):
    target = tmp_path / "events.jsonl"
    monkeypatch.setattr(codex_status_hook, "TRIM_OVER_BYTES", 20_000)
    monkeypatch.setattr(codex_status_hook, "TRIM_TO_BYTES", 10_000)
    events, trimmed, size = codex_sessions._Events(target), 0, 0
    for n in range(400):
        assert codex_status_hook.record({"hook_event_name": "Stop", "session_id": f"thr_{n}"}, target)
        assert list(events.read(time.time()))[-1] == f"thr_{n}"        # never loses its place
        trimmed, size = trimmed + (target.stat().st_size < size), target.stat().st_size
        assert size <= 20_000
    assert trimmed > 2
    rows = [json.loads(line) for line in target.read_text().splitlines()]             # every row whole
    assert [row["session_id"] for row in rows] == [f"thr_{n}" for n in range(400 - len(rows), 400)]


def test_hooks_that_run_at_once_lose_no_event_while_trimming(tmp_path):
    target = tmp_path / "events.jsonl"
    code = ("import sys, codex_status_hook as h; from pathlib import Path; h.TRIM_OVER_BYTES, h.TRIM_TO_BYTES = 9000, 8000\n"
            "for n in range(60): h.record({'hook_event_name': 'Stop', 'session_id': f'{sys.argv[2]}_{n}'}, Path(sys.argv[1]))")
    running = [subprocess.Popen([sys.executable, "-c", code, str(target), str(k)], cwd=ROOT) for k in range(5)]
    assert [p.wait(30) for p in running] == [0] * 5
    ids = [json.loads(line)["session_id"] for line in target.read_text().splitlines()]
    for k in range(5):                                   # each one's own last rows, in order, with no gap
        mine = [int(i.split("_")[1]) for i in ids if i.startswith(f"{k}_")]
        assert mine == list(range(60 - len(mine), 60))


def test_only_the_recent_part_of_a_large_file_is_read(tmp_path, monkeypatch):
    target = tmp_path / "events.jsonl"
    target.write_text("".join(json.dumps({"session_id": f"thr_{n}", "event": "Stop", "received_at": _ts(100)}) + "\n"
                              for n in range(1000)))
    monkeypatch.setattr(codex_sessions, "EVENT_TAIL_BYTES", 5000)
    got = list(codex_sessions._Events(target).read(101))
    assert got == [f"thr_{n}" for n in range(1000 - len(got), 1000)] and 10 < len(got) < 100


def test_the_detail_pane_shows_a_codex_sessions_repository_and_nothing_made_up(tmp_path, monkeypatch):
    for args in (["init", "-q", "-b", "orchard-branch"], ["-c", "user.name=x", "-c", "user.email=x@example.com",
                                                        "commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    monkeypatch.setattr(codex_sessions, "snapshot", lambda: [codex_sessions._as_instance(
        "thr_1", {"event": "Stop", "_received_ts": 100}, {"name": "orchard", "cwd": str(tmp_path)}, 101)])
    c = collector.Collector()
    monkeypatch.setattr(c, "_process_table", lambda: [])
    [inst] = [i for i in c.snapshot() if i.is_codex]
    text = main.detail_text(inst, 101).plain
    assert "@ orchard-branch" in text and str(tmp_path) in text
    for claim in ("not a git repository", "started", "transcript", "model"):
        assert claim not in text


def test_the_app_server_is_told_this_version_and_asked_only_for_metadata(tmp_path):
    """A stand-in codex that answers every request, and writes down what it was sent."""
    log = tmp_path / "sent.jsonl"
    codex = tmp_path / "codex"
    codex.write_text(f"#!{sys.executable}\n" + "import json, sys\nfor line in sys.stdin:\n"
                     f"    open({str(log)!r}, 'a').write(line); m = json.loads(line)\n"
                     "    if 'id' in m: print(json.dumps({'id': m['id'], 'result': {'thread': {'name': 'orchard'}}}), flush=True)\n")
    codex.chmod(0o755)
    client = codex_sessions.AppServerClient(str(codex))
    try:
        assert client.metadata("thr_1") == {"name": "orchard"}
    finally:
        client.close()
    sent = [json.loads(line) for line in log.read_text().splitlines()]
    assert [m["method"] for m in sent] == ["initialize", "initialized", "thread/read"]
    assert sent[0]["params"]["clientInfo"]["version"] == (ROOT / "VERSION").read_text().strip()
    assert sent[2]["params"] == {"threadId": "thr_1", "includeTurns": False}


def test_a_hooks_file_that_is_a_link_stays_one(tmp_path):
    (tmp_path / "dotfiles").mkdir()
    real, link = tmp_path / "dotfiles" / "codex-hooks.json", tmp_path / "hooks.json"
    real.write_text('{"description": "mine"}')
    link.symlink_to(real)
    codex_status_hook.install_config("python3 main.py --codex-hook", link)
    assert link.is_symlink() and "Stop" in json.loads(real.read_text())["hooks"]
    codex_status_hook.remove_config(link)
    assert link.is_symlink() and json.loads(real.read_text()) == {"description": "mine"}


def test_the_packaged_apps_hook_runs_before_the_app_is_loaded(tmp_path):
    target = tmp_path / "events.jsonl"
    code = ("import runpy, sys; sys.argv = ['main.py', '--codex-hook', sys.argv[1]]\n"
            "try: runpy.run_path('main.py', run_name='__main__')\n"
            "except SystemExit as done: assert done.code == 0\n"
            "print(sorted({'textual', 'rich', 'collector', 'desktop', 'asyncio'} & set(sys.modules)))")
    done = subprocess.run([sys.executable, "-c", code, str(target)], input=EVENT, capture_output=True, text=True, cwd=ROOT)
    assert (done.returncode, done.stdout.strip()) == (0, "[]"), done.stderr
    assert json.loads(target.read_text())["event"] == "Stop"
