# Developing agent-farm

The monitor is a Python [Textual](https://textual.textualize.io) program. The Mac app is a
thin native shell around it: a window with a [SwiftTerm](https://github.com/migueldeicaza/SwiftTerm)
terminal that runs a PyInstaller build of the Python code, plus
[Sparkle](https://sparkle-project.org) for updates. Everything the monitor does happens in
Python, so day-to-day development never touches Swift or the bundle. Linux uses a GTK 4 / VTE
2.91 host with the PyGObject bindings around the same core and ships as a Debian package.

## Layout

| path | what |
|------|------|
| `main.py` | the Textual app: tree, detail pane, expiring pane, fleet line, usage panel, settings screen |
| `collector.py` | the passive data layer: registry, transcripts, subagents, the shells under each session, and git; which tab or window holds a session comes from the platform's session host; `python collector.py` prints a one-shot dump |
| `codex_sessions.py`, `codex_status_hook.py` | metadata-only Codex lifecycle hook recorder and the app-server client that resolves exact observed session IDs to titles and working folders; never requests turns or transcript items. Shared by every platform: which `codex` to run comes from `desktop.py`, and where the events are kept from `apppaths.codex_events_file()` |
| `desktop.py` | the platform interface: `Desktop` (where the packaged app keeps its files, which git, where Claude Code keeps its sign-in, where agent-farm keeps a secret of its own (`keep_secret`, `read_secret`: the Mac's Keychain through `security`, Linux's keyring through `secret-tool`, each given the secret on standard input and never on a command line), the process table, the window's wording) and `SessionHost` (what sessions run in, and bringing one forward); `current()` picks this computer's. See [Platforms](#platforms) |
| `mac_desktop.py` | the Mac's side: the iTerm2 tab map over one Python API connection that follows iTerm2's layout announcements (`it2` only as a focus fallback), the Claude app, the Keychain, `~/Library`, the process table in one kernel call, Homebrew's or Apple's git |
| `linux_desktop.py` | Linux's side: best-effort X11 window focus (`wmctrl`, `xprop`), the credentials file, the XDG folders, the process table from `/proc/<pid>/stat`, git (apt's, then `/usr/local`'s) |
| `helpers.py` | the few helpers the collector shares with the platform modules |
| `usage.py` | incremental transcript scanner behind the usage panel: daily tokens and cost, each day's measures by model (what the tip on a day's bar shows), and when each agent was running over the last day, background commands included |
| `projects.py` | which project a folder belongs to: its git repo (worktrees merged, clones merged by origin), else the folder its session started in |
| `expiring.py` | the sessions Claude Code's 30-day cleanup deletes next (by file modification time, as Claude Code judges them), and keep: the app's one write, which sets those times to now |
| `limits.py` | plan limits (the `/usage` windows) from Anthropic's OAuth usage endpoint, with the Claude Code sign-in from the platform's store (the Mac's Keychain; Linux has none) and then the credentials file; opt-in, via system `curl` |
| `ordering.py` | the orderings; an `Ordering` is a tuple of `Tier`s, each with a `match` predicate and a sort `key`; add one and append it to `ORDERINGS` |
| `settings.py` | persisted settings; a new setting is a dataclass field with a default. Also which grange is reported to as agent-farm starts: the settings' address and port, under what `AGENT_FARM_GRANGE` names for one run |
| `address.py` | what is taken for a grange's address and port, typed, saved or from the environment, and how the two are written together. agent-grange-viz has the same module, so the two take the same words |
| `grange.py` | reporting to agent-grange: which sessions go (the patterns from the settings, `reported(name, patterns)`, and `samples(pattern)`, which draws strings a pattern matches from Python's own parse of it), `report()` for the agents, `Reporter` for when a push is due (on a change, 100 s after a statement the grange took, 20 s after one it did not), `History` for when reporting was on and how the grange answered (the band under agents at work), `look()`, which asks the grange which key it remembers for the lead agent (`GET /v1/mesh/gossip`), and `put_statement()`, which signs the list and sends it (`PUT /v1/statement`) to the grange that is held to a TLS key (`held`; `grange_tls.py`), and reads why a grange refused from the code it gives (`refusal_reason`, R5.42; the names are constants in one place), putting right at once what it can: a later statement already taken, or a key serial that has moved; `open_key()` opens the key file with the passphrase typed or the one the system keeps, and `not_ready()` says what is still missing. The grange is the one on this computer unless a `host` is given, and every call to it is signed as the lead agent (`_ask()`), the two that only read included; a call to a host's name runs on a thread of its own, since the system's lookup of a name has no time limit. The contract is agent-grange's `docs/requirements.md` as of release 1.5.0: sections 4.5 and 5.1, 5.7 for the signed call, and 5.8 for the encrypted port |
| `grange_tls.py` | the encrypted connection to a grange (agent-grange's R5.50 to R5.52): TLS 1.3, and `connect()`, which looks at the key a grange shows before anything is sent and raises `NotHeld` for any but the one its address is held to. It only refuses: a person confirms a fingerprint, in the settings panel (`SettingsScreen._show_fingerprint`, `AgentFarm.grange_fingerprint_settled`), and `Settings.grange_tls_keys` keeps it. It uses pyOpenSSL, which runs on the OpenSSL inside the `cryptography` library, and not Python's `ssl`: a grange takes only X25519MLKEM768 and an ML-DSA-44 key, which take OpenSSL 3.5, and Ubuntu 24.04's is 3.0. The tests' granges are served the same way (`tests/tls_standins.py`), and `tests/test_grange_core.py` runs the whole program against one: from source, and in CI the core inside each package (`AGENT_FARM_CORE`) |
| `grange_key.py` | the key agent-farm signs with and what it signs: opening the key file agent-grange's `make new-key` writes (PKCS#8 in PEM under a passphrase, an ML-DSA-44 key written as its seed beside the long key), the text a statement's signature covers (R4.15), and the statement itself; and the text a call's signature covers and the six headers that carry it (R5.44 and R5.45 of agent-grange's requirements for 1.3.0, whose names are constants in one place here); and reading the entry file that lies beside the key file (`entry()`, `entries_beside()`, `Key.entry`; R8.16 and R4.11), which says the key's group, lead agent and key serial, with `misfit()` for a key it says is not the one to report with. The `cryptography` library signs. `tests/data/grange` holds a key made for the tests alone and agent-grange's own example of a signed statement, which the text built here must equal byte for byte |
| `apppaths.py` | where logs and settings live: next to the code from a checkout, else where the platform says (`~/Library` on the Mac, the XDG config and state folders on Linux) |
| `supervisor.py`, `supervisor.sh` | development runner that restarts `main.py` when a `.py` file changes |
| `macos/` | the SwiftPM package for the host app (`Package.swift`, `Sources/AgentFarm`, `Info.plist`). SwiftTerm draws with Metal where it can, at about half the CPU; it draws emoji a little smaller then |
| `linux/` | the GTK/VTE host app (`agent_farm.py`, run by the system's `python3`) and its desktop entry |
| `resources/` | what both apps carry: the icon's rooster artwork and its license notice |
| `packaging/` | the PyInstaller spec, shared by both platforms; `macos/` the hardened-runtime entitlements for the Python side, `debian/` the Debian package's control file |
| `scripts/` | `build_app.sh`, `sign_app.sh`, `release.sh`, `sparkle_tools.sh`, `make_icon.swift`; `build_deb.sh` for Linux, and `attach_deb.sh`, which has each release's `.deb` built and attached; `check_requirements.py`, which both builds run first |
| `.github/workflows/release.yml` | the same release, run on GitHub's macOS runner |
| `.github/workflows/macos-ci.yml` | on every pull request: the tests, and an ad-hoc-signed build of the app, on GitHub's macOS runner |
| `.github/workflows/linux-ci.yml` | on every pull request: the tests, and the Debian package build, on Ubuntu 24.04 |
| `VERSION` | the single source of the version number |

## Running from source

    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    .venv/bin/pip install --require-hashes -r requirements-test.lock   # pytest, for the tests
    ./supervisor.sh                  # runs main.py and hot-reloads it on any .py change
    .venv/bin/python -m pytest       # the test suite
    .venv/bin/python main.py         # plain run
    .venv/bin/python main.py --usage --order activity   # one-run overrides of the saved settings

From a checkout the settings file is `settings.json` next to the code (or
`AGENT_FARM_SETTINGS`), and logs go to `logs/agent-farm.log` and `logs/supervisor.log`.
`AGENT_FARM_ORDER` and `AGENT_FARM_USAGE=1` do what the flags do, and `AGENT_FARM_GRANGE`
names the grange to report to for one run (`settings.py`). `AGENT_FARM_ITERM2=off` leaves
iTerm2 alone, for a test that runs the whole program (`tests/test_grange_core.py`): with it no
pass is asked for and nothing connects. The pre-rename names
(`CLAUDE_MONITOR_*`, `monitor_settings.json`) are still read for one release; an old
settings file is renamed in place on first load.

Codex sessions are opt-in. See the public [Codex session sharing guide](docs/codex-session-sharing.md)
for installation, hook trust, event states, privacy, verification, and removal. From a checkout,
`.venv/bin/python main.py --install-codex-hooks` merges marked metadata-only handlers into the
user `hooks.json`; `--print-codex-hooks` generates the installation-specific configuration and
`--remove-codex-hooks` removes only agent-farm's handlers. The hook stores session, turn and subagent ID,
event, receipt time, and `SessionStart` source; app-server requests only `thread/read` metadata
for observed IDs. The installed command names the events file, so from a checkout the hook, which
Codex waits for on every event, loads nothing of agent-farm's; in the packaged app it is the core
itself with `--codex-hook`, which `main.py` handles before its other imports. The events file is in the packaged app's settings folder
even from a checkout, since Codex has one set of hooks per user; `AGENT_FARM_CODEX_EVENTS_FILE`
overrides it.

The supervisor ignores `.venv`, `build`, `dist`, `.build` and `.sparkle-tools`, so building
the app does not restart the monitor you are looking at. It restarts the child only; edits
to `supervisor.py` itself need a manual restart. The child's stderr is deliberately not
captured, because Textual draws on stderr; crashes are logged by `main.py` and exit 1.

Textual has a developer log of its own, off unless `TEXTUAL_LOG` names a file or `textual
console` is attached. It records every key pressed and every field's value as it is typed and
submitted, which agent-farm's log never does. So with it on, type no real passphrase for a key
file: use a throwaway key. The two workers that are given the passphrase have a fixed
description, since Textual would otherwise describe them by their arguments in that log.

The tests in `tests/` are plain pytest; the ones that drive the UI use Textual's
`run_test` with a pinned snapshot (see `tests/test_focus_async.py` for the pattern).

## Platforms

The monitor is one Python program on every platform. What differs between them sits behind
`desktop.py`, and no other module looks at `sys.platform` (a test holds every module to that):

- `Desktop`, the computer: where the packaged app keeps its logs and settings, which git to run
  and how to get one, which codex to ask about Codex sessions (`codex_executable`), where Claude
  Code keeps its sign-in (`read_sign_in`), the system's curl,
  and the words the window uses for these ("this Mac", the Keychain, where the log folder opens).
- `SessionHost`, what the sessions run in, one per collector: which tab or window holds a
  session (`locate`), bringing it forward (`focus`, the o key), whether that can work here
  (`focus_support`, the fleet line's red note), and a connection's heart when it is followed
  over one (iTerm2's).

`mac_desktop.py` and `linux_desktop.py` each implement both, and `current()` names each
platform; on any other it raises rather than take it for one of these. A platform module imports
nothing of agent-farm's but `desktop.py` and `helpers.py`: the collector asks for the log folder
while it is still loading, so one that imported the collector would find it half-made.

Each platform also has its own host app around the same PyInstaller core, its own build script
and its own CI: `macos/` (Swift), `packaging/macos/`, `build_app.sh`, `macos-ci.yml` and the
release's `release` job; `linux/` (GTK), `packaging/debian/`, `build_deb.sh`, `linux-ci.yml` and
the release's `linux-package` job. Each platform module's tests are `tests/test_<platform>_desktop.py`,
and what both apps carry (the icon's artwork) is in `resources/`. Both builds run `check_requirements.py`
first, which holds them to one Python (`BUILD_PYTHON`).

Both windows tell the monitor when nobody can see them (minimized, hidden, wholly behind others,
on another desktop) and when they can be seen again, by the keys F34 and F35, which no keyboard
has. In between the monitor draws nothing, which is over half of its work, and goes on with the
rest: it reads the sessions, reports to agent-grange and keeps the title up (`AgentFarm.see`). A
window speaks only while the monitor has a title set, since before that nothing is listening. The
Mac says outright when a window cannot be seen. On Linux GTK 4 has a word for it, `suspended`, that
often does not come: on Wayland GTK takes it in with the window's next frame, and a window that cannot
be seen is given none (GTK 4.14 and 4.18). So the Linux window also asks to be painted every five
seconds, and goes by whether it was. On X11 that depends on the desktop, and where a covered window is
painted all the same the monitor draws as before. So it does in any other terminal, iTerm2 say, which
says nothing.

Another platform, Windows say, is a sibling of these two: a `windows_desktop.py` with its
`Desktop` and `SessionHost`, named in `current()`; a host app in `windows/`; a build script; and
a workflow. A few places in the shared code still assume a Unix-like system, the same on the Mac
and Linux, and would move behind the interface then:

- `collector.Collector._ttys_for` finds each session's terminal with `/bin/ps` when
  `Desktop.process_table` does not say it (without `ps` the map is empty, and
  `SessionHost.locate` gets the session's process to go by instead)
- `grange._time_limit` bounds a slow pattern with `SIGALRM`
- `main.AgentFarm.on_mount` quits on `SIGHUP` as well as `SIGTERM`
- `grange` reads gh's login from `~/.config/gh` (`GH_CONFIG_DIR` overrides it)
- `codex_status_hook.record` and `codex_sessions` lock the events file with `fcntl`, and the
  latter waits on the app-server's pipe with `select`
- `grange_tls.Encrypted` waits on the connection to a grange with `select.poll`

## Linux development

On Ubuntu 24.04 or Linux Mint 22.3, install the host and package dependencies:

    sudo apt install dpkg-dev gir1.2-gtk-4.0 gir1.2-vte-3.91 libgtk-4-1 libvte-2.91-gtk4-0 \
        python3-gi wmctrl x11-utils xauth xvfb mutter dbus

Linux settings use `$XDG_CONFIG_HOME/agent-farm` (default `~/.config/agent-farm`), and logs
and state use `$XDG_STATE_HOME/agent-farm` (default `~/.local/state/agent-farm`).

The core is built with Python 3.14 on Linux as on the Mac, and the build stops on any other.
Ubuntu 24.04's own `python3` is 3.12, so install 3.14 from the deadsnakes PPA:

    sudo add-apt-repository ppa:deadsnakes/ppa
    sudo apt install python3.14 python3.14-venv

The GTK window around the core (`linux/agent_farm.py`) is the exception: it runs under the
system's `/usr/bin/python3`, because the GTK and VTE bindings (`python3-gi`) are built for it.
It is the Linux counterpart of the Mac app's Swift code, and the core runs in it unchanged.

Create the project environment and run the test suite (GTK host tests use system Python under
Xvfb):

    python3.14 -m venv .venv
    .venv/bin/python -m pip install --require-hashes -r requirements.lock
    .venv/bin/python -m pip install --require-hashes -r requirements-test.lock
    .venv/bin/python -m pytest -q

Build and inspect the versioned package with:

    scripts/build_deb.sh
    dpkg-deb -f "dist/agent-farm_$(tr -d '[:space:]' < VERSION)_amd64.deb" \
        Package Version Architecture Depends Recommends

For a desktop smoke test on the target Mint 22.3 Cinnamon/X11 system, install the package with
`sudo apt install ./dist/agent-farm_<VERSION>_amd64.deb`, launch it from the application menu,
and verify the monitor, session discovery, and X11 focus result. Confirm settings and logs use
the XDG directories above. Remove and reinstall the package, then confirm those user files
remain; package removal must not delete user settings or logs.

## Building the app

    python3.14 -m venv .venv                              # once, if "Running from source" did not
    .venv/bin/pip install -r requirements.txt -r requirements-build.txt   # the app's libraries, and PyInstaller and pip-tools
    scripts/build_app.sh                                  # -> dist/agent-farm.app

Both files go into the same `.venv`: PyInstaller packs the app's libraries from the Python it
runs in. Left to itself it only warns about one it cannot find, and builds an app that fails
as it opens (`No module named 'rich'`), so the build checks for them first and stops,
naming what is missing and the `pip install` line that installs it.

Dependencies are pinned exactly in `requirements.txt` and `requirements-build.txt`, and
`requirements.lock` lists every package, indirect ones included, with the hashes of their
files. The release workflow installs from the lock with `--require-hashes`, so what ships
is decided by the repository, not by the package index on release day. To upgrade a
library: bump its pin, regenerate the lock, run the tests, commit all three together. The
command below keeps every indirect package at the version already locked; add `--upgrade`
to move them all to their latest versions too:

    .venv/bin/pip-compile --generate-hashes --strip-extras --allow-unsafe \
        -o requirements.lock requirements.txt requirements-build.txt

pytest is locked the same way, apart from the app: `requirements-test.txt` pins it, and
`requirements-test.lock` is made from that after `requirements.lock`, which constrains it, so
the packages the two share stay at one version. CI installs it with `--require-hashes` too:

    .venv/bin/pip-compile --generate-hashes --strip-extras --allow-unsafe \
        -o requirements-test.lock requirements-test.txt

Steps, all in that script:

1. **Check the libraries** with `scripts/check_requirements.py`: every pin in
   `requirements.txt` and `requirements-build.txt` must be installed in `.venv` at its
   version, and every line of both must be an exact pin of a release (`name==1.2.3`), so none
   goes unchecked. Versions compare as pip compares releases (`1.02` is `1.2`); a pin of a
   pre-, post- or dev release, a local label or an epoch is refused, since pip's rules for those
   live in the `packaging` library, which the check cannot count on before it has looked.
   Without a `.venv` at all the build says how to make one.
2. **PyInstaller onedir** of `main.py` from `packaging/agent-farm-core.spec` into
   `dist/python/agent-farm-core/`. Textual and Rich are collected whole; watchdog is excluded.
3. **Start the core once**, with `--help`, which loads everything `main.py` imports and
   exits before the monitor begins (no log, no settings, nothing written). The build stops,
   showing what the core said, if it cannot start; a core reused with `SKIP_PYTHON=1` is
   started too.
4. **`swift build -c release`** in `macos/`. SwiftTerm is linked statically; Sparkle comes
   as a binary framework that SwiftPM downloads into `macos/.build/artifacts`.
5. **Assemble** `dist/agent-farm.app`: the Swift binary, `Sparkle.framework`, the Python
   tree under `Contents/Resources/agent-farm-core`, the icon (Noto Emoji's 3D rooster from
   `resources/rooster.png`, which the Linux package uses too, drawn by `scripts/make_icon.swift`
   whenever the script or the image is newer than the cached `macos/Resources/AppIcon.icns`;
   never Apple's emoji artwork, which is not licensed for redistribution), its license notice, the licenses of Sparkle and SwiftTerm
   (from the packages SwiftPM fetched, as `LICENSE-Sparkle` and `LICENSE-SwiftTerm` beside
   the app's own; the build stops without them), and `Info.plist` with `VERSION` filled in for both
   `CFBundleShortVersionString` and `CFBundleVersion`.
6. **Check the minimum macOS** with `scripts/check_min_macos.py`. It reads each binary's
   Mach-O header itself (no otool, standard library only) and counts only the Apple-silicon
   slices. The build stops if:
   - any binary needs a newer macOS than `LSMinimumSystemVersion` declares;
   - a binary records no minimum at all;
   - the Swift executable is missing, or records a different minimum (`Package.swift` and
     `Info.plist` must agree).
   
   agent-frolic runs the same check.
7. **Sign** with `scripts/sign_app.sh`, inside-out: every Mach-O in the Python tree, the
   nested `Python.framework`, the entry executable with `packaging/macos/python.entitlements`,
   Sparkle's helpers the way Sparkle's own instructions re-sign them (only `Downloader.xpc`
   keeps the entitlements it ships with; never `--deep`), its framework, then the app. The
   build signs with the first Developer ID Application certificate in the keychain, so a
   local build keeps the privacy grants a release has, or `CODESIGN_IDENTITY`. Without one it
   signs ad-hoc and without the hardened runtime (an ad-hoc signature has no team, so a
   hardened-runtime app could not load its own frameworks).

Only a release looks for updates. A copy built by `scripts/build_app.sh` alone has no
`SUFeedURL` (nor the automatic-check keys), so it starts no updater and **Check for Updates…**
stays grey: it has the installed app's bundle id, and so its Sparkle preferences, and with
automatic installs on it would be replaced by the published app as it quit. `release.sh`
builds with `WITH_UPDATES=1`, which keeps the feed. The build also holds SwiftPM to
`Package.resolved` (`--only-use-versions-from-resolved-file`), keeps only the
`@executable_path/../Frameworks` rpath and stops if that is not what is left.

The host app (`macos/Sources/AgentFarm/AppDelegate.swift`) sets `COLORTERM=truecolor`
and a UTF-8 locale for the child (helpers are run by absolute path, so no PATH changes),
quits when the Python side exits cleanly (after `q` in the monitor), shows a restart hint
if it exits with an error, and provides the menus. Closing its window quits it, whatever else
is open (Sparkle's update window included). `swift run` from `macos/` works without a bundle
for UI work; set `AGENT_FARM_CORE=/path/to/executable` to choose what it runs (only a run
without a bundle id honours it), and Sparkle stays off because there is no `Info.plist`.

An app built for macOS 27 gets its window title at the left of the title bar, and AppKit has
no setting for that. `CenteredTitle.swift` hides the system's title and draws it in the
middle with a label of its own. The window keeps its real title, which the Dock, Mission
Control, the Window menu and VoiceOver use, and the label follows every change to it. The
same class is in agent-frolic.

Builds are Apple-silicon only, like the machine they are built on.

**The minimum macOS is 27**, declared in `macos/Info.plist` (`LSMinimumSystemVersion`, which
Finder checks and the update feed passes to Sparkle) and in `macos/Package.swift`. It
follows the bundled Python. Releases are built with Homebrew's Python, and Homebrew builds
it for the macOS it runs on, so Python itself, its standard-library modules and the
Homebrew libraries they load (OpenSSL, xz and others) record macOS 27 as their minimum. The
rest records older versions: the wheels from PyPI, PyInstaller's launcher, Sparkle, and
Homebrew libraries that were last built on an older macOS. When the build Mac moves to a
newer macOS and Homebrew's packages follow, step 4 stops the build and lists the files. Then either raise the minimum in both files and the
README, or build with a Python made for older systems (python.org's installer). The release
workflow on GitHub uses `actions/setup-python`, whose Python targets older macOS versions.

## Releasing

Each release is a tag `v<VERSION>` and a GitHub release carrying `agent-farm-<VERSION>.zip`
and `appcast.xml` for the Mac, and `agent-farm_<VERSION>_amd64.deb` for Linux. Installed Mac
apps poll
`https://github.com/djp3/agent-farm/releases/latest/download/appcast.xml`, which GitHub
redirects to the newest non-prerelease release, so creating the release is what ships the
update. Sparkle compares `CFBundleVersion`, which is `VERSION`, so bump it every release.

### One-time setup

- A **Developer ID Application** certificate in the login keychain. `release.sh` picks the
  first one, or set `CODESIGN_IDENTITY`.
- **Notarization credentials** as a notarytool keychain profile named `agent-farm`:

      xcrun notarytool store-credentials agent-farm --apple-id <apple id> --team-id <team id> --password <app-specific password>

- The **Sparkle signing key**. The public half is in `macos/Info.plist` (`SUPublicEDKey`)
  and the private half lives in the login keychain under the account `agent-farm`:

      "$(scripts/sparkle_tools.sh)"/bin/generate_keys --account agent-farm -p   # prints the public key already in Info.plist

  `scripts/sparkle_tools.sh` prints the folder of Sparkle's tools (`generate_keys`,
  `generate_appcast`, `sign_update`): the ones SwiftPM fetched with the framework, under
  `macos/.build/artifacts`, each checked against its pinned SHA-256 every time it is asked.
  On a checkout never built it resolves the packages first. If it says to, delete all of
  `macos/.build`: with only its `artifacts` folder gone, SwiftPM believes the download is still
  there. Older releases downloaded the tools to `.sparkle-tools/`, which can be deleted.

  The app takes only an appcast signed with this key (`SURequireSignedFeed`, with
  `SUVerifyUpdateBeforeExtraction`), as well as the zip in it. A new key pair means a new
  public key in `Info.plist`, which installed apps never see: a lost key means nothing can
  be offered to them again. Keep this one backed up:
  `generate_keys --account agent-farm -x sparkle_ed25519` exports it.
- `gh` logged in with push access.

### Each release

    echo 0.2.0 > VERSION
    $EDITOR release-notes/0.2.0.md          # what is new, written for people who use the app
    git add VERSION release-notes && git commit -m "Release 0.2.0" && git push
    scripts/release.sh

Once the Mac release is out, the script has the Linux package built and attached:
`scripts/attach_deb.sh` runs the **Release** workflow's Linux job on its own, from the tag just
published, on GitHub's Ubuntu runner (a Mac cannot build the `.deb`). It waits for that run and
checks that the release then carries `agent-farm_<VERSION>_amd64.deb`, so a release ends with
both or says what is missing. How the job went is asked of the run itself: GitHub can answer
"not found" for a run it started a moment ago, and a long watch can lose it partway, so the
script watches again while the run is not over, and says so, without calling the job failed,
if GitHub has no answer for five minutes. If the Linux part fails, the Mac release stays out,
and the script ends with an error that says how to try again:

    scripts/attach_deb.sh v0.2.0       # builds the .deb from that tag and attaches it, replacing one already there

A release started from the GitHub Actions **Release** workflow builds and attaches the `.deb`
with that workflow's own Linux job, after its Mac job.

The script refuses to run with uncommitted changes, an existing tag or no notes file, and
before it builds anything it checks Sparkle's tools against their pinned hashes and the
Sparkle key against `SUPublicEDKey` (`scripts/check_sparkle_key.sh`, handed the same
`--account agent-farm` or `--ed-key-file <file>` the release signs with; an exported key must
be a regular file, since the release reads it three times). It builds with the Developer ID
and `WITH_UPDATES=1`, then checks that the copy it built carries the update feed, both signed-
update keys and the app's Sparkle key, and checks the tools again. It notarizes with
`notarytool --wait`, staples, verifies with `spctl` and zips with `ditto`. `generate_appcast`
then writes the appcast and signs the zip and the feed; `scripts/check_appcast.py` checks
that both signatures and the notes are there, and `sign_update --verify` that the feed's
signature holds (what it says is shown when it does not). Only then does it tag, push the tag
and create the release. Delete a bad release on GitHub and `latest`
falls back to the previous one. `tests/test_release.py` runs the script with stand-ins for
everything outside it.

The notes in `release-notes/<VERSION>.md` show in two places:

- **The appcast.** Sparkle shows the notes in its update window, rendering them as Markdown.
  The window is small, so keep to a few short paragraphs and `-` lists.
- **The GitHub release.** GitHub's "Full Changelog" link follows the notes.

People who let Sparkle install updates automatically never see the window, so the GitHub
release is the record. The repository is public, so the notes, like the README, use made-up
numbers and names.

### From GitHub Actions

`.github/workflows/release.yml` runs the same script on a macOS runner; start it from the
Actions tab after `VERSION` is bumped on `main`. It needs these repository secrets:

| secret | value |
|--------|-------|
| `DEVELOPER_ID_P12` | base64 of a `.p12` export of the Developer ID Application certificate and key |
| `DEVELOPER_ID_P12_PASSWORD` | its password |
| `NOTARY_KEY_ID`, `NOTARY_ISSUER_ID`, `NOTARY_KEY_P8` | an App Store Connect API key with the Developer role: id, issuer id, and the `.p8` contents |
| `SPARKLE_PRIVATE_KEY` | the exported Sparkle private key (`generate_keys --account agent-farm -x -`) |

Running the workflow and the local script for the same version is not possible: the
preflight refuses when the tag already exists on GitHub. A run that fails while publishing
removes its tag again, so simply re-run it.
