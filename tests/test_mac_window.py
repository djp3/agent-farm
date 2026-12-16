"""What the Mac app's window has to do because SwiftTerm draws with Metal. The window itself has no
tests, so these read AppDelegate.swift and hold it to two things that are easy to lose: nothing
else shows it when they go, but the window."""
import re
from pathlib import Path

SOURCE = (Path(__file__).resolve().parent.parent / "macos" / "Sources" / "AgentFarm" / "AppDelegate.swift").read_text()


def body_of(declaration: str) -> str:
    """A method's lines, from its declaration to the brace that closes it."""
    m = re.search(rf"^( *){re.escape(declaration)}.*?^\1\}}$", SOURCE, re.M | re.S)
    assert m, f"{declaration} changed shape in AppDelegate.swift; update this test with it"
    return m.group(0)


def test_changing_font_smoothing_starts_metal_afresh():
    """Metal files the glyphs it has drawn by font and glyph alone, so those on the screen would
    keep the smoothing they were drawn with."""
    assert re.search(r"if terminal\.isUsingMetalRenderer \{ drawWithMetal\(terminal, afresh: true\) \}",
                     body_of("@objc func toggleSmoothing"))
    assert re.search(r"if afresh \{ try view\.setUseMetal\(false\) \}\s+try view\.setUseMetal\(true\)",
                     body_of("private func drawWithMetal"))


def test_the_mouse_lands_on_the_terminal_and_not_on_metals_view():
    """Metal's view lies on top, and leaves the first click on a window in the background to AppKit."""
    assert "hit?.layer is CAMetalLayer ? self : hit" in body_of("override func hitTest")
    assert "override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }" in SOURCE
