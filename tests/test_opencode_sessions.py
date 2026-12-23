import asyncio
import json
import logging
import sqlite3
import subprocess
import time

import pytest

import codex_sessions
import collector
import grange
import main
import opencode_sessions
from collector import Instance
from helpers import Debounce

NOW = time.time()
MS = int(NOW * 1000)


def ms(seconds: float) -> int:
    return int(seconds * 1000)


def _session(sid: str, **over) -> dict:
    """A session_v2 row shaped like OpenCode's, recent by default."""
    row = {"id": sid, "parent_id": None, "directory": "/repo", "title": f"Task {sid}",
           "agent": "build", "model": '{"id":"m1","providerID":"p1"}',
           "time_created": MS - 3_600_000, "time_updated": MS - 60_000,
           "time_busy": MS - 120_000, "time_idle": MS - 60_000, "cost": 0.0,
           "tokens_input": 100, "tokens_output": 20, "tokens_reasoning": 0,
           "tokens_cache_read": 0, "tokens_cache_write": 0}
    row.update(over)
    return row


def _message(sid: str, mtype: str, seq: int, ts: float, **data) -> tuple:
    """A session_message row: (id, session_id, type, seq, time_created, time_updated, data)."""
    return (f"msg_{sid}_{seq}", sid, mtype, seq, ms(ts), ms(ts), json.dumps(data))


def _part(message_id: str, sid: str, ordinal: int, ptype: str, ts: float, data: dict) -> tuple:
    """A session_part row: (message_id, session_id, ordinal, type, times, data)."""
    return (message_id, sid, ordinal, ptype, ms(ts), ms(ts), json.dumps(data))


def _make_db(path, sessions=(), messages=(), parts=()):
    """A database with OpenCode's table shapes; the code reads only what is here."""
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE session_v2 (
            id text PRIMARY KEY, parent_id text, directory text NOT NULL, title text,
            agent text, model text, time_created integer NOT NULL, time_updated integer NOT NULL,
            time_busy integer, time_idle integer, idle_outcome text, time_archived integer,
            cost real DEFAULT 0 NOT NULL, tokens_input integer DEFAULT 0 NOT NULL,
            tokens_output integer DEFAULT 0 NOT NULL, tokens_reasoning integer DEFAULT 0 NOT NULL,
            tokens_cache_read integer DEFAULT 0 NOT NULL, tokens_cache_write integer DEFAULT 0 NOT NULL);
        CREATE TABLE session_message (
            id text PRIMARY KEY, session_id text NOT NULL, type text NOT NULL, seq integer NOT NULL,
            time_created integer NOT NULL, time_updated integer NOT NULL, data text NOT NULL);
        CREATE TABLE session_part (
            message_id text NOT NULL, session_id text NOT NULL, ordinal integer NOT NULL,
            type text NOT NULL, time_created integer NOT NULL, time_updated integer NOT NULL,
            data text NOT NULL, PRIMARY KEY (message_id, ordinal));
    """)
    for row in sessions:
        cols = ", ".join(row)
        con.execute(f"INSERT INTO session_v2 ({cols}) VALUES ({', '.join('?' * len(row))})",
                    tuple(row.values()))
    for row in messages:
        con.execute("INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)", row)
    for row in parts:
        con.execute("INSERT INTO session_part VALUES (?, ?, ?, ?, ?, ?, ?)", row)
    con.commit()
    con.close()
    return path


def test_a_missing_database_yields_no_sessions_quietly(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", tmp_path / "no-such.db")
    with caplog.at_level(logging.WARNING, logger="agent_farm.opencode"):
        assert opencode_sessions.snapshot(now=NOW) == []
    assert not caplog.records


def test_a_corrupt_database_yields_no_sessions(tmp_path, monkeypatch):
    db = tmp_path / "opencode.db"
    db.write_bytes(b"this is not a database" * 100)
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    assert opencode_sessions.snapshot(now=NOW) == []


def test_a_database_without_the_v2_tables_yields_nothing_and_says_so_once(tmp_path, monkeypatch, caplog):
    """A 1.x install keeps older tables in the same file; agent-farm supports 2.x only."""
    db = tmp_path / "opencode.db"
    sqlite3.connect(db).executescript("CREATE TABLE session (id text PRIMARY KEY)")
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    monkeypatch.setattr(opencode_sessions, "_debounce", Debounce())
    with caplog.at_level(logging.WARNING, logger="agent_farm.opencode"):
        assert opencode_sessions.snapshot(now=NOW) == []
        assert opencode_sessions.snapshot(now=NOW) == []
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert all("hunter2" not in r.getMessage() for r in warnings)


def test_a_snapshot_reads_the_database_and_leaves_it_byte_for_byte_unchanged(tmp_path, monkeypatch):
    """The read-only promise is the feature's core, and mode=ro is only its means: this test
    pins the promise itself, so a future change that writes — through a regressed connection
    or anything else — fails here instead of silently touching the user's database."""
    db = _make_db(tmp_path / "opencode.db", sessions=[_session("ses_r")],
                  messages=[_message("ses_r", "idle", 1, NOW - 60, outcome="succeeded")])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    before = db.read_bytes()
    sessions = opencode_sessions.snapshot(now=NOW)
    assert len(sessions) == 1                       # the database was really read
    assert db.read_bytes() == before                # ... and left no trace of itself


