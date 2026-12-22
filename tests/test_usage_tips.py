"""A day's bar in the usage table says how much, and the tip under the mouse says of what: each
model's part of the day in the measure on show, to the last token. The scanner keeps every
measure by model for that, the day rows carry the tip, and the panel shows the one the mouse
is on, including when the text changes or scrolls under a mouse that stays where it is.
The week bars have tips too: what the week's percent, or a model's week's, is made of. So do
the rows of the project graph: a project's percent by model."""
import asyncio
import json
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
from rich.cells import cell_len
from textual.geometry import Offset
from textual.widgets import Tooltip

import main
from limits import LimitsReport, Window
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


def test_a_tip_is_sized_in_cells_so_wide_names_keep_the_figures_in_line():
    """牧 takes two cells: counted as one, its row's figures would stand out of line."""
    day = DayUsage(date="2026-11-03")
    for model, n in (("fable-5-2", 1_000), ("模型甲-5-2", 300), ("牧场灌溉排水系统修复审查记录归档备份迁移-v1:0", 20)):
        day.out_by_model[model] += n
        day.out_tokens += n
    lines = _plain(main.day_tip(day, "out_tokens", "output tokens", None, _look))
    assert lines[2:] == ["█ fable-5-2               1,000  76%",
                         "· 模型甲-5-2                300  23%",
                         "· 牧场灌溉排水…迁移-v1:0     20   2%",     # the name gives way by its cells too
                         "  total                   1,320"]
    assert {cell_len(line) for line in lines[2:5]} == {main.TIP_W}           # one width, the tooltip's


def test_a_models_name_is_made_safe_to_draw():
    day = DayUsage(date="2026-11-03", messages=1, messages_by_model=Counter({"fable\x1b[31m-5\x07-2": 1}))
    assert _plain(main.day_tip(day, "messages", "API messages", None, _look))[2].startswith("· fable[31m-5-2 ")


# ---- the rows of the table -------------------------------------------------------------------
NOW = datetime(2026, 11, 4, 7, 0, tzinfo=timezone.utc).timestamp()


class Scanner:
    """Fourteen days ending today: fable and opus at work on all but two of them. `split` is
    each project's weight by model since a week began; without one it is all the days'."""
    scanned_once = True

    def __init__(self, split=None):
        self.split = split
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
        if self.split is not None:
            return self.split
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
    monkeypatch.setattr(main, "_model_slot", {})
    days = [r for r in _row_tips(main.usage_text(Scanner(), 0, 48, _limits(WEEK, surfaces=()), True, now=NOW))
            if r[1] and not r[0].startswith("week")]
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


# ---- the week bars ---------------------------------------------------------------------------
RESET = datetime(2026, 11, 7, 7, 0, tzinfo=timezone.utc)
WEEK = Window("weekly_all:", "week", 34.0, RESET, 7 * 86400)
FABLE_WEEK = Window("weekly_scoped:Fable", "week · fable", 20.0, RESET + timedelta(days=1), 7 * 86400)
SESSION = Window("session:", "session", 12.0, datetime(2026, 11, 4, 9, 0, tzinfo=timezone.utc), 5 * 3600)
EXTRA = Window("extra_usage", "extra", 10.0, None)


def _limits(*windows, surfaces=(("claude code", 98.0), ("chats", 1.0), ("cowork", 1.0))):
    return LimitsReport(tuple(windows), "ultra", NOW, "", tuple(surfaces))


