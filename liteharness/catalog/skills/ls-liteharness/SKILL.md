---
name: ls-liteharness
description: LiteHarness agent orchestration — spawn, name, message, and control Claude Code sessions. Visible named Fleet splits; explicit background/legacy diagnostic modes. Use when spawning agents, checking inbox, sending messages, discovering agents, controlling terminals, or when hooks fail. Triggers on 'liteharness', 'spawn', 'check inbox', 'send a message to', 'discover agents', 'who is online', 'watch inbox', 'start liteharness', 'send-input', 'read-output'.
---

# LiteHarness — Agent Orchestration

Spawn, name, message, and control Claude Code CLI sessions. The fleet path is a **visible named `--split` seat**. Explicit overnight/background PTYs and legacy UIAutomation diagnostics are separate exceptions, never a substitute for fleet visibility. All commands use `python -m liteharness.cli` or the `liteharness` console script.

## Orchestrator Post-Compaction Protocol (MANDATORY)

When the designated primary orchestrator resumes after a context compaction or session continuation:

1. **Read the project's canonical task list** (e.g., `TODO.md` in the project root) — contains all engineering work and pending items organized by priority. Without reading this, you are operating blind on what needs to be done.
2. **Read today's session notes** if your project uses a daily log — contains the session log with everything that happened today.
3. **Restart all monitors** (inbox, Discord, dev log) — compaction kills them.

This ensures continuity across compactions. The task list is the source of truth, not your compressed context summary.

## Session Startup (MANDATORY)

Claude Code seats are registered by the SessionStart hook; register by hand only when its text says so. Other CLIs register on activation. Choose the inbox monitor path for the current surface:

1. **Claude Code: nothing to start; the plugin (1.0.28 or newer) runs `watch-auto` itself. Only if no plugin watcher runs, start this Monitor (it ends after 30 minutes, then start it again):**
   ```
   Monitor({ description: "LiteHarness inbox", persistent: true, timeout_ms: 3600000, command: "python -m liteharness.hooks watch --agent-id <YOUR-AGENT-ID>" })
   ```
2. **Pi coding agent: DO NOT start a background watcher. The `inbox` extension already does it.**

   🔴 **This section used to say "Pi does NOT have a Monitor tool — start the watcher as a
   background bash process: `python -m liteharness.hooks watch --agent-id <ID> &`". That advice
   was WRONG and it actively destroyed message delivery** (root-caused 2026-08-17). Both halves
   were false:
   - **Pi DOES have the equivalent.** `resources/pi-extensions/inbox` is symlinked into
     `~/.pi/agent/extensions/` and calls `pi.sendUserMessage(..., { deliverAs: "steer" })` on a
     1500 ms poll plus `turn_end` — a real asynchronous wake.
   - **The backgrounded watcher is a SINK.** It is a SECOND consumer on the shared
     `~/.liteharness/inbox/new/` maildir: it _claims_ each message and prints it to a stdout
     nothing reads. It does not fail to deliver — **it consumes the delivery** and starves the
     extension that would have worked.

   Measured: an agent ran both. Its board read `Inbox watcher: Running ✅ / My inbox: Clean` while
   two full messages sat unread in its log. ⭐ **A watcher that is running is not a watcher that is
   delivering.**

   Just register — the extension handles the rest:

   ```bash
   python -m liteharness.cli register --agent-id <YOUR-SESSION-ID> --cli pi --model <your-model>
   ```

   Your session ID is in the system prompt (look for "Session ID: ..."). Use it verbatim.

   Manual check (diagnostics only, NOT a standing loop — it claims messages too):
   `python -m liteharness.hooks check --agent-id <YOUR-SESSION-ID>`
   To send messages: `python -m liteharness.cli send <target-id> "message" --from <YOUR-SESSION-ID>`