def test_a_session_whose_newest_message_is_idle_is_listed_idle_with_its_outcome(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "opencode.db", sessions=[_session("ses_idle")],
                  messages=[_message("ses_idle", "idle", 1, NOW - 60, outcome="succeeded")])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    [inst] = opencode_sessions.snapshot(now=NOW)
    assert (inst.status, inst.status_detail) == ("idle", "succeeded")
    assert (inst.entrypoint, inst.kind, inst.session_id) == ("opencode", "opencode", "ses_idle")
    assert inst.name == "Task ses_idle" and inst.cwd == "/repo" and inst.alive


def test_a_streaming_assistant_message_is_busy(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "opencode.db", sessions=[_session("ses_b")],
                  messages=[_message("ses_b", "assistant", 1, NOW - 30,
                                     time={"created": ms(NOW - 30)})])   # no completed: still streaming
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    [inst] = opencode_sessions.snapshot(now=NOW)
    assert (inst.status, inst.status_detail) == ("busy", "")


def test_a_running_tool_makes_the_session_busy_with_a_summary_of_what_it_does(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "opencode.db", sessions=[_session("ses_t")],
                  messages=[_message("ses_t", "assistant", 1, NOW - 30,
                                     time={"created": ms(NOW - 30)})],
                  parts=[_part("msg_ses_t_1", "ses_t", 0, "tool", NOW - 30,
                               {"name": "shell", "state": {"status": "running",
                                                           "input": {"command": "pytest -q"}}})])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    [inst] = opencode_sessions.snapshot(now=NOW)
    assert inst.status == "busy" and inst.status_detail == "shell: pytest -q"


def test_a_running_question_tool_makes_the_session_wait(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "opencode.db", sessions=[_session("ses_q")],
                  messages=[_message("ses_q", "assistant", 1, NOW - 30,
                                     time={"created": ms(NOW - 30)})],
                  parts=[_part("msg_ses_q_1", "ses_q", 0, "tool", NOW - 30,
                               {"name": "question", "state": {"status": "running", "input": {
                                   "questions": [{"header": "Version scope",
                                                  "question": "Which versions?"}]}}})])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    [inst] = opencode_sessions.snapshot(now=NOW)
    assert inst.status == "waiting" and inst.status_detail == "question: Version scope"


def test_a_lone_user_message_is_a_turn_just_started(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "opencode.db", sessions=[_session("ses_u")],
                  messages=[_message("ses_u", "user", 1, NOW - 5, text="go")])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    [inst] = opencode_sessions.snapshot(now=NOW)
    assert (inst.status, inst.status_detail) == ("busy", "")


