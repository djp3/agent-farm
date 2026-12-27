"""A monitor nobody can see draws nothing, and goes on with everything else. Its window says when
that is (the Mac's AppDelegate.swift, linux/agent_farm.py) with two keys that no keyboard has."""
import ast
import asyncio
import json
import re
import time
from pathlib import Path

from textual import events
from textual._xterm_parser import XTermParser
from textual.drivers.headless_driver import HeadlessDriver
from textual.widgets import Static
from textual.widgets.tree import TreeNode

import main
from collector import Instance

ROOT = Path(__file__).resolve().parent.parent
GONE, BACK = "\x1b[57397u", "\x1b[57398u"


def inst(pid, name, status="idle"):
    now = time.time()                                    # its age shows in its row and under it, to the second
    return Instance(pid=pid, session_id=f"s{pid}", name=name, alive=True, status=status, started_at=now,
                    status_since=now)


def says(app, sent: str) -> None:
    """The window sends the monitor some bytes, as its terminal would."""
    for event in XTermParser().feed(sent):
        app.post_message(event)


def drawn(monkeypatch) -> list:
    """Everything drawn from now on: each text a widget is given, each row of the tree."""
    done, update, set_label = [], Static.update, TreeNode.set_label
    monkeypatch.setattr(Static, "update", lambda self, *a, **k: (done.append(self.id), update(self, *a, **k))[1])
    monkeypatch.setattr(TreeNode, "set_label", lambda self, label: (done.append("row"), set_label(self, label))[1])
    return done


def drive(steps, farm, **settings):
    path = main.Settings.path()
    path.write_text(json.dumps({"show_usage": True, "show_projects": True, "show_expiring": True, **settings}))

    async def go():
        app = main.AgentFarm()
        app.collector.snapshot = lambda: list(farm)
        async with app.run_test(size=(160, 60)) as pilot:
            await pilot.pause(1.3)                       # a tick applies the snapshot
            await steps(app, pilot)
    asyncio.run(go())


def rows(app) -> list[str]:
    return [str(n.label) for n in app.query_one("#tree").root.children]


def test_both_windows_send_the_keys_the_monitor_listens_for():
    swift = (ROOT / "macos" / "Sources" / "AgentFarm" / "AppDelegate.swift").read_text()
    seen, gone = re.search(r'inSight \? "(.+?)" : "(.+?)"\)\.utf8', swift).groups()
    assert (gone.replace("\\u{1b}", "\x1b"), seen.replace("\\u{1b}", "\x1b")) == (GONE, BACK)
    [pair] = [node.value for node in ast.parse((ROOT / "linux" / "agent_farm.py").read_text()).body
              if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "(OUT_OF_SIGHT, IN_SIGHT)"]
    assert ast.literal_eval(pair) == (GONE.encode(), BACK.encode())
    assert [e.key for e in XTermParser().feed(GONE + BACK)] == [main.OUT_OF_SIGHT, main.IN_SIGHT]


def test_out_of_sight_nothing_is_drawn_and_back_in_sight_it_is_drawn_at_once_with_what_came(monkeypatch):
    farm = [inst(1, "orchard")]
    done = drawn(monkeypatch)

    async def steps(app, pilot):
        done.clear()
        await pilot.pause(1.3)
        assert "detail-body" in done                     # in sight: every second
        says(app, GONE)
        await pilot.pause()
        done.clear()
        farm.append(inst(2, "pasture"))
        for render in (app.render_usage, app.render_farm, app.render_grange, app.render_expiring):
            render()                                     # a scan ended, or the minute went by
        await pilot.pause(2.3)
        assert done == [] and not app.in_sight
        assert len(app.instances) == 2                   # read all the same
        assert len(rows(app)) == 1
        says(app, BACK)
        await pilot.pause()
        assert app.in_sight and any("pasture" in row for row in rows(app))
        assert {"fleet", "detail-body"} <= set(done)
    drive(steps, farm)


def test_out_of_sight_the_grange_the_title_and_the_limits_carry_on(monkeypatch, grange_pushes):
    """The boards must not drop the sessions, the Dock and the window lists show the title, and
    the limits that are shown on return are those of the work done meanwhile."""
    farm = [inst(1, "proj-7 docs")]
    titles, fetched = [], []
    monkeypatch.setattr(HeadlessDriver, "write",
                        lambda self, data: titles.append(data) if data.startswith("\x1b]0;") else None)
    monkeypatch.setattr(main.AgentFarm, "fetch_limits", lambda self: fetched.append(self.in_sight))

    async def steps(app, pilot):
        says(app, GONE)
        await pilot.pause()
        titles.clear(), fetched.clear(), grange_pushes.clear()
        app._limits_last_try = float("-inf")             # the last fetch was long ago
        farm[:] = [inst(1, "proj-7 docs", "busy")]
        await pilot.pause(1.5)
        assert titles == [main.title_sequence(f"{main.WINDOW_TITLE} {main.CHICKEN}")]
        assert fetched == [False]
        assert [[a["state"] for a in agents] for _, agents in grange_pushes] == [["busy"]]
    drive(steps, farm, show_limits=True, grange_report=True, grange_owner="octo-cat", grange_lead_agent="mira-barn",
          grange_patterns=[{"pattern": "^proj-", "enabled": True}])


