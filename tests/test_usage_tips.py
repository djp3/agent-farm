"""A day's bar in the usage table says how much, and the tip under the mouse says of what: each
model's part of the day in the measure on show, to the last token. The scanner keeps every
measure by model for that, the day rows carry the tip, and the panel shows the one the mouse
is on, including when the text changes or scrolls under a mouse that stays where it is."""
import asyncio
import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
from textual.widgets import Tooltip

import main
from usage import BY_MODEL, DayUsage, UsageScanner, message_weight

MEASURES = [key for key, _, _ in main.USAGE_METRICS]


# ---- the scanner ---------------------------------------------------------------------------
def _row(mid, model, ts, **usage):
    return json.dumps({"type": "assistant", "timestamp": ts, "sessionId": "s",
                       "message": {"id": mid, "model": model, "role": "assistant",
                                   "content": [{"type": "text", "text": "x"}], "usage": usage}})


def test_every_measure_is_kept_by_model_and_the_parts_add_up_to_the_day(tmp_path):
    ts = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    fable = dict(output_tokens=10, input_tokens=2, cache_read_input_tokens=300, cache_creation_input_tokens=40)
    opus = dict(output_tokens=5, input_tokens=1)
    p = tmp_path / "t.jsonl"
    p.write_text("\n".join([
        _row("m1", "claude-fable-5-2", ts, **fable), _row("m1", "claude-fable-5-2", ts, **fable),   # one message
        _row("m2", "claude-fable-5-2", ts, **fable),
        _row("m3", "claude-opus-5-5", ts, **opus),
    ]) + "\n")
    u = UsageScanner()
    u._scan_transcript(str(p))
    u._publish()
    day = u.report(1)[0]
    assert set(MEASURES) == set(BY_MODEL)                       # a measure the table shows can be split
    assert day.by_model("out_tokens") == Counter({"fable-5-2": 20, "opus-5-5": 5})
    assert day.by_model("in_tokens") == Counter({"fable-5-2": 2 * 342, "opus-5-5": 1})
    assert day.by_model("messages") == Counter({"fable-5-2": 2, "opus-5-5": 1})
    assert day.by_model("weight") == pytest.approx({"fable-5-2": 2 * message_weight("fable-5-2", fable),
                                                    "opus-5-5": message_weight("opus-5-5", opus)})
    for measure in MEASURES:
        assert sum(day.by_model(measure).values()) == pytest.approx(getattr(day, measure))


def test_the_panel_gets_its_own_copy_of_every_split():
    u = UsageScanner()
    d = u._day(datetime.now().date().isoformat())
    for name in BY_MODEL.values():
        getattr(d, name)["fable-5-2"] = 5
    u._publish()
    for name in BY_MODEL.values():
        getattr(d, name)["opus-5-5"] = 1                         # the scanner thread works on
    seen = u.report(1)[0]
    for name in BY_MODEL.values():
        assert getattr(seen, name) == Counter({"fable-5-2": 5}) and getattr(seen, name) is not getattr(d, name)


# ---- the tip -------------------------------------------------------------------------------
def _day(date="2026-11-03", **models):
    """A day whose models each have (output, input, messages, weight)."""
    d = DayUsage(date=date)
    for model, figures in models.items():
        model = model.replace("_", "-")
        for (measure, name), n in zip(BY_MODEL.items(), figures):
            getattr(d, name)[model] += n
            setattr(d, measure, getattr(d, measure) + n)
    return d


def _look(model):
    return {"fable-5-2": ("#3987e5", "█"), "opus-5-5": ("#d95926", "▓")}.get(model, main.MODEL_OTHER)


def _plain(tip):
    return main.tip_text(tip).plain.splitlines()


def test_a_count_is_given_to_the_last_digit_with_each_models_share_largest_first():
    day = _day(opus_5_5=(40_321, 0, 0, 0), fable_5_2=(1_234_567, 0, 0, 0), haiku_5_5=(977, 0, 0, 0))
    tip = main.day_tip(day, "out_tokens", "output tokens", None, _look)
    assert _plain(tip) == ["Tue Nov 03",
                           "output tokens",
                           "█ fable-5-2  1,234,567  97%",
                           "▓ opus-5-5      40,321   3%",
                           "· haiku-5-5        977  <1%",
                           "  total      1,275,865"]
    swatches = [line[0] for line in tip[2:5]]
    assert swatches == [("█", "#3987e5"), ("▓", "#d95926"), ("·", main.MODEL_OTHER[0])]   # as the bar below draws them


