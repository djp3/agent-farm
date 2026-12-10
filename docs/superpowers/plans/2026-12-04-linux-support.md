# Linux Support Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a native Linux desktop app and Ubuntu 24.04-compatible `.deb` while retaining the existing Python monitor and macOS app.

**Architecture:** Keep `main.py` and the Textual UI as the shared monitoring core. Add Linux XDG-path and X11-focus support, then host the PyInstaller core in a GTK/VTE desktop shell launched with system Python; assemble and publish that shell and core as a `.deb`.

**Tech Stack:** Python 3.12+ core, PyInstaller onedir, GTK 3 / VTE 2.91 via PyGObject, `wmctrl` for best-effort X11 activation, Debian package tools, GitHub Actions. GTK 3, VTE 2.91, PyGObject, and `wmctrl` are present on the current Linux Mint 22.3 target.

**Spec:** `docs/superpowers/specs/2026-12-04-linux-support-design.md`

## Global Constraints

- The first Linux target is Linux Mint 22.3 (Ubuntu 24.04 base), x86_64, Cinnamon on X11.
- Build a `.deb` for Ubuntu 24.04 x86_64 compatibility and verify it on Linux Mint 22.3.
- Keep monitoring, transcript parsing, usage aggregation, ordering, and the Textual UI in the existing Python core.
- Keep the current macOS wrapper and its behavior unchanged.
- Linux configuration is stored under `$XDG_CONFIG_HOME/agent-farm` (default `~/.config/agent-farm`); logs/state are stored under `$XDG_STATE_HOME/agent-farm` (default `~/.local/state/agent-farm`).
- External-terminal focus on X11 is best-effort; do not claim universal support across terminal emulators or window managers.
- Treat Wayland external-window focusing as unsupported in the first release.
- Linux plan-limit authentication uses Claude Code's credentials file. No Linux Keychain equivalent is introduced.
- Package-manager updates replace the app; the Linux shell does not implement a self-updater.
- Flatpak, AppImage, RPM packages, and a general multi-distro support promise are out of scope for the first release.

## Review Focus

- **Unset, relative, or malformed XDG roots:** use XDG defaults for unset/non-absolute values; do not write into the checkout or a relative path. Test in Task 1.
- **Custom Claude config/secure-storage directories:** preserve `CLAUDE_CONFIG_DIR` and `CLAUDE_SECURESTORAGE_CONFIG_DIR` resolution for Linux credentials and session discovery. Run the existing custom-path tests in `tests/test_limits.py` in Task 2.
- **Vanishing or unreadable processes during collection:** continue collecting other sessions and return an unavailable focus result rather than raising. Test process disappearance/permission failure in Task 2.
- **X11 missing, Wayland session, multiple matching windows, or missing `wmctrl`:** do not activate an unrelated window or report a false success. Test all four in Task 2.
- **No graphical display or missing GTK/VTE at startup:** show/log a clear startup failure and exit cleanly rather than leaving a blank process. Test in Task 3 and smoke-test the packaged launcher in Task 4.

---

## File Structure

- `apppaths.py` — resolve Linux config and state directories using XDG rules while retaining checkout and macOS paths.
- `linux_desktop.py` — Linux executable discovery and best-effort X11 external-terminal focus; no GTK imports.
- `collector.py` — choose Linux/macOS desktop behavior and preserve the common session/process collector.
- `main.py` — show generic focus capability/status on Linux instead of iTerm2-specific warnings; preserve macOS wording.
- `linux/agent_farm.py` — GTK application and VTE child-process lifecycle.
- `linux/agent-farm.desktop` — desktop launcher; reuse `macos/Resources/rooster.png` as the Linux icon.
- `scripts/build_deb.sh` — build the Linux PyInstaller core and assemble a `.deb` without touching user data.
- `packaging/debian/control` — package metadata and runtime dependencies.
- `tests/test_apppaths.py`, `tests/test_linux_desktop.py`, `tests/test_linux_app.py`, `tests/test_deb_package.py`, `tests/test_linux_docs.py` — unit, package, and documentation contract tests.
- `.github/workflows/linux-ci.yml` — Linux tests and package build on Ubuntu 24.04.
- `.github/workflows/release.yml` — add a Linux artifact-upload job after the existing macOS release job.
- `README.md`, `DEVELOPMENT.md` — Linux installation, runtime behavior, local build, and test instructions.

