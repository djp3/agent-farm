"""The entry file that lies beside a lead agent's key file, <id>-entry-<serial>.json
(agent-grange's R8.16 and R4.11): what agent-farm reads from it, what it turns away by it
before anything is signed, and what it does when there is none. Made-up names only, and the
key made for the tests; nothing here reaches a real grange, a real key folder or a real store
of secrets."""
import asyncio
import base64
import json
import logging
import os
import shutil

import pytest

import desktop
import grange
import grange_key
import main
from grange_standins import DATA, KEY, OTHER_KEY, Signed
from collector import Instance
from tls_standins import HELD

REAL_OPEN = grange.open_key         # conftest replaces the module's copy for every test
PASSPHRASE = "a made-up passphrase for the tests"
SIG = base64.b64encode(KEY.sign(b"an entry made for the tests")).decode()      # the right length; nothing checks it
EXAMPLE = json.loads((DATA / "statement_example.json").read_text())["key_entry"]   # agent-grange's own


def entry_json(public=None, *, group="default", kind="lead_agent", agent="mira-barn", serial=1, **over):
    signed = {"format_version": 1, "group": group, kind: agent, "key_serial": serial,
              "public_key": KEY.public if public is None else public}
    signed.update(over)
    return {"signed": signed, "sig": SIG}


def as_bytes(entry) -> bytes:
    return json.dumps(entry).encode()


def key_folder(tmp_path, *entries, agent="mira-barn", group="default"):
    """A lead agent's folder as make new-key leaves one, with the key made for the tests in
    it and the entry files given, each named by its own id and serial. The key file's path."""
    folder = tmp_path / "agent-grange-keys" / group / agent
    folder.mkdir(parents=True)
    shutil.copy(DATA / "throwaway-private.pem", folder / f"{agent}-private.pem")
    for e in entries:
        signed = e["signed"]
        who = signed.get("lead_agent") or signed.get("read_only_agent")
        (folder / f"{who}-entry-{signed['key_serial']}.json").write_text(json.dumps(e))
    return folder / f"{agent}-private.pem"


# ---- reading an entry -----------------------------------------------------------------

def test_agent_granges_own_example_entry_is_read():
    e = grange_key.entry(as_bytes(EXAMPLE))
    assert (e.group, e.kind, e.agent, e.key_serial) == ("default", "lead_agent", "alice-web", 1)
    assert e.public_key == EXAMPLE["signed"]["public_key"]
    assert e.public_key not in repr(e), "an entry shown says what it is of, not 1762 characters of key"


def test_a_read_only_agents_entry_is_read_as_that_kind():
    e = grange_key.entry(as_bytes(entry_json(kind="read_only_agent", agent="mira-frolic")))
    assert (e.kind, e.agent) == ("read_only_agent", "mira-frolic")


def test_an_entry_file_of_agent_grange_1_1_0_which_names_its_lead_agent_as_grange_is_read_as_that_lead_agents():
    old = _without(entry_json(serial=2), "lead_agent")
    old["signed"]["grange"] = "mira-barn"
    e = grange_key.entry(as_bytes(old))
    assert (e.kind, e.agent, e.key_serial) == ("lead_agent", "mira-barn", 2)
    newer = entry_json(agent="hay-loft", grange="mira-barn")          # one that says lead_agent: `grange` is dropped
    assert grange_key.entry(as_bytes(newer)).agent == "hay-loft"
    reads = entry_json(kind="read_only_agent", agent="mira-frolic", grange="mira-barn")
    assert grange_key.entry(as_bytes(reads)).kind == "read_only_agent"
    old["signed"]["grange"] = "-barn"
    assert grange_key.entry(as_bytes(old)) is None


def _without(entry, *keys):
    signed = {k: v for k, v in entry["signed"].items() if k not in keys}
    return {"signed": signed, "sig": entry["sig"]}