def test_limit_use_is_given_as_the_percent_the_bar_shows_only_finer():
    day = _day(fable_5_2=(0, 0, 0, 300.0), opus_5_5=(0, 0, 0, 100.0), haiku_5_5=(0, 0, 0, 0.01))
    tip = main.day_tip(day, "weight", "est. % of weekly limit", 0.01, _look)
    assert _plain(tip) == ["Tue Nov 03",
                           "est. % of weekly limit",
                           "█ fable-5-2   3.00%",
                           "▓ opus-5-5    1.00%",
                           "· haiku-5-5  <0.01%",
                           "  total       4.00%"]
    assert "$" not in main.tip_text(tip).plain                 # a weight never reaches the screen as money


def test_one_model_needs_no_total_and_a_day_with_nothing_has_no_tip():
    alone = main.day_tip(_day(fable_5_2=(0, 0, 7, 0)), "messages", "API messages", None, _look)
    assert _plain(alone) == ["Tue Nov 03", "API messages", "█ fable-5-2  7  100%"]
    assert main.day_tip(_day(), "messages", "API messages", None, _look) is None
    assert main.day_tip(_day(fable_5_2=(5, 0, 0, 0)), "messages", "API messages", None, _look) is None


def test_a_tip_fits_the_tooltip_whatever_the_names_and_the_numbers():
    day = DayUsage(date="2026-11-03")
    for model, n in (("us.anthropic.fable-5-2-20261001-v1:0", 1_533_840_000), ("haiku-4-5-20251001", 36_824_942),
                     ("fable-5-2", 9)):
        day.in_by_model[model] += n
        day.in_tokens += n
    lines = _plain(main.day_tip(day, "in_tokens", "input tokens incl. cache", None, _look))
    assert all(len(line) <= main.TIP_W for line in lines)
    assert lines[2].endswith("  1,533,840,000  98%") and "…" in lines[2]          # the name gives way, not the figures
    assert lines[2].startswith("· us.") and "v1:0" in lines[2]                    # and keeps both of its ends
    assert all(len(label) + len("Wed Sep 30 · ") >= 0 and len(label) <= main.TIP_W for _, label, _ in main.USAGE_METRICS)


def test_a_models_name_is_made_safe_to_draw():
    day = DayUsage(date="2026-11-03", messages=1, messages_by_model=Counter({"fable\x1b[31m-5\x07-2": 1}))
    assert _plain(main.day_tip(day, "messages", "API messages", None, _look))[2].startswith("· fable[31m-5-2 ")


# ---- the rows of the table -------------------------------------------------------------------
NOW = datetime(2026, 11, 4, 7, 0, tzinfo=timezone.utc).timestamp()


class Scanner:
    """Fourteen days ending today: fable and opus at work on all but two of them."""
    scanned_once = True

    def __init__(self):
        today = datetime.fromtimestamp(NOW).date()
        self.days = []
        for i in range(14):
            date = (today - timedelta(days=13 - i)).isoformat()
            self.days.append(_day(date) if i in (1, 11) else
                             _day(date, fable_5_2=(1000 * (i + 1), 90_000 * (i + 1), 10 + i, 30.0 * (i + 1)),
                                  opus_5_5=(321 + i, 4_000, 3, 12.5)))

    def report(self, n):
        return self.days

    def model_split(self, n):
        c = Counter()
        for d in self.days:
            c.update(d.out_by_model)
        return c.most_common()

    def project_split(self, since):
        return {"acme/a": sum((d.weight_by_model for d in self.days), Counter())}


def _pct(figure: str) -> float:
    return float(figure.rstrip("%"))


def _row_tips(text):
    """Each line of a text with the tips its cells carry."""
    out, at = [], 0
    for line in text.plain.split("\n"):
        tips = {tuple(map(tuple, s.style.meta["tip"])) for s in text.spans
                if not isinstance(s.style, str) and "tip" in s.style.meta and s.start < at + len(line) and s.end > at}
        covered = all(any(not isinstance(s.style, str) and "tip" in s.style.meta and s.start <= k < s.end
                          for s in text.spans) for k in range(at, at + len(line)))
        out.append((line, tips, covered))
        at += len(line) + 1
    return out


