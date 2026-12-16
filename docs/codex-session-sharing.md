# Sharing Codex Desktop sessions

agent-farm can show Codex Desktop conversations beside Claude Code sessions. Codex support is
opt-in: a local Codex hook records lifecycle metadata, and agent-farm uses the official local
Codex app-server interface to look up the title and working folder for that exact session ID.

This guide covers the macOS agent-farm app and source checkout. It does not configure Codex to
run tasks or change how a Codex session works. The hook only reports lifecycle events to the
local agent-farm process.

## Requirements

- Codex Desktop with hooks enabled and a Codex app-server executable available to agent-farm.
  agent-farm uses the Codex app bundled with ChatGPT when available, then falls back to `codex`
  on `PATH`.
- agent-farm installed, or a source checkout with its Python environment set up. See
  [Running from source](../README.md#running-from-source).
- To share sessions with teammates, agent-grange must be running on this Mac, reporting must be
  enabled in agent-farm, a GitHub owner must be available, and an enabled name pattern must match
  the Codex session title. Local Codex status works without team reporting.

## Install the hooks

The installer merges agent-farm's marked handlers into the user-level Codex hooks file. It
preserves other hooks already in the file. Codex reads `$CODEX_HOME/hooks.json`; when
`CODEX_HOME` is unset, the file is `~/.codex/hooks.json`.

### From a source checkout

From the agent-farm checkout, after setting up its virtual environment:

```sh
.venv/bin/python main.py --install-codex-hooks
```

### From the packaged app

If the app is installed in `/Applications`, run:

```sh
"/Applications/agent-farm.app/Contents/Resources/agent-farm-core/agent-farm-core" \
  --install-codex-hooks
```

If you installed the app elsewhere, change the path to its `agent-farm-core` executable.

### Review and trust

Codex requires you to review and trust non-managed hooks before they run. After installation,
open Codex Desktop's **Settings > Hooks**, inspect the agent-farm definition, and trust it if
its command and events are expected. Codex may ask you to review the definition when it loads.
A changed hook definition may need to be reviewed again. See the official
[Hooks guide](https://developers.openai.com/codex/hooks) for Codex's current trust controls.

The agent-farm hook uses a two-second timeout. It returns no prompts, tool results, or
instructions to Codex. The recorder catches its own write errors; if the command cannot start or
times out, Codex may still report a hook error.

## Inspect or merge the generated configuration

A checked-in `hooks.json` is intentionally not required. The hook command contains a path that
depends on whether agent-farm is running from a checkout or a packaged app. Generate the exact
configuration for the current installation with:

```sh
.venv/bin/python main.py --print-codex-hooks
```

For the packaged app, use its executable with `--print-codex-hooks`, as in the install example.
The command prints the configuration to standard output. Review it before merging its `hooks`
entries into your existing `$CODEX_HOME/hooks.json`. Do not replace the whole file: that could
remove your other Codex hooks. Generate the configuration again if you move the checkout or app,
so its command points to the current location. The installer performs the merge for you and is
the recommended option.

## What the hooks record

Codex passes JSON to hook commands on standard input. That input can contain prompt and tool
fields, but agent-farm stores only these fields in
`~/Library/Application Support/agent-farm/codex-events.jsonl`:

- the exact Codex session ID;
- the turn ID, when present;
- the hook event name and local receipt time;
- the session source on `SessionStart` only.

A new event file is created with owner-only permissions; the hook does not change permissions on
an existing file. It does not store prompt text, tool arguments, working-folder paths, or transcript
content. agent-farm asks the local app-server
for the title and working folder of the exact observed session ID; it does not request turns or
transcript items. The working folder is local metadata and is not sent to agent-grange.

## Session states

| Hook event | State shown by agent-farm |
| --- | --- |
| `UserPromptSubmit`, `PreModelRequest`, `PostToolUse` | `busy` |
| `PermissionRequest` | `waiting` |
| `Stop`, `Interrupt` | `idle` |
| `SessionEnd` | `dead` |
| `SessionStart` | Does not establish a state; the session remains `unknown` until another event |

A busy state becomes `unknown` after 15 minutes without another event. Waiting remains until
another event or 30 minutes pass. Missing, invalid, expired, or unresolved state is `unknown`
locally and is not shared.

`SessionEnd` means the Codex main-thread session ended. Codex can send it when a conversation is
archived or deleted, Codex exits, or a conversation has been inactive for 30 minutes with no
connected client. Leaving a conversation or unsubscribing does not end it immediately. It does not
mean the pull request or coding task is complete. After a session resumes, agent-farm keeps it
local as `unknown` until a later event establishes a reliable state.
See the official [SessionEnd event documentation](https://developers.openai.com/codex/hooks#sessionend).

## Share a session with the team

1. Start agent-farm and Codex Desktop. Create or resume the Codex session you want to share.
2. In agent-farm Settings (`s`), enable **Report to agent-grange** and turn on a name pattern
   that matches the session title. Press `g` to toggle reporting from anywhere in the app.
3. Make sure agent-farm has your GitHub login. The owner, session title, and state are the only
   session fields sent to the local agent-grange service; it forwards the selected sessions to
   the team. No working-folder path, transcript, prompt, or event timestamp is sent.
4. If the session should appear on a pull request in agent-frolic, use the title format the
   existing team flow expects, such as `acme-web-pr-98`. A suffix after a space is allowed. The
   owner is shown as a reviewer when they are not the pull request author.

Codex sessions use the same name-pattern selection and team-reporting flow as Claude Code.
No code change to agent-grange, agent-frolic, or agent-grange-viz is needed for this integration.

## Verify the setup

- Create a Codex Desktop session and submit a prompt. It should appear locally with its Codex
  title and `busy` state. When the turn stops, it should become `idle`.
- If you request an approval, it should show `waiting` until another event arrives or the
  30-minute limit is reached.
- Confirm that a session with an enabled matching title pattern appears in agent-grange with
  your owner, the session title, and the current state.
- End or archive a test session to observe `dead`. Resume it and confirm that it remains
  `unknown` and unshared until a new event establishes a state.

## Troubleshooting and removal

- **No Codex session appears:** check that the hook definition is trusted, Codex Desktop is
  running, and the session has generated a new hook event. Existing sessions do not emit a new
  event merely because hooks were installed.
- **The session is `unknown`:** agent-farm could not establish a reliable state or resolve a
  title for the observed session ID. It remains local until a later event and successful metadata
  lookup are available. Confirm that the bundled Codex executable or `codex` on `PATH` can run.
- **The session is local but absent from the team:** enable **Report to agent-grange**, confirm
  an enabled pattern matches the title, make sure an owner login is set, and check that
  agent-grange is running. Unknown states are always excluded from sharing.
- **Remove the integration:** run the matching source or app command with
  `--remove-codex-hooks`. It removes only agent-farm's marked handlers and keeps other hooks.
  To also remove the local event history, delete
  `~/Library/Application Support/agent-farm/codex-events.jsonl` after removing the hooks.

## Official Codex documentation

- [Hooks](https://developers.openai.com/codex/hooks)
- [App-server](https://developers.openai.com/codex/app-server)