@pytest.mark.parametrize("data", [
    b"", b"not json", b"[1, 2]", b'"entry"', b"{}", b'{"signed": 1, "sig": 2}', b"\xff\xfe",
    as_bytes({"signed": entry_json()["signed"]}),                                   # no signature
    as_bytes({"signed": entry_json()["signed"], "sig": SIG[:-4]}),                  # one too short
    as_bytes({"signed": entry_json()["signed"], "sig": SIG[:-1] + "!"}),            # not base64
    as_bytes({"signed": entry_json()["signed"], "sig": 7}),
    as_bytes(entry_json(format_version=2)), as_bytes(entry_json(format_version=True)),
    as_bytes(entry_json(format_version="1")),
    as_bytes(entry_json(group="Barn")), as_bytes(entry_json(group="")), as_bytes(entry_json(group=7)),
    as_bytes(entry_json(agent="-barn")), as_bytes(entry_json(agent="b" * 57)), as_bytes(entry_json(agent=None)),
    as_bytes(entry_json(read_only_agent="mira-frolic")),                            # both kinds: neither
    as_bytes(_without(entry_json(), "lead_agent")),                                 # no kind
    as_bytes(entry_json(serial=0)), as_bytes(entry_json(serial=-1)), as_bytes(entry_json(serial=True)),
    as_bytes(entry_json(serial=1.0)), as_bytes(entry_json(serial="1")), as_bytes(entry_json(serial=1 << 53)),
    as_bytes(entry_json(public_key=None)),                                          # a removal: no key's entry
    as_bytes(entry_json(public=KEY.public[len("ml-dsa-44:"):])),                    # no prefix
    as_bytes(entry_json(public=KEY.public[:-4])),                                   # a short key
    as_bytes(entry_json(public=KEY.public + "\n")),
    as_bytes(_without(entry_json(), "public_key")), as_bytes(_without(entry_json(), "key_serial")),
    as_bytes(_without(entry_json(), "group")), as_bytes(_without(entry_json(), "format_version")),
])
def test_what_is_not_a_well_formed_entry_of_a_key_is_no_entry(data):
    assert grange_key.entry(data) is None


def test_an_entry_at_the_largest_serial_is_read():
    assert grange_key.entry(as_bytes(entry_json(serial=(1 << 53) - 1))).key_serial == (1 << 53) - 1


# ---- the entry files beside a key file ------------------------------------------------

def test_the_entries_beside_a_key_file_are_those_in_files_named_as_make_new_key_names_them(tmp_path):
    key = key_folder(tmp_path, entry_json(serial=1), entry_json(OTHER_KEY, agent="hay-loft", serial=2))
    folder = key.parent
    (folder / "mira-barn-removal-3.json").write_text(json.dumps(entry_json(serial=3)))   # a removal's name
    (folder / "notes.json").write_text(json.dumps(entry_json(serial=4)))
    (folder / "mira-barn-entry-5.json.bak").write_text(json.dumps(entry_json(serial=5)))
    (folder / "mira-barn-entry-6.json").write_text("not an entry")
    (folder / "mira-barn-entry-7.json").write_text(json.dumps(entry_json(serial=7)) + " " * grange_key.ENTRY_MAX)
    (folder / "mira-barn-entry-8.json").mkdir()                                          # a folder of that name
    found = grange_key.entries_beside(key)
    assert sorted((e.agent, e.key_serial) for e in found) == [("hay-loft", 2), ("mira-barn", 1)]


def test_a_folder_that_is_not_there_or_cannot_be_read_has_no_entries(tmp_path):
    assert grange_key.entries_beside(tmp_path / "none" / "barn-private.pem") == []
    assert grange_key.entries_beside(tmp_path / "with\0nul" / "barn-private.pem") == []
    key = key_folder(tmp_path, entry_json())
    os.chmod(key.parent, 0o000)
    try:
        if os.access(key.parent, os.R_OK):          # root reads it anyway, as in a container
            pytest.skip("this user reads a folder it has no right to")
        assert grange_key.entries_beside(key) == []
    finally:
        os.chmod(key.parent, 0o700)


def test_an_entry_file_that_cannot_be_read_is_passed_over(tmp_path):
    key = key_folder(tmp_path, entry_json(serial=1), entry_json(serial=2))
    os.chmod(key.parent / "mira-barn-entry-1.json", 0o000)
    if os.access(key.parent / "mira-barn-entry-1.json", os.R_OK):
        pytest.skip("this user reads a file it has no right to")
    assert [e.key_serial for e in grange_key.entries_beside(key)] == [2]


def test_only_so_many_entry_files_are_read(tmp_path, monkeypatch):
    monkeypatch.setattr(grange_key, "ENTRIES_MOST", 3)
    key = key_folder(tmp_path, *(entry_json(serial=n) for n in range(1, 7)))
    assert len(grange_key.entries_beside(key)) == 3


# ---- the entry that names the key -----------------------------------------------------

