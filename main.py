"""
agent-farm — a Textual TUI that watches Claude Code and Codex sessions on this computer.

Head agents are the tree rows and their subagents / teammates nest beneath them, with the
shells each agent is running beneath it. The left column holds the tree, the detail pane for
the selected row, and the expiring pane (the sessions Claude Code deletes next); the usage
column (tokens per day across every transcript, and agents at work) runs down the right.
Keys: ↑/↓ move · enter/space fold · o bring the session forward (its terminal or desktop app) ·
tab to the expiring pane and k to keep a session · d detail · u usage · m metric ·
s settings · r refresh · q quit
Instances are ordered by the Ordering chosen in Settings (see ordering.py); `--order NAME` overrides for one run.
"""
from __future__ import annotations

import sys

if __name__ == "__main__" and sys.argv[1:2] == ["--codex-hook"]:
    # The packaged app's Codex hook: `agent-farm-core --codex-hook EVENTS_FILE`. Codex runs it on
    # every event and waits for it, so it is done before any of the imports below.
    from codex_status_hook import main as codex_hook
    sys.exit(codex_hook(*sys.argv[2:3]))

import asyncio
import logging
import os
import re
import shlex
import signal
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from itertools import groupby
from weakref import WeakKeyDictionary

from rich.cells import cell_len, split_graphemes
from rich.style import Style
from rich.text import Text
from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.errors import NoWidget
from textual.message import Message
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import (Button, Footer, Input, Label, RadioButton, RadioSet, Static, Switch,
                             Tooltip, Tree)
from textual.widgets.tree import TreeNode

from collector import (Agent, Collector, ErrorCounter, Instance, Shell, clean_text,
                       fmt_age, fmt_tokens, setup_logging)
import address
import desktop
import grange
import grange_key
from desktop import Heart
from apppaths import app_version, codex_events_file
from expiring import DAY, DEFAULT_PERIOD_DAYS, Expiring, ExpiryScanner
from expiring import WINDOW_DAYS as EXPIRY_DAYS
from limits import EXTRA_LABEL, OVER_PCT, WARN_PCT, WEEK_S, LimitsReport, PlanLimits, Window
from ordering import DEFAULT_ORDERING, ORDERINGS, Ordering, get_ordering
from projects import project_label
from settings import GRANGE_ENV, Settings, grange_named, grange_place
from usage import WINDOW_DAYS, DayUsage, UsageScanner, fmt_count

log = logging.getLogger("agent_farm.app")
VERSION = app_version()       # from the Mac app's environment, or the VERSION file in a checkout
errors = ErrorCounter()

REFRESH_S = 1.0
USAGE_SCAN_S = 10.0
LIMITS_POLL_S = 300.0   # plan limits: at most one fetch per this many seconds, and only after work
_monotonic = time.monotonic   # the plan-limit gate's clock; tests replace this, not time.monotonic
LIMITS_REDRAW_S = 60.0  # while idle nothing else redraws the panel; keep its age and "paused" current
SHORT_ROWS = 22        # below this many rows the detail pane hides itself
DETAIL_MIN_ROWS = 8    # the detail pane gives up rows to line up with the usage graph, down to this
ERROR_WINDOW_S = 600   # the fleet line's red badge counts warnings this recent
USAGE_MIN_W = 32        # the usage column at its narrowest: its text stops shrinking at 30
LEFT_MIN_W = 40         # a dragged divider leaves the session list at least this wide
# Terminal title (title_for, WINDOW_TITLE): the Mac app shows it in its title bar, iTerm2 in
# its tab. It is the only place the name and version appear; there is no header bar inside
# the window. After the version, one chicken per live session that is not idle (busy or waiting).
CHICKEN = "🐓"
GUIDE_DEPTH = 3        # tree guide indent per level; must match tree.guide_depth
USAGE_DAYS = WINDOW_DAYS   # the scanner never reads files older than this
USAGE_METRICS = [       # (attribute on DayUsage, label, column header); the first is the default
    ("weight", "est. % of weekly limit", "%"),
    ("out_tokens", "output tokens", "out"),
    ("in_tokens", "input tokens incl. cache", "in"),
    ("messages", "API messages", "msgs"),
]
BAR_EIGHTHS = " ▏▎▍▌▋▊▉█"
# One hue for one measure: the app's "busy" green, dimmed; today is the full step.
BAR_HUE, BAR_HUE_TODAY = "dim #00d75f", "#00d75f"
# Model split: validated dark-surface categorical slots (dataviz skill palette.md), fixed
# order, one glyph texture per slot so the stacked bar reads without color.
MODEL_SLOTS = (("#3987e5", "█"), ("#d95926", "▓"), ("#199e70", "▒"), ("#c98500", "░"))
MODEL_OTHER = ("#888888", "·")
MODEL_SPLIT_TOP = 3                       # the output-by-model bar names this many, the rest are Other
_model_slot: dict[str, int] = {}          # model -> slot index, assigned on first sight


def model_slot(model: str) -> tuple[str, str]:
    if model not in _model_slot:
        taken = set(_model_slot.values())
        _model_slot[model] = next(i for i in range(len(taken) + 1) if i not in taken)
    idx = _model_slot[model]
    return MODEL_SLOTS[idx] if idx < len(MODEL_SLOTS) else MODEL_OTHER


def model_hues(split: list[tuple[str, int]]) -> dict[str, str]:
    """The hue of each model the output-by-model bar names, biggest first. Asked in the bar's
    own order, so this assigns the same slots drawing the bar would. A model gone from the
    split is drawn nowhere, so its slot goes to the next new one: a new release gets a color
    of its own however many models came and went while the app was running."""
    for gone in set(_model_slot) - {m for m, _ in split}:
        del _model_slot[gone]
    return {m: model_slot(m)[0] for m, _ in split[:MODEL_SPLIT_TOP]}


def model_split_text(split: list[tuple[str, int]], width: int) -> Text:
    """A full-width stacked bar of output tokens by model, top three plus Other, with a
    legend line of swatch, name and share."""
    t = Text()
    total = sum(n for _, n in split) or 1
    model_hues(split)
    top = split[:MODEL_SPLIT_TOP]
    other = sum(n for _, n in split[MODEL_SPLIT_TOP:])
    parts = [(m, n, model_slot(m)) for m, n in top]
    if other:
        parts.append(("other", other, MODEL_OTHER))
    # integer cell widths that sum exactly to `width`
    cells = [int(width * n / total) for _, n, _ in parts]
    for k in range(width - sum(cells)):
        cells[k % len(cells)] += 1
    for (m, n, (hue, glyph)), w in zip(parts, cells):
        t.append(glyph * w, style=hue)
    t.append("\n")
    line_len = 0
    for m, n, (hue, glyph) in parts:
        pct = 100 * n / total
        item = f" {m} {'<1' if 0 < pct < 0.5 else f'{pct:.0f}'}%"
        if line_len and line_len + 1 + len(item) + 2 > width:       # wrap the legend
            t.append("\n")
            line_len = 0
        elif line_len:
            t.append("  ")
            line_len += 2
        t.append(glyph, style=hue)
        t.append(item)
        line_len += 1 + len(item)
    t.append("\n")
    return t

# The project graph: how the week's percent was spent, one row per repo, largest first. Bars
# are drawn on the scale of the week's percent, so together they fill the width.
PROJECT_ROWS = 5                          # named rows; the rest fold into one
PROJECT_LABEL_W = 16
SURFACE_BAR = (MODEL_OTHER[0], "█")       # chats and cowork: no model is known for them
CLAUDE_CODE_SURFACE = "claude code"


def _stacked(parts: list[tuple[str, str, float]], width: int) -> list[tuple[str, str]]:
    """Stacked (hue, glyph, cells) on one row as (character, hue) per cell: whole cells of each
    part's texture, then what is left over as a partial block. Anything above zero shows at
    least the thinnest one."""
    out: list[tuple[str, str]] = []
    end, hue = 0.0, ""
    for hue, glyph, cells in parts:
        end += cells
        out += [(glyph, hue)] * (min(width, int(end)) - len(out))
    eighth = int(round((end - len(out)) * 8))
    if end > 0 and len(out) < width and (eighth or not out):
        out.append((BAR_EIGHTHS[max(1, eighth)], hue))
    return out


def _stack_cells(parts: list[tuple[str, str, float]], width: int) -> Text:
    t = Text()
    for hue, run in groupby(_stacked(parts, width), key=lambda c: c[1]):
        t.append("".join(ch for ch, _ in run), style=hue)
    t.append(" " * (width - t.cell_len))
    return t


def _project_value(pct: float) -> str:
    return "<0.1%" if 0 < pct < 0.05 else f"{pct:.1f}%"


def _current_week(rep: LimitsReport | None, enabled: bool, now: float) -> Window | None:
    """The whole-week window, unless it has reset since the reading (its percent is then old)."""
    week = next((w for w in rep.windows if w.label == "week"), None) if rep and enabled else None
    return week if week and week.resets_at and week.resets_at.timestamp() > now else None


def _week_split(scanner: UsageScanner, rep: LimitsReport | None, enabled: bool, now: float):
    """What the week's percent is made of, as the project graph and the limit-use measure see it:
    (the current week or None, its percent, the other surfaces' (name, percent), Claude Code's
    part of the percent, each project's weight per model since the week began, their sum).
    Without a current week it is the last 7 days, with 100 for the percent. So it is while the
    week reads 0%: the server gives whole percents, so early in a week that is use under 1%,
    and scaling by it would show every day and project at nothing."""
    week = _current_week(rep, enabled, now)
    if week and week.used_pct <= 0:
        week = None
    total = week.used_pct if week else 100.0
    split = scanner.project_split((week.resets_at.timestamp() if week else now) - WEEK_S)
    surfaces = [(n, p) for n, p in rep.surfaces if n != CLAUDE_CODE_SURFACE] if week else []
    code_pct = total * max(0.0, 100.0 - sum(p for _, p in surfaces)) / 100.0
    return week, total, surfaces, code_pct, split, sum(sum(c.values()) for c in split.values())


def _model_look(models: list[tuple[str, int]]):
    """(hue, glyph) of a model as the output-by-model bar draws it, and a sort key for its order
    there. A model the bar folds into Other is drawn as Other, and gets no slot of its own."""
    named = model_hues(models)
    order = {m: i for i, (m, _) in enumerate(models)}
    return (lambda m: model_slot(m) if m in named else MODEL_OTHER), (lambda m: order.get(m, len(order)))


# What a week bar's fill is made of: (name, (hue, glyph), share of the fill) for each part. The
# bar is drawn from the looks and the shares, and its tip gives the names and the figures.
Made = list[tuple[str, tuple[str, str], float]]


def _week_made_of(scanner: UsageScanner, rep: LimitsReport | None, enabled: bool, now: float) -> tuple[Made, Made]:
    """The week bar's fill: Claude Code's part by model, split the way the project graph splits
    it and in the output-by-model bar's order, and then chats and Cowork, which have no model
    and are gray. Both empty without a current week or any Claude Code use in it."""
    week, total, surfaces, code_pct, split, worth = _week_split(scanner, rep, enabled, now)
    if not week or not worth or total <= 0:
        return [], []
    by_model: Counter = sum(split.values(), Counter())
    look, order = _model_look([(m, n) for m, n in scanner.model_split(USAGE_DAYS) if n > 0])
    return ([(m, look(m), code_pct / total * n / worth) for m, n in sorted(by_model.items(), key=lambda kv: order(kv[0]))],
            [(name, SURFACE_BAR, p / 100.0) for name, p in surfaces if p > 0])


def week_parts(scanner: UsageScanner, rep: LimitsReport | None, enabled: bool,
               now: float | None = None) -> list[tuple[str, str, float]]:
    """The week bar's fill by model, as (hue, glyph, share of the fill): Claude Code's part split
    the way the project graph splits it, then chats and Cowork in gray, which have no model.
    Empty without a current week or any use in it."""
    models, surfaces = _week_made_of(scanner, rep, enabled, time.time() if now is None else now)
    other = sum(share for _, _, share in surfaces)
    return [(*look, share) for _, look, share in models] + ([(*SURFACE_BAR, other)] if other else [])


def _of_family(model: str, name: str) -> bool:
    """Whether a transcript's model ("fable-5-2") is a version of the model a week names ("fable")."""
    return model == name or model.startswith(f"{name}-")


def _scoped_made_of(scanner: UsageScanner, rep: LimitsReport | None, enabled: bool, now: float) -> dict[str, Made]:
    """Each model's week ("week · fable") split between that model's versions, by bar label: by
    what Claude Code's messages on each version were worth since that week began, in the
    output-by-model bar's hues and order, as the week bar is split. Chats name no model, so
    the versions share the whole fill. A week that has reset since the reading, or has no
    Claude Code use of its model, gets no entry."""
    out: dict[str, Made] = {}
    if not rep or not enabled:
        return out
    look = order = None
    for w in rep.windows:
        name = w.label.removeprefix("week · ")
        if name == w.label or w.resets_at is None or w.resets_at.timestamp() <= now:
            continue
        by_model: Counter = Counter()
        for weights in scanner.project_split(w.resets_at.timestamp() - (w.span_s or WEEK_S)).values():
            by_model.update({m: n for m, n in weights.items() if n > 0 and _of_family(m, name)})
        worth = sum(by_model.values())
        if worth <= 0:
            continue
        if look is None:
            look, order = _model_look([(m, n) for m, n in scanner.model_split(USAGE_DAYS) if n > 0])
        out[w.label] = [(m, look(m), n / worth) for m, n in sorted(by_model.items(), key=lambda kv: order(kv[0]))]
    return out


def scoped_week_parts(scanner: UsageScanner, rep: LimitsReport | None, enabled: bool,
                      now: float | None = None) -> dict[str, list[tuple[str, str, float]]]:
    """Each model's week split between that model's versions, as (hue, glyph, share of the fill)
    by bar label. A week with nothing to split gets no entry and keeps the one hue _calm_hue
    gives it."""
    made = _scoped_made_of(scanner, rep, enabled, time.time() if now is None else now)
    return {label: [(*look, share) for _, look, share in parts] for label, parts in made.items()}


def projects_text(scanner: UsageScanner, rep: LimitsReport | None, enabled: bool, width: int,
                  now: float | None = None) -> Text:
    """How the week's percent was spent: Claude Code's part split across projects by what their
    messages were worth, and each other surface on its own row, since those have no folder.
    The rows add up to the week's percent. Without a current reading of the week (plan limits
    off, or just reset) it shows each project's percent of the last 7 days' use instead."""
    now = time.time() if now is None else now
    t = Text()
    week, total, surfaces, code_pct, split, worth = _week_split(scanner, rep, enabled, now)
    head = f"Projects · week {int(total)}% · estimated" if week else "Projects · last 7 days · % of use"
    t.append(head + "\n", style="bold")
    if not scanner.scanned_once:
        t.append("scanning transcripts…\n", style="dim")
        return t
    if total <= 0 or (not worth and not surfaces):
        t.append("nothing used yet\n", style="dim")
        return t
    projects = sorted(split.items(), key=lambda kv: -sum(kv[1].values()))
    shown = projects if len(projects) <= PROJECT_ROWS + 1 else projects[:PROJECT_ROWS]
    # (label, model weights or None for a surface, percent)
    rows = [(project_label(k), c, code_pct * sum(c.values()) / worth) for k, c in shown]
    if len(shown) < len(projects):
        rest = sum((c for _, c in projects[len(shown):]), Counter())
        rows.append((f"{len(projects) - len(shown)} more projects", rest, code_pct * sum(rest.values()) / worth))
    rows += [(n, None, total * p / 100.0) for n, p in surfaces]
    labels = [" ".join(clean_text(r[0]).split()) for r in rows]
    label_w = min(PROJECT_LABEL_W, max(cell_len(s) for s in labels))
    bar_w = max(6, width - label_w - 1 - 1 - 6)            # the value: "100.0%" at most
    # the models keep their order and look from the output-by-model bar, which names only a few
    look, order = _model_look([(m, n) for m, n in scanner.model_split(USAGE_DAYS) if n > 0])
    for label, (_, parts, pct) in zip(labels, rows):
        row = len(t)
        t.append(_fit(label, label_w) + " ", style="dim")
        cells = pct * bar_w / total
        if parts is None:
            bars = [(*SURFACE_BAR, cells)]
        else:
            size = sum(parts.values()) or 1.0
            bars = [(*look(m), cells * n / size) for m, n in sorted(parts.items(), key=lambda kv: order(kv[0]))]
        t.append_text(_stack_cells(bars, bar_w))
        t.append(f" {_project_value(pct):>6}")
        # a project's row says its models under the mouse; chats and Cowork have none to name
        tip = project_tip(label, WEEK_TIP if week else LAST_7_DAYS_TIP, parts, pct, look) if parts else None
        if tip:
            t.stylize(Style(meta={"tip": tip}), row, len(t))
        t.append("\n")
    return t


# Row colors. A row's icon says its state, and its name whether it is yours to talk to:
# yellow for a session waiting for you, white for an idle one you can give input to,
# otherwise the state's own color: green at work, blue at rest, gray stopped, dark gray
# archived, red unreadable. The summary is colored only when it needs you (yellow) or is over.
GREEN, BLUE, YELLOW, WHITE = "#00d75f", "#5f87ff", "#ffd75f", "#eeeeee"
GRAY, DARK_GRAY, RED = "#8a8a8a", "#626262", "#ff5f5f"


@dataclass(frozen=True)
class Look:
    icon: str                         # the triangle or circle, the fleet line's square, the tally mark
    name: str                         # the name, in bold
    summary: str = ""                 # the activity text, in italics; "" keeps the default ink


SESSION_LOOK = {
    "waiting": Look(YELLOW, YELLOW, YELLOW),    # needs you: permission prompt, question, plan approval
    "busy": Look(GREEN, GREEN),                 # working on your input
    "idle": Look(BLUE, WHITE),                  # finished, ready for your next instruction
    "shell": Look(BLUE, WHITE),                 # idle while a command it started runs
    "dead": Look(GRAY, GRAY, GRAY),             # inactive: a registry entry left behind
    "unknown": Look(GRAY, GRAY, GRAY),          # inactive: a claude process with no registry entry
    "error": Look(RED, RED, RED),               # agent-farm could not read it (see the log)
}
AGENT_LOOK = {
    "running": Look(GREEN, GREEN),
    "starting": Look(GREEN, GREEN),             # spawned, no transcript yet
    "shell": Look(BLUE, BLUE),                  # finished its turn, waiting on a command it started
    "dormant": Look(BLUE, BLUE),                # finished, resident, can be messaged again
    "stale": Look(GRAY, GRAY, GRAY),            # stopped mid-task and silent: likely killed
    "archived": Look(DARK_GRAY, DARK_GRAY, DARK_GRAY),   # from an earlier run: a log only
}
SHELL_RUNNING, SHELL_STALE = Look(GREEN, GREEN), Look(GRAY, GRAY, GRAY)
STATUS_WORD = {"shell": "idle"}               # the detail pane's word for a state, where it differs
# The plan-limit bars warn on a scale of their own, not in the row colors.
LIMIT_WARN, LIMIT_OVER = "bold #ff9500", RED


def look_of(obj) -> Look | None:
    """How a row is drawn: by its kind (session, subagent, shell, archive) and state."""
    if isinstance(obj, Instance):
        if obj.status_detail.startswith("collector error"):
            return SESSION_LOOK["error"]
        return SESSION_LOOK.get(obj.status, SESSION_LOOK["unknown"])
    if isinstance(obj, Agent):
        return AGENT_LOOK.get(obj.status, AGENT_LOOK["dormant"])
    if isinstance(obj, Shell):
        return SHELL_STALE if obj.stale else SHELL_RUNNING
    if isinstance(obj, ArchiveGroup):
        return AGENT_LOOK["archived"]
    return None


def _styled(base: str, hue: str) -> str:
    return f"{base} {hue}" if hue else base


TOGGLE_META = Style.from_meta({"toggle": True})     # lets a mouse click on the glyph fold the row


def is_shell_key(key) -> bool:
    return isinstance(key, str) and key.rsplit("/", 1)[-1].startswith("s:")


def _looks(text: Text) -> tuple:
    """All that says how a text is drawn. (Text's own == leaves out its base style.)"""
    return text.plain, tuple(text.spans), text.style, text.justify, text.overflow, text.no_wrap


class StillText(Static):
    """A text that is drawn again only when it says something else. Every one here is made afresh
    each second or so, mostly with the same words, and to Textual any update is a change: it
    styles every row of the widget again, lays out the screen and sends all of it."""
    def update(self, content="", *, layout: bool = True) -> None:
        was = self.content
        if isinstance(content, Text) and isinstance(was, Text) and _looks(content) == _looks(was):
            return
        super().update(content, layout=layout)


# A tip is what a row of a graph says while the mouse rests on it: the figures its bar is drawn
# from. The text marks the row's cells with it (in a style's meta, as a click target is marked),
# and TipText shows the one under the mouse. It is lines of (words, style): plain enough for a
# style to carry, and the same from one drawing to the next, so StillText sees no change in it.
Tip = tuple[tuple[tuple[str, str], ...], ...]
TIP_W = 36              # a tooltip's room for words: Textual's is at most 40 wide, padded 2 a side


def tip_text(tip: Tip) -> Text:
    t = Text()
    for k, line in enumerate(tip):
        t.append("\n" if k else "")
        for words, style in line:
            t.append(words, style=style)
    return t