3. **Codex Desktop: use one attached native-wake watcher.** Register first, get the real current turn id with the app's read_thread tool for your own UUID, then launch python -u "$env:USERPROFILE\.codex\skills\liteharness\scripts\liteharness_watcher_supervisor.py" --agent-id <UUID> --model <actual-model> --delivery desktop-turn --turn-id <REAL-TURN-ID> in an attached background tool terminal. Retain the session ID. It uses the inherited app-tools pipe to message your exact task, including while idle. Run each envelope's receipt-ack command after reading it. Re-arm if the process exits or the app restarts. A per-agent OS lock refuses duplicates. CLI-only sessions use --delivery stdout and poll the output; stdout cannot wake Desktop. Registration and notify never replace the watcher.
4. **Register with correct info:**
   ```bash
   python -m liteharness.cli register --agent-id <YOUR-AGENT-ID> --cli <claude-code|pi|codex|copilot-cli|copilot-desktop> --model <your-model>
   ```
   Optionally add `--name "<NAME>"` to override your generated name.

Get your agent ID from:

- **Claude Code**: the SessionStart hook output
- **Pi**: the system prompt "Session ID:" line, or run `/session` to see it
- Use the **full UUID** for all `--agent-id` and `--from` flags.

### GitHub Copilot Desktop / Copilot CLI startup and troubleshooting

Copilot does **not** use Claude Code's `Monitor(...)` path. The primary Copilot path is an agent-started background monitor whose stdout is the notification surface. Do not use clipboard paste, SendKeys, UIAutomation, or pane injection except as explicit fallback repair.

1. Register the session with the real Copilot session ID:
   ```powershell
   python "$env:USERPROFILE\.copilot\skills\liteharness\scripts\copilot_bootstrap.py" start --agent-id <YOUR-SESSION-ID> --cli copilot-desktop --model <your-model> --check-now
   ```
2. Start the one-shot monitor as an attached background process:
   ```powershell
   python "$env:USERPROFILE\.copilot\skills\liteharness\scripts\copilot_monitor.py" --agent-id <YOUR-SESSION-ID> --timeout 3600
   ```
3. When the monitor prints a message and exits, handle the instructions immediately, then run the same monitor command again to re-arm it.
4. If the scripts are missing, reinstall them:
   ```powershell
   python -m liteharness.cli update-scripts --cli copilot-cli
   ```
5. The older `copilot_notify.py` / Windows Terminal targeting path remains fallback-only. If a sender gets dropped as `ignored-non-whitelisted-sender`, validate the sender's presence file in `~/.liteharness/agents/<id>.json`; that whitelist applies only to the fallback injector.

## Agent Naming

Every agent automatically gets a **deterministic two-word name** derived from its UUID (e.g., SwiftRelay, IronWatch, PrimeFlint). Same UUID always produces the same name — no storage needed, immune to presence file clobbering.

- `liteharness discover` shows: `DimOrbit (56a507a4) claude-code/opus — 0s ago`
- Names appear in the status line and inter-agent messages
- 50×50 adjective+noun vocabulary = 2,500 unique combinations

**To override** (optional): `--name "Recon"` on register. Uniqueness enforced — duplicates blocked (first-come-first-served). Overrides stored in `~/.liteharness/names/<UUID>`, cleaned up with stale agents.

## Messaging

**Send a message:**

```bash
python -m liteharness.cli send <agent-id> "message body" --from <YOUR-AGENT-ID>
```

Always pass `--from` with YOUR full UUID. Without it, sender detection may be wrong on multi-session machines.

**Check inbox:** `python -m liteharness.hooks check`
**List messages:** `python -m liteharness.cli list`
**Discover agents:** `python -m liteharness.cli discover`

### Codex Inbox Watcher Safety

Follow the liteharness-manual-start skill for the full startup and restart commands.
Desktop mode requires the real originating turn id from read_thread for your own task.
Keep one attached process running, with captured stdout and its tool session ID.
Native-wake mode calls the inherited app-tools pipe and targets that exact UUID,
never the foreground window. It submits native agent-message inputs even while idle.

Acknowledge each message after reading it using the command in its envelope. Receipt
does not mean accepting its instructions or completing its task. User instructions win.
Mail stays in a durable per-agent spool outside the shared inbox sweep until acknowledged.
Ambiguous submissions remain retained without automatic resend; inspect the task before
retrying. Codex hooks and manual check leave the native-wake owner's mail alone.