def test_a_key_opened_from_its_file_comes_with_the_entry_that_names_it(tmp_path):
    path = key_folder(tmp_path, entry_json(group="staging", serial=4),
                      entry_json(OTHER_KEY, serial=9))               # another key's, with a higher serial
    key = grange_key.load(path, PASSPHRASE)
    assert key.public == KEY.public
    e = key.entry
    assert (e.group, e.kind, e.agent, e.key_serial) == ("staging", "lead_agent", "mira-barn", 4)


def test_of_several_entries_that_name_the_key_the_highest_serial_counts(tmp_path):
    path = key_folder(tmp_path, entry_json(serial=2), entry_json(serial=11), entry_json(serial=3))
    assert grange_key.load(path, PASSPHRASE).entry.key_serial == 11


def test_a_key_with_no_entry_file_or_only_another_keys_has_no_entry(tmp_path):
    assert grange_key.load(key_folder(tmp_path / "a"), PASSPHRASE).entry is None
    assert grange_key.load(key_folder(tmp_path / "b", entry_json(OTHER_KEY)), PASSPHRASE).entry is None
    assert grange_key.read((DATA / "throwaway-private.pem").read_bytes(), PASSPHRASE).entry is None


def test_a_key_file_that_does_not_open_never_has_its_entry_files_read(tmp_path, monkeypatch):
    path = key_folder(tmp_path, entry_json())
    monkeypatch.setattr(grange_key, "entries_beside", lambda path: pytest.fail("the entry files were read"))
    with pytest.raises(grange_key.KeyProblem) as why:
        grange_key.load(path, "not its passphrase")
    assert why.value.kind == "wrong passphrase"


# ---- the id the entry files give before the key is open -------------------------------

def _entries(*made):
    return [grange_key.entry(as_bytes(e)) for e in made]


def test_the_entry_files_beside_a_key_file_give_the_lead_agent_id_when_they_name_one():
    assert grange_key.named_by(_entries(entry_json(serial=1), entry_json(OTHER_KEY, serial=2))) == "mira-barn"
    assert grange_key.named_by([]) == ""
    both = _entries(entry_json(), entry_json(agent="hay-loft"))
    assert grange_key.named_by(both) == ""                                  # two ids, and nothing to tell by
    assert grange_key.named_by(both, "hay-loft-private.pem") == "hay-loft"  # the key file is named for one
    assert grange_key.named_by(both, "barn.pem") == ""
    assert grange_key.named_by(both, "silo-private.pem") == ""
    reads = _entries(entry_json(kind="read_only_agent", agent="mira-frolic"))
    assert grange_key.named_by(reads) == "", "a read-only agent's id is no lead agent id"


# ---- a key that is not the one to report with -----------------------------------------

def _key(entry=None):
    key = grange_key.read((DATA / "throwaway-private.pem").read_bytes(), PASSPHRASE)   # one of this test's own
    key.entry = grange_key.entry(as_bytes(entry)) if entry is not None else None
    return key


def test_a_key_is_held_to_what_its_entry_file_says_of_it():
    fits = _key(entry_json(group="staging"))
    assert grange_key.misfit(fits, "default", "mira-barn") is None       # a group left at its default is no choice
    assert grange_key.misfit(fits, "staging", "mira-barn") is None
    assert grange_key.misfit(fits) is None
    assert grange_key.misfit(_key(), "prod", "hay-loft") is None         # no entry file: held to nothing here

    other = grange_key.misfit(fits, "default", "hay-loft")
    assert other.kind == "another's"
    assert str(other) == ("the entry file beside it says it is mira-barn's key, not hay-loft's. "
                          "Give that id as the lead agent id, or name hay-loft's key file")

    group = grange_key.misfit(fits, "prod", "mira-barn")
    assert group.kind == "another group"
    assert str(group) == ("the entry file beside it says it is a key for the group staging, "
                          "and the settings file names the group prod")

    reads = grange_key.misfit(_key(entry_json(kind="read_only_agent", agent="mira-barn")), "default", "mira-barn")
    assert reads.kind == "read-only"
    assert str(reads) == ("the entry file beside it says it is a read-only agent's key, "
                          "and sessions are reported with a lead agent's")
    assert {other.kind, group.kind, reads.kind} == set(grange_key.MISFITS)