@pytest.mark.parametrize("measure", range(len(main.USAGE_METRICS)))
def test_each_day_with_use_carries_its_tip_across_its_whole_row_and_nothing_else_does(monkeypatch, measure):
    monkeypatch.setattr(main, "_model_slot", {})
    scan = Scanner()
    key, label, _ = main.USAGE_METRICS[measure]
    text = main.usage_text(scan, measure, 48, None, False, now=NOW)
    rows = _row_tips(text)
    days = [r for r in rows if re.match(r"^(Mon|Tue|Wed|Thu|Fri|Sat|Sun) ", r[0])]
    assert len(days) == 14
    assert all(not tips for line, tips, _ in rows if (line, tips, _) not in days)
    for k, (d, (line, tips, covered)) in enumerate(zip(scan.days, days)):
        if k in (1, 11):
            assert not tips and line.rstrip().endswith("0")
            continue
        [tip] = tips
        assert covered                                           # the label, the bar, the room after it, the value
        lines = _plain(tip)
        assert lines[0] == f"{datetime.strptime(d.date, '%Y-%m-%d'):%a %b %d}" and lines[0][:3] == line[:3]
        assert lines[1] == ("est. share of use" if key == "weight" else label)
        assert [ln.split()[1] for ln in lines[2:4]] == ["fable-5-2", "opus-5-5"] and lines[4].split()[0] == "total"
        if key == "weight":                                      # the row rounds what the tip gives finer
            assert _pct(lines[4].split()[1]) == pytest.approx(_pct(line.split()[-1]), abs=0.051)
        else:
            assert int(lines[4].split()[1].replace(",", "")) == getattr(d, key)
            assert [int(ln.split()[2].replace(",", "")) for ln in lines[2:4]] == [n for _, n in d.by_model(key).most_common()]


def test_with_a_week_to_measure_against_the_tip_is_in_the_bars_own_percent(monkeypatch):
    from limits import LimitsReport, Window
    monkeypatch.setattr(main, "_model_slot", {})
    reset = datetime(2026, 11, 7, 7, 0, tzinfo=timezone.utc)
    report = LimitsReport((Window("weekly_all:", "week", 34.0, reset, 7 * 86400),), "ultra", NOW, "", ())
    days = [r for r in _row_tips(main.usage_text(Scanner(), 0, 48, report, True, now=NOW)) if r[1]]
    [tip] = days[-1][1]
    lines = _plain(tip)
    assert lines[1] == "est. % of weekly limit"
    parts = [_pct(ln.split()[2]) for ln in lines[2:4]]
    assert sum(parts) == pytest.approx(_pct(lines[4].split()[1]), abs=0.011)
    assert _pct(lines[4].split()[1]) == pytest.approx(_pct(days[-1][0].split()[-1]), abs=0.051)


def test_drawing_the_same_days_again_is_no_change(monkeypatch):
    """The panel is made afresh every few seconds and drawn only when it looks different: tips
    that were not the same from one making to the next would have it drawn every time."""
    monkeypatch.setattr(main, "_model_slot", {})
    first, again = (main.usage_text(Scanner(), 1, 48, None, False, now=NOW) for _ in range(2))
    assert main._looks(first) == main._looks(again)
    other = Scanner()
    other.days[-1].out_by_model["opus-5-5"] += 1
    other.days[-1].out_by_model["fable-5-2"] -= 1                # the same bar, made of something else
    changed = main.usage_text(other, 1, 48, None, False, now=NOW)
    assert changed.plain == first.plain and main._looks(changed) != main._looks(first)


# ---- under the mouse -------------------------------------------------------------------------
def _app(monkeypatch, size, steps):
    monkeypatch.setattr(main, "_model_slot", {})                 # the models' looks start afresh

    async def go():
        app = main.AgentFarm(show_usage=True)
        app.collector.snapshot = lambda: []
        scan = Scanner()
        today = datetime.now().date()
        for i, d in enumerate(scan.days):                        # the app's days end today
            d.date = (today - timedelta(days=13 - i)).isoformat()
        app.usage.days = {d.date: d for d in scan.days}
        app.usage._publish()
        app.usage.scanned_once = True
        app.usage.scan = lambda: False                           # and nothing is read from this Mac
        app.usage_metric = 1                                     # output tokens
        async with app.run_test(size=size, tooltips=True) as pilot:
            await pilot.pause(0.5)
            body = app.query_one("#usage-body", main.TipText)
            lines = body.content.plain.splitlines()
            rows = [k for k, line in enumerate(lines) if re.match(r"^(Mon|Tue|Wed|Thu|Fri|Sat|Sun) ", line)]
            await steps(app, pilot, body, rows, scan.days)
    asyncio.run(go())