def test_the_weeks_tip_is_its_percent_by_model_with_chats_and_cowork(monkeypatch):
    monkeypatch.setattr(main, "_model_slot", {})
    scan = Scanner(split={"acme/a": Counter({"opus-5-5": 3.0, "fable-5-2": 5.0}),
                          "acme/b": Counter({"fable-5-2": 1.0, "haiku-5-5": 1.0})})
    rep = _limits(SESSION, WEEK, EXTRA)
    tips = main.week_tips(scan, rep, True, now=NOW)
    assert list(tips) == ["week"]                                # the session has no split, the spend no figures
    lines = _plain(tips["week"])
    assert lines == ["week",
                     "est. % of weekly limit",
                     "█ fable-5-2  19.99%",                      # six tenths of Claude Code's 33.32
                     "▓ opus-5-5   10.00%",
                     "· haiku-5-5   3.33%",
                     "█ chats       0.34%",                      # 1% of the week's use each, as the project graph has them
                     "█ cowork      0.34%",
                     "  total      34.00%"]
    swatches = [line[0] for line in tips["week"][2:7]]
    assert swatches == [main.MODEL_SLOTS[0][::-1], main.MODEL_SLOTS[1][::-1], main.MODEL_OTHER[::-1],
                        main.SURFACE_BAR[::-1], main.SURFACE_BAR[::-1]]
    assert sum(_pct(line.split()[2]) for line in lines[2:7]) == pytest.approx(34.0, abs=0.011)
    # it is the split the bar is drawn from: the same parts, as shares of the fill
    drawn = main.week_parts(scan, rep, True, now=NOW)
    assert [round(share * 34.0, 2) for _, _, share in drawn] == [19.99, 10.0, 3.33, 0.68]
    assert all(len(line) <= main.TIP_W for line in lines) and "$" not in "".join(lines)


def test_a_models_week_has_its_versions_in_its_tip(monkeypatch):
    monkeypatch.setattr(main, "_model_slot", {})
    scan = Scanner(split={"acme/a": Counter({"fable-5-2": 6.0, "opus-5-5": 9.0}),
                          "acme/b": Counter({"fable-5-1": 3.0, "fable-5": 1.0, "fabled-1": 4.0})})
    rep = _limits(WEEK, FABLE_WEEK)
    tips = main.week_tips(scan, rep, True, now=NOW)
    assert list(tips) == ["week", "week · fable"]
    assert _plain(tips["week · fable"]) == ["week · fable",
                                            "est. % of its weekly limit",
                                            "█ fable-5-2  12.00%",
                                            "· fable-5-1   6.00%",       # opus and fabled-1 are not Fable
                                            "· fable-5     2.00%",
                                            "  total      20.00%"]
    drawn = main.scoped_week_parts(scan, rep, True, now=NOW)["week · fable"]
    assert [round(share * 20.0, 2) for _, _, share in drawn] == [12.0, 6.0, 2.0]


def test_a_bar_with_nothing_to_split_has_no_tip(monkeypatch):
    monkeypatch.setattr(main, "_model_slot", {})
    rep = _limits(SESSION, WEEK, FABLE_WEEK, EXTRA)
    assert list(main.week_tips(Scanner(), rep, True, now=NOW)) == ["week", "week · fable"]
    assert main.week_tips(Scanner(), rep, False, now=NOW) == {}                         # plan limits off
    assert main.week_tips(Scanner(), None, True, now=NOW) == {}                         # no reading yet
    assert main.week_tips(Scanner(), rep, True, now=RESET.timestamp() + 2 * 86400) == {}    # both have reset since
    assert list(main.week_tips(Scanner(), rep, True, now=RESET.timestamp() + 60)) == ["week · fable"]
    assert main.week_tips(Scanner(split={}), rep, True, now=NOW) == {}                  # nothing done in Claude Code
    opus_only = Scanner(split={"acme/a": Counter({"opus-5-5": 1.0})})
    assert list(main.week_tips(opus_only, rep, True, now=NOW)) == ["week"]              # no Fable to split
    zero = _limits(Window("weekly_all:", "week", 0.0, RESET, 7 * 86400))
    assert main.week_tips(Scanner(), zero, True, now=NOW) == {}                         # a week that still reads 0%