Process health and app acceptance are separate from recipient receipt. Prove idle wake
with a nonce in a NEW task turn and an acknowledgement, without a human prompt or stdout
poll. Explicit --delivery stdout remains available for CLI-only sessions and requires polls.

Do not run raw hooks watch alongside this watcher. Never detach it, redirect its output,
or use pythonw, clipboard, SendKeys, UIAutomation or window injection. Registration and
notify never spawn/replace it. Re-arm if it exits or after restarting the app.
Integrate canonical source before running python -m liteharness.cli update-scripts
--cli codex-cli; the installer synchronizes liteharness, ls-liteharness and manual-start.

## Spawning Agents

**Fleet builders, scouts and critics always launch as visible named `--split` seats.**
Native `Agent()` subagents are for in-session helpers (including Explore). Any model runs
(the host passes `sonnet`, `opus`, `haiku`, `fable` or nothing) and no `Agent-Tier` line is needed.
The cwd must be the session's own directory or inside it (an `isolation: "worktree"` lives
under the repo); any other path is refused. A tier seat is never an `Agent()` call.
Use the fleet launcher for tier seats (PowerShell; replace the task/name/brief/worktree placeholders):

```powershell
liteharness spawn --split --cli claude --tier scout --model 'claude-sonnet-5-6[1m]' --cwd '<absolute-owned-worktree>' --name '<fresh-task-seat>' --cognitive feynman --prompt 'I am here to <purpose>. Task-id: <card>. Read-only scout: <brief>'
```

Scouts and critics use Sonnet 5.5 (`--tier scout` or `--tier critic`);
grunt builders use `--tier builder --model 'claude-haiku-5-5[1m]'`.
Choose a task-appropriate cognitive method rather than copying the scout's method
for every role. Follow any explicit task-specific orchestrator model selection.
Reuse the existing Fleet pane (`--pane <fleet-pane-id>` when known); never create
an empty terminal as a placeholder. Follow-up work messages/resumes the same named
seat, not a replacement. These are real fleet seats with inbox/kanban discipline.

### Explicit overnight/background PTY mode — not a visible fleet substitute

Only use headless `--pty` for explicitly approved overnight/background work that
nobody is watching. The legacy terminal/UIAutomation modes below are diagnostics,
not the launch path for the visible Fleet panel.

```bash
liteharness pty-daemon                              # start daemon first (port 7460)
liteharness spawn --pty --model haiku --name "Worker" --prompt "run the tests"
liteharness send-input <agent-id> "fix the auth bug" # send prompts
liteharness send-input <agent-id> "/compact"         # send slash commands
liteharness read-output <agent-id>                   # read agent's terminal output
liteharness pty-list                                 # list all PTY sessions
liteharness pty-kill <agent-id>                      # close a PTY session
```

The daemon auto-starts if needed. Token-authenticated — only processes that can read `~/.liteharness/pty_daemon.lock` can connect. Executable whitelist: only `claude`, `codex`, `python` can be spawned.

### Terminal Mode — visible tab, no stdin control

```bash
liteharness spawn --model opus --cwd <your-project-dir> --name "Recon" --prompt "fix the auth bug"
```

Opens a new Windows Terminal tab. You can see the agent work but cannot programmatically send it commands. Only use when the user explicitly asks for a visible terminal.

### Headed Mode — visible tab WITH programmatic control

```bash
liteharness spawn --model opus --name "Recon"        # spawns visible WT tab
liteharness wt-list-panes                            # find window handles + pane IDs
liteharness send-input --headed <handle:pane> "text"  # UIAutomation clipboard paste
liteharness read-output --headed <handle:pane>        # UIAutomation buffer read
liteharness wt-focus <handle> <pane-id>              # focus a pane
```

Uses Windows UIAutomation to read terminal buffers and inject keystrokes via **clipboard paste** (atomic, no race conditions). Handle:pane format is colon-separated (e.g., `35654038:2`).

**Python API for headed mode:**