def _shown(app):
    tip = app.screen.get_child_by_type(Tooltip)
    return str(tip.content).splitlines() if tip.display else None


async def _rest(pilot, widget, x, y):
    """Bring the mouse to a place and leave it there. A tooltip on show goes at the first move
    and Textual counts the wait from the next one, as it does for a real mouse on its way."""
    await pilot.hover(widget, offset=(x + 1, y))
    await pilot.hover(widget, offset=(x, y))
    await pilot.pause(main.AgentFarm.TOOLTIP_DELAY + 0.3)


def test_the_tip_of_the_row_under_the_mouse_is_the_tooltip(monkeypatch):
    async def steps(app, pilot, body, rows, days):
        assert _shown(app) is None
        await _rest(pilot, body, 20, rows[-1])
        shown = _shown(app)
        assert shown[0] == f"{datetime.now():%a %b %d}" and shown[1] == "output tokens"
        assert shown[2:] == ["█ fable-5-2  14,000  98%", "▓ opus-5-5      334   2%", "  total      14,334"]
        tip = app.screen.get_child_by_type(Tooltip)
        assert main.TIP_W == tip.styles.max_width.value - tip.styles.padding.width      # what a tip is fitted to
        assert tip.size.height == len(shown)                     # no line was broken in two
        await _rest(pilot, body, 3, rows[0])                     # on the day's name, not its bar
        assert _shown(app)[2:] == ["█ fable-5-2  1,000  76%", "▓ opus-5-5     321  24%", "  total      1,321"]
        await _rest(pilot, body, 20, rows[1])                    # a day with no use
        assert _shown(app) is None
        await _rest(pilot, body, 20, rows[0] - 1)                # the header over the table
        assert _shown(app) is None
    _app(monkeypatch, (150, 60), steps)


def test_a_tip_left_up_follows_the_days_figures(monkeypatch):
    async def steps(app, pilot, body, rows, days):
        await _rest(pilot, body, 20, rows[-1])
        assert _shown(app)[-1] == "  total      14,334"
        days[-1].out_by_model["opus-5-5"] += 1000                # a scan while the mouse stays put
        days[-1].out_tokens += 1000
        app.usage._publish()
        app.render_usage()
        await pilot.pause(0.3)
        assert _shown(app)[2:] == ["█ fable-5-2  14,000  91%", "▓ opus-5-5    1,334   9%", "  total      15,334"]
        app.action_cycle_metric()                                # and the measure changing under it
        await pilot.pause(0.3)
        assert _shown(app)[1] == "input tokens incl. cache"
    _app(monkeypatch, (150, 60), steps)


def test_a_tip_left_up_follows_the_rows_when_they_scroll_under_the_mouse(monkeypatch):
    def title(day):
        return f"{datetime.strptime(day.date, '%Y-%m-%d'):%a %b %d}"

    async def steps(app, pilot, body, rows, days):
        scroll = app.query_one("#usage-scroll")
        assert scroll.max_scroll_y > rows[3]                     # a window too short for the table
        scroll.scroll_to(y=rows[2], animate=False)               # its third day is the first row in view
        await pilot.pause(0.2)
        await _rest(pilot, scroll, 20, 1)                        # under its top border
        assert _shown(app)[0] == title(days[2])
        scroll.scroll_to(y=rows[3], animate=False)
        await pilot.pause(0.3)
        assert _shown(app)[0] == title(days[3])
        scroll.scroll_to(y=rows[1], animate=False)               # a day with no use comes under it
        await pilot.pause(0.3)
        assert _shown(app) is None
    _app(monkeypatch, (150, 24), steps)


def test_the_other_tooltips_are_as_they_were(monkeypatch):
    async def steps(app, pilot, body, rows, days):
        fleet = app.query_one("#fleet")
        await _rest(pilot, body, 20, rows[-1])
        assert _shown(app)[1] == "output tokens"
        await _rest(pilot, fleet, 2, 0)
        assert _shown(app)[0].startswith("0 agent sessions")
        assert not isinstance(fleet, main.TipText) and not isinstance(app.query_one("#projects"), main.TipText)
    _app(monkeypatch, (150, 60), steps)
