# worklog

Every Claude Code session on your machine, in one local app:

- **The desk** (`/desk`): what each open session needs from you right now,
  replying to it without switching windows, what happened while you were away,
  your pull requests and issues, when a session has grown long enough to start
  fresh, and how much of your plan is left. It also comes as a small native
  macOS app with a menu-bar popover.
- **The catalog and thread tracker** (`/`): a searchable catalog of every
  session with a summary of what it did, terminals that resume any of them, and
  a tracker for work that moves between sessions and accounts. The `wl` CLI
  reads and writes the same data.

![The desk's Sessions screen, invented demo data](docs/sessions.png)

Everything is derived from the transcripts Claude Code already writes. There is
no list to maintain: a session appears when its transcript does and updates as
it grows. It is a local Python server bound to `127.0.0.1`. Nothing leaves your
machine except the calls you already make: `claude` for summaries and replies,
`gh` for GitHub.

## Contents

- [Install](#install)
- [The desk](#the-desk)
- [The desktop app](#the-desktop-app)
- [The catalog](#the-catalog)
- [Summaries](#summaries)
- [Terminals](#terminals)
- [Accounts](#accounts)
- [Threads](#threads)
- [CLI](#cli)
- [Configuration](#configuration)
- [Data and privacy](#data-and-privacy)
- [HTTP API](#http-api)
- [The code](#the-code)
- [Troubleshooting](#troubleshooting)
- [Caveats](#caveats)
- [Credits and license](#credits-and-license)

## Install

You need:

- **Python 3.11+** (`tomllib`). The catalog, threads, CLI and terminals need
  nothing else.
- **Claude Code** on your PATH and logged in (`claude --version`).
- **`gh`** logged in (`gh auth status`) for the Pull requests and Issues
  screens. An Issues screen that reads a GitHub Project needs the `read:project`
  scope, and `project` to move an issue's Status (`gh auth refresh -s project`).
- **macOS** for the desktop app and `claude agents`; the server itself is plain
  Python.
- **Rust 1.90+** and `cargo`, only to build the desktop app.

```bash
git clone https://github.com/rockhunters08/worklog.git && cd worklog
python3.11 -m venv .venv
.venv/bin/pip install claude-agent-sdk        # optional: replying, Start fresh, New session, Start session
cp worklog.example.toml worklog.toml          # optional, git-ignored; every key is optional
./desk.sh                                     # http://127.0.0.1:8787/desk
./worklog.sh                                  # the same server, opened on the catalog at /
./desk.sh stop
```

Without `claude-agent-sdk` everything else works; the reply box says what it
needs. `desk.sh` and the app use `.venv/bin/python` when it exists, else
`python3`. `python3 -m desk [-p PORT]` runs the server in the foreground.

The settings that matter on day one:

| key | why |
|---|---|
| `[accounts] default = "you@example.com"` | the email of the login in `~/.claude`. Replying resumes a session under the login it ran with, and refuses one it cannot map. |
| `[user] names = ["Your Name", "handle"]` | your own names, so the summariser never lists you as a colleague |
| `[github] org = "your-org"` | PRs in this org show as `repo#123` |
| `[paths] code_root = "~/code"` | sessions started under here resume without a `cd`; Start session on an issue runs in `<code_root>/<owner>/<repo>` or `<code_root>/<repo>` when that checkout exists |
| `[enrich] auto = true` | summarise new and grown sessions for the catalog by itself (about a cent each) |
| `[desk] summarise_waiting = true` | one headless haiku call per new end of turn of an open session (about a cent each); `false` keeps a heuristic instead |
| `[issues] enabled = true` | the Issues screen; see [Issues](#issues) |

`worklog.example.toml` lists every key with its default and what it does. The
file is re-read when it changes; only `[paths]` and `[server]` need a restart.

The first start reads every transcript under `~/.claude/projects` (a few
seconds per thousand sessions) and, on the Pull requests screen, every PR your
sessions opened in the last 45 days (once; about a minute for 500, then
conditional requests that cost nothing).

To try it on invented data first:

```bash
./demo/make_desk_demo.py /tmp/wl-demo
WL_CONFIG=/tmp/wl-demo/desk-demo.toml .venv/bin/python -m desk -p 8799   # then open http://127.0.0.1:8799/desk
```

**Upgrading**: `git pull`, then click **Restart server** in the desk's sidebar.
The server notices that the code on disk is newer than what it loaded and
re-runs itself in place (same process, so the app still stops it on quit;
refused while a reply is working or a start fresh is running; open pages keep
working and offer a reload). Rebuild the app only when `desktop/` changed.

## The desk

- **Digest** (`#digest`): what happened while you were away. *Since you left*
  (the end of your last visit with the desk window focused; more than 15
  minutes away ends a visit), *Last 24 hours* or *This week*. Sections:
  *Needs you* (whatever the window: they are still waiting), *Pull requests that
  moved* (opened, reviewed, commented on, checks finished, merged or closed),
  *Finished* (a session's turn ended and nothing waits on you), *Failed* (a turn
  that ended on an API error, a desk reply or start fresh that failed) and
  *Heads up* (a plan meter at 80% or about to run out, low disk, sessions that
  should start fresh, a background job that keeps failing). Each item has a
  button to mark it seen, and there is *Mark all as seen*; an item comes back if
  the same thing changes again. Opening the desk on a new visit with unseen
  items lands here.
- **Sessions**, grouped by your own groups. Inside a group the ones that need you
  come first: *Needs permission*, *Has a question*, *Waiting on you*; then
  *Working*, *Waiting on a watcher*, *Ready for review*, *Waiting on others*,
  *Done*. Each row has the one line it is waiting on, age, repo and branch, PRs,
  labels, people, where it is open, and a health chip.
- **Live state** comes from `claude agents --json` (every 5 s) and the session
  registry it reads, merged with the transcripts. That includes sessions in
  Cursor's or VS Code's Claude Code panel. What a session waits on is
  summarised by one cheap headless `claude` call per new end of turn
  (`[desk] summarise_waiting`); until then a heuristic over the last reply.
- **Watchers**: an open, idle session that armed something to wake itself is
  *Waiting on a watcher*, not *Done*: a background command (`run_in_background`,
  such as a script polling a PR), a *Monitor*, a scheduled wakeup (`/loop`), a
  cron, or a background agent. A watcher is flagged **stale** when what it waits
  for is over: the PR it watches is merged or closed, a Monitor expired without
  its notice, a wakeup time passed without a prompt. Nothing is started or
  stopped from here. Settings: `[watchers]`.
- **Filters**: Needs you, Watchers, groups, labels and people (AND), month, and
  a search over every prompt you typed, with the matching prompt shown.
- **The panel**: group, labels, people; the permission request, question,
  reply, watchers or PR it is waiting on; recent tool calls; a reply box. The
  button at the top right hides the list so the panel gets the whole width.
- **Replying** resumes the session with the Agent SDK. While it works the
  panel streams the conversation: Claude's text, a *Thinking* row per thinking
  block, each tool call headed by Claude's description of it with its output
  collapsed under it. Permission requests and questions come back to the page
  (*Approve once*, *Always allow in this repo*, *Deny* with instructions).
  **Approvals** says how that session's tool calls are approved: *Auto* (the
  default: Claude Code's auto mode), *Ask each time*, *Edits only* or *Never
  ask*; kept per session, default `[desk] permission_mode`. **Model** and
  **Effort** say which model and reasoning effort replies run with, defaulting
  to Claude Code's own settings. A session open elsewhere (Cursor, a terminal)
  is never resumed, because two processes would write one transcript; you can
  *Fork and send* instead.
- **Health**: *Fresh*, *Getting long*, *Start fresh*, from context size,
  compactions, prompts and topic drift. *Start fresh* asks the session for a
  handoff note, saves it under `handoffs/`, starts a new session in the same
  directory with the note, links the two and marks the old one done.
- **Usage**: Session (5hr), week, and week per model, with reset times and a
  forecast, read from Claude Code's `get_usage` control request.
- **Pull requests** (`#prs`): every PR your sessions opened, read from GitHub:
  checks, review decision, mergeability, unresolved review threads. Filter by
  ready to merge, needs changes, waiting, drafts, merged this week. Pick review
  comments and *Send N comments to the session* (or *Copy as prompt* when the
  session is open elsewhere). The merge box runs `gh pr merge` with your
  method, delete-branch and auto-merge choices, always with
  `--match-head-commit` for the commit on screen and never with `--admin`, and
  asks first.
- **Issues** (`#issues`): see below.
- **Disk** (`#disk`): free space live, and what fills the disk, measured in the
  background every `[disk] measure_minutes` and on *Measure now*: Docker, Claude
  Code (session worktrees, transcripts, the rest of `~/.claude`), code
  (`node_modules`, build outputs), caches and temp files. Each cleanup shows the
  exact command and asks first: Docker's build cache and unused images (never
  volumes), leftover session worktrees (no session, nothing uncommitted, nothing
  unpushed), old temp items no process has open, and the npm, Homebrew and pip
  caches. Transcripts are never offered.
- **Setup**: the MCP servers, skills and plugins Claude Code has on this
  machine, read-only, with `claude mcp list`'s health for each server.

### Issues

Off unless `[issues] enabled = true`. Every open GitHub issue assigned to you,
read with one paged GraphQL search through `gh` (read-only, a few seconds for a
couple of hundred issues), limited to `[issues] owners` when set:

- **Themes**: each issue that has sub-issues, grouped with them, then the rest
  by repository. Every row shows the status, any open session on it, the due
  date, how many issues it blocks, the last update and a next step: a linked
  PR, a blocker, or the first unchecked `- [ ]` task.
- **Suggested next**: 3 to 5 issues picked by one headless `claude` call over
  the candidates and their last two comments (on *Refresh* only). Each shows
  why it was picked (due date, an urgent label, other issues waiting on it,
  already under way, nearly done) and either the session already on it or
  *Start session*: a new session in the repo's checkout whose first prompt is
  `[issues] start_prompt`.
- **Issues with more than one session**, matched by the open sessions whose
  name or prompts mention the issue (`owner/repo#n`, `repo#n` or its URL).
- **Project changes**, when a GitHub Project is configured (`[issues]
  project_owner` and `project`, a user's or an org's): issues not on the
  project, issues past their due date (`[issues] due_field`), and issues marked
  `active_status` with no update for `stale_days`. With `blocked_status` set,
  also blocked issues whose status says otherwise. A change that is a plain
  status move gets a button, which asks first and is the screen's only write.
  Without a project every issue shows as Open and nothing is suggested.

## The desktop app

`desktop/` is a minimal [Tauri 2](https://v2.tauri.app) shell: a native window
(the system WebView, not Electron) that starts this repo's server, shows the
desk, and stops the server on quit. It is the same page as in a browser.

You need macOS with Xcode or its command line tools (`xcode-select --install`).
Then one command builds the app, installs it in `~/Applications` and opens it:

```bash
./desktop/build.sh --install --open
```

The script installs what is missing:

- **rustup**, through Homebrew. Without Homebrew, it stops and points you to
  [rustup.rs](https://rustup.rs).
- **The latest stable Rust.** It always updates, because an older stable can't
  install the current Tauri CLI.
- **The Tauri CLI** (`cargo install tauri-cli`).

On an Apple Silicon Mac the first run takes a few minutes, mostly compiling the
CLI; later builds take about a minute. Leave out `--install` to keep the app in
`desktop/src-tauri/target/release/bundle/macos/`. To do the same by hand:

```bash
brew install rustup && export PATH="/opt/homebrew/opt/rustup/bin:$HOME/.cargo/bin:$PATH"
rustup default stable && rustup update stable
cargo install tauri-cli --version "^2.12" --locked
cd desktop && cargo tauri build --bundles app
cp -R "src-tauri/target/release/bundle/macos/Worklog.app" ~/Applications/
```

Homebrew's rustup is keg-only, so `rustup` and `cargo` are not on your PATH
until you add `/opt/homebrew/opt/rustup/bin`, as above, or in your shell profile.
The app is tied to the checkout it was built from, so rebuild it after moving
the repo.

- It runs `python -m desk` from the repo it was built in (`WORKLOG_DIR`
  overrides at run time; `WORKLOG_REPO` at build time), with
  `.venv/bin/python` when present, on the port in `worklog.toml`. If a server
  is already listening there (`./desk.sh`), the window uses it and leaves it
  running.
- An app started from Finder or at login gets a bare PATH, so the server is
  given the login shell's PATH plus `~/.local/bin` and Homebrew, where `claude`
  lives.
- The window shows only the desk. Links to GitHub, claude.ai and the catalog
  page open in your browser.
- **The menu-bar icon** shows how many sessions need you. Clicking it opens a
  popover: the sessions that need you, with *Approve* / *Deny* or the question's
  options in place when the desk is driving the session; PRs ready to merge;
  working sessions; sessions waiting on a watcher; the plan meters; free disk.
- **The Dock badge** is the same count. **Notifications** (through `osascript`,
  so no extra permission) when a session starts needing you, a PR becomes
  mergeable, or the disk goes low; **View › Notify Me** turns them off.
- Menu: **Launch at Login**, **Reload** (⌘R), **Open in Browser**, **Notify Me**,
  **Show Server Log** (`serve.log`).

## The catalog

`/` opens on the **sessions** catalog: every transcript under
`~/.claude/projects`, the same files the `claude --resume` picker reads, newest
activity first, grouped by month. Each row carries:

- a name: your **label** if you gave one, else the summariser's **auto label**,
  else the session's name (what `/rename` set), else Claude's auto title, else
  the first prompt
- **what happened**: a 2-3 sentence summary, with **where it ended** in the
  expanded row
- the `claude --resume "<name>"` command, click to copy, prefixed with
  `cd <project> &&` when the session did not run from your code root; the
  expanded row also offers the by-uuid form, for when the red `name ×N` chip
  says the name is shared
- tags (yours and auto), the colleagues named, how many PRs it opened, how many
  prompts it had, and any thread that ran in it
- an **active** pill when the session had activity inside the last
  `catalog.active_hours`

The expanded row adds the PRs as links, tickets mentioned, repos edited, the
first prompt, the closing reply, every name the session has had, the uuid, the
dates, and editors for your label, tags and note.

**Search** runs on the server over everything you typed in each session plus
labels, names, summaries, outcomes, tags, people, PR links, ticket ids, repos
and the closing reply. Every word must match. The rail filters by tag, people,
repo, project directory and month. Tiny sessions (one prompt, nothing saved)
stay hidden unless `include tiny` is on.

Deep links: `#s/<uuid>` opens one session; `#t/<uuid>` opens it with its
terminal; `#threads` and `#w7` open the tracker and one thread.

`catalog.py` reads each transcript once in full and then only the bytes
appended since the last pass, so the first scan of a few hundred sessions takes
seconds and a rescan takes milliseconds. The cache is `sessions-cache.json` and
can be deleted at any time. From each transcript it keeps the names
(`custom-title`), the auto title, every prompt you typed (the first 400
characters of each, for search), dates, project directory, git branch, PRs
(`pr-link` records), repos edited (`file_path` arguments under your code root),
ticket ids (`tickets.patterns`), the closing reply and the compaction summary.
Sub-agent transcripts are ignored.

## Summaries

`python3 -m desk.summarise` sends a digest of a session to a headless
`claude -p` call and stores a short **auto label**, a 2-3 sentence **summary**,
a one-line **outcome**, 1-4 **tags** from the vocabulary in your config, and
the **people** named (your own names are filtered out). The call runs with no
tools, no MCP servers, no settings and no CLAUDE.md: about a cent and 25
seconds per session with the default `haiku` model, 8 in parallel. A session is
summarised again when it has grown by a quarter.

With `enrich.auto = true` the server runs this itself: a new session as soon as
it is discovered, grown ones at most every ten minutes. By hand:

```bash
python3 -m desk.summarise                  # every session with no summary, or grown by a quarter since
python3 -m desk.summarise --limit 20       # newest 20 of those
python3 -m desk.summarise cache-fix 3c9e   # just these (name, uuid or prefix); --force to redo
python3 -m desk.summarise --dry-run        # print the digests it would send, no call
```

Your own label, tags and note are never touched by it.

## Terminals

Every catalog row has a **term** chip, and the expanded row has **terminal
here** and **open in Terminal**. Both resume the session by uuid, in the
directory it ran from, under the account it last ran with.

- **terminal here** opens a terminal in a dock at the bottom of the page, one
  tab per session. Drag the dock's top edge to resize it.
- **open in Terminal** opens the session in your terminal application: macOS
  Terminal.app by default, iTerm with `launch.terminal = "iTerm"`, or any other
  with `launch.terminal = "command"` and a `launch.command` template that gets
  `{cmd}` and `{cwd}`, for example `open -na Ghostty --args -e {cmd}`.
- With **tmux** installed a session's terminal is a tmux session named
  `wl-<uuid prefix>`, and the page, your terminal app and a plain `tmux attach`
  all reach the same running `claude`. Closing a tab only detaches. Without
  tmux closing the tab ends the conversation. `launch.tmux = false` turns the
  wrapping off.
- `./wl launch <session>` does the same from a shell; `-p` prints the command.

The in-page terminal is xterm.js (vendored under `desk/web/static/`) over a
WebSocket to a pty (`desk/term.py`, standard library only).

## Accounts

Claude Code keeps one login per config directory, so running sessions under
several accounts means one `CLAUDE_CONFIG_DIR` per account. Each transcript
records the login it ran under, and sessions are resumed (from a terminal or a
desk reply) with that one; sessions from before that was recorded use
`accounts.default`.

```bash
./wl account add you+work@example.com work   # ~/.claude-accounts/work, recorded in worklog.toml
CLAUDE_CONFIG_DIR=~/.claude-accounts/work claude auth login --email you+work@example.com
./wl account ls                              # every account and whether it is logged in
```

An account directory is a set of symlinks back into `~/.claude`, so every
account sees the same transcripts and configuration; only the login differs.

## Threads

The **threads** switch on the catalog page is a tracker for work that outlives
one chat: title, priority P0-P3, status, people, tags, a check-on date, and the
history of which session each leg ran in. Name sessions `account/topic` and the
account shows as a chip.

- **open / everything / done & parked** tabs, each with a count
- drag a row to reorder it, or into another priority band
- **n** new thread, **/** search, **esc** close, click a row to expand
- **copy handoff** puts a markdown block on the clipboard with the title,
  priority, people, session history and every note, to paste as the first
  message of a chat elsewhere
- **check on** pins a thread to the top of the page on that date
- log lines are editable in place; the file is append-only so the original text
  is always still in it
- **start a thread** on a catalog session opens one with that session attached

## CLI

`wl` is the same store from a terminal, for scripts and for Claude sessions
that log their own progress (`SKILL.md` tells a Claude session how).

```bash
./wl catalog cache invalidation          # sessions mentioning all of those words, with summaries
./wl catalog -t infra -w sam --brief
./wl catalog --unlabelled --project api --json
./wl session cache-fix                   # names, dates, summary, PRs, resume command, file
./wl label 7d2b41e0 "cache fix" -t infra -n "PR #412"

./wl add "Login timeout on slow networks" -p P0 -s work/login-timeout -w Sam -t mobile
./wl ls                                  # open threads by priority; --all, --due, --json
./wl show w2
./wl note w2 "reproduced on device, not the simulator"
./wl sess w2 work/login-timeout-2        # thread moved to another session
./wl due w2 2026-09-25                   # check on it that day; `wl due` lists what is due
./wl resume w2                           # print the handoff block
./wl log w2                              # log lines with ids; `wl log w2 n0 "..."` edits, --rm deletes
./wl status w2 blocked | done | waiting
./wl md                                  # regenerate WORKLOG.md
```

`wl session` and `wl label` take a uuid, a uuid prefix, or a session name
(current or former). `WL_SESSION=acct/topic` in the environment makes `add` and
`note` stamp the session automatically.

## Configuration

`worklog.toml` in the repo root (or the file named by `WL_CONFIG`). Every key is
optional; `worklog.example.toml` lists them all with their defaults. The
sections:

| section | what it configures |
|---|---|
| `[paths]` | transcripts, code root, the event log and cache locations |
| `[server]` | the port (`8787`) |
| `[catalog]`, `[enrich]`, `[tickets]`, `[user]`, `[github]` | the catalog, its summariser, ticket regexes, your names, your org |
| `[launch]` | how terminals open |
| `[accounts]` | the default login and the config dir of every other |
| `[desk]` | polling, replies, permission mode, model and effort |
| `[health]`, `[prs]`, `[usage]`, `[digest]`, `[watchers]` | thresholds and refresh intervals for those screens |
| `[issues]` | the Issues screen |
| `[disk]`, `[setup]` | the Disk and Setup screens |

Environment variables `WL_PORT`, `WL_LOG` and `WL_CONFIG` override the file.

## Data and privacy

Nothing leaves the machine except the summariser's digests and desk replies,
which go to whatever your `claude` CLI is logged into, and GitHub reads and the
writes you confirm, through `gh`. The server binds to `127.0.0.1` only.

- `worklog.jsonl` is the only file worth backing up. It is an append-only log
  of events; every write from either page, the CLI or a Claude session is one
  line, so concurrent writers never clobber each other. Thread events carry
  `id` (`w7`); session metadata events carry `op: "smeta"` and `sid`; the
  desk's own events (groups, done marks, start-fresh links, digest marks) carry
  neither `id` nor thread ops, so each reader skips the others'.
- `sessions-cache.json`, `desk-cache.json`, `pr-cache.json` and
  `issues-cache.json` hold prompt text and GitHub data. Delete them to rebuild;
  never commit them.
- `worklog.toml` holds your names and org. Everything above is git-ignored.

**The spawn endpoints**: other sites open in your browser can send requests to
`127.0.0.1`. Anything that runs a command (a reply, a terminal, a summarise
run, a merge, a cleanup) therefore requires a token minted when the server
starts and injected into the page: another origin can request the page but
cannot read it, so it never sees the token. Any write with an `Origin` header
from anywhere but the server's own address is refused.

## HTTP API

All on `127.0.0.1:<port>`, JSON in and out.

| method | path | what |
|---|---|---|
| GET | `/api/state` | every thread, plus the session names, people and tags seen |
| GET | `/api/sessions?q=<words>&rescan=1` | catalog rows matching the search, with scan and summarise status |
| GET | `/api/handoff?id=w7` | the handoff markdown for one thread |
| POST | `/api/event` | one event: `add`, `set`, `note`, `sess`, `note_edit`, `sess_edit`, `note_del`, `sess_del`, `del`, `reorder` for threads; `smeta` (label/tags/note on a `sid`), `enrich` and `launch` (token) for sessions |
| GET | `/api/desk/sessions`, `/api/desk/session?sid=` | the desk's list and one session's panel |
| GET | `/api/desk/prs`, `/api/desk/digest`, `/api/desk/issues`, `/api/desk/disk`, `/api/desk/setup`, `/api/desk/usage` | the other desk screens |
| POST | `/api/desk/<action>` | the desk's writes; those that run a command need the token |

## The code

| path | what |
|---|---|
| `desk/server.py` | the HTTP server and the desk's routes; `auth.py` the spawn token and origin check |
| `desk/page.py` | the catalog and thread tracker routes; `web/index.html` its page, `term.py` its terminals |
| `desk/sessions.py` | the state of every session (list, panel, state rules), replying, Start fresh, New session, the PR glue |
| `desk/restart.py` | restarting the server in place when the code on disk is newer |
| `desk/catalog.py`, `desk/scan.py` | the transcript catalog and the desk's incremental scan (context, tools, PRs, errors) |
| `desk/log.py`, `desk/store.py` | the event log: session metadata and the desk's ops; the thread tracker |
| `desk/summarise.py` | the two headless-claude summarisers: catalog summaries, and where each open session stands |
| `desk/agents.py` | live session state (`claude agents`, the registry) and the Agent SDK runner |
| `desk/github.py`, `desk/issues.py` | pull requests (ETag polling, review threads, merge) and the Issues screen |
| `desk/digest.py`, `health.py`, `usage.py`, `disk.py`, `setup.py` | the Digest, session health, the plan usage meter, the Disk and Setup screens |
| `desk/watchers.py` | what a session armed to wake itself, from the transcript and the process table |
| `desk/config.py`, `desk/accounts.py` | settings and login config dirs |
| `wl`, `SKILL.md` | the CLI, and instructions a Claude session can load to use it |
| `desk.sh`, `worklog.sh` | start or stop the server and open a page |
| `desktop/` | the Tauri app |

Tests:
`python3.11 -m unittest discover -s tests -t .` (they run on invented data
only; with `claude-agent-sdk` installed, `.venv/bin/python -m unittest …` runs
the SDK tests too).

## Troubleshooting

- **A session is missing.** Its transcript is not under `paths.projects`, or it
  is tiny (toggle `include tiny` on the catalog), or it was started by a tool
  that disables session persistence.
- **A page looks stale after an upgrade.** The catalog page reloads itself when
  `index.html` changes; the desk offers **Restart server** when the code on
  disk is newer than the server's.
- **Summaries do nothing or show an error.** Run
  `python3 -m desk.summarise --limit 1` to see the real message. Usually
  `claude` is not on the PATH of the shell that started the server, or it is
  not logged in (`claude -p 'hi'` should answer).
- **Replying says the session is unmapped.** Set `[accounts] default` to the
  login in `~/.claude`.
- **The Issues screen says the project is not readable.** `gh auth refresh -s
  read:project` (or `project` to move Status).
- **Two sessions share a name.** Resume by uuid; the expanded row has the
  command.

## Caveats

- The scanners read Claude Code's private transcript format and session
  registry. That is not a public contract and may change between releases;
  `tools/probe_*.py` re-check the shapes after an upgrade.
- The plan usage meter uses an undocumented `get_usage` control request and
  shows "unavailable" if it stops answering.
- The summariser needs a logged-in `claude` CLI with
  `--no-session-persistence`, `--tools`, `--strict-mcp-config`,
  `--mcp-config`, `--setting-sources`, `--json-schema` and `--system-prompt`.

## Credits and license

The desk (live state, replies, the Digest, pull requests, issues, health,
usage, disk, setup, watchers and the desktop app) was built by Juan Cornejo.

MIT, see `LICENSE`.