def test_busy_and_waiting_evidence_past_its_ttl_is_unknown(tmp_path, monkeypatch):
    old_busy = NOW - (opencode_sessions.BUSY_TTL_S + 30)
    old_wait = NOW - (opencode_sessions.WAITING_TTL_S + 30)
    db = _make_db(tmp_path / "opencode.db",
                  sessions=[_session("ses_old"), _session("ses_w")],
                  messages=[_message("ses_old", "assistant", 1, old_busy,
                                     time={"created": ms(old_busy)}),
                            _message("ses_w", "assistant", 1, old_wait,
                                     time={"created": ms(old_wait)})],
                  parts=[_part("msg_ses_w_1", "ses_w", 0, "tool", old_wait,
                               {"name": "question", "state": {"status": "running", "input": {
                                   "questions": [{"header": "Old"}]}}})])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    got = {i.session_id: i.status for i in opencode_sessions.snapshot(now=NOW)}
    assert got == {"ses_old": "unknown", "ses_w": "unknown"}


def test_annotation_messages_do_not_decide_the_state(tmp_path, monkeypatch):
    """A background-shell result or a system row says nothing about whether a turn runs."""
    db = _make_db(tmp_path / "opencode.db", sessions=[_session("ses_a")],
                  messages=[_message("ses_a", "idle", 1, NOW - 300, outcome="succeeded"),
                            _message("ses_a", "synthetic", 2, NOW - 200, text="done"),
                            _message("ses_a", "system", 3, NOW - 100, text="notice")])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    [inst] = opencode_sessions.snapshot(now=NOW)
    assert inst.status == "idle" and inst.status_detail == "succeeded"


# --- Task 4: retention, child agents, and detail state -------------------------

def test_a_head_session_is_retained_for_a_day_after_its_last_update(tmp_path, monkeypatch):
    keep = opencode_sessions.QUIET_KEEP_S
    fresh = _session("ses_fresh", time_updated=MS - int((keep - 60) * 1000))
    stale = _session("ses_stale", time_updated=MS - int((keep + 60) * 1000))
    db = _make_db(tmp_path / "opencode.db", sessions=[fresh, stale])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    got = {i.session_id for i in opencode_sessions.snapshot(now=NOW)}
    assert got == {"ses_fresh"}                       # the older one has gone quiet


def test_archived_heads_and_children_never_appear_as_top_level(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "opencode.db",
                  sessions=[_session("ses_arch", time_archived=MS),
                            _session("ses_child", parent_id="ses_head"),
                            _session("ses_head")])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    got = {i.session_id for i in opencode_sessions.snapshot(now=NOW)}
    assert got == {"ses_head"}                        # archived dropped; child is not a root


def test_a_child_session_becomes_an_agent_under_its_head(tmp_path, monkeypatch):
    head = _session("ses_head", title="Head task")
    child = _session("ses_child", parent_id="ses_head", title="Subtask", agent="scout",
                     model='{"id":"m2","providerID":"p2","variant":"fast"}')
    db = _make_db(tmp_path / "opencode.db", sessions=[head, child],
                  messages=[_message("ses_child", "user", 1, NOW - 40),
                            _message("ses_child", "idle", 2, NOW - 30, outcome="succeeded")],
                  parts=[_part("msg_ses_child_1", "ses_child", 0, "text", NOW - 40,
                               {"text": "investigate the build"})])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    [inst] = opencode_sessions.snapshot(now=NOW)
    assert inst.session_id == "ses_head"
    [agent] = inst.agents
    assert agent.agent_id == "ses_child"              # stable, from the session id
    assert agent.name == "Subtask"
    assert agent.agent_type == "scout"
    assert agent.model == "p2 / m2 (fast)"
    assert agent.description == "investigate the build"
    assert agent.status == "dormant"                  # an idle child
    assert not agent.archived                         # never archived just for age


def test_child_status_maps_to_agent_state(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "opencode.db",
                  sessions=[_session("ses_h"),
                            _session("ses_idle", parent_id="ses_h"),
                            _session("ses_busy", parent_id="ses_h"),
                            _session("ses_quiet", parent_id="ses_h")],
                  messages=[_message("ses_idle", "idle", 1, NOW - 10, outcome="succeeded"),
                            _message("ses_busy", "assistant", 1, NOW - 10,
                                     time={"created": ms(NOW - 10)})])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    [inst] = opencode_sessions.snapshot(now=NOW)
    states = {a.agent_id: a.status for a in inst.agents}
    assert states == {"ses_idle": "dormant", "ses_busy": "running", "ses_quiet": "stale"}