class TipText(StillText):
    """A text whose rows say more under the mouse: the tip on the row the mouse is on is this
    widget's tooltip, which Textual shows once the mouse has been still for half a second.

    Textual's tooltips are made for one per widget, and three things a list of rows needs are
    seen to here. The mouse can stay where it is while the text changes or scrolls under it, so
    this looks again after every layout: a tip left up is still the tip of the row it points
    at. A move takes a shown tooltip away without a wait for the next being started, so a mouse
    that goes one cell to another row (a terminal sends one move for that) would get no tip
    until it moved again: `_nudge` has Textual take the mouse as newly come. And a tooltip sits
    on the row under the mouse's, so a mouse that comes down a row is on the tip itself: the
    tip goes at once, as at any other move, and the row it covered is nudged for."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._tip: Tip | None = None
        self._nudged: tuple[int, int] | None = None       # where the mouse was when last nudged for

    def on_mount(self) -> None:
        self.screen.screen_layout_refresh_signal.subscribe(self, self._look_again)

    def on_mouse_move(self, event: events.MouseMove) -> None:
        self._offer(event.style)
        if self._tip and not event.button:                # not in the middle of a drag
            self._nudge()

    def on_leave(self, event: events.Leave) -> None:
        self._nudged = None
        over = self.app.mouse_over
        if isinstance(over, Tooltip) and over.display:    # onto the tip: _look_again sees what is under it
            over.display = False

    def _look_again(self, _screen=None) -> None:
        over = self.app.mouse_over
        if over is self:
            self._offer(self.screen.get_style_at(*self.app.mouse_position))
        elif isinstance(over, Tooltip) and not over.display and self._under_mouse():
            self._nudge()                                 # the tip the mouse was on has gone from over this

    def _under_mouse(self) -> bool:
        try:
            return self.screen.get_widget_at(*self.app.mouse_position)[0] is self
        except NoWidget:
            return False

    def _nudge(self) -> None:
        """Tell Textual the mouse has moved to where it is, once for each place: the move comes
        back here like any other, and must not be answered with another."""
        x, y = at = tuple(self.app.mouse_position)
        if at != self._nudged:
            self._nudged = at
            self.app.post_message(events.MouseMove(None, x, y, 0, 0, 0, False, False, False, screen_x=x, screen_y=y))

    def _offer(self, style: Style) -> None:
        tip = style.meta.get("tip")
        if tip != self._tip:
            self._tip = tip
            self.tooltip = tip_text(tip) if tip else None


class AgentTree(Tree):
    """One icon per row, in the row's state color. Agents get triangles, filled ▶ / ▼ when
    the row has children to fold and hollow ▷ when it has none; a shell, which never has
    children, gets a half-filled circle.
    Only the triangle folds a row under the mouse: a click on the name selects it and leaves
    it as it was. From the keyboard, enter and space fold."""
    ICON_NODE = "▶ "
    ICON_NODE_EXPANDED = "▼ "
    ICON_LEAF = "▷ "
    ICON_SHELL = "◐ "
    BINDINGS = [Binding("enter", "toggle_node", "Toggle", show=False)]

    def __init__(self, *args, look_lookup=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.look_lookup = look_lookup or (lambda key: None)
        self.auto_expand = False           # selecting (a click on the name) never folds
        self._shown: WeakKeyDictionary[TreeNode, tuple] = WeakKeyDictionary()     # row -> how it was last drawn

    def show_row(self, node: TreeNode, label: Text, folds: bool) -> None:
        """Give a row its label and whether it folds, and draw it again only if it looks any
        different for that: nearly all rows are as they were a second ago. Its icon counts too,
        whose color is the state's (render_label) and not in the label."""
        looks = (_looks(label), self.look_lookup(node.data), folds)
        if self._shown.get(node) != looks:
            self._shown[node] = looks
            node.allow_expand = folds
            node.set_label(label)

    def render_label(self, node: TreeNode, base_style: Style, style: Style) -> Text:
        label = node._label.copy()
        # The highlight's background and weight, never its text color: the selected row
        # keeps the colors that say its state.
        label.stylize(style.without_color + Style(bgcolor=style.bgcolor))
        if is_shell_key(node.data):
            icon, icon_style = self.ICON_SHELL, base_style
        elif node.allow_expand:
            icon = self.ICON_NODE_EXPANDED if node.is_expanded else self.ICON_NODE
            icon_style = base_style + TOGGLE_META
        else:
            icon = self.ICON_LEAF
            icon_style = base_style
        look = self.look_lookup(node.data) if node.data is not None else None
        if look:
            icon_style = icon_style + Style.parse(look.icon)
        return Text.assemble((icon, icon_style), label)


STRIP_MAX = 16                       # cap on the agent strip column (16 asterisks = 80 agents)
STRIP_ORDER = ("running", "starting", "shell", "dormant", "stale")
STRIP_AT_WORK, STRIP_AT_REST = "▸", "▹"
STRIP_FIVE = "✱"                      # one asterisk tallies five agents of that state