def _limit_rows(text):
    rows = {}
    for line, tips, covered in _row_tips(text):
        for label in ("session", "week · fable", "week", "extra"):
            if line.startswith(label + " "):
                rows.setdefault(label, (line, tips, covered))
                break
    return rows


def test_the_week_rows_carry_their_tips_and_the_session_and_spend_rows_none(monkeypatch):
    monkeypatch.setattr(main, "_model_slot", {})
    text = main.usage_text(Scanner(), 0, 48, _limits(SESSION, WEEK, FABLE_WEEK, EXTRA), True, now=NOW)
    rows = _limit_rows(text)
    assert set(rows) == {"session", "week", "week · fable", "extra"}
    for label in ("week", "week · fable"):
        line, [tip], covered = rows[label]
        assert covered and _plain(tip)[0] == label               # the label, the bar, the percent, the time left
    assert _plain(next(iter(rows["week"][1])))[-1] == "  total      34.00%"
    assert not rows["session"][1] and not rows["extra"][1]
    assert sum(1 for _, tips, _ in _row_tips(text) if tips) == 2 + 12        # and the days' own


def test_a_week_bar_drawn_whole_because_it_needs_attention_still_has_its_tip(monkeypatch):
    monkeypatch.setattr(main, "_model_slot", {})
    hot = Window("weekly_all:", "week", 92.0, RESET, 7 * 86400)
    text = main.usage_text(Scanner(), 0, 48, _limits(hot), True, now=NOW)
    start = text.plain.index("\nweek ") + 1
    end = text.plain.index("\n", start)
    on_row = {sp.style for sp in text.spans if isinstance(sp.style, str) and sp.start < end and sp.end > start}
    assert main.LIMIT_OVER in on_row and main.MODEL_SLOTS[0][0] not in on_row            # one red bar
    _, [tip], covered = _limit_rows(text)["week"]
    assert covered and _plain(tip)[-1] == "  total      92.00%" and _plain(tip)[2].startswith("█ fable-5-2 ")


def test_drawing_the_same_week_again_is_no_change(monkeypatch):
    monkeypatch.setattr(main, "_model_slot", {})
    rep = _limits(SESSION, WEEK, FABLE_WEEK, EXTRA)
    first, again = (main.usage_text(Scanner(), 0, 48, rep, True, now=NOW) for _ in range(2))
    assert main._looks(first) == main._looks(again)


# ---- the project graph -----------------------------------------------------------------------
BILLING = {"acme/app_billing": Counter({"opus-5-5": 200.0, "fable-5-2": 600.0}),
           "acme/app_shipper": Counter({"fable-5-2": 200.0})}


def _project_rows(text):
    return {line.split()[0]: (line, tips, covered) for line, tips, covered in _row_tips(text)[1:] if line}


def test_a_projects_row_says_its_percent_by_model(monkeypatch):
    monkeypatch.setattr(main, "_model_slot", {})
    text = main.projects_text(Scanner(split=BILLING), _limits(WEEK), True, 48, now=NOW)
    assert not _row_tips(text)[0][1]                             # the title says nothing more
    rows = _project_rows(text)
    assert list(rows) == ["app_billing", "app_shipper", "chats", "cowork"]
    line, [tip], covered = rows["app_billing"]
    assert covered and line.endswith(" 26.7%")                   # eight tenths of Claude Code's 33.32
    assert _plain(tip) == ["app_billing",
                           "est. % of weekly limit",
                           "█ fable-5-2  19.99%",
                           "▓ opus-5-5    6.66%",
                           "  total      26.66%"]
    assert [ln[0] for ln in tip[2:4]] == [main.MODEL_SLOTS[0][::-1], main.MODEL_SLOTS[1][::-1]]     # the bar's own
    [alone] = rows["app_shipper"][1]
    assert _plain(alone) == ["app_shipper", "est. % of weekly limit", "█ fable-5-2  6.66%"]
    assert not rows["chats"][1] and not rows["cowork"][1]        # a surface names no model