def test_a_child_whose_parent_is_missing_is_not_promoted(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "opencode.db", sessions=[_session("ses_orphan", parent_id="ses_nope")])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    assert opencode_sessions.snapshot(now=NOW) == []


def test_synthetic_pids_are_stable_and_live_in_their_own_range():
    pid = opencode_sessions._synthetic_pid("ses_stable")
    assert pid == opencode_sessions._synthetic_pid("ses_stable")     # deterministic
    assert 3_000_000_000 <= pid < 3_147_000_000
    # Codex's synthetic pids start at 2_000_000_000 and never reach OpenCode's range.
    assert codex_sessions._synthetic_pid("thr_stable") < 3_000_000_000


def test_detail_state_decodes_model_tokens_and_cost(tmp_path, monkeypatch):
    head = _session("ses_detail",
                    model='{"id":"claude-x","providerID":"anthropic","variant":"thinking"}',
                    cost=0.42, tokens_input=1000, tokens_output=200, tokens_reasoning=50,
                    tokens_cache_read=300, tokens_cache_write=70)
    db = _make_db(tmp_path / "opencode.db", sessions=[head])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    opencode_sessions.snapshot(now=NOW)
    st = opencode_sessions.display_state("ses_detail")
    assert st["model"] == "anthropic / claude-x (thinking)"
    assert (st["provider"], st["model_id"], st["variant"]) == ("anthropic", "claude-x", "thinking")
    assert (st["tokens_input"], st["tokens_output"], st["tokens_reasoning"]) == (1000, 200, 50)
    assert (st["tokens_cache_read"], st["tokens_cache_write"]) == (300, 70)
    assert st["tokens_total"] == 1250                 # input+output+reasoning, cache not double-counted
    assert st["cost"] == 0.42


def test_detail_state_includes_last_text_and_active_tool(tmp_path, monkeypatch):
    head = _session("ses_text")
    db = _make_db(tmp_path / "opencode.db", sessions=[head],
                  messages=[_message("ses_text", "assistant", 1, NOW - 50,
                                     time={"created": ms(NOW - 50), "completed": ms(NOW - 40)}),
                            _message("ses_text", "assistant", 2, NOW - 20,
                                     time={"created": ms(NOW - 20)})],
                  parts=[_part("msg_ses_text_1", "ses_text", 0, "text", NOW - 50,
                               {"text": "The build is green."}),
                         _part("msg_ses_text_2", "ses_text", 0, "tool", NOW - 20,
                               {"name": "shell", "state": {"status": "running",
                                                           "input": {"command": "make test"}}})])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    opencode_sessions.snapshot(now=NOW)
    st = opencode_sessions.display_state("ses_text")
    assert st["last_text"] == "The build is green."
    assert st["tool"] is not None and st["tool"][0] == "shell" and st["tool"][1] == "make test"


def test_malformed_model_and_cost_degrade_without_failing(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "opencode.db",
                  sessions=[_session("ses_good"), _session("ses_bad", model="not-json{{", cost="oops")])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    got = {i.session_id for i in opencode_sessions.snapshot(now=NOW)}   # must not raise
    assert got == {"ses_good", "ses_bad"}               # a corrupt value does not suppress the rest
    st = opencode_sessions.display_state("ses_bad")
    assert st["model"] == ""
    assert st["cost"] == 0.0


def test_display_state_of_an_unknown_session_is_empty():
    assert opencode_sessions.display_state("ses_unknown") == {}


# --- Task 5: the collector merge ------------------------------------------------


def _opencode_instance(sid: str = "ses_merge", status: str = "busy", detail: str = "",
                       cwd: str = "") -> Instance:
    """An instance shaped exactly like opencode_sessions._as_instance produces."""
    return Instance(pid=opencode_sessions._synthetic_pid(sid), session_id=sid,
                    name=f"OpenCode {sid}", cwd=cwd, kind="opencode", entrypoint="opencode",
                    started_at=100.0, status=status, status_detail=detail, alive=True)


def _quiet_collector(tmp_path, monkeypatch) -> collector.Collector:
    """A collector with an empty registry folder and no processes: nothing but what a test
    merges in can appear in its snapshot."""
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(collector, "SESSIONS_DIR", sessions)
    c = collector.Collector()
    monkeypatch.setattr(c, "_process_table", lambda: [])
    return c