## Implementation Tasks

### Task 1: XDG paths for packaged Linux runs

**Files:**
- Modify: `apppaths.py`
- Test: `tests/test_apppaths.py`
- Test: `tests/test_version.py`

**Interfaces:**
- `apppaths.data_dir() -> Path` returns the Linux config directory for frozen Linux runs.
- `apppaths.log_dir() -> Path` returns the Linux state directory for frozen Linux runs.
- Existing checkout-mode paths and macOS frozen paths remain unchanged.

- [ ] **Step 1: Write the XDG behavior tests**

```python
import apppaths


def test_frozen_linux_paths_follow_xdg(monkeypatch, tmp_path):
    monkeypatch.setattr(apppaths, "FROZEN", True)
    monkeypatch.setattr(apppaths.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))

    assert apppaths.data_dir() == tmp_path / "cfg" / "agent-farm"
    assert apppaths.log_dir() == tmp_path / "state" / "agent-farm"


def test_frozen_linux_paths_use_defaults_for_relative_xdg_values(monkeypatch, tmp_path):
    monkeypatch.setattr(apppaths, "FROZEN", True)
    monkeypatch.setattr(apppaths.sys, "platform", "linux")
    monkeypatch.setattr(apppaths.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative-config")
    monkeypatch.setenv("XDG_STATE_HOME", "relative-state")

    assert apppaths.data_dir() == tmp_path / ".config" / "agent-farm"
    assert apppaths.log_dir() == tmp_path / ".local" / "state" / "agent-farm"


def test_checkout_paths_stay_next_to_code(monkeypatch, tmp_path):
    monkeypatch.setattr(apppaths, "FROZEN", False)
    monkeypatch.setattr(apppaths, "CODE_DIR", tmp_path)
    assert apppaths.data_dir() == tmp_path
    assert apppaths.log_dir() == tmp_path / "logs"


def test_frozen_macos_paths_are_unchanged(monkeypatch, tmp_path):
    monkeypatch.setattr(apppaths, "FROZEN", True)
    monkeypatch.setattr(apppaths.sys, "platform", "darwin")
    monkeypatch.setattr(apppaths.Path, "home", lambda: tmp_path)
    assert apppaths.data_dir() == tmp_path / "Library" / "Application Support" / "agent-farm"
    assert apppaths.log_dir() == tmp_path / "Library" / "Logs" / "agent-farm"
```

- [ ] **Step 2: Run the tests and verify the Linux cases fail**

Run: `pytest tests/test_apppaths.py -q`
Expected: the new tests fail because frozen paths still point at macOS `~/Library`.

- [ ] **Step 3: Implement platform-aware frozen paths**

In `apppaths.py`, add a helper that accepts an XDG variable and default relative path. Use the environment value only when it is non-empty and absolute; otherwise use `Path.home() / default`. In `log_dir()` and `data_dir()`, branch on `FROZEN` first, then `sys.platform == "linux"`, leaving the existing macOS branch and checkout branch as they are:

```python
def _xdg_dir(variable: str, default: str) -> Path:
    value = os.environ.get(variable, "")
    path = Path(value) if value else Path()
    if not path.is_absolute():
        path = Path.home() / default
    return path / APP_NAME
```

Use `_xdg_dir("XDG_CONFIG_HOME", ".config")` for settings and `_xdg_dir("XDG_STATE_HOME", ".local/state")` for logs.

- [ ] **Step 4: Run path and existing version tests**

Run: `pytest tests/test_apppaths.py tests/test_version.py -q`
Expected: PASS, including unchanged checkout and macOS-path tests.

- [ ] **Step 5: Commit**

```bash
git add apppaths.py tests/test_apppaths.py tests/test_version.py
git commit -m "feat: use XDG paths for Linux app data"
```

### Task 2: Linux process tools, terminal focus, and UI status

**Files:**
- Create: `linux_desktop.py`
- Modify: `collector.py`
- Modify: `main.py`
- Test: `tests/test_linux_desktop.py`
- Test: `tests/test_tools.py`
- Test: `tests/test_shells.py`

