# Linux Support Design

## Status

Design approved in conversation; awaiting review of this document before implementation planning.

## Goal

Add Linux support to agent-farm while preserving its existing macOS app and release path. The first Linux target is Linux Mint 22.3 (Ubuntu 24.04 base), x86_64, Cinnamon on X11. Produce a native desktop application and a versioned `.deb` package that can be attached to GitHub releases.

## User experience

- Installing the `.deb` adds an application-menu/desktop launcher.
- Launching it opens a GTK desktop window hosting the existing Python/Textual monitor in an embedded VTE terminal.
- The monitor continues to discover Claude Code sessions, transcripts, teams, shells, and usage data using the existing Python core.
- Selecting an external-terminal session attempts to focus its terminal window on X11. This is best-effort: if the terminal/window manager cannot be mapped or activated, the app explains that rather than failing the monitor.
- Claude Desktop sessions that cannot be focused on Linux are reported as unsupported/unavailable, not as collector failures.
- Linux configuration is stored under `$XDG_CONFIG_HOME/agent-farm` (default `~/.config/agent-farm`); logs/state are stored under `$XDG_STATE_HOME/agent-farm` (default `~/.local/state/agent-farm`). `AGENT_FARM_SETTINGS` remains an override.
- Linux plan-limit authentication uses Claude Code's credentials file. No Linux Keychain equivalent is introduced.
- Package-manager updates replace the app; the Linux shell does not implement a self-updater.

## Architecture

### Shared Python core

Keep monitoring, transcript parsing, usage aggregation, ordering, and the Textual UI in the existing Python core. Keep the current macOS wrapper and its behavior unchanged.

Introduce or extend platform adapters for OS-specific paths, executable discovery, process/TTY queries, and focusing a session host. The collector should not need to know details of a particular Linux window manager. Linux-only behavior must degrade gracefully when optional desktop tools or metadata are unavailable.

### Linux desktop shell

Add a GTK/VTE host application that provides the native window, application menus, and embedded terminal in which the bundled Python core runs. The shell should follow the existing macOS wrapper's division of responsibility: it owns desktop integration and process lifecycle; the Python core owns monitoring and the actual interface.

The precise GTK/VTE binding and dependency versions are implementation details to validate against the target distribution before coding. The app must not require the user to open a terminal manually.

### Linux package and release

Build a `.deb` for Ubuntu 24.04 x86_64 compatibility and verify it on Linux Mint 22.3. The package supplies the desktop entry, icon, GTK/VTE host, Python core, and declared runtime dependencies. Attach the versioned artifact to GitHub releases. Keep the existing macOS release workflow intact; Linux packaging and publishing are additive.

Flatpak, AppImage, RPM packages, and a general multi-distro support promise are out of scope for the first release. Flatpak is deferred because the monitor needs access to Claude's host files, process information, and desktop-window focus.

## Linux integration behavior

- Resolve Linux executables through normal system paths rather than macOS absolute paths.
- Use Linux process and TTY information to retain the current session/shell discovery behavior.
- Attempt external terminal focus through a Linux-specific adapter suitable for the X11/Cinnamon target. Do not claim universal support across terminal emulators or window managers.
- Treat Wayland external-window focusing as unsupported in the first release. The app/core should still run there where dependencies allow, with focus reported unavailable.
- Preserve the macOS iTerm2 and Claude Desktop integrations behind the macOS adapter.
- Read plan-limit credentials from Claude Code's credentials file on Linux; never log token contents.

## Failure handling

- Missing optional focus utilities, unsupported terminal mappings, or denied window activation must not prevent session discovery or app startup.
- The user-visible focus result should say when a session could not be brought forward and give a useful reason where available.
- Missing GTK/VTE/runtime package dependencies should be caught by package metadata or a clear startup error, not a silent blank window.
- Existing collector isolation remains: an OS integration error for one session must not blank the rest of the fleet.

## Testing and acceptance criteria

1. Existing macOS tests and build/release checks continue to pass without behavior changes.
2. Unit tests cover Linux path selection, executable selection, Linux process/TTY parsing, and focus-adapter success/failure paths without requiring a live desktop.
3. Linux CI runs the Python test suite and builds the `.deb` on Ubuntu 24.04 x86_64.
4. On Linux Mint 22.3 Cinnamon/X11, install the `.deb`, launch from the desktop menu, and verify:
   - the native host opens and starts the Python core;
   - Claude Code sessions, subagents/teams, shells, and usage data are discovered;
   - settings and logs use the expected XDG paths;
   - selecting a session focuses it when the desktop exposes a usable mapping, and reports a clear unavailable result otherwise;
   - uninstall/reinstall and package upgrade do not remove user settings or logs.
5. On Wayland, if tested, the app may run but must not claim external-terminal focusing works.

## Out of scope

- Rewriting the monitor UI in GTK.
- Replacing or changing the macOS AppKit/SwiftTerm/Sparkle application.
- Flatpak/AppImage/RPM packaging or support for arbitrary distributions.
- Reliable external-window focusing on Wayland.
- Focusing an individual conversation inside Claude Desktop.
- Automatic self-updates on Linux.

## Risks to resolve during implementation planning

- GTK/VTE runtime and Python binding availability must be confirmed for Ubuntu 24.04 and Mint 22.3, including how the host launches the packaged core.
- X11 window-to-process/TTY mapping differs among terminal emulators and window managers; the adapter must remain explicitly best-effort and tested against the actual target desktop.
- The existing collector uses macOS-specific paths and command names in several places; implementation must inventory all such assumptions rather than only changing the obvious focus path.
- Package installation must not make user data depend on package-owned writable directories.