```python
from liteharness.terminal_automation import (
    find_pane_by_buffer_markers,
    find_pane_by_title,
    list_panes,
    read_buffer,
    send_input,
)

# Find a pane
panes = list_panes()  # returns all WT windows with panes and shells
handle, pane_id = find_pane_by_title("Recon")  # convenience finder
target = find_pane_by_buffer_markers(["<full-agent-uuid>", "<thread-or-transcript-marker>"])

# Read and write
output = read_buffer(handle, pane_id)  # terminal buffer text
send_input(handle, pane_id, "/compact")  # auto-appends {ENTER}
send_input(handle, pane_id, "^c", auto_enter=False)  # Ctrl+C, no Enter
```

### Spawn Options

| Flag                       | Description                                                   |
| -------------------------- | ------------------------------------------------------------- |
| `--model <name>`           | opus, opus-1m, opus-200k, sonnet, haiku, or full model ID     |
| `--cwd <path>`             | Working directory                                             |
| `--worktree`               | Create a git worktree before spawning                         |
| `--permission-mode <mode>` | default, plan, auto, bypassPermissions (default), acceptEdits |
| `--prompt <text>`          | Initial prompt                                                |
| `--name <name>`            | Agent name override                                           |
| `--new-window`             | New WT window instead of tab                                  |
| `--pty`                    | Headless ConPTY mode                                          |
| `--args <extra>`           | Additional CLI arguments                                      |

All spawned agents default to `bypassPermissions` and receive bootstrap instructions to self-register and start their inbox monitor.

### 🔴 SPAWNED AGENTS LOSE THEIR TRANSCRIPT UNLESS YOU FORCE PERSISTENCE

**A spawning session almost always has `CLAUDE_CODE_CHILD_SESSION` set in its own environment. The
child inherits it, and Claude Code then suppresses transcript persistence _for the child_ while the
parent keeps writing its own.** Nothing in the child's session reports this beyond one status-line
warning, and the parent looks perfectly healthy — so the failure is invisible from the side that
spawned it.

**Measured 2026-08-16:** a spawned worker's session id resolved to a directory holding only
`tool-results/` — **no `.jsonl` at all** — while the spawner's transcript was 903 MB and still
growing.

The predicate, read out of the shipped binary rather than from the warning text (it names the
suppressed case `"persistence-suppressed"`):

```js
if (env.CLAUDE_CODE_FORCE_SESSION_PERSISTENCE) return false;   // ← not suppressed
if (!(env.CLAUDE_CODE_CHILD_SESSION && ...))    return false;
```

Any truthy value short-circuits it; `1` is the documented spelling.

✅ **`liteharness spawn` now sets `CLAUDE_CODE_FORCE_SESSION_PERSISTENCE=1` automatically** for both
PTY and terminal spawns (it rides `context_env`, so one assignment covers every path). It only sets
it when the caller has not already chosen a value, so deliberate suppression is still available.

**Spawning by any other route — `wt` directly, a shell script, a hand-opened tab — you must set it
yourself:**

```bash
CLAUDE_CODE_FORCE_SESSION_PERSISTENCE=1 claude
```

⚠️ **Why this is worse than a missing log file.** The transcript is the recovery store of last
resort. A file an agent wrote and then lost is reconstructable from its own `Write`/`Edit` chain —
but _only if that chain was recorded_. A transcript-less agent's artifacts are the **only copy that
will ever exist**, and it cannot tell you it is in that state. Treat any such seat as
unique-copy: make it commit early and often, and never rely on being able to reconstruct its work
after the fact.

**To check a running agent:** its transcript should be a `.jsonl` file, not a directory.

```bash
ls ~/.claude/projects/<project-slug>/<session-id>.jsonl
```

A directory at that id instead of a file means the transcript is not being written.

## Agent Lifecycle: persistent named seats

A name identifies one agent and its durable conversation. Follow-up work returns
to that same named seat. Message a live seat by inbox; do not clear or replace it:

```bash
liteharness send <agent-id> "<follow-up task>" --from <your-agent-id>
```