**Interfaces:**
- `linux_desktop.find_git() -> str` returns the PATH-resolved git executable or `""`.
- `linux_desktop.focus_available() -> tuple[bool, str]` reports whether X11 and `wmctrl` are available, with a user-safe explanation.
- `linux_desktop.focus_session(pid: int, tty: str, label: str = "") -> tuple[bool, str]` activates a uniquely identified X11 terminal window or returns `(False, reason)`.
- `linux_desktop._window_list() -> list[tuple[str, int]]` parses X11 window IDs and process IDs from `wmctrl -lp`; `_matching_windows(pid) -> list[str]` returns matching IDs.
- `Collector.focus_status() -> tuple[bool, str]` exposes platform-neutral focus availability and its explanation to the UI.
- `Collector.focus_instance(inst, label="") -> tuple[bool, str]` dispatches to the Linux adapter on Linux and the existing iTerm2/Claude app behavior on macOS.
- Linux collectors use a no-op TTY map for terminal lookup and never start the iTerm2 API loop, even if the `iterm2` Python package is installed.
- `main.fleet_line(..., focus_label="iTerm2")` uses a platform-appropriate unavailable message while retaining the existing default macOS copy; `main.fleet_tooltip(..., focus_words="")` adds platform-specific details.
- The Linux fleet line and tooltip do not say “iTerm2 missing”; macOS fleet text remains unchanged.

- [ ] **Step 1: Write tests for git discovery and X11 focus outcomes**

```python
import subprocess

import linux_desktop
import pytest


@pytest.fixture(autouse=True)
def focus_enabled(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.setattr(linux_desktop.shutil, "which", lambda name: "/usr/bin/wmctrl")
    monkeypatch.setattr(linux_desktop, "_session_tty_matches", lambda pid, tty: True)


def test_find_git_uses_path(monkeypatch):
    monkeypatch.setattr(linux_desktop.shutil, "which", lambda name: "/usr/bin/git" if name == "git" else None)
    assert linux_desktop.find_git() == "/usr/bin/git"


def test_focus_session_refuses_when_no_matching_window(monkeypatch):
    monkeypatch.setattr(linux_desktop, "_matching_windows", lambda pid: [])
    assert linux_desktop.focus_session(100, "/dev/pts/3") == (False, "no terminal window matched this session")

def test_window_list_parses_titles_with_spaces(monkeypatch):
    monkeypatch.setattr(linux_desktop.shutil, "which", lambda name: "/usr/bin/wmctrl")
    monkeypatch.setattr(linux_desktop.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 0, "0x01200004  0  3439  host  Agent Farm — Monitor\n", ""
    ))
    assert linux_desktop._window_list() == [("0x01200004", 3439)]

def test_focus_is_unavailable_without_x11_or_on_wayland(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    assert linux_desktop.focus_available() == (False, "X11 terminal focus is unavailable on Wayland")

def test_focus_is_unavailable_without_display(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    assert linux_desktop.focus_available() == (False, "no X11 display is available")

def test_focus_is_unavailable_when_wmctrl_is_missing(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.setattr(linux_desktop.shutil, "which", lambda name: None)
    assert linux_desktop.focus_available() == (False, "wmctrl is not installed")


def test_focus_session_does_not_guess_when_multiple_windows_match(monkeypatch):
    monkeypatch.setattr(linux_desktop, "_matching_windows", lambda pid: ["0x01", "0x02"])
    assert linux_desktop.focus_session(100, "/dev/pts/3") == (
        False, "multiple terminal windows matched; cannot choose the session window"
    )

def test_focus_session_handles_a_process_that_exited(monkeypatch):
    monkeypatch.setattr(linux_desktop, "_matching_windows", lambda pid: (_ for _ in ()).throw(
        linux_desktop.psutil.NoSuchProcess(pid)
    ))
    ok, reason = linux_desktop.focus_session(100, "/dev/pts/3")
    assert not ok and "process" in reason

def test_focus_session_handles_an_unreadable_process(monkeypatch):
    monkeypatch.setattr(linux_desktop, "_matching_windows", lambda pid: (_ for _ in ()).throw(
        linux_desktop.psutil.AccessDenied(pid)
    ))
    ok, reason = linux_desktop.focus_session(100, "/dev/pts/3")
    assert not ok and "process" in reason


def test_focus_session_activates_only_a_unique_match(monkeypatch):
    calls = []
    monkeypatch.setattr(linux_desktop, "_matching_windows", lambda pid: ["0x01"])
    monkeypatch.setattr(linux_desktop.subprocess, "run", lambda cmd, **kw: (
        calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
    ))
    assert linux_desktop.focus_session(100, "/dev/pts/3") == (True, "")
    assert calls == [["/usr/bin/wmctrl", "-ia", "0x01"]]
```