def test_whoever_types_or_clicks_sees_the_window_whatever_it_said(monkeypatch):
    async def steps(app, pilot):
        for act in (lambda: pilot.press("down"), lambda: pilot.click("#tree")):
            says(app, GONE)
            await pilot.pause()
            assert not app.in_sight
            await act()
            assert app.in_sight
    drive(steps, [inst(1, "orchard")])


def test_the_windows_word_is_not_taken_for_the_user_typing():
    """Textual takes any key for a sign that the app is in front, and hands it to what has the
    focus: in the settings that may be a field."""
    heard = []

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.2)
        owner = app.screen.query_one("#grange-owner")
        owner.focus()
        app.screen.on_key = heard.append
        app.post_message(events.AppBlur())
        await pilot.pause()
        assert not app.app_focus
        says(app, GONE + BACK)
        await pilot.pause()
        assert app.in_sight and not app.app_focus and heard == [] and owner.value == ""
    drive(steps, [inst(1, "orchard")])


def test_the_settings_rest_too_and_the_monitor_under_them_comes_back(monkeypatch):
    """Their line on agent-grange moves with the clock. The list under them is brought up to date
    as the window is seen again, before they are closed."""
    farm = [inst(1, "orchard")]
    done = drawn(monkeypatch)

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.2)
        app.grange_words = lambda: f"accepted at {time.time()}"          # it moves with the clock
        done.clear()
        await pilot.pause(1.2)
        assert "grange-status" in done
        says(app, GONE)
        await pilot.pause()
        done.clear()
        farm.append(inst(2, "pasture"))
        await pilot.pause(2.3)
        assert done == []
        says(app, BACK)
        await pilot.pause()
        assert "grange-status" in done and len(rows(app)) == 2
        await pilot.press("escape")
        await pilot.pause()
        assert len(rows(app)) == 2
    drive(steps, farm)


def test_the_title_and_the_limits_carry_on_out_of_sight_with_the_settings_open(monkeypatch):
    """The settings screen has no session list, but the app finds the one under it: a query on the
    app goes to its main screen."""
    farm = [inst(1, "orchard")]
    titles = []
    monkeypatch.setattr(HeadlessDriver, "write",
                        lambda self, data: titles.append(data) if data.startswith("\x1b]0;") else None)
    monkeypatch.setattr(main.AgentFarm, "fetch_limits", lambda self: None)

    async def steps(app, pilot):
        await pilot.press("s")
        await pilot.pause(0.2)
        says(app, GONE)
        await pilot.pause()
        assert isinstance(app.screen, main.SettingsScreen) and not app.in_sight
        titles.clear()
        app._limits_worked = False
        farm[:] = [inst(1, "orchard", "busy")]           # a burst of work,
        await pilot.pause(1.5)
        farm[:] = [inst(1, "orchard")]                   # over before anyone looks
        await pilot.pause(1.2)
        assert titles == [main.title_sequence(f"{main.WINDOW_TITLE} {main.CHICKEN}"),
                          main.title_sequence(main.WINDOW_TITLE)]
        assert app._limits_worked                        # so the limits are fetched for it
    drive(steps, farm, show_limits=True)


def test_quitting_out_of_sight_leaves_no_title_behind(monkeypatch):
    titles = []
    monkeypatch.setattr(HeadlessDriver, "write",
                        lambda self, data: titles.append(data) if data.startswith("\x1b]0;") else None)

    async def steps(app, pilot):
        says(app, GONE)
        await pilot.pause()
        app.exit()                                       # SIGTERM: the window was closed
        time.sleep(0.05)
    drive(steps, [inst(1, "orchard", "busy")])
    assert titles[-1] == main.title_sequence("")


def test_a_window_seen_before_the_first_list_came_still_says_it_is_starting(monkeypatch):
    async def go():
        app = main.AgentFarm()
        app.collector.snapshot = lambda: None
        async with app.run_test(size=(120, 40)) as pilot:
            says(app, GONE + BACK)
            await pilot.pause(0.2)
            assert "starting" in str(app.query_one("#fleet").render())
    asyncio.run(go())