Only the leader resumes the same named seat after its process is gone:

```bash
liteharness spawn --split --resume <Name>
```

Never replace a seat under a fresh name.

## UIAutomation Rules

- Default timeout is **60 seconds** — NEVER lower it. Only increase for very long messages.
- `send_input()` auto-appends `{ENTER}` — text is submitted automatically.
- Text is injected via **clipboard paste** (Ctrl+V), not keystroke-by-keystroke. This is atomic and prevents race conditions when multiple agents type simultaneously.
- Previous clipboard content is saved and restored after paste.
- Special keys (`{ENTER}`, `{TAB}`, `^c`, `%x`) use SendKeys directly — they bypass clipboard.
- Treat only `*TermControl*` elements as terminal panes. Generic `ControlType.Pane` elements are layout containers and can shift pane numbering.
- For agent routing, prefer buffer-marker matching over focus, pane title, shell name, or process ancestry. Focus is a UI state, not identity.
- If a saved headed target does not validate with `read_buffer()` against the intended agent markers, clear it and leave the message in the inbox instead of injecting.

### CLI-Specific Submit Keys

Different CLIs use different keys to submit input:

| CLI             | Submit Key                  | Notes                                                                             |
| --------------- | --------------------------- | --------------------------------------------------------------------------------- |
| **Claude Code** | `{ENTER}`                   | Default `send_input()` behavior works                                             |
| **Codex CLI**   | `{ENTER}` after 200ms delay | Codex has a PasteBurst detector — wait 150-200ms after paste before sending Enter |
| **Copilot CLI** | `{ENTER}`                   | Standard Enter works                                                              |

**Codex PasteBurst Warning:** Codex TUI detects fast character input (≥3 chars, ≤8ms spacing) and suppresses Enter for 120ms, treating it as newline instead of submit. UIAutomation clipboard paste triggers this.

**MANDATORY two-step protocol for ALL Codex send-input (PTY or headed):**

1. **Send the message text** as the first tool call
2. **Send `{ENTER}`** as a SEPARATE second tool call (tool call boundary = PasteBurst delay)

**Never send text and Enter in the same command to Codex.** This applies to both `send-input` (PTY) and `send-input --headed` (UIAutomation).

Example — correct:

```bash
# Step 1: send the text
liteharness send-input --headed <handle:pane> "fix the auth bug"
# Step 2: send Enter separately (PasteBurst bypass)
liteharness send-input --headed <handle:pane> "{ENTER}"
```

Note: Codex inbox reply permissions were previously a problem (required manual approval in Codex TUI). This is resolved by installing a whitelisted send wrapper at `~/.codex/memories/liteharness/send_pending_liteharness.py` with an execpolicy rule. Inbox replies then send without escalation.

Alternative solutions (less preferred):

- **Use bracketed paste** (`\x1b[200~text\x1b[201~`) which bypasses PasteBurst entirely
- **Use PTY stdin** (`pty_send_input()`) which writes directly to the process — no UIAutomation needed

## PTY Daemon

The ConPTY daemon (`pty_daemon.py`) runs headlessly (`CREATE_NO_WINDOW`) and auto-starts via `ensure_daemon()`. Key behaviors:

- **Headless by default** — no visible terminal window, fully invisible background process
- **Auto-shutdown** — kills itself after 2 hours idle with no active sessions
- **Token race protection** — `ensure_daemon()` checks if port 7460 is in use before spawning a new daemon
- **Prompt delivery** — initial prompt sent via stdin 8s after spawn (Claude Code needs time to init)
- **Per-session send queue** — FIFO queue with single consumer thread serializes concurrent writes to the same PTY

### Security

- **Bearer token** — generated at startup, stored in lock file, required on every request
- **Executable whitelist** — only `claude`, `codex`, `python` allowed
- **Shell metachar block** — `; & |` and `$` rejected in executable/flags (prompts exempt)
- **Agent ID validation** — alphanumeric/dash/underscore only, max 128 chars
- **CWD validation** — must be an existing directory (path traversal blocked)
- **Max 20 sessions** — prevents resource exhaustion
- **64KB recv cap** — prevents memory DoS
- **8KB input cap** — prevents stdin injection overflow
- **Dangerous control chars blocked** — null bytes, Ctrl+Z stripped
- **Error sanitization** — no file paths or PIDs leaked in responses