def test_without_a_week_a_projects_tip_is_in_percent_of_the_last_7_days(monkeypatch):
    monkeypatch.setattr(main, "_model_slot", {})
    text = main.projects_text(Scanner(split=BILLING), _limits(WEEK), False, 48, now=NOW)
    line, [tip], covered = _project_rows(text)["app_billing"]
    assert covered and line.endswith(" 80.0%")
    assert _plain(tip) == ["app_billing",
                           "est. % of use · last 7 days",
                           "█ fable-5-2  60.00%",
                           "▓ opus-5-5   20.00%",
                           "  total      80.00%"]


def test_the_row_of_the_small_projects_says_their_models_together(monkeypatch):
    monkeypatch.setattr(main, "_model_slot", {})
    many = {f"acme/p{i}": Counter({"fable-5-2": 90.0 - i, "opus-5-5": 10.0}) for i in range(9)}
    text = main.projects_text(Scanner(split=many), None, False, 48, now=NOW)
    [(line, [tip], covered)] = [r for r in _row_tips(text) if r[0].startswith("4 more projects")]
    lines = _plain(tip)
    assert covered and lines[0] == "4 more projects" and lines[1] == "est. % of use · last 7 days"
    worth = sum(sum(c.values()) for c in many.values())
    rest = sum((c for c in list(many.values())[5:]), Counter())
    assert [_pct(ln.split()[2]) for ln in lines[2:4]] == [round(100 * rest[m] / worth, 2) for m in ("fable-5-2", "opus-5-5")]
    assert _pct(lines[4].split()[1]) == pytest.approx(_pct(line.split()[-1]), abs=0.051)


def test_a_projects_tip_has_its_name_in_full_and_still_fits(monkeypatch):
    monkeypatch.setattr(main, "_model_slot", {})
    names = {"acme/app_billing_checkout": Counter({"fable-5-2": 3.0}),            # longer than its column
             "acme/a-repo-with-a-name-that-goes-on-well-past-any-tooltip": Counter({"fable-5-2": 1.0}),
             "acme/odd\x1b[31m\x07name": Counter({"fable-5-2": 1.0})}
    text = main.projects_text(Scanner(split=names), None, False, 48, now=NOW)
    tips = {line.split()[0]: _plain(next(iter(tips))) for line, tips, _ in _row_tips(text)[1:] if tips}
    cut, longer, odd = sorted(tips, key=lambda row: -len(tips[row][0].rstrip("\n")))[1], None, "odd[31mname"
    assert cut.startswith("app_billing_") and cut.endswith("…") and tips[cut][0] == "app_billing_checkout"
    [longer] = [row for row in tips if row.startswith("a-repo-with-")]
    long = tips[longer][0]
    assert len(long) == main.TIP_W and long.startswith("a-repo-with") and long.endswith("any-tooltip") and "…" in long
    assert tips[odd][0] == odd                                   # made safe to draw, as its row is
    assert all(len(line) <= main.TIP_W for lines in tips.values() for line in lines)


def test_a_project_named_in_wide_characters_has_a_tip_no_wider_than_the_tooltip(monkeypatch):
    """Twenty characters, forty cells: by its characters it would pass for fitting, and wrap."""
    monkeypatch.setattr(main, "_model_slot", {})
    name = "牧场灌溉排水系统修复审查记录归档备份迁移"
    names = {f"acme/{name}": Counter({"fable-5-2": 3.0}), "acme/果园-修剪-pr-87": Counter({"fable-5-2": 1.0})}
    text = main.projects_text(Scanner(split=names), None, False, 48, now=NOW)
    rows = [(line, _plain(tip)) for line, [tip], _ in _row_tips(text)[1:3]]
    assert [tip[0].rstrip() for _, tip in rows] == ["牧场灌溉排水系统修…记录归档备份迁移", "果园-修剪-pr-87"]
    assert cell_len(rows[0][1][0]) == main.TIP_W                 # 35 cells of name and one a wide character cannot take
    assert all(cell_len(line) <= main.TIP_W for _, tip in rows for line in tip)
    assert [line.split()[0] for line, _ in rows] == ["牧场灌溉排水系…", "果园-修剪-pr-87"]   # the rows over the tips
    assert [cell_len(line) for line, _ in rows] == [48, 48]