def test_an_opencode_session_merges_into_the_collector_beside_the_others(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "opencode-branch"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@example.com",
                    "commit", "-q", "--allow-empty", "-m", "x"], cwd=repo, check=True)
    codex_row = Instance(pid=2_000_000_001, session_id="thr_merge", name="Codex review",
                         kind="codex", entrypoint="codex-cli", started_at=50.0,
                         status="idle", alive=True)
    monkeypatch.setattr(codex_sessions, "snapshot", lambda: [codex_row])
    monkeypatch.setattr(opencode_sessions, "snapshot",
                        lambda: [_opencode_instance(cwd=str(repo))])
    got = _quiet_collector(tmp_path, monkeypatch).snapshot()
    assert [i.session_id for i in got] == ["thr_merge", "ses_merge"]   # merged, Codex intact
    inst = got[1]
    assert inst.is_opencode and not Instance(pid=1).is_opencode
    assert inst.git.get("branch") == "opencode-branch"     # git_info ran for its cwd


def test_an_opencode_failure_is_debounced_and_leaves_other_sessions_alone(tmp_path, monkeypatch, caplog):
    def explode():
        raise RuntimeError("database exploded")

    codex_row = Instance(pid=2_000_000_002, session_id="thr_survivor", name="Codex review",
                         kind="codex", entrypoint="codex-cli", started_at=50.0,
                         status="idle", alive=True)
    monkeypatch.setattr(codex_sessions, "snapshot", lambda: [codex_row])
    monkeypatch.setattr(opencode_sessions, "snapshot", explode)
    monkeypatch.setattr(collector, "_debounce", Debounce())      # a fresh window per test
    c = _quiet_collector(tmp_path, monkeypatch)
    with caplog.at_level(logging.ERROR):
        first = c.snapshot()
        second = c.snapshot()
    assert [i.session_id for i in first] == ["thr_survivor"]     # the Codex row is not blanked
    assert [i.session_id for i in second] == ["thr_survivor"]
    failures = [r for r in caplog.records if "OpenCode" in r.getMessage()]
    assert len(failures) == 1                                    # said once, not every tick


def test_an_opencode_row_is_never_sent_to_the_session_host():
    """Its pid is synthetic; the host has no window for it, and must not be asked."""
    host = type("Host", (), {"focus": lambda *a: pytest.fail("focused something")})()
    ok, why = collector.Collector.focus_instance(type("C", (), {"host": host})(),
                                                 _opencode_instance())
    assert not ok
    assert why == "can't find the window OpenCode is running in"


def test_an_opencode_instances_activity_comes_from_its_display_state(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "opencode.db",
                  sessions=[_session("ses_busy"), _session("ses_wait"), _session("ses_text"),
                            _session("ses_quiet"), _session("ses_done")],
                  messages=[_message("ses_busy", "assistant", 1, NOW - 10,
                                     time={"created": ms(NOW - 10)}),
                            _message("ses_wait", "assistant", 1, NOW - 10,
                                     time={"created": ms(NOW - 10)}),
                            _message("ses_text", "assistant", 1, NOW - 60,
                                     time={"created": ms(NOW - 60), "completed": ms(NOW - 50)}),
                            _message("ses_quiet", "assistant", 1, NOW - 10,
                                     time={"created": ms(NOW - 10)}),
                            _message("ses_done", "assistant", 1, NOW - 60,
                                     time={"created": ms(NOW - 60), "completed": ms(NOW - 50)}),
                            _message("ses_done", "idle", 2, NOW - 30, outcome="succeeded")],
                  parts=[_part("msg_ses_busy_1", "ses_busy", 0, "tool", NOW - 10,
                               {"name": "shell", "state": {"status": "running",
                                                           "input": {"command": "make test"}}}),
                         _part("msg_ses_wait_1", "ses_wait", 0, "tool", NOW - 10,
                               {"name": "question", "state": {"status": "running",
                                                              "input": {"questions":
                                                                        [{"header": "Which repo?"}]}}}),
                         _part("msg_ses_text_1", "ses_text", 0, "text", NOW - 60,
                               {"text": "The build is green."}),
                         _part("msg_ses_done_1", "ses_done", 0, "text", NOW - 60,
                               {"text": "All done."})])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    by_id = {i.session_id: i for i in opencode_sessions.snapshot(now=NOW)}
    assert by_id["ses_busy"].status == "busy"
    assert by_id["ses_busy"].activity == "shell: make test"      # the running tool first
    assert by_id["ses_wait"].status == "waiting"
    assert by_id["ses_wait"].activity == "question: Which repo?"  # the question, from status_detail
    assert by_id["ses_text"].activity == "The build is green."   # busy, no tool: its last text
    assert by_id["ses_quiet"].activity == "thinking…"            # busy with nothing to show yet
    assert by_id["ses_done"].activity == "All done."             # idle: its last text


