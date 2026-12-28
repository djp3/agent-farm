# 🌾 agent-farm 🐓🐓🐓

**Run Claude Code and Codex sessions without dealing with a dozen tabs.**

Keeping your agents working can be tricky: One agent has been waiting twenty minutes for a one-word answer. Another finished an hour
ago. Something used a third of your week's limit and you can't say what. Enter agent-farm. It is a deterministic (no LLMs) desktop app that
puts your whole fleet in one window, with whatever needs you at the top, so your agents keep
moving and you step in when needed. Engineered first for Claude Code, with Codex Desktop
sessions shown alongside.

**[Download for Mac or Linux](https://github.com/djp3/agent-farm/releases/latest)** · macOS 27+ on
Apple silicon · Ubuntu 24.04 and Linux Mint 22.3 on x86_64 · free and open source

![agent-farm showing a fleet of Claude Code sessions with the usage panel, project graph and detail pane](docs/screenshot.png)

### The agent that needs you is always on top

Every Claude Code session on your computer lands on one list, whatever terminal or app it runs in,
with whoever has waited longest first. Pick one, press `o`, and you're in its tab (this is
surprisingly great). One 🐓 per session in the title bar for any agent that's busy or waiting.

### The whole team at a glance

Subagents and teammates nest under their lead, with the commands they have running beneath
whoever started them. Green is at work, blue is at rest, gray has stopped, a yellow name is
waiting for you, and a white one means you can step in. You can spot a stuck subagent without opening a single transcript.

### See where your week went

Turn on plan limits and you get what `/usage` shows, then more: the `week` bar splits by
model, `p` breaks the week's percent down repo by repo (chats and Cowork get their own rows),
and the daily bars estimate how much of your limit each day took. A tick on each limit bar
marks an even pace, so you know you're running hot while there's still time to slow down.

### Never lose a session to the 30-day cleanup

Claude Code quietly deletes sessions 30 days after their last use. agent-farm lists the ones
going next, and one click (or `k`) gives any of them another 30 days before purging their context.

### Installs nothing. Stays on your computer.

No hooks or plugins are installed for Claude Code. agent-farm reads the files Claude Code already
writes, checks the process list and, on the Mac, listens to iTerm2 over one quiet connection. It
only reads, apart from changing the file times of a Claude session when you press keep.

It sends none of your work anywhere. Its only network traffic is a daily update check with GitHub (on
the Mac) and, if you turn plan limits on, the same usage and credit balance requests Claude Code
makes. If you turn on reporting to agent-grange, the names and states of the sessions you pick go to
agent-grange, which shares them with your team: the one on your own computer, unless you name
another.

**Codex Desktop sessions are opt-in**, on the Mac and on Linux. One command adds agent-farm's marked
handlers to Codex's `hooks.json`, and you approve them in Codex's own settings. They record IDs, event
names and times, never your prompts or Codex's output. The
[Codex session sharing guide](docs/codex-session-sharing.md) has the steps, the privacy details and how
to remove them.

## Install

### Mac

1. Download `agent-farm-<version>.zip` from the
   [latest release](https://github.com/djp3/agent-farm/releases/latest), unzip it and drag
   `agent-farm.app` to Applications.
2. Open it. The app is notarized, so it opens like any other download.

Updates take care of themselves: the app checks GitHub once a day and offers each new release
with its notes. **agent-farm ▸ Check for Updates…** checks now. Each update, and the list of
updates it comes in, is signed, and the app takes nothing that isn't.

You need macOS 27 (Golden Gate) or later on Apple silicon. Claude Code and Codex Desktop are
both optional; Codex sessions need the [hooks](docs/codex-session-sharing.md) first. For `o` to open
a session's tab it has to run in iTerm2, with its Python API on (iTerm2 ▸ Settings ▸ General ▸
Magic ▸ Enable Python API). Sessions in other terminals are listed all the same.

**On macOS 26 (Tahoe) or earlier?** The app is built for macOS 27, so it can't run on an
earlier macOS: macOS refuses to open it and says it needs macOS 27.0 or later. In a copy you
already have, **Check for Updates…** says an update is available but your macOS version is
too old to install it. The monitor itself doesn't need macOS 27, so you can run it from
source in a terminal instead (iTerm2 works best). Install Python 3.14 (python.org's
installer runs on earlier macOS versions), then:

    git clone https://github.com/djp3/agent-farm.git && cd agent-farm
    python3.14 -m venv .venv && .venv/bin/pip install -r requirements.txt
    .venv/bin/python main.py

Run that way, it gets no automatic updates (to update, `git pull` and run the `pip install`
line again), and its settings and log stay in that folder.

You may be asked for a few permissions along the way, all optional:

- **Files and Folders** (Documents, Desktop and similar) lets agent-farm find the git
  repository of sessions working in those folders.
- **iTerm2 access**, the first time agent-farm connects to it, lets agent-farm tell which
  tab each session is in and lets `o` open it.
- **Keychain access**, only if you turn on plan limits. See [The usage panel](#the-usage-panel).

### Linux

The Linux desktop app targets **Ubuntu 24.04 x86_64** and **Linux Mint 22.3 x86_64**.
Download `agent-farm_<VERSION>_amd64.deb` from the
[latest release](https://github.com/djp3/agent-farm/releases/latest), then install it:

    sudo apt install ./agent-farm_<VERSION>_amd64.deb

Launch agent-farm from the application menu. There are no automatic updates on Linux: to update,
install the newer release's `.deb` the same way. Your settings and log stay when the package is
removed or reinstalled ([where they are](#files-and-logs)).

On X11, `o` brings a session's terminal window forward. This is **best-effort**: it depends on the
terminal and the window manager saying which window belongs to which program. On **Wayland** `o`
cannot bring windows forward; everything else works.

## The window

Under the title bar, two columns, and along the bottom a line of keys. On the left, from top
to bottom:

- **The fleet line**: the whole fleet at a glance, one glyph per session, plus anything
  that needs attention. Hover it for a plain-text explanation of every glyph and count.
- **The tree**: one row per head session, ordered so that what needs you is at the top,
  with subagents nested beneath their lead and the shells each agent is running beneath it.
- **The expiring pane**: the sessions Claude Code will delete next, each with a keep button.
- **The detail pane**: everything known about the selected row.

On the right, **the usage panel**, down the full height of the window: at the top how many
agents were at work in each of the last 24 hours, under it how the week's limit was spent
across your projects (press `p`), and below them your token usage per day and per model
(press `u`), which starts on the same row as the expiring pane and runs to the bottom. With
both graphs hidden the panel closes and the left column takes the whole width. Drag the line between the columns (the pointer
turns into resize arrows over it) to make the panel wider or narrower; it remembers the
width. A narrower window takes its room from the panel first, down to the panel's smallest,
and only then from the session list.

The title bar reads 🌾 agent-farm and its version, then one 🐓 per session that is busy or
waiting, so the Dock, Mission Control and the window switcher show whether the farm needs
you.

### Keys

| key | action |
|-----|--------|
| ↑ ↓ | move |
| enter / space | fold or unfold the row's subagents and shells |
| tab | move between the tree and the expiring pane |
| k | in the expiring pane: keep the selected session another 30 days |
| o | open that session: bring its iTerm2 tab (on Linux, its terminal window), the Claude desktop app or the ChatGPT app forward |
| d | show / hide the detail pane (it hides itself when the window is short) |
| u | show / hide the usage graph |
| p | show / hide the project graph (with both graphs hidden the right column closes) |
| m | cycle the usage measure: estimated limit use, output tokens, input tokens incl. cache, API messages |
| s | settings (esc returns) |
| g | report to agent-grange on / off (see Settings) |
| r | refresh now |
| q | quit |
| ctrl+p | Textual's command palette: theme, key help, a screenshot saved to Downloads |

A click on a row selects it and leaves it folded or unfolded as it was; only a click on its
triangle folds or unfolds it. That works from another app too: the click that brings
agent-farm forward also lands on the row.

On the Mac, the View menu changes the text size (⌘+ / ⌘-, and ⌘0 for the default), picks any
fixed-pitch font installed on the Mac, and toggles font smoothing; the window remembers all
of that with its size and place. On a non-Retina display a larger size or a font such as
Menlo reads steadier.

### Reading a row

Every row starts with exactly one icon. Agents (sessions and subagents)
get triangles, shells a circle:

| icon | meaning |
|------|---------|
| ▶ / ▼ | an agent with rows beneath it: subagents, shells or an archive (folded / unfolded) |
| ▷ | an agent with nothing beneath it |
| ◐ | a shell: a command an agent started, still running |

The icon color says what the row is doing. The name is **yellow for
a session waiting for your input** and **white for an idle one you can talk to**, and
otherwise takes the state's color. The summary after it is colored only when it needs you or is over:

| state | icon | name | summary |
|-------|------|------|---------|
| session **waiting** for your input (permission prompt, question, plan approval) | yellow | yellow | yellow |
| session **busy**; subagent **running** or **starting**; shell **running** | green | green | default |
| session **idle**, or idle while a command it started runs | blue | white | default |
| subagent **dormant** (finished, can be messaged again), or waiting on its own command | blue | blue | default |
| subagent **stale** (stopped mid-task); a shell whose agent is stale | gray | gray | gray |
| session **inactive**: a registry entry left behind, an unregistered process, or a Codex session whose state is not known | gray | gray | gray |
| subagent **archived** (from an earlier run, or stopped over a day ago; log only), and the archive row | dark gray | dark gray | dark gray |
| session agent-farm could not read (see the log) | red | red | red |

So green is at work, blue at rest, gray stopped, yellow names are waiting for you, and white
names are where you can step in.
The selected row keeps its colors on a navy bar.

After the name comes the **agent strip** column: a cyan `⧉` first when the session runs
inside the Claude desktop app or Codex Desktop, then one small triangle per subagent of the current run and
one `✱` per five, in the icon colors and ordered running → starting → waiting on a
command → dormant → stale. `▸` is at work and `▹` is not, so the strip reads without
color. A strip longer than 16 marks ends in `+`. The strip column is as wide as the widest
strip on screen, and names are padded to a fixed column, so activity text lines up down the
whole list.

Last comes the activity text: what a waiting session is waiting for, the running tool, or
the last message; a subagent with nothing to say yet shows its task. A shell's row shows
the command where a name goes, then how long it has run and what it is for, in the agent's
own words (`◐ npm test  2m03s · Run the test suite`). A command gets a row once it has run
five seconds, so a busy agent's quick commands never flicker in and out, and it is nested
under the agent that started it: the session itself, or one of its subagents.

### The fleet line

From left to right:

- **On the Mac, a heart for the connection to iTerm2.** A green `♥` while connected, which beats (flashes
  bright) each time agent-farm reads iTerm2's tabs: when iTerm2 announces a tab opening,
  closing or moving, and once a minute besides. A gray `♡` while iTerm2 is not running or
  agent-farm is connecting. A red `♡` when iTerm2 keeps turning the connection down, most
  often because its Python API is off. Hover for the details.
- **One `■` per head session**, grouped and colored waiting → busy → idle → inactive (yellow,
  green, blue, gray), so the count of each color is the count of sessions in that state.
- **The fleet-wide subagent tally**, in triangles and asterisks.
- **The counts in words** (`6 sessions · 2 busy · 1 waiting · 3 agents running`), only with
  **Show status text in rows** on.
- **Two red notes, only when something is wrong**: `it2 missing` when agent-farm has no way
  to reach iTerm2 at all (the `o` key needs it), or on Linux `terminal focus unavailable` when `o`
  cannot work there (on Wayland, say), and `⚠ N` for warnings logged in the last ten minutes.

### The detail pane

For a head session: its state and how long it has been in it ("idle for 45s"), the working
directory, the git repository and branch (with "worktree of …" for linked worktrees,
including the ones `claude --worktree` makes), model and effort, start time, context size
and logged cost, the session summary, your last prompt, the running tool, the shells still
running (quick ones too: how long each has run, what it is for and the command itself),
anything queued, and the last message. Desktop-app sessions add a `where` line. For a
subagent: its state, its type, a teammate's own color (the one Claude Code shows its name
in), its task, model, start time and context size, the running tool, its shells and its
last message. For the archive row: how many agents it holds, when they were active, and
why they are logs only. For a shell: whether it is running or stale, how
long, what it is for, the agent that started it, and the whole command. While the expiring
pane has focus, the detail pane shows its selected session instead: when it was last used
and when it expires, its folder, its size, and the command that resumes it.

When there is more than fits, the mouse wheel or trackpad scrolls the pane. It keeps its
place as the row updates and starts at the top for each row you pick.

### The expiring pane

Claude Code deletes a session 30 days after its last use: its transcript, subagents and
tool results go at the first cleanup after that, and a cleanup runs a few minutes after any
Claude Code session starts. (The period is `cleanupPeriodDays` in `~/.claude/settings.json`;
0 means never, and the pane says so.) The pane between the session list and the detail
pane shows the sessions that turn that old within two weeks, soonest first.

At the top a chart counts them per day for the next two weeks, today at the left. Below it
each session has its name (the one `/resume` shows), when it expires (turns 30 days old;
it is deleted at the first cleanup after that, and until then keep still saves it, so an
expired session can be kept too), its size with its subagents and tool results, its folder,
and a **keep** button. Less than two days to go is yellow, with a white name: it needs you.
The rest are gray. Sessions you started in the Claude desktop app are not listed, because
Claude Code never deletes those by age, unless the app has released one (it leaves a marker
file beside the transcript); a released session is listed like any other.

**keep** gives a session another full 30 days. A click on the button does it, or tab to the
pane, pick a session with ↑ ↓ and press `k`. agent-farm sets the modification time of
everything Claude Code judges the session by to now: the transcript and the files beside
it, the files in its session folder (tool results and MCP task output among them), and the
session's checkpoints, environment and task list. Nothing is written into any file, and
resuming a session keeps it too. A kept session shows green for a minute or two, with the
date it is safe until, and then leaves the list.

The pane has room for about five sessions and scrolls when they do not all fit. It hides
itself in a short window, and the **Expiring pane** setting turns it off, leaving the left
column to the tree and the detail pane.

### Ordering

The default ordering, **attention**, puts first what needs you:

1. **waiting** for your response, longest wait first
2. **busy** on your input, most recent prompt first
3. **idle while a command it started runs**, most recent prompt first
4. **idle**, most recently gone idle first
5. **inactive**

The alternatives, chosen in Settings, are **activity** (most recent transcript event first),
**started** (launch order) and **name**. The cursor stays on the same session when rows move.

### Settings

`s` opens the settings panel; esc returns. Changes apply at once and persist.

- **Show status text in rows** (off): puts the state word and its age into every row, for
  readers who cannot rely on the glyph color.
- **Usage graph open at launch** (off).
- **Project graph open at launch** (off).
- **Align activity text** (on): pad names to a fixed column so the activity text lines up.
  A name too long for the column keeps its start and its end and gives up its middle
  (`acme-pasture-…-fixes-pr-87`), so a PR number at the end stays in sight; the detail pane
  shows it whole.
- **Plan limits in the usage panel** (off): the `/usage` windows, fetched with your Claude
  Code sign-in. See the usage panel section for what that involves.
- **Expiring pane** (on): the sessions Claude Code deletes next, with their keep buttons.
- **Ordering**: attention, activity, started or name.
- **Report to agent-grange** (off; `g` turns it on and off from anywhere): shares the
  sessions you pick with your team through [agent-grange](https://github.com/djp3/agent-grange),
  which runs on your computer, as a rule, and passes them on to your teammates' boards. It needs
  agent-grange 1.5.0 or later. Three things go for each session: its name, its state (busy,
  waiting, idle, shell, dead or unknown) and your GitHub login as its account. Nothing from
  transcripts, no folders, no times.

  A grange takes only what is signed. agent-farm signs the whole list with a key your group's
  super user makes for this computer, and sends it whenever it changes. Each list says when
  it expires, five minutes on, and agent-farm signs it again every 100 seconds, so if
  agent-farm stops without a word your sessions leave the boards within five minutes.
  Turning reporting off, or quitting, sends an empty list instead, and they leave at once.
  Every request agent-farm makes of a grange is signed with that key as well, the ones that
  only ask something included.
  - **The grange's address and port**: `127.0.0.1` and `7788` until you say otherwise, which
    is the grange on your own computer. [A grange somewhere else](#a-grange-somewhere-else)
    is named here: type its address, an IP address or a host's name, or its port, and Enter
    saves it.
  - **The grange's fingerprint**: every request goes encrypted, and only to a grange you have
    confirmed. The first time agent-farm reaches one it sends nothing, and shows here the
    fingerprint the grange gave, `sha256:` and 64 digits. Compare it with the TLS key that
    `make up` prints in agent-grange (`make info` prints it again), or, for a grange on another
    computer, with the one its user sent you, and press the button if they are the same.
    agent-farm keeps it for that address and port and does not ask again. A grange that shows
    another one later is sent nothing, and both are shown: it has a new key (`make new-tls-key`
    makes one, and so does a lost volume), or something else answers there. agent-farm looks
    again every 20 seconds, sending nothing, and reports again once the confirmed one is back.
    When you know that the key is new, forget the old one with the button there, and confirm
    the new one. The one you confirmed stays here to be seen, with a button that forgets it,
    should it turn out to be the wrong one.
  - **Your GitHub login**: the one `gh` is signed in with on github.com, or the one you type
    (Enter saves it). With neither, nothing is sent.
  - **The lead agent id**: the name this computer's sessions go under on the boards, which
    is the name its key was made for (lowercase letters, digits and hyphens). Your group's
    super user picks it when making the key, with `make new-key` in agent-grange, and sends
    you the key file, its entry file and its passphrase. Each computer that runs agent-farm
    needs an id and a key of its own: two under one id would keep replacing each other's
    lists. You can leave the field empty and name the key file instead: the id is filled in
    from the entry file beside it.
  - **The key file**: its field starts out with
    `~/agent-grange-keys/<group>/<id>/<id>-private.pem`, which is where `make new-key` leaves
    the file for that id. Put the file there, or type where it is before you give the
    passphrase: a whole path, beginning with `/` or `~` (Enter saves it). Emptied, the field
    goes back to the usual place. The group is `default` unless `grange_group` in the
    settings file says otherwise. agent-farm only reads the file.
  - **The entry file**: `make new-key` leaves `<id>-entry-<serial>.json` beside the key file.
    It is no secret, and it says what the key is: its group, the lead agent it was made for,
    and its key serial. Keep it in the same folder as the key file and agent-farm reads it
    once the key is open. The group and the serial are then the entry file's. A key the
    entry file says is another lead agent's than the id above, a read-only agent's, or a key
    for another group than `grange_group` names, signs nothing, and the line under the
    fields says which. With no entry file there, agent-farm goes by the id and the group
    you gave and asks the grange for the serial, as it did before there was one.
  - **The key file's passphrase**: type it once and press Enter. agent-farm tries the key
    file with it, and when it opens, keeps it in your Keychain on the Mac, or in your
    desktop's keyring on Linux (through `secret-tool`, from the `libsecret-tools` package),
    and clears the field. It is never written to the settings file or the log. Where there
    is no such place, it is held until agent-farm quits, and asked for again next time.
  - **Which sessions**: a list of regular expressions (Python's syntax), each with its own
    on/off button. A session is sent when its name matches a pattern that is on, anywhere in
    the name unless the pattern is anchored with `^` or `$`; with no patterns, the list is
    empty. A session without a name is never sent. Under each pattern, and under the one you are typing, are a few names it matches,
    drawn from the pattern itself, so `proj-\d+-pr-\d+` shows names like `proj-5-pr-13`.
  - **How it is going**, under the fields and in the fleet line's tooltip: how many sessions
    the grange accepted and when, or what is in the way. On this computer that can be no
    lead agent id, no key file where it was looked for, a key file that needs its
    passphrase, a key that its entry file says is not this lead agent's, or a fingerprint
    that nobody has confirmed or that is not the one confirmed. On the grange's
    side: none is running (`make up` in agent-grange starts it), or nothing answers at the
    address you gave;
    it is out of date, or older than 1.5.0 (`make update`), or the port is some other
    server's, which cannot be told from such an old grange; it does not carry your
    group; it remembers no key for this computer yet, which your super user sends with
    `make new-key` or `make reload-key`; it remembers another key than the one in your
    key file; or its clock and this computer's differ, by how much. agent-farm keeps trying
    every 20 seconds, except that a grange whose fingerprint nobody has confirmed is not asked
    again until you have seen to it, or turned reporting off and on.

  #### A grange somewhere else

  agent-farm reports to the grange of the computer it runs on until it is told another: one
  on your network, one in a container beside agent-farm's, one at the near end of a tunnel.
  There are two ways to tell it.

  - **In Settings.** Type the address, or the port, and Enter saves it. The lists go to that
    grange at once. If a list of yours stands at the grange you left, an empty one goes
    there first, so the boards it reaches drop your sessions without waiting for it to
    expire. The line under the fields says whether the new grange took the list.
  - **In the environment**, for one run, with the settings left as they are:

        AGENT_FARM_GRANGE=192.168.1.20          another address, the port as the settings have it
        AGENT_FARM_GRANGE=192.168.1.20:17981    another address and another port
        AGENT_FARM_GRANGE=:17981                another port
        AGENT_FARM_GRANGE=[fd7a::5]:7788        an IPv6 address is in brackets before a port

    It wins over the settings as agent-farm starts, and the line under the fields says so. A
    change you then make in Settings wins from there on. The Mac app gets it with
    `open --env AGENT_FARM_GRANGE=192.168.1.20 -a agent-farm`. These are the words
    [agent-grange-viz](https://github.com/djp3/agent-grange-viz) takes in
    `AGENT_GRANGE_VIZ_GRANGE` for the grange it reads.

  A grange's port is open to its own computer only, until its user opens it to others with
  `GRANGE_PUBLISH_ADDRESS` in agent-grange. One that is not opened can be brought to you by SSH:

      ssh -N -L 17788:127.0.0.1:7788 you@the-other-computer

  While that runs the grange is at `127.0.0.1`, port `17788`.

  Either way agent-farm asks you to confirm the grange's fingerprint the first time, for each
  address and port it is given. Get it from the grange's user by a way that nobody on the
  network can change: in person, by voice, or in a message you both trust. It is no secret, but
  one that came over the network you are checking proves nothing.

  What is sent is encrypted (TLS 1.3, with a post-quantum key exchange), so your login and each
  session's name and state cannot be read on the way, and a grange that does not have the key
  you confirmed is sent nothing. The lists are signed besides, so nobody can put other sessions
  on the boards under your name. agent-farm never goes back to an unencrypted connection: a
  grange older than 1.5.0, which has no other, gets nothing until it is updated.

The settings are kept in a JSON file ([where it is](#files-and-logs)). On the Mac, **Monitor ▸ Reveal
Settings File** shows it; until you change a setting or drag the divider there is no file yet, and it
opens the folder instead. The name column width lives only in that file, and so does the usage
panel's width, which dragging the divider sets.

### The usage panel

**The daily bars.** One bar per local day for the last 14 days, labelled by weekday and date,
aggregated from every transcript under `~/.claude/projects`, subagents included. The measure
is named in the title and over the value column; `m` cycles it. Today's bar is drawn at full
green and the rest dimmed.

Rest the mouse on a day for what its bar is made of: each model's part of that day in the
measure on show, largest first, then the day's total. Tokens and messages are given to the
last digit where the column rounds them (`1,721,311` for `1.7M`), with each model's share of
the day; limit use is given to a hundredth of a percent. Anywhere on the day's row will do.

With plan limits on, the 14 days span three limit weeks, and a bar's fill says which:

| fill | days |
|------|------|
| solid `█` | this week: the days the `week` bar counts |
| fine stripes `▊` | last week |
| cross-hatch `╳` | the week before that |

With plan limits off, or just after the week resets until the next fetch, every bar is solid.

The first measure, estimated limit use, gives each day's tokens the weights the project graph
uses and shows them as a percent of your weekly limit, so the days since the week began add
up to Claude Code's part of the `week` bar (chats and Cowork are the rest). No raw count does
that: cache reads are almost all the tokens but are cheap, and output is under one percent of
the tokens but a sixth of the weight. With plan limits off, just after a reset, or while a
new week still reads 0% (the server reports whole percents), it shows each day's share of
the 14 days instead.

Beneath the days a stacked bar splits output tokens by model, with a legend; each model keeps
its color and texture while it is in the 14 days, so the stack reads without color. The "logged
cost" line sums the cost checkpoints Claude Code writes as each session ends, so sessions
still open are not in it yet.

**Plan limits.** With the setting on, a block above the days shows what `/usage` shows in
Claude Code: one bar per rate-limit window your plan has (the current week, per-model weeks
such as Fable, a 5-hour session on plans that have one, and extra spend when it is on) with
the percent used and the time left until it resets. When a window has reset since the last
reading, it says `reset` until the next fetch.

- **Color.** Anthropic's reading of a window sets its color when the reply gives one;
  otherwise green turns orange at 75% and red at 90%.
- **Pace.** A tick in each bar marks how far through its window the clock is, which is where
  an even pace would put you: white where it falls past the fill, a dark notch cut into the
  fill where the fill has passed it. A bar that stops short of the tick is using less than
  that, one that runs past it more. Extra spend has no such clock and no pace tick.
- **Credits.** The `extra` bar is this month's spend against your monthly cap. Where the other
  rows end with the time left, it ends with the money left: your credit balance. A gold tick
  marks where those credits run out, so a fill that reaches it has spent them. Its percent
  follows the money rather than the cap: this month's spend out of that spend plus the
  balance, so it reaches 100% as the fill reaches the tick. The bar turns orange at 75% of
  that and red at 90%, or sooner if Anthropic's reading of the cap says so. Otherwise it is
  drawn in the `week` bar's model colors: nothing records which models the money went to, so
  the week's mix is an estimate. Without a balance (its request failed), the bar shows the
  spend as a share of the cap, with no money left and no gold tick.
- **Models.** The `week` bar is split by model in the colors and textures of the
  output-by-model bar below, estimated the way the project graph is, with chats and Cowork in
  gray at its end. A model's week, such as Fable's, is split the same way between that
  model's versions (Fable 5.1, Fable 5.2), by Claude Code's use of each since that week began.
  Either turns orange or red as a whole when it needs attention. Rest the mouse on either for
  the split in figures: each part's share of the bar's percent, largest first, to a hundredth,
  adding up to the percent the bar shows. It is there when the bar is orange or red too. The
  session and `extra` bars have no such tip.
- **Surfaces.** The last line says where the week's use went by surface (`used in claude code
  90% · chats 6% · cowork 4%`); those are shares of what you used, not of a limit.

Those numbers exist nowhere on disk, so agent-farm fetches them the way Claude Code does: it
reads the Claude Code sign-in from your Keychain (the item named `Claude Code-credentials`, or
the one Claude Code keeps for your `CLAUDE_CONFIG_DIR` or `CLAUDE_SECURESTORAGE_CONFIG_DIR`
folder if you set one, or, when the Keychain can't be read, the credentials file Claude Code
falls back to) and asks Anthropic's usage endpoint when you open the usage or project graph
or change a setting, then again as soon as a session or subagent has worked since the last
fetch, at most once every five minutes. Nothing is fetched while both graphs are closed.
While everyone is idle or waiting for you no request goes out and the header says paused,
since the numbers cannot move. While extra spend is on, each fetch also asks for your credit
balance, which has an endpoint of its own. macOS may ask you to allow the Keychain read. On Linux the
sign-in comes from the credentials file, the one place Claude Code keeps it there.

The sign-in is used as is, never renewed, never written anywhere and never logged; when it
has expired, the block says so until Claude Code renews it. The plan's name in the header and
the organization ID the balance request needs come from the profile Claude Code keeps in
`~/.claude.json` (in your `CLAUDE_CONFIG_DIR` if you set one), the only values taken from
that file. The block is off by default, and while it is off it makes no network request.

**Projects.** Press `p` for how the week's percent was spent, on its own or above the usage
graph: one row per git repo, largest first, with the five largest named and any others
together in one row. The rows add up to the `week` bar, so with the week at 40% a project at
30% used most of it. Chats and Cowork have no folder, so each gets a row of its own. A
worktree counts toward its repo, and two clones with the same origin count as one. A folder
outside any repo counts toward the folder its session started in when it is inside that
folder, and toward itself otherwise. Each message counts toward the folder it ran in, so
agents working in the same repo add up, and an agent that moves between repos is split
between them. Bars take the model colors from the output-by-model bar. To name a repo
agent-farm reads the origin remote from its `.git/config` and keeps only the owner and repo;
the row shows the repo's name.

Rest the mouse on a project for its percent by model, largest first and to a hundredth,
adding up to the row's percent, under the project's name in full (its row cuts a long one
short). The row of the remaining projects gives their models together. Chats and Cowork name
no model, so their rows have no tip.

The split is an estimate. Anthropic reports the week's total and its shares by surface but
not by project, so agent-farm divides Claude Code's share by what each message's tokens are
worth relative to the others, using the list rates of its model (a model released after
your copy of agent-farm counts at the rates of the version before it). No money is shown. With
plan limits off, just after a reset, or until a new week reaches 1% (the server reports whole
percents), the rows are percents of the last 7 days' use instead.

**Agents at work.** Pinned to the top of the panel, one wheat stalk per clock hour for
the last 24 hours, the current hour at the right. A stalk's height is how many agents
(sessions and subagents together) were running in that hour on average: three agents that
each ran for half an hour make 1.5. An hour with a little work that rounds to nothing still
shows a sprout. Beside it: agents running this hour so far, the busiest hour, the average
across all 24 hours, and the day's total in agent-hours. Running time comes from the
transcripts: an agent counts as running from each message or tool result until its turn
ends or you interrupt it, and a silence counts for at most ten minutes, so a permission
prompt left open overnight does not read as a night of work. An agent waiting on a
background command counts as running until Claude Code reports the command finished; one
still going counts up to now while its shell is running, and for at most ten minutes once
its shell is gone.

**Reports to agent-grange.** Under agents at work, while reporting is on and anything was
reported in the last 24 hours: one mark per hour, under that hour's stalk. Turn reporting off
and the band goes; the hours it was on come back with it when you turn it on again. ● means reporting was on all that hour
and ◐ part of it; a dim · means it was off. Green means the grange took the list, so the
sessions were on the boards; yellow, that it was not running, out of date or too old, did not
answer, had no key for this computer yet, or kept another time than this computer; red, that it refused the list, does not carry
your group, or has another key for this computer. Beside the marks, `now` is how many sessions the
last list the grange took held, or why none went. Only the times and the grange's answers
are kept for this, in `grange-history.json` beside the settings file, and only for a day.

## What the states mean

- **busy** and **idle** come straight from Claude Code's own session registry.
- **waiting** is inferred from the transcript: a permission request without a result yet,
  or an open question or plan approval.
- **Shells** come from the process list. Claude Code runs every command in a shell of its
  own under the session's process, and the transcript says which agent issued the command
  and what it is for. An idle session or a dormant subagent with one of its shells still
  running is waiting on it: a background command, a monitor, or a command moved to the
  background. A shell is **stale** when the subagent that started it stopped mid-task, so
  nothing will read its result.
- Subagents are **starting** until their transcript appears; **running** while their
  transcript changed in the last 90 s, or ends mid tool-call and is under 15 min old;
  **dormant** once the head agent received their final message, or once their transcript
  ends on a reply and has been quiet 90 s (they stay resident and can be messaged again);
  **stale** when they end mid tool-call and have been silent over 15 min, and **archived**
  once that silence passes a day; **archived** too when their last activity predates the
  current head process, and once the head session's process has ended.
- A head session's row unfolds on its own when a subagent has a material update: a new
  agent, a state change, or a new message, and, while the session waits on a command of its
  own, when a new shell row appears. A subagent's row unfolds for its first shell. Plain tool
  calls do not count, so a row you folded stays folded until something worth seeing happens.
- Archived subagents sit under a collapsed **archived (N)** row at the bottom of their
  head session's team. Agents from an earlier run of a resumed session are transcripts
  only and cannot be woken, so agent-farm never unfolds that row by itself.

## Files and logs

| what | Mac | Linux |
|------|-----|-------|
| settings | `~/Library/Application Support/agent-farm/settings.json` | `~/.config/agent-farm/settings.json` |
| log | `~/Library/Logs/agent-farm/agent-farm.log` | `~/.local/state/agent-farm/agent-farm.log` |

On Linux `$XDG_CONFIG_HOME` and `$XDG_STATE_HOME` move them, if you set those.

Errors stay in the log. On screen there is only the fleet line's `⚠ N` badge, and a short
note when `o` fails. **Open Log Folder** (in the Monitor menu on the Mac, at the top of the window on
Linux) opens the folder holding the log, which records failed focus attempts and why, unreadable
registry files, malformed transcript rows and any crash. If the monitor inside the window ever stops, the window says so and
**Restart Monitor**, in the same place (⌘R on the Mac), starts it again.

## How it works

Claude Code keeps a registry entry per running session in `~/.claude/sessions`, with its
busy or idle state, and appends every turn to a transcript under `~/.claude/projects`;
subagents get transcripts of their own next to their lead's. agent-farm tails those files
once a second, checks their modification times once a minute for the expiring pane, looks at
which shells each session's process is running, and draws what has changed. While nobody can see its
window it draws nothing, as far as the desktop tells it so. On a Mac with about 1,800 processes it
uses about 5% of one processor core.

On the Mac, which tab owns which terminal comes from iTerm2's Python API over one connection, made while
iTerm2 is running (agent-farm never starts it): iTerm2 hands out one pass for it, through
AppleScript, and then announces every tab that opens, closes or moves. agent-farm re-reads
the tabs then and once a minute, and brings a tab forward over the same connection. On Linux (X11)
it asks the window manager which window belongs to the session's terminal.

Codex hooks provide lifecycle signals. `UserPromptSubmit`, `PreModelRequest` and `PostToolUse`
mark a turn busy; `PermissionRequest` marks it waiting; `Stop` and `Interrupt` mark it idle; and
`SessionEnd` marks it dead. `SessionStart` alone does not establish a state. After a permission
request, the row stays waiting until Codex makes its next model request, the turn ends, or 30 minutes pass. A busy state expires after
15 minutes without another event. Expired or unresolved state is `unknown` locally and is never
reported. After a resumed session, sharing stays suspended until a new event establishes a state.
The documented app-server's `thread/read` resolves only the exact hook-observed session id to a
title and working folder. Its runtime status is not used because a separate app-server can report
`notLoaded` while Codex Desktop is active. The title is the name your agent-grange patterns are matched
against, and the one [agent-frolic](https://github.com/djp3/agent-frolic), a board of open pull
requests, finds a pull request by. Pressing `o` brings the ChatGPT app forward (on Linux, on X11 only,
and when it has a window open); the app-server does not expose a way for agent-farm to select one
particular conversation. See the
[Codex session sharing guide](docs/codex-session-sharing.md) for setup and event details.

With reporting on, the matching sessions go to agent-grange as one `PUT` to
`https://127.0.0.1:7788/v1/statement`, or to the address and port the settings name: a
statement, which is the list
(`{"github_account", "agent_name", "state"}` for each session) with the lead agent's id, its
group, two serial numbers and the time it expires, and an ML-DSA-44 signature over all of
that. Before the first, agent-farm asks the grange which key it remembers for the lead agent
(`GET /v1/mesh/gossip`), and signs nothing with a key file that is not that key. The entry
file beside the key file says under which group and key serial to sign; agent-farm cannot
check the super user's signature on it, and the grange, which can, still decides. Each
request carries a signature of its own too, in six `Grange-` headers: the same key's, over
the method, the path, the time and a hash of the body. Each goes over an encrypted connection of
its own, and before anything is sent on it the grange has to prove the TLS key whose fingerprint
you confirmed (`grange_tls_keys` in the settings file, by address and port). With the grange on your own
computer the requests never leave it. agent-grange carries the statement to the rest of the
team, and every grange checks the signature for itself.

The app is a Python program (Textual) running inside a native window; see
[DEVELOPMENT.md](DEVELOPMENT.md) to run it from source, build the app or cut a release.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).

The app icon's rooster is from [Noto Emoji](https://github.com/googlefonts/noto-emoji),
copyright Google LLC, used under its open license; see
[NOTICE-noto-emoji.txt](resources/NOTICE-noto-emoji.txt).

The Mac app carries [Sparkle](https://sparkle-project.org) and
[SwiftTerm](https://github.com/migueldeicaza/SwiftTerm), each under its own license, whose
text is in the app beside its own, in `Contents/Resources` (`LICENSE-Sparkle`,
`LICENSE-SwiftTerm`).