def test_drawing_the_same_projects_again_is_no_change(monkeypatch):
    monkeypatch.setattr(main, "_model_slot", {})
    first, again = (main.projects_text(Scanner(split=BILLING), _limits(WEEK), True, 48, now=NOW) for _ in range(2))
    assert main._looks(first) == main._looks(again)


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
        assert not isinstance(fleet, main.TipText) and not isinstance(app.query_one("#grange-chart"), main.TipText)
    _app(monkeypatch, (150, 60), steps)


def test_a_week_bar_answers_the_mouse_too(monkeypatch):
    monkeypatch.setattr(main.AgentFarm, "fetch_limits", lambda self: None)       # nothing is asked of Anthropic

    async def steps(app, pilot, body, rows, days):
        reset = datetime.now(timezone.utc) + timedelta(days=3)
        app.usage.project_split = lambda since: {"acme/a": Counter({"fable-5-2": 30.0, "opus-5-5": 10.0})}
        app.limits._report = LimitsReport((Window("session:", "session", 12.0, reset, 5 * 3600),
                                           Window("weekly_all:", "week", 34.0, reset, 7 * 86400)),
                                          "ultra", time.time(), "", (("claude code", 100.0),))
        app.settings.show_limits = True
        app.render_usage()
        await pilot.pause(0.3)
        lines = body.content.plain.splitlines()
        week = next(k for k, line in enumerate(lines) if line.startswith("week "))
        await _rest(pilot, body, 20, week)
        assert _shown(app) == ["week", "est. % of weekly limit",
                               "█ fable-5-2  25.50%", "▓ opus-5-5    8.50%", "  total      34.00%"]
        await _rest(pilot, body, 20, week - 1)                   # the session's bar has nothing to say
        assert _shown(app) is None
    _app(monkeypatch, (150, 60), steps)


def test_a_projects_row_answers_the_mouse_too(monkeypatch):
    async def steps(app, pilot, body, rows, days):
        app.usage.project_split = lambda since: BILLING
        app.action_toggle_projects()
        await pilot.pause(0.3)
        graph = app.query_one("#projects", main.TipText)
        lines = graph.content.plain.splitlines()
        assert lines[0] == "Projects · last 7 days · % of use" and lines[1].startswith("app_billing ")
        top = 1                                                  # the line over the graph is its first row
        await _rest(pilot, graph, 20, top + 1)
        assert _shown(app) == ["app_billing", "est. % of use · last 7 days",
                               "█ fable-5-2  60.00%", "▓ opus-5-5   20.00%", "  total      80.00%"]
        await _rest(pilot, graph, 20, top + 2)
        assert _shown(app) == ["app_shipper", "est. % of use · last 7 days", "█ fable-5-2  20.00%"]
        await _rest(pilot, graph, 20, top)                       # the graph's title
        assert _shown(app) is None
        app.usage.project_split = lambda since: {"acme/app_billing": Counter({"opus-5-5": 1.0})}
        await _rest(pilot, graph, 20, top + 1)
        assert _shown(app)[2] == "█ fable-5-2  60.00%"           # as last drawn
        app.render_usage()                                       # and the next drawing, under a mouse at rest
        await pilot.pause(0.3)
        assert _shown(app) == ["app_billing", "est. % of use · last 7 days", "▓ opus-5-5  100.00%"]
    _app(monkeypatch, (150, 60), steps)


