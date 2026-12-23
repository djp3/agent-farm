# AGENTS.md

Deterministic (no LLM) desktop monitor for Claude Code, Codex and OpenCode sessions. The core is one
Textual app (`main.py`, ~2800 lines) shared by every platform; native hosts wrap it:
`macos/` (Swift, SwiftTerm + Sparkle) and `linux/agent_farm.py` (GTK 4 / VTE). Flat module
layout — no packages, top-level imports (`import main`, `from collector import ...`);
`pytest.ini` sets `pythonpath = .`.

`DEVELOPMENT.md` is the authoritative dev doc (build, release, platform details); this file
only carries what an agent would otherwise guess wrong.

## Commands

```sh
python3.14 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-build.txt   # app + build deps, same venv
.venv/bin/python -m pip install --require-hashes -r requirements-test.lock   # for tests
.venv/bin/python -m pytest -q                     # full suite, ~6 min
.venv/bin/python -m pytest tests/test_limits.py::test_name -q   # focused
./supervisor.sh                                   # run main.py, hot-reloads on .py changes
.venv/bin/python collector.py                     # one-shot data dump, for debugging
```

- No linter, formatter or typechecker is configured. Do not add or hunt for one.
- `supervisor.sh` ignores `.venv`, `build`, `dist`, `.build`, `.sparkle-tools` (so building
  doesn't restart your running monitor). Edits to `supervisor.py` itself need a manual restart.
- The Linux GTK host tests need system packages (`python3-gi`, `gir1.2-gtk-4.0`,
  `gir1.2-vte-3.91`, `xvfb`, `mutter`, ... — list in `DEVELOPMENT.md` § Linux development).

## Python version

- The core is built with **Python 3.14 exactly** (`BUILD_PYTHON` in `scripts/check_requirements.py`);
  both build scripts and both CI workflows are held to it. A venv on any other Python fails the build.
- Exception: `linux/agent_farm.py` (the GTK host) runs under the **system** `/usr/bin/python3`,
  because the `python3-gi` bindings are built for it.

## Dependency locking (do not freehand)

- `requirements.txt` / `requirements-build.txt`: exact pins only — `scripts/check_requirements.py`
  (run by both builds) refuses anything else.
- `requirements.lock`: full transitive set with hashes; release and CI install it with
  `--require-hashes`. `requirements-test.lock` is compiled **after** `requirements.lock`
  (its `-c requirements.lock` constraint in `requirements-test.txt` keeps shared packages aligned).
- To upgrade a library: bump its pin, then regenerate the lock, run tests, commit all together:

  ```sh
  .venv/bin/pip-compile --generate-hashes --strip-extras --allow-unsafe \
      -o requirements.lock requirements.txt requirements-build.txt
  ```

## Rules the test suite enforces (breaking these fails CI)

- **No `sys.platform` outside `desktop.py`, `mac_desktop.py`, `linux_desktop.py`**
  (`tests/test_desktop.py`). Platform differences belong behind the `Desktop` / `SessionHost`
  interfaces; add a new platform as a sibling module named in `desktop.current()`.
- **Platform modules import only `desktop` and `helpers`** from this repo — the collector asks
  the platform for the log folder while the collector is still loading.
- **Tests never touch the developer's real machine**: autouse fixtures in `tests/conftest.py`
  fake the iTerm2 connection, the settings file (`AGENT_FARM_SETTINGS` → tmp), the Codex events
  file and agent-grange pushes. Keep new app-launching tests inside that pattern.
- **Build output (`.build`, `build`, `dist`, `__pycache__`) must never be tracked and must be
  gitignored wherever it appears** (`tests/test_repo_hygiene.py`).
- **README.md and DEVELOPMENT.md contain test-asserted claims** (`tests/test_linux_docs.py`);
  keep them accurate when editing.
- The window title must stay `🌾 agent-farm v<VERSION>` with the version from the `VERSION` file
  (`tests/test_version.py`).

## Testing quirks

- Plain pytest; no snapshot directory. UI tests drive Textual with `asyncio.run(go())` around
  `app.run_test(size=(120, 40))` — see `tests/test_focus_async.py` for the pattern. Fixtures live
  in `tests/data/`.
- **Flaky**: the Linux window smoke tests (`tests/test_linux_app.py`, parts of
  `tests/test_linux_desktop.py`) run a real GTK window under Xvfb on timed steps. They intermittently
  fail under load — rerun before investigating.
- `tests/test_release.py` exercises `scripts/release.sh` with stand-ins; `tests/test_build_checks.py`
  exercises the build guards.

## Runtime gotchas

- `main.py` handles `--codex-hook` **before its other imports** (Codex waits on it for every
  event). Never move imports above that block.
- Env vars: `AGENT_FARM_SETTINGS`, `AGENT_FARM_ORDER`, `AGENT_FARM_USAGE`,
  `AGENT_FARM_CODEX_EVENTS_FILE`, `AGENT_FARM_OPENCODE_DB` (moves the OpenCode database agent-farm
  reads), `AGENT_FARM_VERSION` (set by the packaged app), `AGENT_FARM_CORE`
  (what `swift run` executes). Pre-rename `CLAUDE_MONITOR_*` names are still read for one release.
- From a checkout, settings are `settings.json` next to the code and logs go to `logs/`.
- One-run overrides: `main.py --usage --order activity`. Codex hook management:
  `--install-codex-hooks` / `--remove-codex-hooks` / `--print-codex-hooks`.
- The agent-grange reporting contract (`grange.py`) lives in the sibling agent-grange repo's
  `docs/requirements.md` §4.1 and §5.1, not here.

## Releases (read DEVELOPMENT.md § Releasing first)

- `VERSION` is the single source of the version; each release is a tag `v<VERSION>` with notes in
  `release-notes/<VERSION>.md`. `scripts/release.sh` refuses a dirty tree, an existing tag, or a
  missing notes file. Don't cut a release unless explicitly asked.

## Style

- Match the existing voice: full-sentence docstrings and comments, prose-style test names
  (`test_a_test_never_sees_the_real_settings_file`). Public-facing text (README, release notes)
  uses made-up numbers and names — the repo is public.