def test_opening_a_key_and_holding_it_to_its_entry(tmp_path):
    path = key_folder(tmp_path, entry_json(agent="mira-barn"))
    key, problem = grange.fitting(*REAL_OPEN(path, PASSPHRASE), "default", "mira-barn")
    assert problem is None and key.entry.agent == "mira-barn"
    key, problem = grange.fitting(*REAL_OPEN(path, PASSPHRASE), "default", "hay-loft")
    assert key is None and problem.kind == "another's"
    key, problem = grange.fitting(*REAL_OPEN(path, "not its passphrase"), "default", "hay-loft")
    assert key is None and problem.kind == "wrong passphrase", "why a file did not open is passed on as it is"
    words = grange.not_ready("octo-cat", "hay-loft", path, grange.fitting(*REAL_OPEN(path, PASSPHRASE), "", "hay-loft")[1])
    assert words.endswith("mira-barn-private.pem cannot be used: the entry file beside it says it is mira-barn's "
                          "key, not hay-loft's. Give that id as the lead agent id, or name hay-loft's key file.")


# ---- what is signed under -------------------------------------------------------------

@pytest.fixture
def signed():
    made = []

    def make(**kwargs):
        made.append(Signed(**kwargs))
        return made[-1]

    yield make
    for g in made:
        g.close()


def test_the_lead_agent_speaks_for_the_group_and_under_the_serial_its_entry_gives():
    lead = grange.Lead("default", "mira-barn", _key(entry_json(group="staging", serial=4)))
    assert (lead.group, lead.lead_agent, lead.call_serial, lead.key_serial) == ("staging", "mira-barn", 4, None)
    plain = grange.Lead("default", "mira-barn", _key())
    assert (plain.group, plain.call_serial) == ("default", grange.FIRST_KEY_SERIAL)


def test_with_an_entry_file_the_first_call_is_signed_with_the_right_serial(signed):
    g = signed(key_serial=3)
    held = grange.look(g.port, grange.Lead("default", "mira-barn", _key(entry_json(serial=3))), held=HELD)
    assert isinstance(held, grange.Held) and held.key_serial == 3
    assert g.serials() == [3] and g.refused == []

    g = signed(key_serial=3)                             # and without one, the grange has to name it first
    held = grange.look(g.port, grange.Lead("default", "mira-barn", _key()), held=HELD)
    assert isinstance(held, grange.Held) and held.key_serial == 3
    assert g.serials() == [1, 3] and g.refused == ["key_serial_mismatch"]


def test_a_grange_that_remembers_another_serial_than_the_entry_file_still_says_which(signed):
    g = signed(key_serial=5)                             # the entry was made again with a higher serial
    held = grange.look(g.port, grange.Lead("default", "mira-barn", _key(entry_json(serial=3))), held=HELD)
    assert isinstance(held, grange.Held) and held.key_serial == 5
    assert g.serials() == [3, 5]


# ---- the app --------------------------------------------------------------------------

ON = [{"pattern": r"^proj-\d+", "enabled": True}]


def _instances():
    return [Instance(pid=101, session_id="s1", name="proj-12 fix tests", status="waiting"),
            Instance(pid=102, session_id="s2", name="scratch", status="busy")]