- [ ] **Step 2: Run the Linux adapter tests and verify they fail**

Run: `pytest tests/test_linux_desktop.py -q`
Expected: FAIL because `linux_desktop.py` and its functions do not exist yet.

- [ ] **Step 3: Implement the Linux adapter**

Implement `find_git()` with `shutil.which("git")`. Implement `focus_available()` by checking `XDG_SESSION_TYPE`, `DISPLAY`, and resolving `wmctrl`; distinguish Wayland, no X11 display, and missing `wmctrl`. Implement `_window_list()` by running `wmctrl -lp` with a short timeout and parsing window ID/PID pairs. Before focusing, verify `psutil.Process(pid).terminal()` still matches the instance's recorded `tty` so a stale/reused PID is not activated. Implement `_matching_windows(pid)` by finding the Claude PID's live parent chain with `psutil` and matching window PIDs against that chain. If the process disappears, permissions prevent inspection, the TTY differs, or zero/multiple windows match, return a failure reason without activating anything. Run `wmctrl -ia <window-id>` only for a unique match; catch command errors and return a bounded user-facing reason.

- [ ] **Step 4: Add failing collector dispatch and UI copy tests**

Add these assertions to platform tests:

```python
def test_collector_focuses_linux_session_through_adapter(monkeypatch):
    import collector
    calls = []
    monkeypatch.setattr(collector.sys, "platform", "linux")
    monkeypatch.setattr(collector.linux_desktop, "focus_session",
                        lambda pid, tty, label="": calls.append((pid, tty, label)) or (True, ""))
    inst = collector.Instance(pid=100, tty="/dev/pts/3")
    assert collector.Collector().focus_instance(inst, "test") == (True, "")
    assert calls == [(100, "/dev/pts/3", "test")]
```

Add these UI assertions in `tests/test_shells.py`:

```python
def test_linux_focus_status_does_not_show_iterm_copy():
    line = main.fleet_line([], False, 0, False, focus_label="terminal focus")
    tip = main.fleet_tooltip(
        [], get_ordering(main.DEFAULT_ORDERING), 0, False,
        focus_words="terminal focus unavailable on Wayland",
    )
    assert "iTerm2" not in line.plain and "it2 missing" not in line.plain
    assert "terminal focus unavailable" in line.plain
    assert "terminal focus unavailable on Wayland" in tip
```

Also test that Linux TTY parsing maps `100 pts/3` to `"/dev/pts/3"` and that `Collector()` on Linux does not construct/start the iTerm2 API loop even though the `iterm2` package is installed.

- [ ] **Step 5: Implement collector dispatch and Linux-neutral UI status**

In `collector.py`, use `linux_desktop.find_git()` for Linux and preserve the current Homebrew/Xcode path on macOS. Initialize the existing `ITerm2Map` only on macOS; on Linux provide a no-op TTY lookup so `_fill_instance()` can keep using a common lookup shape without importing or starting iTerm2. Route `Collector.focus_instance()` to `linux_desktop.focus_session(inst.pid, inst.tty, label)` on Linux and implement `Collector.focus_status()` with the same `(bool, str)` result. Do not change the iTerm2 implementation.

In `main.py`, add `focus_label="iTerm2"` to `fleet_line()` and a `focus_words` argument to `fleet_tooltip()`. Preserve the existing macOS default output. On Linux, omit the iTerm2 heart and present the adapter's focus availability/reason in the fleet tooltip; do not show an iTerm2-specific warning. Keep focus execution on the existing background worker. Update the action label/log/notification to say “terminal” rather than “iTerm2” on Linux, and never announce that a session was focused unless the adapter returned success.

