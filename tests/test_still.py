"""Everything on the screen is made afresh each second, mostly with the same words. Only what looks
different is drawn again: styling and sending the rest was about half of what drawing cost."""
import asyncio

from rich.text import Text
from textual.widgets import Static
from textual.widgets.tree import TreeNode

import main
from collector import Agent, Instance


def _session(pid, name, status="idle", agents=()):
    return Instance(pid=pid, session_id=f"s{pid}", name=name, alive=True, status=status, agents=list(agents))


def _run(farm, steps):
    """The app on `farm`, with every text and row drawn kept in `done`."""
    async def go():
        app = main.AgentFarm()
        app.collector.snapshot = lambda: list(farm)
        async with app.run_test(size=(160, 60)) as pilot:
            await pilot.pause(1.3)
            await steps(app, pilot)
    asyncio.run(go())


def _drawn(monkeypatch) -> list[str]:
    done, update, set_label = [], Static.update, TreeNode.set_label
    monkeypatch.setattr(Static, "update", lambda self, *a, **k: (done.append(self.id), update(self, *a, **k))[1])
    monkeypatch.setattr(TreeNode, "set_label",
                        lambda self, label: (done.append(label.plain.split()[0]), set_label(self, label))[1])
    return done


def test_a_row_is_drawn_again_when_it_changes_and_the_others_are_not(monkeypatch):
    farm = [_session(1, "orchard"), _session(2, "pasture")]
    done = _drawn(monkeypatch)

    async def steps(app, pilot):
        await pilot.pause(1.2)                           # a row is new the first time it comes round
        done.clear()
        await pilot.pause(2.2)
        assert done == []                                # ticks, with nothing new
        farm[0] = _session(1, "orchard", "waiting")      # first already, so the order stays
        await pilot.pause(1.2)
        assert "orchard" in done and "pasture" not in done
        assert "fleet" in done                           # its square changed color
    _run(farm, steps)


def test_a_row_is_drawn_again_for_its_icon_alone():
    """The icon's color says the state and its shape whether the row folds, and neither is in
    the label: the same words must not keep an icon that is out of date."""
    async def steps(app, pilot):
        tree = app.query_one("#tree", main.AgentTree)
        node = tree.root.children[0]
        drawn, set_label = [], node.set_label
        node.set_label = lambda label: (drawn.append(label.plain), set_label(label))
        look = ["green"]
        tree.look_lookup = lambda key: main.Look(look[0], "bold")

        def show(folds):
            drawn.clear()
            tree.show_row(node, Text("orchard"), folds=folds)
            return len(drawn)
        assert [show(False), show(False)] == [1, 0]
        look[0] = "yellow"
        assert [show(False), show(False)] == [1, 0]
        assert [show(True), show(True)] == [1, 0] and node.allow_expand
    _run([_session(1, "orchard")], steps)


def test_a_session_that_gets_its_first_subagent_gets_its_fold_arrow_at_once():
    farm = [_session(1, "orchard")]

    async def steps(app, pilot):
        [node] = app.query_one("#tree").root.children
        assert not node.allow_expand
        farm[0] = _session(1, "orchard", agents=[Agent(agent_id="w1", name="worker", status="running")])
        app.apply_snapshot(list(farm))
        assert node.allow_expand and len(node.children) == 1
        farm[0] = _session(1, "orchard")
        app.apply_snapshot(list(farm))
        assert not node.allow_expand and len(node.children) == 0
    _run(farm, steps)


def test_a_text_is_drawn_again_for_any_change_in_how_it_looks():
    seen = []

    class Shown(main.StillText):
        def refresh(self, *a, **k):
            seen.append(1)
            return super().refresh(*a, **k)

    async def steps(app, pilot):
        text = Shown("", id="made-up")
        await app.mount(text)

        def draws(content):
            seen.clear()
            text.update(content)
            return bool(seen)
        plain, dim = Text("sent"), Text("sent", style="dim")
        assert plain == dim                              # rich: the same words and spans
        assert draws(plain) and not draws(Text("sent"))
        assert draws(dim) and not draws(Text("sent", style="dim"))
        assert draws(Text.assemble(("sent", "red"))) and draws(Text.assemble(("sent", "green")))
        assert draws("sent") and draws("sent")           # no text of ours: drawn as Textual does
    _run([_session(1, "orchard")], steps)