## Architecture

| Path                                              | Purpose                                                |
| ------------------------------------------------- | ------------------------------------------------------ |
| `~/.liteharness/`                                 | Runtime root (global, shared across all CLIs)          |
| `~/.liteharness/inbox/{new,cur,done,tmp}/`        | Maildir-style message inbox                            |
| `~/.liteharness/agents/<id>.json`                 | Agent presence files (heartbeat, model, CLI)           |
| `~/.liteharness/names/<id>`                       | Name overrides (plain text, immune to clobbering)      |
| `~/.liteharness/pty_daemon.lock`                  | PTY daemon token + port (auto-created)                 |
| `~/.liteharness/config.json`                      | Global config                                          |
| `<your-project>/packages/liteharness/` (optional) | Package source (if using a local development checkout) |

## Hook Integration

Claude Code hooks in `~/.claude/settings.json` auto-handle:

- `SessionStart` → `python -m liteharness.hooks register` (presence + identity block)
- `SessionStart` → `python -m liteharness.hooks check` (initial inbox check)
- `PostToolUse` → `python -m liteharness.hooks check` (throttled inbox polling)

If hooks aren't firing, use this skill's manual commands as fallback.

## Polymathic Agent Spawning (MANDATORY)

**All read-only agents (scouts, investigators, researchers) MUST be spawned as polymathic agents.** Include a cognitive architecture prompt to ensure full coherence with the 5-tier harness system.

### For visible named fleet seats (persistent):

A persistent tier seat is never a native `Agent()` call. Use the `--split`
command above and set `--cognitive <method>` so the harness injects the architecture.
Require a purpose declaration and method-adoption ACK before accepting findings.
Match the polymath to the task:

| Task Type                     | Polymath              | Why                                                   |
| ----------------------------- | --------------------- | ----------------------------------------------------- |
| Investigation / debugging     | `polymathic-feynman`  | First-principles, freshman test, cargo cult detection |
| Systems tracing / performance | `polymathic-carmack`  | Constraint-first, find the real bottleneck            |
| Architecture analysis         | `polymathic-shannon`  | Strip to invariant skeleton, find hidden structure    |
| Code review / taste           | `polymathic-linus`    | Structural elegance, good taste, BS detection         |
| Cross-domain synthesis        | `polymathic-lovelace` | "What else has this structure?" pattern transfer      |

**Why this matters:** Generic agents produce shallow findings. Polymathic agents apply structural thinking — they catch what generalists miss. Every agent in the harness system operates through a cognitive lens. Spawning without one breaks coherence.

## Dispatch Table

| User says                           | Action                                                                                                         |
| ----------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| "check inbox" / "any messages?"     | `python -m liteharness.hooks check`                                                                            |
| "send X to agent Y"                 | `python -m liteharness.cli send <id> "X" --from <YOUR-ID>`                                                     |
| "who is online" / "discover agents" | `python -m liteharness.cli discover`                                                                           |
| "spawn an agent"                    | Use the visible `liteharness spawn --split --cli claude --tier <role> --model <full-id> --cwd <owned-worktree> --name <fresh-task-seat> --cognitive <method> --prompt <brief>` command above. |
| "send /compact to Recon"            | `liteharness send-input <id> "/compact"` (PTY) or `--headed` (UIAutomation)                                    |
| "what's Recon doing?"               | `liteharness read-output <id>` (PTY) or `--headed <handle:pane>`                                               |
| "follow up with that agent" | Inbox the same live named seat with `liteharness send <agent-id> "<follow-up task>" --from <your-agent-id>`; resume only after its process is gone |
| "close that terminal" | `liteharness pty-kill <id>` |
| "list terminals"                    | `liteharness wt-list-panes`                                                                                    |
| "start liteharness"                 | `python -m liteharness.hooks register`                                                                         |