- [ ] **Step 6: Run collector, Linux, and iTerm2 regression tests**

Run: `pytest tests/test_linux_desktop.py tests/test_tools.py tests/test_shells.py tests/test_iterm.py tests/test_focus_async.py tests/test_limits.py -q`
Expected: PASS; macOS-specific iTerm2 order and retry tests remain unchanged.

- [ ] **Step 7: Commit**

```bash
git add linux_desktop.py collector.py main.py tests/test_linux_desktop.py tests/test_tools.py tests/test_shells.py
git commit -m "feat: add Linux session discovery and focus support"
```

### Task 3: GTK/VTE desktop host

**Files:**
- Create: `linux/agent_farm.py`
- Test: `tests/test_linux_app.py`

**Interfaces:**
- `linux/agent_farm.py` exposes `create_window(core_path: str, version: str) -> Gtk.ApplicationWindow` for testable host construction.
- The installed host runs under `/usr/bin/python3` with PyGObject and GTK 3 / VTE 2.91; the child is the packaged PyInstaller core.
- Normal launch always starts `/usr/lib/agent-farm/core/agent-farm-core`; the host reads `/usr/lib/agent-farm/VERSION` and sets `AGENT_FARM_VERSION` for that child.
- The host passes `AGENT_FARM_VERSION` and the inherited XDG/Claude environment to the core.

- [ ] **Step 1: Write host construction and lifecycle tests**

Use `/usr/bin/python3` in a subprocess so CI tests the system PyGObject bindings supplied by apt, independently of the Python virtualenv:

```python
import os
import subprocess


def test_linux_host_builds_and_closes_under_xvfb(tmp_path):
    core = tmp_path / "fake-core"
    core.write_text("#!/bin/sh\nexit 0\n")
    core.chmod(0o755)
    env = {**os.environ, "GDK_BACKEND": "x11"}
    run = subprocess.run(
        ["xvfb-run", "-a", "/usr/bin/python3", "linux/agent_farm.py",
         "--smoke-test", "--core", str(core)],
        capture_output=True, text=True, env=env, timeout=15,
    )
    assert run.returncode == 0, run.stderr
    assert "GTK/VTE host ready" in run.stdout
```

Add a second test with `--smoke-test --core <missing-path>` and assert that the host reports the missing core clearly and exits nonzero. Add a no-display test that unsets both `DISPLAY` and `WAYLAND_DISPLAY`, runs the host in smoke-test mode, and asserts a concise startup diagnostic and nonzero exit instead of an unhandled traceback. Add an import-failure test with a temporary `gi.py` that raises `ImportError`; assert a GTK/VTE dependency diagnostic rather than a traceback.

- [ ] **Step 2: Run host tests and verify they fail**

Run: `pytest tests/test_linux_app.py -q`
Expected: FAIL because the GTK/VTE host does not exist.

- [ ] **Step 3: Implement the GTK application and VTE lifecycle**

Create a `Gtk.Application` with a single native window and `Vte.Terminal`. Spawn the core using VTE's child-spawn API and an absolute packaged executable path. Add native application actions for Restart Monitor, Open Log Folder (using GTK's URI/default-handler API), About, and Quit; keep monitor settings and controls in the existing Textual interface. On close/quit, terminate the child and wait for its exit. On unexpected child exit, retain the window and display a clear status/restart action. Validate the VTE introspection API against the installed VTE 2.91 bindings on the target. Catch missing GTK/VTE imports at startup and print a concise actionable diagnostic to stderr.

Support `--smoke-test --core <path>` only as an explicit test invocation: smoke-test mode must create GTK/VTE widgets, spawn that child, confirm host readiness, and exit after the child exits. Normal launches ignore this test option and always use the fixed packaged core path.

- [ ] **Step 4: Run GTK host tests**

Run: `pytest tests/test_linux_app.py -q`
Expected: PASS under Xvfb with no visible desktop required.

- [ ] **Step 5: Commit**

```bash
git add linux/agent_farm.py tests/test_linux_app.py
git commit -m "feat: add GTK and VTE Linux desktop host"
```

