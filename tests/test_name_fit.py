"""A name too long for the name column gives up its middle, so its end stays in sight (#25):
session names often end in what tells them apart, such as a PR number. A field is as wide as
its cells on screen, not its characters: 牧 takes two. Names are made up."""
import pytest
from rich.cells import cell_len

import main
from collector import Agent, Instance, Shell


def test_a_long_name_keeps_its_start_and_its_end():
    assert main._fit_name("acme-pasture-rotation-review-fixes-pr-87", 26) == "acme-pasture-…-fixes-pr-87"
    assert main._fit_name("weather-station-frost-alert-pr-204", 26) == "weather-stati…alert-pr-204"


def test_a_name_that_fits_is_padded_to_the_column_and_never_cut():
    assert main._fit_name("barn-door", 12) == "barn-door   "
    assert main._fit_name("exactly-twelve", 14) == "exactly-twelve"


def test_without_a_column_a_name_is_left_whole():
    """Align activity text off: no field, nothing cut here (the row is cut at the pane's edge)."""
    assert main._fit_name("acme-pasture-rotation-review-fixes-pr-87", 0) == "acme-pasture-rotation-review-fixes-pr-87"


@pytest.mark.parametrize("width", range(1, 40))
def test_a_cut_name_fills_its_field_exactly(width):
    """So every summary still starts in one column."""
    fitted = main._fit_name("acme-orchard-irrigation-and-drainage-pr-112", width)
    assert len(fitted) == width
    assert fitted.count("…") == 1


def test_a_narrow_field_still_keeps_the_last_six_characters():
    """A subagent's field shrinks under the tree's guides; the end keeps room for "pr-112"
    while the start keeps a character of its own."""
    assert main._fit_name("acme-orchard-irrigation-pr-112", 8) == "a…pr-112"
    assert main._fit_name("acme-orchard-irrigation-pr-112", 3) == "a…2"
    assert main._fit_name("acme-orchard-irrigation-pr-112", 2) == "a…"
    assert main._fit_name("acme-orchard-irrigation-pr-112", 1) == "…"


WIDE = "牧场灌溉排水系统修复"                          # ten characters, twenty cells
FAMILY = "👩\u200d👩\u200d👧"                         # five code points drawn as one character, two cells wide


def test_a_name_in_wide_characters_is_measured_in_cells():
    assert main._fit_name("牧场", 6) == "牧场  "                           # four cells, so two to fill
    assert main._fit_name(WIDE, 20) == WIDE
    assert main._fit_name(WIDE, 9) == "牧…统修复"
    assert main._fit_name("牧场-灌溉-排水-修复-pr-87", 14) == "牧场-灌…-pr-87"


def test_a_cell_that_half_a_wide_character_would_take_is_filled_with_a_space():
    assert main._fit_name(WIDE, 8) == "牧…修复 "
    assert main._fit_name(WIDE, 4) == "牧… "                               # the start still has a character of its own
    assert main._fit_name(WIDE, 2) == "… "                                 # until there is no room for one


@pytest.mark.parametrize("name", [WIDE * 2, "牧场-灌溉-排水-修复-pr-87", f"a{FAMILY}b{FAMILY}c{FAMILY}d{FAMILY}e",
                                  "e\u0301" * 30, "a牧" * 15])
def test_a_name_of_any_characters_fills_its_field_exactly_and_none_is_cut_through(name):
    """Accents that sit on a letter and emoji made of several code points are one character."""
    for width in range(1, cell_len(name) + 3):
        fitted = main._fit_name(name, width)
        assert cell_len(fitted) == width, (width, fitted)
        assert fitted.count("…") == (cell_len(name) > width)
        for whole in (FAMILY, "e\u0301"):
            if whole in name:
                assert not fitted.replace(whole, "").strip("abcde… "), (width, fitted)


def test_text_cut_at_its_end_is_measured_in_cells_too():
    """The expiring pane's names and folders and the project graph's rows."""
    assert main._fit("barn-door", 12) == "barn-door   "
    assert main._fit("acme-pasture-rotation", 16) == "acme-pasture-ro…"
    assert main._fit(WIDE, 20) == WIDE
    assert main._fit(WIDE, 9) == "牧场灌溉…"
    assert main._fit(WIDE, 8) == "牧场灌… "
    assert main._fit(f"ab{FAMILY}cd", 4) == "ab… "                         # the emoji whole or not at all
    for width in range(1, 24):
        assert cell_len(main._fit(WIDE, width)) == width


def test_every_kind_of_row_cuts_its_name_the_same_way():
    session = Instance(pid=1, name="acme-pasture-rotation-review-fixes-pr-87", status="idle")
    assert main.instance_label(session, 0.0, name_width=26).plain.startswith("acme-pasture-…-fixes-pr-87")
    agent = Agent("a1", "reviewer", "code-reviewer-for-the-sensor-driver", "Review it")
    assert main.agent_label(agent, 0.0, name_width=20).plain.startswith("reviewer (…r-driver)")
    shell = Shell(9001, 0.0, "npm run test:watch -- --reporter=dot", "Watch the tests")
    assert main.shell_label(shell, 0.0, name_width=20).plain.startswith("npm run te…orter=dot")


def test_the_summary_starts_in_one_column_after_a_name_in_wide_characters():
    plain = main.instance_label(Instance(pid=1, name="barn-door", status="idle"), 0.0, name_width=14).plain
    wide = main.instance_label(Instance(pid=2, name="牧场灌溉排水系统修复审查-pr-87", status="idle"), 0.0, name_width=14).plain
    assert wide.startswith("牧场灌…-pr-87 ") and cell_len(wide) == cell_len(plain)