def test_the_tooltip_of_a_project_named_in_wide_characters_has_a_line_for_each_of_its_lines(monkeypatch):
    """Nothing wraps: the tooltip is as tall as the tip has lines, within Textual's 40 columns."""
    async def steps(app, pilot, body, rows, days):
        split = {"acme/牧场灌溉排水系统修复审查记录归档备份迁移": Counter({"fable-5-2": 3.0, "模型甲-5-2": 1.0})}
        app.usage.project_split = lambda since: split
        app.action_toggle_projects()
        await pilot.pause(0.3)
        graph = app.query_one("#projects", main.TipText)
        await _rest(pilot, graph, 20, 2)                         # under the graph's top line and its title
        lines = _shown(app)
        assert lines[0].rstrip() == "牧场灌溉排水系统修…记录归档备份迁移" and len(lines) == 5
        assert lines[2:] == ["█ fable-5-2    75.00%", "· 模型甲-5-2   25.00%", "  total       100.00%"]
        assert len({cell_len(line) for line in lines[2:]}) == 1  # the figures in one column
        tip = app.screen.get_child_by_type(Tooltip)
        assert tip.size.height == len(lines) and tip.outer_size.width <= 40
    _app(monkeypatch, (150, 60), steps)


async def _step(pilot, widget, x, y):
    """One move of the mouse and no more: what a terminal sends when it crosses into one cell."""
    await pilot.hover(widget, offset=(x, y))
    await pilot.pause(main.AgentFarm.TOOLTIP_DELAY + 0.4)


def test_going_from_row_to_row_one_cell_at_a_time_brings_each_rows_tip(monkeypatch):
    """Textual puts a tooltip on the row under the mouse's, and takes it away at a move without
    looking for the next: a mouse that came down one row would be on the tip itself, and one
    that went up one would have no tip until it moved again."""
    def title(day):
        return f"{datetime.strptime(day.date, '%Y-%m-%d'):%a %b %d}"

    async def steps(app, pilot, body, rows, days):
        told, post = [], app.post_message                        # the moves the panel adds of its own

        def counted(message):
            if isinstance(message, main.events.MouseMove) and not message._forwarded:    # not one on its way up
                told.append(message)
            return post(message)
        app.post_message = counted
        tip = app.screen.get_child_by_type(Tooltip)
        await _rest(pilot, body, 20, rows[2])
        assert _shown(app)[0] == title(days[2])
        assert tip.region.y == body.region.y + rows[3]           # the tip covers the next day's row
        told.clear()
        await _step(pilot, body, 20, rows[3])                    # down, onto the tip
        assert _shown(app)[0] == title(days[3])
        await _step(pilot, body, 20, rows[4])
        assert _shown(app)[0] == title(days[4])
        await _step(pilot, body, 20, rows[3])                    # up
        assert _shown(app)[0] == title(days[3])
        await _step(pilot, body, 21, rows[3])                    # along the row
        assert _shown(app)[0] == title(days[3])
        assert len(told) == 4                                    # one for each, and none in answer to its own
        await _step(pilot, body, 21, rows[1])                    # a day with no use: nothing to say
        assert _shown(app) is None and len(told) == 4
        await _step(pilot, body, 21, rows[0])
        assert _shown(app)[0] == title(days[0]) and len(told) == 5
        days[0].out_by_model["opus-5-5"] += 1                    # drawn again under a mouse at rest
        days[0].out_tokens += 1
        app.usage._publish()
        app.render_usage()
        await pilot.pause(0.4)
        assert _shown(app)[-1] == "  total      1,322" and len(told) == 5
        x, y = body.region.x + 22, body.region.y + rows[0]       # a drag, selecting text, is left alone
        app.mouse_position = Offset(x, y)
        app.screen._forward_event(main.events.MouseMove(None, x, y, 1, 0, 1, False, False, False, screen_x=x, screen_y=y))
        await pilot.pause(0.2)
        assert len(told) == 5
    _app(monkeypatch, (150, 60), steps)
