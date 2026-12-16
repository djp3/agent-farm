"""The o key (open) talks to the session's host (iTerm2 on the Mac), which can stall for seconds; that must happen off the
thread that draws the screen, with the result posted back as a notification."""
import asyncio
import threading

import pytest

import main
from collector import Instance


@pytest.mark.parametrize("platform, target", [
    ("darwin", "iTerm session 'ABC' title 'orchard tab'"),
    ("linux", "terminal tty '/dev/pts/7' session name 'orchard'"),
])
def test_focus_runs_off_the_ui_thread_and_notifies(monkeypatch, platform, target):
    calls = []
    toasts = []
    logs = []
    monkeypatch.setattr(main.log, "info", lambda message, *args: logs.append(message % args))
    monkeypatch.setattr(main.sys, "platform", platform)

    def fake_focus(inst, label=""):
        calls.append((inst.pid, threading.current_thread() is threading.main_thread()))
        return True, ""

    async def go():
        app = main.AgentFarm()
        inst = Instance(pid=77, session_id="s77", name="orchard", tty="/dev/pts/7", alive=True, status="idle")
        inst.host_session, inst.host_title = "ABC", "orchard tab"
        app.collector.snapshot = lambda: [inst]
        app.collector.focus_instance = fake_focus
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
    assert calls == [(77, False)]                        # called once, not on the main thread
    assert toasts == ["focused orchard tab"]
    assert any(m == f"focus requested for orchard (pid 77, tty /dev/pts/7) -> {target}" for m in logs), logs
    assert any("focus succeeded for orchard" in message for message in logs)


def test_a_focus_that_raises_is_a_notice_not_the_end_of_the_app():
    toasts = []

    def broken_focus(inst, label=""):
        raise UnicodeDecodeError("utf-8", b"\xc3", 0, 1, "unexpected end of data")

    async def go():
        app = main.AgentFarm()
        inst = Instance(pid=77, session_id="s77", name="orchard", alive=True, status="idle", entrypoint="codex-desktop")
        app.collector.snapshot = lambda: [inst]
        app.collector.focus_instance = broken_focus
        app.notify = lambda message, **kw: toasts.append(message)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause(1.5)
            await pilot.press("o")
            for _ in range(20):
                await pilot.pause(0.1)
                if toasts:
                    break
            assert app.is_running
            await pilot.press("q")

    asyncio.run(go())
    assert len(toasts) == 1 and toasts[0].startswith("focus failed: UnicodeDecodeError")