def agent_glyphs(agents: list[Agent]) -> list[tuple[str, str]]:
    """One small triangle per current-run subagent, one asterisk per five, in its icon color
    and ordered running → starting → shell → dormant → stale. Filled means at work and
    hollow means not, so it reads without color too."""
    counts = {st: 0 for st in STRIP_ORDER}
    for a in agents:
        if not a.archived and a.status in counts:
            counts[a.status] += 1
    glyphs: list[tuple[str, str]] = []
    for st in STRIP_ORDER:
        n = counts[st]
        style = AGENT_LOOK[st].icon
        mark = STRIP_AT_WORK if st in ("running", "starting") else STRIP_AT_REST
        glyphs += [(STRIP_FIVE, style)] * (n // 5)
        glyphs += [(mark, style)] * (n % 5)
    if len(glyphs) > STRIP_MAX:
        glyphs = glyphs[:STRIP_MAX - 1] + [("+", "dim")]
    return glyphs


APP_MARK = ("⧉", "cyan")              # the session runs inside a desktop app


def row_glyphs(i: Instance) -> list[tuple[str, str]]:
    """What a head row shows in the strip column: the desktop-app marker, then its agents.
    Keeping the marker in that column lines it up with the tallies on every row instead of
    trailing the name."""
    return ([APP_MARK] if i.is_app or i.is_codex_app else []) + agent_glyphs(i.agents)


def strip_column_width(instances: list[Instance]) -> int:
    """The strip column is exactly as wide as the widest strip on screen right now."""
    return max((len(row_glyphs(i)) for i in instances), default=0)


def agent_strip(glyphs: list[tuple[str, str]], width: int) -> Text:
    t = Text()
    for g, st in glyphs:
        t.append(g, style=st)
    t.pad_right(width - len(glyphs))
    return t


HEAD_GLYPH = "■"                      # one square per head session in the fleet line
HEAD_ORDER = ("waiting", "busy", "idle", "dead", "unknown")


# The session host's heart, first on the fleet line, for a host followed over a connection
# (the Mac's iTerm2): it beats (a bright flash) each time the host says something, which for
# iTerm2 is when it announces a change and once a minute besides. Colored by the rows' rule:
# green working, gray stopped, red a problem.
HEART, HEART_HOLLOW = "♥", "♡"
HEART_CALM, HEART_BEAT = "#00873c", "bold #5fff87"     # between beats a darker green, a beat brighter
HEART_BEAT_S = 1.5                       # how long a beat shows; the line redraws every second


def heart_look(heart: Heart) -> tuple[str, str]:
    """(glyph, style) for the connection's state and the seconds since it last beat."""
    if heart.state == "connected":
        return HEART, HEART_BEAT if heart.beat_age < HEART_BEAT_S else HEART_CALM
    return HEART_HOLLOW, RED if heart.state == "refused" else GRAY


def _fleet_group(i: Instance) -> str:
    return "idle" if i.status == "shell" else i.status      # drawn as idle, its shells beneath it


def fleet_line(instances: list[Instance], show_text: bool,
               error_count: int, focus_note: str = "", heart: tuple[str, str] | None = None) -> Text:
    """The one-line summary above the tree: a square per head session grouped and colored
    by state (waiting → busy → idle → inactive), the fleet-wide subagent tally in the same
    triangles-and-asterisks system as the rows, then red notes only when the o key cannot
    bring sessions forward here (focus_note, from the session host) or warnings were logged
    recently.
    With the status-text setting on, the counts are also spelled out."""
    live = [i for i in instances if i.alive]
    t = Text()
    if heart:
        t.append(heart[0], style=heart[1])
        t.append(" ")
    for st in HEAD_ORDER:
        n = sum(1 for i in instances if (_fleet_group(i) == st and (i.alive or st in ("dead", "unknown"))))
        if n:
            t.append(HEAD_GLYPH * n, style=SESSION_LOOK[st].icon)
    if not instances:
        t.append("no agent sessions", style="dim")
    all_agents = [a for i in live for a in i.agents]
    glyphs = agent_glyphs(all_agents)
    if glyphs:
        t.append("  ")
        for g, st in glyphs:
            t.append(g, style=st)
    if show_text:
        busy = sum(1 for i in live if i.status == "busy")
        waiting = sum(1 for i in live if i.status == "waiting")
        shell = sum(1 for i in live if i.status == "shell")
        running = sum(1 for a in all_agents if a.status == "running")
        t.append("  ")
        t.append(f"{len(live)} sessions · {busy} busy · {waiting} waiting · "
                 + (f"{shell} waiting on a shell · " if shell else "") + f"{running} agents running")
    if focus_note:
        t.append("  ")
        t.append(focus_note, style=RED)
    if error_count:                      # recent problems only; the tooltip has the total
        t.append("  ")
        t.append(f"⚠ {error_count} (see the log)", style=RED)
    return t


def fleet_tooltip(instances: list[Instance], ordering: Ordering, error_count: int, focus_words: str = "",
                  heart_words: str = "", grange_words: str = "", log_folder_hint: str = "") -> str:
    """Everything the fleet line encodes, plus the active ordering, as words (on hover)."""
    live = [i for i in instances if i.alive]
    counts = {st: sum(1 for i in live if i.status == st) for st in ("waiting", "busy", "shell", "idle")}
    inactive = len(instances) - len(live) + sum(1 for i in live if i.status == "unknown")
    agents = [a for i in live for a in i.agents if not a.archived]
    ag = {st: sum(1 for a in agents if a.status == st) for st in STRIP_ORDER}
    archived = sum(1 for i in instances for a in i.agents if a.archived)
    shells = [s for i in live for s in i.shells]
    lines = [
        f"{len(instances)} agent session{'s' if len(instances) != 1 else ''}: "
        f"{counts['waiting']} waiting for you, {counts['busy']} busy, {counts['idle'] + counts['shell']} idle"
        + (f" ({counts['shell']} waiting on a shell)" if counts["shell"] else "") + f", {inactive} inactive",
        "  one ■ per session, colored yellow / green / blue / gray in that order",
        f"{len(agents)} current-run subagent{'s' if len(agents) != 1 else ''}: "
        f"{ag['running']} running, {ag['starting']} starting, {ag['shell']} waiting on a shell, "
        f"{ag['dormant']} dormant, {ag['stale']} stale"
        + (f"  (+{archived} archived, not shown)" if archived else ""),
        "  ▸ at work  ▹ at rest (blue) or stopped (gray) · ✱ = five of a kind",
    ]
    if shells:
        stale = sum(1 for s in shells if s.stale)
        lines.append(f"{len(shells)} shell{'s' if len(shells) != 1 else ''} running"
                     + (f" ({stale} whose agent has stopped)" if stale else ""))
    lines.append(f"ordering: {ordering.name} — {ordering.description}")
    if heart_words:
        lines.append(heart_words)
    if grange_words:
        lines.append(f"agent-grange: {grange_words}")
    if focus_words:
        lines.append(focus_words)
    if error_count:
        lines.append(f"{error_count} warning{'s' if error_count != 1 else ''} in the last {ERROR_WINDOW_S // 60} minutes "
                     f"({errors.count} since launch) — details in the log"
                     + (f" ({log_folder_hint})" if log_folder_hint else ""))
    return "\n".join(lines)


NAME_TAIL_MIN = 6        # what a cut name keeps of its end at the least: room for "pr-112"


@lru_cache(maxsize=2048)
def _drawn(s: str) -> tuple[tuple[int, int, int], ...]:
    """The characters of `s` as they are drawn, each as (start, end, cells). Text is lined up
    by cells and not by characters: 项 takes two, and an emoji made of several code points is
    one character, which is never cut through. Kept, since the same names are fitted again at
    every drawing."""
    return tuple(split_graphemes(s)[0])


def _start(s: str, cells: int) -> str:
    """As much of the start of `s` as `cells` terminal cells hold."""
    cut = 0
    for _, stop, size in _drawn(s):
        if size > cells:
            break
        cells, cut = cells - size, stop
    return s[:cut]


def _end(s: str, cells: int) -> str:
    """As much of the end of `s` as `cells` terminal cells hold."""
    cut = len(s)
    for start, _, size in reversed(_drawn(s)):
        if size > cells:
            break
        cells, cut = cells - size, start
    return s[cut:]


def _pad(s: str, width: int) -> str:
    return s + " " * (width - cell_len(s))


def _fit(s: str, width: int) -> str:
    """The text in a field `width` cells wide, one too long cut at its end (acme-pastu…)."""
    return _pad(s if cell_len(s) <= width else _start(s, width - 1) + "…", width)


def _fit_name(name: str, width: int) -> str:
    """The name in a field `width` cells wide. One too long keeps its start and its end and
    gives up its middle (acme-pasture-…-fixes-pr-87): names often end in what tells them apart,
    such as a PR number. The end gets half the field, and never less than NAME_TAIL_MIN while
    the start keeps a character of its own. A cell that a wide character leaves over at the end
    goes to the start, and one left over there is a space, so the field is always full."""
    if width <= 0:
        return name
    if cell_len(name) > width:
        keep = width - 1                                  # all but the "…"
        first = max(1, _drawn(name)[0][2])                # the cells the start's own character takes
        end = _end(name, max(keep // 2, min(NAME_TAIL_MIN, keep - first)))
        name = _start(name, keep - cell_len(end)) + "…" + end
    return _pad(name, width)


def _status_words(status: str, since: float | None, now: float, look: Look | None) -> Text:
    t = Text("  ")
    t.append(STATUS_WORD.get(status, status), style=look.icon if look else "")
    if since:
        t.append(" ")
        t.append(fmt_age(since, now), style="dim")
    return t


def instance_label(i: Instance, now: float, show_status: bool = False, name_width: int = 0,
                   strip_width: int = 0) -> Text:
    """Row = name · strip (app marker, agents) · activity. The name comes first so subagent
    rows, indented by the tree guides, visibly hang under their lead's name; the strip sits
    in its own aligned column right after the name field."""
    look = look_of(i)
    t = Text()
    name = i.name or f"pid {i.pid}"
    t.append(_fit_name(name, name_width), style=_styled("bold", look.name))
    glyphs = row_glyphs(i)
    if strip_width or glyphs:
        t.append(" ")
        t.append_text(agent_strip(glyphs, strip_width))
    if show_status:
        t.append_text(_status_words(i.status, i.status_since, now, look))
    act = i.activity
    if act:
        t.append("  ")
        t.append(act, style=_styled("italic", look.summary))
    return t


# Claude Code's own colors for named agents (its default theme). Rows color names by state,
# so a teammate's color is shown in the detail pane only. The meta file holds just the
# name, and passed on as is, pink and orange would not parse and the rest are basic ANSI
# colors that Textual's dark theme repaints (its blue is a violet).
AGENT_COLORS = {"red": "#dc2626", "blue": "#6a9bcc", "green": "#16a34a", "yellow": "#ca8a04",
                "purple": "#827dbd", "orange": "#d97757", "pink": "#c46686", "cyan": "#0891b2"}


def agent_label(a: Agent, now: float, show_status: bool = False, name_width: int = 0) -> Text:
    look = look_of(a)
    t = Text()
    name = a.name + (f" ({a.agent_type})" if a.agent_type and a.agent_type != a.name else "")
    t.append(_fit_name(name, name_width), style=_styled("bold", look.name))
    if show_status:
        t.append_text(_status_words(a.status, a.last_ts, now, look))
    act = a.activity
    if act:
        t.append("  ")
        t.append(act, style=_styled("italic", look.summary))
    return t


SHELL_ROW_AFTER_S = 5.0   # a command gets a row once it has run this long, so quick ones never flicker


def shell_rows(shells: list[Shell], now: float) -> list[Shell]:
    return [s for s in shells if now - s.started >= SHELL_ROW_AFTER_S]


def shell_command_line(s: Shell) -> str:
    return s.command.strip().split("\n", 1)[0]


def shell_label(s: Shell, now: float, name_width: int = 0) -> Text:
    """Shell row = the command in the name column · how long it has run · what it is for."""
    look = look_of(s)
    t = Text()
    t.append(_fit_name(shell_command_line(s), name_width), style=_styled("bold", look.name))
    t.append("  ")
    t.append(fmt_age(s.started, now) + (f" · {s.label}" if s.label else ""), style=_styled("italic", look.summary))
    return t


class ArchiveGroup:
    """The accordion node holding a head agent's archived subagents."""
    def __init__(self, inst: Instance, agents: list[Agent]):
        self.inst, self.agents = inst, agents


_RELAY_RE = re.compile(r'<(cross-session-message|teammate-message|task-notification)\b([^>]*)>')


def _queued_summary(content: str) -> str:
    """Queued items are usually your typing, but Claude Code also routes relays through
    the same queue. Name those instead of showing their raw markup."""
    m = _RELAY_RE.match(content.strip())
    if not m:
        return content[:200]
    kind, attrs = m.group(1), m.group(2)
    who = re.search(r'(?:teammate_id|from)="([^"]+)"', attrs)
    src = who.group(1) if who else ""
    if kind == "task-notification":
        return "background task finished (result pending delivery)"
    if kind == "teammate-message":
        return f"message from teammate {src}" if src else "message from a teammate"
    return f"message from another session ({src})" if src else "message from another session"


def _shell_lines(out: Text, shells: list[Shell], now: float) -> None:
    """The detail pane's list of running shells, quick ones included: how long each has run,
    what it is for and, when the transcript named it, the command itself."""
    if not shells:
        return
    out.append("shells  (commands still running)\n", style="bold dim")
    for s in shells:
        command = shell_command_line(s)[:160]
        out.append(f"{fmt_age(s.started, now):>7}  ", style="dim")
        out.append(s.label or command, style=look_of(s).name)
        if s.owner:
            out.append(f"  ({s.owner_name or s.owner})", style="dim")
        out.append("\n")
        if s.label:
            out.append(f"         $ {command}\n", style="dim")
    out.append("\n")


def detail_text(obj, now: float) -> Text:
    out = Text()

    def kv(k: str, v, style: str = ""):
        if v in (None, "", 0, 0.0):
            return
        out.append(f"{k:<10}", style="bold dim")
        out.append(f"{clean_text(v)}\n", style=style)    # a folder is kept as it is named, for git to find

    if isinstance(obj, Instance):
        i = obj
        out.append(i.name or f"pid {i.pid}", style="bold underline")
        out.append("\n")
        kv("status", f"{STATUS_WORD.get(i.status, i.status)} for {fmt_age(i.status_since, now)}"
           + (f"  ({i.status_detail})" if i.status_detail else ""),
           look_of(i).icon)
        if i.is_app:
            kv("where", "Claude desktop app  (o brings the app forward)", "cyan")
        elif i.is_codex_app:
            kv("where", "Codex Desktop session  (o brings the app forward)", "cyan")
        elif i.is_codex:
            kv("where", "Codex in a terminal", "cyan")
        kv("cwd", i.cwd or "(unknown)")
        if i.git and i.git.get("error") == "no git":
            kv("git", f"git not found: {desktop.current().git_install_hint}", "yellow")
        elif i.git and i.git.get("error"):
            kv("git", desktop.current().git_timeout_detail, "yellow")
        elif i.git:
            g = i.git
            line = g.get("repo", "")
            if i.branch:
                line += f" @ {i.branch}"
            if g.get("worktree"):
                kind = "Claude worktree" if g.get("claude_worktree") else "worktree"
                line += f"   · {kind} of {g.get('main_repo') or 'main checkout'}"
            if g.get("remote"):
                line += f"   ← {g['remote']}"
            if g.get("root") and g["root"] != i.cwd:
                line += f"   (repo root {g['root']})"
            kv("git", line, "cyan")
        else:
            kv("git", "not a git repository", "dim")
        if i.is_codex:                      # its hooks tell no more than this
            return out
        effort = i.transcript.effort if i.transcript else ""
        kv("model", i.model + (f" · {effort} effort" if effort else ""))
        kv("started", fmt_age(i.started_at, now) + " ago")
        if i.transcript:
            tr = i.transcript
            kv("context", f"{fmt_tokens(tr.context_tokens)} tokens"
               + (f"   cost ${tr.cost_usd:.2f}" if tr.cost_usd else ""))
            out.append("\n")
            if tr.away_summary:
                out.append("summary\n", style="bold dim")
                out.append(tr.away_summary.strip() + "\n\n")
            if tr.last_prompt:
                out.append(f"last prompt  {fmt_age(tr.last_prompt_ts, now)} ago\n", style="bold dim")
                out.append(tr.last_prompt.strip()[:800] + "\n\n", style="cyan")
            if tr.current_tool:
                name, summ, ts = tr.current_tool
                out.append(f"running tool  {fmt_age(ts, now)}\n", style="bold dim")
                out.append(f"{name}: {summ}\n\n", style="green")
            _shell_lines(out, i.shells, now)
            # The queue lives in the process's memory, so anything queued before this
            # process started cannot still be waiting.
            queued = [q for q in tr.queued
                      if q.get("content") and (not i.started_at or (q.get("ts") or 0) >= i.started_at)]
            if queued:
                out.append("queued  (input waiting for this session's next turn)\n", style="bold dim")
                for q in queued:
                    out.append("• ")
                    out.append(_queued_summary(q["content"]) + "\n", style="yellow")
                out.append("\n")
            if tr.last_text:
                out.append(f"last message  {fmt_age(tr.last_text_ts, now)} ago\n", style="bold dim")
                out.append(tr.last_text.strip()[:1500] + "\n")
        else:
            out.append("\n(no transcript found yet)\n", style="dim")
    elif isinstance(obj, ArchiveGroup):
        g = obj
        out.append(f"archived agents of {g.inst.name or g.inst.pid}", style="bold underline")
        out.append("\n")
        kv("count", len(g.agents))
        times = [a.last_activity for a in g.agents if a.last_activity]
        if times:
            kv("active", f"{time.strftime('%b %d %H:%M', time.localtime(min(times)))} → "
                         f"{time.strftime('%b %d %H:%M', time.localtime(max(times)))}")
        kv("this run", "started " + fmt_age(g.inst.started_at, now) + " ago")
        stopped = sum(1 for a in g.agents if a.stopped)
        if stopped < len(g.agents):
            out.append("\nThese ran in an earlier process of this session. Teammates live inside the\n"
                       "head process, so they were not restarted on resume; only their transcripts\n"
                       "remain.", style="dim")
        if stopped:
            out.append(f"\n{stopped} stopped mid-task in this run and have been silent over a day,\n"
                       "so they are not coming back.", style="dim")
        out.append(" Expand the row to browse them.\n", style="dim")
    elif isinstance(obj, Agent):
        a = obj
        out.append(a.name, style="bold underline")
        out.append("\n")
        kv("status", f"{a.status} for {fmt_age(a.last_ts, now)}"
           + ("  (stopped mid-task over a day ago; log only)" if a.stopped
              else "  (log only, from an earlier run)" if a.archived else "")
           + ("  (waiting on a command it started)" if a.status == "shell" else ""),
           look_of(a).icon)
        kv("type", a.agent_type)
        if a.color in AGENT_COLORS:
            kv("color", f"{a.color}  (Claude Code's color for this teammate)", AGENT_COLORS[a.color])
        kv("task", a.description)
        kv("model", a.model)
        kv("started", fmt_age(a.started_ts, now) + " ago")
        if a.transcript:
            tr = a.transcript
            kv("context", f"{fmt_tokens(tr.context_tokens)} tokens")
            kv("last event", fmt_age(tr.last_ts, now) + " ago")
            out.append("\n")
            if tr.current_tool:
                name, summ, ts = tr.current_tool
                out.append(f"running tool  {fmt_age(ts, now)}\n", style="bold dim")
                out.append(f"{name}: {summ}\n\n", style="green")
            _shell_lines(out, a.shells, now)
            if tr.last_text:
                out.append("last message\n", style="bold dim")
                out.append(tr.last_text.strip()[:1500] + "\n")
    elif isinstance(obj, Shell):
        s = obj
        out.append(shell_command_line(s), style="bold underline")
        out.append("\n")
        kv("status", ("stale" if s.stale else "running") + f" for {fmt_age(s.started, now)}"
           + ("  (the agent that started it has stopped, so nothing will read its result)" if s.stale else ""),
           look_of(s).icon)
        kv("for", s.label)
        kv("agent", s.owner_name)
        out.append("\ncommand\n", style="bold dim")
        out.append(s.command.strip()[:1500] + "\n")
    return out


def title_for(version: str) -> str:
    """The title before any chickens; the Mac app's default title matches it."""
    return f"🌾 agent-farm v{version}" if version else "🌾 agent-farm"


WINDOW_TITLE = title_for(VERSION)


def title_sequence(title: str) -> str:
    """OSC 0 sets the terminal's window title; Textual never sets one itself. An empty
    title hands the choice back to the terminal. Control characters (C0, DEL, C1) are
    dropped: the title carries the version from outside the code, and a BEL, ESC or ST
    inside it would end the sequence early and hand the rest to the terminal as input."""
    title = "".join(c for c in title if not (ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F))
    return f"\x1b]0;{title}\x07"


def fleet_working(instances: list[Instance]) -> bool:
    """Is anything spending tokens: a live session that is busy, or a live subagent or
    teammate that is running or starting (even while its lead sits idle)? Waiting for input
    and idle do not count."""
    return any(i.alive and (i.status == "busy" or
                            any(not a.archived and a.status in ("running", "starting") for a in i.agents))
               for i in instances)


def window_title(instances: list[Instance]) -> str:
    n = sum(1 for i in instances if i.alive and i.status in ("busy", "waiting"))
    return f"{WINDOW_TITLE} {CHICKEN * n}" if n else WINDOW_TITLE


def _bar(frac: float, width: int) -> str:
    cells = max(0.0, min(1.0, frac)) * width
    full = int(cells)
    s = "█" * full
    if full < width:
        eighth = int(round((cells - full) * 8))
        if eighth:
            s += BAR_EIGHTHS[eighth]
    return s.ljust(width)


PACE_TICK = "┃"
PACE_TICK_ON_TRACK = "bold #ffffff"
PACE_TICK_NOTCH = "#121212"   # the panel background, so over the fill the tick is a gap cut into it
CREDIT_TICK = f"bold {YELLOW}"   # where the credits run out: a different promise from the white pace tick
SEVERITY_HUES = {"normal": BAR_HUE_TODAY, "warning": LIMIT_WARN, "critical": LIMIT_OVER}


def _limit_hue(pct: float, severity: str = "", calm: str = BAR_HUE_TODAY) -> str:
    """The server's reading of a window when it gives one, else orange from 75% and red from
    90%. A window that needs no attention wears `calm`."""
    hue = SEVERITY_HUES.get(severity) or (LIMIT_OVER if pct >= OVER_PCT else LIMIT_WARN if pct >= WARN_PCT
                                          else BAR_HUE_TODAY)
    return calm if hue == BAR_HUE_TODAY else hue


def _calm_hue(label: str, hues: dict[str, str]) -> str:
    """A model's week wears the hue that model has in the output-by-model bar: "week · fable"
    takes the biggest of the Fable versions there. Anything else stays green. A model's week
    with use to split between its versions is drawn split (scoped_week_parts); this is its
    hue without that."""
    name = label.removeprefix("week · ")
    if name == label:
        return BAR_HUE_TODAY
    return next((hue for m, hue in hues.items() if _of_family(m, name)), BAR_HUE_TODAY)


def _limit_bar(pct: float, width: int, elapsed: float | None = None, severity: str = "",
               calm: str = BAR_HUE_TODAY, parts: list[tuple[str, str, float]] | None = None,
               credits_out: float | None = None) -> Text:
    """A budget bar: the used share in its hue (_limit_hue) over a dim track so the unused
    share stays visible (the percent beside it says the same). With `parts` ((hue, glyph,
    share of the fill), as the output-by-model bar draws models) a bar that needs no attention
    is split between them; one that does is drawn whole in orange or red.
    `elapsed` (0..1, how far through its window the clock is) adds a tick where an even
    pace would be: fill that stops short of the tick is under pace, fill past it is ahead.
    Over the fill the tick is a notch, over the track a bright line.
    `credits_out` (0..1, where the credits run out, on a bar with no clock) puts the tick
    there instead, in its own color: a fill that reaches it has spent them."""
    hue = _limit_hue(pct, severity, calm)
    fill = max(0.0, min(1.0, pct / 100)) * width
    if parts and hue == calm:
        filled = _stacked([(h, g, share * fill) for h, g, share in parts], width)
    else:
        filled = [(ch, hue) for ch in _bar(pct / 100, width).rstrip()]
    cells = filled + [("·", "dim")] * (width - len(filled))
    tick, on_track = (elapsed, PACE_TICK_ON_TRACK) if credits_out is None else (credits_out, CREDIT_TICK)
    if tick is not None and width > 0:
        i = min(width - 1, int(tick * width))
        whole = int(fill)                                            # cells filled edge to edge
        cells[i] = (PACE_TICK, Style(color=PACE_TICK_NOTCH, bgcolor=Style.parse(cells[i][1]).color)
                    if i < whole else on_track)
    t = Text()
    for style, run in groupby(cells, key=lambda c: c[1]):
        t.append("".join(ch for ch, _ in run), style=style)
    return t


def _surface_lines(surfaces: tuple[tuple[str, float], ...], width: int) -> list[str]:
    """The week's use by surface, as many lines as it takes, never breaking inside a surface."""
    lead = "used in "
    lines: list[str] = []
    for name, pct in surfaces:
        part = f"{name} {int(pct)}%"
        if not lines:
            lines.append(lead + part)
        elif len(lines[-1]) + 3 + len(part) <= width:
            lines[-1] += f" · {part}"
        else:
            lines.append(" " * len(lead) + part)
    return lines


def fmt_countdown(at: datetime | None, now: float) -> str:
    """Time left until a window resets: '4d 5h', '2h54m', '38m'. 'reset' once it has: the
    reading is from before the reset, so its bar is out of date until the next fetch."""
    if at is None:
        return ""
    left = int(at.timestamp() - now)
    if left <= 0:
        return "reset"
    d, rem = divmod(left, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}d{h:>2}h"
    if h:
        return f"{h}h{m:02d}m"
    return f"{m}m" if m else "<1m"


def limits_text(rep: LimitsReport | None, enabled: bool, width: int, now: float | None = None,
                polling: bool = True, hues: dict[str, str] | None = None,
                week_parts: list[tuple[str, str, float]] | None = None,
                scoped_parts: dict[str, list[tuple[str, str, float]]] | None = None,
                tips: dict[str, Tip] | None = None) -> Text:
    """The plan-limit block of the usage panel: what /usage shows in Claude Code, one bar per
    window. `week_parts` split the week and spend bars by model, `scoped_parts` each model's
    week by version (by label), and `tips` (by label too) are what a bar's row says under the
    mouse. Off: a one-line pointer to Settings. Failed: the last bars plus the reason.
    Not polling (nothing has worked since the last fetch): the age keeps growing, so the
    header says it is paused."""
    t = Text()
    if not enabled:
        t.append("plan limits · off  (s: Settings)\n", style="dim")
        return t
    rep = rep or LimitsReport()
    now = now or time.time()
    head = "plan limits"
    if rep.plan:
        head += f" · {rep.plan}"
    if rep.fetched_at:
        head += f" · {fmt_age(rep.fetched_at, now)} ago"
        if not polling:
            head += " · paused"
    elif not rep.error:
        head += " · fetching…"
    t.append(head + "\n", style="dim")
    if rep.error:
        t.append(f"unavailable: {rep.error}\n", style="dim" if rep.windows else RED)
    if not rep.windows:
        return t
    label_w = max(len(w.label) for w in rep.windows)
    reset_w = 6                                         # "13h05m" left until the window resets, or "$12.50"
    bar_w = max(8, width - label_w - 1 - 1 - 4 - 2 - reset_w)
    for w in rep.windows:
        row = len(t)
        t.append(f"{w.label:<{label_w}} ", style="dim")
        # Nothing says which models the extra spend went to, so the week's mix is its estimate too.
        parts = week_parts if w.label in ("week", EXTRA_LABEL) else (scoped_parts or {}).get(w.label)
        t.append_text(_limit_bar(w.used_pct, bar_w, w.elapsed(now), w.severity, _calm_hue(w.label, hues or {}),
                                 parts, w.credits_out))
        calm = _limit_hue(w.used_pct, w.severity) == BAR_HUE_TODAY
        shown = w.used_pct if w.funded_pct is None else w.funded_pct
        t.append(f" {int(shown):>3}%", style="" if calm else "bold")
        left = fmt_countdown(w.resets_at, now) or w.money_left
        if left:
            t.append(f"  {left:>{reset_w}}", style="dim")
        if tips and w.label in tips:
            t.stylize(Style(meta={"tip": tips[w.label]}), row, len(t))
        t.append("\n")
    for line in _surface_lines(rep.surfaces, width):
        t.append(line + "\n", style="dim")
    return t


# The agents-at-work chart: one wheat stalk per clock hour, its height the number of agents
# running in that hour. The stem and the box-drawing sprout are drawn by the terminal itself
# (SwiftTerm draws U+2500-257F), and SF Mono has the grain head.
ACTIVITY_ROWS = 6
FARM_ROWS = ACTIVITY_ROWS + 4          # chart title, rows, axis, hour labels, blank
FARM_REDRAW_S = 60.0    # the chart moves with the clock, so it redraws on its own too
STALK, SPROUT, GRAIN = "┃", "╻", "Ψ"
STALK_HUE, GRAIN_HUE = "#5faf5f", "#e5b45a"        # green stem, ripe grain


def _activity_unit(peak: float, rows: int) -> float:
    """Agents per row: the finest step that fits the peak, so 1.5 agents is three rows."""
    for u in (0.25, 0.5, 1, 2, 5, 10, 20, 50, 100):
        if peak <= u * rows:
            return u
    return peak / rows


def _hour_label(ts: float) -> str:
    h = datetime.fromtimestamp(ts).hour
    return f"{h % 12 or 12}{'a' if h < 12 else 'p'}"


def _activity_scale(vals: list[float]) -> tuple[float, dict[int, str], int]:
    """The chart's agents per row, its row labels, and the width of the gutter they take."""
    unit = _activity_unit(max(vals, default=0.0), ACTIVITY_ROWS)
    whole = [r for r in range(1, ACTIVITY_ROWS + 1) if (r * unit) % 1 == 0]
    step = max(1, -(-len(whole) // 3))                     # at most three labels
    labels = {r: f"{r * unit:g}" for r in whole[::-1][::step]}
    return unit, labels, max((len(x) for x in labels.values()), default=1)


def _hour_axis(starts: list[float], gut: int) -> Text:
    """The axis under an hourly chart, a tick every six hours, and their labels."""
    t = Text()
    ticks = [k for k, a in enumerate(starts) if datetime.fromtimestamp(a).hour % 6 == 0]
    t.append(" " * gut + "└" + "".join("┬" if k in ticks else "─" for k in range(len(starts))) + "\n",
             style="dim")
    under = [" "] * (len(starts) + 4)
    for k, lab in [(k, _hour_label(starts[k])) for k in ticks] + [(len(starts) - 2, "now")]:
        if k >= 0 and all(c == " " for c in under[max(0, k - 1):k + len(lab)]):
            under[k:k + len(lab)] = lab
    t.append(" " * (gut + 1) + "".join(under).rstrip() + "\n", style="dim")
    return t


def activity_text(bins: list[tuple[float, float]], width: int, now: float | None = None) -> Text:
    """Agents at work over the last day: a stalk per hour, oldest at the left and the current
    hour at the right, its height the agents running in that hour (sessions and subagents,
    so three agents running half an hour each make 1.5). An hour with some work that rounds
    to no rows still shows a sprout. The figures to the right say what the stalks show: this
    hour so far, the busiest hour, the average over the whole chart, and the agent-hours."""
    now = time.time() if now is None else now
    t = Text()
    t.append(f"agents at work · last {len(bins)} hours\n", style="dim")
    vals = [v for _, v in bins]
    peak = max(vals, default=0.0)
    if peak <= 0:
        t.append("no agent has run in the last day\n" if bins else "", style="dim")
        return t
    unit, labels, gut = _activity_scale(vals)
    heights = [round(v / unit) for v in vals]
    peak_at = bins[vals.index(peak)][0]
    hours_total = sum(v * ((bins[k + 1][0] if k + 1 < len(bins) else now) - a) / 3600
                      for k, (a, v) in enumerate(bins))
    span_h = (now - bins[0][0]) / 3600                     # 23 whole hours and this one so far
    side = [("now", f"{vals[-1]:.1f}"), ("peak", f"{peak:.1f} at {_hour_label(peak_at)}"),
            ("avg", f"{hours_total / span_h:.1f}" if span_h > 0 else "–"),
            ("day", f"{hours_total:.1f} agent-h")]
    side_w = max(len(k) for k, _ in side)
    for r in range(ACTIVITY_ROWS, 0, -1):
        lab = labels.get(r, "")
        t.append(f"{lab:>{gut}}{'┤' if lab else '│'}", style="dim")
        for v, h in zip(vals, heights):
            if h > r:
                t.append(STALK, style=STALK_HUE)
            elif h == r:
                t.append(GRAIN, style=GRAIN_HUE)
            elif r == 1 and h == 0 and v > 0:
                t.append(SPROUT, style=STALK_HUE)
            else:
                t.append(" ")
        i = ACTIVITY_ROWS - r
        if i < len(side) and gut + 1 + len(bins) + 3 + side_w + 1 + len(side[i][1]) <= width:
            k, val = side[i]
            t.append(f"   {k:<{side_w}} ", style="dim")
            t.append(val)
        t.append("\n")
    t.append_text(_hour_axis([a for a, _ in bins], gut))
    return t


# The reports-to-agent-grange band, under agents at work and hour for hour with its stalks:
# a mark per hour when reporting was on in it, colored by how the grange answered for most of
# that time (see grange.History). Shown only while reporting is on and something was reported
# in the last day; turned off, it goes, and the history stays for when it is turned on again.
GRANGE_ROWS = 5                         # title, the band, axis, hour labels, blank
GRANGE_FULL, GRANGE_PART, GRANGE_OFF = "●", "◐", "·"
GRANGE_ON_FULL = 0.9                    # this share of an hour on counts as all of it
GRANGE_LOOK = {"accepted": GREEN,                                            # on the boards
               "out of date": YELLOW, "not running": YELLOW, "no answer": YELLOW,   # yours to fix,
               "too old": YELLOW, "no key": YELLOW, "clock": YELLOW,                # or to wait out
               "refused": RED, "no group": RED, "other key": RED}
_GRANGE_WORSE = {GREEN: 0, YELLOW: 1, RED: 2}
GRANGE_TIP = ("Reports to agent-grange, one mark per hour, under that hour's stalk above. "
              "● reporting was on all that hour, ◐ part of it, · off.\n"
              "Green: the grange took the list, so the sessions were on the boards. "
              "Yellow: the grange was not running, out of date or too old (make update), did not "
              "answer, had no key for this computer yet, or its clock and this computer's differed. "
              "Red: it refused the list, does not carry your group, or has another key for this computer.\n"
              "now: the sessions in the last list it took, or why it took none.")


def grange_hours(spans: list[list], starts: list[float], now: float) -> list[tuple[float, str]]:
    """For each hour from `starts`: the share of it reporting was on (of the part passed, for
    the current hour) and the color of the answer that held longest in it, the worse on a
    tie; (0.0, "") for an hour it was off."""
    out = []
    for k, a in enumerate(starts):
        b = min(starts[k + 1] if k + 1 < len(starts) else now, now)
        by: dict[str, float] = {}
        for s, e, kind in spans:
            o = min(e, b) - max(s, a)
            if o > 0:
                hue = GRANGE_LOOK.get(kind, RED)
                by[hue] = by.get(hue, 0.0) + o
        if not by or b <= a:
            out.append((0.0, ""))
            continue
        out.append((min(1.0, sum(by.values()) / (b - a)), max(by, key=lambda h: (by[h], _GRANGE_WORSE[h]))))
    return out


def grange_text(hours: list[tuple[float, str]], starts: list[float], gut: int,
                now_says: tuple[str, str], width: int) -> Text:
    """The band: the title, a mark per hour after the same gutter as the chart above, the
    `now` figure beside it when it fits, and the hour axis."""
    t = Text()
    t.append(f"reports to agent-grange · last {len(hours)} hours\n", style="dim")
    t.append(" " * gut + "│", style="dim")
    for on, hue in hours:
        if on <= 0:
            t.append(GRANGE_OFF, style=DARK_GRAY)
        else:
            t.append(GRANGE_FULL if on >= GRANGE_ON_FULL else GRANGE_PART, style=hue)
    says, style = now_says
    if gut + 1 + len(hours) + 3 + 4 + 1 + len(says) <= width:
        t.append("   now  ", style="dim")
        t.append(says, style=style)
    t.append("\n")
    t.append_text(_hour_axis(starts, gut))
    return t


# The expiring pane: the sessions Claude Code deletes next (see expiring.py), soonest first,
# under a chart of how many turn old on each of the next two weeks' days. It sits under the
# session list, above the detail pane.
EXPIRY_SCAN_S = 60.0
EXPIRY_CHART_ROWS = 3
EXPIRY_HEAD_ROWS = 1 + EXPIRY_CHART_ROWS + 1   # title, chart, weekday labels
EXPIRY_LIST_ROWS = 5
BOTTOM_ROWS = 1 + EXPIRY_HEAD_ROWS + EXPIRY_LIST_ROWS   # the border, the chart, five sessions
EXPIRY_NAME_W = 28
EXPIRY_WHEN_W = 14                     # "expires today", "expires Nov 14", "expired"
DAY_BLOCK, DAY_NONE = "██", "▁▁"
KEEP_LABEL = " keep "
CURSOR_BG = "#1f3b5c"                  # the tree's focused cursor bar


def _day_month(ts: float) -> str:
    d = datetime.fromtimestamp(ts)
    return f"{d:%b} {d.day}"


def _expires_when(e: Expiring, now: float) -> str:
    """When the session turns old enough to delete. It is still there until Claude Code's
    next cleanup after that, and keep still saves it: hence expires, never deleted."""
    if e.deletes_at <= now:
        return "expired"
    days = (datetime.fromtimestamp(e.deletes_at).date() - datetime.fromtimestamp(now).date()).days
    if days == 0:
        return "expires today"
    if days < 7:
        return f"expires {datetime.fromtimestamp(e.deletes_at):%a}"
    return f"expires {_day_month(e.deletes_at)}"


def _megabytes(n: int) -> str:
    return f"{n / 1e6:.1f} MB" if n >= 100_000 else f"{max(1, round(n / 1e3))} kB"


def _last_folders(cwd: str) -> str:
    return "/".join([p for p in cwd.split("/") if p][-2:])


def expiry_room(lines: int, n: int) -> int:
    """How many sessions fit under the chart: all of them, or one fewer to make room for
    the line that says how many more there are."""
    avail = max(0, lines - EXPIRY_HEAD_ROWS)
    return n if n <= avail else max(0, avail - 1)


def expiring_text(entries: list[Expiring], now: float, width: int, lines: int,
                  period: float | None, cursor: int | None = None, top: int = 0) -> Text:
    """The pane's text. Each session row carries its index as `row` meta and its keep button
    as `keep` meta, for the mouse. Yellow is two days or less to go: it needs you."""
    t = Text()
    pending = [e for e in entries if not e.kept_at]
    t.append("expiring", style=f"bold {YELLOW if any(e.soon(now) for e in pending) else GRAY}")
    if period is None:
        t.append("  Claude Code keeps every session here (cleanupPeriodDays is 0)\n", style=f"italic {GRAY}")
        return t
    t.append(f"  Claude Code deletes a session {period:g} days after its last use\n", style=f"italic {GRAY}")
    today = datetime.fromtimestamp(now).date()
    # Each day's bar stacks its sessions in list order, the soonest at the bottom, so the
    # selected session lights its own block (or the count, when it is above the chart).
    counts = [0] * EXPIRY_DAYS
    lit_day, lit_level = -1, 0
    for i, e in enumerate(entries):
        if e.kept_at:
            continue
        d = max(0, (datetime.fromtimestamp(e.deletes_at).date() - today).days)
        if d < EXPIRY_DAYS:
            counts[d] += 1
            if i == cursor:
                lit_day, lit_level = d, counts[d]
    for level in range(EXPIRY_CHART_ROWS, 0, -1):
        t.append("  ")
        for d, n in enumerate(counts):
            hue = YELLOW if d < 2 else GRAY
            if level == EXPIRY_CHART_ROWS and n > EXPIRY_CHART_ROWS:
                lit = d == lit_day and lit_level >= level
                t.append(f"{n:>2}", style=f"bold {WHITE if lit else hue}")   # taller than the chart: how many
            elif n >= level:
                t.append(DAY_BLOCK, style=WHITE if (d, level) == (lit_day, lit_level) else hue)
            elif level == 1:
                t.append(DAY_NONE, style=DARK_GRAY)
            else:
                t.append("  ")
            t.append(" ")
        t.append("\n")
    t.append("  ")
    for d in range(EXPIRY_DAYS):
        label = (today + timedelta(days=d)).strftime("%a")[:2]
        t.append(label, style=f"bold {YELLOW}" if d == 0 else YELLOW if d == 1 else "dim")
        t.append(" ")
    t.append("\n")
    if not entries:
        t.append(f"  nothing turns {period:g} days old in the next two weeks\n", style="dim")
        return t
    room = expiry_room(lines, len(entries))
    top = max(0, min(top, len(entries) - room))
    name_w = min(EXPIRY_NAME_W, max(12, width // 4))
    where_w = max(0, width - (2 + 2 + name_w + 1 + EXPIRY_WHEN_W + 8 + 2 + 1 + len(KEEP_LABEL)))
    for i in range(top, top + room):
        e = entries[i]
        row = Text()
        button_at = None
        if e.kept_at:
            row.append("✓ ", style=GREEN)
            row.append(_fit(e.title or "untitled", name_w), style=f"bold {GREEN}")
            row.append(f" kept · safe until {_day_month(e.kept_at + period * DAY)}", style=GREEN)
        else:
            soon = e.soon(now)
            row.append("▷ ", style=YELLOW if soon else GRAY)
            row.append(_fit(e.title or "untitled", name_w), style=f"bold {WHITE if soon else GRAY}")
            row.append(" ")
            row.append(f"{_expires_when(e, now):<{EXPIRY_WHEN_W}}", style=f"italic {YELLOW if soon else GRAY}")
            row.append(f"{_megabytes(e.size):>8}  ", style=GRAY)
            row.append(_fit(_last_folders(e.cwd), where_w), style=GRAY)
            row.append(" ")
            button_at = len(row)
            row.append(KEEP_LABEL, style=Style(bold=True, color="#111111", bgcolor=YELLOW if soon else GRAY,
                                               meta={"keep": i}))
        row.stylize(Style(meta={"row": i}))
        if i == cursor:                    # the bar stops short of the button, which keeps its color
            row.stylize(Style(bgcolor=CURSOR_BG), 0, button_at)
        t.append("  ")
        t.append_text(row)
        t.append("\n")
    below = entries[top + room:]
    if top or below:
        week = sum(1 for e in below if e.deletes_at - now < 7 * DAY)
        parts = [f"{top} above"] if top else []
        if week:
            parts.append(f"{week} more this week")
        if len(below) > week:
            parts.append(f"{len(below) - week} {'' if week else 'more '}next week")
        t.append("  + " + ", ".join(parts) + "  ·  scroll for them\n", style="dim")
    return t


def _home_short(path: str) -> str:
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def _cd_line(cwd: str) -> str:
    """`cd` to a folder as a shell reads it: ~ stays outside the quotes so it expands."""
    short = _home_short(cwd)
    if short.startswith("~/"):
        return "cd ~/" + shlex.quote(short[2:])
    return f"cd {shlex.quote(cwd)}"


def expiring_detail(e: Expiring, now: float, period: float | None, live: bool = False) -> Text:
    out = Text()
    period = period or DEFAULT_PERIOD_DAYS

    def kv(k: str, v: str, style: str = ""):
        out.append(f"{k:<10}", style="bold dim")
        out.append(f"{v}\n", style=style)

    out.append(e.title or "untitled", style="bold underline")
    out.append("\n")
    used = datetime.fromtimestamp(e.last_used)
    if e.kept_at:
        kv("status", f"kept {fmt_age(e.kept_at, now)} ago · safe until {_day_month(e.kept_at + period * DAY)}",
           GREEN)
    else:
        kv("status", f"{'open in a session, but quiet' if live else 'not running'} · last used "
                     f"{used:%a %b} {used.day} {used:%H:%M}, {fmt_age(e.last_used, now)} ago")
        at = datetime.fromtimestamp(e.deletes_at)
        stamp = f"{at:%a %b} {at.day} {at:%H:%M}"
        kv("expires", (f"expired {stamp}" if e.deletes_at <= now else stamp)
           + f", {period:g} days after its last use. Claude Code deletes it at its first cleanup after "
             "that (one runs a few minutes after any session starts); until then keep saves it.",
           YELLOW if e.soon(now) else "")
    kv("cwd", _home_short(e.cwd) or "(unknown)")
    kv("size", f"{_megabytes(e.size)} with its subagents and tool results")
    if not e.kept_at:
        kv("keep", f"k or its keep button gives it {period:g} more days: agent-farm marks the transcript, "
                   "its tool results and its checkpoints as just used. Nothing inside them changes.")
    kv("resume", (f"{_cd_line(e.cwd)} && " if e.cwd else "") + f"claude --resume {e.session_id}"
       + "  (resuming keeps it too)")
    return out


class ExpiringPane(Widget, can_focus=True):
    """The expiring pane. A click on a session's keep button keeps it; from the keyboard,
    tab here, pick one with the arrows and press k. The rows scroll when they do not all
    fit, and the detail pane follows the selected one while this pane has focus."""
    BINDINGS = [
        Binding("up", "move(-1)", "Up", show=False),
        Binding("down", "move(1)", "Down", show=False),
        Binding("k", "keep", "Keep"),
    ]

    class Highlighted(Message):
        """The selected session changed, or the pane gained or lost focus."""

    class Keep(Message):
        def __init__(self, entry: Expiring) -> None:
            super().__init__()
            self.entry = entry

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.entries: list[Expiring] = []
        self.period: float | None = DEFAULT_PERIOD_DAYS
        self.cursor_row = 0
        self.top_row = 0                 # the first session row shown

    @property
    def selected(self) -> Expiring | None:
        return self.entries[self.cursor_row] if 0 <= self.cursor_row < len(self.entries) else None

    def set_entries(self, entries: list[Expiring], period: float | None) -> None:
        """New scan results; the cursor stays on the same session when rows move."""
        sid = self.selected.session_id if self.selected else None
        self.entries, self.period = entries, period
        ids = [e.session_id for e in entries]
        self.cursor_row = ids.index(sid) if sid in ids else min(self.cursor_row, max(0, len(entries) - 1))
        self._follow_cursor()
        self.refresh()

    def _room(self) -> int:
        return expiry_room(self.content_size.height, len(self.entries))

    def _follow_cursor(self) -> None:
        room = self._room()
        if room <= 0:
            return
        if self.cursor_row < self.top_row:
            self.top_row = self.cursor_row
        elif self.cursor_row >= self.top_row + room:
            self.top_row = self.cursor_row - room + 1
        self.top_row = max(0, min(self.top_row, len(self.entries) - room))

    def render(self) -> Text:
        return expiring_text(self.entries, time.time(), self.content_size.width, self.content_size.height,
                             self.period, self.cursor_row if self.has_focus else None, self.top_row)

    def action_move(self, step: int) -> None:
        if self.entries:
            self.cursor_row = max(0, min(len(self.entries) - 1, self.cursor_row + step))
            self._follow_cursor()
            self.refresh()
            self.post_message(self.Highlighted())

    def action_keep(self) -> None:
        e = self.selected
        if e is not None and not e.kept_at:
            self.post_message(self.Keep(e))

    def on_click(self, event: events.Click) -> None:
        meta = event.style.meta
        if isinstance(meta.get("row"), int) and meta["row"] < len(self.entries):
            self.cursor_row = meta["row"]
            self.refresh()
            self.post_message(self.Highlighted())
        if isinstance(meta.get("keep"), int):
            self.action_keep()

    def _scroll(self, step: int) -> None:
        self.top_row = max(0, min(self.top_row + step, len(self.entries) - self._room()))
        self.refresh()

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self._scroll(1)
        event.stop()

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self._scroll(-1)
        event.stop()

    def on_focus(self) -> None:
        self.refresh()
        self.post_message(self.Highlighted())

    def on_blur(self) -> None:
        self.refresh()
        self.post_message(self.Highlighted())


# The daily graph spans three limit weeks: this one solid, the one before in fine stripes, and
# the one before that cross-hatched, so the denser the fill the closer the week. SwiftTerm paints
# the shade glyphs (░▒▓) as flat tints, so a fill with gaps in it needs a narrower block instead.
HATCHES = {1: ("▊", "last week"), 2: ("╳", "two weeks ago")}


def _hatched_bar(frac: float, width: int, glyph: str) -> str:
    """A bar in whole hatched cells; anything above zero gets at least one."""
    cells = max(1, round(min(1.0, frac) * width)) if frac > 0 else 0
    return (glyph * cells).ljust(width)


def _whole(n: float) -> str:
    return f"{round(n):,}"


def _fine_pct(pct: float) -> str:
    return "<0.01%" if 0 < pct < 0.005 else f"{pct:.2f}%"


def _share(part: float, whole: float) -> str:
    pct = 100 * part / whole if whole else 0.0
    return f"{'<1' if 0 < pct < 0.5 else f'{pct:.0f}'}%"


def _tip(title: str, label: str, rows: list[tuple[str, tuple[str, str], str, str]], total: str) -> Tip:
    """The tip that splits a bar: the bar's name and what is measured, a row for each part as
    (name, the (hue, glyph) of its swatch, its figure, its share or ""), and the whole when
    there is more than one part. A name too long for the tooltip gives way to the figures."""
    names = [clean_text(name) or "?" for name, _, _, _ in rows]
    fig_w = max(len(figure) for figure in [r[2] for r in rows] + [total])
    share_w = max(len(r[3]) for r in rows)
    # swatch, space, name, two spaces, figure and, with shares, two more and the share
    name_w = min(max(cell_len(n) for n in names + ["total"]), TIP_W - 4 - fig_w - (2 + share_w if share_w else 0))
    title = title if cell_len(title) <= TIP_W else _fit_name(title, TIP_W)
    lines: list[tuple[tuple[str, str], ...]] = [((title, "bold"),), ((label, "dim"),)]
    for name, (_, (hue, glyph), figure, share) in zip(names, rows):
        row = f" {_fit_name(name, name_w)}  {figure:>{fig_w}}"
        lines.append(((glyph, hue), (row + (f"  {share:>{share_w}}" if share_w else ""), "")))
    if len(rows) > 1:
        lines.append(((f"  {'total':<{name_w}}  {total:>{fig_w}}", "bold"),))
    return tuple(lines)


def day_tip(day: DayUsage, key: str, label: str, scale: float | None, look) -> Tip | None:
    """What a day's bar is drawn from, by model: each model's part of the day's measure, largest
    first, under the day and the measure, and then the day's whole when there is more than one.
    A count is given to the last digit, with its share of the day. Limit use is a percent as it
    is: `scale` takes a weight to it, and it is given to a hundredth, which is finer than the
    estimate is good for but lets the parts be added up. `look` is a model's (hue, glyph) in
    the output-by-model bar, for its swatch. None for a day with nothing to split."""
    parts = [(m, n) for m, n in day.by_model(key).most_common() if n > 0]
    if not parts:
        return None
    whole = getattr(day, key)
    if scale is None:
        rows, total = [(m, look(m), _whole(n), _share(n, whole)) for m, n in parts], _whole(whole)
    else:
        rows, total = [(m, look(m), _fine_pct(n * scale), "") for m, n in parts], _fine_pct(whole * scale)
    return _tip(f"{datetime.strptime(day.date, '%Y-%m-%d'):%a %b %d}", label, rows, total)


WEEK_TIP, MODEL_WEEK_TIP = "est. % of weekly limit", "est. % of its weekly limit"
LAST_7_DAYS_TIP = "est. % of use · last 7 days"       # the project graph without a week to measure against


def week_tips(scanner: UsageScanner, rep: LimitsReport | None, enabled: bool,
              now: float | None = None) -> dict[str, Tip]:
    """The tip of each week bar that has a split, by the bar's label: what its percent is made
    of, largest first, in hundredths of that percent as a day's limit use is given. The week's
    is Claude Code's part by model, with chats and Cowork among them; a model's week is its
    versions. The split is the bar's own (week_parts, scoped_week_parts), so a bar drawn whole
    because it needs attention has its tip all the same, and one with nothing to split has none."""
    now = time.time() if now is None else now
    models, surfaces = _week_made_of(scanner, rep, enabled, now)
    made = {label: (parts, MODEL_WEEK_TIP) for label, parts in _scoped_made_of(scanner, rep, enabled, now).items()}
    if models:
        made["week"] = (models + surfaces, WEEK_TIP)
    tips: dict[str, Tip] = {}
    for w in rep.windows if rep and enabled else ():
        if w.label in made and w.label not in tips:              # the first of a label, as _current_week takes it
            parts, label = made[w.label]
            rows = [(name, look, _fine_pct(share * w.used_pct), "") for name, look, share in sorted(parts, key=lambda r: -r[2])]
            tips[w.label] = _tip(w.label, label, rows, _fine_pct(w.used_pct))
    return tips


def project_tip(name: str, label: str, weights: Counter, pct: float, look) -> Tip | None:
    """What a project's bar is made of: the project's percent by model, largest first and to a
    hundredth, as a week bar's tip gives the week's. `weights` are what its messages on each
    model were worth, which is how the bar is split, and `name` is the project's in full: its
    row cuts a long one short. None for a project with nothing to split."""
    parts = [(m, n) for m, n in weights.most_common() if n > 0]
    if not parts:
        return None
    size = sum(n for _, n in parts)
    return _tip(name, label, [(m, look(m), _fine_pct(pct * n / size), "") for m, n in parts], _fine_pct(pct))


def usage_text(scanner: UsageScanner, metric_idx: int, width: int,
               limits: LimitsReport | None = None, limits_on: bool = False, polling: bool = True,
               now: float | None = None) -> Text:
    key, label, col = USAGE_METRICS[metric_idx % len(USAGE_METRICS)]
    now = time.time() if now is None else now
    # Days of earlier limit weeks are hatched, whatever the measure.
    current = _current_week(limits, limits_on, now)
    week_start = current.resets_at.timestamp() - WEEK_S if current else None
    # Limit use: each day's weight on the scale the week's percent puts on the weight since the
    # week began, so the days since then add up to Claude Code's part of the week. Without a
    # current week: each day's share of the 14 days.
    scale = None
    if key == "weight":
        week, _, _, code_pct, _, worth = _week_split(scanner, limits, limits_on, now)
        scale = code_pct / worth if week and worth else None
        if scale is None:
            label = "est. share of use"
    t = Text()
    t.append(f"Usage · last {USAGE_DAYS} days · {label}\n", style="bold")
    if not scanner.scanned_once:
        t.append("scanning transcripts…\n", style="dim")
        return t
    days = scanner.report(USAGE_DAYS)
    today = days[-1]
    t.append("today   ", style="dim")
    t.append(f"out {fmt_count(today.out_tokens)} · in {fmt_count(today.in_tokens)}\n")
    t.append("        ", style="dim")
    t.append(f"{today.messages} msgs · {today.session_count} sessions\n\n")
    split = [(m, n) for m, n in scanner.model_split(USAGE_DAYS) if n > 0]
    t.append_text(limits_text(limits, limits_on, width, now, polling=polling, hues=model_hues(split),
                              week_parts=week_parts(scanner, limits, limits_on, now),
                              scoped_parts=scoped_week_parts(scanner, limits, limits_on, now),
                              tips=week_tips(scanner, limits, limits_on, now)))
    t.append("\n")

    vals = [getattr(d, key) for d in days]
    if key == "weight":
        scale = scale if scale is not None else 100.0 / (sum(vals) or 1.0)
        vals = [v * scale for v in vals]
    shown = (lambda v: _project_value(v) if v else "0") if key == "weight" else fmt_count
    mx = max(vals) or 1
    label_w, val_w = 10, 6
    bar_w = max(6, width - label_w - 1 - 1 - val_w)
    def weeks_back(d: DayUsage) -> int:
        """0 for a day of the current limit week, 1 for the week before, 2 for the one before
        that, by where most of the day falls. Judging by the middle of the day keeps a reset time
        that drifts a fraction of a second across midnight from moving a whole day."""
        if week_start is None:
            return 0
        start = datetime.strptime(d.date, "%Y-%m-%d")
        middle = (start.timestamp() + (start + timedelta(days=1)).timestamp()) / 2
        return 0 if middle >= week_start else 1 if middle >= week_start - WEEK_S else 2

    # column header over the value column; the m hint sits at the left
    t.append("m: next measure".ljust(label_w + 1 + bar_w + 1), style="dim")
    t.append(f"{col:>{val_w}}\n", style="dim")

    prev_month = None
    look, _ = _model_look(split)
    for d, v in zip(days, vals):
        dt = datetime.strptime(d.date, "%Y-%m-%d")
        is_today = d is today
        is_max = v == mx and v > 0
        lab = f"{dt:%a %b %d}" if dt.month != prev_month else f"{dt:%a}     {dt:%d}"
        prev_month = dt.month
        row = len(t)
        t.append(f"{lab:<{label_w}} ", style="bold" if is_today else "dim")
        back = min(2, weeks_back(d))
        if v and back:
            t.append(_hatched_bar(v / mx, bar_w, HATCHES[back][0]), style=BAR_HUE)
        elif v:
            t.append(_bar(v / mx, bar_w), style=BAR_HUE_TODAY if is_today else BAR_HUE)
        else:
            t.append("·".ljust(bar_w), style="dim")
        # recessed values: only today and the window maximum carry full ink
        t.append(f"{shown(v):>{val_w}}", style="bold" if (is_today or is_max) else "dim")
        # the whole row answers the mouse, not only its bar: a small day's is a sliver
        tip = day_tip(d, key, label, scale, look) if v else None          # scale: limit use only
        if tip:
            t.stylize(Style(meta={"tip": tip}), row, len(t))
        t.append("\n")
    drawn = sorted({min(2, weeks_back(d)) for d, v in zip(days, vals) if v} - {0})
    if drawn:
        t.append(" · ".join(f"{HATCHES[b][0] * 2} {HATCHES[b][1]}" for b in drawn) + "\n", style="dim")

    if split:
        t.append("\n")
        t.append(f"output by model · {USAGE_DAYS} days\n", style="dim")
        t.append_text(model_split_text(split, width))
    cost = sum(d.cost_usd for d in days)
    if cost:
        t.append(f"logged cost ${cost:,.0f} · excludes today's sessions\n", style="dim")
    return t

def agent_fingerprint(inst: Instance) -> dict[str, tuple]:
    """What counts as a *material* update for a head's current-run subagents:
    a new agent, a status change, or a new message from the agent. Tool calls and
    archived agents are deliberately left out."""
    fp: dict[str, tuple] = {}
    for a in inst.agents:
        if a.archived:
            continue
        text = a.transcript.last_text if a.transcript else ""
        fp[a.agent_id] = (a.status, text[:300])
    if inst.status == "shell":            # waiting on its own command: a new one's row is news
        fp["shells"] = tuple(s.pid for s in shell_rows(inst.own_shells, time.time()))
    return fp


def grange_samples_text(pattern: str, width: int = 0) -> Text:
    """The line under a pattern in the settings: strings it matches, as many whole ones as
    fit in width terminal cells (0: all of them) so none is broken across lines, or why
    the pattern can't be used."""
    problem = grange.check(pattern)
    if problem:
        return Text(f"not a valid pattern: {problem}", style=RED)
    found = grange.samples(pattern)
    if found is None:
        return Text("took too long to try (it backtracks badly), so no examples; "
                    "a name that slow to check is not reported", style=YELLOW)
    if not found:
        return Text("no short example could be drawn from this pattern", style="dim")
    t = Text("matches names containing, e.g.  ", style="dim")
    shown = 0
    for sample in found:
        label = sample or "(nothing)"
        sep = "  ·  " if shown else ""
        if width and t.cell_len + cell_len(sep + label) > width:
            continue                    # cells, not characters: 世 takes two; a shorter one may fit
        t.append(sep, style="dim")
        t.append(label, style="bold" if sample else "dim italic")
        shown += 1
    if not shown:
        return Text("its examples are too wide to show at this width", style="dim")
    return t


class SampleLine(Widget):
    """What a pattern matches, laid out for the width it has; or a note in its place."""
    DEFAULT_CSS = "SampleLine { height: auto; padding: 0 0 0 5; }"

    def __init__(self, pattern: str = "", note: Text | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.pattern, self.note = pattern, note

    def show(self, pattern: str = "", note: Text | None = None) -> None:
        self.pattern, self.note = pattern, note
        self.refresh(layout=True)

    def render(self) -> Text:
        return self.note if self.note is not None else grange_samples_text(self.pattern, self.content_size.width)


class SettingsScreen(Screen):
    """Full-screen settings. Changes apply immediately and are saved to disk."""
    BINDINGS = [
        Binding("escape", "close", "Back"),
        Binding("s", "close", "Back"),
        Binding("q", "close", "Back"),
    ]
    DEFAULT_CSS = """
    SettingsScreen { align: center top; }
    #settings-scroll { align-horizontal: center; }
    #settings { width: 90; max-width: 100%; height: auto; margin: 1 2; padding: 1 2;
                border: round $primary; }
    #settings .title { text-style: bold; margin-bottom: 1; }
    #settings .row { height: 3; }
    #settings .row Label { width: 1fr; padding: 1 1 0 0; }
    #settings .section { margin-top: 1; text-style: bold; color: $text-muted; }
    #settings RadioSet { border: none; padding: 0; }
    #settings .hint { color: $text-muted; margin-top: 1; }
    #grange-list { height: auto; }
    #settings .grange-row { height: 3; }
    #settings .grange-row RadioButton { width: 1fr; }
    #grange-add-row { height: 3; margin-top: 1; }
    #grange-add-row Input { width: 1fr; }
    #settings #grange-owner, #settings #grange-lead, #settings #grange-passphrase { width: 26; }
    #settings #grange-key-file { width: 52; }
    #settings #grange-host { width: 30; }
    #settings #grange-port { width: 11; }
    #settings #grange-status { margin-bottom: 1; }
    #grange-fingerprint { height: auto; margin-bottom: 1; }
    #grange-fingerprint Button { margin-top: 1; }
    #grange-confirmed { height: auto; margin-bottom: 1; }
    """

    PREVIEW_HINT = Text("What a new pattern matches shows here as you type it.", style="dim")
    SETTLE_S = 1.0          # how long nothing here is clicked once a fingerprint has gone or changed (_settle)

    def __init__(self, settings: Settings, on_change) -> None:
        super().__init__()
        self.settings = settings
        self.on_change = on_change
        self._owner_note: Text | None = None
        self._place_note: Text | None = None         # why the grange's address or port typed was not saved
        self._lead_note: Text | None = None          # why the lead agent id typed was not saved
        self._entry_gave = ""                        # the lead agent id filled in from the key's entry file
        self._key_note: Text | None = None           # why the key file's place typed was not saved
        self._pass_note: Text | None = None          # how the passphrase typed went
        self._pass_note_timer = None
        self._fingerprint: tuple | None = None       # (where, shown, held) as the panel shows them now
        self._confirmed: tuple | None = None         # (where, held) of the one confirmed, likewise
        self._settled_at = float("-inf")             # when it last went from the panel or changed (monotonic)
        self._settle_timer = None                    # gives the mouse back after that

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="settings-scroll"), Vertical(id="settings"):
            yield Static("Settings", classes="title")
            with Horizontal(classes="row"):
                yield Label("Show status text in rows  (state word and age; the triangle color says the same)")
                yield Switch(value=self.settings.show_status_text, id="show_status_text")
            with Horizontal(classes="row"):
                yield Label("Usage graph open at launch  (u toggles it any time)")
                yield Switch(value=self.settings.show_usage, id="show_usage")
            with Horizontal(classes="row"):
                yield Label("Project graph open at launch  (p toggles it any time)")
                yield Switch(value=self.settings.show_projects, id="show_projects")
            with Horizontal(classes="row"):
                yield Label(f"Align activity text  (pad names to a {self.settings.name_column_width}-column field)")
                yield Switch(value=self.settings.align_columns, id="align_columns")
            with Horizontal(classes="row"):
                yield Label("Plan limits in the usage panel  (what /usage shows; "
                            f"{desktop.current().sign_in_words})")
                yield Switch(value=self.settings.show_limits, id="show_limits")
            with Horizontal(classes="row"):
                yield Label("Expiring pane  (the sessions Claude Code deletes next, each with a keep button; "
                            "it hides itself in a short window)")
                yield Switch(value=self.settings.show_expiring, id="show_expiring")
            yield Static("Ordering  (applies now and at launch)", classes="section")
            with RadioSet(id="ordering"):
                for o in ORDERINGS:
                    yield RadioButton(f"{o.name}  —  {o.description}", value=(o.name == self.settings.ordering))
            yield Static("Report to agent-grange", classes="section")
            with Horizontal(classes="row"):
                yield Label("Send the sessions below to agent-grange  (g turns it on and off)")
                yield Switch(value=self.settings.grange_report, id="grange_report")
            with Horizontal(classes="row"):
                yield Label("Its address and port  (Enter saves each)")
                yield Input(value=self.settings.grange_host, max_length=address.NAME_MOST + 2, id="grange-host",
                            placeholder=grange.HOST)
                yield Input(value=str(self.settings.grange_port), max_length=5, restrict=r"[0-9]*",
                            id="grange-port", placeholder=str(grange.DEFAULT_PORT))
            with Horizontal(classes="row"):
                yield Label("Your GitHub login, sent as their owner  (Enter saves it)")
                gh = getattr(self.app, "_gh_login", "")
                yield Input(value=self.settings.grange_owner, max_length=39, id="grange-owner",
                            placeholder=f"{gh}, from gh" if gh else "your GitHub login")
            here = desktop.current()
            with Horizontal(classes="row"):
                yield Label(f"{here.this_machine[:1].upper()}{here.this_machine[1:]}'s lead agent id, the name "
                            "your key was made for  (Enter saves it)")
                yield Input(value=self.settings.grange_lead_agent, max_length=56, id="grange-lead",
                            placeholder="from your group's super user")
            with Horizontal(classes="row"):
                yield Label("Its key file  (Enter saves it)")
                yield Input(value=self._key_file_shown(), max_length=1024, id="grange-key-file",
                            placeholder="found by the lead agent id")
            with Horizontal(classes="row"):
                yield Label("The key file's passphrase  " +
                            (f"(Enter keeps it in {here.secret_store})" if here.secret_store else
                             "(Enter; held until agent-farm quits, as nothing here keeps it)"))
                yield Input(password=True, max_length=1024, id="grange-passphrase")
            yield StillText("", id="grange-status")
            with Vertical(id="grange-fingerprint") as fingerprint:
                fingerprint.display = False                  # until a grange shows one it is not held to
                yield StillText("", id="grange-fingerprint-words")
                yield Button("They are the same: confirm it", id="grange-confirm")
                yield Button("Forget the old one", id="grange-forget")
            with Vertical(id="grange-confirmed") as confirmed:
                confirmed.display = False                    # until one is
                yield StillText("", id="grange-confirmed-words")
                yield Button("Forget it", id="grange-forget-confirmed")
            yield Static(f"Only each session's name and state leave {desktop.current().this_machine}, "
                         "with your login as their owner. "
                         "A session is sent when its name matches a pattern that is on; a pattern matches "
                         "anywhere in the name unless anchored with ^ or $.")
            yield Vertical(*self._pattern_rows(), id="grange-list")
            with Horizontal(id="grange-add-row"):
                yield Input(placeholder="Add a pattern (a Python regular expression); Enter adds it",
                            max_length=grange.PATTERN_MAX, id="grange-new")
                yield Button("Add", id="grange-add")
            yield SampleLine(note=self.PREVIEW_HINT, id="grange-preview")
            yield Static(f"Saved to {Settings.path().name} as you change them · esc returns to the monitor",
                         classes="hint")
        yield Footer()

    def on_mount(self) -> None:
        self._show_grange_status()
        self.set_interval(1.0, self._show_grange_status)     # "accepted 4 s ago" moves with the clock

    def _show_grange_status(self) -> None:
        """How reporting is going, or why the login typed wasn't saved until it is changed."""
        if not getattr(self.app, "in_sight", True):
            return
        try:
            line = self.query_one("#grange-status", Static)
        except NoMatches:                      # closing: esc left the login field mid-edit
            return
        words = getattr(self.app, "grange_words", None)
        said = (self._place_note or self._owner_note or self._lead_note or self._key_note or self._pass_note
                or Text(words() if words else "", style="dim"))
        more = [*self._entry_words(), *self._place_words()]
        line.update(Text("\n").join([said, *(Text(words, style="dim") for words in more)]))
        self._show_fingerprint()

    def _show_fingerprint(self) -> None:
        """The fingerprint of a grange that is not held to it, under the status line, for the
        person here to compare and confirm; or both, when it shows another than the one
        confirmed. What the buttons act on is what is drawn. One to confirm does not change
        under the eyes comparing it, since nothing more is asked of that grange meanwhile
        (_grange_tick); one that is not the confirmed one goes by itself when the grange that
        was confirmed is back."""
        try:                                   # what is in a box is there a moment after the box, and
            box, line = self.query_one("#grange-fingerprint"), self.query_one("#grange-fingerprint-words", StillText)
            confirm, forget = self.query_one("#grange-confirm"), self.query_one("#grange-forget")
        except NoMatches:                      # gone before it: this is opening or closing, as an answer comes
            return
        asked = getattr(self.app, "grange_fingerprint", None)
        was, self._fingerprint = self._fingerprint, asked() if asked is not None else None
        found = self._fingerprint
        if was is not None and found != was:
            self._settle()
        box.display = found is not None
        self._show_confirmed()
        if found is None:
            return
        (host, port), shown, held = found
        here = address.is_here(host)                # which a grange elsewhere is as well, at the end of a tunnel
        computer = desktop.current().this_machine
        the_grange = "T" + grange.the_grange(port, host)[1:]     # capitalize() has the rest in small letters
        t = Text()
        if held:
            t.append(f"{the_grange} shows another fingerprint than the one you "
                     "confirmed.\n\n", style=RED)
            t.append(f"confirmed  {held}\nshows now  {shown}\n\n")
            t.append("Either it has a new key or something else answers there, and agent-farm cannot tell which. "
                     f"Nothing is sent. It looks again every {grange.RETRY_S:g} s, and reports again once the "
                     "confirmed one is back. If " +
                     ("you know that the key is new (after make new-tls-key, or when the grange's volume was lost), "
                      "or its user says so of a grange that a tunnel brings here" if here else
                      "the grange's user says that the key is new") +
                     ", forget the old one, and the new one is shown here for you to confirm.")
        else:
            t.append(f"{the_grange} shows this fingerprint, and nobody has confirmed "
                     "it yet:\n\n", style=YELLOW)
            t.append(f"{shown}\n\n")
            sent = ("the grange's user sent you, by a way nobody on the network can change: in person, by voice, "
                    "or in a message you both trust.")
            t.append("Compare it with the TLS key " +
                     (f"that make up prints in agent-grange on {computer} (make info prints it again). If a tunnel "
                      f"brings a grange on another computer here, compare it with the one {sent}" if here else sent) +
                     " Once you confirm it, agent-farm sends to that grange, refuses any other at its address, "
                     "and does not ask again.")
        line.update(t)
        confirm.display, forget.display = not held, bool(held)

    def _show_confirmed(self) -> None:
        """The fingerprint confirmed for the grange in use, and the button that forgets it: the
        way back from having confirmed the wrong one, which whatever answers there goes on
        showing. Not while there is another to see to, which has it beside the other."""
        try:
            box, line = self.query_one("#grange-confirmed"), self.query_one("#grange-confirmed-words", StillText)
        except NoMatches:                      # as in _show_fingerprint
            return
        kept = getattr(self.app, "grange_confirmed", None)
        was, self._confirmed = self._confirmed, kept() if kept is not None else None
        if was is not None and self._confirmed != was:
            self._settle()
        box.display = self._confirmed is not None
        if self._confirmed is not None and self._confirmed != was:
            (host, port), held = self._confirmed
            line.update(Text(f"The fingerprint you confirmed for {grange.the_grange(port, host)}:\n{held}", style="dim"))

    def _entry_words(self) -> list[str]:
        """What the status line says, under how reporting goes, of the key's entry file: that
        the lead agent id above was filled in from it, while that is still the id; and that
        it gives another group than the settings do, since the sessions then go to a group
        that nothing else on this screen names. An entry file that only agrees with the
        settings is not spoken of."""
        out = []
        if self._entry_gave and self._entry_gave == self.settings.grange_lead_agent:
            out.append(f"The lead agent id {self._entry_gave} is from the entry file beside the key file.")
        lead = getattr(self.app, "grange_lead", None)
        if lead is not None and lead.group != self.settings.grange_group:
            out.append(f"The key's entry file says it is a key for the group {lead.group}, so the sessions go there.")
        return out

    def _place_words(self) -> list[str]:
        """What the status line says under how reporting goes, about where the grange is: that
        the environment named one as agent-farm started, since the fields then hold another
        than the one it started with."""
        out = []
        host, port = getattr(self.app, "grange_env", (None, None))
        if host or port:
            named = address.written(host, port) if host and port else host or f":{port}"
            out.append(f"{GRANGE_ENV} names {named}: agent-farm starts with that, over what is saved here.")
        return out

    def _commit_place(self, box: Input) -> None:
        """The grange's address, or its port, as typed: saved on Enter or on leaving the field,
        like the login. An emptied field is the usual one again. What is no address, or no
        port, is not saved, and the status line says why. One that changes is where the lists
        go from then on, whatever the environment named as agent-farm started: it is the
        newest word. One left as it was changes nothing, so going through the fields with
        tab does not take a run away from the grange the environment gave it."""
        s, typed = self.settings, box.value.strip()
        self._place_note = None
        if box.id == "grange-host":
            host = address.host_of(typed) if typed else grange.HOST
            if host is None:
                self._place_note = Text(f"{typed[:40]!r} is not an address ({address.ADDRESS_WORDS} is one), "
                                        "so it was not saved.", style=RED)
            else:
                box.value = host                     # as it is kept: a name in lower case, no brackets
            changed = host is not None and host != s.grange_host
            s.grange_host = host if changed else s.grange_host
        else:
            port = address.port_of(typed) if typed else grange.DEFAULT_PORT
            if port is None:
                self._place_note = Text(f"{typed[:40]!r} is not a port ({address.PORT_WORDS} is one), "
                                        "so it was not saved.", style=RED)
            else:
                box.value = str(port)
            changed = port is not None and port != s.grange_port
            s.grange_port = port if changed else s.grange_port
        if changed:
            goes = getattr(self.app, "grange_goes_to", None)
            if goes is not None:
                goes(s.grange_host, s.grange_port)
            self._changed()
        self._show_grange_status()

    def _commit_owner(self) -> None:
        """The login field's value becomes the owner once Enter or leaving the field says it is
        done, never while it is typed: a half-typed login would reach the boards."""
        try:
            login = self.query_one("#grange-owner", Input).value.strip()
        except NoMatches:                      # closing
            return
        self._owner_note = None
        if login and not grange.LOGIN.fullmatch(login):
            self._owner_note = Text(f"{login!r} is not a GitHub login (letters, digits and single "
                                    "hyphens or underscores, at most 39), so it was not saved.", style=RED)
        elif login != self.settings.grange_owner:
            self.settings.grange_owner = login
            self._changed()
        self._show_grange_status()

    def _commit_lead(self) -> None:
        """The lead agent id typed becomes the one statements are signed under, on Enter or on
        leaving the field, as the login does; one that is no id is not saved, and says why."""
        try:
            name = self.query_one("#grange-lead", Input).value.strip()
        except NoMatches:                      # closing
            return
        self._lead_note = None
        if name and not grange_key.ID.fullmatch(name):
            self._lead_note = Text(f"{name!r} is not a lead agent id ({grange_key.ID_WORDS}), "
                                   "so it was not saved.", style=RED)
        elif name != self.settings.grange_lead_agent:
            self.settings.grange_lead_agent = name
            self._changed()
            self._say_passphrase(None)                  # how one went was said of the id before
            if not self.settings.grange_key_file:       # no file is named: the field follows the id
                self.query_one("#grange-key-file", Input).value = self._usual_key_file()
        self._show_grange_status()

    def _usual_key_file(self) -> str:
        """Where the key file is looked for when the settings name none, as the field shows it:
        where make new-key leaves one for this lead agent. "" until there is a lead agent id."""
        s = self.settings
        if not s.grange_lead_agent:
            return ""
        return grange.shown_path(grange_key.key_file(s.grange_group, s.grange_lead_agent))

    def _key_file_shown(self) -> str:
        return self.settings.grange_key_file or self._usual_key_file()

    def _commit_key_file(self) -> None:
        """The key file's place typed becomes where the key is opened from, on Enter or on
        leaving the field, as the id above it does. The field starts out with the usual place
        for the lead agent id; that place, or nothing at all, is saved as no name, so that it
        goes on following the id. A path that begins at neither / nor ~ is not saved: it would
        be looked for from wherever agent-farm happened to be started."""
        try:
            box = self.query_one("#grange-key-file", Input)
        except NoMatches:                      # closing
            return
        s, typed = self.settings, box.value.strip()
        self._key_note = None
        if typed and not typed.startswith(("/", "~")):
            self._key_note = Text(f"{typed!r} is not a whole path (one begins with / or ~), "
                                  "so it was not saved.", style=RED)
        else:
            usual = grange_key.key_file(s.grange_group, s.grange_lead_agent) if s.grange_lead_agent else None
            named = typed
            if usual is not None and grange_key.key_file(s.grange_group, s.grange_lead_agent, typed) == usual:
                named = ""
            if named != s.grange_key_file:
                s.grange_key_file = named
                self._changed()
                self._say_passphrase(None)              # how one went was said of the file before
            if not named:
                box.value = self._usual_key_file()
            elif not s.grange_lead_agent:               # the entry files beside it may say whose key it is
                find = getattr(self.app, "find_grange_lead", None)
                if find is not None:
                    find(named)
        self._show_grange_status()

    def lead_found(self, named: str, who: str) -> None:
        """The app's answer to a key file named while no lead agent id was given: the id that
        the entry files beside it give (grange_key.named_by). It is filled in and saved as if
        typed, and the status says where it came from (_entry_words). Not when an id has been
        given since, or another file named: the answer is about the file as it was asked."""
        s = self.settings
        try:
            box = self.query_one("#grange-lead", Input)
        except NoMatches:                      # closing
            return
        if s.grange_lead_agent or s.grange_key_file != named or box.value.strip():
            return
        s.grange_lead_agent = self._entry_gave = who
        box.value = who
        self._changed()
        self._lead_note = None
        self._show_grange_status()

    def _commit_passphrase(self) -> None:
        """Enter in the passphrase field: the key file is tried with what was typed, off this
        thread, and passphrase_tried() hears how it went. Only Enter does it, never leaving
        the field: a passphrase half typed is not one to try."""
        box = self.query_one("#grange-passphrase", Input)
        typed = box.value
        if not typed:
            return
        if not self.settings.grange_lead_agent:
            self._say_passphrase(Text("Give the lead agent id first: the key file is found by it, and "
                                      "the passphrase is kept under it.", style=RED))
            return
        self._say_passphrase(Text("Trying the key file with it…", style="dim"))
        self.app.try_grange_passphrase(typed)

    def _say_passphrase(self, note: Text | None, for_s: float = 0) -> None:
        """Show how the passphrase went in the status line; for_s seconds, or until it is typed
        again, or until the key is looked for elsewhere (another lead agent id, another file):
        the words are about the file it was tried on, and the app drops the answer of a try
        that is still out then, so nothing else would take "Trying…" down."""
        if self._pass_note_timer is not None:
            self._pass_note_timer.stop()
            self._pass_note_timer = None
        self._pass_note = note
        if note is not None and for_s:
            self._pass_note_timer = self.set_timer(for_s, lambda: self._say_passphrase(None))
        self._show_grange_status()

    def passphrase_tried(self, opened: bool, words: str) -> None:
        """The app's answer to _commit_passphrase. One that opened the key is not left on
        screen: the field is cleared, and the line says where it is kept."""
        try:
            box = self.query_one("#grange-passphrase", Input)
        except NoMatches:                      # closing
            return
        if opened:
            box.value = ""
            self._say_passphrase(Text(words, style=GREEN), for_s=8)
        else:
            self._say_passphrase(Text(words, style=RED))

    def on_input_blurred(self, event: Input.Blurred) -> None:
        # The window going behind another takes the focus from the field as well, and Textual
        # puts it back when the window is in front again. That is not leaving the field: what
        # is typed so far may be half a login or half an id, and saving it would send as it.
        if not self.app.app_focus or event.input.has_focus:
            return
        if event.input.id == "grange-owner":
            self._commit_owner()
        elif event.input.id in ("grange-host", "grange-port"):
            self._commit_place(event.input)
        elif event.input.id == "grange-lead":
            self._commit_lead()
        elif event.input.id == "grange-key-file":
            self._commit_key_file()

    def _pattern_rows(self) -> list[Widget]:
        """One row per pattern, its on/off button first, with strings it matches beneath."""
        entries = self.settings.grange_patterns
        if not entries:
            return [SampleLine(note=Text("No patterns yet, so no session is reported.", style="dim"))]
        rows: list[Widget] = []
        for i, e in enumerate(entries):
            rows.append(Horizontal(RadioButton(Text(e["pattern"]), value=e["enabled"], id=f"grange-on-{i}"),
                                   Button("Remove", id=f"grange-rm-{i}"), classes="grange-row"))
            rows.append(SampleLine(e["pattern"]))
        return rows

    async def _show_patterns(self) -> None:
        box = self.query_one("#grange-list", Vertical)
        await box.remove_children()
        await box.mount_all(self._pattern_rows())

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "grange-owner" and self._owner_note is not None:
            self._owner_note = None                # being fixed
            self._show_grange_status()
        if event.input.id in ("grange-host", "grange-port") and self._place_note is not None:
            self._place_note = None
            self._show_grange_status()
        if event.input.id == "grange-lead" and self._lead_note is not None:
            self._lead_note = None
            self._show_grange_status()
        if event.input.id == "grange-key-file" and self._key_note is not None:
            self._key_note = None
            self._show_grange_status()
        if event.input.id == "grange-passphrase" and self._pass_note is not None and event.value:
            self._say_passphrase(None)             # typing another
        if event.input.id == "grange-new":
            preview = self.query_one("#grange-preview", SampleLine)
            preview.show(event.value) if event.value else preview.show(note=self.PREVIEW_HINT)

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "grange-new":
            await self._add_pattern()
        elif event.input.id == "grange-owner":
            self._commit_owner()
        elif event.input.id in ("grange-host", "grange-port"):
            self._commit_place(event.input)
        elif event.input.id == "grange-lead":
            self._commit_lead()
        elif event.input.id == "grange-key-file":
            self._commit_key_file()
        elif event.input.id == "grange-passphrase":
            self._commit_passphrase()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if time.monotonic() - self._settled_at < self.SETTLE_S:
            return
        bid = event.button.id or ""
        if bid == "grange-add":
            await self._add_pattern()
        elif bid in ("grange-confirm", "grange-forget"):
            if self._fingerprint is not None:
                self.app.grange_fingerprint_settled(*self._fingerprint)
                self._changed()
                self._show_grange_status()
        elif bid == "grange-forget-confirmed":
            if self._confirmed is not None:
                self.app.grange_forget(*self._confirmed)
                self._changed()
                self._show_grange_status()
        elif bid.startswith("grange-rm-"):
            del self.settings.grange_patterns[int(bid.removeprefix("grange-rm-"))]
            self._changed()
            await self._show_patterns()

    def _settle(self) -> None:
        """A fingerprint went from the panel, or another took its place, and what is under the
        pointer moves: after Forget the new one comes up with a button of its own, and the
        patterns below slide up, each with one that sends more sessions. The second click of a
        double click is meant for none of them, nor is one that was on its way when the
        confirmed grange came back. So for SETTLE_S the panel takes the mouse for itself, and
        no button here does anything. The app gives the mouse back, since this screen may be
        closed by then."""
        self._settled_at = time.monotonic()
        panel = self.query_one("#settings")
        panel.capture_mouse()
        if self._settle_timer is not None:          # of a change less than SETTLE_S ago: too early for this one
            self._settle_timer.stop()
        self._settle_timer = self.app.set_timer(self.SETTLE_S, panel.release_mouse)

    def on_radio_button_changed(self, event: RadioButton.Changed) -> None:
        bid = event.radio_button.id or ""
        if bid.startswith("grange-on-"):
            self.settings.grange_patterns[int(bid.removeprefix("grange-on-"))]["enabled"] = event.value
            self._changed()

    async def _add_pattern(self) -> None:
        box = self.query_one("#grange-new", Input)
        pattern = box.value
        problem = grange.check(pattern)
        if problem is None and any(e["pattern"] == pattern for e in self.settings.grange_patterns):
            problem = "it is already in the list"
        if problem:
            self.query_one("#grange-preview", SampleLine).show(note=Text(f"not added: {problem}", style=RED))
            return
        self.settings.grange_patterns.append({"pattern": pattern, "enabled": True})
        self._changed()
        box.value = ""                         # the preview goes back to its hint
        await self._show_patterns()

    def on_switch_changed(self, event: Switch.Changed) -> None:
        if event.switch.id == "show_status_text":
            self.settings.show_status_text = event.value
        elif event.switch.id == "show_usage":
            self.settings.show_usage = event.value
        elif event.switch.id == "show_projects":
            self.settings.show_projects = event.value
        elif event.switch.id == "align_columns":
            self.settings.align_columns = event.value
        elif event.switch.id == "show_limits":
            self.settings.show_limits = event.value
        elif event.switch.id == "show_expiring":
            self.settings.show_expiring = event.value
        elif event.switch.id == "grange_report":
            self.settings.grange_report = event.value
        self._changed()
        self._show_grange_status()

    def on_radio_set_changed(self, event: RadioSet.Changed) -> None:
        self.settings.ordering = ORDERINGS[event.index].name
        self._changed()

    def _changed(self) -> None:
        self.settings.save()
        log.info("settings changed: %s", self.settings)
        self.on_change()

    def action_close(self) -> None:
        self.app.pop_screen()


class WheelScroll(VerticalScroll, can_focus=False):
    """The wheel scrolls it; tab goes past it, so focus stays with the lists."""


class Divider(Widget):
    """The line between the columns. Dragging it with the left button sets the usage column's
    width: the app sizes the column on each move and keeps the width once the button is up."""

    ALLOW_SELECT = False        # a press here starts a drag, not a text selection across the panels

    class Dragged(Message):
        def __init__(self, screen_x: int, done: bool) -> None:
            super().__init__()
            self.screen_x, self.done = screen_x, done

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._dragging = False
        self._last_x = 0

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button == 1:
            self._dragging, self._last_x = True, event.screen_x
            self.capture_mouse()
            self.add_class("-dragging")
            event.stop()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if self._dragging:
            self._last_x = event.screen_x
            self.post_message(self.Dragged(event.screen_x, done=False))
            event.stop()

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if self._dragging:
            self._last_x = event.screen_x
            self.release_mouse()                    # and on_mouse_release ends the drag
            event.stop()

    def on_mouse_release(self, event: events.MouseRelease) -> None:
        """The capture ended, by the button coming up or by anything else taking it."""
        if self._dragging:
            self._dragging = False
            self.remove_class("-dragging")
            self.post_message(self.Dragged(self._last_x, done=True))


# What the app's own window presses when nobody can see it any more (minimized, hidden, wholly
# behind others, on another desktop, on a screen that is off) and when it can be seen again:
# tellSight in the Mac's AppDelegate.swift, tell_sight in linux/agent_farm.py. Keys, because keys
# are what a terminal can send a program, and these two because no keyboard has them. Any other
# terminal, iTerm2 say, sends neither, and there the monitor always draws.
OUT_OF_SIGHT, IN_SIGHT = "f34", "f35"


class AgentFarm(App):
    TITLE = "agent-farm"        # names exported screenshots (SVG title, file name); the window title is title_for's
    TELL_S = 12                 # how long the notice of a fingerprint to see to stays (_tell_of_fingerprint)
    CSS = """
    Screen { layout: vertical; }
    #body { height: 1fr; }
    #left { width: 1fr; height: 1fr; }
    #fleet { height: 1; padding: 0 1; }
    #tree { width: 1fr; height: 1fr; border: none; padding: 0 1; scrollbar-size-horizontal: 0; }
    /* The selected row keeps its colors (AgentTree.render_label), so the bar is a dark navy
       they all read on, not Textual's bright blue with its own text color. */
    #tree > .tree--cursor { background: #18283a; text-style: bold; }
    #tree:focus > .tree--cursor { background: #1f3b5c; text-style: bold; }
    #usage { height: 1fr; }                     /* its width is the setting, held to the window */
    #usage.hidden { display: none; }
    /* The pointer goes out as OSC 22; the Mac app shows it, and other terminals may. */
    Divider { width: 1; height: 1fr; border-left: solid $primary-darken-2; pointer: ew-resize; }
    Divider:hover, Divider.-dragging { border-left: solid $primary-lighten-2; }
    Divider.hidden { display: none; }
    /* The gutter stands in for the body's right padding, so a scrollbar never moves the text. */
    #charts { height: auto; }                   /* _line_up sets it so the usage graph meets the detail pane */
    #farm { padding: 0 1; }
    #grange-chart { padding: 0 1; }
    #grange-chart.hidden { display: none; }
    #projects { height: auto; padding: 0 1; border-top: solid $primary-darken-2; }
    #projects.hidden { display: none; }
    #usage-scroll { height: 1fr; border-top: solid $primary-darken-2;
                    scrollbar-gutter: stable; scrollbar-size-vertical: 1; }
    #usage-scroll.hidden { display: none; }
    #usage-body { height: auto; padding: 0 0 0 1; }
    #detail { height: 40%; min-height: 8; border-top: solid $primary-darken-2;    /* _line_up sets it */
              scrollbar-gutter: stable; scrollbar-size-vertical: 1; }
    #detail-body { height: auto; padding: 0 0 0 1; }
    #detail.hidden { display: none; }
    #expiring { padding: 0 1; border-top: solid $primary-darken-2; }
    #expiring.hidden { display: none; }
    """
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("o", "focus_tab", "Open"),         # o for open, as in the other agent-* apps
        Binding("d", "toggle_detail", "Detail"),
        Binding("u", "toggle_usage", "Usage"),
        Binding("p", "toggle_projects", "Projects"),
        Binding("m", "cycle_metric", "Metric", show=False),   # documented in the usage panel itself
        Binding("s", "settings", "Settings"),
        Binding("g", "toggle_grange", "Grange"),
        Binding("r", "refresh_now", "Refresh"),
    ]

    def __init__(self, order_name: str | None = None, show_usage: bool | None = None,
                 settings: Settings | None = None):
        super().__init__()
        self.log_path = setup_logging()          # first, so a settings warning has somewhere to go
        self.settings = settings or Settings.load()
        try:
            self.ordering: Ordering = get_ordering(order_name or self.settings.ordering)
        except KeyError:
            self.ordering = get_ordering(DEFAULT_ORDERING)
        if show_usage is None:
            show_usage = self.settings.show_usage
        self.collector = Collector()
        self.usage = UsageScanner()
        self.expiry = ExpiryScanner()
        self.limits = PlanLimits()
        self.grange = grange.Reporter()           # when to push to agent-grange; see _grange_tick
        # The lead agent these sessions go under, with its key opened, or why it is not; and
        # which settings (group, id, key file) those two are about. See _grange_key_tick.
        self.grange_lead: grange.Lead | None = None
        self.grange_key_problem: grange_key.KeyProblem | None = None
        self._grange_key_for: tuple | None = None
        self._grange_key_busy = False             # the key file is being opened
        self._grange_key_again = 0.0              # when a file that was not there is looked for again
        self._grange_passphrase = ""              # typed this run; kept only here when no store keeps it
        self._grange_signer: grange.Lead | None = None   # who signed the statement that stands
        # The grange the lists go to, as (address, port): what the environment or the settings
        # name as agent-farm starts, and what the settings panel names from then on. And where
        # the statement that stands went, which is where it is taken back. What the environment
        # named is read once, here: the panel says it, and a value that names no grange is
        # logged the once.
        self.grange_env: tuple = grange_named()
        self.grange_at: tuple[str, int] = grange_place(self.settings, self.grange_env)
        self._grange_sent_to: tuple[str, int] | None = None
        self._grange_gone = False                 # the statement on the way out has been sent
        self._grange_on = False                   # reporting was on, with an owner and a lead agent id
        # The hash of the TLS key that the grange at grange_at showed and is not held to, "" when
        # it is held to its own or has not been asked. While there is one nothing is sent.
        self._grange_shown = ""
        self._grange_look_at = 0.0                # when one held to another key is looked at again (monotonic)
        self._grange_took_at = 0.0                # when a grange last took a list, which then stands LIFETIME_S
        self._grange_told_until = 0.0             # when the notice of a fingerprint to see to goes (monotonic)
        self._grange_untold = False               # it came or went with the window out of sight
        # When reporting was on and how the grange answered, for the band under agents at work.
        self.grange_history = grange.History(Settings.path().with_name("grange-history.json"))
        self._farm_bins: list[tuple[float, float]] | None = None    # the hours agents at work last drew
        self._gh_login = grange.gh_login()        # the owner when the settings name none
        self.usage_metric = 0
        # The usage graph shows when the setting or --usage says so, and `u` toggles it. The
        # project graph follows its setting and `p`. With both off the column collapses.
        self.usage_forced: bool = bool(show_usage)
        self.projects_forced: bool = self.settings.show_projects
        self._usage_width = 0
        self._cursor_pending = False
        self._agent_fp: dict[str, dict[str, tuple]] = {}   # head key -> subagent fingerprint
        self._strip_width = 0                               # agent strip column, recomputed per tick
        self._window_title: str | None = None               # last title sent to the terminal
        # Plan limits are fetched after work, not on a timer: _limits_worked latches any work seen
        # since the last fetch, and a fetch waits until LIMITS_POLL_S after the previous one.
        self._limits_worked = False
        self._working_now = False
        self._limits_last_try = float("-inf")              # _monotonic() of the last fetch started
        self._limits_drawn: tuple[float, bool] = (float("-inf"), False)   # (when, paused shown?) at last draw
        self.nodes: dict[str, TreeNode] = {}        # key -> node
        self.objects: dict[str, object] = {}        # key -> Instance | Agent
        self.detail_forced: bool | None = None      # None = auto by height
        self._detail_shows: object = None            # what the detail pane is about, kept scrolled
        self.last_snapshot_at = 0.0
        self.instances: list[Instance] = []
        self.in_sight = True                        # can anyone see the window, as far as it has said (see)
        logging.getLogger("agent_farm").addHandler(errors)
        log.info("monitor starting (pid %s)", os.getpid())

    def _handle_exception(self, error: Exception) -> None:
        """Textual swallows unhandled exceptions inside App.run(); it prints a traceback
        to the terminal and exits with return_code 1. Log it first so it survives."""
        log.error("unhandled exception in the UI, shutting down", exc_info=error)
        super()._handle_exception(error)

    # ---- layout -----------------------------------------------------------
    def compose(self) -> ComposeResult:
        with Horizontal(id="body"):
            with Vertical(id="left"):                   # the tree, what expires, the selected row
                yield StillText(Text("starting…", style="dim"), id="fleet")
                tree: Tree = AgentTree("Agent sessions", id="tree", look_lookup=self._look_for_key)
                tree.show_root = False
                tree.guide_depth = GUIDE_DEPTH
                yield tree
                expiring = ExpiringPane(id="expiring")
                expiring.styles.height = BOTTOM_ROWS
                yield expiring
                with WheelScroll(id="detail"):          # text longer than the pane scrolls
                    yield StillText("", id="detail-body")
            yield Divider(id="divider")
            with Vertical(id="usage"):                  # the two charts stay put; the usage graph scrolls below
                with Vertical(id="charts"):
                    farm = StillText("", id="farm")
                    farm.styles.height = FARM_ROWS      # a fixed height: the graphs below never jump
                    yield farm
                    band = StillText("", id="grange-chart", classes="hidden")
                    band.styles.height = GRANGE_ROWS
                    band.tooltip = GRANGE_TIP
                    yield band
                    yield TipText("", id="projects")
                with WheelScroll(id="usage-scroll"):
                    yield TipText("", id="usage-body")
        yield Footer()

    def on_mount(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGHUP):
            try:
                loop.add_signal_handler(sig, self.exit)
            except (NotImplementedError, RuntimeError):
                pass
        self.query_one("#tree", Tree).focus()
        self._apply_detail_visibility()
        self.call_after_refresh(self._line_up)          # the columns have their height once laid out
        self._set_window_title(WINDOW_TITLE)
        self.collector.start()
        self.render_usage()
        self.collect()
        self.scan_usage()
        self.scan_expiring()
        self.set_interval(REFRESH_S, self.collect)
        self.set_interval(USAGE_SCAN_S, self.scan_usage)
        self.set_interval(EXPIRY_SCAN_S, self.scan_expiring)
        self.set_interval(FARM_REDRAW_S, self.render_farm)
        self._tick_limits(force=True)          # later fetches follow the work seen in each snapshot

    def on_resize(self) -> None:
        # The app's size is still the old one while this runs, so lay out once it has moved on.
        self.call_after_refresh(self._apply_detail_visibility)

    def _set_window_title(self, title: str) -> None:
        driver = self._driver
        if driver is None or title == self._window_title:   # no escape on every tick
            return
        try:
            driver.write(title_sequence(title))
            self._window_title = title
        except Exception:                 # headless, or already out of application mode
            log.debug("window title not set", exc_info=True)

    def exit(self, *args, **kwargs) -> None:
        self._set_window_title("")        # an iTerm2 tab gets its own title back
        self._grange_goodbye()            # these sessions leave the boards now, not minutes on
        self.grange_history.flush()       # the last minute of the reports band
        super().exit(*args, **kwargs)

    def _grange_goodbye(self) -> None:
        """On the way out: an empty statement with a short life, so the boards drop this
        computer's sessions at once instead of showing them until the last statement expires.
        Only when one of ours stands, and only to a grange that has been taking them: it gets
        QUIT_LIMIT_S, and quitting never waits longer on a grange than that. One that has shown
        another key since is tried too, and is sent this only if the confirmed key is back. It
        is asked first what it holds, so each of the two calls gets half the time."""
        lead, r = self._grange_signer, self.grange
        strange = bool(self._grange_shown) and 0 <= time.time() - self._grange_took_at < grange.LIFETIME_S
        taking = r.reply is not None and r.reply.kind == "accepted" and lead is not None and lead.key_serial is not None
        if self._grange_gone or lead is None or not r.sent or not (taking or strange):
            return
        self._grange_gone = True
        host, port = self._grange_sent_to or self.grange_at     # where the statement stands
        try:
            grange.put_statement(port, lead, [], grange.FAREWELL_S, grange.QUIT_LIMIT_S / (1 if taking else 2),
                                 last=True, host=host, held=self._grange_held((host, port)))
            # `last`: a push that is out just now is not signed again past it
        except Exception:
            log.exception("the last statement to agent-grange failed")

    def _panel_open(self) -> bool:
        return self.usage_forced or self.projects_forced

    def _apply_detail_visibility(self) -> None:
        show = self.detail_forced if self.detail_forced is not None else self.size.height >= SHORT_ROWS
        self.query_one("#detail").set_class(not show, "hidden")
        show_u = self._panel_open()
        usage = self.query_one("#usage")
        usage.set_class(not show_u, "hidden")
        self.query_one("#divider", Divider).set_class(not show_u, "hidden")
        usage.styles.width = self._fit_usage_width(self.settings.usage_width)
        self.query_one("#usage-scroll").set_class(not self.usage_forced, "hidden")
        projects = self.query_one("#projects", Static)
        projects.set_class(not self.projects_forced, "hidden")
        if show_u and usage.size.width and usage.size.width != self._usage_width:
            self.render_usage()
        # The expiring pane follows its setting, and steps aside in a window too short to
        # leave the tree room.
        show_x = self.settings.show_expiring and self.size.height >= SHORT_ROWS + BOTTOM_ROWS
        pane = self.query_one("#expiring", ExpiringPane)
        if pane.has_class("hidden") == show_x:
            pane.set_class(not show_x, "hidden")
            if show_x:
                self.render_expiring()
            elif pane.has_focus:
                self.query_one("#tree", Tree).focus()
        self._line_up()

    def _line_up(self) -> None:
        """Start the usage graph on the row where the panes under the session list start: the
        expiring pane, or the detail pane when the expiring pane is hidden. One line then runs
        across the window, and the charts above it take the room that leaves. In a window too
        short for them the detail pane gives up rows, down to DETAIL_MIN_ROWS, to keep the line.
        With the detail pane or the usage graph hidden there is nothing to line up: the detail
        pane takes its 40% of the column and the charts their own height. (Lining up with the
        expiring pane alone would leave the usage graph its few rows.)"""
        try:
            body, detail = self.query_one("#body"), self.query_one("#detail")
            charts, projects = self.query_one("#charts"), self.query_one("#projects")
            expiring = self.query_one("#expiring")
        except NoMatches:
            return
        h = body.size.height
        if not h:                                      # not laid out yet; on_mount comes back
            return
        above = 0 if expiring.has_class("hidden") else BOTTOM_ROWS    # the expiring pane, over the detail pane
        detail_h = max(DETAIL_MIN_ROWS, h * 2 // 5)
        top = None
        if self.usage_forced and not detail.has_class("hidden"):
            need = FARM_ROWS + (projects.outer_size.height if self.projects_forced else 0)
            if not self.query_one("#grange-chart").has_class("hidden"):
                need += GRANGE_ROWS
            detail_h = max(DETAIL_MIN_ROWS, min(detail_h, h - above - need))
            top = h - detail_h - above
            if top < need:                             # too short even so: the charts keep their rows
                top = None
        detail.styles.height = detail_h                # a style set to what it is already is no refresh
        charts.styles.height = top if top is not None else "auto"

    # ---- out of sight -----------------------------------------------------
    async def on_event(self, event: events.Event) -> None:
        """The window's word on whether it can be seen stops here: to Textual it would be a key
        the user pressed, for whatever has the focus. Any other key, or a click, comes from
        someone who sees the window, whatever it said last."""
        if isinstance(event, events.Key) and event.key in (OUT_OF_SIGHT, IN_SIGHT):
            self.see(event.key == IN_SIGHT)
            return
        if isinstance(event, (events.Key, events.MouseDown)):
            self.see(True)
        await super().on_event(event)

    def see(self, in_sight: bool) -> None:
        """The window can be seen, or no longer can. Out of sight nothing is drawn, which is over
        half of the work a monitor left open does. The sessions, the usage and the limits are
        read as ever, agent-grange is told, and the title, which the Dock and the window lists
        show, is kept up. Back in sight it is all drawn at once."""
        if in_sight == self.in_sight:
            return
        self.in_sight = in_sight
        if not in_sight:
            self._grange_untold |= time.monotonic() < self._grange_told_until
            return
        if self._grange_untold and time.monotonic() >= self._grange_told_until:
            self._tell_of_fingerprint()
        if self.last_snapshot_at:
            self.apply_snapshot(list(self.instances))
        self.render_usage()
        self.render_expiring()
        if isinstance(self.screen, SettingsScreen):
            self.screen._show_grange_status()

    # ---- data -------------------------------------------------------------
    def _on_ui(self, fn, *args, **kwargs) -> None:
        """Run fn on the UI thread from a worker. A worker that finishes after q finds the
        app gone and call_from_thread raises "App is not running"; that is not an error."""
        try:
            self.call_from_thread(fn, *args, **kwargs)
        except RuntimeError as e:
            if "not running" not in str(e):
                raise
            log.debug("dropped a UI update after shutdown: %s", getattr(fn, "__name__", fn))

    @work(thread=True, exclusive=True, group="collect")
    def collect(self) -> None:
        try:
            snap = self.collector.snapshot()
        except Exception:        # keep the UI alive; details go to the log, not the screen
            log.exception("snapshot failed")
            self._on_ui(self._set_status, f"collector error — see {self.log_path}")
            return
        if snap is None:         # the previous tick is still running; this one skips its turn
            return
        try:
            self._on_ui(self.apply_snapshot, snap)
        except Exception:
            log.exception("apply_snapshot failed")

    @work(thread=True, exclusive=True, group="usage")
    def scan_usage(self) -> None:
        try:
            changed = self.usage.scan()
        except Exception:
            log.exception("usage scan failed")
            return
        if changed or not self._usage_width:
            self._on_ui(self.render_usage)

    @work(thread=True, exclusive=True, group="expiring")
    def scan_expiring(self) -> None:
        """Also on a timer while the pane is on: "expires today" and the chart move with the
        clock, and a kept session's green row goes after a minute."""
        if not self.settings.show_expiring:
            return
        try:
            self.expiry.scan()
        except Exception:
            log.exception("expiring scan failed")
            return
        self._on_ui(self.render_expiring)

    @work(thread=True, group="keep")
    def keep_session(self, entry: Expiring) -> None:
        try:
            self.expiry.keep(entry)
            self.expiry.scan()
        except Exception:
            log.exception("keep failed")
        self._on_ui(self.render_expiring)

    def render_expiring(self) -> None:
        if not self.in_sight:      # see() draws what is missed here, and in the others below
            return
        try:
            pane = self.query_one("#expiring", ExpiringPane)
        except NoMatches:          # the app is shutting down
            return
        pane.set_entries(self.expiry.entries(), self.expiry.period_days)
        if pane.has_focus:
            self._refresh_detail()

    def on_expiring_pane_highlighted(self, message: ExpiringPane.Highlighted) -> None:
        self._refresh_detail()

    def on_expiring_pane_keep(self, message: ExpiringPane.Keep) -> None:
        self.keep_session(message.entry)

    def _limits_polling(self) -> bool:
        """Will a fetch follow? Only once something has worked since the last one: the
        numbers cannot move while everyone is idle or waiting for input."""
        return self._limits_worked or self._working_now

    def _limits_on_snapshot(self, instances: list[Instance]) -> None:
        """Called with every snapshot (about once a second): remember any work, then fetch if
        it is due. Checking every snapshot instead of on a fixed timer means the first fetch
        after a pause comes as soon as work resumes, and a short burst between two checks
        is still counted."""
        self._working_now = fleet_working(instances)
        if self._working_now:
            self._limits_worked = True
        self._tick_limits()
        drawn_at, drawn_polling = self._limits_drawn
        if (self.is_running and self.settings.show_limits and self._panel_open() and
                (self._limits_polling() != drawn_polling or _monotonic() - drawn_at >= LIMITS_REDRAW_S)):
            self.render_usage()

    def _tick_limits(self, force: bool = False) -> None:
        """Fetch plan limits only when someone can see them (panel open, setting on), and then
        only when work happened since the last fetch and that fetch is LIMITS_POLL_S old.
        Opening the panel or turning the setting on fetches at once (force), so the block
        never starts empty."""
        if not (self.settings.show_limits and self._panel_open()):
            return
        due = self._limits_worked and _monotonic() - self._limits_last_try >= LIMITS_POLL_S
        if force or due:
            self._limits_last_try = _monotonic()
            self._limits_worked = False                     # the next snapshot re-arms it if work goes on
            self.fetch_limits()

    @work(thread=True, exclusive=True, group="limits")
    def fetch_limits(self) -> None:
        try:
            changed = self.limits.refresh()
        except Exception:
            log.exception("plan limits fetch failed")
            return
        if changed:
            self._on_ui(self.render_usage)

    def _usage_text_width(self) -> int:
        """Columns for text in the usage column: its width, less padding and the scroll gutter."""
        usage = self.query_one("#usage")
        return max(30, (usage.size.width or self._fit_usage_width(self.settings.usage_width)) - 2)

    def _fit_usage_width(self, width: int) -> int:
        """A usage column width held to the column's narrowest and to what leaves the session
        list its room. The divider takes the column between them."""
        return max(USAGE_MIN_W, min(width, self.size.width - 1 - LEFT_MIN_W))

    def on_divider_dragged(self, message: Divider.Dragged) -> None:
        """The usage column runs from just right of the divider to the window's edge. A
        narrower window later holds it back without forgetting the width set here."""
        self.settings.usage_width = self._fit_usage_width(self.size.width - 1 - message.screen_x)
        if message.done:
            self.settings.save()
        self.query_one("#usage").styles.width = self.settings.usage_width
        self.call_after_refresh(self._apply_detail_visibility)     # redraws the text once laid out

    def render_usage(self) -> None:
        if not self.in_sight:
            return
        try:
            usage = self.query_one("#usage")
            body = self.query_one("#usage-body", Static)
            projects = self.query_one("#projects", Static)
        except NoMatches:
            return
        width = self._usage_text_width()
        self._usage_width = usage.size.width
        self._limits_drawn = (_monotonic(), self._limits_polling())
        if self.usage_forced:
            body.update(usage_text(self.usage, self.usage_metric, width,
                                   self.limits.report(), self.settings.show_limits, self._limits_polling()))
        if self.projects_forced:
            projects.update(projects_text(self.usage, self.limits.report(), self.settings.show_limits, width))
            self.call_after_refresh(self._line_up)     # its height once laid out
        self.render_farm()

    def render_farm(self) -> None:
        """The agents-at-work chart. Also on a timer: the current hour fills in and the
        hours shift along even when no transcript changes."""
        if not self.in_sight:
            return
        try:
            usage = self.query_one("#usage")
            farm = self.query_one("#farm", Static)
        except NoMatches:
            return
        if usage.has_class("hidden") or not self.usage.scanned_once:
            return
        # A background command whose shell is still running keeps its agent at work up to now.
        live = {i.session_id: [s.started for s in i.shells] for i in self.instances if i.alive and i.shells}
        self._farm_bins = self.usage.activity(live_shells=live)
        farm.update(activity_text(self._farm_bins, self._usage_text_width()))
        self.render_grange()

    def render_grange(self) -> None:
        """The reports-to-agent-grange band under agents at work, on the same hours; shown only
        while reporting is on and something was reported in them."""
        if not self.in_sight:
            return
        try:
            band = self.query_one("#grange-chart", Static)
        except NoMatches:
            return
        if self._farm_bins is None:
            return
        now = time.time()
        starts = [a for a, _ in self._farm_bins]
        hours = grange_hours(self.grange_history.spans, starts, now)
        show = self.settings.grange_report and any(on > 0 for on, _ in hours)
        if show:
            _, _, gut = _activity_scale([v for _, v in self._farm_bins])
            band.update(grange_text(hours, starts, gut, self._grange_now(), self._usage_text_width()))
        if band.has_class("hidden") == show:
            band.set_class(not show, "hidden")
            self.call_after_refresh(self._line_up)     # the charts take its rows, or give them back

    def _grange_now(self) -> tuple[str, str]:
        """The band's `now`: the sessions in the last list the grange took, or why none went."""
        r = self.grange.reply
        if not self.grange_owner():
            return "no login", YELLOW
        if not self.settings.grange_lead_agent:
            return "no lead agent id", YELLOW
        if self.grange_key_problem is not None:
            kind = self.grange_key_problem.kind
            return ("no key file" if kind == "missing" else
                    "passphrase needed" if kind in ("locked", "wrong passphrase") else
                    "cannot sign" if kind == "unsupported" else "key file unusable"), YELLOW
        if self._grange_shown:
            return ("another fingerprint", RED) if self._grange_held(self.grange_at) else \
                   ("fingerprint to confirm", YELLOW)
        if r is None:
            return "sending…", "dim"
        if r.kind == "accepted":
            n = self.grange.count
            return f"{n} session{'' if n == 1 else 's'}", ""
        return ("not encrypted" if r.problem == grange.NO_TLS else r.kind), GRANGE_LOOK.get(r.kind, RED)

    def action_toggle_usage(self) -> None:
        self.usage_forced = not self.usage_forced
        self._graph_toggled(self.usage_forced)

    def action_toggle_projects(self) -> None:
        self.projects_forced = not self.projects_forced
        self._graph_toggled(self.projects_forced)

    def _graph_toggled(self, opened: bool) -> None:
        self._apply_detail_visibility()
        if opened:
            self.render_usage()
            self._tick_limits(force=True)

    def action_cycle_metric(self) -> None:
        self.usage_metric = (self.usage_metric + 1) % len(USAGE_METRICS)
        self.render_usage()

    def _set_status(self, msg, tooltip: str | None = None) -> None:
        """Update the fleet line (used for the rendered summary and for terse error notes)."""
        try:
            fleet = self.query_one("#fleet", Static)
        except NoMatches:          # the app is shutting down
            return
        fleet.update(msg)
        if tooltip is not None:
            fleet.tooltip = tooltip

    # ---- tree building ------------------------------------------------------
    def _look_for_key(self, key: str) -> Look | None:
        return look_of(self.objects.get(key))

    def _name_width(self, depth: int, tree: Tree | None = None) -> int:
        """Name column so that activity text starts in the same column on every row.
        A head row is: icon(2) + name + space + strip(w). A child row at `depth` is:
        guides(depth*guide_depth) + icon(2) + name, so its name column absorbs the difference."""
        if not self.settings.align_columns:
            return 0
        base = max(8, self.settings.name_column_width)
        if depth == 0:                       # head rows render the strip separately
            return base
        guide = (tree.guide_depth if tree is not None else GUIDE_DEPTH)
        strip = (self._strip_width + 1) if self._strip_width else 0
        return max(8, base + strip - depth * guide)

    @staticmethod
    def _ikey(inst: Instance) -> str:
        return f"i:{inst.pid}"          # pid, not session id: a stale registry entry can share one

    def _upsert_instance(self, tree: AgentTree, inst: Instance, now: float, width: int,
                         seen: set[str], expanded: dict[str, bool] | None = None) -> TreeNode:
        """Add or refresh one head-agent row and everything under it, in a fixed order: its
        own shells, its current-run subagents (each with its shells), the archive last. A
        new row is inserted at its place, so rows already there never move. `expanded`
        holds fold states to restore on a rebuild."""
        expanded = expanded or {}
        key = self._ikey(inst)
        seen.add(key)
        self.objects[key] = inst
        node = self.nodes.get(key)
        label = instance_label(inst, now, self.settings.show_status_text, self._name_width(0),
                               self._strip_width)
        label.truncate(width, overflow="ellipsis")
        current = [a for a in inst.agents if not a.archived]
        archived = [a for a in inst.agents if a.archived]
        own = shell_rows(inst.own_shells, now)
        if node is None:
            node = tree.root.add(label, data=key, expand=expanded.get(key, True))
            self.nodes[key] = node
        tree.show_row(node, label, folds=bool(current or archived or own))
        gkey = f"{key}/archived"
        group = self.nodes.get(gkey)
        if group is not None and group.parent is not node:
            group = None

        def place(parent: TreeNode, stale: TreeNode | None) -> TreeNode | None:
            """Drop a node whose row moved to another parent; the caller re-creates it."""
            if stale is not None and stale.parent is not parent:
                try:
                    stale.remove()
                except Exception:
                    pass
                return None
            return stale

        def upsert_shell(sh: Shell, parent: TreeNode, pkey: str, depth: int,
                         before: TreeNode | None = None) -> None:
            skey = f"{pkey}/s:{sh.pid}"
            seen.add(skey)
            self.objects[skey] = sh
            slabel = shell_label(sh, now, self._name_width(depth, tree))
            slabel.truncate(width - (depth + 1) * tree.guide_depth, overflow="ellipsis")
            snode = place(parent, self.nodes.get(skey))
            if snode is None:
                self.nodes[skey] = parent.add_leaf(slabel, data=skey, before=before)
            else:
                tree.show_row(snode, slabel, folds=False)

        def upsert_agent(a: Agent, parent: TreeNode, depth: int, before: TreeNode | None = None) -> None:
            akey = f"{key}/a:{a.agent_id}"
            seen.add(akey)
            self.objects[akey] = a
            alabel = agent_label(a, now, self.settings.show_status_text, self._name_width(depth, tree))
            alabel.truncate(width - 2 * tree.guide_depth, overflow="ellipsis")
            rows = shell_rows(a.shells, now)            # none for an earlier run's agents
            anode = place(parent, self.nodes.get(akey))     # None too when it moved to the archive
            if anode is None:
                anode = parent.add(alabel, data=akey, before=before, expand=expanded.get(akey, True),
                                   allow_expand=bool(rows))
                self.nodes[akey] = anode
            else:
                if rows and not anode.allow_expand:
                    anode.expand()               # its first shell: show it, even if folded before
                tree.show_row(anode, alabel, folds=bool(rows))
            for sh in rows:
                upsert_shell(sh, anode, akey, depth + 1)

        # 1) the head's own shells, ahead of its subagents
        first_agent = next((c for c in node.children if "/a:" in str(c.data)), None)
        for sh in own:
            upsert_shell(sh, node, key, 1, before=first_agent or group)
        # 2) current-run subagents, ahead of the archive
        for a in current:
            upsert_agent(a, node, 1, before=group)
        # 3) the archived accordion, always last
        if archived:
            glabel = Text()
            dark = AGENT_LOOK["archived"]
            glabel.append(f"archived ({len(archived)})", style=_styled("bold", dark.name))
            glabel.append("  ")
            stopped = sum(1 for a in archived if a.stopped)
            why = ("earlier runs of this session" if not stopped else "stopped over a day ago"
                   if stopped == len(archived) else "earlier runs, or stopped over a day ago")
            glabel.append(f"{why} · logs only", style=_styled("italic", dark.summary))
            glabel.truncate(width - tree.guide_depth, overflow="ellipsis")
            seen.add(gkey)
            self.objects[gkey] = ArchiveGroup(inst, archived)
            if group is None:
                group = node.add(glabel, data=gkey, expand=expanded.get(gkey, False))
                self.nodes[gkey] = group
            else:
                tree.show_row(group, glabel, folds=True)
            for a in archived:
                upsert_agent(a, group, 2)
        # (a group with nothing left in it, and rows that ended, go in the stale-key sweep)
        return node

    def _auto_expand_on_updates(self, instances: list[Instance]) -> None:
        for inst in instances:
            key = self._ikey(inst)
            fp = agent_fingerprint(inst)
            prev = self._agent_fp.get(key)
            self._agent_fp[key] = fp
            if prev is None:                      # first sighting: the row's default applies
                continue
            changed = [aid for aid, v in fp.items() if prev.get(aid) != v]
            if not changed:
                continue
            node = self.nodes.get(key)
            if node is not None and node.allow_expand and not node.is_expanded:
                node.expand()
                log.info("auto-expanded %s: subagent update from %s", inst.name or inst.pid, ", ".join(changed))

    def _rebuild_tree(self, tree: AgentTree, instances: list[Instance], now: float, width: int) -> None:
        """Re-create the rows in `instances` order, keeping the cursor on the same
        instance and each row's fold state. Only called when the order changed."""
        cursor_key = tree.cursor_node.data if tree.cursor_node is not None else None
        expanded = {k: n.is_expanded for k, n in self.nodes.items() if not is_shell_key(k)}
        tree.clear()
        self.nodes.clear()
        self.objects.clear()
        seen: set[str] = set()
        for inst in instances:
            self._upsert_instance(tree, inst, now, width, seen, expanded)
        if not tree.root.is_expanded:
            tree.root.expand()
        target = self.nodes.get(cursor_key) if cursor_key else None
        if target is None and tree.root.children:
            target = tree.root.children[0]
        if target is not None:
            # Node line numbers are computed lazily on the next refresh, so moving the
            # cursor right now would land on line -1. Defer until the tree has laid out.
            self._cursor_pending = True

            def _restore(node: TreeNode = target) -> None:
                self._cursor_pending = False
                try:
                    tree.move_cursor(node)
                except Exception:
                    try:
                        tree.cursor_line = 0
                    except Exception:
                        pass
                self._refresh_detail()

            self.call_after_refresh(_restore)
        log.debug("tree rebuilt for ordering %s", self.ordering.name)

    def apply_snapshot(self, instances: list[Instance]) -> None:
        """Take in a fresh list of sessions, about once a second. Only the drawing waits while
        nobody can see the window (see)."""
        now = time.time()
        instances = self.ordering.sort(instances)
        self.instances = instances
        self.last_snapshot_at = now
        self._grange_tick()
        try:                       # the app looks in its main screen, whatever is on top (the settings)
            tree = self.query_one("#tree", AgentTree)
        except NoMatches:          # a snapshot landed after the screen was torn down
            return
        if self.in_sight:
            self._draw_sessions(tree, instances, now)
        self._set_window_title(window_title(instances))
        self._limits_on_snapshot(instances)

    def _draw_sessions(self, tree: AgentTree, instances: list[Instance], now: float) -> None:
        """The session list, the fleet line above it and the detail pane under it."""
        self._apply_detail_visibility()
        width = max(30, tree.size.width - 4)        # labels are clipped to fit, no h-scroll
        self._strip_width = strip_column_width(instances)

        # 1) refresh labels in place, adding new rows at the end
        seen: set[str] = set()
        for inst in instances:
            self._upsert_instance(tree, inst, now, width, seen)

        # 2) drop rows for instances / agents that disappeared
        for key in list(self.nodes):
            if key not in seen:
                try:
                    self.nodes[key].remove()
                except Exception:
                    pass
                self.nodes.pop(key, None)
                self.objects.pop(key, None)

        # 3) if the visible order no longer matches the ordering, rebuild once
        desired = [self._ikey(i) for i in instances]
        current = [n.data for n in tree.root.children]
        if current != desired:
            self._rebuild_tree(tree, instances, now, width)

        # 4) auto-expand a head whose current-run subagents had a material update.
        #    The archived accordion is never opened programmatically.
        self._auto_expand_on_updates(instances)

        if tree.cursor_node is None and tree.root.children and not self._cursor_pending:
            try:
                tree.cursor_line = 0                              # highlight the first row on launch
            except Exception:
                pass

        recent = errors.recent(ERROR_WINDOW_S)
        host = self.collector.host
        focus, heart = host.focus_support(), host.heart()
        self._set_status(
            fleet_line(instances, self.settings.show_status_text, recent, focus.note,
                       heart_look(heart) if heart else None),
            fleet_tooltip(instances, self.ordering, recent, focus.words, heart.words if heart else "",
                          self.grange_words() if self.settings.grange_report else "",
                          desktop.current().log_folder_hint))
        self._refresh_detail()

    # ---- detail pane ------------------------------------------------------
    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted) -> None:
        self._refresh_detail(event.node)

    def _refresh_detail(self, node: TreeNode | None = None) -> None:
        try:
            tree = self.query_one("#tree", Tree)
            detail = self.query_one("#detail-body", Static)
            pane = self.query_one("#expiring", ExpiringPane)
        except NoMatches:
            return
        if pane.has_focus:                     # the detail pane follows whichever list has focus
            e = pane.selected
            self._detail_about(("expiring", e.session_id if e else None))
            live = e is not None and any(i.alive and i.session_id == e.session_id for i in self.instances)
            detail.update(expiring_detail(e, time.time(), pane.period, live) if e
                          else Text("nothing expires in the next two weeks", style="dim"))
            return
        node = node or tree.cursor_node
        self._detail_about(node.data if node else None)
        if node is None or node.data is None:
            detail.update(Text("select an instance", style="dim"))
            return
        obj = self.objects.get(node.data)
        detail.update(detail_text(obj, time.time()) if obj else Text(""))

    def _detail_about(self, subject: object) -> None:
        """A new subject starts at the top; the same one keeps its place as it refreshes."""
        if subject != self._detail_shows:
            self._detail_shows = subject
            self.query_one("#detail", WheelScroll).scroll_home(animate=False)

    # ---- actions ----------------------------------------------------------
    def action_settings(self) -> None:
        if isinstance(self.screen, SettingsScreen):
            return
        self.push_screen(SettingsScreen(self.settings, self._on_settings_changed))

    def _on_settings_changed(self) -> None:
        """Apply a settings change right away; the next tick would catch it anyway."""
        if self.settings.ordering != self.ordering.name:
            try:
                self.ordering = get_ordering(self.settings.ordering)
            except KeyError:
                pass
        self.render_usage()                    # the plan-limits block follows its setting at once
        self._tick_limits(force=True)
        self._gh_login = grange.gh_login()     # signed in to gh since launch, say
        self._grange_tick()                    # turned off, the boards drop these sessions now
        self.scan_expiring()                   # the pane shows on return with a fresh list
        # Labels are rebuilt from the current instances on the main screen's next apply.
        self.call_later(lambda: self.apply_snapshot(list(self.instances)) if self.instances else None)

    def action_toggle_grange(self) -> None:
        """g: reporting to agent-grange on or off, saved like any setting."""
        on = not self.settings.grange_report
        if isinstance(self.screen, SettingsScreen):           # its switch follows, and saves
            self.screen.query_one("#grange_report", Switch).value = on
            return
        self.settings.grange_report = on
        self.settings.save()
        log.info("reporting to agent-grange turned %s with g", "on" if on else "off")
        self._grange_tick()
        self.render_grange()                   # the band goes with reporting, and comes back with it
        if not on:
            self.notify("Stopped reporting to agent-grange.", timeout=4)
        elif (why := self.grange_waiting_for()):
            self.notify(f"Reporting to agent-grange is on, but {why.removesuffix('.')} (s for Settings).",
                        markup=False, timeout=8)
        elif not self._grange_held(self.grange_at):         # and _tell_of_fingerprint goes on from there
            host, port = self.grange_at
            self.notify(f"Reporting to agent-grange is on: asking {grange.the_grange(port, host)} for its "
                        "fingerprint first.", markup=False, timeout=4)
        elif not (n := grange.report(self.instances, self.settings.grange_patterns, self.grange_owner())[1]):
            self.notify("Reporting to agent-grange, but no session matches a pattern that is on "
                        "(s for Settings).", markup=False, timeout=8)
        else:
            self.notify(f"Reporting {n} session{'' if n == 1 else 's'} to agent-grange.", timeout=4)

    def grange_owner(self) -> str:
        return self.settings.grange_owner or self._gh_login

    def _grange_wanted(self) -> tuple[str, str, str]:
        """The lead agent the settings name: its group, its id and its key file ("" for the usual place)."""
        s = self.settings
        return s.grange_group, s.grange_lead_agent, s.grange_key_file

    def grange_waiting_for(self) -> str:
        """Why nothing can be signed, or nothing sent, in words, or "" (grange.not_ready, not_held)."""
        why = grange.not_ready(self.grange_owner(), self.settings.grange_lead_agent,
                               grange_key.key_file(*self._grange_wanted()), self.grange_key_problem)
        if not why and self._grange_shown:
            host, port = self.grange_at
            why = grange.not_held(self._grange_held(self.grange_at), port, host)
        return why

    def _grange_held(self, at: tuple[str, int]) -> str:
        """The hash of the TLS key that the grange at (address, port) is held to, "" for none."""
        return self.settings.grange_tls_keys.get(address.written(*at), "")

    def grange_fingerprint(self) -> tuple[tuple[str, int], str, str] | None:
        """What a person has to see to before anything is sent: where the grange is, the hash of
        the TLS key it showed, and the one confirmed for it, "" when none has been. None when
        there is nothing to see to, and while reporting is off."""
        if not self._grange_shown or not self.settings.grange_report:
            return None
        return self.grange_at, self._grange_shown, self._grange_held(self.grange_at)

    def grange_confirmed(self) -> tuple[tuple[str, int], str] | None:
        """Where the grange is and the hash confirmed for it, with reporting on or off. None when
        none has been, and while grange_fingerprint() has it beside another."""
        held = self._grange_held(self.grange_at)
        return (self.grange_at, held) if held and self.grange_fingerprint() is None else None

    def grange_fingerprint_settled(self, at: tuple[str, int], shown: str, held: str) -> None:
        """A person has compared grange_fingerprint()'s: the one shown is confirmed when none was,
        and the one confirmed is forgotten when it was another, so that the next connection
        shows the new one as the first did. For the settings panel, which saves it and has the
        next push made. Nothing else confirms one, and nothing but this and grange_forget()
        forgets one."""
        if (at, shown, held) != self.grange_fingerprint():         # of a grange no longer the one named
            return
        if held:
            self.grange_forget(at, held)
            return
        self.settings.grange_tls_keys[address.written(*at)] = shown
        self._grange_shown = ""
        log.info("the fingerprint of the grange %s was confirmed", grange.logged(at[1], at[0]))

    def grange_forget(self, at: tuple[str, int], held: str) -> None:
        """Forget the hash confirmed for a grange. Nothing more is sent there, not even to take
        back what it took, which expires; and the next push asks what it shows."""
        if not held or self._grange_held(at) != held:
            return
        del self.settings.grange_tls_keys[address.written(*at)]
        self._grange_nothing_stands()
        self._grange_shown = ""
        log.info("the fingerprint of the grange %s was forgotten", grange.logged(at[1], at[0]))

    def grange_words(self) -> str:
        host, port = self.grange_at
        return self.grange.words(self.settings.grange_report, self.grange_waiting_for(), port, time.time(), host)

    def grange_goes_to(self, host: str, port: int) -> None:
        """The settings panel named another grange: the lists go there from the next tick on.
        What the last one answered says nothing of this one. A statement that stands at the
        last one is taken back there first (_grange_tick), as turning reporting off does, so
        the boards it reaches do not go on showing these sessions until it expires."""
        if (host, port) == self.grange_at:
            return
        self.grange_at = (host, port)
        self._grange_shown = ""
        self.grange.moved()
        log.info("the grange reported to is now the one %s", grange.logged(port, host))

    def _grange_key_tick(self, now: float) -> None:
        """Open the lead agent's key file when it is not open: at the first tick with reporting
        on, when the settings name another lead agent or file, and every RETRY_S while there
        is no file there or not one that can be used, so that a file put in place is found. A
        file that needs a passphrase it was not given waits for one (try_grange_passphrase),
        a key that its entry file says is not the one wanted waits for the settings to name
        another id or file (grange_key.MISFITS): opening it again would come to the same. And
        a copy of agent-farm that cannot sign is not asked again: no file changes that."""
        wanted = self._grange_wanted()
        if wanted != self._grange_key_for:
            self._grange_key_for, self.grange_lead, self.grange_key_problem = wanted, None, None
            self._grange_key_again = now
        problem = self.grange_key_problem
        if self.grange_lead is not None or self._grange_key_busy or now < self._grange_key_again \
                or (problem is not None
                    and problem.kind in ("locked", "wrong passphrase", "unsupported", *grange_key.MISFITS)):
            return
        self._grange_key_busy, self._grange_key_again = True, now + grange.RETRY_S
        self.open_grange_key(wanted, self._grange_passphrase)

    @work(thread=True, group="grange-entry", description="reading the entry files beside the agent-grange key file")
    def find_grange_lead(self, named: str) -> None:
        """A key file was named in Settings while no lead agent id was given: read the entry
        files beside it, which are no secret and need no passphrase, for the id they give.
        The settings panel hears it (lead_found) when there is one."""
        try:
            path = grange_key.key_file("", "", named)
            who = grange_key.named_by(grange_key.entries_beside(path), path.name)
        except Exception:                  # neither raises; this is a bug
            log.exception("reading the entry files beside the agent-grange key file failed")
            who = ""
        self._on_ui(self._grange_lead_found, named, who)

    def _grange_lead_found(self, named: str, who: str) -> None:
        if who and isinstance(self.screen, SettingsScreen):
            self.screen.lead_found(named, who)

    def try_grange_passphrase(self, typed: str) -> None:
        """A passphrase typed in Settings: try the key file with it, whether or not reporting
        is on, and keep it when it opens the file. The settings panel hears how it went."""
        self._try_grange_passphrase(self._grange_wanted(), typed)

    # Textual describes a worker by its arguments unless it is told what to say, and writes
    # that to its developer log. These two are given the passphrase, the lead agent and the file.
    @work(thread=True, group="grange-key", description="trying a passphrase on the agent-grange key file")
    def _try_grange_passphrase(self, wanted: tuple[str, str, str], typed: str) -> None:
        group, lead_agent, named = wanted
        here, kept = desktop.current(), ""
        try:
            key, problem = grange.fitting(*grange.open_key(grange_key.key_file(group, lead_agent, named), typed),
                                          group, lead_agent)
            if key is not None and here.secret_store:
                kept = here.keep_secret(grange.secret_name(group, lead_agent), typed)
        except Exception as e:             # neither raises; this is a bug
            log.exception("trying a passphrase on the agent-grange key file failed")
            key, problem = None, grange_key.KeyProblem("unreadable", type(e).__name__)
        self._on_ui(self._grange_passphrase_tried, wanted, typed, key, problem, here.secret_store, kept)

    def _grange_passphrase_tried(self, wanted: tuple[str, str, str], typed: str, key: grange_key.Key | None,
                                 problem: grange_key.KeyProblem | None, store: str, not_kept: str) -> None:
        if wanted != self._grange_wanted():            # the settings moved on while it was tried
            return
        if key is None:
            words = ("That passphrase does not open the key file." if problem.kind == "wrong passphrase"
                     else "Nothing was kept: " + grange.not_ready("-", wanted[1], grange_key.key_file(*wanted), problem))
            if problem.kind in grange_key.MISFITS:
                # It opened the file, and the entry file beside it says the key is not the one
                # wanted. That is what the status goes on saying, not that a passphrase is
                # needed; the passphrase is not held, and is asked for again once the
                # settings name the right id or file.
                if self.grange_key_problem is None or self.grange_key_problem.kind != problem.kind:
                    log.warning("the agent-grange key file cannot be used (%s)", problem.kind)
                self._grange_key_for, self.grange_lead, self.grange_key_problem = wanted, None, problem
        else:
            # Held for this run as well, so the key opens again without the store being asked.
            self._grange_passphrase = typed
            self._grange_key_for, self.grange_key_problem = wanted, None
            if self.grange_lead is None or self.grange_lead.key.public != key.public:
                self.grange_lead = grange.Lead(wanted[0], wanted[1], key)
            log.info("the agent-grange key file is open")
            if not store:
                words = "It opens the key file. Nothing here keeps it, so it is held until agent-farm quits."
            elif not_kept:
                words = (f"It opens the key file, but {not_kept}, so it is held only until agent-farm quits.")
            else:
                words = f"It opens the key file, and {store} keeps it now."
            self._grange_tick()
        if isinstance(self.screen, SettingsScreen):
            self.screen.passphrase_tried(key is not None, words)

    @work(thread=True, group="grange-key", description="opening the agent-grange key file")
    def open_grange_key(self, wanted: tuple[str, str, str], typed: str) -> None:
        group, lead_agent, named = wanted
        try:
            key, problem = grange.fitting(*grange.open_key(
                grange_key.key_file(group, lead_agent, named), typed,
                lambda: desktop.current().read_secret(grange.secret_name(group, lead_agent))[0]), group, lead_agent)
        except Exception as e:             # open_key answers rather than raises; this is a bug
            log.exception("opening the agent-grange key file failed")
            key, problem = None, grange_key.KeyProblem("unreadable", type(e).__name__)
        self._on_ui(self._grange_key_opened, wanted, key, problem)

    def _grange_key_opened(self, wanted: tuple[str, str, str], key: grange_key.Key | None,
                           problem: grange_key.KeyProblem | None) -> None:
        self._grange_key_busy = False
        if wanted != self._grange_wanted():            # the settings moved on; the next tick opens theirs
            return
        if self.grange_lead is not None and (key is None or key.public == self.grange_lead.key.public):
            # This began with no key open, so one is open because a passphrase typed in Settings
            # opened the file since (_grange_passphrase_tried), while this waited on the store,
            # which can be as long as its prompt is left unanswered. What it found is from
            # before that: the key stays open, and what the grange has said of it is kept.
            return
        before = self.grange_key_problem.kind if self.grange_key_problem else None
        if key is not None:
            # Neither line names the lead agent or the file: either can hold a person's name.
            log.info("the agent-grange key file is open")
        elif problem.kind != before:
            log.warning("the agent-grange key file cannot be used (%s)", problem.kind)
        self.grange_lead = grange.Lead(wanted[0], wanted[1], key) if key is not None else None
        self.grange_key_problem = problem
        self._grange_tick()
        if isinstance(self.screen, SettingsScreen):           # its status line says so at once
            self.screen._show_grange_status()

    def _grange_tick(self) -> None:
        """Push to agent-grange when one is due (grange.Reporter says when); with every snapshot."""
        if self._grange_gone:               # quitting: the statement on the way out is the last
            return
        s, owner, now = self.settings, self.grange_owner(), time.time()
        on = bool(s.grange_report and owner and s.grange_lead_agent)
        if on and not self._grange_on and self.grange_lead is None:
            # Just turned on: a key file that wanted a passphrase is tried again, in case the
            # system's store has been given one since.
            self.grange_key_problem, self._grange_key_again = None, 0.0
        if on and not self._grange_on:      # and a grange that showed a fingerprint shows it again
            self._grange_shown = ""
        self._grange_on = on
        if on:
            self._grange_key_tick(now)
        # A grange that showed a key nobody has confirmed is asked nothing more until a person has
        # seen to it in Settings: it would come to the same. One that showed another key than the
        # confirmed one is looked at again every RETRY_S, by the push that would go to it: that is
        # sent only if the confirmed key is back, and then all goes on as before.
        look = self._grange_held(self.grange_at) and time.monotonic() >= self._grange_look_at
        waits = on and self._grange_shown and not look
        lead = self.grange_lead if on else None
        # A statement of another lead agent, or of another key, stands, or one that went to
        # another grange than the one now named: that one is taken back first, by the key that
        # signed it and where it went, and the tick after begins with this one.
        moved = self._grange_sent_to is not None and self._grange_sent_to != self.grange_at
        other = lead is not None and self._grange_signer is not None and (self._grange_signer is not lead or moved)
        if waits and not other:             # and turned off, or sent elsewhere, it is taken back as ever
            if self.grange_history.stopped(now):
                self.render_grange()
            return
        if other:
            lead = None
        agents, matched = (grange.report(self.instances, s.grange_patterns, owner)
                           if lead is not None else (None, 0))
        if agents is None and self.grange_history.stopped(now):
            self.render_grange()
        push = self.grange.next_push(agents, now, matched)
        if push is not None:
            signer = lead if lead is not None else self._grange_signer
            self._grange_signer = lead
            # A list goes to the grange now named. The empty one that takes a statement back
            # goes where that statement went.
            at = self.grange_at if lead is not None else self._grange_sent_to or self.grange_at
            self._grange_sent_to = at if lead is not None else None
            if signer is None:              # nothing ever signed, so nothing stands
                self.grange.done(grange.Reply(None, "no key"), now, at[1], at[0])
            else:
                self.push_grange(at, signer, push, agents is not None, self._grange_held(at))
        elif other and not self.grange.out:
            self._grange_signer = self._grange_sent_to = None      # nothing of the other's stands

    @work(thread=True, group="grange")
    def push_grange(self, at: tuple[str, int], lead: grange.Lead, agents: list[dict], on: bool,
                    held: str) -> None:
        host, port = at
        try:
            reply = grange.put_statement(port, lead, agents, grange.LIFETIME_S if on else grange.FAREWELL_S,
                                         host=host, held=held)
        except Exception as e:             # put_statement answers rather than raises; this is a bug
            log.exception("push to agent-grange failed")
            reply = grange.Reply(None, type(e).__name__)
        self._on_ui(self._grange_done, reply, at, on, held)

    def _grange_done(self, reply: grange.Reply, at: tuple[str, int], on: bool, held: str) -> None:
        if self._grange_gone:               # the answer to a push the statement on the way out overtook:
            return                          # nothing is reporting now, so it is no mark in the band
        if at != self.grange_at or held != self._grange_held(at):
            # Of a grange that is no longer the one reported to, or one whose fingerprint was
            # forgotten since: how it answered is no word on this one, and no mark in the band.
            self.grange.dropped()
            self._grange_tick()             # the list waits for nothing else to go to the one now named
            return
        if reply.shown:
            self._grange_not_held(reply.shown)
            return
        self._grange_shown = ""                 # the confirmed key is back, or nothing shows another now
        now = time.time()
        if reply.kind == "accepted":
            self._grange_took_at = now
        self.grange.done(reply, now, at[1], at[0])
        # The empty list that turning off sends is not reporting, nor is an answer that comes
        # back after reporting was turned off.
        if on and self.settings.grange_report:
            self.grange_history.answered(now, reply.kind, grange.again_in(reply.kind))
        self.render_grange()                       # a new mark, or the `now` beside them
        if isinstance(self.screen, SettingsScreen):           # its status line says so at once
            self.screen._show_grange_status()

    def _grange_not_held(self, shown: str) -> None:
        """The grange showed a TLS key it is not held to, so nothing was sent. Nothing is, until
        a person has compared it in Settings, or the key it is held to is back. What the one
        that was confirmed took still stands there, and who signed it is kept, so that turning
        off and quitting take it back if it is the one that answers then. Looked at again and
        showing the same, it is no news."""
        news, self._grange_shown = shown != self._grange_shown, shown
        self._grange_look_at = time.monotonic() + grange.RETRY_S
        self.grange.unsent()
        if not self._grange_held(self.grange_at):
            self._grange_nothing_stands()
        if not news:
            return
        host, port = self.grange_at
        if self._grange_held(self.grange_at):
            log.warning("the grange %s shows a fingerprint that is not the one confirmed for it; "
                        "nothing is sent to it", grange.logged(port, host))
        else:                                      # as any grange does the first time: no trouble
            log.info("the grange %s shows a fingerprint that nobody has confirmed; nothing is sent to it",
                     grange.logged(port, host))
        self._grange_tick()                        # the band's last mark ends now
        self.render_grange()
        if isinstance(self.screen, SettingsScreen):
            self.screen._show_grange_status()
        else:
            self._tell_of_fingerprint()

    def _grange_nothing_stands(self) -> None:
        """No key is confirmed for the grange now, so nothing can be taken back there."""
        self.grange.stopped()
        self._grange_signer = self._grange_sent_to = None

    def _tell_of_fingerprint(self) -> None:
        """Say that nothing is sent until a person has seen to the fingerprint a grange showed.
        On the main screen nothing else need say it, so with the window out of sight it waits
        for see(), which also says it again when the window went out of sight before it was
        over. Settings has it in the panel."""
        self._grange_untold = not self.in_sight
        if not self.in_sight or self.grange_fingerprint() is None or isinstance(self.screen, SettingsScreen):
            return
        if (why := self.grange_waiting_for()):
            self._grange_told_until = time.monotonic() + self.TELL_S
            self.notify(f"Reporting to agent-grange is on, but {why.removesuffix('.')} (s for Settings).",
                        markup=False, timeout=self.TELL_S)

    def action_toggle_detail(self) -> None:
        detail = self.query_one("#detail")
        self.detail_forced = detail.has_class("hidden")   # hidden -> force show, shown -> force hide
        self._apply_detail_visibility()

    def action_refresh_now(self) -> None:
        self.collect()            # the tab map refreshes on its own thread; a tick is enough

    def action_focus_tab(self) -> None:
        tree = self.query_one("#tree", Tree)
        node = tree.cursor_node
        if node is None or node.data is None:
            return
        key = node.data.split("/")[0]
        inst = self.objects.get(key)
        if not isinstance(inst, Instance):
            return
        # a Codex session has no process of its own here, so its pid is only a row key
        where = ("Codex app" if inst.is_codex_app else "Codex in a terminal" if inst.is_codex else
                 f"pid {inst.pid}, " + ("Claude app" if inst.is_app else "tty " + (inst.tty or "?")))
        label = f"{inst.name or inst.pid} ({where})"
        log.info("focus requested for %s -> %s", label, self.collector.host.target(inst))
        self._focus_in_background(inst, label)

    @work(thread=True, group="focus")
    def _focus_in_background(self, inst: Instance, label: str) -> None:
        """Bringing a session forward can wait seconds on its host; never on the thread that draws."""
        try:
            ok, why = self.collector.focus_instance(inst, label)
        except Exception as e:              # an exception that leaves a worker ends the app
            log.exception("focus %s raised", label)
            ok, why = False, repr(e)
        if ok:
            log.info("focus succeeded for %s", label)
            msg = ("brought Codex Desktop forward" if inst.is_codex else
                   "brought the Claude app forward" if inst.is_app else
                   f"focused {inst.host_title or inst.name}")
            self._on_ui(self.notify, msg, timeout=2)
        else:
            log.info("focus failed for %s: %s", label, why)
            self._on_ui(self.notify, f"focus failed: {why[:60]} — see the log",
                        severity="warning", timeout=4)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description=f"Monitor agent sessions on {desktop.current().this_machine}.")
    env = os.environ
    hook_action = ap.add_mutually_exclusive_group()
    hook_action.add_argument("--install-codex-hooks", action="store_true",
                             help="add metadata-only Codex hooks to the user hooks.json (Codex will ask you to review them)")
    hook_action.add_argument("--remove-codex-hooks", action="store_true",
                             help="remove only the agent-farm hooks from the user hooks.json")
    hook_action.add_argument("--print-codex-hooks", action="store_true",
                             help="print the Codex hook configuration for manual review and merge")
    ap.add_argument("--order", default=env.get("AGENT_FARM_ORDER") or env.get("CLAUDE_MONITOR_ORDER") or None,
                    choices=[o.name for o in ORDERINGS],
                    help="initial instance ordering for this run (default: the saved setting)")
    ap.add_argument("--usage", action="store_true",
                    default=(env.get("AGENT_FARM_USAGE") or env.get("CLAUDE_MONITOR_USAGE") or "") not in ("", "0", "false"),
                    help="start with the usage panel shown (default: the saved setting)")
    args = ap.parse_args()
    if args.install_codex_hooks or args.remove_codex_hooks or args.print_codex_hooks:
        from codex_status_hook import hook_config, install_config, remove_config
        hook = (["--codex-hook"] if getattr(sys, "frozen", False)
                else [os.path.join(os.path.dirname(os.path.abspath(__file__)), "codex_status_hook.py")])
        command = shlex.join([sys.executable, *hook, str(codex_events_file())])
        try:
            if args.install_codex_hooks:
                path = install_config(command)
                print(f"Merged metadata-only Codex hooks into {path}.")
                print("Review and trust the new hook definition in Codex Desktop Settings > Hooks.")
            elif args.remove_codex_hooks:
                path = remove_config()
                print(f"Removed only agent-farm hooks from {path}.")
            else:
                import json
                print(json.dumps(hook_config(command), indent=2))
        except (OSError, ValueError) as exc:
            ap.error(str(exc))
        sys.exit(0)
    app = AgentFarm(order_name=args.order, show_usage=True if args.usage else None)
    try:
        app.run()
    except Exception:            # errors outside Textual's own handling (startup, driver)
        log.exception("monitor crashed")
        raise
    finally:
        log.info("monitor exiting (return code %s)", app.return_code)
    sys.exit(app.return_code or 0)   # so the supervisor sees a crash as a non-zero exit