# --- Task 6: the detail pane and the o key ---------------------------------------


def test_the_detail_pane_shows_an_opencode_session_and_claims_no_more(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "opencode-branch"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@example.com",
                    "commit", "-q", "--allow-empty", "-m", "x"], cwd=repo, check=True)
    db = _make_db(tmp_path / "opencode.db",
                  sessions=[_session("ses_ui", directory=str(repo),
                                     model='{"id":"claude-x","providerID":"anthropic","variant":"thinking"}',
                                     cost=0.42, tokens_input=1000, tokens_output=200,
                                     tokens_reasoning=50)],
                  messages=[_message("ses_ui", "user", 1, NOW - 300),
                            _message("ses_ui", "assistant", 2, NOW - 200,
                                     time={"created": ms(NOW - 200), "completed": ms(NOW - 100)}),
                            _message("ses_ui", "assistant", 3, NOW - 50,
                                     time={"created": ms(NOW - 50)})],
                  parts=[_part("msg_ses_ui_1", "ses_ui", 0, "text", NOW - 300,
                               {"text": "please fix the build"}),
                         _part("msg_ses_ui_3", "ses_ui", 0, "tool", NOW - 50,
                               {"name": "shell", "state": {"status": "running",
                                                           "input": {"command": "make test"}}})])
    monkeypatch.setattr(opencode_sessions, "OPENCODE_DB", db)
    [inst] = _quiet_collector(tmp_path, monkeypatch).snapshot()   # through the real merge, so git is filled
    text = main.detail_text(inst, NOW).plain
    assert "busy" in text and "shell: make test" in text         # status and its detail
    assert str(repo) in text                                     # the working directory
    assert "opencode-branch" in text                             # repository and branch
    assert "anthropic / claude-x (thinking)" in text             # the model
    assert "started" in text and "1h00m" in text                 # the start age
    assert "1k tokens" in text and "cost $0.42" in text          # token usage and cost
    assert "last prompt" in text and "please fix the build" in text
    assert "running tool" in text
    for claim in ("transcript", "terminal", "window", "desktop"):
        assert claim not in text.lower()                         # it claims none of these


def test_the_o_key_names_an_opencode_session_and_never_asks_the_host(monkeypatch):
    toasts, logs = [], []

    async def go():
        monkeypatch.setattr(main.log, "info", lambda message, *args: logs.append(message % args))

        def forbidden(*a, **kw):
            pytest.fail("the session host was asked to focus an OpenCode row")

        app = main.AgentFarm()
        inst = _opencode_instance("ses_focus", status="waiting", detail="question: Which repo?")
        app.collector.snapshot = lambda: [inst]
        app.collector.host.focus = forbidden
        app.notify = lambda message, **kw: toasts.append(message)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause(1.5)                      # a tick applies the one-row snapshot
            await pilot.press("o")
            for _ in range(20):                          # the worker finishes within a moment
                await pilot.pause(0.1)
                if toasts:
                    break
            await pilot.press("q")

    asyncio.run(go())
    assert toasts and "can't find the window OpenCode is running in" in toasts[0]
    requested = [m for m in logs if m.startswith("focus requested")]
    assert requested, logs
    label = requested[0].split(" -> ")[0]                # the label, not the host's log target
    assert "OpenCode session" in label
    assert "pid" not in label and "tty" not in label     # no synthetic pid, no TTY
