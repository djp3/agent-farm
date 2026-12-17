#!/usr/bin/python3
"""GTK/VTE desktop shell for the existing agent-farm Textual monitor."""
from __future__ import annotations

import argparse
import sys
import os
import signal

# The app's one name: its GApplication id, its desktop entry (net.djp3.agent-farm.desktop, the
# name GNOME and Wayland look for) and that entry's StartupWMClass, which X11 docks match.
APP_ID = "net.djp3.agent-farm"

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Vte", "3.91")          # VTE 2.91 as built for GTK 4
    from gi.repository import GLib

    # Before Gtk loads: on X11 the window's WM_CLASS is made from the program name, which is
    # otherwise this script's file name.
    GLib.set_prgname(APP_ID)
    from gi.repository import Gio, Gtk, Vte
except (ImportError, ValueError) as exc:
    print(
        "GTK/VTE dependencies are missing. Install python3-gi, gir1.2-gtk-4.0, "
        "and gir1.2-vte-3.91.",
        file=sys.stderr,
    )
    raise SystemExit(1) from exc


CORE_PATH = "/usr/lib/agent-farm/core/agent-farm-core"
VERSION_PATH = "/usr/lib/agent-farm/VERSION"
KILL_AFTER_S = 5        # what a monitor asked to stop gets, as supervisor.py gives it
# F34 and F35, which no keyboard has, as a terminal sends them: nobody can see the window, and it
# can be seen again (main.OUT_OF_SIGHT, main.IN_SIGHT). The monitor draws nothing in between.
OUT_OF_SIGHT, IN_SIGHT = b"\x1b[57397u", b"\x1b[57398u"
LOOK_S = 5              # how often the window asks to be painted, to find out whether it still is (look)


def _read_version() -> str:
    try:
        with open(VERSION_PATH, encoding="utf-8") as version_file:
            return version_file.read().strip()
    except OSError:
        return ""