### Task 4: Build and verify the `.deb`

**Files:**
- Create: `scripts/build_deb.sh`
- Create: `packaging/debian/control`
- Create: `linux/agent-farm.desktop`
- Test: `tests/test_deb_package.py`

**Interfaces:**
- `scripts/build_deb.sh` reads `VERSION`, builds `dist/python/agent-farm-core/agent-farm-core`, and emits `dist/agent-farm_<VERSION>_amd64.deb`.
- `scripts/build_deb.sh --output-dir DIR` emits the package to `DIR` for tests; omitting the option uses `dist/`.
- `dpkg-deb -f <package> Package Version Architecture Depends` reports `agent-farm`, the repository version, `amd64`, and all declared GTK/VTE/Python runtime dependencies.
- The package installs files under `/usr/lib/agent-farm`, the desktop entry under `/usr/share/applications`, and the existing rooster icon under `/usr/share/icons/hicolor/512x512/apps`; it does not install or modify user settings/logs.
- Install the PyInstaller onedir tree at `/usr/lib/agent-farm/core/`, its executable at `/usr/lib/agent-farm/core/agent-farm-core`, and the version file at `/usr/lib/agent-farm/VERSION`.

- [ ] **Step 1: Write package metadata contract tests**

```python
import subprocess


def test_deb_contains_launcher_host_core_and_runtime_dependencies(built_deb):
    fields = subprocess.run(
        ["dpkg-deb", "-f", str(built_deb), "Package", "Version", "Architecture", "Depends"],
        capture_output=True, text=True, check=True,
    ).stdout
    contents = subprocess.run(
        ["dpkg-deb", "-c", str(built_deb)],
        capture_output=True, text=True, check=True,
    ).stdout
    assert "agent-farm" in fields
    assert "amd64" in fields
    assert "python3-gi" in fields
    assert "gir1.2-vte-2.91" in fields
    assert "./usr/lib/agent-farm/core/agent-farm-core" in contents
    assert "./usr/lib/agent-farm/VERSION" in contents
    assert "./usr/lib/agent-farm/linux/agent_farm.py" in contents
    assert "./usr/share/applications/agent-farm.desktop" in contents
    assert "./usr/share/icons/hicolor/512x512/apps/agent-farm.png" in contents
    assert "./usr/share/doc/agent-farm/copyright" in contents
    assert "./usr/share/doc/agent-farm/NOTICE-noto-emoji.txt" in contents
```

Implement the fixture as:

```python
import subprocess

import pytest


@pytest.fixture(scope="session")
def built_deb(tmp_path_factory):
    output = tmp_path_factory.mktemp("deb")
    subprocess.run(["scripts/build_deb.sh", "--output-dir", str(output)], check=True)
    packages = list(output.glob("agent-farm_*_amd64.deb"))
    assert len(packages) == 1
    return packages[0]
```

- [ ] **Step 2: Run package tests and verify they fail**

Run: `pytest tests/test_deb_package.py -q`
Expected: FAIL because no package builder or metadata exists.

- [ ] **Step 3: Define package metadata and desktop integration**

Add a Debian control file with package name `agent-farm`, version substitution from `VERSION`, architecture `amd64`, and dependencies on Python 3, PyGObject, GTK 3 introspection, VTE 2.91 introspection, GTK 3 runtime, VTE runtime, and `wmctrl`. Add a desktop entry that launches `/usr/bin/python3 /usr/lib/agent-farm/linux/agent_farm.py`, uses the installed `agent-farm` PNG icon, and categorizes the app as Utility.

- [ ] **Step 4: Implement the package build script**

The script accepts optional `--output-dir DIR` (default `dist/`) for isolated tests. It must fail on missing `.venv/bin/python`, missing pinned requirements, failed core `--help`, or missing package tools. Build the PyInstaller onedir core using `packaging/agent-farm-core.spec`; copy that onedir tree to `/usr/lib/agent-farm/core/`, the GTK host to `/usr/lib/agent-farm/linux/agent_farm.py`, the version file to `/usr/lib/agent-farm/VERSION`, the desktop entry, existing rooster PNG, `LICENSE` as `/usr/share/doc/agent-farm/copyright`, and `macos/Resources/NOTICE-noto-emoji.txt` to the corresponding doc directory in a temporary package root. Substitute `VERSION` into package metadata and call `dpkg-deb --root-owner-group --build`. Use a temporary staging directory with a cleanup trap. Do not write to `$HOME`, create settings, or assume root privileges. Package outputs are already ignored by the existing `dist/` rule.

