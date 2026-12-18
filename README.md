# Relay

**One terminal chat for Claude Code and OpenAI Codex.** Switch agent or model in the middle of a
conversation and the context comes with you. Relay uses the logins you already have: no API keys.

![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![Textual](https://img.shields.io/badge/TUI-Textual-5a4fcf)
![Ruff](https://img.shields.io/badge/lint-ruff-d7ff64)

![Relay demo: a real session moving between Claude and Codex](docs/demo.gif)

## Why

If you use both Claude Code and Codex, moving work from one to the other usually means asking
one agent for a handoff note and pasting it into the other. The note misses things (a rule you
gave early on, a fix that already failed), and the second agent re-reads every file to be safe.

Relay keeps a single event log of the conversation and gives each agent exactly what it missed:

- **Switch any time.** `/switch codex` and keep typing. Nothing is sent until your next prompt.
- **A brief, not a transcript.** Your original request, pinned rules, still-failing commands and
  changed files, rebuilt from the log with no extra model call.
- **Diffs instead of re-reads.** An agent coming back gets only the diffs of files it had already
  seen, and a list of the ones that didn't change.
- **Context Guard.** A live context meter per agent, a fresh session seeded from the brief before
  the provider's lossy auto-compaction kicks in, and a stop for stuck retry loops.
- **Shared memory.** `/remember` writes project facts to `AGENTS.md`, which both agents read.

```
┌ Relay · ~/code/myapp ──────────────────────────────────────────────┐
│ you     make the stats widget bigger                               │
│ claude  Reading src/Dashboard.tsx…                                 │
│         · Edit src/Dashboard.tsx  ✓                                │
│         · Bash npm test  ✗ 2 failed (toggle.test.ts)               │
│ claude  Done. The card now uses min-height 320px.                  │
│          ── switched to codex · context carried over ──            │
├────────────────────────────────────────────────────────────────────┤
│ > fix the failing tests                                            │
├────────────────────────────────────────────────────────────────────┤
│ codex · default model · working · “make the stats widget bigger”   │
└────────────────────────────────────────────────────────────────────┘
```

## Results

Relay was benchmarked against what developers do today: ask the agent for a handoff note, then
paste it into the other tool.

| Result | Setup |
|---|---|
| **21% fewer tokens at equal quality** | 6 paired runs on real agents (Claude ↔ Codex, 3 each way). Both methods passed every hidden test and left frozen code untouched; Relay used fewer tokens in 5 runs and tied in the sixth. |
| **Handoffs up to 72% smaller** than the full conversation | Relay kept every planted fact (request, rules, failing tests, changed files); a naive "last few turns" cut lost 3 of 5. |
| **About 95% fewer tokens when an agent returns** | It gets diffs of what changed instead of re-reading every file it had seen. |

Caveats: the live runs used one small task, with the providers' own token counts. About 95% of
those tokens are cheap cache reads; counting only uncached input and output, Relay saved about
10%. The other two results come from scripted conversations, with tokens estimated as
characters / 4.

Method, full results and the commands to reproduce them: [`bench/README.md`](bench/README.md).

## Quick start

**You need:**

- Python 3.12+
- [Claude Code](https://docs.anthropic.com/en/docs/claude-code), logged in: `claude auth login`
  (check with `claude auth status`)
- [Codex CLI](https://github.com/openai/codex), logged in: `codex login` (check with
  `codex login status`)
- git (optional; used to describe uncommitted changes and to diff files between turns)

**Install** from a clone of this repo:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e .
```

Or, to have `relay` available everywhere: `pipx install .`

**Run** it in the project you want the agents to work on:

```bash
cd ~/code/myapp
relay                     # starts with the configured provider (Claude by default)
relay --provider codex    # starts with Codex
```

> [!WARNING]
> Agents edit files and run commands **inside the project folder without asking**. There is no
> approval UI yet, so use Relay in repos you trust.

Relay never asks for or stores API keys. Claude runs through the Claude Agent SDK, which starts
its bundled Claude Code with your Claude Code login (`ANTHROPIC_API_KEY` and
`ANTHROPIC_AUTH_TOKEN` are blanked for it). Codex runs as `codex app-server` with your Codex
login.

Tested with Claude Code 2.1.351 (`claude-agent-sdk` 0.2.198), codex-cli 0.178.0 and Textual 8.2.8.

## Usage

### Commands

| Command | What it does |
|---|---|
| `/clear` (or `/new`) | Start a new, empty conversation. Keeps the provider and model. The old one stays in `/resume`. |
| `/resume` | Pick a previous conversation of this project (type to filter, Enter to open). |
| `/resume <text>` | Open the newest conversation whose title matches. |
| `/switch [claude\|codex]` | Switch provider; with no argument, toggle. The context carries over. |
| `/model [name]` | Change model. With no name, pick from a list grouped by provider. Picking the other provider's model switches to it. |
| `/pin <rule>` | Pin a rule every agent must follow, e.g. `/pin use pnpm, never npm`. It goes into every handoff and is never trimmed. |
| `/unpin <number>` | Remove a pinned rule (`/brief` shows the numbers). |
| `/remember [fact]` | Save a lasting project fact to `AGENTS.md`, which both agents read in every new session, e.g. `/remember tests need TZ=UTC`. Also pins it. With no text, saves the current pins. |
| `/brief` | Show the brief every agent gets on a handoff, its size, and what the whole conversation would cost in full. |
| `/compact` | Start the current agent afresh on your next prompt, seeded with the brief and recent turns (see [Context Guard](#context-guard)). |
| `/help` | List commands and keys. |

If the agent is working when you run a command that changes session (`/clear`, `/resume`,
`/switch`, or a `/model` on the other provider) or the pins (`/pin`, `/unpin`, `/remember`),
Relay asks whether to wait or interrupt.

### Keys

| Key | |
|---|---|
| `Esc` | Interrupt the agent's current turn |
| `Ctrl+C` twice | Quit |
| `↑` / `↓` | Previous / next input |
| `Tab` | Complete a `/command` |

### Errors

Errors say what happened and what to do next:

```
✗ Claude hit its usage limit — /switch codex to continue
✗ Codex isn't logged in — run `codex login` in a terminal, then send your prompt again
✗ Claude stopped — send your prompt again to reconnect, or /switch codex
```

### Configuration

Optional, at `~/.config/relay/config.toml` on Linux or
`~/Library/Application Support/relay/config.toml` on macOS:

```toml
default_provider = "claude"

[models]
claude = "sonnet"
codex  = ""            # empty = Codex's default

[context]
seed_token_budget = 10000
refresh_at_percent = 75  # start an agent afresh from the brief at this context fill (1–100)
```

### Where Relay keeps its data

| What | Linux | macOS |
|---|---|---|
| Conversations (SQLite) | `~/.local/share/relay/relay.db` | `~/Library/Application Support/relay/relay.db` |
| Log | `~/.local/state/relay/log/relay.log` | `~/Library/Logs/relay/relay.log` |

## How it works

### Context sync

Relay keeps its own event log of every conversation (prompts, replies, tool one-liners, errors,
switches). That log is the source of truth; each provider session is a cache of it.

Every provider session remembers the last event it has seen. On each prompt Relay sends that
session only what it missed, in front of the prompt:

| Situation | What the agent gets |
|---|---|
| Same provider, next prompt | just the prompt |
| First prompt on a provider in this conversation | a **seed** with the conversation so far + the prompt |
| Back on a provider after using the other one | a **catch-up** with only the other agent's turns + the prompt |
| Provider session lost or can't be resumed | a new session with a seed |

The seed and catch-up are a compact `<relay-context>` block: user messages, final replies,
one-line tool summaries, errors, plus `git diff --stat` / `git status --short`. File contents
aren't included, since the agent can read the files itself. The block fits a token budget
(about 10k by default): the 3 newest turns in full, older ones collapsed to a line, the oldest
dropped as `(N earlier turns omitted)`. Your new prompt is never cut. Nothing is sent at switch
time, so switching back and forth costs nothing.

### The brief

Collapsing old turns saves tokens, but it is also where handoffs usually lose things: a rule you
gave in turn 5, or a fix that already failed. So every seed and catch-up starts with a **brief**,
built from the event log (no extra model call):

```
## Brief

Original request:            (seeds only, once the first turn has been collapsed)
  add dark mode using CSS variables

Pinned by the user (always follow these):
1. use pnpm, never npm

Still failing (don't retry these unchanged):
- Bash npm test → Tests: 2 failed, 22 passed

Files changed in this conversation:
- src/theme.ts (claude, codex)
```

- **Pinned** rules come from `/pin` and are never trimmed. A new pin also reaches the current
  agent on its next prompt.
- **Still failing** lists failed commands and tool calls (last output line) until the same call
  succeeds; at most 5.
- **Files changed** come from the agents' edit tools, with the agent that changed each; at most 20.

Each handoff adds a line to the chat, e.g. `── handed codex ~2,159 tokens of context covering 40
turns ──`, and `/brief` compares the brief with the whole conversation in full.

### Diff-only catch-up

When an agent comes back after the other one worked, it doesn't know which of the files it read
are still current. It either re-reads them all (tokens) or trusts its memory and overwrites the
other agent's edits (bugs). Relay tells it exactly:

```
## Files you've seen that changed since your last turn
src/module2.py
@@ -21,5 +21,5 @@ def func_2_6(x):
 def func_2_7(x):
-    return x * 7
+    return x * 70

## Files you've seen, unchanged since your last turn (no need to re-read)
src/module0.py, src/module1.py, src/module3.py, src/module4.py, src/module5.py
```

- **What each agent has seen:** the files it read or edited (Claude's `Read`/`Edit`/`Write`
  tools; Codex's file edits and the commands it reports as reads, e.g. `cat`).
- **When it saw them:** at the end of every turn Relay snapshots the working tree as a git tree
  (`git add -A` + `git write-tree` into a *temporary* index). Your index, branches and history
  aren't touched; git only gains unreachable objects that `git gc` cleans up.
- **On a catch-up** (never on a first seed: a new session has seen nothing), Relay diffs the
  agent's last snapshot against the tree now, for the files it has seen only. Diffs share a
  ~1.5k-token cap; a file whose diff doesn't fit is named with "re-read it". Changes you made
  yourself in between show up too.
- The handoff line says what was saved, e.g. `── handed claude ~203 tokens of context covering 1
  turn · diffs for 1 seen file, 5 unchanged (~6,540 tokens if re-read) ──`.

This works only in git repos; elsewhere the catch-up has no diffs.

### Context Guard

Long sessions go bad quietly: answers get worse as the context window fills, and when the
provider finally auto-compacts, its summary drops details you cared about. Agents also get stuck
re-running the same failing command. Relay watches for both.

- **Context meter.** The status bar shows how full each agent's context window is, e.g.
  `claude · sonnet · idle · ctx claude 41% · codex 18% · "add dark mode"`. Claude reports it via
  the Agent SDK's `get_context_usage()`; Codex via `thread/tokenUsage/updated` (the latest request
  against `modelContextWindow`). It appears after an agent's first turn in this run.
- **Relay-owned compaction.** Once an agent's context passes `refresh_at_percent` (75% by
  default), or after `/compact`, your next prompt goes to a **fresh session of the same agent,
  seeded with the brief and recent turns**, before the provider's own auto-compaction kicks in.
  Your messages and pins stay word for word, and the chat says what happened. The fresh agent
  re-reads the files it needs, as after any compaction.
- **Stuck-loop stop.** If the same tool call fails 3 times in one turn, Relay interrupts the turn:
  `── codex ran “$ pytest -q” 3 times and it failed each time: stopped the turn. Try /switch
  claude for a fresh look. ──`

### Shared memory

Pins last for one conversation; `/remember` lasts for the project. `/remember <fact>` adds the
fact as a bullet to a Relay-managed section of `AGENTS.md` at the project root:

```
<!-- relay:memory -->
- tests need TZ=UTC
<!-- /relay:memory -->
```

Codex reads `AGENTS.md` at the start of every session. Claude reads it through an `@AGENTS.md`
line in `CLAUDE.md`, which Relay adds once (creating `CLAUDE.md` if needed) and says so. Relay
only writes between its markers; the rest of both files is yours. To view or remove entries,
edit `AGENTS.md`. Agents that are already running read it only when their session starts, so
`/remember` also pins the fact to carry it to them until then.

### Architecture

```
┌──────────────────────── Textual UI (src/relay/tui) ─────────────────────────┐
│  Chat view · prompt + command hints · status bar                            │
│  Resume picker · model picker · wait/interrupt dialog                       │
└──────────────▲───────────────────────────────────────────┬──────────────────┘
               │ AgentEvents                               │ prompts, /commands, Esc
┌──────────────┴──────────────── Core (src/relay/core) ────▼──────────────────┐
│  commands.py   conversations.py   sync.py   store.py (SQLite)   models.py   │
│  brief.py (Living Brief)   seen.py (diff-only catch-up)   guard.py   git.py │
│  memory.py (shared project memory in AGENTS.md)                             │
│                                                                             │
│  adapters/claude.py                              adapters/codex.py          │
│  ClaudeSDKClient → AgentEvent         app-server JSON-RPC → AgentEvent      │
└──────────────▲─────────────────────────────────────────────▲────────────────┘
               │                                             │
        Claude Code (one process                    codex app-server (one
        per conversation)                           process, shared)
               └────────── both work in your project folder ──┘
```

- `core/` has no UI code; everything in it is tested without a terminal.
- Only the adapters know provider formats; everything above them speaks `AgentEvent`.
- Provider processes start lazily, on the first prompt that needs them, and are stopped on quit.

## Project structure

```
src/relay/
  cli.py              the `relay` command
  config.py           optional config file
  core/               everything except the UI; never imports Textual
    events.py         AgentEvent: the one format above the adapters
    conversations.py  event log + the provider sessions that cache it
    sync.py           seed and catch-up rendering
    brief.py          the brief
    seen.py           diff-only catch-up
    guard.py          Context Guard
    memory.py         /remember and AGENTS.md
    commands.py       slash commands
    store.py          SQLite storage
    adapters/         the only code that knows Claude and Codex formats
  tui/                Textual app, widgets and screens
bench/                token-saving benchmarks (see bench/README.md)
docs/demo/            scripts that record the demo GIF
```

- The Codex adapter follows the `codex app-server` JSON-RPC protocol. To read its full schema,
  generate it from your installed Codex: `codex app-server generate-json-schema --out schemas/codex`
  (not committed; regenerate it after a Codex upgrade to see what changed).
- `python -m relay.dev_chat --provider claude` chats with one provider in a plain terminal,
  without the TUI. Handy for checking an adapter after a CLI upgrade.
- Benchmarks: `python -m bench.offline` and `python -m bench.live`
  (see [`bench/README.md`](bench/README.md)).

## Known limitations

- **No approvals.** Agents edit files and run commands in the project folder without asking.
- **One thing at a time.** You can't send a prompt while the agent is working: wait or press
  `Esc`. There is one conversation at a time.
- **Seeds are summaries.** The other agent sees one-line tool summaries, not full output, and long
  conversations are trimmed to the token budget.
- **Unknown model names** passed to `/model <name>` go to the current provider as-is. If the
  provider doesn't know the name, it says so on the next prompt.
- **The first `/model` can take a few seconds.** Claude Code only lists its models when it
  starts, so Relay starts a short-lived Claude Code process for it (once per run).
- **Provider protocols change.** Relay is tested with the versions above. After upgrading Claude
  Code or Codex, regenerate the Codex schema, compare it with the old one, and check both
  providers with `relay.dev_chat`.