def create_window(core_path: str, version: str) -> Gtk.ApplicationWindow:
    app = Gtk.Application.get_default()
    name = f"agent-farm v{version}" if version else "agent-farm"
    window = Gtk.ApplicationWindow(application=app, title=name)
    window.set_default_size(1120, 760)

    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    window.set_child(outer)
    # A row of flat buttons: GTK 4's menu bar holds menus only, and each of these acts at once.
    menu = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
    for label, action in (
        ("Restart Monitor", "app.restart"),
        ("Open Log Folder", "app.open-logs"),
        ("About", "app.about"),
        ("Quit", "app.quit"),
    ):
        item = Gtk.Button(label=label, has_frame=False, focus_on_click=False)
        item.connect("clicked", lambda _item, name=action: app.activate_action(name.removeprefix("app."), None))
        menu.append(item)
    outer.append(menu)

    status_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16,
                         margin_start=8, margin_end=8, margin_top=4, margin_bottom=4)
    status = Gtk.Label(label="Starting monitor…", xalign=0, hexpand=True)
    status_row.append(status)
    restart = Gtk.Button(label="Restart Monitor")
    status_row.append(restart)
    outer.append(status_row)

    terminal = Vte.Terminal()
    terminal.set_scrollback_lines(10000)
    terminal.set_size(120, 40)
    terminal.set_hexpand(True)
    terminal.set_vexpand(True)
    outer.append(terminal)
    window._agent_farm_terminal = terminal
    window._agent_farm_status = status
    window._agent_farm_core = core_path
    window._agent_farm_version = version
    window._agent_farm_smoke = False
    window._agent_farm_closing = False
    window._agent_farm_restart_pending = False
    window._agent_farm_pid = None
    window._agent_farm_exit_code = 0

    listening = False       # the monitor is up and reads its keys: while it has a title set
    told = True             # what it was last told of the window; it starts out taking it to be seen
    painted = None          # whether the window was since the last look; None before it ever was
    shown = True            # what the last look made of that

    def tell_sight() -> None:
        """Tell the monitor when nobody can see its window, and when it can be seen again. It
        draws nothing in between, and goes on reading the sessions. (The Mac's window does so
        too: tellSight.)"""
        nonlocal told
        seen = shown and not window.is_suspended()
        if listening and seen != told:
            told = seen
            terminal.feed_child(IN_SIGHT if seen else OUT_OF_SIGHT)

    def title_changed(_terminal) -> None:
        """The window's title is the monitor's, with a chicken for each session that is at work or
        waiting. It is the window's own again while no monitor has one up."""
        nonlocal listening
        title = terminal.get_window_title()
        listening = bool(title)
        window.set_title(title or name)
        tell_sight()        # one started while its window was out of sight is told so now

    def look() -> bool:
        """GTK's word for a window that cannot be seen ("suspended") often does not come. The
        desktop says it, minimized or wholly covered, but on Wayland GTK takes it in with the
        next frame, and a window that cannot be seen is given none (4.14 and 4.18 alike). That
        is the sign to go by: the window asks to be painted, and by the next look it was, or it
        cannot be seen. (On X11 it depends on the desktop, though GTK does say minimized there.)
        What it asked for stays asked: it is painted the moment it comes back (after_paint). One
        that was never painted at all says nothing, and is taken to be seen: a monitor that rests
        while someone looks at it is worse than one that never does."""
        nonlocal painted, shown
        if painted is not None:
            shown, painted = painted, False
        terminal.queue_draw()
        tell_sight()
        return GLib.SOURCE_CONTINUE

    def after_paint(_clock) -> None:
        nonlocal painted, shown
        painted = True
        if not shown:
            shown = True
            tell_sight()

    def spawn() -> None:
        nonlocal listening, told
        listening, told = False, True
        if not os.path.isabs(core_path) or not os.path.isfile(core_path) or not os.access(core_path, os.X_OK):
            message = f"Core executable is missing or not executable: {core_path}"
            status.set_text(message)
            if window._agent_farm_smoke:
                print(message, file=sys.stderr, flush=True)
                window._agent_farm_exit_code = 1
                app.quit()
            return
        env = [f"{key}={value}" for key, value in os.environ.items()]
        env = [entry for entry in env if not entry.startswith("AGENT_FARM_VERSION=")]
        if version:
            env.append(f"AGENT_FARM_VERSION={version}")
        status.set_text("Starting monitor…")
        try:
            _success, pid = terminal.spawn_sync(
                Vte.PtyFlags.DEFAULT,
                os.path.expanduser("~"),
                [core_path],
                env,
                GLib.SpawnFlags.DEFAULT,
                None,
                None,
                Gio.Cancellable(),
            )
        except GLib.Error as error:
            message = f"Could not start monitor: {error}"
            status.set_text(message)
            if window._agent_farm_smoke:
                print(message, file=sys.stderr, flush=True)
                window._agent_farm_exit_code = 1
                app.quit()
            return
        window._agent_farm_pid = pid
        status.set_text("Monitor running")

    def child_exited(_terminal, status_code) -> None:
        nonlocal listening
        window._agent_farm_pid = None
        listening = False
        # One that crashed leaves its title up, and the same title set by the next would be no
        # change to be told of. Now, not as the next one starts: out of sight VTE reads what it is
        # sent in batches, and a title taken away and set again in one batch is no change either.
        terminal.feed(b"\x1b]0;\x07")
        try:
            exit_code = os.waitstatus_to_exitcode(status_code)
        except ValueError:
            exit_code = 1
        if window._agent_farm_closing:
            app.quit()
            return
        if window._agent_farm_restart_pending:
            window._agent_farm_restart_pending = False
            spawn()
            return
        if exit_code == 0:
            app.quit()
            return
        status.set_text(f"Monitor exited (status {exit_code}). Use Restart Monitor to start it again.")
        if window._agent_farm_smoke:
            window._agent_farm_exit_code = exit_code
            app.quit()

    def stop_child(restart=False) -> bool:
        pid = window._agent_farm_pid
        if pid is None:
            return True
        window._agent_farm_restart_pending = restart
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        status.set_text("Stopping monitor…")
        GLib.timeout_add_seconds(KILL_AFTER_S, kill_child, pid)
        return True

    def kill_child(pid) -> bool:
        """It can wait on a slow network or disk for minutes before it exits."""
        if window._agent_farm_pid == pid:           # not reaped yet, so the pid is still its own
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if window._agent_farm_closing:
                app.quit()
        return GLib.SOURCE_REMOVE

    restart.connect("clicked", lambda *_: stop_child(restart=True) if window._agent_farm_pid else spawn())
    terminal.connect("child-exited", child_exited)
    terminal.connect("window-title-changed", title_changed)
    window.connect("notify::suspended", lambda *_: tell_sight())
    window.connect("realize", lambda _window: window.get_frame_clock().connect("after-paint", after_paint))
    GLib.timeout_add_seconds(LOOK_S, look)

    def on_close(_window):
        if window._agent_farm_pid is not None:
            window._agent_farm_closing = True
            stop_child()
            return True
        return False
    window.connect("close-request", on_close)
    window._agent_farm_spawn = spawn
    window._agent_farm_stop = stop_child
    return window


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent Farm desktop monitor")
    parser.add_argument("--smoke-test", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--core", help=argparse.SUPPRESS)
    args, _unknown = parser.parse_known_args(argv)
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        print("no graphical display is available", file=sys.stderr)
        return 1
    core_path = args.core if args.smoke_test and args.core else CORE_PATH
    core_path = os.path.abspath(core_path)
    if not os.path.isfile(core_path):
        print(f"core executable does not exist: {core_path}", file=sys.stderr)
        return 1
    version = _read_version()
    app = Gtk.Application(application_id=APP_ID, flags=Gio.ApplicationFlags.NON_UNIQUE)
    window_ref = {}

    def add_action(name, callback):
        action = Gio.SimpleAction.new(name, None)
        action.connect("activate", callback)
        app.add_action(action)

    def activate(_app):
        window = window_ref.get("window")
        if window is None:
            window = create_window(core_path, version)
            window._agent_farm_smoke = args.smoke_test
            window_ref["window"] = window
        window.present()
        if window._agent_farm_pid is None:
            window._agent_farm_spawn()
        if window._agent_farm_pid is None:
            return
        window._agent_farm_terminal.grab_focus()
        if window._agent_farm_smoke:
            focused = window.get_focus()
            focused_name = type(focused).__name__ if focused is not None else "none"
            print(f"GTK/VTE host ready; focused={focused_name}", flush=True)

    def restart(_action, _param):
        window = window_ref.get("window")
        if window:
            if window._agent_farm_pid is not None:
                window._agent_farm_stop(restart=True)
            else:
                window._agent_farm_spawn()
                window._agent_farm_terminal.grab_focus()

    def open_logs(_action, _param):
        from pathlib import Path
        state = os.environ.get("XDG_STATE_HOME", "")
        base = Path(state) if state and os.path.isabs(state) else Path.home() / ".local" / "state"
        Gio.AppInfo.launch_default_for_uri((base / "agent-farm").as_uri(), None)

    def about(_action, _param):
        dialog = Gtk.AboutDialog(transient_for=window_ref.get("window"), modal=True)
        dialog.set_program_name("Agent Farm")
        dialog.set_version(version)
        dialog.set_comments("Monitor Claude Code sessions")
        dialog.set_logo_icon_name("agent-farm")
        dialog.present()

    def quit_app(_action, _param):
        window = window_ref.get("window")
        if window:
            window.close()
        else:
            app.quit()

    add_action("restart", restart)
    add_action("open-logs", open_logs)
    add_action("about", about)
    add_action("quit", quit_app)
    app.connect("activate", activate)
    result = app.run([])
    window = window_ref.get("window")
    if args.smoke_test and window is not None:
        return window._agent_farm_exit_code
    return result


if __name__ == "__main__":
    raise SystemExit(main())