- [ ] **Step 5: Run the package tests and a clean package build**

Run: `pytest tests/test_deb_package.py -q`
Expected: PASS; `dpkg-deb` can inspect the resulting package and all expected files are present.

Run: `scripts/build_deb.sh`
Expected: exit 0 and a versioned `.deb` appears under `dist/`.

- [ ] **Step 6: Install and smoke-test the package on the target**

On Linux Mint 22.3, install with `sudo apt install ./dist/agent-farm_<VERSION>_amd64.deb`, launch from the application menu, verify the embedded monitor starts, and verify config/log files are created only under XDG directories. Then remove and reinstall the package and confirm those user files remain.

- [ ] **Step 7: Commit**

```bash
git add scripts/build_deb.sh packaging/debian/control linux/agent-farm.desktop tests/test_deb_package.py
git commit -m "build: package agent-farm for Ubuntu and Linux Mint"
```

### Task 5: Linux CI and release artifact upload

**Files:**
- Create: `.github/workflows/linux-ci.yml`
- Modify: `.github/workflows/release.yml`
- Test: `tests/test_release.py`

**Interfaces:**
- Linux CI runs on Ubuntu 24.04 x86_64 for pull requests and pushes, installs GTK/VTE/PyGObject/Xvfb package dependencies, runs tests, and builds/inspects the `.deb`.
- The existing macOS release job remains the release/tag creator.
- A dependent Ubuntu release job builds the same `VERSION` package and uploads `dist/agent-farm_<VERSION>_amd64.deb` to the already-created `v<VERSION>` GitHub release.

- [ ] **Step 1: Add a workflow contract test**

Add a test to `tests/test_release.py` that uses standard-library regex/string checks on the workflow YAML and asserts the Linux artifact job uses `ubuntu-24.04`, depends on the macOS release job, builds the Debian package, and uploads the versioned `.deb`. Do not add a YAML parser dependency. Keep existing release-script tests intact.

- [ ] **Step 2: Run the workflow test and verify it fails**

Run: `pytest tests/test_release.py -q`
Expected: FAIL because no Linux CI/release job exists.

- [ ] **Step 3: Add Linux pull-request CI**

Create `.github/workflows/linux-ci.yml` for `pull_request` and pushes to the primary branch. Install system GTK 3, VTE 2.91, PyGObject, `wmctrl`, `xvfb`, `xauth`, and Debian package tools. Set up Python 3.12 using the same pinned `actions/setup-python` revision as the macOS workflow. Create `.venv`, install `requirements.lock` with `--require-hashes`, install pytest into that venv, and run `.venv/bin/python -m pytest -q`. Run the GTK host smoke test under Xvfb using system `/usr/bin/python3`, build the `.deb`, and inspect its metadata. Use the same pinned `actions/checkout` revision already used by the macOS workflow.

- [ ] **Step 4: Add Linux release upload after macOS publishes**

Add an Ubuntu job to `.github/workflows/release.yml` with `needs: release`. Check out the workflow commit, install the same package dependencies, set up Python 3.12, create `.venv`, install `requirements.lock` with `--require-hashes`, run `scripts/build_deb.sh`, compute `TAG="v$(tr -d '[:space:]' < VERSION)"`, and run `gh release upload "$TAG" "dist/agent-farm_$(tr -d '[:space:]' < VERSION)_amd64.deb" --clobber` with `GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}` and `contents: write`. Do not move tag/release creation out of the existing macOS job.

- [ ] **Step 5: Run release and workflow tests**

Run: `pytest tests/test_release.py tests/test_build_checks.py -q`
Expected: PASS; existing macOS release preflight tests still pass and the Linux workflow contract is enforced.

- [ ] **Step 6: Commit**