def _app(tmp_path, monkeypatch, **saved):
    """An app whose key file is opened for real, from a folder of this test's, with the
    passphrase as if typed this run, so that no store of secrets is asked."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(grange, "open_key", REAL_OPEN)
    p = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_FARM_SETTINGS", str(p))
    p.write_text(json.dumps({"grange_patterns": ON, "grange_lead_agent": "mira-barn", "grange_report": True,
                             "grange_owner": "octo-cat", **saved}))
    app = main.AgentFarm()
    app.collector.snapshot = _instances
    app._grange_passphrase = PASSPHRASE
    return app, p


def _run(app, steps):
    async def go():
        async with app.run_test(size=(110, 60)) as pilot:
            await pilot.pause(0.6)
            await steps(app, pilot)
            await pilot.press("q")
    asyncio.run(go())


def _status(app):
    return str(app.screen.query_one("#grange-status").render())


def _store(monkeypatch):
    kept = []
    here = type(desktop.current())
    monkeypatch.setattr(here, "secret_store", "the Keychain")
    monkeypatch.setattr(here, "keep_secret", lambda self, under, secret: kept.append((under, secret)) or "")
    return kept


def test_a_key_whose_entry_agrees_with_the_settings_signs_under_the_entrys_serial(tmp_path, monkeypatch, grange_pushes):
    key_folder(tmp_path, entry_json(serial=4))
    app, _ = _app(tmp_path, monkeypatch)

    async def steps(app, pilot):
        assert len(grange_pushes) == 1
        [who] = grange_pushes.leads
        assert (who.group, who.lead_agent, who.call_serial) == ("default", "mira-barn", 4)
        await pilot.press("s")
        await pilot.pause(0.3)
        assert "entry file" not in _status(app), "an entry that agrees with the settings is not spoken of"
        await pilot.press("escape")

    _run(app, steps)


def test_a_key_that_is_another_lead_agents_by_its_entry_file_signs_nothing(tmp_path, monkeypatch, grange_pushes,
                                                                          caplog):
    path = key_folder(tmp_path, entry_json(agent="hay-loft"), agent="hay-loft")
    app, _ = _app(tmp_path, monkeypatch, grange_key_file=str(path))
    opened = []
    monkeypatch.setattr(grange, "open_key", lambda *a, **k: opened.append(a[0]) or REAL_OPEN(*a, **k))

    async def steps(app, pilot):
        assert grange_pushes == [] and app.grange_lead is None
        assert app.grange_key_problem.kind == "another's"
        assert ("the key file ~/agent-grange-keys/default/hay-loft/hay-loft-private.pem cannot be used: the entry "
                "file beside it says it is hay-loft's key, not mira-barn's. Give that id as the lead agent id, or name "
                "mira-barn's key file.") in app.grange_words()
        app._grange_key_again = 0.0                      # past the time a file that is missing is looked for again
        await pilot.pause(1.3)
        assert len(opened) == 1, "it waits for the settings to name another id or file; it is not opened again"
        await pilot.press("s")
        await pilot.pause(0.3)
        lead = app.screen.query_one("#grange-lead")
        lead.focus()
        lead.value = "hay-loft"                          # the id the entry gives, as the status says to
        await pilot.press("enter")
        await pilot.pause(1.5)
        assert [who.lead_agent for who in grange_pushes.leads] == ["hay-loft"]
        assert _status(app).startswith("On: 1 session")
        await pilot.press("escape")

    with caplog.at_level(logging.DEBUG):
        _run(app, steps)
    assert "the agent-grange key file cannot be used (another's)" in caplog.text
    said = "\n".join(r.getMessage() for r in caplog.records if "settings changed" not in r.getMessage())
    assert "hay-loft" not in said and "mira-barn" not in said, "neither id is in the log"


def test_a_read_only_agents_key_signs_nothing(tmp_path, monkeypatch, grange_pushes):
    key_folder(tmp_path, entry_json(kind="read_only_agent"))
    app, _ = _app(tmp_path, monkeypatch)

    async def steps(app, pilot):
        assert grange_pushes == [] and app.grange_key_problem.kind == "read-only"
        assert ("cannot be used: the entry file beside it says it is a read-only agent's key, and sessions are "
                "reported with a lead agent's.") in app.grange_words()

    _run(app, steps)


def test_the_group_is_the_entry_files_when_the_settings_leave_it_at_its_default(tmp_path, monkeypatch, grange_pushes):
    path = key_folder(tmp_path, entry_json(group="staging", serial=2), group="staging")
    app, p = _app(tmp_path, monkeypatch, grange_key_file=str(path))

    async def steps(app, pilot):
        [who] = grange_pushes.leads
        assert (who.group, who.lead_agent, who.call_serial) == ("staging", "mira-barn", 2)
        await pilot.press("s")
        await pilot.pause(0.3)
        assert "The key's entry file says it is a key for the group staging, so the sessions go there." in _status(app)
        assert "grange_group" not in json.loads(p.read_text()), "the settings file is left as it was"
        await pilot.press("escape")

    _run(app, steps)


def test_a_group_the_settings_file_names_is_held_to_the_entry_file(tmp_path, monkeypatch, grange_pushes):
    path = key_folder(tmp_path, entry_json(group="staging"), group="staging")
    app, _ = _app(tmp_path, monkeypatch, grange_key_file=str(path), grange_group="prod")

    async def steps(app, pilot):
        assert grange_pushes == [] and app.grange_key_problem.kind == "another group"
        assert ("cannot be used: the entry file beside it says it is a key for the group staging, and the settings "
                "file names the group prod.") in app.grange_words()

    _run(app, steps)


def test_a_key_file_named_with_no_lead_agent_id_given_has_the_id_filled_in_from_its_entry_file(tmp_path, monkeypatch,
                                                                                              grange_pushes):
    path = key_folder(tmp_path, entry_json(serial=3))
    app, p = _app(tmp_path, monkeypatch, grange_lead_agent="")

    async def steps(app, pilot):
        assert grange_pushes == []
        await pilot.press("s")
        await pilot.pause(0.3)
        lead, box = app.screen.query_one("#grange-lead"), app.screen.query_one("#grange-key-file")
        assert lead.value == "" and box.value == ""
        box.focus()
        box.value = "~/agent-grange-keys/default/mira-barn/mira-barn-private.pem"
        await pilot.press("enter")
        await pilot.pause(1.5)
        assert lead.value == "mira-barn" and json.loads(p.read_text())["grange_lead_agent"] == "mira-barn"
        assert [(who.lead_agent, who.call_serial) for who in grange_pushes.leads] == [("mira-barn", 3)]
        said = _status(app).split("\n")
        assert said[0].startswith("On: 1 session signed and sent to port 7788"), "how reporting goes is still said"
        assert said[1] == "The lead agent id mira-barn is from the entry file beside the key file."
        lead.focus()
        lead.value = "hay-loft"                          # another id given: the line was of the one filled in
        await pilot.press("enter")
        await pilot.pause(1.0)
        assert "is from the entry file" not in _status(app)
        # The file named was the usual place for mira-barn, which is kept as no name, so the
        # field follows the id as it always has.
        assert "there is no key file at ~/agent-grange-keys/default/hay-loft/hay-loft-private.pem" in _status(app)
        await pilot.press("escape")

    _run(app, steps)
    assert path.exists()


def test_a_key_file_named_where_the_entry_files_settle_no_id_fills_nothing_in(tmp_path, monkeypatch, grange_pushes):
    key_folder(tmp_path, entry_json(), entry_json(OTHER_KEY, agent="hay-loft"), agent="barn")   # barn-private.pem
    app, p = _app(tmp_path, monkeypatch, grange_lead_agent="")

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.3)
        box = app.screen.query_one("#grange-key-file")
        box.focus()
        box.value = "~/agent-grange-keys/default/barn/barn-private.pem"
        await pilot.press("enter")
        await pilot.pause(1.0)
        assert app.screen.query_one("#grange-lead").value == "" and app.settings.grange_lead_agent == ""
        assert "nothing is sent until this computer has a lead agent id" in _status(app)
        await pilot.press("escape")

    _run(app, steps)
    assert grange_pushes == []


def test_an_id_given_while_the_entry_files_were_being_read_is_not_written_over(tmp_path, monkeypatch, grange_pushes):
    path = key_folder(tmp_path, entry_json())
    app, _ = _app(tmp_path, monkeypatch, grange_lead_agent="", grange_key_file=str(path), grange_report=False)

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.3)
        app.settings.grange_lead_agent = "hay-loft"      # given since the files were asked about
        app.screen.lead_found(str(path), "mira-barn")
        assert app.settings.grange_lead_agent == "hay-loft" and app.screen.query_one("#grange-lead").value == ""
        app.settings.grange_lead_agent = ""
        app.screen.lead_found("~/keys/other.pem", "mira-barn")       # an answer about a file since left
        assert app.settings.grange_lead_agent == ""
        await pilot.press("escape")

    _run(app, steps)


def test_a_passphrase_that_opens_another_lead_agents_key_is_not_kept(tmp_path, monkeypatch, grange_pushes):
    path = key_folder(tmp_path, entry_json(agent="hay-loft"), agent="hay-loft")
    app, _ = _app(tmp_path, monkeypatch, grange_key_file=str(path))
    app._grange_passphrase = ""                          # none typed yet this run, and the store has none
    monkeypatch.setattr(type(desktop.current()), "read_secret", lambda self, name: ((), ""))
    kept = _store(monkeypatch)

    async def steps(app, pilot):
        assert app.grange_key_problem.kind == "locked"
        await pilot.press("s")
        await pilot.pause(0.3)
        app.screen.query_one("#grange-passphrase").focus()
        for c in PASSPHRASE:
            await pilot.press("space" if c == " " else c)
        await pilot.press("enter")
        await pilot.pause(1.2)
        assert kept == [] and app._grange_passphrase == "" and app.grange_lead is None
        assert _status(app).startswith("Nothing was kept: the key file ~/agent-grange-keys/default/hay-loft/"
                                       "hay-loft-private.pem cannot be used: the entry file beside it says it is "
                                       "hay-loft's key, not mira-barn's.")
        assert app.grange_key_problem.kind == "another's"
        assert "the entry file beside it says it is hay-loft's key" in app.grange_waiting_for()
        await pilot.press("escape")

    _run(app, steps)
    assert grange_pushes == []