```bash
git add .github/workflows/linux-ci.yml .github/workflows/release.yml tests/test_release.py
git commit -m "ci: build and publish Linux packages"
```

### Task 6: User and developer documentation

**Files:**
- Modify: `README.md`
- Modify: `DEVELOPMENT.md`
- Test: `tests/test_linux_docs.py`

**Interfaces:**
- README installation instructions distinguish macOS app downloads from the Linux `.deb`.
- Development documentation names GTK/VTE/PyGObject system dependencies, the Linux test command, and package build command.

- [ ] **Step 1: Write documentation assertions**

Create `tests/test_linux_docs.py` with these focused assertions for stable promises:

```python
from pathlib import Path


def test_readme_documents_linux_deb_and_focus_limitations():
    readme = Path("README.md").read_text()
    assert "Ubuntu 24.04" in readme and "Linux Mint 22.3" in readme
    assert "agent-farm_<VERSION>_amd64.deb" in readme
    assert "best-effort" in readme and "Wayland" in readme


def test_development_docs_name_linux_paths_and_build_command():
    docs = Path("DEVELOPMENT.md").read_text()
    assert "$XDG_CONFIG_HOME/agent-farm" in docs
    assert "$XDG_STATE_HOME/agent-farm" in docs
    assert "scripts/build_deb.sh" in docs
    assert "VTE" in docs and "PyGObject" in docs
```

Avoid assertions on prose layout.

- [ ] **Step 2: Run the documentation tests and verify they fail**

Run: `pytest tests/test_linux_docs.py -q`
Expected: the new assertions fail until the Linux support documentation is added.

- [ ] **Step 3: Document Linux use and development**

Update the README download/install section with GitHub release `.deb` instructions for Ubuntu 24.04 x86_64 and Linux Mint 22.3. Explain that external terminal focus is best-effort on X11 and not supported on Wayland in the first release. Document XDG config/state locations and note package removal preserves user data. In `DEVELOPMENT.md`, add system dependency installation for GTK/VTE/PyGObject, the Linux pytest command, the `scripts/build_deb.sh` command, and the Mint desktop smoke-test checklist. Keep macOS build and release instructions unchanged.

- [ ] **Step 4: Run docs and full cross-platform regression tests**

Run: `pytest -q`
Expected: PASS on the Linux development environment, including existing macOS script/unit stand-ins.

Run on a macOS runner: `python3 -m pytest -q`
Expected: PASS; current macOS behavior remains intact.

- [ ] **Step 5: Commit**

```bash
git add README.md DEVELOPMENT.md tests/test_linux_docs.py
git commit -m "docs: document Linux installation and development"
```

## Spec Coverage Self-Review

- Native menu launcher, GTK/VTE host, and Python core lifecycle: Task 3.
- XDG config/state paths and override behavior: Task 1.
- Linux executable/process/TTY collection and X11 focus degradation: Task 2.
- Linux-neutral focus messaging and macOS behavior preservation: Task 2.
- Credentials-file auth: existing `limits.py` resolution is retained; Task 2 includes custom Claude directory regression coverage.
- `.deb` dependencies, launcher, icon, user-data safety, and install lifecycle: Task 4.
- Ubuntu 24.04 CI, Mint manual verification, and release attachment: Tasks 4 and 5.
- README and developer instructions: Task 6.
- Wayland, non-target distributions, Flatpak/AppImage/RPM, and self-updating are explicitly out of scope.

## Self-Review: Types and Failure Cases

- `focus_session` and `Collector.focus_instance` both return `(bool, str)`; UI notification consumes that exact shape.
- `find_git` returns a path or empty string, matching the current `git_path()` behavior.
- XDG resolution uses absolute values only and keeps environment overrides separate from source-checkout paths.
- X11 activation is attempted only for a unique matching window; no-match and ambiguous-match cases are covered by tests.
- GTK tests use system Python because apt-provided PyGObject bindings need not be visible to the project virtualenv.
- Package ownership is limited to `/usr`; user settings and logs remain under `$HOME` and survive package removal.
- GNOME Terminal may expose one server PID for multiple windows/tabs; on this target that can make exact-session focus ambiguous, so the app must report unavailable rather than selecting an arbitrary window.
