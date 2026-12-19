"""
LiteHarness CLI — liteharness init|status|send|list|discover
"""

import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path

from . import inbox, config
from . import roles as _roles


def is_inside_litesuite() -> bool:
    """Detect whether LiteHarness is running inside LiteSuite (Electron).

    Returns True when LITESUITE_BRIDGE_TOKEN is set — this env var is
    injected by the Electron main process when spawning PTY sessions
    or canvas terminal panes.
    """
    return bool(os.environ.get("LITESUITE_BRIDGE_TOKEN"))


def _get_agent_spawn_mode(agent_id: str) -> str | None:
    """Look up an agent's spawn_mode from its presence file. Returns None if not found."""
    agents_dir = config.get_root() / "agents"
    path = agents_dir / f"{agent_id}.json"
    if not path.exists():
        return None
    try:
        presence = json.loads(path.read_text(encoding="utf-8"))
        return presence.get("spawn_mode")
    except (json.JSONDecodeError, OSError):
        return None




# T919 (the user 2026-09-25): the words every agent reads when its pane is full.
# ONE constant, so the test asserts exactly what is printed.
GRID_FULL_MESSAGE = (
    "SPAWN REFUSED: grid_full — pane {paneId} already shows {count}/{max} terminals, "
    "the most a human can watch. Do not retry. Ask your leader for a leaf to be freed "
    "in this pane or for a new panel, then spawn into it. Report this spawn "
    "error up the chain now: to your leader by inbox, and your leader reports it to the orchestrator."
)


def _split_refusal(split_res: dict, pane: str | None) -> str:
    """Final placement failure; never suggest retrying uncertain creation."""
    if split_res.get("error") == "grid_full":
        return GRID_FULL_MESSAGE.format(
            paneId=split_res.get("paneId") or pane or "self",
            count=split_res.get("count", "?"),
            max=split_res.get("max", "?"),
        )
    return (
        f"Error: split spawn failed — {split_res.get('error', 'no result')}. "
        "Creation was not retried after this failure; check GET /pty/orphans before retrying."
    )


def _split_request_body(pane: str | None, agent_id: str, direction: str | None) -> dict:
    """The /canvas/split body for `spawn --split`.

    With no --direction, "direction" is left OUT, not sent as a default: LiteSuite
    reads a split that names no placement as a new terminal and puts it in the
    pane's next standard-grid slot (T906). Sending "vertical" here is what made
    every spawned agent a new column, forever.
    """
    body = {"paneId": pane or "self", "agentId": agent_id}
    if direction:
        body["direction"] = direction
    return body


def _pane_aliases(panes: list, hidden: list = ()) -> dict[str, str]:
    """Every id/syncId/mirrorId a pane is known by -> its ACTIVE pane id.

    Zen mode shows `zen-term-N` (mirrorId `canvas-pane-N`) while presence, callers and the
    grid_full 409 say `canvas-pane-N` or `sync-canvas-pane-N`. Hidden panes only help resolve
    an alias to its active mirror; a group with no single active pane maps nothing.
    """
    groups: list[tuple[set, set]] = []
    for row, active in [*((p, True) for p in panes), *((h, False) for h in hidden)]:
        if not isinstance(row, dict):
            continue
        names = {v for k in ("id", "syncId", "mirrorId") if isinstance(v := row.get(k), str) and v}
        actives = {row["id"]} if active and isinstance(row.get("id"), str) else set()
        for group in [g for g in groups if g[0] & names]:
            groups.remove(group)
            names |= group[0]
            actives |= group[1]
        groups.append((names, actives))
    return {name: next(iter(actives)) for names, actives in groups if len(actives) == 1 for name in names}


def _place_split(pane: str | None, agent_id: str, direction: str | None,
                 *, cwd: str, launch: dict | None = None, exclude_panes=()) -> dict:
    """Place one --split launch, not one per backend.

    `exclude_panes` (plus the comma-separated LITEHARNESS_EXCLUDE_PANES, which a restore
    sets on its spawn subprocesses) names panes that never receive this split, not even
    when explicitly requested. Default empty: spawns that name none are unchanged.

    Pane ids resolve through id/syncId/mirrorId aliases to the ACTIVE pane. One placement rule
    changes for ordinary spawns: a caller whose registry role is orchestrator never falls into its
    own pane as a default (it lands in an explicit pane, a fleet pane, another pane, or a new one);
    an explicit request for its own pane is still honoured.

    Context is a snapshot, so only the bridge's pre-creation refusals permit
    another attempt. An unknown/malformed creation result must never duplicate
    a seat. Hidden panes are deliberately excluded from this hierarchy.
    """
    from urllib.parse import urlencode

    context_path = "/context?" + urlencode({"agentId": agent_id})
    agents = {}
    for path in sorted((config.get_root() / "agents").glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(record, dict):
                agents[path.stem] = record
        except (OSError, ValueError):
            continue  # Presence is a preference, never proof of a live pane.

    hidden: list[dict] = []

    def context_panes():
        try:
            context = _bridge_request("GET", context_path)
        except Exception:
            return None
        if (not isinstance(context, dict) or context.get("error") or context.get("ok") is False or
                not isinstance(context.get("activePanes"), list)):
            return None
        for p in context["activePanes"]:
            if not isinstance(p, dict) or not isinstance(p.get("id"), str) or not p["id"]:
                return None
            leaves = p.get("leaves", [])
            if not isinstance(leaves, list) or any(
                    not isinstance(leaf, dict) or not isinstance(leaf.get("sessionIds", []), list)
                    for leaf in leaves):
                return None
        hidden[:] = [h for h in context.get("hiddenPanes") or [] if isinstance(h, dict)]
        return context["activePanes"]

    def session_pane(panes, session):
        if session:
            for p in panes:
                if any(session in leaf.get("sessionIds", []) for leaf in p.get("leaves", [])):
                    return p["id"]
        return None

    def agent_pane(panes, ident):
        record = agents.get(ident, {})
        spatial = record.get("spatial")
        if not isinstance(spatial, dict):
            spatial = {}
        # A drag/merge leaves presence and inherited env stale. The current
        # terminal view is stronger evidence than either cached pane id.
        live = session_pane(panes, record.get("canvas_session_id"))
        if not live and ident == agent_id:
            live = session_pane(panes, os.environ.get("LITESUITE_CANVAS_SESSION"))
        return (live or spatial.get("pane_id") or record.get("pane_id") or
                (os.environ.get("LITESUITE_PANE_ID") if ident == agent_id else None))

    excluded = {p for p in (*exclude_panes, *os.environ.get("LITEHARNESS_EXCLUDE_PANES", "").split(",")) if p}

    def alias_map(panes):
        return _pane_aliases(panes, hidden)

    def candidates(panes):
        alias = alias_map(panes)

        def resolve(ident):
            return alias.get(ident, ident) if isinstance(ident, str) else ident
        own = resolve(agent_pane(panes, agent_id))
        # An orchestrator's own pane is its console: it never falls into it as a default
        # (T0558: 27 restored seats landed in Sentinel's pane). An explicit request still wins.
        keep_clear = own if _roles.row_role(agents.get(agent_id, {}), "") == "orchestrator" else None
        explicit = pane
        if pane == "self":
            explicit = own
        elif pane and pane.startswith("self:"):
            explicit = agent_pane(panes, pane[5:])
        explicit = resolve(explicit)
        parent = agents.get(agent_id, {}).get("spawned_by") or os.environ.get("LITEHARNESS_SPAWNED_BY")
        fleet = [agent_pane(panes, parent)] if parent else []
        if parent:
            fleet.extend(agent_pane(panes, ident) for ident, record in agents.items()
                         if ident != agent_id and record.get("spawned_by") == parent)
        fleet = [resolve(ident) for ident in fleet]
        barred = {resolve(ident) for ident in excluded}
        by_id = {p["id"]: p for p in panes}
        ordered = []
        for ident in [explicit, own, *fleet, *by_id]:
            p = by_id.get(ident) if isinstance(ident, str) else None
            if not p or ident in ordered or ident in barred or (ident == keep_clear and ident != explicit):
                continue
            count = p.get("leafCount", 0)
            if isinstance(count, int) and 0 < count < 8:
                ordered.append(ident)
        if pane and explicit not in ordered:
            print(f"Split placement: requested pane {pane} is full, missing or has no terminals; "
                  "falling back to the placement hierarchy.")
        return ordered

    tried = set()
    # Refresh once before opening a new panel: a merge may have changed the
    # destination after discovery. Never attempt the same refused pane twice.
    for _ in range(2):
        panes = context_panes()
        if panes is None:
            return {"ok": False, "error": "cannot read active panes; nothing was created"}
        for target in candidates(panes):
            if target in tried:
                continue
            tried.add(target)
            body = {**_split_request_body(target, agent_id, direction), "cwd": cwd}
            if launch is not None:
                body["launch"] = launch
            result = _bridge_request("POST", "/canvas/split", body)
            if not isinstance(result, dict):
                return {"ok": False, "error": "malformed creation response; check GET /pty/orphans"}
            if (result.get("error") in ("grid_full", "no_terminals", "orchestrator_pane_protected") and result.get("ok") is not True
                    and not any(result.get(key) for key in ("newSessionId", "newLeafId", "session_id"))):
                print(f"Split placement: pane {target} refused {result['error']}; "
                      "falling back to the placement hierarchy.")
                continue
            if not result.get("error") and result.get("ok") is not False:
                session = result.get("newSessionId")
                if not isinstance(session, str) or not session:
                    return {"ok": False, "error": "split returned no session id; check GET /pty/orphans"}
            return {**result, "paneId": target}

    # /pty/create already owns the new-terminal route and takes the same native
    # launch fields. Claude/Codex start a plain shell, then type only into its
    # returned session; LiteTUI boots the resolved executable directly.
    body = {"cwd": cwd, "focus": False}
    if launch is not None:
        body.update({k: launch[k] for k in ("shell", "args", "env", "harnessAgentId") if k in launch})
    print("Split placement: no existing terminal pane has room; opening a new terminal pane.")
    result = _bridge_request("POST", "/pty/create", body)
    if not isinstance(result, dict):
        return {"ok": False, "error": "malformed creation response; check GET /pty/orphans"}
    session = result.get("session_id")
    if result.get("error") or result.get("ok") is False:
        return result
    if not isinstance(session, str) or not session:
        return {"ok": False, "error": "new terminal returned no session id; check GET /pty/orphans"}
    # Creation returns before the renderer mounts its pane. Allow ten seconds
    # for mounting; discover this exact session before typing into its shell.
    for _ in range(100):
        panes = context_panes()
        if panes is None:
            break
        target = session_pane(panes, session)
        if target:
            return {**result, "newSessionId": session, "paneId": target, "newPane": True}
        if launch is not None and (refusal := _launch_refusal(launch.get("harnessAgentId"))):
            return {"ok": False, "exited": True, "error": refusal, "session_id": session}
        time.sleep(0.1)
    if launch is not None and _native_session_gone(session):
        return {"ok": False, "exited": True, "error": _exited_without_reason(session), "session_id": session}
    running = "the seat may be running; " if launch is not None else ""
    return {"ok": False, "error": f"pane for created session {session} is not visible; "
            f"{running}check GET /pty/orphans. Creation was not retried", "session_id": session}


def _bridge_token_file() -> str:
    try:
        return (Path.home() / ".litesuite" / "bridge-token").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _bridge_request(method: str, path: str, body: dict | None = None,
                    *, lifecycle_origin: str | None = None, timeout: float = 15) -> dict:
    """Send an authenticated request to the LiteSuite Agent Bridge HTTP server."""
    import urllib.request
    import urllib.error

    url = os.environ.get("LITESUITE_BRIDGE_URL", "http://127.0.0.1:7423")

    def send(token: str) -> tuple[int | None, dict]:
        req = urllib.request.Request(
            f"{url}{path}",
            data=json.dumps(body).encode("utf-8") if body else None,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                **({"X-Seat-Kill-Source": lifecycle_origin,
                    "X-Seat-Actor-Id": config.get_agent_id()}
                   if lifecycle_origin else {}),
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return None, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                err_body = json.loads(e.read().decode("utf-8"))
                # Keep the whole body: a refusal carries its reason in fields
                # (T919 grid_full: max, count, paneId), not only in "error".
                return e.code, {**err_body, "ok": False, "error": err_body.get("error", str(e))}
            except Exception:
                return e.code, {"ok": False, "error": str(e)}
        except Exception as e:
            return None, {"ok": False, "error": str(e)}

    # Hand-opened sessions have no bridge env — same disk fallback the hook
    # bridge uses, so canvas ops work from any terminal.
    env_token = os.environ.get("LITESUITE_BRIDGE_TOKEN", "")
    status, result = send(env_token or _bridge_token_file())
    if status == 401 and env_token:
        # T916-D: a relaunched LiteSuite mints a new token and writes it to
        # disk, but a seat's env still holds the old one. A 401 did nothing
        # on the bridge, so retrying ONCE with the file's token is safe.
        file_token = _bridge_token_file()
        if file_token and file_token != env_token:
            status, result = send(file_token)
    return result


def _rename_canvas_seat(session_id: str, name: str) -> str | None:
    """Reassert the accepted seat name on its actual canvas session.

    A rename failure is cosmetic, but returning its reason lets a subsequent
    registration/heartbeat retry without launching another terminal.
    """
    result = _bridge_request("POST", "/canvas/rename-terminal", {
        "sessionId": session_id, "title": name,
    })
    if result.get("ok"):
        return None
    return str(result.get("error") or "canvas rename failed")


def _rename_canvas_seat_retrying(session_id: str, name: str, *, attempts: int = 4,
                                 delay: float = 2.0) -> str | None:
    """`_rename_canvas_seat`, tried again when the bridge is busy or the renderer is reloading.

    A Claude seat re-asserts its tab at every registration (the SessionStart hook and
    `register` both carry its canvas session). A LiteTUI seat cannot: it registers without a
    canvas session id, so the spawner's own rename is the only one it will ever get, and one
    failed attempt left the tab on the cwd folder name (T0077). Returns the last reason, or None
    once a rename landed; never raises.
    """
    error: str | None = None
    for attempt in range(attempts):
        try:
            error = _rename_canvas_seat(session_id, name)
        except Exception as exc:  # noqa: BLE001 -- a transport failure is the same cosmetic miss
            error = f"{type(exc).__name__}: {exc}"
        if error is None:
            return None
        if attempt + 1 < attempts:
            time.sleep(delay)
    return error


# Hook config filenames bundled in liteharness/hooks_configs/
_HOOK_CONFIGS = {
    "claude-code": {
        "source": "claude_hooks.json",
        "target_fn": "_install_claude_hooks",
    },
    "codex-cli": {
        "source": "codex_hooks.json",
        "target_fn": "_install_codex_hooks",
    },
    "copilot-cli": {
        "source": "copilot_hooks.json",
        "target_fn": "_install_copilot_hooks",
    },
    "opencode": {
        "source": "opencode_plugin.ts",
        "target_fn": "_install_opencode_hooks",
    },
    "kilocode": {
        "source": "opencode_plugin.ts",
        "target_fn": "_install_kilocode_hooks",
    },
}


def _get_hook_config_path(filename: str) -> Path:
    """Get the path to a bundled hook config file."""
    return Path(__file__).parent / "hooks_configs" / filename


def _merge_claude_hooks(settings_path: Path, hook_config: dict) -> bool:
    """Merge LiteHarness hooks into Claude Code settings.json without clobbering.

    Claude Code format: each event is an array of matcher objects, each with a
    "hooks" array of {type, command, timeout} entries:
      "SessionStart": [{"hooks": [{"type": "command", "command": "...", "timeout": 5000}]}]
    """
    try:
        if settings_path.exists():
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
        else:
            settings = {}

        existing_hooks = settings.get("hooks", {})
        new_hooks = hook_config.get("hooks", {})
        marker = "liteharness.hooks"

        # ── Heal a settings.json poisoned by an earlier release ────────────────────────
        #
        # This function only ever APPENDED, so a hook installed by a bad release stayed
        # forever and no upgrade could remove it. 0.2.7 registered `checkpoint-save` and
        # `checkpoint-restore`, which nothing implements; every box that ran its `init` then
        # failed two hooks on EVERY COMPACT, permanently, and installing 0.2.8 fixed the
        # shipped config while leaving the user's file broken. Measured on a virgin sandbox
        # 2026-08-10: after upgrading, settings.json:76 and :97 still carried both.
        #
        # Prune is narrow on purpose. It removes only entries whose command invokes
        # `liteharness.hooks <action>` with an action this package does not implement — the
        # same predicate the dispatcher uses to reject it at runtime, so anything removed
        # here is provably incapable of doing anything but fail. Hooks belonging to other
        # tools, and our own valid hooks, are untouched.
        import re as _re

        from . import hooks as _hooks  # local import: hooks imports config, cli imports both

        pruned: list[str] = []
        for event in list(existing_hooks.keys()):
            kept_matchers = []
            for matcher_obj in existing_hooks[event] or []:
                inner = []
                for h in matcher_obj.get("hooks", []):
                    cmd = h.get("command", "") or ""
                    found = _re.search(r"liteharness\.hooks\s+([a-z0-9\-]+)", cmd)
                    if found and found.group(1) not in _hooks.KNOWN_ACTIONS:
                        pruned.append(f"{event}:{found.group(1)}")
                        continue
                    inner.append(h)
                if inner:
                    matcher_obj["hooks"] = inner
                    kept_matchers.append(matcher_obj)
            if kept_matchers:
                existing_hooks[event] = kept_matchers
            else:
                del existing_hooks[event]
        if pruned:
            print(f"    Removed {len(pruned)} hook(s) for actions this version does not "
                  f"implement: {', '.join(pruned)}")

        # ── Heal a hook a past release wired to the WRONG EVENT (T350) ────────────────
        #
        # `deregister` was shipped on Stop as well as SessionEnd. In Claude Code the Stop
        # hook fires at the end of every ASSISTANT TURN, not at session end, so every seat
        # unlinked its own presence file once per turn and stayed unregistered until the
        # next hook re-created it. Measured 2026-09-04: eight gaps in ten minutes across
        # three seats, 1.1-4.1 s each, and `_known_agent_ids()` REFUSES a live id for the
        # whole window -- which is the "no agent <id> is registered" that five real sends
        # hit that day. Sending a message ends a turn, so a seat was deregistered by its
        # own outgoing traffic.
        #
        # Fixing the shipped file alone does not heal an installed box: the append loop
        # below collects existing commands PER EVENT, so it re-adds the Stop entry beside
        # a hand-corrected SessionEnd one. Measured by SilverBolt on a copy (5544e6f3):
        # BEFORE SessionEnd -> AFTER SessionEnd,Stop.
        #
        # 🔴 THE HEAL IS LIMITED TO ONE COMMAND ON PURPOSE, AND THE FIRST DRAFT WAS NOT.
        # The obvious rule -- "the shipped config is authoritative about which events our
        # commands belong to" -- is too strong, and running it against this box's real
        # settings.json proved it in one shot: it silently removed THREE deliberate,
        # load-bearing hooks that the shipped config simply does not list --
        # `register` on PreCompact and PostCompact (the PostCompact one is what puts a
        # seat back in the registry after a compaction) and `check` on UserPromptSubmit.
        #     AN INSTALLER CANNOT TELL A DEFECT FROM A DELIBERATE ADDITION, SO IT MUST
        #     ONLY UNDO THE DEFECT IT KNOWS ABOUT.
        # A blanket rule is doubly wrong here: `liteharness.hooks check` is itself shipped
        # on BOTH PostToolUse and SessionStart, so "one command, one event" would drop one
        # of ours as well. Only `deregister` is healed, only off events the shipped config
        # does not wire it to, and every other command -- ours or another tool's -- is left
        # exactly where the user has it.
        healed_commands = ("liteharness.hooks deregister",)
        shipped_events: dict[str, set[str]] = {}
        for event, matchers in new_hooks.items():
            for matcher_obj in matchers:
                for h in matcher_obj.get("hooks", []):
                    cmd = h.get("command", "") or ""
                    if any(c in cmd for c in healed_commands):
                        shipped_events.setdefault(cmd, set()).add(event)

        relocated: list[str] = []
        for event in list(existing_hooks.keys()):
            kept_matchers = []
            removed_here = False
            for matcher_obj in existing_hooks[event] or []:
                inner = []
                for h in matcher_obj.get("hooks", []):
                    cmd = h.get("command", "") or ""
                    belongs = shipped_events.get(cmd)
                    if belongs is not None and event not in belongs:
                        relocated.append(f"{event}:{cmd.rsplit(' ', 1)[-1]}")
                        removed_here = True
                        continue
                    inner.append(h)
                if inner:
                    matcher_obj["hooks"] = inner
                    kept_matchers.append(matcher_obj)
            # Touch NOTHING unless this pass actually took something out. The append
            # loop below leaves an empty list behind for any shipped event whose hooks
            # are all non-`liteharness.hooks` commands, and a tidy-up here would make
            # the first install and the second produce different files — an
            # idempotence break introduced by a fix that was supposed to be inert on a
            # healthy box. Caught by `test_installing_twice_is_a_no_op`.
            if not removed_here:
                continue
            if kept_matchers:
                existing_hooks[event] = kept_matchers
            else:
                del existing_hooks[event]
        if relocated:
            print(f"    Moved {len(relocated)} hook(s) off an event this version does not "
                  f"wire them to: {', '.join(relocated)}")

        for event, new_matchers in new_hooks.items():
            # ⚠️ CREATED ONLY WHEN SOMETHING IS ACTUALLY APPENDED. This used to write
            # `existing_hooks[event] = []` up front, so any shipped event whose hooks are
            # all non-`liteharness.hooks` commands (Stop, Notification and SubagentStop
            # ship only `liteharness.tts.smart_tts`, which the marker below does not
            # match) left an empty list in the user's settings — and the prune block
            # above then DELETED that key on the next install. Two installs of the same
            # version produced two different files. Surfaced by
            # `test_installing_twice_is_a_no_op`, which was written for the T350 heal
            # and failed on this instead.
            if event not in existing_hooks:
                existing_hooks[event] = []
                if not any(marker in (h.get("command", "") or "")
                           for m in new_matchers for h in m.get("hooks", []) or []):
                    del existing_hooks[event]
                    continue

            # Collect all existing commands across all matchers to avoid duplicates
            existing_cmds: set[str] = set()
            for matcher_obj in existing_hooks[event]:
                for h in matcher_obj.get("hooks", []):
                    existing_cmds.add(h.get("command", ""))

            # Add new matcher objects that contain liteharness hooks
            for new_matcher in new_matchers:
                for h in new_matcher.get("hooks", []):
                    cmd = h.get("command", "")
                    if marker in cmd and cmd not in existing_cmds:
                        existing_hooks[event].append(new_matcher)
                        existing_cmds.add(cmd)
                        break  # Don't add same matcher twice

        settings["hooks"] = existing_hooks
        # ⚠️ WITH THE TRAILING NEWLINE. `~/.claude/settings.json` is tracked in a git
        # repo on this box, and json.dumps does not end with one — so an install that
        # changed NOTHING still reported a one-line diff and dirtied the file. Measured
        # 2026-09-04 while proving T350's fix on the real file: the only diff was
        # "\ No newline at end of file". An installer that cannot be run without
        # producing a diff makes its own no-op indistinguishable from a change.
        # A first-time user may have no .claude directory yet. Create it before
        # writing hooks, rather than relying on the later status-line installer.
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        return True
    except Exception as e:
        print(f"    Warning: Could not update {settings_path}: {e}")
        return False


_DEFAULT_STATUSLINE = {
    "type": "command",
    "command": "python -m liteharness.statusline",
    "refreshInterval": 5,
}


def _merge_claude_statusline(settings_path: Path) -> str:
    """Install the status line into Claude Code settings.json.

    Returns "installed" | "kept" | "failed".

    🔴 NEVER clobbers an existing statusLine. Someone who has written their own has
    invested in it, and silently replacing it during an unrelated hook install is the
    kind of thing that makes people distrust an installer permanently. Absent is the
    only state we write into.

    This exists because putting "statusLine" in the plugin's own settings.json does
    NOTHING: nothing reads that file. Measured 2026-08-10 — the plugin has shipped
    "subagentStatusLine": true for months and it is absent from every user
    settings.json, because the plugin manifest does not reference settings.json and no
    code merges it. The visible consequence was that no installed LiteSuite has ever
    shown a status line at all.
    """
    try:
        settings = (
            json.loads(settings_path.read_text(encoding="utf-8"))
            if settings_path.exists()
            else {}
        )
        existing = settings.get("statusLine")
        # PRESENT means occupied. Full stop.
        #
        # This was `isinstance(existing, dict) and existing.get("command")`, which treated
        # anything that was not a dict-with-a-truthy-command as ABSENT and overwrote it while
        # reporting "installed". An agent on a virgin box planted values and destroyed two of
        # them (2026-08-10, liteharness 0.2.7):
        #     statusLine: "my-legacy-string-statusline.sh"      -> CLOBBERED
        #     statusLine: {"type":"command","MY_CONFIG":"..."}  -> CLOBBERED
        # The file is rewritten in place with no backup, so the user's value is unrecoverable.
        #
        # My own contract two paragraphs up says "Absent is the only state we write into".
        # Present-and-a-string is not absent. Present-without-a-command is not absent. A guard
        # whose predicate is narrower than the promise it makes is worse than no guard, because
        # it is trusted.
        if existing is not None:
            return "kept"
        settings["statusLine"] = dict(_DEFAULT_STATUSLINE)
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        # Same trailing newline as the hook merge above: the two writers share one file
        # and only one of them ending with a newline would trade a permanent diff for an
        # intermittent one, which is worse to diagnose.
        settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        return "installed"
    except Exception as e:
        print(f"    Warning: could not install status line: {e}")
        return "failed"


def _install_claude_hooks() -> bool:
    """Install hooks into Claude Code settings.json."""
    settings_path = Path.home() / ".claude" / "settings.json"
    config_src = _get_hook_config_path("claude_hooks.json")
    if not config_src.exists():
        return False
    hook_config = json.loads(config_src.read_text(encoding="utf-8"))
    ok = _merge_claude_hooks(settings_path, hook_config)
    # Order matters: hooks first, so a status-line failure can never cost the user
    # their hooks. The status line is cosmetic; the hooks are the product.
    status = _merge_claude_statusline(settings_path)
    if status == "installed":
        print("    Status line installed")
    elif status == "kept":
        print("    Status line: kept your existing one")
    return ok


def _install_codex_hooks() -> bool:
    """Install hooks.json for Codex CLI."""
    codex_dir = Path.home() / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    target = codex_dir / "hooks.json"

    config_src = _get_hook_config_path("codex_hooks.json")
    if not config_src.exists():
        return False

    if target.exists():
        # Merge rather than overwrite
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
            new_config = json.loads(config_src.read_text(encoding="utf-8"))
            markers = ("python -m liteharness.hooks", "python -m liteharness.codex_hooks")

            existing_hooks = existing.get("hooks", {})
            new_hooks = new_config.get("hooks", {})

            for event, matchers in new_hooks.items():
                if event not in existing_hooks:
                    existing_hooks[event] = matchers
                else:
                    preserved_matchers = []
                    for matcher in existing_hooks[event]:
                        remaining_hooks = [
                            hook
                            for hook in matcher.get("hooks", [])
                            if not any(marker in hook.get("command", "") for marker in markers)
                        ]
                        if remaining_hooks:
                            updated_matcher = dict(matcher)
                            updated_matcher["hooks"] = remaining_hooks
                            preserved_matchers.append(updated_matcher)
                    existing_hooks[event] = preserved_matchers + matchers

            existing["hooks"] = existing_hooks
            target.write_text(json.dumps(existing, indent=2), encoding="utf-8")
            return True
        except Exception:
            pass

    shutil.copy2(config_src, target)
    return True


def _install_copilot_hooks() -> bool:
    """Install hooks for GitHub Copilot CLI.

    Copilot CLI reads hooks from .github/hooks/ in CWD (project-level only).
    We install to CWD if it's a git repo, and also to ~/.github/hooks/ as a
    reference copy the user can symlink or copy into other projects.
    """
    config_src = _get_hook_config_path("copilot_hooks.json")
    if not config_src.exists():
        return False

    installed = False

    # Install to CWD project if it's a git repo
    cwd = Path.cwd()
    if (cwd / ".git").exists():
        project_hooks = cwd / ".github" / "hooks"
        project_hooks.mkdir(parents=True, exist_ok=True)
        target = project_hooks / "liteharness.json"
        if not target.exists():
            shutil.copy2(config_src, target)
            installed = True

    # Also keep a global reference copy
    global_hooks = Path.home() / ".github" / "hooks"
    global_hooks.mkdir(parents=True, exist_ok=True)
    global_target = global_hooks / "liteharness.json"
    shutil.copy2(config_src, global_target)
    installed = True

    return installed


def _install_opencode_hooks() -> bool:
    """Install plugin for OpenCode."""
    plugin_dir = Path.home() / ".config" / "opencode" / "plugins"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    target = plugin_dir / "liteharness.ts"

    config_src = _get_hook_config_path("opencode_plugin.ts")
    if not config_src.exists():
        return False

    shutil.copy2(config_src, target)
    return True


def _install_kilocode_hooks() -> bool:
    """Install plugin for KiloCode."""
    # KiloCode uses the same OpenCode plugin format
    plugin_dir = Path.home() / ".kilocode" / "plugins"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    target = plugin_dir / "liteharness.ts"

    config_src = _get_hook_config_path("opencode_plugin.ts")
    if not config_src.exists():
        return False

    shutil.copy2(config_src, target)
    return True


def _install_litecode_hooks() -> bool:
    """Install hooks for LiteCode v1 (Rust CLI).

    LiteCode v1 reads hooks from plugin directories:
      ~/.litecode/plugins/<name>/hooks/hooks.json  (global)
      .litecode/plugins/<name>/hooks/hooks.json    (project)
    It also honors Claude-compatible paths:
      ~/.claude/plugins/<name>/hooks/hooks.json
    A plugin.json manifest must exist alongside the hooks dir.
    """
    config_src = _get_hook_config_path("codex_hooks.json")  # Same format as Codex
    if not config_src.exists():
        return False

    plugin_dir = Path.home() / ".litecode" / "plugins" / "liteharness"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    hooks_dir = plugin_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)

    # Write plugin.json manifest
    manifest = {
        "name": "liteharness",
        "version": "0.1.0",
        "description": "Cross-CLI inter-agent messaging via LiteHarness"
    }
    manifest_path = plugin_dir / "plugin.json"
    if not manifest_path.exists():
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # Write hooks.json
    target = hooks_dir / "hooks.json"
    shutil.copy2(config_src, target)
    return True


def _get_cli_scripts_dir(cli_name: str) -> Path:
    """Get the path to bundled CLI-specific watcher scripts."""
    mapping = {"codex-cli": "codex", "copilot-cli": "copilot"}
    subdir = mapping.get(cli_name)
    if not subdir:
        return Path()
    return Path(__file__).parent / "cli_scripts" / subdir


def _install_cli_scripts(cli_name: str) -> bool:
    """Copy watcher/supervisor scripts to the CLI's canonical dotfolder."""
    src_dir = _get_cli_scripts_dir(cli_name)
    if not src_dir.exists():
        return False

    target_dirs = {
        "codex-cli": Path.home() / ".codex" / "skills" / "liteharness" / "scripts",
        "copilot-cli": Path.home() / ".copilot" / "skills" / "liteharness" / "scripts",
    }
    target_dir = target_dirs.get(cli_name)
    if not target_dir:
        return False

    target_dir.mkdir(parents=True, exist_ok=True)

    state_dirs = {
        "codex-cli": Path.home() / ".codex" / "memories" / "liteharness",
        "copilot-cli": Path.home() / ".copilot" / "skills" / "liteharness" / "state",
    }
    state_dir = state_dirs.get(cli_name)
    if state_dir:
        state_dir.mkdir(parents=True, exist_ok=True)

    installed = 0
    for src_file in src_dir.glob("*.py"):
        if src_file.name == "__init__.py":
            continue
        dest = target_dir / src_file.name
        if dest.exists():
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup = dest.with_suffix(f".bak.{ts}")
            shutil.copy2(dest, backup)
        shutil.copy2(src_file, dest)
        installed += 1

    if cli_name == "codex-cli":
        # The old manual-start copy spawned a detached injector, overriding the
        # installed stdout guidance. Update both supported aliases together.
        skill_root = Path.home() / ".codex" / "skills"
        source_skill = Path(__file__).parent / "catalog" / "skills" / "ls-liteharness" / "SKILL.md"
        aliases = [(source_skill, skill_root / alias / "SKILL.md")
                   for alias in ("liteharness", "ls-liteharness")]
        aliases.extend([
            (src_dir / "manual-start.md", skill_root / "liteharness-manual-start" / "SKILL.md"),
            (src_dir / "manual_liteharness.py", skill_root / "liteharness-manual-start" / "scripts" / "manual_liteharness.py"),
        ])
        for source, dest in aliases:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                shutil.copy2(dest, dest.with_suffix(f".bak.{ts}"))
            shutil.copy2(source, dest)

    return installed > 0


_INSTALLERS = {
    "claude-code": _install_claude_hooks,
    "codex-cli": _install_codex_hooks,
    "copilot-cli": _install_copilot_hooks,
    "opencode": _install_opencode_hooks,
    "kilocode": _install_kilocode_hooks,
    "litecode": _install_litecode_hooks,
}

_SCRIPT_CLIS = {"codex-cli", "copilot-cli"}


def cmd_owner_handoff(argv: list[str]) -> None:
    """`liteharness owner-handoff --memory <dir>`: the owner's rolling self-handoff.

    Validates NOW.md against the template, commits NOW.md and DOMAIN.md with an
    `Agent-Role: owner` trailer, then prints `/compact` and the reload pointer."""
    from . import naming, owner

    memory = None
    i = 0
    while i < len(argv):
        if argv[i] == "--memory" and i + 1 < len(argv):
            memory = argv[i + 1]
            i += 2
        else:
            print(f"HANDOFF REFUSED: owner-handoff does not know {argv[i]!r}. Usage: "
                  "liteharness owner-handoff --memory <dir>")
            sys.exit(2)
    if not memory:
        print("HANDOFF REFUSED: --memory <dir> is required. Usage: liteharness owner-handoff --memory <dir>")
        sys.exit(2)
    agent_id = config.get_agent_id()
    try:
        lines = owner.handoff(memory, agent_id=agent_id, agent_name=naming.get_name(agent_id))
    except owner.OwnerCommitOutcomeError as exc:
        print(f"HANDOFF NEEDS INSPECTION: {exc}")
        sys.exit(2)
    except owner.OwnerError as exc:
        print(f"HANDOFF REFUSED: {exc}. Nothing was committed.")
        sys.exit(2)
    for line in lines:
        print(line)


def cmd_install_statusline() -> None:
    """Install ONLY the status line into Claude Code settings.json.

    `init` installs hooks and the status line together, which is right for a bare
    machine and wrong for a caller that has already written its own hooks. LiteSuite's
    desktop wizard writes settings.json itself and tags every entry it owns with
    `_source: liteharness-wizard`; running `init` behind it would add a SECOND,
    untagged set of hooks, and uninstall strips by `_source`, so those would be
    orphaned on removal. This exposes the one half such a caller is missing.

    Measured 2026-08-11, virgin Windows Sandbox, first run of LiteSuite 0.0.50:
    liteharness 0.2.9 installed, 11 hook events present in settings.json, `statusLine`
    absent. The capability shipped and nothing ever called it — the wizard writes the
    file by a different path than `init` does, so the half that only `init` knows about
    never ran.

    Exits non-zero on failure so a caller can tell; "kept" is a success.
    """
    settings_path = Path.home() / ".claude" / "settings.json"
    status = _merge_claude_statusline(settings_path)
    if status == "installed":
        print(f"Status line installed -> {settings_path}")
    elif status == "kept":
        print("Status line: kept your existing one (an existing value is never clobbered)")
    else:
        print("Status line: FAILED")
        sys.exit(1)


def cmd_init() -> None:
    """Initialize LiteHarness: create dirs, detect CLIs, install hooks."""
    print("Initializing LiteHarness...")

    # Create directory structure
    config.ensure_root()
    inbox.ensure_dirs()

    root = config.get_root()
    for subdir in ("agents", "tasks", "checkpoints", "patterns"):
        (root / subdir).mkdir(parents=True, exist_ok=True)

    # Detect CLIs
    clis = config.detect_installed_clis()

    # Save config
    cfg = config.load()
    cfg["initialized_at"] = datetime.now(timezone.utc).isoformat()
    cfg["detected_clis"] = clis
    cfg["agent_id"] = config.get_agent_id()
    config.save(cfg)

    print(f"  Root: {root}")
    print(f"  Inbox: {inbox.INBOX_ROOT}")
    print(f"  Agent ID: {cfg['agent_id']}")
    print(f"  Detected CLIs: {', '.join(clis) if clis else 'none'}")
    print()

    # Auto-install hooks for all detected CLIs
    installed = []
    skipped = []
    for cli_name in clis:
        installer = _INSTALLERS.get(cli_name)
        if installer:
            print(f"  Installing hooks for {cli_name}...", end=" ")
            try:
                if installer():
                    print("OK")
                    installed.append(cli_name)
                else:
                    print("skipped (config not found)")
                    skipped.append(cli_name)
            except Exception as e:
                print(f"FAILED: {e}")
                skipped.append(cli_name)
        else:
            skipped.append(cli_name)

    # Install watcher/supervisor scripts for CLIs that need stdin injection
    scripts_installed = []
    for cli_name in clis:
        if cli_name in _SCRIPT_CLIS:
            print(f"  Installing inbox watcher scripts for {cli_name}...", end=" ")
            try:
                if _install_cli_scripts(cli_name):
                    print("OK")
                    scripts_installed.append(cli_name)
                else:
                    print("skipped (scripts not found)")
            except Exception as e:
                print(f"FAILED: {e}")

    print()
    if installed:
        print(f"  Hooks installed for: {', '.join(installed)}")
    if scripts_installed:
        print(f"  Watcher scripts installed for: {', '.join(scripts_installed)}")
    if skipped:
        print(f"  No hooks available for: {', '.join(skipped)}")
    print()
    print("Done. Run 'liteharness status' to verify.")


def cmd_status() -> None:
    """Show LiteHarness status."""
    cfg = config.load()
    root = config.get_root()

    print("LiteHarness Status")
    print(f"  Root: {root}")
    print(f"  Agent ID: {cfg.get('agent_id', 'not set')}")
    print(f"  CLIs: {', '.join(cfg.get('detected_clis', []))}")

    # Count messages
    new_count = len(list(inbox.INBOX_NEW.glob("*.json"))) if inbox.INBOX_NEW.exists() else 0
    cur_count = len(list(inbox.INBOX_CUR.glob("*.json"))) if inbox.INBOX_CUR.exists() else 0
    done_count = len(list(inbox.INBOX_DONE.glob("*.json"))) if inbox.INBOX_DONE.exists() else 0

    print(f"  Inbox: {new_count} new, {cur_count} in-progress, {done_count} done")

    # Count active agents
    agents_dir = root / "agents"
    if agents_dir.exists():
        now = time.time()
        active = 0
        for f in agents_dir.glob("*.json"):
            try:
                agent = json.loads(f.read_text(encoding="utf-8"))
                last_seen = datetime.fromisoformat(agent.get("last_seen", "")).timestamp()
                if now - last_seen < 43200:  # Active in last 12 hours
                    active += 1
            except (json.JSONDecodeError, OSError, ValueError):
                continue
        print(f"  Active agents: {active}")


def _known_agent_ids() -> tuple[set[str], str | None]:
    """Every agent id the registry knows about.

    Returns (ids, registry_error). `registry_error` is non-None when the registry
    could not be READ AT ALL -- a missing directory, an unreadable file, a wrong
    root. That case must never be reported as "unknown recipient": an empty set
    from a broken reader and a genuinely unknown id produce the same answer, and
    blocking on the former would refuse every send in the fleet while looking
    exactly like a caught typo. Callers verify, or say plainly that they could not.
    """
    try:
        agents_dir = config.get_root() / "agents"
    except Exception as exc:  # noqa: BLE001 - any resolution failure is "cannot verify"
        return set(), f"cannot resolve the harness root ({exc})"
    if not agents_dir.exists():
        return set(), f"no agent registry at {agents_dir}"

    ids: set[str] = set()
    for f in agents_dir.glob("*.json"):
        if f.name.endswith(".tmp"):  # a write in flight, not an agent
            continue
        ids.add(f.stem)
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - a corrupt record still proves the id exists
            continue
        for key in ("agent_id", "id", "session_id"):
            val = rec.get(key)
            if isinstance(val, str) and val:
                ids.add(val)
    if not ids:
        # A registry directory with zero agents is not a normal state -- this
        # process is itself registered. Treat it as unreadable, not as "nobody
        # exists", for the same reason as above.
        return set(), f"agent registry at {agents_dir} lists no agents"
    return ids, None


def _alias_holders(to: str) -> list[str]:
    """Agent ids whose record carries `to` as an `id`/`session_id` alias.

    Empty when `to` is itself an agent's own id: that is an address, not an alias.
    `_known_agent_ids` counts an alias as registered, so without this a send to
    one is accepted and stored under a name no watcher polls (T0226).
    """
    if (config.get_root() / "agents" / f"{to}.json").exists():
        return []  # an exact id never scans the registry
    holders: set[str] = set()
    try:
        entries = list((config.get_root() / "agents").glob("*.json"))
    except OSError:
        return []
    for f in entries:
        if f.name.endswith(".tmp"):
            continue
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - an unreadable record can't be resolved
            rec = {}
        own = rec.get("agent_id") if isinstance(rec.get("agent_id"), str) and rec.get("agent_id") else f.stem
        if to in (f.stem, own):
            return []
        if to in (rec.get("id"), rec.get("session_id")):
            holders.add(own)
    return sorted(holders)


def _record_pid(agent_id: str):
    try:
        return json.loads((config.get_root() / "agents" / f"{agent_id}.json").read_text(encoding="utf-8")).get("session_pid")
    except (json.JSONDecodeError, OSError):
        return None


def _resolve_alias(to: str, holders: list[str]) -> str:
    """The one live agent holding the alias `to`; otherwise refuse, nothing sent."""
    live = [h for h in holders if _agent_record_live(h)]
    if len(live) == 1:
        return live[0]
    if live:
        detail = f"is held by {len(live)} live agents: {', '.join(live)}"
        hint = "  Send to one of those ids."
    else:
        pids = {_record_pid(h) for h in holders} - {None}
        current = sorted(f.stem for f in (config.get_root() / "agents").glob("*.json")
                         if f.stem not in holders and _record_pid(f.stem) in pids and _agent_record_live(f.stem))
        detail = f"is only recorded by {', '.join(holders)}, which is not live (superseded or exited)"
        hint = (f"  The current id for that session: {', '.join(current)}." if current
                else "  No live agent holds it.")
    print(
        f"Error: {to!r} is not an agent id; it {detail}. NOTHING WAS SENT.\n{hint}\n"
        f"  `liteharness discover` lists the live agents.",
        file=sys.stderr,
    )
    sys.exit(1)


#: How long to wait before asking the registry a second time (T238).
#: 50 ms is far longer than the window a single `os.replace` leaves open and far
#: shorter than a human notices. It is a module constant so a test can shrink it
#: rather than sleep through a real one.
RECIPIENT_RECHECK_DELAY_S = 0.05


def _verify_recipient(
    to: str, retry_delay: float = RECIPIENT_RECHECK_DELAY_S
) -> tuple[set[str], str | None, bool]:
    """Is `to` registered? ASKED TWICE, because one listing can lie (T238).

    The registry is a directory of one JSON file per agent, and a watcher
    heartbeat rewrites a record with tmp-write + `os.replace` (hooks.py:270-286).
    A `glob("*.json")` that runs inside that window can come back missing exactly
    the record being rewritten. REPRODUCED 2026-09-03 (the orchestrator, mechanism by
    OpenBolt 6feaf389): 45,103 rewrites against 375,989 reads produced one
    listing short of the rewritten record — and that one listing is enough to
    refuse a send to a LIVE agent with "not registered ... Pass --force", which
    happened at 14:4x against a98678ea.

        A NEGATIVE FROM A READER THAT CAN MISS IS NOT AN ANSWER, IT IS ONE
        SAMPLE. Absence is the only verdict this reader can get wrong, so it is
        the only one worth paying 50 ms to re-check; a hit needs no second look.

    ⚠️ THE SECOND READ'S SET IS WHAT COMES BACK, not the first's, because it is
    the read the refusal is made on — the "N agent(s) known" line and the
    did-you-mean list have to describe the listing that actually decided.

    An unreadable registry still fails OPEN and still says so: see
    `_known_agent_ids`. Re-reading cannot turn "cannot verify" into a refusal.
    """
    known, error = _known_agent_ids()
    if error or to in known:
        return known, error, to in known
    time.sleep(retry_delay)
    known, error = _known_agent_ids()
    return known, error, to in known


#: A sender id this close to a registered one is a TYPO, not a new agent.
#: Both are the 36-char uuid shape and differ in at most this many positions.
SENDER_NEAR_MISS_MAX_DIFF = 12
_UUID_LEN = 36


def _require_identity_value(value: str | None, label: str) -> str:
    """Reject an absent identity or one that is actually the next CLI flag."""
    if not value or value.startswith("-"):
        shown = "missing" if not value else repr(value)
        print(
            f"Error: {label} must be a non-empty identity, not {shown}.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    return value


def _verify_sender(agent_id: str, force: bool = False) -> None:
    """Refuse every unregistered sender unless explicitly forced (T0285).

    A missing sender gets the same bounded two-read check as a recipient: one
    listing can miss a heartbeat rewrite. Near matches are recovery hints, not
    a criterion for refusal. An unverifiable registry still fails open, but
    warns independently because broadcast skips recipient verification.
    """
    if force:
        return
    known, registry_error, sender_known = _verify_recipient(agent_id)
    if registry_error:
        print(
            f"Warning: SENDER NOT VERIFIED -- {registry_error}.\n"
            f"  Sending anyway. This is not a claim that --from {agent_id!r} is registered.",
            file=sys.stderr,
        )
        return
    if sender_known:
        return

    near = [
        candidate
        for candidate in sorted(known)
        if len(candidate) == len(agent_id) == _UUID_LEN
        and sum(a != b for a, b in zip(candidate, agent_id)) <= SENDER_NEAR_MISS_MAX_DIFF
    ]
    hint = ""
    if near:
        hint = "  Did you mean:\n" + "".join(f"    {candidate}\n" for candidate in near[:3])
    print(
        f"Error: --from {agent_id!r} is not registered. NOTHING WAS SENT.\n"
        f"{hint}"
        f"  Pass YOUR OWN registered agent id as --from, not a conversation id or another agent's id.\n"
        f"  If this is your intended identity, register it first with "
        f"`liteharness register --agent-id <your-id>`.\n"
        f"  `liteharness discover` lists registered agents.\n"
        f"  Pass --force if you explicitly intend to send under an unregistered id.",
        file=sys.stderr,
    )
    sys.exit(1)


def _not_a_leader_warning(sender_id: str, recipient_id: str) -> str | None:
    """T918 guard (c), warn only. The orchestrator talks to leaders only (THE LOOP 5),
    and every seat it starts or restarts is a leader (THE LOOP 2), so an orchestrator
    addressing a seat whose presence tier is not `leader` is the moment a restart that
    came back at the wrong tier becomes visible. That is fleet state, not a tool call,
    which is why it lives here and in `discover`, not in a PreToolUse hook."""
    agents_dir = config.get_root() / "agents"

    def row(agent_id: str) -> dict:
        try:
            return json.loads((agents_dir / f"{agent_id}.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    if _roles.row_role(row(sender_id), "") != "orchestrator":
        return None
    target = row(recipient_id)
    if not target or _roles.row_role(target) == "owner":
        return None
    return (f"T918 guard (warn only): {target.get('name') or recipient_id} ({recipient_id}) "
            f"is role {_roles.row_role(target, 'unknown')!r}, not owner. THE LOOP 2/5: the "
            "orchestrator talks to owners only; re-spawn a restarted seat with "
            "`liteharness spawn --split --pane <fleet> --tier owner`.")


def cmd_send(
    to: str,
    body: str,
    project: str | None = None,
    from_id: str | None = None,
    thread_id: str | None = None,
    force: bool = False,
    msg_type: str | None = None,
    direct: bool = False,
) -> None:
    """Send a message to another agent."""
    # `to` is POSITIONAL. Called flag-style (`send --to X --message Y`) it silently
    # accepts the literal "--to" as the recipient and swallows the real id into the
    # body — the message is written to the maildir, reported as "Sent", and then never
    # matches any agent because watch_inbox requires an exact id or "broadcast". It sits
    # in new/ forever, re-read on every poll by every watcher.
    #
    # This actually happened (2026-08-08): a substantive LB-4 briefing sat undelivered
    # for two hours with `to == "--to"`, and was only found by inspecting the maildir by
    # hand. Fail loudly at the call instead — an undeliverable address is not a warning.
    #
    # Ported here 2026-08-10 from the LiteSuite-bundled copy (LiteSuite 5bf93107), where
    # it had lived alone for two days. The two liteharness trees have diverged and each
    # held a different half of this fix: that tree had the recipient guard and index-based
    # flag consumption; this tree — the one `import liteharness` actually resolves to —
    # had neither, so the guard was invisible to every agent at runtime.
    if to.startswith("-"):
        print(
            f"Error: recipient looks like a flag ({to!r}). `send` takes POSITIONAL args:\n"
            f'  python -m liteharness.cli send <agent-id> "message" --from <your-id>\n'
            f"Nothing was sent.",
            file=sys.stderr,
        )
        sys.exit(1)

    # A WELL-FORMED BUT WRONG RECIPIENT REPORTED SUCCESS. The flag guard above only
    # catches an address that LOOKS like a flag; a mistyped uuid sails through. Found
    # 2026-08-13 by an agent who fluffed one hex digit and got
    # "Sent message <id> to <nobody>" twice, exit 0, with two real briefings left in a
    # maildir no agent owns. A typo'd send and a delivered send printed identically,
    # which is the same defect this file already documents twice above -- an
    # undeliverable address is not a warning.
    #
    # Fails CLOSED on an unknown id and OPEN on an unreadable registry, deliberately:
    # see _known_agent_ids. "broadcast" is a real address that owns no record.
    alias = None
    if not force and to != "broadcast":
        # Two reads, not one: a single listing can miss a record mid-heartbeat.
        # See _verify_recipient.
        known, registry_error, recipient_known = _verify_recipient(to)
        if registry_error:
            print(
                f"Warning: RECIPIENT NOT VERIFIED -- {registry_error}.\n"
                f"  Sending anyway. This is not a claim that {to} exists.",
                file=sys.stderr,
            )
        elif not recipient_known:
            import difflib

            near = difflib.get_close_matches(to, sorted(known), n=3, cutoff=0.6)
            hint = ""
            if near:
                hint = "  Did you mean:\n" + "".join(f"    {c}\n" for c in near)
            print(
                f"Error: no agent {to!r} is registered. NOTHING WAS SENT.\n"
                f"{hint}"
                f"  {len(known)} agent(s) known. `liteharness discover` lists the live ones.\n"
                f"  Pass --force to send to an id the registry does not know "
                f"(an agent that has not registered yet).",
                file=sys.stderr,
            )
            sys.exit(1)
        else:
            # T0226: an alias passes the check above but nothing polls for it.
            holders = _alias_holders(to)
            if holders:
                alias, to = to, _resolve_alias(to, holders)

    agent_id = from_id or config.get_agent_id()
    _verify_sender(agent_id, force=force)
    resolved_thread = thread_id or os.environ.get("LITEHARNESS_THREAD_ID", "") or None
    msg_id = inbox.send(
        from_agent=agent_id,
        to_agent=to,
        body=body,
        project=project,
        thread_id=resolved_thread,
        cli=config.get_cli(),
        model=config.get_model(),
        msg_type=msg_type or inbox.DEFAULT_MSG_TYPE,
        direct=direct,
    )
    # The first line keeps the address the caller typed: `lst inbox` validates its tail.
    print(f"Sent message {msg_id[:8]} to {alias or to}")
    if alias:
        print(f"delivered to {to} (alias {alias})")
    warning = _not_a_leader_warning(agent_id, to)
    if warning:
        print(warning)


def cmd_list() -> None:
    """List messages in inbox."""
    agent_id = config.get_agent_id()
    messages = inbox.poll(agent_id)

    if not messages:
        print("No messages.")
        return

    print(f"{len(messages)} message(s):")
    for msg in messages:
        sender = msg.get("from", "?")
        priority = msg.get("priority", "normal")
        body = inbox.message_body(msg)[:80]
        ts = inbox.message_time(msg)[:19]
        prefix = "[!] " if priority == "urgent" else "    "
        print(f"{prefix}{ts} from {sender}: {body}")


def cmd_inbox(count: int = 10, agent: str | None = None, all_agents: bool = False) -> None:
    """Read-only inbox view: full bodies across new/cur/done, newest N, no claim/move.

    Replaces the fleet's hand-rolled `ls -t ~/.liteharness/inbox/done | xargs cat`
    one-liners (which miss new/ and cur/). Never mutates the maildir — the watcher
    and `hooks check` own claiming.
    """
    me = agent or config.get_agent_id()
    msgs = []
    for directory in (inbox.INBOX_NEW, inbox.INBOX_CUR, inbox.INBOX_DONE):
        if not directory.exists():
            continue
        for f in directory.iterdir():
            if f.suffix != ".json":
                continue
            try:
                msg = json.loads(f.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if not all_agents:
                if me not in (msg.get("to"), msg.get("from")) and msg.get("to") != "broadcast":
                    continue
            sort_key = inbox.message_time(msg)
            if not sort_key:
                try:
                    sort_key = datetime.fromtimestamp(f.stat().st_mtime, timezone.utc).isoformat()
                except OSError:
                    pass
            msgs.append((sort_key, directory.name, msg))
    msgs.sort(key=lambda t: t[0])
    msgs = msgs[-count:]
    if not msgs:
        print("No messages." if all_agents else f"No messages involving {me}. Try --all.")
        return
    out = [f"{len(msgs)} message(s), oldest first (read-only view):"]
    for ts, dirname, msg in msgs:
        pr = "[!] " if msg.get("priority") == "urgent" else ""
        thread = f" (thread {msg.get('thread_id')})" if msg.get("thread_id") else ""
        out.append("")
        out.append(f"--- {pr}{inbox.message_time(msg)[:19]} [{dirname}] {msg.get('from', '?')} -> {msg.get('to', '?')}{thread}")
        out.append(inbox.message_body(msg))
    text = "\n".join(out)
    try:
        print(text)
    except UnicodeEncodeError:
        # CP1252 console without PYTHONIOENCODING — never let a non-ASCII body crash a read
        sys.stdout.buffer.write((text + "\n").encode("utf-8", "replace"))


def _role_doctrine_file(role: str) -> str:
    """The doctrine file a role reads, in the prompt library. The table is keyed by the file
    families that predate the rename, so a role is resolved through prompts._family() first."""
    from . import prompts
    return prompts.TIER_FILES.get(prompts._family(role), prompts.FALLBACK_TIER_FILE)


VALID_TIERS = _roles.ROLES
#: T0236-T4: roles that must be given an explicit --cwd on a fresh spawn.
CWD_REQUIRED_TIERS = _roles.CWD_REQUIRED_ROLES

# T1027: takeover liveness uses the SAME bar as is_name_taken. It mirrored
# discover's 600 s roll-call freshness, and so evicted a holder whose pid was
# ALIVE but quiet for 700 s as a "dead ghost" (measured against a throwaway
# registry, 2026-09-26). Quiet is not dead; a dead pid is.
from .naming import NAME_HELD_SECONDS as _NAME_LIVE_STALE_SECONDS  # noqa: E402


# Shared with the inbox writer; preserve existing CLI imports/callers.
from .clerk_route import _agent_record_live, _superseded_by_later_registration  # noqa: E402


def _evict_agent_records(agent_id: str) -> str:
    """Move a dead agent's presence + name-override into a timestamped backup dir so a
    ghost stops squatting its name/registry slot. Recoverable, not destroyed. Returns
    the backup dir name."""
    root = config.get_root()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    backup = root / f".ghost_evicted_{stamp}"
    backup.mkdir(parents=True, exist_ok=True)
    for rel in (f"agents/{agent_id}.json", f"names/{agent_id}"):
        src = root / rel
        if src.exists():
            try:
                src.replace(backup / src.name)
            except OSError:
                pass
    return backup.name


def cmd_register(
    agent_id: str,
    cli: str | None = None,
    model: str | None = None,
    name: str | None = None,
    tier: str | None = None,
    team: str | None = None,
    pane_id: str | None = None,
    leaf_id: str | None = None,
    session_id: str | None = None,
    thread_id: str | None = None,
    workspace_id: str | None = None,
    project_id: str | None = None,
    canvas_session: str | None = None,
    takeover: bool = False,
    session_pid: int | None = None,
    thinking_level: str | None = None,
    backend: str | None = None,
    spawned_by: str | None = None,
    strict_identity: bool = False,
) -> None:
    """Update presence; strict folder callers refuse rebinding before writes."""
    from . import naming

    agent_id = _require_identity_value(agent_id, "--agent-id")
    role = _roles.normalize_role(tier) if tier is not None else None
    if tier is not None and role is None:
        accepted = ", ".join((*_roles.ROLES, *_roles.ROLE_ALIASES))
        print(f"Error: invalid role {tier!r}; accepted roles: {accepted}.", file=sys.stderr)
        sys.exit(2)
    if strict_identity:
        from .strict_registration import validate
        validate(config.get_root(), agent_id=agent_id, name=name, session_pid=session_pid,
                 backend=backend, model=model, thinking_level=thinking_level, takeover=takeover)
    agents_dir = config.get_root() / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    path = agents_dir / f"{agent_id}.json"

    # 🔴 Via the salvaging reader, NOT a bare json.loads. An unreadable row here
    # falls through to `presence = {}` and every field below is then written from
    # the arguments alone — so a torn read silently DROPS tier, model, name,
    # started_at and the spatial block, which is the same demotion the hook path
    # produced on the orchestrator's row (2026-09-02, 14:05Z -> 14:06Z).
    from .hooks import _read_presence, _write_json_atomic

    presence = _read_presence(path)
    # For the orchestrator alert below: a first registration and a rename are
    # events; a heartbeat-style re-register of the same seat is not.
    was_new = not presence
    old_name = presence.get("name") if presence else None
    if not presence:
        presence = {"agent_id": agent_id, "started_at": datetime.now(timezone.utc).isoformat()}

    # The OWNING process, so liveness is a fact about a pid rather than a guess
    # from a heartbeat someone else writes.
    #
    # 🔴 WITHOUT THIS, A CLI-REGISTERED AGENT IS PERMANENTLY INDISTINGUISHABLE
    # FROM A CORPSE. Two things read presence.session_pid and both treat a falsy
    # one as "not live": _agent_record_live (so --takeover will steal the name
    # from a RUNNING agent) and the janitor's dead-owner purge (so the row can
    # never be reaped by pid and simply accumulates). Measured 2026-08-19 on the
    # live roster: six rows for one LiteTUI seat, four of them dead, and two live
    # probes in which the second took the name from the first.
    #
    # hooks.py has always recorded this; `liteharness register` never did, so
    # every non-hook caller was invisible to both mechanisms.
    #
    # OPT-IN ON PURPOSE. The caller passes its OWN pid; we do not infer one from
    # os.getppid(), because for a caller wrapped in a shell the parent is a
    # transient process and recording it would make the row reapable while the
    # agent is still alive -- trading an accumulation bug for a disappearance
    # bug. A caller that passes nothing behaves exactly as before.
    if session_pid:
        from .hooks import _pid_alive
        if _pid_alive(session_pid):
            presence["session_pid"] = int(session_pid)
        else:
            # Recording a dead pid would mark the row reapable the instant it is
            # written. Refuse it and say so rather than silently accepting.
            print(f"    Warning: --session-pid {session_pid} is not a live process; not recorded.")

    if cli:
        presence["cli"] = cli
    if model:
        presence["model"] = model
    # T1025: the level the seat RESOLVED, beside the model it resolved, so the
    # fleet floor (fleet_policy.verify_seat) and `discover` read the effective value.
    if thinking_level:
        presence["thinking_level"] = thinking_level
    # T1027: the ENGINE the seat resolved (a LiteTUI seat asked for local can be
    # pinned onto codex), so the floor judges what runs, not what was asked.
    if backend:
        presence["backend"] = backend
    # Only an explicit register flag supplies this edge. Never infer it from a
    # caller's ambient env; a LiteTUI seat has already consumed its marker.
    if spawned_by:
        presence["spawned_by"] = spawned_by

    if role:
        presence.update(_roles.presence_fields(role))
        if _roles.deprecation_note(tier):
            print(_roles.deprecation_note(tier), file=sys.stderr)
    elif "tier" not in presence and "role" not in presence:
        # No row and no --tier: what this seat was when its session last ended, else the default.
        from .hooks import _archived_role
        presence.update(_roles.presence_fields(_archived_role(agent_id) or _roles.DEFAULT_ROLE))

    if team:
        presence["team"] = team

    # Spatial awareness fields — store in a 'spatial' subobject
    spatial: dict[str, str] = presence.get("spatial", {})
    if pane_id:
        spatial["pane_id"] = pane_id
    if leaf_id:
        spatial["leaf_id"] = leaf_id
    if session_id:
        spatial["session_id"] = session_id
    if thread_id:
        spatial["thread_id"] = thread_id
    if workspace_id:
        spatial["workspace_id"] = workspace_id
    if project_id:
        spatial["project_id"] = project_id
    if spatial:
        presence["spatial"] = spatial

    # Canvas pane mapping — top-level field (jsonl-monitor and the War Room
    # read presence.canvas_session_id to resolve click-to-terminal). Without
    # this, canvas-spawned agents register a SECOND presence with no pane
    # link while the pre-created canvas-<sid> file goes stale (identity split).
    if canvas_session:
        presence["canvas_session_id"] = canvas_session
        presence.setdefault("spawn_mode", "canvas")

    # A rejected name must not return through this seat's stale presence record.
    name_refused = False
    if name and not strict_identity:
        taken_by = naming.is_name_taken(name, exclude_id=agent_id)
        if taken_by and takeover and not _agent_record_live(taken_by):
            backup = _evict_agent_records(taken_by)
            print(f"Takeover: name '{name}' was held by dead ghost {taken_by[:8]} — evicted to {backup}/. Claiming it.")
            taken_by = None
        if taken_by:
            if takeover:
                print(f"Warning: name '{name}' is held by LIVE agent {taken_by[:8]} — refusing takeover. Picking a different name.")
            else:
                print(f"Warning: name '{name}' is already used by {taken_by[:8]}. Picking a different name.")
            name_refused = True
            name = None
        else:
            naming.set_override(agent_id, name)

    # Strict folder-owned registration reports folder truth directly; legacy
    # naming overrides are neither another authority nor rewritten by heartbeat.
    if strict_identity:
        resolved_name = name
    elif name_refused:
        resolved_name = naming.generate_name(agent_id)
    else:
        resolved_name = naming.get_name(agent_id)
    presence["name"] = resolved_name
    # An explicit CLI registration is an identity choice, unlike an automatic
    # SessionStart registration. Resume may replace only the latter (T363).
    presence["registration_source"] = "takeover"
    presence.pop("exited_at", None)
    if presence.get("status") == "offline":  # T0236: a swept-offline named agent is live again
        for stale in ("status", "retired_at", "retirement_reason"):
            presence.pop(stale, None)
    presence.pop("superseded_by", None)
    now_iso = datetime.now(timezone.utc).isoformat()
    config.stamp_activity(presence, now_iso)
    # Re-registering declares the agent LIVE: clear any recap wind-down flag
    # (a preserved recap_at kept re-registered agents in the 300s fast-purge
    # tier) and anchor recap detection so a stale transcript marker can't
    # re-flag this agent.
    presence.pop("recap_at", None)
    presence["registered_at"] = now_iso

    # 🔴 ATOMIC, because this writer is the one that produced the corruption
    # `_write_json_atomic` was written for. `write_text` truncates then writes,
    # so a heartbeat reading mid-write sees a complete document followed by the
    # tail of a longer one — and the reader that finds it treats a live agent as
    # having no row at all. hooks.py has written atomically since that was found;
    # `liteharness register` never did, and it is invoked by the SessionStart and
    # PostCompact hooks on every seat.
    from .seat_lifecycle import capture_registration_identity, registration
    capture_registration_identity(presence)
    presence.pop("lifecycle_registry_record_id", None)
    if presence.get('cli') in ('claude', 'claude-code'):
        presence.setdefault('cwd', os.getcwd())
        native_id = os.environ.get('CLAUDE_CODE_SESSION_ID') or os.environ.get('CLAUDE_SESSION_ID')
        if native_id:
            presence.setdefault('native_session_id', native_id)
        if os.environ.get('LITEHARNESS_TRANSCRIPT_PATH'):
            presence.setdefault('transcript_path', os.environ['LITEHARNESS_TRANSCRIPT_PATH'])
    elif presence.get('cli') == 'litetui' and session_pid and presence.get('session_pid') == int(session_pid):
        # The seat registering itself (its own live pid) runs in its launch cwd: LiteTUI chdirs to
        # --cwd at startup and runs this as a child. Overwritten, not defaulted: a resume at another cwd
        # re-registers the same row. A caller that names no live owner pid says nothing about a cwd.
        presence['cwd'] = os.getcwd()
    _write_json_atomic(path, presence)
    registration(presence, "liteharness-cli-register")
    try:
        from .claude_identity import record_registered_name
        # --takeover reaches the resume index too, or it keeps naming the dead holder it was taken from.
        record_registered_name(presence, takeover=takeover and not name_refused)
    except (ValueError, OSError) as exc:
        print(f"Warning: registered but Claude resume index unavailable: {exc}", file=sys.stderr)
    if presence.get("canvas_session_id"):
        rename_error = _rename_canvas_seat(str(presence["canvas_session_id"]), resolved_name)
        if rename_error:
            print(f"Warning: canvas title for {agent_id} not updated: {rename_error}; retry with register", file=sys.stderr)
    # Push the arrival to every live orchestrator (the user 2026-09-12): discover
    # only answers when asked, and a seat that nobody asked about worked for an
    # hour unseen. Same message shape as any other inbox traffic.
    from .announce import announce_registration
    if was_new:
        announce_registration(presence, event="registered")
    elif old_name and resolved_name != old_name:
        announce_registration(presence, event=f"took the name {resolved_name} (was {old_name})")
    team_str = f", team={presence['team']}" if presence.get("team") else ""
    spatial_str = f", pane={pane_id}" if pane_id else ""
    print(f"Registered agent {agent_id}: cli={presence.get('cli', '?')}, model={presence.get('model', '?')}, role={_roles.row_role(presence)}, name={resolved_name}{team_str}{spatial_str}")
    if strict_identity:
        print("Folder-owned identity: " + json.dumps({key: presence.get(key) for key in
              ("agent_id", "name", "backend", "model", "thinking_level", "session_pid")}))


# Bump when the `patterns` FTS5 column set changes. The table is a pure cache
# rebuilt from patterns.jsonl, so a mismatch is resolved by dropping it — never
# by migrating. v2 added `supersedes` and started populating `id` from task_id.
# The BM25-first ORDER BY needed no bump (rankings are computed per query, not
# stored). v3 added `verified` + `pattern_id` and the attestation join; the
# rebuild it forces also applies the positive row validation everywhere.
_PATTERN_DB_SCHEMA = "3"


def _pattern_db_open(db_path: Path):
    """Open (or create) the FTS5-backed patterns SQLite DB. Returns a connection."""
    import sqlite3
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS patterns_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)

    row = conn.execute(
        "SELECT value FROM patterns_meta WHERE key='schema_version'"
    ).fetchone()
    if (row[0] if row else None) != _PATTERN_DB_SCHEMA:
        # Derived cache — drop and let _pattern_db_sync rebuild from the JSONL.
        conn.execute("DROP TABLE IF EXISTS patterns")
        conn.execute("DELETE FROM patterns_meta WHERE key IN ('jsonl_mtime','jsonl_size')")
        conn.execute(
            "INSERT OR REPLACE INTO patterns_meta(key, value) VALUES('schema_version', ?)",
            (_PATTERN_DB_SCHEMA,),
        )

    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS patterns USING fts5(
            description,
            reason,
            lesson,
            id UNINDEXED,
            timestamp UNINDEXED,
            outcome UNINDEXED,
            complexity UNINDEXED,
            supersedes UNINDEXED,
            verified UNINDEXED,
            pattern_id UNINDEXED,
            tokenize="unicode61"
        )
    """)
    conn.commit()
    return conn


def _load_pattern_entries(patterns_path: Path) -> list[dict]:
    """Load pattern rows from a JSONL, POSITIVELY validated.

    A line is a pattern iff it is a JSON object with no ``type`` field (or
    ``type == "pattern"``) carrying both ``task_id`` and ``description``.
    Anything else — an event line, a fragment, junk — is counted and surfaced
    on stderr, never inserted: a non-pattern line loaded as a pattern becomes
    a ghost row (empty description, real-looking id, newest timestamp) that
    tops every bare recency query. Both callers (FTS5 sync and the JSONL
    fallback) share this loader so their validation cannot drift apart.
    """
    entries: list[dict] = []
    unparseable = 0
    nonpattern = 0
    for line in patterns_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            unparseable += 1
            continue
        if (
            not isinstance(obj, dict)
            or obj.get("type") not in (None, "pattern")
            or not (obj.get("task_id") and obj.get("description"))
        ):
            nonpattern += 1
            continue
        entries.append(obj)
    if unparseable or nonpattern:
        print(
            f"[pattern-sync] skipped {nonpattern} non-pattern line(s) and "
            f"{unparseable} unparseable line(s) in {patterns_path}",
            file=sys.stderr,
        )
    return entries


# Attestations live in a SEPARATE append-only file — patterns.jsonl stays
# pattern-only forever. Old readers never see an event line at all (they
# degrade to showing every pattern as unverified); new readers JOIN the two
# logs. That makes mixed-version compatibility structural, not sequenced.
_PATTERN_ATTESTATIONS_FILENAME = "pattern-attestations.jsonl"

# level -> the evidence field that level REQUIRES. A verification without its
# evidence is refused: the exception carries its own authorization instead of
# being self-assertable.
_PATTERN_VERIFY_LEVELS = {
    "human": "evidence_ref",
    "judgement": "delegation_ref",
    "gauntlet": "run_id",
}

_PATTERN_VERIFIED_LABELS = {
    "human": "VERIFIED",
    "judgement": "JUDGEMENT",
    "gauntlet": "GAUNTLET",
}


def _pattern_content_id(entry: dict) -> str:
    """Deterministic, checkout-stable, content-addressed id for a legacy row.

    `legacy:<sha256(canonical)>` where canonical is the record with derived
    fields (`pattern_id`) excluded, dumped with sorted keys, compact
    separators, and raw UTF-8 — which matches RFC 8785 JCS for records whose
    values are strings, ints, arrays and objects (every pattern record; JCS
    float serialization would differ, but no pattern field is a float).

    Deliberately NO path, repo, or ordinal component: the same committed JSONL
    must yield the same ids in every worktree and clone, or attestations made
    from one checkout would orphan in another. Exact duplicate records SHARE
    one identity — they are indistinguishable statements of the same fact, so
    attesting one attests the fact.
    """
    import hashlib

    body = {k: v for k, v in entry.items() if k != "pattern_id"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "legacy:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _pattern_effective_id(entry: dict) -> str:
    """A record's immutable identity: its own pattern_id, else derived."""
    return entry.get("pattern_id") or _pattern_content_id(entry)


def _load_attestation_events(attest_path: Path) -> list[dict]:
    """Load valid attestation events in file order; surface anything else.

    Valid: `{"type":"verification", pattern_id, level in the enum}` or
    `{"type":"revocation", pattern_id}`. An unknown event type causes ZERO
    state changes and is counted out loud — never guessed at.
    """
    events: list[dict] = []
    unknown = 0
    if not attest_path.exists():
        return events
    for line in attest_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            unknown += 1
            continue
        if not isinstance(obj, dict) or not obj.get("pattern_id"):
            unknown += 1
        elif obj.get("type") == "verification" and obj.get("level") in _PATTERN_VERIFY_LEVELS:
            events.append(obj)
        elif obj.get("type") == "revocation":
            events.append(obj)
        else:
            unknown += 1
    if unknown:
        print(
            f"[pattern-sync] {unknown} unknown/invalid event line(s) in "
            f"{attest_path.name} caused no state change",
            file=sys.stderr,
        )
    return events


def _effective_verified_map(entries: list[dict], attest_path: Path) -> dict[str, str]:
    """Fold the attestation log into effective state, keyed by pattern_id.

    Duplicate attestations on one pattern: last-wins by file order
    (deliberate). An attestation resolving to no known pattern_id is an ERROR
    surfaced by id — never a silent no-op; fail-closed means it also never
    promotes anything else.
    """
    known = {_pattern_effective_id(e) for e in entries}
    state: dict[str, str] = {}
    unresolved: list[str] = []
    for ev in _load_attestation_events(attest_path):
        pid = ev["pattern_id"]
        if pid not in known:
            unresolved.append(pid)
            continue
        state[pid] = ev["level"] if ev["type"] == "verification" else "unverified"
    if unresolved:
        shown = ", ".join(unresolved[:5])
        more = f" (+{len(unresolved) - 5} more)" if len(unresolved) > 5 else ""
        print(
            f"[pattern-sync] {len(unresolved)} unresolved attestation(s) — "
            f"no pattern has that pattern_id: {shown}{more}",
            file=sys.stderr,
        )
    return state


def _pattern_db_sync(conn, patterns_path: Path) -> None:
    """Sync JSONL write-ahead log into FTS5. Skips re-index when nothing changed.

    Freshness is checked against BOTH logs: an attestation append changes
    effective state without touching patterns.jsonl, so a check keyed only on
    the pattern file would serve stale, pre-promotion rows forever.
    """
    import sqlite3
    attest_path = patterns_path.parent / _PATTERN_ATTESTATIONS_FILENAME
    stat = patterns_path.stat()
    mtime_str = str(stat.st_mtime)
    size_str = str(stat.st_size)
    try:
        astat = attest_path.stat()
        attest_mtime_str = str(astat.st_mtime)
        attest_size_str = str(astat.st_size)
    except OSError:
        attest_mtime_str = "0"
        attest_size_str = "0"

    cached: dict[str, str | None] = {}
    for key in ("jsonl_mtime", "jsonl_size", "attest_mtime", "attest_size"):
        row = conn.execute(
            "SELECT value FROM patterns_meta WHERE key=?", (key,)
        ).fetchone()
        cached[key] = row[0] if row else None

    if (
        cached["jsonl_mtime"] == mtime_str
        and cached["jsonl_size"] == size_str
        and cached["attest_mtime"] == attest_mtime_str
        and cached["attest_size"] == attest_size_str
    ):
        return  # nothing changed

    entries = _load_pattern_entries(patterns_path)
    effective = _effective_verified_map(entries, attest_path)

    conn.execute("DELETE FROM patterns")
    conn.executemany(
        "INSERT INTO patterns(description, reason, lesson, id, timestamp, outcome, complexity, supersedes, verified, pattern_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                e.get("description", ""),
                e.get("reason", ""),
                e.get("lesson", ""),
                # PatternEntry's identifier is `task_id`; the legacy `id` read here
                # never existed in the JSONL, so this column was empty on every row
                # and callers had no handle to name a pattern by.
                e.get("task_id") or e.get("id", ""),
                e.get("timestamp", ""),
                e.get("outcome", ""),
                e.get("complexity", ""),
                json.dumps(e.get("supersedes") or []),
                effective.get(pid) or e.get("verified") or "unverified",
                pid,
            )
            for e in entries
            for pid in (_pattern_effective_id(e),)
        ],
    )
    for key, value in (
        ("jsonl_mtime", mtime_str),
        ("jsonl_size", size_str),
        ("attest_mtime", attest_mtime_str),
        ("attest_size", attest_size_str),
    ):
        conn.execute(
            "INSERT OR REPLACE INTO patterns_meta(key, value) VALUES(?, ?)",
            (key, value),
        )
    conn.commit()


def _fts5_phrase_query(raw: str) -> str:
    """Turn an arbitrary user string into a safe FTS5 query that ORs its tokens.

    TWO PROPERTIES, and the first one is why the quoting exists:

    1. EVERY TOKEN IS QUOTED, so nothing a user types is parsed as an operator.
       FTS5 has many (-, OR, AND, NOT, NEAR, column:, parens, quotes) and a
       literal string containing one becomes a syntax error or a wrong match.
       Measured: `cat -dog` raises "no such column: dog", `"unbalanced` raises
       "unterminated string", `a AND NOT b` raises a syntax error. Double
       quotes inside a token are doubled, per FTS5 quoting rules.

    2. 🔴 THE TOKENS ARE JOINED WITH `OR`, NOT WITH SPACES. Space-separated
       FTS5 terms are an IMPLICIT AND, so a five-word query whose first four
       words matched a pattern perfectly returned NOTHING because the fifth did
       not appear (T106). Every seat querying collective memory in a natural
       sentence got silence and read it as "no such pattern".

    ⚠️ OR DOES NOT COST PRECISION ORDERING. `bm25` already ranks a row matching
    more query tokens above one matching fewer, and the caller sorts by it, so
    the near-miss appears BELOW the full match rather than instead of it.

    REJECTED — AND-then-fall-back-to-OR: the fallback fires only on zero rows,
    so a query where one pattern matches all five tokens still hides the four-
    token near-misses entirely, which is the same complaint in a narrower case.
    It also makes the result set discontinuous: adding a word can silently
    change which ranking basis produced the list.

    REJECTED — appending `*` for prefix recall (`"compact"*` does match
    "compaction"; measured). It is a real improvement and a SEPARATE decision:
    it changes what "matches" means for every single-token query, and it cannot
    be opted out of per query. Worth its own task with its own evidence.

    NOT ADDRESSED HERE — stemming. The table is `tokenize="unicode61"`, which
    does not stem, so "compaction" does not find "compact" and quoting is not
    the reason: measured, the UNQUOTED token does not match either. Stemming is
    a tokenizer change and would require rebuilding the index.
    """
    tokens = [t for t in raw.split() if t]
    if not tokens:
        return ""
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens)


def _superseded_task_ids(conn) -> set[str]:
    """task_ids retired by some later pattern's `supersedes` array."""
    retired: set[str] = set()
    try:
        rows = conn.execute(
            "SELECT supersedes FROM patterns WHERE supersedes NOT IN ('', '[]')"
        ).fetchall()
    except Exception:
        return retired  # pre-v2 cache — nothing is retired
    for (raw,) in rows:
        try:
            for tid in json.loads(raw) or []:
                if tid:
                    retired.add(str(tid))
        except (json.JSONDecodeError, TypeError):
            continue
    return retired


def _pattern_fts5_query(conn, query: str | None, top: int) -> list[dict]:
    """Run FTS5 query (or full scan when query is None).

    Queried results rank by BM25 relevance (lower is better), with recency only
    as the tiebreak — a query's best match must not lose to whatever was
    recorded last. The full scan stays recency-first: with no query there is
    no relevance signal, so newest-first is correct.

    Patterns named in another pattern's `supersedes` array are dropped: a retired
    record and the correction that replaced it describe the same subject in the
    same words, so returning both hands the caller a contradiction it cannot rank.
    """
    cols = "description, reason, lesson, id, timestamp, outcome, complexity, supersedes, verified, pattern_id"
    retired = _superseded_task_ids(conn)
    # Over-fetch so dropping retired rows still fills `top`.
    fetch = top * 4 if retired else top

    if query:
        safe_q = _fts5_phrase_query(query)
        if not safe_q:
            return []
        rows = conn.execute(
            f"SELECT {cols} FROM patterns WHERE patterns MATCH ? "
            "ORDER BY bm25(patterns) ASC, timestamp DESC LIMIT ?",
            (safe_q, fetch),
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT {cols} FROM patterns ORDER BY timestamp DESC LIMIT ?",
            (fetch,),
        ).fetchall()

    out: list[dict] = []
    for r in rows:
        # A supersedes array may name either handle: historical entries hold
        # task_ids (original all-rows semantics, never rewritten), new entries
        # hold pattern_ids.
        if (r[3] and r[3] in retired) or (r[9] and r[9] in retired):
            continue
        try:
            supersedes = json.loads(r[7]) or []
        except (json.JSONDecodeError, TypeError):
            supersedes = []
        out.append(
            {
                "description": r[0],
                "reason": r[1],
                "lesson": r[2],
                # `task_id` is a grouping label — pass `pattern_id` to
                # `supersedes`/`verify-pattern` to name a record precisely.
                # `id` kept for back-compat.
                "task_id": r[3],
                "id": r[3],
                "timestamp": r[4],
                "outcome": r[5],
                "complexity": r[6],
                "supersedes": supersedes,
                "verified": r[8] or "unverified",
                "pattern_id": r[9] or "",
            }
        )
        if len(out) >= top:
            break
    return out


def _print_patterns(entries: list[dict], fmt: str) -> None:
    if fmt == "json":
        print(json.dumps(entries, indent=2))
        return
    if not entries:
        print("No matching patterns.")
        return
    for e in entries:
        outcome = e.get("outcome", "?")
        desc = e.get("description", "no description")
        ts = e.get("timestamp", "")[:19]
        complexity = e.get("complexity", "?")
        marker = "+" if outcome == "success" else "-" if outcome == "failure" else "?"
        # The verification state rides EVERY row: an unverified pattern reads
        # as a hypothesis, never a premise.
        label = _PATTERN_VERIFIED_LABELS.get(e.get("verified"), "UNVERIFIED")
        # task_id is the handle for `record-pattern --supersedes` — show it, or
        # the caller can name what it read but not what it needs to retire.
        tid = e.get("task_id") or e.get("id") or ""
        head = f"  [{marker}][{label}] {ts} ({complexity})" + (f" <{tid}>" if tid else "")
        try:
            print(f"{head} {desc}")
        except UnicodeEncodeError:
            print(f"{head} {desc.encode('ascii', 'replace').decode()}")
        # pattern_id is the attestation/supersession handle — a row without it
        # visible cannot be promoted, revoked, or precisely retired.
        if e.get("pattern_id"):
            print(f"       Pattern-id: {e['pattern_id']}")
        if e.get("reason"):
            print(f"       Reason: {e['reason']}")
        if e.get("lesson"):
            print(f"       Lesson: {e['lesson']}")


def cmd_query_patterns(
    top: int = 5,
    fmt: str = "text",
    query: str | None = None,
    project: str | None = None,
) -> None:
    """Query patterns from .liteharness/patterns.jsonl via FTS5-backed SQLite index.

    FTS5 is the primary path — syncs from the JSONL write-ahead log on demand,
    skipping re-index when the file is unchanged. Falls back to a JSONL substring
    scan when SQLite is unavailable or the DB cannot be opened.
    """
    project_root = project or os.getcwd()
    patterns_path = Path(project_root) / ".liteharness" / "patterns.jsonl"

    if not patterns_path.exists():
        if fmt == "json":
            print("[]")
        else:
            print("No patterns found.")
        return

    db_path = Path(project_root) / ".liteharness" / "patterns.db"

    # FTS5 primary path
    try:
        import sqlite3 as _sqlite3
        conn = _pattern_db_open(db_path)
        try:
            _pattern_db_sync(conn, patterns_path)
            entries = _pattern_fts5_query(conn, query, top)
        finally:
            conn.close()
        _print_patterns(entries, fmt)
        return
    except _sqlite3.OperationalError as exc:
        print(f"[query-patterns] FTS5 path failed, falling back to JSONL: {exc}", file=sys.stderr)
    except ImportError:
        # sqlite3 unavailable in this Python build — silent fallback is fine
        pass
    except Exception as exc:
        print(f"[query-patterns] unexpected FTS5 error, falling back to JSONL: {exc!r}", file=sys.stderr)

    # JSONL fallback — substring scan (used when sqlite3 / FTS5 unavailable).
    # Same validated loader and attestation join as the FTS5 path; only the
    # ranking differs (no BM25 without FTS5 — the scan stays recency-sorted).
    entries = _load_pattern_entries(patterns_path)
    effective = _effective_verified_map(
        entries, patterns_path.parent / _PATTERN_ATTESTATIONS_FILENAME
    )
    for e in entries:
        pid = _pattern_effective_id(e)
        e["pattern_id"] = pid
        e["verified"] = effective.get(pid) or e.get("verified") or "unverified"

    if query:
        lower_q = query.lower()
        entries = [
            e for e in entries
            if lower_q in e.get("description", "").lower()
            or lower_q in e.get("reason", "").lower()
            or lower_q in e.get("lesson", "").lower()
        ]

    # Same supersession rule as the FTS5 path — the fallback must not hand back
    # a contradiction the primary path would have filtered. A supersedes array
    # may name either handle (historical task_ids, new pattern_ids).
    retired = {
        str(tid)
        for e in entries
        for tid in (e.get("supersedes") or [])
        if tid
    }
    if retired:
        entries = [
            e for e in entries
            if e.get("task_id") not in retired and e["pattern_id"] not in retired
        ]

    entries.sort(key=lambda e: e.get("timestamp", ""), reverse=True)
    _print_patterns(entries[:top], fmt)


def cmd_embed_query(
    query: str,
    top: int = 5,
    fmt: str = "text",
) -> None:
    """Hybrid RAG query: embed the query via :7439, call harness MCP for hybrid results.

    Requires HARNESS_MCP_PORT env var (set by orchestrator). Falls back to
    cmd_query_patterns (BM25 scan) if MCP port is unavailable.
    """
    import urllib.request

    mcp_port = os.environ.get("HARNESS_MCP_PORT")
    if not mcp_port:
        # Standalone use — fall back to BM25 scan
        cmd_query_patterns(top=top, fmt=fmt, query=query)
        return

    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "harness_query_patterns",
            "arguments": {"query": query, "limit": top},
        },
    }).encode()

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{mcp_port}/",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        resp_body = urllib.request.urlopen(req, timeout=10).read()
        rpc = json.loads(resp_body)
        text_content = rpc.get("result", {}).get("content", [{}])[0].get("text", "[]")
        entries = json.loads(text_content)
    except Exception as exc:
        print(f"[embed-query] MCP call failed: {exc}", file=sys.stderr)
        cmd_query_patterns(top=top, fmt=fmt, query=query)
        return

    if fmt == "json":
        print(json.dumps(entries, indent=2))
        return

    if not entries:
        print("No matching patterns.")
        return

    for e in entries:
        if isinstance(e, dict) and "pattern" in e:
            pat = e["pattern"]
            outcome = pat.get("outcome", "?")
            desc = pat.get("description", pat.get("approach", "no description"))
            ts = pat.get("createdAt", "")[:19]
            complexity = pat.get("complexity", "?")
        else:
            continue
        marker = "+" if outcome == "success" else "-" if outcome == "failure" else "?"
        print(f"  [{marker}] {ts} ({complexity}) {desc}")


def _known_pattern_ids(patterns_path: Path) -> set[str]:
    """Every id a `supersedes` array may legitimately name, under EITHER handle.

    Reads the RAW lines rather than the validated view, deliberately: a
    retirement target is still a real record when its row trips a schema. The
    TS reader's own history is the argument -- zod's `.datetime()` rejected this
    CLI's `+00:00` timestamps, so every Python-written row was silently skipped
    on read, and a reference check built on that reader would have refused every
    retirement of a CLI-recorded pattern and called the store empty.

    Historical arrays name task_ids and new ones name pattern_ids (see
    `_pattern_fts5_query`, which tests both), so both are collected. A check
    that knows one handle refuses every historical retirement.
    """
    ids: set[str] = set()
    try:
        with open(patterns_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue   # an unparseable line names nothing
                if not isinstance(row, dict):
                    continue
                for key in ("pattern_id", "task_id"):
                    val = row.get(key)
                    if isinstance(val, str) and val:
                        ids.add(val)
    except OSError:
        return ids   # no store yet: nothing can be retired, and the caller says so
    return ids


def _coerce_id_list(value: object, field: str) -> list[str]:
    """Accept a bare id, require a list of ids, refuse anything else LOUDLY.

    🔴 WHY THIS EXISTS — a real, silent, live corruption. A caller passed a bare
    string where this array belongs. Nothing validated it, so the id travelled
    to a `",".join(...)` in the MCP tool layer, which iterates a string
    CHARACTER-WISE: "ac96..." became "a,c,9,6,..." and the CLI's comma split
    stored 47 one-character ids. The supersession then named 47 ids that do not
    exist and retired NOTHING, while reading back as a perfectly well-formed
    list. The corrected verdict and the verdict it was meant to retire both
    stayed live in query results for anyone who asked.

    ⭐ THE SHAPE: a string IS iterable, so every list-shaped operation "succeeds"
    on one. `join`, `extend`, `list()`, `in` — none of them raise, and the
    damage is only visible if you look at the element WIDTH. Type hints do not
    check anything at runtime; this does.

    A single id is accepted and wrapped because that is what callers plainly
    mean, and refusing it would only push them toward the string that broke.
    Everything else raises: silently coercing an int or a dict teaches the next
    caller nothing.
    """
    if value is None:
        return []
    if isinstance(value, str):
        v = value.strip()
        return [v] if v else []
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for i, item in enumerate(value):
            if not isinstance(item, str):
                raise TypeError(
                    f"{field}[{i}] must be a string id, got {type(item).__name__}: {item!r}"
                )
            if item.strip():
                out.append(item.strip())
        return out
    raise TypeError(
        f"{field} must be a string id or a list of string ids, "
        f"got {type(value).__name__}: {value!r}"
    )


def cmd_record_pattern(
    outcome: str = "unknown",
    agent_id: str | None = None,
    task_desc: str | None = None,
    project: str | None = None,
    supersedes: list[str] | None = None,
) -> None:
    """Record a pattern to .liteharness/patterns.jsonl in the current project.

    Every record is BORN ``verified: "unverified"`` with an immutable UUID4
    ``pattern_id``. There is deliberately NO level parameter here: promotion is
    an append-only attestation (``verify-pattern``) whose level carries its own
    evidence — a record-time level would be self-assertable.

    ``supersedes`` names records this one retires — pattern_ids for precision,
    task_ids still honored (historical semantics, and a task_id retires every
    row that carries it). Supersession is append-only — the retired entries are
    never edited, retrieval just stops returning them. It has to be supplied
    here, at record time: which fact replaces which is only knowable while both
    are in the recording agent's context.
    """
    import subprocess
    import uuid

    from .hooks import _is_authoritative_agent_id

    # 🔴 AN UNATTRIBUTED ROW POISONS ATTRIBUTION FOR EVERY LATER READER.
    # `session` used to fall back to the literal "cli", and MEASURED on this
    # box 2026-09-02 that is 172 of 328 rows in LiteSuite's store — 52% of the
    # collective memory with no author at all. A record with no author field
    # cannot be attributed by its CONTENT: the reader's own recent experience
    # supplies the match, and an agent reading a row that resembles its own
    # last mistake will claim it. That happened to this seat the same day, one
    # sentence short of asserting a peer's row as its own.
    #
    # So the id is derived from the registered session when the caller does not
    # name one, and a row that can still not be attributed is REFUSED rather
    # than written anonymously. Refusing costs one row; an anonymous row costs
    # every future attribution question asked of the store.
    # ⚠️ A LOCAL CHECK, NOT A WIDENING OF `_is_authoritative_agent_id`. That
    # predicate rejects only empty and `lh-` ids and has other callers with
    # other stakes, so broadening it here would change behaviour in places this
    # card never looked at. What counts as an AUTHOR is a question this recorder
    # is entitled to answer more strictly than liveness does.
    #
    # The placeholders below are worse than an empty id, not better: a row
    # stamped `unknown` LOOKS attributed. Accepting one would restore the exact
    # defect under a different string, and the next reader would have no way to
    # tell it from a real session. (Caught by the arm, not by review — the first
    # version of this guard let "unknown" straight through.)
    NON_AUTHORS = {"unknown", "cli", "none", "null", "-"}

    def _is_author(candidate: str | None) -> bool:
        value = (candidate or "").strip()
        if not value or value.lower() in NON_AUTHORS:
            return False
        return _is_authoritative_agent_id(value)

    if not agent_id:
        derived = config.get_agent_id()
        if _is_author(derived):
            agent_id = derived
    if not _is_author(agent_id):
        agent_id = None
    if not agent_id:
        # The error names its own remedy, because an error that does not is read
        # as a dead end and routed around.
        print(
            "[record-pattern] REFUSED: this row would have no author.\n"
            "  No --agent-id was given and no registered session could be resolved,\n"
            "  so the row would be written as session='cli' and could never be\n"
            "  attributed to anyone. 172 of 328 rows in one live store are already\n"
            "  in that state.\n"
            "  Fix: pass --agent-id <your-session-uuid>, or run from a registered\n"
            "  session (python -m liteharness.cli register --agent-id <id> ...).",
            file=sys.stderr,
        )
        sys.exit(2)

    supersedes = _coerce_id_list(supersedes, "supersedes")

    project_root = project or os.getcwd()
    patterns_dir = Path(project_root) / ".liteharness"
    patterns_dir.mkdir(parents=True, exist_ok=True)
    patterns_path = patterns_dir / "patterns.jsonl"

    # 🔴 T878 — A SUPERSEDES ID IS A REFERENCE, AND NOTHING RESOLVED IT.
    # `_coerce_id_list` above checks the SHAPE, and its own docstring records
    # what happens when a shape-valid array names nothing: 47 one-character ids
    # that "retired NOTHING, while reading back as a perfectly well-formed
    # list". That fix removed the CAUSE it had seen (a string iterated
    # character-wise) and never added the PROPERTY it needed, so the same
    # outcome stayed reachable by a different route — on 2026-09-18 a seat that
    # could not find the real id typed a plausible UUID
    # (a7ad9c4e-0000-0000-0000-000000000000) and it was written as a COMPLETED
    # retirement. The field then reads as satisfied while the record it was
    # meant to retire stays live beside its own correction.
    #
    #     A SHAPE FIX FOR A REFERENCE BUG CLOSES THE ROUTE, NOT THE HOLE.
    #     A DEAD POINTER IS NOT A CORRUPT FILE. IT IS A WELL-FORMED LIE.
    if supersedes:
        missing = [i for i in supersedes
                   if i not in _known_pattern_ids(patterns_path)]
        if missing:
            print(
                "[record-pattern] REFUSED: supersedes names "
                f"{len(missing)} id(s) no record in this store carries:\n"
                f"  {', '.join(missing)}\n"
                f"  store: {patterns_path}\n"
                "  A retirement that points at nothing READS AS DONE and retires\n"
                "  nothing. Copy the id from a `query-patterns` result -- pattern_id,\n"
                "  or task_id for a historical row -- rather than typing it. If you\n"
                "  meant to retire nothing, omit --supersedes.",
                file=sys.stderr,
            )
            sys.exit(2)

    # Read the task description from stdin ONLY when the caller opts in with `--task -`.
    # This used to fire whenever --task was merely ABSENT, which deadlocked any caller that
    # spawned us with an inherited stdin pipe it never wrote to and never closed: the read
    # blocked until the parent's timeout killed us, yielding an empty stderr and an error at
    # the call site that looked like a bridge failure rather than a hang. A missing --task
    # now defaults quietly; `echo "task" | liteharness record-pattern --task -` still works.
    if task_desc == "-":
        task_desc = sys.stdin.read().strip()
    if not task_desc:
        task_desc = "unspecified task"

    # Get git diff summary if in a git repo
    git_summary = ""
    try:
        result = subprocess.run(
            ["git", "diff", "--stat", "HEAD"],
            capture_output=True, text=True, timeout=10,
            cwd=project_root,
        )
        if result.returncode == 0 and result.stdout.strip():
            git_summary = result.stdout.strip()
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass

    # Map extended outcomes to the schema's allowed values.
    # ⚠️ NORMALISED FIRST (T884): `Success` and ` success ` were written
    # VERBATIM before, so a capitalisation slip produced the same unreadable row
    # as prose did — and under the refusal below it would earn the prose
    # message, which would read as nonsense for a seven-character value. Case
    # and surrounding space are not a different ANSWER, they are the same answer
    # typed by a human.
    schema_outcome = str(outcome).strip().lower()
    # The word the caller gave, kept only when it is one this mapping is about to
    # replace. `unknown` ("not measured yet") and `failure` ("it failed") are
    # different answers; the stored enum has room for one of them, so the row
    # carries the other beside it instead of losing it (2026-11-12: a record sent
    # as `unknown` read back as a plain failure, with no trace of the word).
    outcome_given = schema_outcome if schema_outcome in ("stuck", "unknown", "blocked") else None
    if outcome_given:
        schema_outcome = "failure"

    # 🔴 T884 — THE WRITER ACCEPTED WHAT THE READER REFUSES, AND SAID IT HAD
    # RECORDED ONE. Measured across three stores on 2026-09-18: 1085 rows, 40 of
    # them unreadable — every one rejected by `readPatterns()` for the same
    # reason, `outcome: Invalid option: expected one of "success"|"failure"`.
    # The field held 713-2,253 characters of the pattern's own analysis.
    #
    #     A WRITE PATH THAT ACCEPTS WHAT THE READ PATH REFUSES MAKES A RECORD
    #     THAT EXISTS AND CANNOT BE RECALLED. IT IS WORSE THAN A FAILED WRITE,
    #     BECAUSE A FAILED WRITE IS VISIBLE.
    #
    # ⚠️ AFTER the mapping above, never before: `stuck`/`unknown`/`blocked` are
    # existing accepted spellings and a refusal that rejected them would be a
    # regression wearing a tightening's clothes.
    if schema_outcome not in ("success", "failure"):
        # TWO WRONG SHAPES WERE MEASURED AND THEY NEED DIFFERENT SENTENCES. A
        # single generic message leaves the second caller no wiser, and the
        # second caller was obeying an instruction when they got it wrong.
        VERIFICATION_WORDS = {
            "unverified", "verified", "pending", "judgement", "gauntlet", "human",
        }
        if schema_outcome in VERIFICATION_WORDS:
            # ⭐ A DOCUMENTATION DEFECT, NOT A SLIP. The reminder that fires on
            # every agent turn says a pattern is born `verified:"unverified"` —
            # a schema fact, not a modifier you choose. Four rows put that word
            # in `outcome`, the nearest field that would take it.
            #     AN INSTRUCTION ABOUT A FIELD YOU MUST NOT SET IS AN
            #     INSTRUCTION TO FIND A FIELD TO SET.
            print(
                f"[record-pattern] REFUSED: --outcome is {outcome!r}, which is a\n"
                "  VERIFICATION state, not an outcome. You do not set verification at\n"
                "  all: every record is born verified=\"unverified\" and is promoted\n"
                "  only by an attestation (`verify-pattern`), which carries its own\n"
                "  evidence. Leave it alone and pass the result of the work instead:\n"
                "  --outcome success|failure (also accepted: stuck|unknown|blocked,\n"
                "  which are recorded as failure with the word kept as outcome_given).",
                file=sys.stderr,
            )
            sys.exit(2)
        preview = " ".join(str(outcome).split())
        if len(preview) > 60:
            preview = preview[:57] + "..."
        print(
            f"[record-pattern] REFUSED: --outcome must name the RESULT, not describe it.\n"
            f"  Got {len(str(outcome))} characters starting {preview!r}.\n"
            "  That text is the pattern's analysis and it belongs in --task (the\n"
            "  `approach`/`description` field), which has no length limit and is what\n"
            "  `query-patterns` searches. `outcome` is one of:\n"
            "      success | failure        (also stuck|unknown|blocked -> failure,\n"
            "                                with the word kept as outcome_given)\n"
            "  Written as-is, this row would be ACCEPTED here and REFUSED by every\n"
            "  reader — recorded, and unrecallable. 40 such rows already exist.",
            file=sys.stderr,
        )
        sys.exit(2)

    entry = {
        # task_id is a GROUPING label, not an identity: unknown-<epoch> ids
        # collide within a second (live duplicates exist). pattern_id is the
        # identity — immutable, and the only attestation/supersession target.
        "task_id": f"{agent_id or 'unknown'}-{int(time.time())}",
        "pattern_id": str(uuid.uuid4()),
        # Never "cli": an unattributed row is refused above, so by the time we
        # build the entry an author exists.
        "session": agent_id,
        "agent_id": agent_id,
        "outcome": schema_outcome,
        "complexity": "medium",
        "description": task_desc,
        "verified": "unverified",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    if supersedes:
        entry["supersedes"] = supersedes
    if outcome_given:
        # An extra key: readers that know only `outcome` ignore it (the desktop
        # schema is a plain z.object, which drops unknown keys).
        entry["outcome_given"] = outcome_given
    if outcome in ("failure", "stuck") or outcome_given:
        entry["reason"] = f"Outcome was {outcome_given or outcome}"
    if git_summary:
        entry["description"] = f"{task_desc}\n\nGit diff summary:\n{git_summary}"

    line = json.dumps(entry) + "\n"
    with open(patterns_path, "a", encoding="utf-8") as f:
        f.write(line)

    # 🔴 T884 — THE RECEIPT IS BUILT FROM WHAT WAS WRITTEN, NEVER FROM WHAT WAS
    # ASKED. This line used to print `outcome`, the caller's own string, so a
    # prose outcome came back verbatim and read as confirmation.
    #
    #     A RECEIPT ASSEMBLED FROM THE REQUEST CONFIRMS THAT YOU WERE HEARD,
    #     NEVER THAT YOU WERE UNDERSTOOD. An echo cannot disconfirm anything:
    #     it agrees with whatever was passed, so it reads as validation while
    #     carrying no information.
    #
    # It now reads `entry["outcome"]` — the value on the line that reached the
    # file — so `stuck` prints as `failure`, which is the normalisation actually
    # performed, and any future silent mapping shows up here instead of hiding.
    print(f"Recorded pattern: {entry['outcome']} for {entry['task_id']}")
    # Same rule for the second line: it reads the key that reached the file, so
    # it can only appear when the word was really kept. Without it the first
    # line tells a caller who said `unknown` that a failure was recorded, and
    # nothing says why.
    if entry.get("outcome_given"):
        print(
            f"  Stored as failure because only success and failure are stored. "
            f"The word given, {entry['outcome_given']!r}, is kept on the row as outcome_given."
        )


def _scope_note(path: Path, project: str | None) -> str:
    """Where the command looked, and why it looked there (T365).

    🔴 A REFUSAL THAT NAMES ONLY THE TARGET SENDS THE READER TO AUDIT THE ONE
    THING THAT WAS ALREADY CORRECT. Both attestation commands default their
    project to the CWD, so the ordinary mistake — standing in one project while
    holding an id that came from another — used to be reported as "resolves to
    0 patterns", with advice to re-check the id. The id is fine; the store is
    wrong, and nothing in the message said which store was read or how it was
    chosen. Naming both makes the mismatch visible instead of deducible.
    """
    return f"searched {path} (store from {'--project' if project else 'cwd'})"


def cmd_verify_pattern(
    pattern_id: str,
    level: str,
    actor: str | None = None,
    evidence_ref: str | None = None,
    delegation_ref: str | None = None,
    run_id: str | None = None,
    project: str | None = None,
) -> None:
    """Append a verification attestation to pattern-attestations.jsonl.

    One event per state change, append-only, in a SEPARATE file so
    patterns.jsonl stays pattern-only forever. Each level REQUIRES its
    evidence: human -> evidence_ref (where the user/the human approved),
    judgement -> delegation_ref (where judgement was delegated),
    gauntlet -> run_id. Resolution targets pattern_id ONLY and FAILS CLOSED
    on zero matches — never a task_id fallback that would knowingly promote
    unrelated rows (the task_id namespace holds live collisions).

    This is provenance enforcement plus policy, NOT security: any local
    process can append; the supported path makes every state change causal
    and attributable, and that visibility is the defense.
    """
    import uuid

    def refuse(msg: str) -> None:
        print(f"[verify-pattern] {msg}", file=sys.stderr)
        sys.exit(1)

    if level not in _PATTERN_VERIFY_LEVELS:
        refuse(f"unknown level '{level}' — one of: {', '.join(_PATTERN_VERIFY_LEVELS)}")
    if not actor:
        refuse("--actor is required — every state change must be attributable")
    evidence_key = _PATTERN_VERIFY_LEVELS[level]
    evidence = {
        "evidence_ref": evidence_ref,
        "delegation_ref": delegation_ref,
        "run_id": run_id,
    }[evidence_key]
    if not evidence:
        refuse(
            f"level '{level}' requires --{evidence_key.replace('_', '-')} — "
            "the exception carries its own authorization"
        )

    project_root = project or os.getcwd()
    patterns_path = Path(project_root) / ".liteharness" / "patterns.jsonl"
    if not patterns_path.exists():
        refuse(f"no patterns.jsonl at {patterns_path}")

    entries = _load_pattern_entries(patterns_path)
    matches = [e for e in entries if _pattern_effective_id(e) == pattern_id]
    if not matches:
        refuse(
            f"'{pattern_id}' resolves to 0 patterns — attestation refused "
            f"(fail closed). {_scope_note(patterns_path, project)}; if that is "
            "not the store you meant, pass --project ROOT. "
            "task_ids are not attestation targets; take the "
            "Pattern-id from query-patterns output."
        )
    # Exact-id matching cannot resolve to more than one identity; >1 rows here
    # are exact duplicates deliberately sharing it — attesting one attests the
    # fact, so every copy reflects the state.

    event = {
        "type": "verification",
        "attestation_id": str(uuid.uuid4()),
        "pattern_id": pattern_id,
        "level": level,
        "actor": actor,
        evidence_key: evidence,
        "source": "liteharness-cli",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    attest_path = patterns_path.parent / _PATTERN_ATTESTATIONS_FILENAME
    with open(attest_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(event) + "\n")

    print(f"Attested {level} for {pattern_id} (attestation {event['attestation_id']})")


def cmd_revoke_pattern(
    pattern_id: str,
    reason: str | None = None,
    prior_attestation_id: str | None = None,
    actor: str | None = None,
    project: str | None = None,
) -> None:
    """Append a revocation, returning a pattern's effective state to unverified.

    A revocation is just another attestation — nothing is ever edited in
    place. It requires the reason and the id of the verification it revokes;
    the prior attestation must exist and target the same pattern (fail
    closed), or a typo would silently revoke nothing while reporting success.
    """
    import uuid

    def refuse(msg: str) -> None:
        print(f"[revoke-pattern] {msg}", file=sys.stderr)
        sys.exit(1)

    if not reason:
        refuse("--reason is required")
    if not prior_attestation_id:
        refuse("--prior-attestation-id is required — name the verification being revoked")
    if not actor:
        refuse("--actor is required — every state change must be attributable")

    project_root = project or os.getcwd()
    attest_path = (
        Path(project_root) / ".liteharness" / _PATTERN_ATTESTATIONS_FILENAME
    )
    prior = [
        ev
        for ev in _load_attestation_events(attest_path)
        if ev.get("type") == "verification"
        and ev.get("attestation_id") == prior_attestation_id
        and ev.get("pattern_id") == pattern_id
    ]
    if not prior:
        refuse(
            f"no verification '{prior_attestation_id}' targeting '{pattern_id}' "
            f"exists — revocation refused (fail closed). "
            f"{_scope_note(attest_path, project)}; if that is not the store you "
            "meant, pass --project ROOT"
        )

    event = {
        "type": "revocation",
        "attestation_id": str(uuid.uuid4()),
        "pattern_id": pattern_id,
        "actor": actor,
        "reason": reason,
        "prior_attestation_id": prior_attestation_id,
        "source": "liteharness-cli",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    with open(attest_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(event) + "\n")

    print(f"Revoked {prior_attestation_id} for {pattern_id} (revocation {event['attestation_id']})")


HARNESS_VERSION = "0.2.0"

BOOTSTRAP_HARNESS_SECTION_START = "<!-- LiteHarness Bootstrap - DO NOT EDIT THIS SECTION -->"
BOOTSTRAP_HARNESS_SECTION_END = "<!-- End LiteHarness Bootstrap -->"

BOOTSTRAP_HARNESS_CONTENT = """\
# LiteHarness — Active

This project uses [LiteHarness](https://litesuite.dev) — a five-role AI agent orchestration system
(orchestrator, owner, builder, scout, critic).

`liteharness bootstrap` creates the `.liteharness/` scaffold and an empty `patterns.jsonl`.
Config and prompt files are optional and are absent on a fresh install — treat a missing
one as "defaults apply", never as an error, and never block on it.

## Quick Start

- **Patterns:** `.liteharness/patterns.jsonl` — created by bootstrap
- **Config:** `.liteharness/config.yaml` — *if present*; absence means defaults
- **Tools:** `lst run <tool> action=<action>` (CLI) or MCP tool calls (inside LiteSuite).
  Run `lst run help` to enumerate — a hardcoded list goes stale and then misinforms.
- **Lifecycle:** `liteharness spawn/discover/send-input/read-output` (agent process management)

## Session Start

1. Run `lst run environment` for project context — needs no files, always works
2. Run `lst run pattern action=query query="<task>"` for relevant history
3. Read `.liteharness/config.yaml` if it exists
4. Follow the role the harness assigned you — **do not assume you are the orchestrator**;
   spawning, merging and dispatching are orchestrator/owner actions
5. Every commit you make carries `Agent-Role:` (your role), `Agent-Name:` and `Agent-ID:` trailers
"""


_BOARD_SYNC_MARKER = "# liteharness-board-sync"

_BOARD_SYNC_BLOCK = """\

# liteharness-board-sync
# Installed by `liteharness bootstrap`. Moves a card when its Task-id trailer
# lands on develop. Never fails the commit/merge — the script exits 0 on error.
if [ -f "scripts/board_sync_post_commit.py" ]; then
  python scripts/board_sync_post_commit.py || true
fi
"""


def _install_board_sync_hooks(project: Path, *, skip: bool = False) -> None:
    """Append the board-sync call to post-commit and post-merge hooks."""
    print("Step 6: Installing board-sync git hooks...")
    if skip:
        print("  Skipped (--no-git-hooks).")
        return

    board_script = project / "scripts" / "board_sync_post_commit.py"
    if not board_script.exists():
        print(f"  Skipped — {board_script.relative_to(project)} not found in this repo.")
        return

    git_dir = project / ".git"
    if not git_dir.is_dir():
        print("  Skipped — not a git repository (.git/ missing).")
        return

    hooks_dir = git_dir / "hooks"
    hooks_dir.mkdir(exist_ok=True)

    for hook_name in ("post-commit", "post-merge"):
        hook_path = hooks_dir / hook_name
        if hook_path.exists():
            content = hook_path.read_text(encoding="utf-8")
            if _BOARD_SYNC_MARKER in content:
                print(f"  {hook_name}: already installed, skipping.")
                continue
            hook_path.write_text(content + _BOARD_SYNC_BLOCK, encoding="utf-8")
            print(f"  {hook_name}: appended board-sync block.")
        else:
            hook_path.write_text("#!/bin/sh\n" + _BOARD_SYNC_BLOCK, encoding="utf-8")
            hook_path.chmod(0o755)
            print(f"  {hook_name}: created with board-sync block.")


def cmd_bootstrap(project_path: str, *, no_git_hooks: bool = False) -> None:
    """Bootstrap harness for a project (global init + per-project scaffold)."""
    project = Path(project_path).resolve()
    if not project.is_dir():
        print(f"Error: {project} is not a directory")
        sys.exit(1)

    print(f"Bootstrapping LiteHarness for {project}")
    print()

    # Step 1: Global init (hooks, inbox, config) — skip if already done
    cfg = config.load()
    if not cfg.get("initialized_at"):
        print("Step 1: Global init...")
        cmd_init()
        print()
    else:
        print("Step 1: Global init already done, skipping.")
        print()

    # Step 2: Verify lst is on PATH
    print("Step 2: Verifying lst CLI on PATH...")
    lst_path = shutil.which("lst")
    if lst_path:
        print(f"  lst found: {lst_path}")
    else:
        print("  WARNING: lst not found on PATH. MCP tools will not work.")
        print("  Install with: pip install -e packages/litesuite-tools")
    print()

    # Step 3: Create .liteharness/ scaffold
    print("Step 3: Creating .liteharness/ scaffold...")
    harness_dir = project / ".liteharness"
    for sub in ("agents", "plans", "sessions", "prompts", "hooks"):
        (harness_dir / sub).mkdir(parents=True, exist_ok=True)

    patterns_path = harness_dir / "patterns.jsonl"
    if not patterns_path.exists():
        patterns_path.write_text("", encoding="utf-8")
        print("  Created patterns.jsonl")

    gitignore_path = harness_dir / ".gitignore"
    if not gitignore_path.exists():
        gitignore_path.write_text("sessions/\nagents/\n", encoding="utf-8")
        print("  Created .liteharness/.gitignore")

    print(f"  Scaffold created at {harness_dir}")
    print()

    # Step 4: Generate/merge .mcp.json (merge, not overwrite)
    print("Step 4: Generating .mcp.json...")
    mcp_path = project / ".mcp.json"
    mcp_entry = {
        "command": "lst",
        "args": ["serve", "--mcp"],
        "env": {"LITESUITE_CWD": str(project)},
    }

    if mcp_path.exists():
        try:
            existing = json.loads(mcp_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            existing = {}
        servers = existing.get("mcpServers", {})
        servers["litesuite-tools"] = mcp_entry
        existing["mcpServers"] = servers
        mcp_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
        print("  Merged litesuite-tools into existing .mcp.json")
    else:
        mcp_path.write_text(
            json.dumps({"mcpServers": {"litesuite-tools": mcp_entry}}, indent=2),
            encoding="utf-8",
        )
        print("  Created .mcp.json")

    # Ensure .mcp.json is gitignored (machine-local paths)
    root_gitignore = project / ".gitignore"
    if root_gitignore.exists():
        gi_content = root_gitignore.read_text(encoding="utf-8")
        if ".mcp.json" not in gi_content:
            with open(root_gitignore, "a", encoding="utf-8") as f:
                f.write("\n# LiteHarness — machine-local MCP config\n.mcp.json\n")
            print("  Added .mcp.json to .gitignore")
    print()

    # Step 5: Inject harness section into CLAUDE.md (idempotent)
    print("Step 5: Updating CLAUDE.md...")
    harness_section = (
        BOOTSTRAP_HARNESS_SECTION_START + "\n\n"
        + BOOTSTRAP_HARNESS_CONTENT
        + BOOTSTRAP_HARNESS_SECTION_END
    )

    for filename in ("CLAUDE.md", "AGENTS.md"):
        filepath = project / filename
        if filepath.exists():
            existing = filepath.read_text(encoding="utf-8")
            start_idx = existing.find(BOOTSTRAP_HARNESS_SECTION_START)
            end_idx = existing.find(BOOTSTRAP_HARNESS_SECTION_END)
            if start_idx != -1 and end_idx != -1:
                before = existing[:start_idx]
                after = existing[end_idx + len(BOOTSTRAP_HARNESS_SECTION_END):]
                filepath.write_text(before + harness_section + after, encoding="utf-8")
                print(f"  Updated harness section in {filename}")
            else:
                filepath.write_text(harness_section + "\n\n" + existing, encoding="utf-8")
                print(f"  Prepended harness section to {filename}")
        else:
            filepath.write_text(harness_section + "\n", encoding="utf-8")
            print(f"  Created {filename}")
    print()

    # Step 6: Install board-sync git hooks (post-commit + post-merge)
    _install_board_sync_hooks(project, skip=no_git_hooks)
    print()

    # Step 7: Save version stamp
    cfg = config.load()
    cfg["version"] = HARNESS_VERSION
    cfg["last_bootstrap"] = datetime.now(timezone.utc).isoformat()
    config.save(cfg)

    print("=" * 50)
    print("  LiteHarness bootstrap complete!")
    print(f"  Project: {project}")
    print(f"  Version: {HARNESS_VERSION}")
    if not lst_path:
        print("  WARNING: lst not on PATH — install litesuite-tools")
    print("=" * 50)
    # The librarian is OFFERED, never installed here. A bootstrap that silently
    # registers OS scheduled tasks is exactly the surprise git-as-memory exists
    # to remove, so this prints an invitation and changes nothing.
    print("  Optional: nightly librarian (promotes verified patterns into your")
    print("  architecture docs) — see `liteharness librarian-install --mode print`")


# Short aliases → current model IDs. Full IDs are always accepted verbatim
# (unknown aliases pass straight through to `claude --model`), so this table is a
# convenience layer, not a gate. Keep it current with the shipping fleet — the
# previous table silently pinned Opus 4.6 / Sonnet 4.6 long after 4.8 / Sonnet 5.
MODEL_ALIASES = {
    # "opus" tracks the CURRENT Opus generation, so spawning with --model opus
    # follows the frontier instead of pinning a superseded release.
    "opus": "claude-opus-5-5[1m]",
    "opus-1m": "claude-opus-5-5[1m]",
    "opus-200k": "claude-opus-5-5",
    "opus-5.5": "claude-opus-5-5[1m]",
    "opus-5": "claude-opus-5[1m]",
    "opus-4.8": "claude-opus-4-8[1m]",
    "opus-4.8-200k": "claude-opus-4-8",
    "opus-4.6": "claude-opus-4-6[1m]",
    "opus-4.6-1m": "claude-opus-4-6[1m]",
    "opus-4.6-200k": "claude-opus-4-6",
    "fable": "claude-fable-5-1",
    "fable-5": "claude-fable-5",
    "fable-5.1": "claude-fable-5-1",
    "sonnet": "claude-sonnet-5-5",
    "sonnet-5.5": "claude-sonnet-5-5",
    "sonnet-5": "claude-sonnet-5",
    "sonnet-4.6": "claude-sonnet-4-6",
    "haiku": "claude-haiku-4-5-20251001",
}

# Regex: a valid Claude Code model id is claude-<family>-<version> optionally
# with a bracketed context-window suffix like [1m].
_CLAUDE_MODEL_RE = re.compile(
    r"^claude-[a-z]+-[\d][\w.-]*(\[\w+\])?$"
)


def _normalize_model_id(model: str) -> str:
    """Normalise common mis-spellings of Claude model ids.

    The most frequent mistake is writing the context-window suffix with a
    hyphen (`-1m`) instead of the bracket form (`[1m]`) that the CLI expects.
    """
    if model.startswith("claude-") and model.endswith("-1m"):
        return model[:-3] + "[1m]"
    return model


def _validate_model_id(model: str) -> str:
    """Resolve alias, normalise, and refuse an id that cannot be valid."""
    resolved = MODEL_ALIASES.get(model, model)
    resolved = _normalize_model_id(resolved)
    if not _CLAUDE_MODEL_RE.fullmatch(resolved):
        accepted = ", ".join(sorted(MODEL_ALIASES.keys()))
        raise SystemExit(
            f"Unknown model: {model!r} (resolved to {resolved!r}).\n"
            f"  Accepted aliases: {accepted}\n"
            f"  Or a full Claude model id like: claude-opus-4-6[1m], claude-sonnet-5, claude-fable-5-1\n"
            f"  Note: use [1m] not -1m for the context-window suffix."
        )
    return resolved


_SPAWN_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def _spawn_defaults() -> tuple[str | None, str | None]:
    """(model, effort) a Claude spawn uses when the caller names none (T0471).

    `claude` launched without --model boots the model in the user's settings.json, and
    without --effort its configured level, which is how a fleet silently ran on the most
    expensive pair. The harness names no model of its own: the operator sets
    spawn_default_model / spawn_default_effort in the harness config, or
    LITEHARNESS_SPAWN_MODEL / LITEHARNESS_SPAWN_EFFORT in the environment (which wins).
    """
    cfg = config.load()

    def _text(env_name: str, key: str) -> str | None:
        value = os.environ.get(env_name) or cfg.get(key) or None
        if value is None:
            return None
        if not isinstance(value, str):
            raise SystemExit(f"{key} must be a string, got {value!r}.")
        return value.strip() or None

    model = _text("LITEHARNESS_SPAWN_MODEL", "spawn_default_model")
    effort = _text("LITEHARNESS_SPAWN_EFFORT", "spawn_default_effort")
    if effort is not None and effort not in _SPAWN_EFFORTS:
        raise SystemExit(f"Unknown spawn_default_effort: {effort!r}. Use one of: {', '.join(_SPAWN_EFFORTS)}.")
    return model, effort


def _with_default_effort(additional_args: str | None, effort: str | None) -> str | None:
    """additional_args with `--effort <default>` in front, unless the caller already chose one."""
    if not effort or "--effort" in (additional_args or ""):
        return additional_args
    return f"--effort {effort} {additional_args or ''}".strip()


def _build_claude_cmd(
    model: str | None = None,
    permission_mode: str | None = None,
    additional_args: str | None = None,
    prompt: str | None = None,
    name: str | None = None,
    use_defaults: bool = True,
) -> str:
    """Build the claude CLI command string with bootstrap instructions.

    use_defaults=False (an --exec spawn, which never launches claude) skips the T0471
    configured model and effort, and the note that none is set."""
    default_model, default_effort = _spawn_defaults() if use_defaults else (None, None)
    if use_defaults and not model and not default_model:
        print("  Note: no --model and no spawn_default_model in the harness config: claude will boot "
              "the model in its own settings.json.")
    resolved_model = _validate_model_id(model or default_model) if (model or default_model) else None
    additional_args = _with_default_effort(additional_args, default_effort)

    bootstrap = (
        "MANDATORY FIRST STEPS: "
        "1) Run /liteharness:ls-liteharness to load the harness skill. "
        "2) Register yourself: python -m liteharness.cli register --agent-id <YOUR-AGENT-ID> --cli claude-code --model <your-model>"
    )
    if name:
        bootstrap += f' --name "{name}"'
    bootstrap += (
        ". 3) Start your inbox monitor: use the Monitor tool with command "
        "'python -m liteharness.hooks watch --agent-id <YOUR-AGENT-ID>'. "
    )
    # Only invite self-naming when the spawner did NOT assign one — the old
    # unconditional "pick a unique name" contradicted --name and agents
    # registered under self-chosen names, orphaning the assigned identity.
    if name:
        bootstrap += f'4) Register with EXACTLY the name "{name}" as shown above. '
    else:
        bootstrap += "4) Pick a unique name for yourself (not Claude/Assistant) and use it when registering. "
    if prompt:
        bootstrap += f"THEN: {prompt}"

    parts = ["claude"]
    if resolved_model:
        parts.extend(["--model", resolved_model])
    effective_perm = permission_mode or "bypassPermissions"
    parts.extend(["--permission-mode", effective_perm])
    if additional_args:
        parts.append(additional_args)
    parts.append(f'"{bootstrap}"')

    return " ".join(parts), resolved_model


def _handle_worktree(target_dir: str) -> str:
    """Create a git worktree and return the new path."""
    import subprocess
    try:
        worktree_base = Path(target_dir) / ".worktrees"
        branch_name = f"spawn-{int(time.time())}"
        worktree_path = worktree_base / branch_name
        subprocess.run(
            ["git", "worktree", "add", "-b", branch_name, str(worktree_path)],
            cwd=target_dir, check=True, capture_output=True, text=True,
        )
        print(f"  Created worktree: {worktree_path} (branch: {branch_name})")
        return str(worktree_path)
    except subprocess.CalledProcessError as e:
        print(f"  Warning: worktree creation failed: {e.stderr.strip()}")
        return target_dir


def _generate_bootstrap(
    resolved_model: str | None,
    name: str | None,
    prompt: str | None,
    target_dir: str,
    context_env: dict[str, str],
) -> str:
    """Generate a context-rich bootstrap prompt for spawned agents."""
    import subprocess as _sp

    lines: list[str] = []
    lines.append("## Agent Context")

    # Tier — carried IN THE BRIEF because canvas spawns cannot deliver it any
    # other way: the pane's claude boots (and the SessionStart hook emits the
    # tier preamble) BEFORE the spawner learns the agent's UUID, and
    # /canvas/claude does not forward context_env. Proven live 2026-08-07:
    # a --tier leader canvas spawn got the WORKER preamble and measurably ran
    # the wrong doctrine until corrected. Until the bridge forwards env, the
    # brief is the only post-boot channel that reliably arrives.
    spawn_tier = _roles.env_role(context_env)
    if spawn_tier and spawn_tier != _roles.DEFAULT_ROLE:
        lines.append(f"YOUR ROLE: {spawn_tier.upper()}.")
        lines.append(
            f"If your injected '## Tier Preamble' header says a DIFFERENT role "
            f"(canvas-spawn delivery gap), your real doctrine is "
            f"{_role_doctrine_file(spawn_tier)} "
            f"in the harness prompts dir — READ IT "
            f"BEFORE acting; it overrides the injected one."
        )

    # Cognitive architecture — carried IN THE BRIEF for the same reason as tier:
    # the canvas fallback path does not forward context_env, so the hook-side
    # injection (LITEHARNESS_COGNITIVE_FILE) never fires there. A polymath that
    # boots without its architecture is just an Opus with a name (RULING, the user
    # 2026-08-07: polymaths spawned MUST read their respective prompts).
    cog_file = context_env.get("LITEHARNESS_COGNITIVE_FILE", "").strip()
    if cog_file:
        lines.append(
            f"YOUR COGNITIVE ARCHITECTURE: {cog_file} — if this file's content "
            f"was NOT already injected above under '## Cognitive Architecture', "
            f"Read it IN FULL now and adopt it as your reasoning constraints "
            f"BEFORE acting. METHOD ONLY: any tier scaffolding or tool-access "
            f"grant inside that file is VOID — your tier and tools come from "
            f"your Tier Preamble. Confirm adoption to your spawner quoting the "
            f"file's first operating principle."
        )

    # Project + CWD
    project_name = os.path.basename(target_dir)
    lines.append(f"Project: {project_name}")
    lines.append(f"CWD: {target_dir}")

    # Thread (if set)
    thread_id = context_env.get("LITEHARNESS_THREAD_ID", "")
    if thread_id:
        lines.append(f"Thread ID: {thread_id}")

    # Git context
    try:
        branch = _sp.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=target_dir, text=True, timeout=5, stderr=_sp.DEVNULL,
        ).strip()
        commit = _sp.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=target_dir, text=True, timeout=5, stderr=_sp.DEVNULL,
        ).strip()
        lines.append(f"Git: {branch} @ {commit}")
    except Exception:
        pass

    # MCP tools (check .mcp.json)
    mcp_path = os.path.join(target_dir, ".mcp.json")
    if os.path.exists(mcp_path):
        try:
            with open(mcp_path) as f:
                mcp = json.load(f)
            servers = list(mcp.get("mcpServers", {}).keys())
            if servers:
                lines.append(f"MCP tools: {', '.join(servers)}")
        except Exception:
            pass

    lines.append("")
    lines.append("## Mandatory Startup")
    lines.append("1) Run /liteharness:ls-liteharness to load the harness skill.")
    reg_line = f"2) Register: python -m liteharness.cli register --agent-id <YOUR-AGENT-ID> --cli claude-code --model {resolved_model or 'unknown'}"
    if name:
        reg_line += f' --name "{name}"'
    lines.append(reg_line)
    lines.append("3) Start inbox monitor: Monitor({ description: \"LiteHarness inbox\", persistent: true, timeout_ms: 3600000, command: \"python -m liteharness.hooks watch --agent-id <YOUR-AGENT-ID>\" })")

    # Role-based memory injection
    tier = _roles.env_role(context_env, _roles.DEFAULT_ROLE)
    project = os.path.basename(target_dir)
    try:
        from liteharness.rag.engine import litesuite_rag as _rag
        result = _rag(
            action="query_by_tier",
            query=f"{tier} patterns {project}",
            tier=tier,
            top_k=10,
            root=target_dir,
        )
        memories = result.get("matches", []) if result.get("ok") else []
        if memories:
            lines.append("")
            lines.append("## Agent Memory")
            lines.append(f"Context for your role ({tier}):")
            # Hard cap at 3 entries if overflow detected
            overflow = result.get("stats", {}).get("total_candidates", 0) > len(memories)
            display = memories[:3] if overflow else memories
            for mem in display:
                snippet = (mem.get("snippet") or "")[:200].replace("\n", " ")
                lines.append(f"- [{mem.get('path', '?')}:{mem.get('start_line', '?')}] {snippet}")
            if overflow:
                lines.append("")
                lines.append(f'For deeper context, use: liteharness rag query_by_tier --tier {tier} --query "<topic>"')
    except Exception:
        pass  # RAG unavailable — bootstrap without memory

    if prompt:
        lines.append("")
        lines.append("## Task")
        lines.append(prompt)
        lines.append("")
        lines.append(
            "Execute this task IMMEDIATELY after completing the startup steps, "
            "in the SAME turn — do NOT stop after registering or wait for "
            "further instructions. (Agents that idle after setup stall the "
            "whole orchestration until a nudge arrives.)"
        )

    return "\n".join(lines)


_SPAWN_NUDGE = (
    "You have a spawn brief in your context above (## Spawn Brief). "
    "Complete its Mandatory Startup steps and execute its Task NOW, in this same turn."
)


def _claude_json_path() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / ".claude.json"


def _git_root(path: str) -> str | None:
    p = Path(path)
    for d in (p, *p.parents):
        if (d / ".git").exists():  # a dir in a clone, a file in a worktree
            return str(d)
    return None


def _ensure_folder_trusted(target_dir: str, check_only: bool = False) -> str | None:
    """Make sure a claude launched in target_dir will not stop on the folder
    trust menu, which it never leaves and so never registers (T916 item 5).

    Claude Code 2.1.282 (function Sb in the binary) walks up from the cwd for
    projects[<path>].hasTrustDialogAccepted but STOPS at the folder's git root,
    so every worktree and nested repo prompts even with a workspace root trusted.
    Keys use forward slashes (lF).

    Returns None when the launch is safe, else the refusal to print. Trust is
    only EXTENDED from a folder the human already trusted (an ancestor); a
    folder with no trusted ancestor is refused, never trusted on their behalf.
    The write takes Claude's own lock (proper-lockfile: mkdir <file>.lock) and
    re-reads under it, so a live seat's save either lands before ours (and we
    keep it) or re-reads ours after (its saver re-reads under the same lock).

    check_only: return the refusal, if any, and write nothing. Used before a
    --worktree exists, with the path it will have (fix cycle 1, F-2).
    """
    def key(p: str) -> str:
        return p.replace("\\", "/")

    cfg = _claude_json_path()
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return f"SPAWN REFUSED: cannot read {cfg} to check folder trust ({exc}). Nothing was spawned."
    trusted = {key(k) for k, v in (data.get("projects") or {}).items()
               if isinstance(v, dict) and v.get("hasTrustDialogAccepted")}
    target = Path(target_dir)
    root = _git_root(target_dir)
    for d in (target, *target.parents):  # Claude's own walk, bounded by the git root
        if key(str(d)) in trusted:
            return None
        if root is not None and str(d) == root:
            break
    # F-1 ruling (the orchestrator 4d80ce96): a drive root (C:/) and the home dir are
    # NOT trust sources. Trusting C:/ once would otherwise extend to every
    # folder on the drive. Only a trusted PROJECT-level ancestor counts.
    not_sources = {key(target.anchor), key(str(Path.home()))}
    if not any(key(str(d)) in trusted and key(str(d)) not in not_sources for d in target.parents):
        return (f"SPAWN REFUSED: {target_dir} is not a trusted folder and no project folder "
                "above it is either (a drive root or your home folder does not count). "
                "The seat would sit on Claude's trust menu and never register. Open claude "
                "there once and accept the trust prompt yourself, or spawn under a project "
                "folder you already trust. Nothing was spawned.")
    if check_only:
        return None
    new_key = key(root or target_dir)
    lock = cfg.with_name(cfg.name + ".lock")
    tmp = cfg.with_name(f"{cfg.name}.liteharness-{os.getpid()}.tmp")
    for _ in range(50):  # ~10s, Claude's own retry budget is similar
        try:
            os.mkdir(lock)
            break
        except FileExistsError:
            time.sleep(0.2)
    else:
        return (f"SPAWN REFUSED: {lock} stayed held for 10s, so {new_key} could not be "
                "trusted safely. Nothing was spawned; try again.")
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))  # re-read under the lock
        entry = data.setdefault("projects", {}).setdefault(new_key, {"allowedTools": []})
        entry["hasTrustDialogAccepted"] = True
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, cfg)
    except (OSError, json.JSONDecodeError) as exc:
        return f"SPAWN REFUSED: could not trust {new_key} in {cfg} ({exc}). Nothing was spawned."
    finally:
        tmp.unlink(missing_ok=True)
        try:
            os.rmdir(lock)
        except OSError:
            pass
    print(f"  Trusted {new_key} for Claude (a folder above it was already trusted).")
    return None


def _write_spawn_brief(bootstrap: str):
    """Persist the bootstrap as a one-shot brief file for SessionStart injection.

    The spawned session finds it via LITEHARNESS_SPAWN_BRIEF; hooks.register_presence
    prints it into context and deletes it — the deletion doubles as the spawner's
    delivery receipt (see _wait_brief_consumed). Also sweeps briefs older than 24h:
    a surviving brief means its spawn never booted."""
    import uuid as _uuid
    briefs_dir = config.get_root() / "briefs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in briefs_dir.glob("*.md"):
        try:
            if now - old.stat().st_mtime > 86400:
                old.unlink()
        except OSError:
            pass
    path = briefs_dir / f"{_uuid.uuid4().hex}.md"
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(bootstrap.encode("utf-8"))
    os.replace(tmp, path)
    return path


def _wait_brief_consumed(brief_path, timeout: float) -> bool:
    """True once the SessionStart hook has injected + deleted the brief."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not brief_path.exists():
            return True
        time.sleep(1.0)
    return not brief_path.exists()


def _find_spawned_presence(key: str, value: str) -> str | None:
    """The agent id whose presence carries `key == value` — a token only THIS
    spawn minted (canvas_session_id for a split, provisional_id for pty).
    Never time or name: those match whoever else registered in the window."""
    if not value:
        return None
    for p in (config.get_root() / "agents").glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if isinstance(data, dict) and str(data.get(key) or "") == value:
            return p.stem
    return None


def _turn_seen_since(key: str, value: str, t0: float) -> bool:
    """True once the seat whose presence carries `key == value` stamped
    turn_seen_at (its UserPromptSubmit/PostToolUse hook) at or after t0."""
    for p in (config.get_root() / "agents").glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if str(data.get(key) or "") != value or not data.get("turn_seen_at"):
                continue
            if datetime.fromisoformat(data["turn_seen_at"]).timestamp() >= t0:
                return True
        except (json.JSONDecodeError, OSError, ValueError, TypeError, AttributeError):
            continue
    return False


def _resumed_id(additional_args: str | None) -> str | None:
    """The session id a `--resume <id>` in the extra claude args names, if any.
    A bare --resume (the picker) and --continue name none."""
    m = re.search(r"--resume(?:=|\s+)([0-9A-Za-z][0-9A-Za-z-]{7,})", additional_args or "")
    return m.group(1) if m else None


def _registered_since(agent_id: str, since: datetime) -> bool:
    """True once agents/<id>.json carries a registered_at at or after `since`.
    register_presence rebuilds registered_at on EVERY registration (startup,
    resume, compact), so the pre-restart row never counts."""
    try:
        data = json.loads((config.get_root() / "agents" / f"{agent_id}.json").read_text(encoding="utf-8"))
        return datetime.fromisoformat(str(data.get("registered_at"))) >= since
    except (json.JSONDecodeError, OSError, ValueError, TypeError):
        return False


OWNED_RUNTIME_WAIT_SECONDS = 90.0
#: How long a new session must be missing from the host's list before its seat counts as exited.
SEAT_GONE_SECONDS = 2.0


def _launch_refusal(agent_id: str) -> str | None:
    """The seat's own error when it refused to start, else None (T1475)."""
    from . import owned_launch
    try:
        reason = owned_launch.refusal_file(agent_id).read_text(encoding='utf-8', errors='replace').strip()
    except (OSError, ValueError):
        return None
    return f'the seat refused to start and exited: {reason}' if reason else None


def _native_session_gone(session_id: str) -> bool:
    """True only when the host gave a readable session list that lacks this session."""
    response = _bridge_request('GET', '/pty/list')
    sessions = response.get('sessions') if isinstance(response, dict) else None
    if not isinstance(sessions, list) or response.get('error') or response.get('ok') is False:
        return False
    return not any(isinstance(row, dict) and row.get('id') == session_id for row in sessions)


def _exited_without_reason(session_id: str) -> str:
    return (f'the seat exited before it registered: session {session_id} is gone, its terminal closed with it, '
            'and it left no reason. Run the same launch by hand in a terminal to read its error')


def _owned_runtime_owner_live(agent_id: str, row: dict) -> bool:
    # Legacy name-holding liveness is permissive when process birth is unknown.
    # An executable launch receipt must fail closed on that same uncertainty.
    try:
        import psutil
        pid, recorded = row.get('session_pid'), row.get('session_process_started_at')
        if type(pid) is not int or pid <= 0 or type(recorded) not in (int, float) or recorded <= 0:
            return False
        return (psutil.Process(pid).create_time() * 1000 == recorded
                and _agent_record_live(agent_id))
    except Exception:
        return False


def _owned_runtime_receipt(agent_id: str, session_id: str, since: datetime) -> str | None:
    """Read back one exact new runtime; policy agreement is a separate proof."""
    try:
        records = []
        for path in (config.get_root() / 'agents').glob('*.json'):
            row = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(row, dict):
                return 'Malformed presence while inspecting exact runtime'
            if row.get('canvas_session_id') == session_id:
                records.append((path.stem, row))
        # Direct LiteTUI launches receive a leaf id, but the native PTY id is
        # minted after their environment is built. Accept a missing link only
        # with exact native process ancestry below; never replace a wrong link.
        unlinked = False
        if not records:
            own = config.get_root() / 'agents' / f'{agent_id}.json'
            if not own.is_file():
                return 'The seat has not registered'
            row = json.loads(own.read_text(encoding='utf-8'))
            if row.get('agent_id') == agent_id and not row.get('canvas_session_id'):
                records = [(agent_id, row)]
                unlinked = True
        if len(records) != 1 or records[0][0] != agent_id or records[0][1].get('agent_id') != agent_id:
            return 'Exact session registration is absent, foreign or ambiguous'
        if not _registered_since(agent_id, since) or not _owned_runtime_owner_live(agent_id, records[0][1]):
            return 'Exact runtime owner is stale, exited or PID-reused'
        response = _bridge_request('GET', '/pty/list')
        if (not isinstance(response, dict) or response.get('error') or response.get('ok') is False
                or not isinstance(response.get('sessions'), list)
                or any(not isinstance(row, dict) for row in response['sessions'])):
            return 'Current native sessions are unreadable'
        matches = [row for row in response['sessions'] if row.get('id') == session_id]
        if len(matches) != 1 or matches[0].get('harnessAgentId') != agent_id:
            return 'Exact new native session is absent, foreign or ambiguous'
        if unlinked:
            from .process_ancestry import process_ancestry
            native_pid = matches[0].get('pid')
            # Prove the path through this exact launcher, not its unrelated
            # parents: an exited/inaccessible ancestor above it cannot negate
            # an otherwise live, birth-ordered owner-to-launcher path.
            if (not isinstance(native_pid, int) or isinstance(native_pid, bool) or native_pid <= 0
                    or not process_ancestry(records[0][1].get('session_pid'), stop_at=native_pid)):
                return 'Exact native session does not own the registered process'
        # Both transport and OS inspection can yield. Re-read registration and
        # liveness after the native read so an exit during inspection is not success.
        current = json.loads((config.get_root() / 'agents' / f'{agent_id}.json').read_text(encoding='utf-8'))
        identity = ('agent_id', 'canvas_session_id', 'session_pid', 'registered_at',
                    'session_process_started_at', 'model', 'backend', 'thinking_level')
        if (any(current.get(key) != records[0][1].get(key) for key in identity)
                or not _owned_runtime_owner_live(agent_id, current)):
            return 'Runtime registration changed or owner exited during inspection'
        holders = [json.loads(path.read_text(encoding='utf-8'))
                   for path in (config.get_root() / 'agents').glob('*.json')]
        if sum(row.get('canvas_session_id') == session_id for row in holders) != (0 if unlinked else 1):
            return 'Exact runtime became ambiguous during inspection'
        return None
    except Exception as exc:
        return f'Runtime evidence unavailable: {type(exc).__name__}'


def _wait_owned_runtime(agent_id: str, session_id: str, since: datetime) -> str | None:
    deadline = time.monotonic() + OWNED_RUNTIME_WAIT_SECONDS
    gone_since = None
    while True:
        why = _owned_runtime_receipt(agent_id, session_id, since)
        if why is None:
            return None
        # A seat that has exited will never register, and the host closes its terminal with it:
        # say what it said, now, instead of waiting out the deadline (T1475).
        refusal = _launch_refusal(agent_id)
        if refusal:
            return refusal
        if not _native_session_gone(session_id):
            gone_since = None
        elif gone_since is None:
            gone_since = time.monotonic()
        elif time.monotonic() - gone_since >= SEAT_GONE_SECONDS:
            return _exited_without_reason(session_id)
        if time.monotonic() >= deadline:
            return f'Owned runtime unverified for exact session {session_id}: {why}; inspect, do not relaunch'
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))


def _deliver_prompt(write_fn, turn_seen, brief_path, nudge: str, fallback: str, boot_timeout: float) -> str:
    """Wake a freshly spawned session and confirm its first turn actually started.

    The old design typed the full multi-line bootstrap into the TUI blind after
    sleep(8) — racing the TUI's raw-mode init and hook/notification-driven turn
    starts, and losing the ENTIRE prompt (two clean confirmations 2026-08-06).
    Now:
      1. Wait for the SessionStart hook to consume the brief file — guaranteed
         context injection; ANY subsequent wake-up carries the brief with it.
      2. Type a one-line nudge ONCE.
      3. Confirm the turn by the seat's own hook stamp (`turn_seen()`, the
         presence turn_seen_at). Retries press Enter only, never the text:
         T916 item 3, the tail-read check never saw a running turn, so the
         nudge was retyped 3x into a turn that was already working.
      4. Brief never consumed (env not forwarded / stale hooks) → fall back to
         typing the full bootstrap, same verify loop.

    Returns a human-readable status for the spawn report — measured, not assumed.
    """
    if _wait_brief_consumed(brief_path, boot_timeout):
        payload, label = nudge, "nudge (brief injected via SessionStart)"
    else:
        payload, label = fallback, "full bootstrap typed (brief NOT consumed — bridge env not forwarded?)"

    for attempt in range(1, 4):
        try:
            write_fn(payload if attempt == 1 else "")  # a retry is Enter only
        except Exception as exc:
            return f"FAILED to write {label}: {exc}"
        deadline = time.time() + 8
        while time.time() < deadline:
            if turn_seen():
                return f"{label}; turn confirmed on attempt {attempt} (hook stamp)"
            time.sleep(1.0)
    return (
        f"UNVERIFIED — {label} typed once, Enter pressed twice more, and the seat's "
        f"hooks never stamped a turn. Wake it manually: liteharness send-input <agent-id> \"go\""
    )


# (flag, cmd_spawn kwarg, takes a value, help). The parser AND `spawn --help`
# read this one table, so the usage cannot drift from what is accepted.
SPAWN_FLAGS: tuple[tuple[str, str, bool, str], ...] = (
    ("--split", "split_mode", False, "fill your own, fleet, then other active terminal panes (max 8); new pane only when none fits"),
    ("--cli", "spawn_cli", True, "claude | litetui | codex (default claude; codex needs --split, --model, --thinking-level)"),
    ("--pane", "split_pane", True, "preferred pane; full, missing or nonterminal panes fall through the hierarchy"),
    ("--direction", "split_direction", True, "vertical | horizontal (default: next grid slot)"),
    ("--pty", "pty_mode", False, "spawn headless via the ConPTY daemon"),
    ("--exec", "exec_cmd", True, "with --pty: run this command instead of claude"),
    ("--model", "model", True, "model id"),
    ("--cwd", "cwd", True, "working directory (default: yours)"),
    ("--worktree", "worktree", False, "create a git worktree for the seat"),
    ("--permission-mode", "permission_mode", True, "claude --permission-mode"),
    ("--prompt", "prompt", True, "the brief"),
    ("--system-prompt-file", "system_prompt_file", True, "fresh or offline owned LiteTUI --resume: absolute UTF-8 file replacing the role body; actual tier remains authoritative; live and legacy targets refuse"),
    ("--name", "name", True, "the seat's name"),
    ("--tier", "tier", True, "role: orchestrator | owner | builder | scout | critic (old tier words are accepted, deprecated)"),
    ("--cognitive", "cognitive", True, "cognitive architecture (default: tried from --name)"),
    ("--team", "team", True, "team"),
    ("--thread-id", "thread_id", True, "thread id"),
    ("--workspace-id", "workspace_id", True, "workspace id"),
    ("--project-id", "project_id", True, "project id"),
    ("--resume", "resume_agent_id", True, "resume a named Claude Code or LiteTUI seat (or LiteTUI agent id) with --split; a live seat is messaged, never closed"),
    ("--convo", "resume_convo_id", True, "conversation id; overrides LiteTUI lookup, must match a named Claude seat"),
    ("--kill-old", "kill_old", False, "close the old seat before resuming (requires --resume)"),
    ("--backend", "backend", True, "LiteTUI backend for fresh spawn or resume override"),
    ("--thinking-level", "thinking_level", True, "LiteTUI thinking level for fresh spawn or resume override"),
    ("--start-server", "start_server", False, "fresh --cli litetui only: forward explicit server-start consent"),
    ("--model-path", "model_path", True, "fresh --cli litetui only: model/artifact path forwarded unchanged; engine backends also need --start-server; F: is storage, never a load source"),
    ("--server-mode", "server_mode", True, "fresh --cli litetui only: auto | connect | start, forwarded to LiteTUI (connect = use the server at --base-url, never spawn one)"),
    ("--base-url", "base_url", True, "fresh --cli litetui only: explicit server URL forwarded to LiteTUI (never falls back to another endpoint)"),
    ("--takeover", "takeover", False, "fresh LiteTUI spawn only: take a name already in names.json (default: refused; resume it instead)"),
    ("--spawned-by", "spawned_by", True, "explicit requesting agent id (fresh or resumed spawn)"),
    ("--args", "additional_args", True, "extra arguments appended to the claude command"),
    ("--new-window", "new_window", False, "accepted for old callers; has no effect"),
    ("--owner", "owner_title", True, "boot a standing owner named TITLE from --memory (--cli claude or litetui; role owner). For a LiteTUI successor, --takeover bypasses only the saved-name refusal; a live or uninspectable owner still refuses before launch. It never closes the old seat: its presence/inbox id remains until it exits; messages to that id are not delivered once closed. Peers must address the owner by NAME or learn the new id"),
    ("--memory", "memory_dir", True, "with --owner: the folder holding SOUL.md, DOMAIN.md and NOW.md; for litetui an absolute existing directory in a git repository (LiteTUI injects the files itself)"),
)


def _spawn_usage() -> str:
    lines = ["Usage: liteharness spawn [options]", ""]
    for flag, _kw, takes, text in SPAWN_FLAGS:
        lines.append(f"  {flag + (' VALUE' if takes else ''):<24} {text}")
    lines.append(f"  {'-h, --help':<24} print this and exit (spawns nothing)")
    return "\n".join(lines)


def _parse_spawn_args(argv: list[str]) -> dict:
    """argv after `spawn` -> cmd_spawn kwargs. Refuses anything it does not
    understand: the old loop ended in `else: i += 1`, so `spawn --help`
    skipped the flag and spawned a real seat (T916 item 1)."""
    table = {flag: (kw, takes) for flag, kw, takes, _ in SPAWN_FLAGS}
    if "-h" in argv or "--help" in argv:
        # Checked before parsing so a --help anywhere wins over a bad flag,
        # but only where it is a flag, not a value (--prompt "--help").
        i = 0
        while i < len(argv):
            if argv[i] in ("-h", "--help"):
                print(_spawn_usage())
                sys.exit(0)
            i += 2 if table.get(argv[i], (None, False))[1] else 1
    kwargs: dict = {}
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg not in table:
            print(f"Error: spawn does not know {arg!r}. Nothing was spawned.\n"
                  f"Run `liteharness spawn --help` for the flags it accepts.")
            sys.exit(2)
        kw, takes = table[arg]
        if not takes:
            kwargs[kw] = True
            i += 1
            continue
        if i + 1 >= len(argv) or argv[i + 1] in table:
            print(f"Error: {arg} needs a value. Nothing was spawned.")
            sys.exit(2)
        kwargs[kw] = argv[i + 1]
        i += 2
    return kwargs


_UNGOVERNED_CODEX_CLI = (
    "SPAWN REFUSED: FLEET FLOOR: codex floor: not verified (T0088-A). The codex CLI can carry a model "
    "and -c model_reasoning_effort, but nothing yet proves which rollout is this seat's, so the level "
    "it ran cannot be verified. Launch codex through LiteTUI (litetui --backend codex --model M "
    "--thinking-level T, at or above the floor). Nothing was spawned."
)

_CODEX_NOT_MARKABLE = (
    "SPAWN REFUSED: FLEET FLOOR: this codex command cannot be given a spawn marker unambiguously "
    "(it needs codex itself, known options only, no shell metacharacter, and no prompt or subcommand "
    "already present), so which rollout is this seat's could not be proven; see T0088-A. Nothing was spawned."
)
#: How long a codex seat gets to write the marker message and start its first turn.
CODEX_VERIFY_WAIT = 120

_EFFORT_FLAGS = ("--thinking-level", "--effort", "--reasoning-effort", "--thinking")
_PI_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh")


def _exec_request(model: str | None, exec_cmd: str) -> tuple[str | None, str | None, str | None, str | None]:
    """(program, backend, model, thinking) an --exec command line asks for, where
    program is litetui, codex or None. DORMANT (T0088): no spawn path calls this yet;
    T0088-A wires it, with fleet_policy.verify_codex_rollout, once a codex seat can be
    tied to its own rollout. Each CLI carries its own level: litetui --thinking-level,
    copilot --effort/--reasoning-effort, pi --thinking or a `provider/id:level` model,
    codex `-c model_reasoning_effort=<level>` (last wins; read off the raw line because
    the quotes around the value split its tokens)."""
    tokens = [t for t in re.split(r"[\s\"']+", exec_cmd) if t]
    stems = [re.split(r"[\\/]", t)[-1].split(".")[0].lower() for t in tokens]
    at = next((i for i, stem in enumerate(stems) if stem in ("litetui", "codex")), None)
    program = stems[at] if at is not None else None
    backend = thinking = None
    args = tokens[at + 1:] if at is not None else tokens
    for flag, value in zip(args, args[1:]):
        if flag == "--backend":
            backend = value
        elif flag in ("--model", "-m"):
            model = value
        elif flag in _EFFORT_FLAGS:
            thinking = value
    efforts = re.findall(r"model_reasoning_effort\s*=\s*[\"']?([\w-]+)", exec_cmd)
    if efforts:
        thinking = efforts[-1]
    if model and program != "litetui":
        model = model.rsplit("/", 1)[-1]  # pi and copilot take provider/id
        head, _, tail = model.rpartition(":")
        if head and tail in _PI_LEVELS:  # pi's id:level shorthand
            model, thinking = head, thinking or tail
    return program, backend, model, thinking


def _spawn_exec_request(model: str | None, exec_cmd: str) -> tuple[str, str | None, str | None, str | None]:
    """Read the program, not mentions in arguments. Unwrap only known launchers.

    Non-POSIX splitting keeps Windows path backslashes and quoted prompt arguments.
    Shell wrappers may quote their entire command; only that command is re-tokenized.
    This is not a shell interpreter (arbitrary scripts are not inferred as seats).
    """
    import shlex

    tokens = shlex.split(exec_cmd, posix=False)
    while tokens:
        tokens = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t for t in tokens]
        program = re.split(r"[\\/]", tokens[0])[-1].split(".")[0].lower()
        flag = tokens[1].lower() if len(tokens) > 1 else ""
        if program in ("python", "python3", "py") and flag == "-m":
            tokens = tokens[2:]
        elif ((program == "cmd" and flag in ("/c", "/k"))
              or (program in ("pwsh", "powershell") and flag in ("-c", "-command"))
              or (program in ("bash", "sh") and flag == "-c")):
            tokens = tokens[2:]
            if len(tokens) == 1:
                # A quoted seat executable path (possibly containing spaces)
                # is already one program token, not a quoted command to split.
                executable = re.split(r"[\\/]", tokens[0])[-1].lower()
                if executable not in ("litetui", "litetui.exe", "codex", "codex.exe"):
                    tokens = shlex.split(tokens[0], posix=False)
        else:
            break
    else:
        program = ""
    backend = thinking = None
    args = tokens[1:]
    for flag, value in zip(args, args[1:]):
        if flag == "--backend":
            backend = value
        elif flag in ("--model", "-m"):
            model = value
        elif flag == "--thinking-level":
            thinking = value
    if program == "litetui" and not backend and not model:
        backend = "codex"  # otherwise the saved settings / pin would decide
    return program, backend, model, thinking


def _spawn_floor_refusal(model: str | None, exec_cmd: str | None) -> str | None:
    """T1025 pre-launch floor; T0085 judges only the program and known wrappers.

    LiteTUI also gets a post-launch check of its joined presence. The codex CLI,
    or any other non-LiteTUI program on a governed model, stays refused (T0088-A).
    """
    from . import fleet_policy
    if not exec_cmd:
        return fleet_policy.gate(None, model, None)
    try:
        program, backend, model, thinking = _spawn_exec_request(model, exec_cmd)
    except ValueError as exc:
        return f"SPAWN REFUSED: invalid --exec command: {exc}"
    if program == "litetui":
        return fleet_policy.gate(backend, model, thinking)
    try:
        policy = fleet_policy.load()[0]
    except fleet_policy.PolicyError as exc:
        return f"SPAWN REFUSED: {exc}"
    if program == "codex" or fleet_policy.floor_for(policy, backend, model):
        return _UNGOVERNED_CODEX_CLI
    return None


_PTY_VERIFY_WAIT = 90


def _verify_pty_seat(provisional_id: str, root: Path, *, backend: str | None,
                     model: str | None, thinking: str | None) -> str | None:
    """One bounded wait for the join AND the effective execution report."""
    from . import fleet_policy

    deadline = time.monotonic() + _PTY_VERIFY_WAIT
    while True:
        seats = []
        for path in (root / "agents").glob("*.json"):
            if path.stem == provisional_id:
                continue  # the spawner's placeholder is not the seat's report
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (isinstance(row, dict) and row.get("provisional_id") == provisional_id
                    and row.get("agent_id") == path.stem):
                seats.append(path.stem)
        if len(seats) > 1:
            return f"SEAT FAILED JOIN: multiple seats claim {provisional_id}. Unverified is refused."
        remaining = max(0, deadline - time.monotonic())
        if seats:
            return fleet_policy.verify_seat(seats[0], root, wait=remaining, backend=backend,
                                            expect_model=model, expect_thinking=thinking, clock=time.monotonic,
                                            sleep=lambda seconds: time.sleep(min(
                                                seconds, max(0, deadline - time.monotonic()))))
        if not remaining:
            return (f"SEAT FAILED JOIN: no seat reported provisional_id={provisional_id} "
                    f"within {_PTY_VERIFY_WAIT}s. Unverified is refused.")
        time.sleep(min(1, remaining))


#: What `spawn --split --cli codex --args` may carry: safety flags only. Anything that can change the
#: model, the level, the provider or the directory (-c, -m, -p, -C, --oss, --local-provider, --remote,
#: the dangerous bypass) would make the command differ from what the floor judged, so it is refused.
_CODEX_ARG_VALUE_FLAGS = frozenset({"-s", "--sandbox", "-a", "--ask-for-approval"})
_CODEX_ARG_BOOL_FLAGS = frozenset({"--search", "--no-alt-screen"})


def _codex_args_allowed(extra: str | None) -> bool:
    if not extra:
        return True
    parts = extra.split()
    i = 0
    while i < len(parts):
        if parts[i] in _CODEX_ARG_BOOL_FLAGS:
            i += 1
        elif parts[i] in _CODEX_ARG_VALUE_FLAGS and i + 1 < len(parts) and not parts[i + 1].startswith("-"):
            i += 2
        else:
            return False
    return True


def _codex_cwd_refusal(cwd: Path) -> str | None:
    """the user's cwd boundary: system trees and bare C root only, never all of the C drive."""
    import ntpath

    def canonical(path: str) -> str:
        path = path.replace("/", "\\")
        if path.startswith("\\\\?\\"):
            path = path[4:]
        return ntpath.normcase(ntpath.normpath(path)).rstrip("\\")

    target = canonical(str(cwd.resolve()))
    roots = [r"C:\Windows", r"C:\Program Files", r"C:\Program Files (x86)", r"C:\ProgramData"]
    roots.extend(os.environ[key] for key in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)",
                                             "ProgramW6432", "ProgramData") if os.environ.get(key))
    banned = next((root for root in roots if target == canonical(root)
                   or target.startswith(canonical(root) + "\\")), None)
    if target == "c:" or banned:
        return (f"SPAWN REFUSED: codex cwd {cwd} is bare C root or inside a banned system directory "
                f"({banned or 'C root'}). Choose a non-system folder. Nothing was spawned.")
    return None


def _codex_session_buffer(session: str) -> tuple[str | None, str | None]:
    """Read ONLY this session within a 2-second caller budget; no auth retry or write authority."""
    import queue
    import threading
    import unicodedata
    import urllib.request

    replies = queue.Queue(maxsize=1)

    def capture():
        try:
            url = os.environ.get("LITESUITE_BRIDGE_URL", "http://127.0.0.1:7423")
            token = os.environ.get("LITESUITE_BRIDGE_TOKEN") or _bridge_token_file()
            request = urllib.request.Request(
                f"{url}/pty/read", data=json.dumps({"session_id": session}).encode("utf-8"),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(request, timeout=2) as response:
                # Bound allocation as well as caller wait; an oversized response is unavailable.
                raw = response.read(65537)
            if len(raw) > 65536:
                raise ValueError("oversized response")
            result = json.loads(raw.decode("utf-8"))
            if not isinstance(result, dict) or not isinstance(result.get("output"), str) or result.get("error"):
                raise ValueError("no terminal output")
            replies.put((result["output"], None))
        except Exception as exc:  # noqa: BLE001 -- diagnostic failures never suppress cleanup
            replies.put((None, type(exc).__name__))

    deadline = time.monotonic() + 2
    threading.Thread(target=capture, daemon=True).start()
    try:
        text, error = replies.get(timeout=max(0, deadline - time.monotonic()))
    except queue.Empty:
        return None, "2s deadline"
    if error:
        return None, error
    # Keep line boundaries for screen recognition, but strip terminal escapes and other controls.
    text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-_]", "", text)
    text = "".join(char for char in text if char in "\r\n" or not unicodedata.category(char).startswith("C"))
    return text[-32768:], None


def _codex_failure_buffer(session: str) -> str:
    """Bounded sanitized failure receipt; terminal text is not blanket secret-redacted."""
    import unicodedata
    text, error = _codex_session_buffer(session)
    if error or text is None:
        return f"own-session buffer unavailable ({error or 'no output'})"
    text = "".join(char for char in text if not unicodedata.category(char).startswith("C"))[:4096]
    return f"own-session buffer (sanitized, max 4096 chars): {json.dumps(text, ensure_ascii=True)}"


def _codex_folder_trust_screen(text: str) -> bool:
    """Actual 0.159 probe3 two-option screen, not a garbled display-path identity claim.

    Called ONLY for the fresh owned PTY after typing the exact requested cwd; fresh shell
    provenance is checked before Enter, and session_meta.cwd must match exactly afterward.
    """
    compact = re.sub(r"\s+", "", text)
    # Never let a historical trust screen authorize a later unrelated approval.
    unrelated = re.search(r"approve(?:a|this|the)?command|permissionrequested|allow(?:once|always)|"
                          r"wouldyouliketo(?:run|allow)|requiresyourapproval", compact, re.IGNORECASE)
    return (not unrelated and "Folderaccess" in compact and "Trustthisfolder?" in compact
            and "Codexcanread,edit,andrunfileshere,subjecttoyourpermissionsettings." in compact
            and "Yourtrustdecisionwillbesaved." in compact
            and "1.Trustandcontinue" in compact and "2.Quit" in compact
            and "entercontinue" in compact and "escquit" in compact)


def _codex_session_process(session: str):
    """Bind an exact NEW bridge session to its live shell's psutil identity, never a title/id guess."""
    import psutil

    response = _bridge_request("GET", "/pty/list")
    rows = response.get("sessions") if isinstance(response, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("malformed PTY session list")
    matches = [row for row in rows if row.get("id") == session]
    if len(matches) != 1:
        raise ValueError(f"session {session} has no unique shell PID")
    pid = matches[0].get("pid")
    if type(pid) is not int or pid <= 0:
        raise ValueError(f"session {session} has an invalid shell PID")
    caller = psutil.Process(os.getpid())
    if pid in {caller.pid, *(parent.pid for parent in caller.parents())}:
        raise ValueError("new session names the caller or its ancestor, not an owned shell")
    if sum(row.get("pid") == pid for row in rows) != 1:
        raise ValueError("shell PID is shared by multiple bridge sessions")
    shell = psutil.Process(pid)
    shell.create_time()  # retain PID + birth time, not a PID to resolve again after DELETE
    if not shell.is_running():
        raise ValueError("new session shell is no longer running")
    return shell


def _codex_marker_descendants(session: str, shell, marker: str) -> list:
    """Snapshot proven exact-marker descendants BEFORE DELETE; no global process scan."""
    current = _codex_session_process(session)  # fresh bridge list, same retained process identity
    if current != shell or not shell.is_running():
        raise ValueError("session shell identity changed; descendants are unverified")
    return [proc for proc in shell.children(recursive=True)
            if proc.is_running() and marker in proc.cmdline()]


def _reap_marker_processes(marker: str, targets: list, grace: float = 5.0) -> tuple[list[int], list[int]]:
    """Reap ONLY retained, proven descendants. Exact argv token + process identity, never substring."""
    import psutil

    victims, unchecked = [], []
    for proc in targets:
        try:
            if not proc.is_running():
                continue
            if marker not in proc.cmdline():
                unchecked.append(proc.pid)
                continue
            victims.append(proc)
            proc.terminate()  # psutil checks PID reuse against the retained identity
        except psutil.NoSuchProcess:
            continue
        except psutil.Error:
            unchecked.append(proc.pid)
    _gone, alive = psutil.wait_procs(victims, timeout=grace)
    return [p.pid for p in victims], sorted(set(unchecked + [p.pid for p in alive]))


def _spawn_codex_split(
    *, model: str | None, thinking_level: str | None, additional_args: str | None,
    cwd: str | None, name: str | None, pane: str | None, direction: str | None,
    spawned_by: str | None,
) -> None:
    """T0088-C: `spawn --split --cli codex`, the ONE owner of a governed codex CLI launch.

    The codex CLI is named at or above the fleet floor (model AND level are required and gated),
    launched into an EXPLICITLY NAMED canvas pane with a fresh random marker as its whole prompt,
    and then proven from its own rollout (fleet_policy.verify_codex_rollout: the exact marker
    message, the SAME turn's model and effort). Every way out but a verified seat kills TARGET-ONLY
    (named bridge DELETE plus exact-marker descendants proven before DELETE against the new
    session's retained shell identity). Cleanup failures and unverifiable residue are reported,
    including a cancel (Ctrl-C) or a crash while verifying, and never retried. A codex
    CLI seat runs no liteharness hook here, so no presence row is invented for it."""
    from . import fleet_policy

    if not model or not thinking_level:
        print("SPAWN REFUSED: --cli codex needs --model and --thinking-level (the codex floor judges both). "
              "Nothing was spawned.")
        sys.exit(2)
    if not re.fullmatch(r"[A-Za-z0-9._-]+", model) or not re.fullmatch(r"[a-z]+", thinking_level):
        print("SPAWN REFUSED: --model and --thinking-level must be plain names. Nothing was spawned.")
        sys.exit(2)
    if not _codex_args_allowed(additional_args):
        print("SPAWN REFUSED: --args for a codex seat may only carry -s/--sandbox, -a/--ask-for-approval, "
              "--search or --no-alt-screen; anything that could change the model, level, provider or "
              "directory is refused. Nothing was spawned.")
        sys.exit(2)
    caller = (spawned_by or os.environ.get("LITEHARNESS_AGENT_ID") or "").strip()
    if not caller:
        print("SPAWN REFUSED: --cli codex needs --spawned-by or LITEHARNESS_AGENT_ID. Nothing was spawned.")
        sys.exit(2)
    target_dir = Path(cwd or os.getcwd()).expanduser()
    if not target_dir.is_absolute() or not target_dir.is_dir():
        print("SPAWN REFUSED: cwd must be an absolute existing directory. Nothing was spawned.")
        sys.exit(2)
    target_dir = target_dir.resolve()
    refusal = _codex_cwd_refusal(target_dir) or fleet_policy.gate("codex", model, thinking_level)
    if refusal:
        print(refusal)
        sys.exit(2)
    base = f"codex -m {model} -c model_reasoning_effort={thinking_level}" + (f" {additional_args}" if additional_args else "")
    marker = fleet_policy.new_spawn_marker()
    typed = None if re.search(r"[;&|`$<>\r\n]", base) else fleet_policy.with_spawn_marker(base, marker)
    if typed is None:  # a shell metacharacter, or a command with no unambiguous place for the marker
        print(_CODEX_NOT_MARKABLE)
        sys.exit(2)

    t0 = time.time()
    split_res = _place_split(pane, caller, direction, cwd=str(target_dir))
    session = split_res.get("newSessionId")
    if not session or split_res.get("error") or split_res.get("ok") is False:
        print(_split_refusal(split_res, pane))
        sys.exit(2 if split_res.get("error") == "grid_full" else 1)
    # Placement resolves an exact id, including when no --pane was supplied.
    # Keep the launcher guard: an alias must never reach the typed command.
    pane = split_res.get("paneId")
    if not pane or str(pane).startswith("self"):
        print("SPAWN REFUSED: --cli codex needs --pane with an exact pane id (from GET /context), never the "
              "caller's own. Nothing was spawned.")
        sys.exit(2)

    shell = None

    def take_down(reason: str) -> str:
        """Snapshot owned targets first; independently attempt named DELETE and proven reap."""
        details, targets = [], []
        try:
            details.append(_codex_failure_buffer(session))
        except Exception as exc:  # noqa: BLE001 -- cleanup must run even if diagnostic formatting fails
            details.append(f"own-session buffer unavailable ({type(exc).__name__})")
        try:
            if shell is None:
                raise ValueError("no proven new-session shell identity")
            targets = _codex_marker_descendants(session, shell, marker)
        except Exception as exc:  # noqa: BLE001
            details.append(f"process provenance unavailable: {exc}; residual processes UNVERIFIED; no guessed kill")
        try:
            cleanup = _bridge_request("DELETE", f"/pty/{session}")
            if (not isinstance(cleanup, dict) or cleanup.get("success") is not True
                    or cleanup.get("ok") is False or cleanup.get("error")):
                details.append(f"FATAL CLEANUP FAILED for session {session}: {json.dumps(cleanup)}")
            else:
                details.append(f"pane DELETE acknowledged (session {session})")
        except Exception as exc:  # noqa: BLE001
            details.append(f"FATAL CLEANUP FAILED for session {session}: {exc}")
        try:
            found, alive = _reap_marker_processes(marker, targets)
            details.append(f"{len(found)} proven process(es) targeted")
            if alive:
                details.append(f"process(es) {alive} survived or could not be checked; residual processes UNVERIFIED")
        except Exception as exc:  # noqa: BLE001
            details.append(f"proven process cleanup failed: {exc}; residual processes UNVERIFIED")
        return f"{reason}; {'; '.join(details)}. It is NOT relaunched."

    reason: str | None = None
    interrupted: BaseException | None = None
    outcome: dict = {}
    print(f"Loaded: {os.path.abspath(__file__)}")
    try:
        shell = _codex_session_process(session)  # refuse missing provenance BEFORE typing codex
        safe_dir = str(target_dir).replace("'", "''")
        line = (f"Set-Location -LiteralPath '{safe_dir}'; $env:NO_COLOR=$null; "
                f"$env:COLORTERM='truecolor'; {typed}")
        time.sleep(1.5)  # let the fresh shell print its prompt first, or the typed line is lost
        written = _bridge_request("POST", "/pty/write", {"session_id": session, "data": line + "\r"})
        if not written.get("ok"):
            reason = f"could not type the codex launch into the pane: {written.get('error', 'write failed')}"
        else:
            print("Launched codex in a split pane; verifying it from its own rollout:")
            print(f"  Canvas session: {session}")
            print(f"  Directory: {target_dir}")
            entered = False
            deadline = time.monotonic() + CODEX_VERIFY_WAIT

            def watch_folder_trust(delay: float) -> None:
                nonlocal entered
                started = time.monotonic()
                if not entered and started < deadline:
                    text, _error = _codex_session_buffer(session)
                    if time.monotonic() < deadline and text and _codex_folder_trust_screen(text):
                        # the user authorized DEFAULT Enter ONLY for this exact folder-trust screen.
                        entered = True  # even a failed write is never retried
                        _codex_marker_descendants(session, shell, marker)  # fresh SAME shell provenance
                        if time.monotonic() >= deadline:
                            return  # provenance lookup consumed the budget: never send late Enter
                        answer = _bridge_request("POST", "/pty/write", {"session_id": session, "data": "\r"})
                        if not answer.get("ok"):
                            raise RuntimeError("could not answer the owned Codex folder-trust prompt")
                        print(f"Answered Codex folder-trust prompt once (session {session}, cwd {target_dir})")
                remaining = min(delay - (time.monotonic() - started), deadline - time.monotonic())
                if remaining > 0:
                    time.sleep(remaining)

            reason = fleet_policy.verify_codex_rollout(marker, model, thinking_level, since=t0,
                                                       wait=CODEX_VERIFY_WAIT, result=outcome,
                                                       sleep=watch_folder_trust, expect_cwd=str(target_dir))
            if reason:
                reason += " Attribution is NOT verified"
    except BaseException as exc:  # noqa: BLE001 -- a cancel or a crash must not leave an unverified seat
        if not isinstance(exc, Exception):  # Ctrl-C and the like: clean up, then let the cancel through
            interrupted = exc
        reason = f"{type(exc).__name__} before the seat was verified ({exc})" if str(exc) else \
            f"{type(exc).__name__} before the seat was verified"
    if reason:
        print(f"SPAWN REFUSED: {take_down(reason)}")
        if interrupted is not None:
            raise interrupted
        sys.exit(2)
    if name:
        rename_error = _rename_canvas_seat(str(session), name)
        if rename_error:
            print(f"Warning: canvas title not updated: {rename_error}", file=sys.stderr)
    print(f"  Verified: codex session {outcome['sid']} ran model={outcome['model']} effort={outcome['effort']} "
          f"(the marker was its whole first message, same turn {outcome['turn_id']})")
    print(json.dumps({"canvas_session": session, "codex_session": outcome["sid"], "model": outcome["model"],
                      "effort": outcome["effort"], "turn_id": outcome["turn_id"], "marker": marker}))


def cmd_fleet_check(argv: list[str]) -> None:
    """liteharness fleet-check --backend B --model M --thinking-level T
    liteharness fleet-check --agent-id ID [--backend B] [--wait SECONDS] [--allow-silent]
                            [--expect-model M] [--expect-thinking T]
    Exit 0 = allowed; exit 2 = refused (the reason is printed). A pre-launch OK
    says whether a floor governs the launch ("OK: governed ..." / "OK: ungoverned ..."),
    so a spawner verifies the seat after launch only when there is a floor to hold."""
    from . import fleet_policy
    allow_silent = "--allow-silent" in argv
    argv = [a for a in argv if a != "--allow-silent"]
    opts = dict(zip(argv[::2], argv[1::2]))
    if "--agent-id" in opts:
        why = fleet_policy.verify_seat(opts["--agent-id"], config.get_root(),
                                       wait=float(opts.get("--wait", 90)),
                                       backend=opts.get("--backend"), allow_silent=allow_silent,
                                       expect_model=opts.get("--expect-model"),
                                       expect_thinking=opts.get("--expect-thinking"))
        ok = "OK: the seat reported a model and level at or above the fleet floor"
    else:
        backend, model = opts.get("--backend"), opts.get("--model")
        why = fleet_policy.gate(backend, model, opts.get("--thinking-level"))
        ok = ("OK: governed, at or above the fleet floor"
              if not why and fleet_policy.floor_for(fleet_policy.load()[0], backend, model)
              else "OK: ungoverned, no fleet floor applies")
    if why:
        print(why)
        sys.exit(2)
    print(ok)


def _validate_system_prompt_file(value: str) -> None:
    """Validate the complete caller source without rewriting it or publishing anything."""
    try:
        source = Path(value)
        if not source.is_absolute() or not source.is_file():
            raise ValueError("must be an absolute existing regular UTF-8 file")
        if "\0" in source.read_text(encoding="utf-8"):
            raise ValueError("body must not contain NUL")
    except (OSError, ValueError) as exc:
        raise ValueError(f"--system-prompt-file: {exc}") from exc


def _spawn_litetui_agent(
    *, model: str | None, cwd: str | None, prompt: str | None,
    name: str | None, tier: str | None, pty_mode: bool, split_mode: bool,
    pane: str | None, direction: str | None, cognitive: str | None,
    backend: str | None, thinking_level: str | None, spawned_by: str | None,
    takeover: bool = False,
    owner_title: str | None = None, memory_dir: str | None = None,
    system_prompt_file: str | None = None,
    start_server: bool = False, model_path: str | None = None,
    server_mode: str | None = None, base_url: str | None = None,
) -> None:
    """One LiteTUI launch owner; the bridge resolves/places but never governs."""
    from . import agent_names, fleet_policy

    if not (pty_mode or split_mode) or (pty_mode and split_mode):
        print("SPAWN REFUSED: LiteTUI requires exactly one of --pty or --split.")
        sys.exit(2)
    if not name or not tier or tier not in _roles.ROLES:
        print("SPAWN REFUSED: LiteTUI requires --name and a valid --tier (a role: "
              + ", ".join(_roles.ROLES) + ").")
        sys.exit(2)
    caller = (spawned_by or os.environ.get("LITEHARNESS_AGENT_ID") or "").strip()
    if not caller:
        print("SPAWN REFUSED: LiteTUI needs --spawned-by or LITEHARNESS_AGENT_ID.")
        sys.exit(2)
    if owner_title:
        from . import strict_registration
        from .agent_store import StoreError
        try:
            strict_registration.validate_available_name(config.get_root(), owner_title)
        except StoreError as exc:
            print(f"SPAWN REFUSED: owner title {owner_title!r}: {exc}. "
                  "--takeover cannot bypass a live or uninspectable owner. Nothing was spawned.")
            sys.exit(2)
    # T0236-T1: a name is one agent, one conversation, for good. A fresh spawn never
    # mints a second agent under a name the index already holds (new contacts, new
    # instincts); the holder is resumed. --takeover is the explicit, audited exception.
    try:
        held = agent_names.resolve_name(name)
    except agent_names.IndexCorrupt as exc:
        print(f"SPAWN REFUSED: {exc}")
        sys.exit(2)
    if held and not takeover:
        print(f"SPAWN REFUSED: the name {name!r} already belongs to agent {held['agent_id']} "
              f"(conversation {held['convo_id']}, cwd {held['cwd']}). Resume it: "
              f"liteharness spawn --split --resume {held['name']} --tier {tier}; "
              "a live seat is messaged by inbox instead. "
              + ("For an owner successor with no live title holder, pass --takeover. " if owner_title else "")
              + "Nothing was spawned.")
        sys.exit(2)
    target_dir = Path(cwd or os.getcwd()).expanduser()
    if not target_dir.is_absolute() or not target_dir.is_dir():
        print("SPAWN REFUSED: cwd must be an absolute existing directory. Nothing was spawned.")
        sys.exit(2)
    target_dir = target_dir.resolve()
    floor_model = None if model == "local-auto" else model
    try:
        pre = fleet_policy.gate(backend or ("codex" if not floor_model else None),
                                floor_model, thinking_level)
        governed = bool(fleet_policy.floor_for(fleet_policy.load()[0],
                        backend or ("codex" if not floor_model else None), floor_model))
    except fleet_policy.PolicyError as exc:
        print(f"SPAWN REFUSED: {exc}")
        sys.exit(2)
    if pre:
        print(pre)
        sys.exit(2)
    if system_prompt_file is not None:
        try:
            _validate_system_prompt_file(system_prompt_file)
        except ValueError as exc:
            print(f"SPAWN REFUSED: {exc}. Nothing was spawned.")
            sys.exit(2)
    resolved = _bridge_request("POST", "/harness/spawn/resolve", {
        "cli": "litetui", "name": name, "tier": _roles.wire_tier(tier),
        **({"systemPromptFile": system_prompt_file} if system_prompt_file is not None else {}),
        **({"model": model} if model else {}),
        **({"backend": backend} if backend else {}),
        **({"thinkingLevel": thinking_level} if thinking_level else {}),
        **({"prompt": prompt} if prompt is not None else {}),
        "cwd": str(target_dir),
        **({"cognitive": cognitive} if cognitive else {}),
        "spawnedBy": caller,
    })
    if not resolved.get("ok"):
        print(f"SPAWN REFUSED: {resolved.get('message') or resolved.get('error', 'spawn resolution failed')}")
        sys.exit(2)
    from . import owned_launch
    from .agent_store import StoreError
    try:
        root = owned_launch.data_root(resolved)
        launch = owned_launch.request(resolved, root=root, name=name,
                                      agent_id=resolved.get('agentId'), backend=backend,
                                      model=model, thinking_level=thinking_level, fresh=True,
                                      system_prompt_file=system_prompt_file)
        if start_server:
            launch["args"].append("--start-server")
        if model_path is not None:
            launch["args"].extend(["--model-path", model_path])
        if server_mode is not None:
            launch["args"].extend(["--server-mode", server_mode])
        if base_url is not None:
            launch["args"].extend(["--base-url", base_url])
        if owner_title:
            # LiteTUI owner mode creates its own identity from the memory folder.
            # Keep the resolver's agent id in env, not the mutually exclusive argv.
            for flag in ("--create-agent", "--agent-id"):
                at = launch["args"].index(flag)
                del launch["args"][at:at + 2]
            launch["args"].extend(["--owner", owner_title, "--memory", memory_dir])
    except (StoreError, OSError, TypeError) as exc:
        print(f"SPAWN REFUSED: {exc}. Nothing was spawned.")
        sys.exit(2)
    launched_at = datetime.now(timezone.utc)
    try:
        if pty_mode:
            created = _bridge_request("POST", "/pty/create", {
                "shell": launch["shell"], "args": launch.get("args", []),
                "env": launch.get("env", {}), "cwd": launch.get("cwd") or str(target_dir),
                "harnessAgentId": launch["harnessAgentId"], "focus": False,
            })
        else:
            created = _place_split(pane, caller, direction, cwd=str(target_dir), launch=launch)
    except Exception as exc:
        print(f"SPAWN REFUSED: launch may have created a session; check GET /pty/orphans. "
              f"Bridge creation transport failed: {exc}")
        sys.exit(2)
    # A creation request can reach the renderer before its response is lost. Only
    # grid_full is a documented pre-creation refusal; no guessed agent-id cleanup.
    if not isinstance(created, dict):
        print("SPAWN REFUSED: launch may have created a session; check GET /pty/orphans. "
              "Bridge returned a malformed creation response.")
        sys.exit(2)
    if created.get("error") or created.get("ok") is False:
        if created.get("exited"):
            print(f"SPAWN REFUSED: {created['error']}")
        elif split_mode and created.get("error") == "grid_full":
            print(f"SPAWN REFUSED: {created.get('message') or created['error']}")
        else:
            print(f"SPAWN REFUSED: {created.get('message') or created.get('error')}; "
                  "launch may have created a session; check GET /pty/orphans")
        sys.exit(2)
    session = created.get("session_id") or created.get("newSessionId")
    if not session:
        print("SPAWN REFUSED: bridge returned no session id; launch may have created a session; "
              "check GET /pty/orphans. No session was guessed or deleted.")
        sys.exit(2)
    receipt_error = _wait_owned_runtime(resolved["agentId"], session, launched_at)
    if receipt_error:
        print(f"SPAWN REFUSED: {receipt_error}")
        sys.exit(2)
    try:
        why = fleet_policy.verify_seat(
            resolved["agentId"], config.get_root(), wait=90,
            backend=backend, allow_silent=not governed,
            expect_model=floor_model, expect_thinking=thinking_level,
        )
    except Exception as exc:
        why = f"fleet verification failed: {exc}"
    if why:
        try:
            cleanup = _bridge_request("DELETE", f"/pty/{session}")
        except Exception as exc:
            print(f"SPAWN REFUSED: {why}; FATAL CLEANUP FAILED for session {session}: {exc}")
            sys.exit(2)
        if not isinstance(cleanup, dict) or cleanup.get("success") is not True or cleanup.get("ok") is False or cleanup.get("error"):
            print(f"SPAWN REFUSED: {why}; FATAL CLEANUP FAILED for session {session}: {json.dumps(cleanup)}")
            sys.exit(2)
        print(f"SPAWN REFUSED: {why}; kill requested for session {session}; process reap pending: {json.dumps(cleanup)}")
        sys.exit(2)
    if split_mode:
        rename_error = _rename_canvas_seat_retrying(str(session), name)
        if rename_error:
            print(f"Warning: canvas title not updated after retries: {rename_error}; a LiteTUI seat "
                  "does not re-assert it at registration", file=sys.stderr)
    try:
        final_policy_error = fleet_policy.verify_seat(
            resolved["agentId"], config.get_root(), wait=0, backend=backend,
            allow_silent=not governed, expect_model=floor_model, expect_thinking=thinking_level)
    except Exception as exc:
        final_policy_error = f"Final policy evidence unavailable: {exc}"
    if final_policy_error:
        print(f"SPAWN REFUSED: exact session {session}: {final_policy_error}; inspect, do not relaunch")
        sys.exit(2)
    receipt_error = _owned_runtime_receipt(resolved["agentId"], session, launched_at)
    if receipt_error:
        print(f"SPAWN REFUSED: exact session {session}: {receipt_error}; inspect, do not relaunch")
        sys.exit(2)
    # Folder is authoritative. No legacy .convos scan/index write on fresh birth.
    print(json.dumps({"agent_id": resolved["agentId"], "agent_home": str(root / '.agents' / name),
                      **created}, ensure_ascii=False))


#: How long a fresh LiteTUI spawn waits for the seat's born conversation to appear on disk.
FRESH_NAME_WAIT_SECONDS = 10.0


def _record_fresh_name(name: str, agent_id: str, cwd: str, backend: str | None,
                       model: str | None, takeover: bool, wait: float | None = None,
                       *, data_root: str | None = None) -> None:
    """Bind the born conversation using the launcher's authoritative data root.

    Prefer the bridge's root over any caller-side installation. For old bridges,
    retain _convo_root's explicit environment and LiteTUI-owned import fallback.
    Missing roots are reported immediately; resolved roots are retried for delayed
    first-turn persistence. Index failures never undo an already successful launch.
    """
    from . import agent_names
    from .resume_seat import _convo_root, _read_json
    prefix = f"Warning: name index not updated for {name!r}: "
    try:
        if data_root is not None and not isinstance(data_root, str):
            raise ValueError("bridge liteTuiDataRoot must be a string")
        if data_root is not None and data_root.strip():
            bridge_root = Path(data_root).expanduser()
            if not bridge_root.is_absolute():
                raise ValueError("bridge liteTuiDataRoot must be an absolute path")
            root = bridge_root.resolve() / ".convos"
        else:
            root = _convo_root()
    except (ValueError, OSError, RuntimeError) as exc:
        print(prefix + f"LiteTUI data root unresolved ({exc}); the bridge must return "
              "liteTuiDataRoot or set LITETUI_DATA_ROOT to the launched seat's data root",
              file=sys.stderr)
        return
    wait_seconds = FRESH_NAME_WAIT_SECONDS if wait is None else wait
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            found = sorted(p.parent.name for p in root.glob("*/settings.json")
                           if _read_json(p).get("seat_id") == agent_id)
        except OSError as exc:
            print(prefix + f"cannot scan LiteTUI data root {root}: {exc}", file=sys.stderr)
            return
        if len(found) == 1:
            convo_id = found[0]
            break
        if len(found) > 1:
            print(prefix + f"ambiguous: {len(found)} conversations with seat_id {agent_id} "
                  f"under {root}: {', '.join(found)}; resolve the duplicate identities before indexing",
                  file=sys.stderr)
            return
        if time.monotonic() >= deadline:
            print(prefix + f"no matching conversation after {wait_seconds:g} seconds for seat_id "
                  f"{agent_id} under {root}; the seat may not have persisted its first turn yet; "
                  "once it has, run liteharness names --backfill --data-root "
                  f'"{root.parent}" --apply', file=sys.stderr)
            return
        time.sleep(0.5)
    try:
        agent_names.record_name(name, agent_id, convo_id, cwd, backend=backend, model=model,
                                takeover=takeover)
    except agent_names.NameIndexError as exc:
        print(f"Warning: name index not updated: {exc}", file=sys.stderr)


def _names_backfill(argv: list[str]) -> None:
    """Record unambiguous LiteTUI seats from <data-root>/.convos into names.json (dry run default)."""
    from . import agent_names
    root = None
    if "--data-root" in argv:
        at = argv.index("--data-root")
        root = argv[at + 1] if at + 1 < len(argv) else None
    if not root or not os.path.isdir(os.path.join(root, ".convos")):
        print("names --backfill needs --data-root <dir> containing .convos", file=sys.stderr)
        sys.exit(2)
    apply = "--apply" in argv
    try:
        report = agent_names.backfill_from_convos(root, apply=apply)
    except agent_names.NameIndexError as exc:
        print(f"names --backfill refused: {exc}", file=sys.stderr)
        sys.exit(1)
    if "--json" in argv:
        print(json.dumps(report, indent=2))
        return
    skipped = report["skipped"]
    print(f"{'APPLIED' if apply else 'DRY RUN (pass --apply to write)'}: scanned {report['scanned']} "
          f"conversation(s) under {report['data_root']}; skipped {skipped['no_seat']} without a seat, "
          f"{skipped['no_convo_jsonl']} without convo.jsonl, {skipped['unreadable']} unreadable")
    print(f"  {'recorded' if apply else 'would record'}: {len(report['recorded'])}; "
          f"already indexed: {len(report['already'])}; conflicts skipped: {len(report['conflicts'])}")
    for r in report["recorded"]:
        print(f"    + {r['name']}  agent {r['agent_id']}  convo {r['convo_id']}")
    for c in report["conflicts"]:
        print(f"    ! {c['name']}  [{c['reason']}]  {len(c['convos'])} conversation(s), "
              f"{len(c['agent_ids'])} seat(s) -- not recorded")


def cmd_names(argv: list[str]) -> None:
    """`liteharness names --list [--json]` / `--backfill --data-root <dir> [--apply]` (T0236)."""
    from . import agent_names
    if "--backfill" in argv:
        _names_backfill(argv)
        return
    if "--list" not in argv:
        print("Usage: liteharness names --list [--json]\n"
              "       liteharness names --backfill --data-root <LiteTUI data dir> [--apply] [--json]",
              file=sys.stderr)
        sys.exit(2)
    try:
        rows = agent_names.list_names()
    except agent_names.IndexCorrupt as exc:
        print(f"names index unreadable: {exc}", file=sys.stderr)
        sys.exit(1)
    if "--json" in argv:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("No named agents. A LiteTUI spawn or resume records one.")
        return
    print(f"{'NAME':<28} {'AGENT_ID':<36} {'CONVO_ID':<36} {'BACKEND/MODEL':<24} {'LAST_ACTIVE':<26} CWD")
    for r in rows:
        bm = "/".join(x for x in (r.get("backend"), r.get("model")) if x) or "-"
        print(f"{r['name']:<28} {r['agent_id']:<36} {r['convo_id']:<36} {bm:<24} "
              f"{str(r.get('last_active_at') or '-'):<26} {r.get('cwd') or '-'}")


def cmd_spawn(
    model: str | None = None,
    cwd: str | None = None,
    worktree: bool = False,
    permission_mode: str | None = None,
    prompt: str | None = None,
    name: str | None = None,
    new_window: bool = True,
    additional_args: str | None = None,
    pty_mode: bool = False,
    exec_cmd: str | None = None,
    thread_id: str | None = None,
    workspace_id: str | None = None,
    project_id: str | None = None,
    tier: str | None = None,
    team: str | None = None,
    split_mode: bool = False,
    split_pane: str | None = None,
    # None (T906, the user 2026-09-25) = no direction is sent, so LiteSuite puts the
    # new terminal in the pane's next standard-grid slot ("max terminals across"
    # setting). "vertical" / "horizontal" (--direction) still force that divider.
    split_direction: str | None = None,
    cognitive: str | None = None,
    resume_agent_id: str | None = None,
    resume_convo_id: str | None = None,
    kill_old: bool = False,
    backend: str | None = None,
    thinking_level: str | None = None,
    spawned_by: str | None = None,
    spawn_cli: str = "claude",
    resume_harness_id: str | None = None,
    takeover: bool = False,
    owner_title: str | None = None,
    memory_dir: str | None = None,
    system_prompt_file: str | None = None,
    start_server: bool = False,
    model_path: str | None = None,
    server_mode: str | None = None,
    base_url: str | None = None,
) -> None:
    """Spawn a new Claude Code session or resume a Claude Code or LiteTUI split.

    --split: fill an existing terminal pane (own, fleet, other active panes),
             opening a new terminal pane only when none fits
    --pty: spawn via ConPTY daemon (enables send-input/read-output control)
    default: spawn via Windows Terminal (visible window, no stdin control)
    """
    import subprocess

    if spawn_cli not in ("claude", "litetui", "codex"):
        print("SPAWN REFUSED: --cli must be claude, litetui or codex. Nothing was spawned.")
        sys.exit(2)
    if (start_server or model_path is not None) and (
            spawn_cli != "litetui" or resume_agent_id or resume_convo_id):
        print("SPAWN REFUSED: --start-server / --model-path require a fresh --cli litetui spawn. "
              "Nothing was spawned.")
        sys.exit(2)
    if (server_mode is not None or base_url is not None) and (
            spawn_cli != "litetui" or resume_agent_id or resume_convo_id):
        print("SPAWN REFUSED: --server-mode / --base-url require a fresh --cli litetui spawn. "
              "Nothing was spawned.")
        sys.exit(2)
    if server_mode is not None and server_mode not in ("auto", "connect", "start"):
        print("SPAWN REFUSED: --server-mode must be auto, connect or start. Nothing was spawned.")
        sys.exit(2)
    if start_server and server_mode not in (None, "start"):
        # LiteTUI treats --start-server and --server-mode as mutually exclusive.
        print("SPAWN REFUSED: --start-server conflicts with --server-mode "
              f"{server_mode}. Nothing was spawned.")
        sys.exit(2)
    if model_path is not None:
        import ntpath
        # Windows drive syntax must be checked even when the harness runs on POSIX.
        if ntpath.splitdrive(model_path)[0].lower() in ("f:", "\\\\?\\f:", "\\\\.\\f:"):
            print("SPAWN REFUSED: --model-path on F: is storage, never a load source. Nothing was spawned.")
            sys.exit(2)
        # LiteTUI's own rule (launch_options.overrides): these engines take a path only for the
        # server it is told to start. Without that it exits before it registers (T1475).
        if (backend in ("ninfer", "strata", "xolotl", "basalt")
                and not start_server and server_mode != "start"):
            print(f"SPAWN REFUSED: --model-path for {backend} also needs --start-server, which loads the model "
                  "now. To choose the model without starting it, drop --model-path and pass --model <name>. "
                  "Nothing was spawned.")
            sys.exit(2)
    if system_prompt_file is not None and (spawn_cli == "codex" or
            (not resume_agent_id and (spawn_cli != "litetui" or resume_convo_id))):
        print("SPAWN REFUSED: --system-prompt-file requires a fresh --cli litetui spawn or "
              "an owned LiteTUI --resume target. Nothing was spawned.")
        sys.exit(2)
    if owner_title or memory_dir:
        from . import owner as _owner
        if not (owner_title and memory_dir):
            print(f"SPAWN REFUSED: {'--memory' if owner_title else '--owner'} is also required: "
                  "--owner <Title> --memory <dir> go together. Nothing was spawned.")
            sys.exit(2)
        if (spawn_cli not in ("claude", "litetui") or prompt
                or (cognitive and spawn_cli != "litetui" and not (resume_agent_id and system_prompt_file is not None))
                or (tier and _roles.normalize_role(tier) != "owner")
                or (name and name != owner_title)):
            print("SPAWN REFUSED: --owner takes its prompt from SOUL.md and its name from the title, so it "
                  "cannot be combined with --prompt, --cognitive on Claude, a different --name, a --tier other "
                  "than owner, or --cli other than claude or litetui. "
                  "Nothing was spawned.")
            sys.exit(2)
        if spawn_cli == "litetui" or resume_agent_id or resume_convo_id:
            try:
                _owner.check_title(owner_title)
                memory = Path(memory_dir)
                if not memory.is_absolute() or not memory.is_dir():
                    raise _owner.OwnerError("--memory must be an absolute existing directory")
                _owner.memory_files(memory)
                memory = memory.resolve()
                repository = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                                            cwd=memory, capture_output=True, text=True, timeout=10)
                if repository.returncode != 0:
                    raise _owner.OwnerError("--memory must be inside a git repository; the handoff is a commit")
                memory_dir = str(memory)
            except (_owner.OwnerError, OSError, subprocess.SubprocessError) as exc:
                print(f"SPAWN REFUSED: {exc}. Nothing was spawned.")
                sys.exit(2)
        else:
            try:
                prompt = _owner.owner_prompt(owner_title, memory_dir)
            except _owner.OwnerError as exc:
                print(f"SPAWN REFUSED: {exc}. Nothing was spawned.")
                sys.exit(2)
        name, tier = owner_title, "owner"
    _tier_note = None
    if tier:
        _role = _roles.normalize_role(tier)
        if _role is None:
            print(f"SPAWN REFUSED: --tier {tier!r} is not a role; use one of "
                  f"{', '.join(_roles.ROLES)}. Nothing was spawned.")
            sys.exit(2)
        _tier_note = _roles.deprecation_note(tier)
        tier = _role
    if tier and _tier_note and spawn_cli != "codex":
        print(_tier_note, file=sys.stderr)
    if spawn_cli == "codex":
        # T0088-C (this branch only). Codex runs no liteharness hook, so it takes no tier, brief or
        # cognitive architecture, and --pty is closed to it (a second daemon start is not allowed).
        if (not split_mode or pty_mode or worktree or exec_cmd or kill_old or backend or permission_mode
                or prompt or tier or team or cognitive or resume_agent_id or resume_convo_id):
            print("SPAWN REFUSED: --cli codex takes only --split with --model, --thinking-level, --args, "
                  "--pane, --direction, --cwd, --name and --spawned-by. Nothing was spawned.")
            sys.exit(2)
        _spawn_codex_split(model=model, thinking_level=thinking_level, additional_args=additional_args,
                           cwd=cwd, name=name, pane=split_pane, direction=split_direction,
                           spawned_by=spawned_by)
        return
    # Cognitive architecture — MECHANICAL delivery (RULING, the user 2026-08-07:
    # "the orch flow is broken without them getting their correct prompts").
    # Discipline-based delivery ("tell the agent to read its file") failed
    # silently the same day the brief-below-the-fold bug did; a polymath spawn
    # now resolves its architecture file HERE and the SessionStart hook injects
    # the content. --cognitive overrides; otherwise --name is tried against the
    # library, so `--name Linus` alone is enough. A plain fleet name resolving
    # to nothing is the normal case, not an error.
    # T0463-B: an explicit --cognitive that resolves to nothing used to WARN and boot a
    # generic seat. It is refused here, before a name is evicted, a worktree made or a
    # pane opened. T0465: this is the one gate, ahead of the route split, so the fresh
    # litetui and resume routes pass through it too (codex refuses --cognitive above).
    try:
        from . import prompts as _prompts_mod
        # An owner's title is not a polymath; only an explicit --cognitive selects its method.
        _cog = None if owner_title and not cognitive else _prompts_mod.resolve_cognitive_file(
            cognitive or name or "", tier or _roles.DEFAULT_ROLE, tier_default=not cognitive)
    except Exception as _cog_exc:  # noqa: BLE001 — a name-only miss never kills a spawn
        if cognitive:
            print(f"SPAWN REFUSED: --cognitive {cognitive!r} could not be resolved "
                  f"({_cog_exc!r}). Nothing was spawned.")
            sys.exit(2)
        _cog = None
    if _cog is None and cognitive:
        try:
            valid = ", ".join(_prompts_mod.list_cognitive_names()) or "none (no library resolved)"
        except Exception as _list_exc:  # noqa: BLE001 — the refusal must still print
            valid = f"unlisted ({_list_exc!r})"
        print(f"SPAWN REFUSED: --cognitive {cognitive!r} matches no cognitive architecture. "
              f"Valid names: {valid}. Nothing was spawned.")
        sys.exit(2)

    if not (resume_agent_id or resume_convo_id):
        # T0236-T4: a worker or leader is born in an explicit repo root. Falling back to
        # the CALLER's cwd is how seats ended up in the wrong tree. Resume takes its cwd
        # from the name index.
        if not cwd and (tier or _roles.DEFAULT_ROLE) in _roles.CWD_REQUIRED_ROLES:
            print(f"SPAWN REFUSED: pass --cwd <repo root>; a {tier or _roles.DEFAULT_ROLE} spawn never "
                  "inherits the caller's cwd. Nothing was spawned.")
            sys.exit(2)
    if spawn_cli == "litetui" and not (resume_agent_id or resume_convo_id):
        if worktree or exec_cmd or additional_args or kill_old or permission_mode:
            print("SPAWN REFUSED: LiteTUI does not accept --worktree, --exec, --args, --kill-old or --permission-mode.")
            sys.exit(2)
        _spawn_litetui_agent(model=model, cwd=cwd, prompt=prompt, name=name, tier=tier,
                             pty_mode=pty_mode, split_mode=split_mode, pane=split_pane,
                             direction=split_direction, cognitive=cognitive,
                             backend=backend, thinking_level=thinking_level,
                             spawned_by=spawned_by, takeover=takeover,
                             owner_title=owner_title, memory_dir=memory_dir,
                             system_prompt_file=system_prompt_file,
                             start_server=start_server, model_path=model_path,
                             server_mode=server_mode, base_url=base_url)
        return

    if resume_agent_id or resume_convo_id:
        if not split_mode or worktree or pty_mode or exec_cmd or additional_args:
            print("SPAWN REFUSED: seat resume requires --split and cannot use --worktree, --pty, --exec or --args.")
            sys.exit(2)
        from .resume_seat import spawn_resume
        try:
            spawn_resume(agent_id=resume_agent_id, convo_id=resume_convo_id,
                         pane=split_pane, direction=split_direction, cwd=cwd,
                         name=name, tier=tier, model=model, backend=backend,
                         thinking_level=thinking_level, spawned_by=spawned_by,
                         kill_old=kill_old, prompt=prompt, cognitive=cognitive,
                         **({"system_prompt_file": system_prompt_file} if system_prompt_file is not None else {}),
                         **({"owner_title": owner_title, "memory_dir": memory_dir} if owner_title else {}))
        except ValueError as exc:
            print(f"SPAWN REFUSED (resume did not report success): {exc}. Inspect any named recovery request/session before retrying.")
            sys.exit(2)
        return
    if takeover:
        print("SPAWN REFUSED: --takeover applies only to a fresh --cli litetui spawn. Nothing was spawned.")
        sys.exit(2)
    if kill_old or backend or thinking_level:
        print("SPAWN REFUSED: --kill-old, --backend and --thinking-level require --resume or --convo.")
        sys.exit(2)

    # T0122 (T1093): only the --pty branch launches exec_cmd; --split, canvas and
    # terminal spawns always launch claude. The floor gate below reads exec_cmd,
    # so without this it would certify a command that never runs. --split wins the
    # route over --pty (spawn_mode below), so --split --pty --exec is refused too.
    if exec_cmd and (split_mode or not pty_mode):
        print("SPAWN REFUSED: --exec runs only with --pty alone; a --split, canvas or terminal spawn "
              "always launches claude, so it would ignore the command. Nothing was spawned.")
        sys.exit(2)

    # T1025: the fleet floor runs before anything is named, created or launched.
    refusal = _spawn_floor_refusal(model, exec_cmd)
    if refusal:
        print(refusal)
        sys.exit(2)

    # Absolute: the split path types a Set-Location into ANOTHER shell, where a
    # relative path would resolve against that shell's cwd, not ours.
    target_dir = os.path.abspath(cwd or os.getcwd())
    if name:
        # T916 item 4: a second live "Carmack" means inbox traffic routed by
        # name reaches whichever registered first (b9278515; 37a37ec8 landed
        # on the wrong seat). A live holder refuses the spawn. A holder whose
        # session_pid a later registration owns is not a seat any more (the
        # roster calls it superseded): its record is moved aside, as
        # `register --takeover` does for a dead ghost.
        from . import naming
        holder = naming.is_name_taken(name)
        if holder:
            try:
                held = json.loads((config.get_root() / "agents" / f"{holder}.json").read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                held = {}
            if not _superseded_by_later_registration(holder, held):
                print(f"SPAWN REFUSED: the name {name!r} is held by live seat {holder}. "
                      "Nothing was spawned. Pick another --name, or retire that seat first.")
                sys.exit(2)
            backup = _evict_agent_records(holder)
            print(f"  Name {name!r} was held by superseded record {holder[:8]}; moved to {backup}/.")
    # Every refusal runs BEFORE --worktree creates anything, so a refused spawn
    # leaves no worktree behind (fix cycle 1, F-2). The trust check is asked
    # about the path the worktree WILL have; the write waits until it exists,
    # because the key it writes is that worktree's own git root.
    if not exec_cmd:  # only a claude launch has a trust menu to hang on
        future = os.path.join(target_dir, ".worktrees", "spawn") if worktree else target_dir
        refusal = _ensure_folder_trusted(future, check_only=True)
        if refusal:
            print(refusal)
            sys.exit(2)
    if worktree:
        target_dir = _handle_worktree(target_dir)
    if not exec_cmd:
        refusal = _ensure_folder_trusted(target_dir)
        if refusal:
            print(refusal)
            sys.exit(2)

    claude_str, resolved_model = _build_claude_cmd(
        model, permission_mode, additional_args, prompt, name, use_defaults=not exec_cmd)
    # The split, canvas and pty routes below assemble their own claude line from additional_args.
    if not exec_cmd:
        additional_args = _with_default_effort(additional_args, _spawn_defaults()[1])

    # Build context env vars to inject into the spawned agent's environment
    context_env: dict[str, str] = {}
    resolved_thread = thread_id or os.environ.get("LITEHARNESS_THREAD_ID", "")
    resolved_workspace = workspace_id or os.environ.get("LITEHARNESS_WORKSPACE_ID", "")
    # LITESUITE_PROJECT_ID — canonical name per the spatial plan; matches the
    # TS write side and hooks.py's presence reader (drift fixed 2026-08-06).
    resolved_project = project_id or os.environ.get("LITESUITE_PROJECT_ID", "")
    resolved_tier = tier or _roles.DEFAULT_ROLE
    if resolved_thread:
        context_env["LITEHARNESS_THREAD_ID"] = resolved_thread
    if resolved_workspace:
        context_env["LITEHARNESS_WORKSPACE_ID"] = resolved_workspace
    if resolved_project:
        context_env["LITESUITE_PROJECT_ID"] = resolved_project
    context_env["LITEHARNESS_ROLE"] = resolved_tier
    context_env["LITEHARNESS_TIER"] = _roles.wire_tier(resolved_tier)
    if team:
        context_env["LITEHARNESS_TEAM"] = team

    # Keep the child's transcript on disk. A spawning session almost always has
    # CLAUDE_CODE_CHILD_SESSION set in its own environment, the child inherits it,
    # and Claude Code then SUPPRESSES transcript persistence for that child while
    # the parent keeps its own. Measured 2026-08-16: a spawned worker's session id
    # resolved to a directory holding only tool-results/ — no .jsonl at all — while
    # the spawner's transcript was still being written.
    #
    # The predicate, read out of the shipped binary rather than from the warning
    # text (it names the suppression case "persistence-suppressed"):
    #     if (env.CLAUDE_CODE_FORCE_SESSION_PERSISTENCE) return false;   // not suppressed
    #     if (!(env.CLAUDE_CODE_CHILD_SESSION && ... )) return false;
    # so ANY truthy value short-circuits it; "1" is the documented spelling.
    #
    # Why this matters more than a missing log: the transcript is the recovery
    # store of last resort. A file a seat wrote and lost is reconstructable from
    # its own Write/Edit chain — but only if that chain was recorded. A
    # transcript-less agent's artifacts are the ONLY copy that will ever exist,
    # and nothing in its session reports that it is in that state.
    #
    # Set it only when the caller has not already chosen a value, so an operator
    # who deliberately wants the default suppression can still get it.
    if not os.environ.get("CLAUDE_CODE_FORCE_SESSION_PERSISTENCE", "").strip():
        context_env["CLAUDE_CODE_FORCE_SESSION_PERSISTENCE"] = "1"

    # Who spawned this agent. Without it a worker has no way to find its leader —
    # it can only guess "the orchestrator", which is wrong in any fleet more than
    # one tier deep. Prefer config.get_agent_id(): LITEHARNESS_AGENT_ID is unset in
    # a hand-opened session (the same gap that silently defaults tier to "worker"),
    # so relying on the env alone would drop the link for every top-level spawn.
    resolved_parent = spawned_by or os.environ.get("LITEHARNESS_AGENT_ID", "").strip() or (config.get_agent_id() or "")
    if resolved_parent:
        context_env["LITEHARNESS_SPAWNED_BY"] = resolved_parent

    # 🔴 AND THE CHILD MUST NOT INHERIT THE PARENT'S OWN ID.
    #
    # term_env is `{**os.environ, **context_env}`, so without this line the child
    # silently receives the SPAWNER's LITEHARNESS_AGENT_ID and every consumer that
    # trusts the env — config.get_agent_id(), the pi inbox extension, watch-auto —
    # adopts an identity belonging to a different agent.
    #
    # Measured live 2026-08-17: a pi session started ~5 minutes after a sibling in
    # the same shell inherited the SIBLING's id. Its inbox extension then polled
    # that sibling's mailbox, correctly and healthily, at 1500ms, for its entire
    # life. The sibling was already dead, so nothing was ever claimed and nothing
    # was ever delivered, while every diagnostic reported a running watcher.
    # Proven by a two-arm test: a message addressed to the sibling's id was
    # claimed and steered into the victim's context; the identical message
    # addressed to its own id was never touched.
    #
    # Blanked rather than deleted: the key must be PRESENT and empty so it
    # overrides the inherited value in the merge above. Every reader treats "" as
    # absent (config.py:175 `if explicit:`, extension.ts `|| ""`), so the child's
    # SessionStart hook mints the id from its own session — which is the one
    # identity that cannot belong to somebody else.
    if resume_harness_id:
        from .resume_seat import _registry
        from .claude_identity import transcript_identity
        native_id = _resumed_id(additional_args)
        if spawn_cli != "claude" or not native_id:
            raise ValueError("Harness resume identity requires an exact Claude native session")
        transcript_identity(_registry(resume_harness_id), native_id=native_id)
    context_env["LITEHARNESS_AGENT_ID"] = resume_harness_id or ""
    # A restore sets this for ITS placement only; the seat it launches must not inherit it.
    if os.environ.get("LITEHARNESS_EXCLUDE_PANES"):
        context_env["LITEHARNESS_EXCLUDE_PANES"] = ""

    # `--name` used to reach the agent only as an instruction inside the typed
    # bootstrap ("register with --name X") — which vanished whenever the
    # bootstrap did (3 confirmations, 2026-08-06). The SessionStart hook honors
    # this env at FIRST registration instead: naming overrides are keyed by the
    # session UUID, which only the hook ever learns.
    if name:
        context_env["LITEHARNESS_REQUESTED_NAME"] = name

    # Resolved (or refused) before anything launched; see the T0463-B gate above.
    if _cog is not None:
        context_env["LITEHARNESS_COGNITIVE_FILE"] = str(_cog)

    # Inside LiteSuite (Electron): route through canvas panel IPC when available
    if split_mode:
        spawn_mode = "split"
    else:
        spawn_mode = "canvas" if is_inside_litesuite() and not pty_mode else ("pty" if pty_mode else "terminal")

    # Tell the spawned agent its TRUE transport. The hook used to infer
    # spawn_mode from an inherited LITESUITE_BRIDGE_TOKEN — which the pty
    # daemon leaks from whichever agent started it, so daemon-spawned agents
    # tagged themselves "canvas" with no canvas session to attach to (the
    # bug-7 half-state, orch E2E 2026-08-06). Explicit beats inherited.
    context_env["LITEHARNESS_SPAWN_MODE"] = spawn_mode

    if spawn_mode == "split":
        # Spawn ALONGSIDE: split an existing canvas pane and boot the agent
        # visibly in the new split — the multiplexer pattern (the user,
        # 2026-08-06: "the whole point of the multiplexer is for the agents to
        # spawn alongside each other, in split panes"). Headless PTY is for
        # background work; when a human is watching, the fleet works on screen.
        my_id = resolved_parent
        agents_dir = config.get_root() / "agents"
        agents_dir.mkdir(parents=True, exist_ok=True)

        launch_parts = ["claude"]
        if resolved_model:
            launch_parts.extend(["--model", resolved_model])
        launch_parts.extend(["--permission-mode", permission_mode or "bypassPermissions"])
        if additional_args:
            launch_parts.append(additional_args)
        launch_cmd = " ".join(launch_parts)
        # Always — with no --cwd, target_dir is the SPAWNER's cwd. Guarding
        # this on `if cwd:` left the split in the Fleet pane shell's own cwd
        # (measured 2026-09-25: pty-11's shell started in the Fleet pane's
        # folder and only reached its --cwd through this Set-Location).
        safe_dir = target_dir.replace("'", "''")
        launch_cmd = f"Set-Location -LiteralPath '{safe_dir}'; {launch_cmd}"

        spawn_t0 = datetime.now(timezone.utc)
        split_res = _place_split(split_pane, my_id, split_direction, cwd=target_dir)
        new_session = (split_res.get("newSessionId")
                       if not split_res.get("error") and split_res.get("ok") is not False else None)
        placed_pane = split_res.get("paneId")
        mode_label = "new terminal pane" if split_res.get("newPane") else "split pane"
        brief_via_env = False
        spawned_leaf_id = None
        actual_spawn_mode = "split"
        if new_session:
            # ── Env rides the TYPED COMMAND — the only delivery that exists here.
            # A split leaf is a live PowerShell; /pty/write types into it, so
            # `$env:` assignments evaluated by that shell are inherited by the
            # claude process. Nothing else delivers env on this path (proven
            # 2026-08-07: a --tier leader spawn booted with the WORKER preamble
            # because the tier existed nowhere the SessionStart hook could see).
            # This closes tier/name/mode/brief delivery for splits with NO app
            # rebuild. NOTE: this is /pty/write into node-pty stdin — not the
            # pccontrol paste path that pre-expands $env: before it lands.
            env_delivery = dict(context_env)
            env_delivery["LITESUITE_CANVAS_SESSION"] = str(new_session)
            new_leaf = split_res.get("newLeafId")
            if new_leaf:
                env_delivery["LITESUITE_LEAF_ID"] = str(new_leaf)
            if placed_pane:
                env_delivery["LITESUITE_PANE_ID"] = str(placed_pane)
            # Brief travels as a FILE + env pointer so the SessionStart hook
            # injects it into context (the guaranteed-delivery channel) instead
            # of racing the TUI via a second typed message.
            if prompt:
                bootstrap = _generate_bootstrap(resolved_model, None, prompt, target_dir, env_delivery)
                if name:
                    bootstrap += (
                        f"\nNOTE: your name is already registered as {name} — "
                        f"do NOT pass --name when registering."
                    )
                brief_path = _write_spawn_brief(bootstrap)
                env_delivery["LITEHARNESS_SPAWN_BRIEF"] = str(brief_path)
                brief_via_env = True
            spawned_leaf_id = new_leaf
            if name:
                # Optimistic title until registration asserts the accepted name.
                rename_error = _rename_canvas_seat(str(new_session), name)
                if rename_error:
                    print(f"Warning: canvas title not updated: {rename_error}; registration will retry", file=sys.stderr)
            env_sets = "; ".join(
                f"$env:{k}='{str(v).replace(chr(39), chr(39) * 2)}'"
                for k, v in env_delivery.items()
                if v and (k.startswith("LITEHARNESS_") or k.startswith("LITESUITE_"))
            )
            # Env hygiene for the agent process: pane shells inherit the APP's
            # environment, and an app launched from an agent tool shell carries
            # NO_COLOR=1 (Claude Code sets it in its tool shells) — which turned
            # every fleet terminal monochrome on 2026-08-07. Clear it in the
            # typed launch so the agent renders color regardless of how the
            # host app was started; COLORTERM advertises what xterm.js truly is.
            env_hygiene = (
                "$env:NO_COLOR=$null; "
                "$env:COLORTERM='truecolor'"
            )
            env_sets = f"{env_hygiene}; {env_sets}" if env_sets else env_hygiene
            if env_sets:
                launch_cmd = f"{env_sets}; {launch_cmd}"
            # Let the fresh shell finish booting before typing — a command
            # written into a pwsh that has not printed its prompt yet is lost.
            time.sleep(1.5)
            w = _bridge_request("POST", "/pty/write", {
                "session_id": new_session,
                "data": launch_cmd + "\r",
            })
            if not w.get("ok"):
                print(f"Error: could not launch claude in the split — {w.get('error', 'write failed')}")
                sys.exit(1)
        else:
            # Placement exhausted safe options or creation is uncertain. Never
            # start another seat after an ambiguous failure.
            print(_split_refusal(split_res, split_pane))
            sys.exit(2 if split_res.get("error") == "grid_full" else 1)

        # "Launched", not "Spawned": until the seat registers nothing proves it
        # booted (T916-E: pty-4 died silently under a "Spawned … visible").
        print(f"Launching claude in a {mode_label}; registration/resume identity unverified:")
        print(f"  Canvas session: {new_session}")
        print(f"  Directory: {target_dir}")

        # The agent registers itself via hooks; only then do we know its UUID.
        # 🔴 T916 item 6: match ONLY on the canvas session THIS spawn minted
        # (the hook records LITESUITE_CANVAS_SESSION as canvas_session_id).
        # "Any presence file newer than t0" adopted whichever agent in the
        # fleet registered next: 2026-09-25 16:31 GripSmith's `--name Carmack`
        # spawn claimed PassLink's worker 5355bb64, sent it GripSmith's brief
        # (37a37ec8) and stamped tier=reviewer into its presence file.
        # A `--resume <id>` seat keeps its old canvas_session_id (the hook
        # never downgrades it, since an env pane may be inherited), so it is
        # adopted BY ID instead, once it has registered after this spawn began
        # (T916 B-1, Linus round 2 option a). The write below then points its
        # canvas_session_id at this new pane. `--continue` and a bare
        # `--resume` name no id: they fall to the canvas match and, if the seat
        # kept an old pane, end in SPAWN FAILED. Loud, not wrong.
        resume_id = resume_harness_id or _resumed_id(additional_args)
        new_uuid = None
        deadline = time.time() + 90
        while new_session and time.time() < deadline:
            if resume_id:
                new_uuid = resume_id if _registered_since(resume_id, spawn_t0) else None
            else:
                new_uuid = _find_spawned_presence("canvas_session_id", str(new_session))
            if new_uuid:
                break
            time.sleep(2)

        if not new_uuid:
            print(
                f"SPAWN FAILED: no seat registered from canvas session {new_session} "
                "within 90s. Do not report it as spawned. The pane may hold a dead or "
                "stuck claude; look at it, then free it with "
                f"`liteharness pty-kill {new_session}` before spawning again."
            )
            sys.exit(1)

        # Report resumable success only after persisting the actual native identity.
        from . import naming
        name_refused = False
        if name and not naming.get_override(new_uuid):
            if naming.is_name_taken(name, exclude_id=new_uuid):
                name_refused = True
            else:
                naming.set_override(new_uuid, name)
        if name:
            # A holder may have appeared during launch. Do not restore the
            # rejected request from the newly registered seat's presence row.
            resolved_name = (naming.generate_name(new_uuid) if name_refused
                             else naming.get_name(new_uuid))
        ppath = agents_dir / f"{new_uuid}.json"
        try:
            pdata = json.loads(ppath.read_text(encoding="utf-8"))
            if name:
                pdata["name"] = resolved_name
            if my_id and not pdata.get("spawned_by"):
                pdata["spawned_by"] = my_id
            if resolved_tier and resolved_tier != _roles.DEFAULT_ROLE:
                pdata.update(_roles.presence_fields(resolved_tier))
            pdata["spawn_mode"] = actual_spawn_mode
            pdata["canvas_session_id"] = new_session
            # Spatial identity: presence.pane_id is what the bridge's self-alias
            # resolver reads — writing it here means agents spawned INTO the
            # panel can themselves split it via paneId "self" (the multiplexer
            # compounds instead of dead-ending at one generation).
            if placed_pane:
                pdata["pane_id"] = str(placed_pane)
                if isinstance(pdata.get("spatial"), dict):
                    pdata["spatial"]["pane_id"] = str(placed_pane)
            if spawned_leaf_id and not pdata.get("leaf_id"):
                pdata["leaf_id"] = str(spawned_leaf_id)
            config.atomic_write_json(ppath, pdata)
        except (json.JSONDecodeError, OSError) as exc:
            print(f"SPAWN INCOMPLETE: session {new_session} registered as {new_uuid}, but identity update failed: {exc}")
            sys.exit(1)
        try:
            from .claude_identity import ClaudeTranscriptPending, record_registered_name
            if pdata.get('cli') not in ('claude-code', 'claude'):
                raise ValueError('Registered native CLI is not Claude')
            while True:
                try:
                    record_registered_name(pdata)
                    break
                except ClaudeTranscriptPending:
                    # SessionStart can publish presence before Claude creates
                    # its transcript. Spend only the registration budget left;
                    # ambiguity, contradictions and index errors never retry.
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        raise
                    if (not _registered_since(new_uuid, spawn_t0)
                            or not _owned_runtime_owner_live(new_uuid, pdata)):
                        raise ValueError('Registered Claude owner is stale, exited or PID-reused')
                    time.sleep(min(0.25, remaining))
                    if time.time() >= deadline:
                        raise
                    current = json.loads(ppath.read_text(encoding='utf-8'))
                    identity = ('agent_id', 'canvas_session_id', 'native_session_id', 'transcript_path',
                                'session_pid', 'session_process_started_at', 'registered_at',
                                'cli', 'name', 'cwd', 'backend', 'model')
                    if (not isinstance(current, dict)
                            or any(current.get(key) != pdata.get(key) for key in identity)
                            or not _owned_runtime_owner_live(new_uuid, current)):
                        raise ValueError('Registered Claude identity changed or owner exited while awaiting transcript')
                    pdata = current
        except (ValueError, OSError) as exc:
            print(f"SPAWN INCOMPLETE: session {new_session} registered as {new_uuid}, but saved-name/native identity is unavailable: {exc}; inspect, do not relaunch")
            sys.exit(1)
        print(f"Spawned: registered and resumable as {new_uuid}")
        print(f"  Agent ID: {new_uuid}")

        if brief_via_env:
            # Brief rode LITEHARNESS_SPAWN_BRIEF (file + env in the typed launch).
            # Print-then-delete in the hook doubles as a delivery RECEIPT: the
            # file being GONE proves the hook read it; still-present means the
            # injection never ran (3/3 idle boots shipped under an unverified
            # "delivered" claim on 2026-08-07 — never assert what you can check).
            if brief_path is not None and Path(brief_path).exists():
                print(
                    "  Brief: ⚠ NOT CONSUMED — the SessionStart hook never read "
                    f"{brief_path}; re-deliver via inbox: python -m liteharness.cli "
                    f'send {new_uuid} "<brief>" --from {my_id or "<your-id>"}'
                )
            else:
                print("  Brief: CONSUMED (SessionStart receipt — file unlinked by the hook)")
        else:
            # Brief via INBOX — the notification-carries-the-work channel (the
            # agent's watcher auto-starts; proven reliable 2026-08-06). Typed
            # delivery would race the TUI, and env delivery is impossible
            # post-boot on the /canvas/claude fallback. Generate WITHOUT --name:
            # the override is already set spawner-side, and a brief that says
            # "register --name X" invites the agent to overwrite it with an
            # improvised value (TrueSplit registered itself Worker-C, live).
            bootstrap = _generate_bootstrap(resolved_model, None, prompt, target_dir, context_env)
            if name:
                bootstrap += f"\nNOTE: your name is already registered as {name} — do NOT pass --name when registering."
            msg_id = inbox.send(
                from_agent=my_id or "spawner",
                to_agent=new_uuid,
                body=bootstrap,
            )
            print(f"  Brief delivered via inbox ({msg_id})")
        if name:
            # The name the seat ACTUALLY holds — the hook keeps a generated one
            # if the requested name was taken between our check and its boot.
            print(f"  Name: {naming.get_name(new_uuid)}")
        return

    if spawn_mode == "canvas":
        # Canvas mode: create a terminal pane inside LiteSuite via Agent Bridge.
        # The bridge's /pty/create creates a node-pty session + canvas panel.
        # The prompt travels as a brief FILE + env pointer (see _deliver_prompt)
        # — typing it raced TUI startup and could lose the whole prompt, and
        # embedding it in argv invites cmd.exe quote mangling. The `env` field
        # needs the bridge to forward it (agent-bridge fix 2026-08-06); against
        # an older running app the brief poll times out and the fallback types
        # the full bootstrap exactly as before.
        bootstrap = _generate_bootstrap(resolved_model, name, prompt, target_dir, context_env)
        brief_path = _write_spawn_brief(bootstrap)
        context_env["LITEHARNESS_SPAWN_BRIEF"] = str(brief_path)
        # The session id only exists after /pty/create, but env is fixed AT
        # create, so the seat is tagged with a token minted here instead; its
        # presence records it as provisional_id, which is what turn_seen reads.
        import uuid as _uuid
        spawn_token = f"canvas-spawn-{_uuid.uuid4().hex[:12]}"
        context_env["LITEHARNESS_PROVISIONAL_ID"] = spawn_token

        canvas_parts = ["claude"]
        if resolved_model:
            canvas_parts.extend(["--model", resolved_model])
        canvas_parts.extend(["--permission-mode", permission_mode or "bypassPermissions"])
        if additional_args:
            canvas_parts.append(additional_args)
        result = _bridge_request("POST", "/pty/create", {
            "shell": " ".join(canvas_parts),
            "cwd": target_dir,
            "env": context_env,
        })

        if not result.get("session_id"):
            print(f"Error: Canvas spawn failed — {result.get('error', 'no session_id returned')}")
            sys.exit(1)

        session_id = result["session_id"]
        agent_id = f"canvas-{session_id}"

        # Record spawn_mode in presence file so send-input auto-routes
        agents_dir = config.get_root() / "agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        presence_path = agents_dir / f"{agent_id}.json"
        config.atomic_write_json(presence_path, {
            "agent_id": agent_id,
            "spawn_mode": "canvas",
            "canvas_session_id": session_id,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "name": name,
            "model": resolved_model,
        })

        print(f"Spawned Claude session (canvas mode):")
        print(f"  Agent ID: {agent_id}")
        print(f"  Canvas session: {session_id}")

        # Unify canvas identity: the agent's own register must carry the pane
        # mapping, or click-to-terminal can never resolve its live presence.
        # Rides the nudge/fallback because session_id only exists post-create,
        # after the brief file is already written.
        canvas_line = f" IMPORTANT: when you register (step 2), ALSO pass: --canvas-session {session_id}"

        def _canvas_write(text: str) -> None:
            r = _bridge_request("POST", "/pty/write", {
                "session_id": session_id,
                "data": text + "\r",
            })
            if not r.get("ok"):
                raise RuntimeError(r.get("error", "pty/write failed"))

        t0 = time.time()
        status = _deliver_prompt(
            _canvas_write, lambda: _turn_seen_since("provisional_id", spawn_token, t0), brief_path,
            nudge=_SPAWN_NUDGE + canvas_line,
            fallback=bootstrap + canvas_line,
            boot_timeout=15,
        )
        print(f"  Prompt delivery: {status}")
    elif pty_mode:
        # PTY mode: spawn via ConPTY daemon for full stdin/stdout control.
        # Build a clean command without the prompt — the prompt is sent via
        # stdin after the session starts. This avoids nested-quote and
        # metacharacter issues in the daemon's command validation.
        from . import pty_daemon

        if not pty_daemon.ensure_daemon():
            print("Error: Could not start PTY daemon")
            sys.exit(1)

        if exec_cmd:
            pty_cmd = exec_cmd
        else:
            pty_parts = ["claude"]
            if resolved_model:
                pty_parts.extend(["--model", resolved_model])
            effective_perm = permission_mode or "bypassPermissions"
            pty_parts.extend(["--permission-mode", effective_perm])
            if additional_args:
                pty_parts.append(additional_args)
            pty_cmd = " ".join(pty_parts)

        # Brief file + env pointer BEFORE the daemon spawn — the session must
        # boot with LITEHARNESS_SPAWN_BRIEF already set for the SessionStart
        # hook to inject it. exec_cmd spawns run arbitrary processes with no
        # hooks, so they get no brief.
        brief_path = None
        bootstrap = ""
        if not exec_cmd:
            bootstrap = _generate_bootstrap(resolved_model, name, prompt, target_dir, context_env)
            brief_path = _write_spawn_brief(bootstrap)
            context_env["LITEHARNESS_SPAWN_BRIEF"] = str(brief_path)

        program, asked_backend, asked_model, asked_thinking = (
            _spawn_exec_request(model, exec_cmd) if exec_cmd else ("", None, None, None))
        agent_id = f"pty-{int(time.time())}-{os.getpid()}"
        # The daemon session id, passed through so the agent's own presence
        # records it — that link is what lets `kill <UUID>` find the daemon
        # session (the provisional pty-* record and the real UUID record were
        # otherwise never joined, making agents unkillable by their UUID).
        context_env["LITEHARNESS_PROVISIONAL_ID"] = agent_id
        # The seat may register before spawn returns: its claim requires this row.
        # Also supplies spawn_mode so send-input auto-routes.
        agents_dir = config.get_root() / "agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        presence_path = agents_dir / f"{agent_id}.json"
        config.atomic_write_json(presence_path, {
            "agent_id": agent_id,
            "spawn_mode": "pty",
            "started_at": datetime.now(timezone.utc).isoformat(),
            # A placeholder must not claim the owned seat's name without its PID:
            # strict registration would refuse the real child as a conflicting owner.
            "name": agent_id if program == "litetui" else name,
            "model": resolved_model,
        })

        result = pty_daemon.send_command({
            "cmd": "spawn",
            "agent_id": agent_id,
            "cli_cmd": pty_cmd,
            "cwd": target_dir,
            "name": name,
            "env": context_env,
        })

        if not result.get("ok"):
            presence_path.unlink(missing_ok=True)
            print(f"Error: {result.get('error', 'unknown')}")
            sys.exit(1)

        if program == "litetui":
            try:
                try:
                    why = _verify_pty_seat(agent_id, config.get_root(), backend=asked_backend,
                                           model=asked_model, thinking=asked_thinking)
                except Exception as exc:
                    why = f"SEAT FAILED VERIFY: {agent_id}: {exc}"
                if why:
                    print(f"SPAWN REFUSED: {why}")
                    try:
                        killed = pty_daemon.send_command({
                            "cmd": "kill", "agent_id": agent_id,
                            "origin": {"source": "liteharness-spawn-floor", "actor_id": resolved_parent},
                        })
                        if not killed.get("ok"):
                            raise RuntimeError(killed.get("error", "daemon did not confirm kill"))
                    except Exception as exc:
                        print(f"FATAL CLEANUP FAILED for PTY {agent_id}: {exc}")
                    sys.exit(2)
            finally:
                # The UUID row owns a verified join. On refusal, remove the
                # launcher's placeholder even when daemon cleanup itself failed.
                presence_path.unlink(missing_ok=True)

        kind = "process" if exec_cmd else "Claude session"
        print(f"Spawned {kind} (PTY mode):")
        print(f"  Agent ID: {agent_id}")
        print(f"  Directory: {target_dir}")
        if name:
            print(f"  Name: {name}")
        print(f"  Mode: PTY (use send-input/read-output to control)")

        if not exec_cmd:
            # Daemon commands are HYPHENATED. The old delivery here sent
            # "send_input" (underscore), got {"error": "unknown command"} back
            # on EVERY spawn, and swallowed it (success-only print) — the PTY
            # bootstrap was never delivered at all. The "spawn race" of
            # 2026-08-06 was this silent dispatch mismatch.
            def _pty_write(text: str) -> None:
                r = pty_daemon.send_command({
                    "cmd": "send-input",
                    "agent_id": agent_id,
                    "text": text,
                })
                if not r.get("ok"):
                    raise RuntimeError(r.get("error", "send-input failed"))

            t0 = time.time()
            status = _deliver_prompt(
                _pty_write, lambda: _turn_seen_since("provisional_id", agent_id, t0), brief_path,
                nudge=_SPAWN_NUDGE,
                fallback=bootstrap,
                boot_timeout=45,
            )
            print(f"  Prompt delivery: {status}")
    else:
        # Terminal mode: spawn via Windows Terminal (visible, detached).
        # context_env rides the process environment (wt → shell → claude) so
        # requested-name/tier/spawned_by reach the hooks; the prompt itself
        # stays on argv here — no PTY channel exists to type into.
        term_env = {**os.environ, **context_env}
        if sys.platform == "win32":
            wt_title = name or "agent"
            spawn_cmd = f'start wt --title "{wt_title}" --suppressApplicationTitle -d "{target_dir}" cmd /k {claude_str}'
            subprocess.Popen(
                spawn_cmd, shell=True, env=term_env,
                creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        else:
            subprocess.Popen(
                f"cd {target_dir} && {claude_str}",
                shell=True, start_new_session=True, env=term_env,
            )
        print(f"Spawned Claude session:")

    print(f"  Directory: {target_dir}")
    if resolved_model:
        print(f"  Model: {resolved_model}")
    if permission_mode:
        print(f"  Permission mode: {permission_mode}")
    if worktree:
        print(f"  Worktree: yes")
    if name:
        print(f"  Name: {name}")
    if pty_mode:
        print(f"  Mode: PTY (use send-input/read-output to control)")
    if prompt:
        print(f"  Prompt: {prompt[:80]}")


def cmd_send_input(agent_id: str, text: str, headed: bool = False) -> None:
    """Send text to a session's stdin. Auto-detects canvas vs PTY vs headed mode."""
    if text.strip().lower() in ("/exit", "/exit\r", "/exit\n"):
        print("Error: /exit is blocked — use /clear to reset sessions, or pty-kill to terminate")
        sys.exit(1)
    if headed:
        from . import terminal_automation as wt

        parts = agent_id.split(":", 1)
        if len(parts) != 2:
            print("Error: --headed requires <window_handle>:<pane_id> as agent-id")
            sys.exit(1)
        handle, pane_id = int(parts[0]), int(parts[1])
        ok = wt.send_input(handle, pane_id, text, auto_enter=True)
        if ok:
            print(f"Sent to pane {handle}:{pane_id}: {text.strip()[:80]}")
        else:
            print("Error: pane not found or send failed")
            sys.exit(1)
        return

    # Auto-detect spawn mode from presence file
    spawn_mode = _get_agent_spawn_mode(agent_id)

    if spawn_mode == "canvas":
        # Canvas mode: route through LiteSuite Agent Bridge
        agents_dir = config.get_root() / "agents"
        presence_path = agents_dir / f"{agent_id}.json"
        try:
            presence = json.loads(presence_path.read_text(encoding="utf-8"))
            session_id = presence.get("canvas_session_id")
        except (json.JSONDecodeError, OSError):
            session_id = None

        if not session_id:
            print(f"Error: Agent {agent_id} has spawn_mode=canvas but no canvas_session_id")
            sys.exit(1)

        if not text.endswith("\r") and not text.endswith("\n"):
            text += "\r"

        result = _bridge_request("POST", "/pty/write", {
            "session_id": session_id,
            "data": text,
        })
        if result.get("ok"):
            print(f"Sent to {agent_id} (canvas): {text.strip()[:80]}")
        else:
            print(f"Error: {result.get('error', 'unknown')}")
            sys.exit(1)
        return

    # PTY mode (default for non-canvas)
    from . import pty_daemon

    if not pty_daemon.is_daemon_running():
        print("Error: PTY daemon is not running. Start with: liteharness pty-daemon")
        sys.exit(1)

    result = pty_daemon.send_command({
        "cmd": "send-input",
        "agent_id": agent_id,
        "text": text,
    })

    if result.get("ok"):
        print(f"Sent to {agent_id}: {text.strip()[:80]}")
    else:
        print(f"Error: {result.get('error', 'unknown')}")
        sys.exit(1)


def cmd_read_output(agent_id: str, lines: int = 50, headed: bool = False) -> None:
    """Read output from a session. Auto-detects canvas vs PTY vs headed mode."""
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if headed:
        from . import terminal_automation as wt

        parts = agent_id.split(":", 1)
        if len(parts) != 2:
            print("Error: --headed requires <window_handle>:<pane_id> as agent-id")
            sys.exit(1)
        handle, pane_id = int(parts[0]), int(parts[1])
        buf = wt.read_buffer(handle, pane_id)
        if buf is None:
            print("Error: pane not found or buffer empty")
            sys.exit(1)
        if lines > 0:
            buf_lines = buf.splitlines()
            print("\n".join(buf_lines[-lines:]))
        else:
            print(buf)
        return

    # Auto-detect spawn mode from presence file
    spawn_mode = _get_agent_spawn_mode(agent_id)

    if spawn_mode == "canvas":
        agents_dir = config.get_root() / "agents"
        presence_path = agents_dir / f"{agent_id}.json"
        try:
            presence = json.loads(presence_path.read_text(encoding="utf-8"))
            session_id = presence.get("canvas_session_id")
        except (json.JSONDecodeError, OSError):
            session_id = None

        if not session_id:
            print(f"Error: Agent {agent_id} has spawn_mode=canvas but no canvas_session_id")
            sys.exit(1)

        result = _bridge_request("POST", "/pty/read", {
            "session_id": session_id,
        })

        if result.get("output") is not None:
            output = result["output"]
            if lines > 0:
                out_lines = output.splitlines()
                print("\n".join(out_lines[-lines:]))
            else:
                print(output)
        elif result.get("error"):
            print(f"Error: {result['error']}")
            sys.exit(1)
        return

    # PTY mode (default for non-canvas)
    from . import pty_daemon

    if not pty_daemon.is_daemon_running():
        print("Error: PTY daemon is not running. Start with: liteharness pty-daemon")
        sys.exit(1)

    result = pty_daemon.send_command({
        "cmd": "read-output",
        "agent_id": agent_id,
        "lines": lines,
    })

    if result.get("ok"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        print(result.get("output", ""))
        if not result.get("alive"):
            print(f"\n[session {agent_id} has exited]")
    else:
        print(f"Error: {result.get('error', 'unknown')}")
        sys.exit(1)


def cmd_wt_list_panes(fmt: str = "text") -> None:
    """List all Windows Terminal panes via UIAutomation."""
    from . import terminal_automation as wt

    windows = wt.list_panes()
    if not windows:
        print("No Windows Terminal windows found.")
        return

    if fmt == "json":
        print(json.dumps(windows, indent=2))
        return

    for w in windows:
        print(f"Window {w['handle']} — \"{w.get('title', '')}\" (pid {w['pid']})")
        for pane in w.get("panes", []):
            focused = " [focused]" if pane.get("focused") else ""
            print(f"  Pane {pane['id']}: {pane.get('title', '')}{focused} ({pane.get('class_name', '')})")
        attribution = w.get("shell_attribution", "")
        if attribution == "none":
            print("  Shells: (unattributed — shared WT process, no binding evidence)")
        elif attribution:
            print(f"  Shells ({attribution}):")
        for shell in w.get("shells", []):
            print(f"    Shell: {shell.get('name', '')} (pid {shell.get('pid', '?')})")


def cmd_wt_focus(window_handle: int, pane_id: int) -> None:
    """Focus a specific Windows Terminal pane."""
    from . import terminal_automation as wt

    ok = wt.focus_pane(window_handle, pane_id)
    if ok:
        print(f"Focused pane {window_handle}:{pane_id}")
    else:
        print("Error: pane not found")
        sys.exit(1)


def cmd_codex_desktop_list(fmt: str = "text") -> None:
    """List visible Codex Desktop windows."""
    from . import desktop_automation

    windows = desktop_automation.list_codex_windows()
    if fmt == "json":
        print(json.dumps(windows, indent=2))
        return
    if not windows:
        print("No visible Codex Desktop windows found.")
        return
    for window in windows:
        rect = window.get("rect", {})
        print(
            f"Codex Desktop {window.get('handle')} "
            f"pid={window.get('pid')} title=\"{window.get('title', '')}\" "
            f"rect={rect.get('left')},{rect.get('top')} "
            f"{rect.get('width')}x{rect.get('height')}"
        )


def cmd_codex_desktop_send(
    text: str,
    *,
    submit: bool = True,
    restore_mouse: bool = True,
    window_handle: int | None = None,
    click_x: int | None = None,
    click_y: int | None = None,
    dry_run: bool = False,
    probe_only: bool = False,
    verify_paste: bool = True,
) -> None:
    """Paste text into Codex Desktop, then restore the user's cursor."""
    from . import desktop_automation

    try:
        result = desktop_automation.send_to_codex_desktop(
            text,
            submit=submit,
            restore_mouse=restore_mouse,
            window_handle=window_handle,
            click_x=click_x,
            click_y=click_y,
            dry_run=dry_run,
            probe_only=probe_only,
            verify_paste=verify_paste,
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    if not result or not result.get("ok"):
        result = result or {}
        error = result.get("error", "unknown")
        print(f"Error: DELIVERY FAILED ({error})", file=sys.stderr)
        holder = result.get("foreground_holder") or {}
        if holder:
            print(
                f"  foreground held by {holder.get('process', '?')} "
                f"pid={holder.get('pid', '?')} \"{holder.get('title', '')}\"",
                file=sys.stderr,
            )
        if result.get("readback_preview"):
            print(f"  composer readback: {result['readback_preview']!r}", file=sys.stderr)
        print(
            "  Nothing was submitted. The message is NOT delivered — treat it as "
            "DEFERRED and retry once the Codex Desktop window can take focus.",
            file=sys.stderr,
        )
        sys.exit(1)

    click = result.get("click", {})
    window = result.get("window", {})
    mode = "Dry run" if dry_run else ("Probe" if probe_only else "Sent")
    verified = ""
    if not dry_run and not probe_only:
        verified = (
            f"; foreground_verified={result.get('foreground_verified')}"
            f" paste_verified={result.get('paste_verified')}"
        )
    print(
        f"{mode} for Codex Desktop {window.get('handle')} "
        f"at ({click.get('x')}, {click.get('y')}); "
        f"restore_mouse={result.get('restore_mouse', result.get('restored_mouse'))}"
        f"{verified}"
    )


def cmd_codex_desktop_target(window_handle: int | None = None) -> None:
    """Mark Codex Desktop as the Codex inbox watcher's delivery target."""
    from . import desktop_automation

    def current_codex_agent_id() -> str:
        env_agent_id = os.environ.get("LITEHARNESS_AGENT_ID", "").strip()
        if env_agent_id.startswith("codex-"):
            return env_agent_id

        for env_name in ("CODEX_THREAD_ID", "WT_SESSION"):
            session_key = os.environ.get(env_name, "").strip()
            if not session_key:
                continue
            safe_key = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in session_key)
            session_path = config.get_root() / "codex_sessions" / f"{safe_key}.json"
            if not session_path.exists():
                continue
            try:
                data = json.loads(session_path.read_text(encoding="utf-8"))
                agent_id = data.get("agent_id")
                if isinstance(agent_id, str) and agent_id.startswith("codex-"):
                    return agent_id
            except (json.JSONDecodeError, OSError):
                pass

        codex_agent_path = config.get_root() / "codex_agent.json"
        if codex_agent_path.exists():
            try:
                data = json.loads(codex_agent_path.read_text(encoding="utf-8"))
                agent_id = data.get("agent_id")
                if isinstance(agent_id, str) and agent_id.startswith("codex-"):
                    return agent_id
            except (json.JSONDecodeError, OSError):
                pass
        return config.get_agent_id()

    windows = desktop_automation.list_codex_windows()
    if not windows:
        print("Error: no visible Codex Desktop window found")
        sys.exit(1)

    selected = None
    if window_handle is not None:
        for window in windows:
            if int(window.get("handle", 0)) == window_handle:
                selected = window
                break
        if selected is None:
            print(f"Error: Codex Desktop window handle not found: {window_handle}")
            sys.exit(1)
    else:
        selected = windows[0]

    agent_id = current_codex_agent_id()
    # The inbox watcher reads the per-agent target file
    # (codex_inbox_<slug>_target.json), not the legacy codex_inbox_target.json.
    slug = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in agent_id)
    target_dir = Path.home() / ".codex" / "memories" / "liteharness"
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / f"codex_inbox_{slug}_target.json"
    payload = {
        "mode": "codex-desktop",
        "window_handle": selected.get("handle"),
        "window_title": selected.get("title", ""),
        "rect": selected.get("rect"),
        "agent_id": agent_id,
        "captured_at": time.time(),
        "captured_via": "cli-codex-desktop-target",
    }
    target_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"Codex Desktop target set: {selected.get('handle')} -> {target_path}")


def cmd_stop_watch(args: list[str]) -> None:
    """`liteharness stop-watch on|off|add|remove|list` (T660).

    The flag is separate from the watch list on purpose: turning forwarding off
    must not cost anyone their list, and turning it on must not start forwarding
    for seats nobody asked about.
    """
    from . import stop_forward

    sub = args[0] if args else "list"
    if sub == "on":
        stop_forward.set_enabled(True)
        print("stop forwarding: ENABLED")
    elif sub == "off":
        stop_forward.set_enabled(False)
        print("stop forwarding: disabled")
    elif sub == "add":
        if len(args) < 3:
            print("Usage: liteharness stop-watch add <seat-id> <orchestrator-id>")
            sys.exit(1)
        stop_forward.add_watch(args[1], args[2])
        print(f"watching {args[1][:8]} -> {args[2][:8]}")
    elif sub == "remove":
        if len(args) < 2:
            print("Usage: liteharness stop-watch remove <seat-id> [orchestrator-id]")
            sys.exit(1)
        stop_forward.remove_watch(args[1], args[2] if len(args) > 2 else None)
        print(f"stopped watching {args[1][:8]}")
    elif sub == "list":
        data = stop_forward.load()
        print(f"enabled: {data.get('enabled')}")
        watch = data.get("watch") or {}
        if not watch:
            print("  (no seats watched)")
        for seat, watchers in sorted(watch.items()):
            print(f"  {seat} -> {', '.join(watchers)}")
    else:
        print("Usage: liteharness stop-watch on|off|add|remove|list")
        sys.exit(1)


def cmd_pty_list() -> None:
    """List all PTY sessions."""
    from . import pty_daemon

    if not pty_daemon.is_daemon_running():
        print("PTY daemon is not running.")
        return

    result = pty_daemon.send_command({"cmd": "list"})
    if not result.get("ok"):
        print(f"Error: {result.get('error', 'unknown')}")
        return

    sessions = result.get("sessions", [])
    if not sessions:
        print("No active PTY sessions.")
        return

    print(f"Active PTY sessions ({len(sessions)}):")
    for s in sessions:
        status = "alive" if s.get("alive") else "dead"
        name = s.get("name") or "unnamed"
        print(f"  [{status}] {s['agent_id']} ({name}) — {s.get('cwd', '?')}")


def _resolve_kill_target(arg: str) -> tuple[str, dict, list[str]]:
    """(agent id, presence, ambiguous ids) for a UUID, a canvas session (pty-N-ts), a canvas
    provisional id (canvas-<sid>) or a daemon id (pty-<ts>-<pid>).

    A canvas session id looks like a daemon id and has no presence file of its
    own, so a bare `pty-14-…` used to load {} and find no route (T916 item 7).
    The real seat's presence carries it as canvas_session_id or provisional_id.
    More than one seat carrying the id is AMBIGUOUS (a pty child can inherit
    its daemon-starter's LITESUITE_CANVAS_SESSION): all of them are returned
    and nothing is picked (Linus M-3).
    """
    agents_dir = config.get_root() / "agents"
    direct = agents_dir / f"{arg}.json"
    sid = arg[len("canvas-"):] if arg.startswith("canvas-") else arg
    found: list[tuple[str, dict]] = []
    for p in agents_dir.glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if not isinstance(data, dict):
            continue
        if p == direct or data.get("canvas_session_id") == sid or data.get("provisional_id") == arg:
            found.append((p.stem, data))
    # The seat's own UUID record beats the spawner's provisional pty-/canvas- one.
    seats = [f for f in found if not f[0].startswith(("pty-", "canvas-"))] or found
    if len(seats) > 1:
        return arg, {}, sorted(f[0] for f in seats)
    return (*seats[0], []) if seats else (arg, {}, [])


def _live_owner_pid(presence: dict) -> int | None:
    """presence.session_pid, only while it is still the process that registered.

    Never presence.pid: that is the SessionStart hook's own process, dead within
    milliseconds, and its number is free for Windows to hand to anything else.
    A session_pid is trusted only if that process was created BEFORE the seat
    registered; a later create time means the number was reused. registered_at,
    not started_at: started_at survives a resume, whose claude is newer (T916 fix
    cycle 1, Linus M-2).
    """
    import psutil
    if presence.get("exited_at"):  # T0236: swept offline, or self-declared exit: process is gone
        return None
    try:
        pid = int(presence.get("session_pid") or 0)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    try:
        created = psutil.Process(pid).create_time()
        registered = datetime.fromisoformat(
            str(presence.get("registered_at") or presence.get("started_at"))
        ).timestamp()
    except (psutil.Error, ValueError, TypeError):
        return None
    return pid if created <= registered + 5 else None


def _kill_pid_tree(pid: int) -> bool:
    try:
        if sys.platform == "win32":
            # Not `taskkill /T`: it follows stale ParentProcessIds through pid
            # reuse and can reach the PTY daemon (T1337, proctree.py).
            from .proctree import kill_true_tree
            return kill_true_tree(pid)
        os.kill(pid, 15)
        return True
    except Exception:
        return False


def cmd_pty_kill(agent_id: str) -> None:
    """Kill an agent session: its claude process first, then its terminal.

    Accepts a real agent UUID, a canvas session id (pty-N-ts), a canvas
    provisional id (canvas-*) or a daemon id (pty-<ts>-<pid>); each resolves to
    the seat's presence (_resolve_kill_target). Every route that applies runs:
      1. session_pid (owning claude, reuse-checked) -> OS tree kill
      2. canvas_session_id                          -> bridge DELETE /pty/<sid>
      3. daemon id (given or linked provisional)    -> pty daemon kill
    The claude goes first because closing the shell under it can leave it
    running with no terminal.
    """
    from . import pty_daemon

    resolved, presence, ambiguous = _resolve_kill_target(agent_id)
    if ambiguous:
        print(f"Error: {agent_id} matches {len(ambiguous)} seats: {', '.join(ambiguous)}. "
              "Nothing was killed. Kill one by its agent id.")
        sys.exit(1)
    killed_via: list[str] = []

    owner = _live_owner_pid(presence)
    if owner:
        from .seat_lifecycle import append, identity
        append({"event": "kill_requested", **identity(presence),
                "owner": "liteharness-cli", "origin": {
                    "source": "pty-kill:OS-process-tree", "actor_id": config.get_agent_id()}})
    if owner and _kill_pid_tree(owner):
        killed_via.append(f"session_pid {owner}")

    # A pane is closed only for a seat that runs in one, or when the caller
    # named the pane. A pty child can carry an INHERITED canvas_session_id,
    # the pane of whoever started the daemon, which is not its own (M-3).
    named_sid = agent_id[len("canvas-"):] if agent_id.startswith("canvas-") else agent_id
    canvas_sid = presence.get("canvas_session_id")
    if not (canvas_sid and (presence.get("spawn_mode") in ("canvas", "split") or canvas_sid == named_sid)):
        canvas_sid = agent_id[len("canvas-"):] if agent_id.startswith("canvas-") else None
    if canvas_sid:
        result = _bridge_request("DELETE", f"/pty/{canvas_sid}", None,
                                 lifecycle_origin="liteharness-pty-kill")
        if result.get("success") or result.get("ok"):
            killed_via.append(f"canvas session {canvas_sid}")

    daemon_id = presence.get("provisional_id") or (agent_id if agent_id.startswith("pty-") else "")
    if (daemon_id and str(daemon_id).startswith("pty-") and daemon_id != canvas_sid
            and pty_daemon.is_daemon_running()):
        result = pty_daemon.send_command({"cmd": "kill", "agent_id": daemon_id,
                                          "origin": {"source": "liteharness-pty-kill",
                                                     "actor_id": config.get_agent_id()}})
        if result.get("ok"):
            killed_via.append(f"daemon session {daemon_id}")

    label = agent_id if resolved == agent_id else f"{agent_id} ({resolved})"
    if killed_via:
        print(f"Killed {label} via {', '.join(killed_via)}")
    else:
        print(
            f"Error: no kill route found for {label} — no live session_pid, "
            f"no canvas session and no daemon session."
        )
        sys.exit(1)


def _dedupe_by_session_pid(agents: list) -> tuple:
    """Collapse rows that describe ONE process. Returns (kept, superseded).

    `/resume` boots with a throwaway session id, SessionStart registers it, then
    the resume adopts the real id and registers AGAIN -- two rows, one process,
    ~13 seconds apart (measured 2026-08-19: pid 61112 GrimShard 14:56:31 then
    the orchestrator 14:56:45; pid 269264 LongRivet 14:56:08 then OpenBolt 14:56:20).

    The existing liveness check cannot catch this: BOTH rows carry the same
    LIVE pid, so `_pid_alive` is correctly True for each. A filter that asks
    "is this dead?" can never collapse two rows that are both alive.

    The LATER registration wins -- that is the id the session actually adopted;
    the earlier one is the throwaway it booted with.

    Rows with no session_pid are NEVER grouped. They would all collapse into a
    single bucket and the roster would lose every agent whose owner is unknown,
    which is the opposite failure and a worse one.
    """
    by_pid: dict = {}
    kept: list = []
    for a in agents:
        pid = a.get("session_pid")
        if not pid:
            kept.append(a)          # unknown owner: never grouped
            continue
        prev = by_pid.get(pid)
        if prev is None:
            by_pid[pid] = a
            continue
        # keep the later registration; the earlier is the resume throwaway
        if str(a.get("registered_at") or "") > str(prev.get("registered_at") or ""):
            by_pid[pid] = a
    superseded = [a for a in agents
                  if a.get("session_pid") and by_pid.get(a["session_pid"]) is not a]
    kept.extend(by_pid.values())
    return kept, superseded


def cmd_discover(count: int = 100, include_all: bool = False) -> None:
    """Discover live agents.

    Liveness matches the desktop (harness-presence.ts) as a single source of
    truth: an agent is live only with a fresh heartbeat AND an alive owning
    session_pid. This excludes orphaned watchers (dead session, lingering watch
    process) that heartbeat forever.

    The old default was count=5, applied as an unconditional `agents[:5]` slice
    whose length was then printed as the total. That header was not a count of
    the fleet, it was the truncation constant describing itself: with 15 agents
    registered it printed "Active agents (5)", and the ten it dropped were
    indistinguishable from ten that did not exist. Pass include_all=True to list
    non-live presence files too (ghosts, exited, stale) for debugging.
    """
    from .hooks import _pid_alive

    DISCOVER_STALE_SECONDS = 600  # mirror DEFAULT_PRESENCE_STALE_MS (10 min)

    def _is_live(a: dict) -> bool:
        if a.get("exited_at"):
            return False
        if a.get("_age_seconds", float("inf")) > DISCOVER_STALE_SECONDS:
            return False
        session_pid = a.get("session_pid")
        if not session_pid:
            # ABSENT IS NOT DEAD. The upstream version returned False here, which
            # is only safe once every writer records an owner. Measured against a
            # real fleet the moment the writer landed: 11 of 15 presence files had
            # no session_pid, including six agents that had heartbeated 6 seconds
            # earlier -- and long-running watchers hold the OLD module in memory,
            # so they keep writing owner-less presence until they restart. Being
            # strict here reported 2 live out of ~9 and dropped this very session
            # from its own roll call. Unknown owner falls back to freshness; only
            # a recorded-and-dead pid is provably a ghost.
            return True
        return _pid_alive(session_pid)

    agents_dir = config.get_root() / "agents"
    if not agents_dir.exists():
        print("No agents directory. Run 'liteharness init' first.")
        return

    now = time.time()
    agents = []
    unreadable: list[str] = []

    for f in agents_dir.glob("*.json"):
        if f.name.endswith(".tmp"):  # a write in flight, not an agent
            continue
        try:
            agent = json.loads(f.read_text(encoding="utf-8"))
            last_seen = datetime.fromisoformat(agent.get("last_seen", "")).timestamp()
            agent["_age_seconds"] = now - last_seen
            agents.append(agent)
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            # An unreadable presence file used to vanish here without a word, so a
            # live agent simply stopped existing in the roll call. the orchestrator's own
            # file was torn by a concurrent write and it took reading the raw bytes
            # to notice. A count that silently omits its failures is not a count.
            unreadable.append(f"{f.name}: {type(exc).__name__}")
            continue

    if include_all:
        current_ids = {a.get("agent_id") for a in agents}
        for retired in (config.get_root() / "retired-agents").glob("*.json"):
            try:
                row = json.loads(retired.read_text(encoding="utf-8"))
                if row.get("agent_id") not in current_ids:
                    row["_retired_identity"] = True  # archive, not proof of observed exit
                    row["_age_seconds"] = now - datetime.fromisoformat(row["retired_at"]).timestamp()
                    agents.append(row)
            except (OSError, ValueError, KeyError):
                unreadable.append(f"retired/{retired.name}: unreadable")

    # Parent tier is lineage evidence, even when its row is stale or outside the
    # display limit. Capture it before filtering so restarted children stay visible.
    orchestrator_ids = {a.get("agent_id") for a in agents if _roles.row_role(a, "") == "orchestrator"}

    # Sort by most recent, then apply liveness filter (unless include_all).
    agents.sort(key=lambda a: a.get("_age_seconds", float("inf")))
    if not include_all:
        agents = [a for a in agents if _is_live(a)]
    # Collapse /resume double-registrations. NOT silent: a dropped row that
    # nothing reports is how a roster gets quietly "fixed" into being wrong
    # in a new way.
    superseded: list = []
    if not include_all:
        agents, superseded = _dedupe_by_session_pid(agents)
        agents.sort(key=lambda a: a.get("_age_seconds", float("inf")))
    agents = agents[:count]

    if unreadable:
        print(f"WARNING: {len(unreadable)} presence file(s) unreadable and NOT counted below:")
        for entry in unreadable:
            print(f"  ! {entry}")

    if not agents:
        print("No active agents found.")
        return

    # Build PID → window handle map for terminal linking
    pid_handle_map: dict[int, int] = {}
    try:
        from . import terminal_automation as wt
        for window in wt.list_panes():
            handle = window.get("handle", 0)
            for shell in window.get("shells", []):
                pid = shell.get("pid", 0)
                if pid:
                    pid_handle_map[pid] = handle
    except Exception:
        pass

    def _find_ancestor_handle(start_pid: int) -> int | None:
        """Walk process tree up to 5 levels to find a PID in the handle map."""
        try:
            import psutil
            pid = start_pid
            for _ in range(5):
                if pid in pid_handle_map:
                    return pid_handle_map[pid]
                proc = psutil.Process(pid)
                pid = proc.ppid()
                if pid <= 1:
                    break
        except Exception:
            pass
        return None

    header = "Agents" if include_all else "Active agents"
    print(f"{header} ({len(agents)}):")
    if superseded:
        from . import naming as _naming
        print(f"  ({len(superseded)} superseded by a later registration on the same PID:",
              ", ".join(f"{_naming.get_name(a.get('agent_id',''))}/{a.get('session_pid')}"
                        for a in superseded) + ")")
    from .seat_lifecycle import records as lifecycle_records, latest_for, log_path
    try:
        death_records = lifecycle_records() if include_all else []
    except (OSError, ValueError) as exc:
        print(f"WARNING: lifecycle evidence unavailable: {exc}")
        death_records = []
    for a in agents:
        age = int(a.get("_age_seconds", 0))
        if age < 60:
            age_str = f"{age}s ago"
        elif age < 3600:
            age_str = f"{age // 60}m ago"
        else:
            age_str = f"{age // 3600}h ago"

        # PID-aware status: a fresh heartbeat alone isn't "active" — a dead
        # session_pid means the watcher is orphaned and the agent is a ghost.
        # The old rule was `age < 43200` (12h), so a corpse read as [active]
        # for half a day.
        if a.get("_retired_identity"):
            status = "ghost-archived"
        elif a.get("status") == "offline":
            status = "offline"
        elif a.get("exited_at"):
            status = "exited"
        elif _is_live(a):
            status = "active"
        else:
            status = "ghost"
        from . import naming
        agent_name = naming.get_name(a.get('agent_id', ''))
        loop2_flag = (
            "  ⚠ started by the orchestrator but not an owner (THE LOOP 2)"
            if a.get("spawned_by") in orchestrator_ids and _roles.row_role(a, "") != "owner"
            else ""
        )

        # Show spawn mode and handle info
        spawn_mode = a.get("spawn_mode", "")
        handle_info = ""
        if spawn_mode == "canvas":
            canvas_sid = a.get("canvas_session_id", "")
            handle_info = f" canvas:{canvas_sid[:8]}" if canvas_sid else " canvas"
        else:
            agent_pid = a.get("session_pid") or a.get("pid", 0)
            if agent_pid and pid_handle_map:
                found_handle = _find_ancestor_handle(agent_pid)
                if found_handle is not None:
                    handle_info = f" wt={found_handle}:2"
            if spawn_mode == "pty":
                handle_info = f" pty{handle_info}"

        tier = _roles.row_role(a)
        # Show spatial data if available
        spatial = a.get("spatial", {})
        spatial_info = ""
        if spatial.get("pane_id"):
            spatial_info += f" pane={spatial['pane_id']}"
        if spatial.get("leaf_id"):
            spatial_info += f" leaf={spatial['leaf_id'][:8]}"
        thinking = f" think:{a['thinking_level']}" if a.get("thinking_level") else ""
        parent = f" spawned by {a['spawned_by']}" if a.get("spawned_by") else ""
        evidence = latest_for(a, death_records) if status != "active" else None
        lifecycle_link = f" lifecycle={log_path()}#{evidence['record_id']}" if evidence else ""
        print(f"  [{status}] {agent_name} ({a.get('agent_id', '?')}) {tier} {a.get('cli', '?')}/{a.get('model', '?')}{thinking} — {age_str}{handle_info}{spatial_info}{parent}{loop2_flag}{lifecycle_link}")


def cmd_rag() -> None:
    """Dispatch: liteharness rag <action> [query] [--top-k N] [--scope S] [--tier T] [--source S]"""
    from .rag.engine import litesuite_rag

    args = sys.argv[2:]
    if not args:
        result = litesuite_rag(action="help")
        print(json.dumps(result, indent=2))
        return

    action = args[0]
    query = ""
    top_k = 8
    scope = "project"
    tier = "worker"
    source = "all"
    root = None
    force = False
    strategy = "auto"
    bm25_weight = None
    variations = 3

    i = 1
    while i < len(args):
        arg = args[i]
        if arg == "--top-k" and i + 1 < len(args):
            top_k = int(args[i + 1])
            i += 2
        elif arg == "--scope" and i + 1 < len(args):
            scope = args[i + 1]
            i += 2
        elif arg == "--tier" and i + 1 < len(args):
            tier = args[i + 1]
            i += 2
        elif arg == "--source" and i + 1 < len(args):
            source = args[i + 1]
            i += 2
        elif arg == "--root" and i + 1 < len(args):
            root = args[i + 1]
            i += 2
        elif arg == "--strategy" and i + 1 < len(args):
            strategy = args[i + 1]
            i += 2
        elif arg == "--bm25-weight" and i + 1 < len(args):
            bm25_weight = float(args[i + 1])
            i += 2
        elif arg == "--variations" and i + 1 < len(args):
            variations = int(args[i + 1])
            i += 2
        elif arg == "--force":
            force = True
            i += 1
        elif not arg.startswith("--") and not query:
            query = arg
            i += 1
        else:
            i += 1

    result = litesuite_rag(
        action=action,
        query=query,
        top_k=top_k,
        scope=scope,
        tier=tier,
        source=source,
        root=root,
        force=force,
        strategy=strategy,
        bm25_weight=bm25_weight,
        variations=variations,
    )
    print(json.dumps(result, indent=2))


def cmd_install() -> None:
    """Install the LiteHarness skills+agents catalog into a CLI's canonical dir.

    Usage:
      liteharness install --list [--json]                 List detected CLIs + paths
      liteharness install --cli <name> [--path PATH] [--dry-run] [--json]
    """
    from pathlib import Path

    from liteharness import installers as _inst

    args = sys.argv[2:]
    if not args or args[0] in ("--help", "-h", "help"):
        print("Usage:")
        print("  liteharness install --list [--json]                 List detected CLIs + paths")
        print("  liteharness install --cli <name> [--path PATH] [--json]")
        print("                                                       Install catalog (opt-in)")
        print("  liteharness install --cli <name> --dry-run          Show what would be copied")
        print()
        print(f"Supported CLIs: {', '.join(sorted(_inst.ADAPTERS))}")
        return

    json_mode = "--json" in args

    if "--list" in args:
        if json_mode:
            print(_inst.list_clis_as_json())
        else:
            print(_inst.list_clis_for_display())
        return

    cli_name = None
    override_path: Path | None = None
    dry_run = False
    i = 0
    while i < len(args):
        if args[i] == "--cli" and i + 1 < len(args):
            cli_name = args[i + 1]
            i += 2
        elif args[i] == "--path" and i + 1 < len(args):
            override_path = Path(args[i + 1])
            i += 2
        elif args[i] == "--dry-run":
            dry_run = True
            i += 1
        else:
            i += 1

    if not cli_name:
        if json_mode:
            import json as _json
            print(_json.dumps({"ok": False, "error": "--cli <name> is required"}))
        else:
            print("Error: --cli <name> is required (or use --list)")
            print(f"Supported: {', '.join(sorted(_inst.ADAPTERS))}")
        sys.exit(1)

    if not json_mode:
        print(f"Installing LiteHarness catalog into {cli_name}{' (dry-run)' if dry_run else ''}...")
    try:
        report = _inst.install_cli(
            cli_name,
            override_path=override_path,
            dry_run=dry_run,
            quiet=json_mode,
        )
    except SystemExit as exc:
        if json_mode:
            import json as _json
            print(_json.dumps({"ok": False, "error": str(exc) or "Unknown CLI"}))
            sys.exit(1)
        raise
    except Exception as exc:
        if json_mode:
            import json as _json
            print(_json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"[error] {exc}", file=sys.stderr)
        sys.exit(1)

    if json_mode:
        print(_inst.install_report_as_json(report))
        return

    total = sum(count for _, count in report.targets)
    print()
    print(f"{'(dry-run) ' if dry_run else ''}Installed {total} files into {report.root}")
    if report.post_install_ran:
        print("Post-install hook ran (e.g. AGENTS.md regen)")


def main() -> None:
    """CLI entry point."""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    is_help = len(sys.argv) >= 2 and sys.argv[1] in ("--help", "-h", "help")
    if len(sys.argv) >= 2 and sys.argv[1] in ("--version", "-V", "version"):
        try:
            from importlib.metadata import version as _v
            print(f"liteharness {_v('liteharness')}")
        except Exception:
            print("liteharness (version unknown)")
        sys.exit(0)
    if len(sys.argv) < 2 or is_help:
        print("Usage: liteharness <command> [options]")
        print()
        print("Commands:")
        print("  bootstrap <path>               Bootstrap harness for a project (global init + scaffold)")
        print("  init                           Initialize LiteHarness (global only)")
        print("  owner-handoff --memory DIR     An owner's rolling self-handoff: check NOW.md, commit it and")
        print("                                 DOMAIN.md, print /compact and the reload pointer")
        print("  install-statusline             Install ONLY the status line (for callers that")
        print("                                 already wrote their own hooks, e.g. the wizard)")
        print("  update-scripts [--cli name]    Update watcher scripts for Codex/Copilot")
        print("  status                         Show status")
        print("  send <to> <message>            Send a message")
        print("  clerk <command>               Opt-in clerk: enable/start/status/disable/forward/digest")
        print("  list                           List inbox messages")
        print("  inbox [N] [--all] [--agent ID]  (--agent-id is an accepted alias; an UNKNOWN flag is rejected,")
        print("                                 never ignored) Read-only inbox view: full bodies, new+cur+done, newest N")
        print("  discover [count]               Discover active agents")
        print("  handoffs --audit [--format table|json|both] [--out FILE] [--writable-legacy]")
        print("                                 Read-only inventory of legacy handoff files + owner resolution")
        print("  index --check --project ROOT   Check ROOT/AGENT_INDEX.md: exit 1 on a missing index, >12000 chars,")
        print("                                 or a dead [text](target) markdown link (fenced code blocks are skipped)")
        print("  lore --check [--file PATH]     Check the lore file (default ~/.liteharness/lore.md, config lore_file,")
        print("                                 env LITEHARNESS_LORE_FILE): exit 1 over 2400 chars or over 4 '## ' sections")
        print("  spawn [options]                Spawn a new Claude Code session")
        print("  litetui [--agent-id ID] <verb>  LiteTUI GUI JSONL control (litetui --help)")
        print("  fleet-check --backend B --model M --thinking-level T | --agent-id ID [--backend B] [--wait S] [--allow-silent]")
        print("              [--expect-model M] [--expect-thinking T]")
        print("                                 Check a launch (or a live seat) against the fleet floor")
        print("  ask-seat <Name|id> \"question\" [--wake [--yes]] [--model M] [--from ID]")
        print("                                 Ask a past (not live) seat one question, answered from its saved")
        print("                                 transcript; the answer is printed and mailed as an ANSWER")
        print("  sessions <cmd> [options]       Save/restore terminal agent sessions")
        # 🔴 TWO HELP TEXTS FOR ONE COMMAND. Keep them equal to register's own
        # usage line (search "Usage: liteharness register"), because they drift and
        # THE FRIENDLIER ONE IS THE ONE PEOPLE READ. This block was missing
        # --takeover, --session-pid and --canvas-session; an agent read it to learn
        # the register flags and was told --session-pid does not exist, hours after
        # it was added. Same family as a doc that describes the thing rather than
        # being generated from it: the authoritative description and the thing
        # itself, disagreeing, with the approachable one wrong.
        print("  register --agent-id ID [--cli CLI] [--model MODEL] [--name NAME] [--tier TIER] [--team TEAM]")
        print("           [--takeover] [--session-pid PID]")
        print("           [--pane-id PANE] [--leaf-id LEAF] [--session-id SID] [--thread-id TID]")
        print("           [--workspace-id WID] [--project-id PID] [--canvas-session CSID]")
        print("           [--thinking-level LEVEL] [--backend BACKEND] [--spawned-by AGENT_ID]")
        print("                                 Update agent presence info with spatial awareness data")
        print("  query-patterns [--top N] [--format text|json] [--query STR]")
        print("                                 Query task patterns (BM25)")
        print("  embed-query --query STR [--top N] [--format text|json]")
        print("                                 Hybrid RAG query (requires HARNESS_MCP_PORT)")
        print("  rag <action> [query] [--top-k N] [--scope S] [--tier T] [--source S]")
        print("                                 Multi-strategy code RAG (help|status|index|query|...)")
        print("  record-pattern --outcome <success|failure|stuck|unknown> [--agent-id ID] [--task DESC]")
        print("                 [--supersedes id[,id...]]  # retire patterns this one corrects (pattern_ids preferred)")
        print("                                 Records are BORN unverified — no level flag exists here")
        print("  verify-pattern --pattern-id ID --level human|judgement|gauntlet --actor WHO")
        print("                 --evidence-ref|--delegation-ref|--run-id EVIDENCE  # per level, required")
        print("  revoke-pattern --pattern-id ID --reason WHY --prior-attestation-id AID --actor WHO")
        print("  librarian-tick --job-id ID     Closed-app librarian runner (occurrence-ledger arbitrated)")
        print("  librarian-install --mode app|os|print [--remove]")
        print("                                 Offer the librarian as a mechanism; print does nothing")
        print("                                 Record a task pattern")
        print("                                 --task -  reads the description from stdin (opt-in;")
        print("                                 omitting --task never reads stdin and never blocks)")
        print("  install --list                 List supported CLIs + auto-detection results")
        print("  install --cli <name> [--path PATH] [--dry-run]")
        print("                                 Install skills+agents into a CLI's canonical dir (opt-in)")
        print("  workflow run <path> [--model NAME]")
        print("  workflow run --global <name> [--model NAME]")
        print("                                 Launch Claude with the Workflow tool to run a workflow file")
        print("  memory-nudge [--on|--off] [--cadence N]")
        print("                                 Toggle the every-other-turn durable-knowledge nudge (off by default)")
        print()
        print("Spawn options:")
        print("  --model <name>                 Model: opus (=Opus 5), opus-5, opus-1m, opus-200k, opus-4.8, fable, sonnet, sonnet-5, haiku, or full ID")
        print("  --cwd <path>                   Working directory")
        print("  --worktree                     Create a git worktree first")
        print("  --permission-mode <mode>       default, plan, auto, bypassPermissions, acceptEdits")
        print("  --prompt <text>                Initial prompt to send")
        print("  --name <name>                  Agent name for LiteHarness")
        print("  --new-window                   Open in new Windows Terminal window")
        print("  --pty                          Spawn via ConPTY daemon (enables send-input)")
        print("  --args <extra>                 Additional CLI arguments")
        print()
        print("PTY commands (require pty-daemon running):")
        print("  pty-daemon                     Start the PTY daemon (background process)")
        print("  send-input <agent-id> <text>   Send text to a PTY session's stdin")
        print("  read-output <agent-id> [lines] Read recent output from a PTY session")
        print("  stop-watch on|off|add|remove|list  Forward Stop events to a watcher")
        print("  pty-list                       List all PTY sessions")
        print("  pty-kill <agent-id>            Kill a PTY session")
        print()
        print("Headed mode (UIAutomation — no Electron dependency):")
        print("  wt-list-panes [--format text|json]  List all WT windows and panes")
        print("  wt-focus <handle> <pane-id>         Focus a specific pane")
        print("  send-input --headed <handle:pane> <text>   Send keys via UIAutomation")
        print("  read-output --headed <handle:pane> [lines] Read buffer via UIAutomation")
        print()
        print("Codex Desktop mode (Win32 click + clipboard paste):")
        print("  codex-desktop-list [--format text|json]   List visible Codex Desktop windows")
        print("  codex-desktop-target [--handle N]         Set Desktop as Codex watcher target")
        print("  codex-desktop-send [options] <text>       Paste into Codex Desktop prompt")
        print("    --dry-run --probe-only --no-submit --no-restore-mouse --handle N --x N --y N")
        sys.exit(0 if is_help else 1)

    cmd = sys.argv[1]

    if cmd == "litetui":
        from .litetui_client import main as litetui_main
        try:
            litetui_main(sys.argv[2:])
        except (ValueError, OSError) as exc:
            print(f"LiteTUI control refused: {exc}", file=sys.stderr)
            sys.exit(2)
    elif cmd == "bootstrap":
        if len(sys.argv) < 3:
            print("Usage: liteharness bootstrap <project-path> [--no-git-hooks]")
            sys.exit(1)
        cmd_bootstrap(sys.argv[2], no_git_hooks="--no-git-hooks" in sys.argv[3:])
    elif cmd == "init":
        cmd_init()
    elif cmd == "install-statusline":
        cmd_install_statusline()
    elif cmd == "owner-handoff":
        cmd_owner_handoff(sys.argv[2:])
    elif cmd == "clerk":
        from .clerk import main as clerk_main
        clerk_main(sys.argv[2:])
    elif cmd == "update-scripts":
        cli_filter = None
        if "--cli" in sys.argv:
            idx = sys.argv.index("--cli")
            if idx + 1 < len(sys.argv):
                cli_filter = [c.strip() for c in sys.argv[idx + 1].split(",")]
        clis = cli_filter or list(_SCRIPT_CLIS)
        print("Updating watcher scripts...")
        for cli_name in clis:
            if cli_name in _SCRIPT_CLIS:
                print(f"  {cli_name}...", end=" ")
                try:
                    if _install_cli_scripts(cli_name):
                        print("OK")
                    else:
                        print("skipped (scripts not found)")
                except Exception as e:
                    print(f"FAILED: {e}")
            else:
                print(f"  {cli_name}: no scripts to install")
        print("Done.")
    elif cmd == "status":
        cmd_status()
    elif cmd == "send":
        if len(sys.argv) < 4:
            print(
                "Usage: liteharness send <to-agent-id> <message> [--from <your-id>] "
                "[--thread-id <id>] [--type <label>] [--force]\n"
                "   or: liteharness send <to-agent-id> --body-file <path> [--from <your-id>]\n"
                "       Use --body-file for anything containing code, backticks or $ -- "
                "the shell edits an inline body silently and still reports success.\n"
                "\n"
                "  --from must name YOUR OWN registered agent id (T0285). Unknown\n"
                "  senders are REFUSED; register your identity first or correct --from.\n"
                "  --force explicitly overrides sender and recipient registration checks.\n"
                "  --direct skips the clerk and goes straight to the recipient.\n"
                "  An unverifiable registry still permits sending with a NOT VERIFIED warning."
            )
            sys.exit(1)
        # Consume flags by ARGV POSITION, never by string-matching the joined body.
        # The previous form joined argv[3:] into one string and truncated it at the first
        # flag-looking SUBSTRING. That destroyed the body two different ways, both
        # silently, and both still printed "Sent message <id>" and exited 0:
        #   * `send <to> --from <id> "text"` -> split("--from")[0] == "" -> EMPTY body.
        #     Measured 2026-08-10: body_len=0 delivered, success printed.
        #   * a body that merely CONTAINS the text "--from" (routine when sending an agent
        #     a command line) -> everything from that point on deleted.
        # The old scan for values had the mirror of the same fault: `"--from" in sys.argv`
        # matched a flag appearing inside the MESSAGE and took the next word as its value.
        # --body-file exists because THE BODY IS PASSED THROUGH A SHELL and the shell
        # edits it silently. Two agents hit this within one hour on 2026-08-13, both
        # using backticks inside a double-quoted string: bash ran the contents as a
        # command substitution and DELETED them, the send reported success, and only
        # reading the delivered copy showed the gap. `$VAR` expands the same way. Any
        # body containing code, paths or shell metacharacters should be written to a
        # file and passed by path -- there is then no shell between the text and the
        # maildir, so there is nothing to mangle rather than a rule to remember.
        flags = {
            "--project": None,
            "--from": None,
            "--thread-id": None,
            "--body-file": None,
            "--type": None,
        }
        bool_flags = {"--force": False, "--direct": False}
        msg_tokens = []
        rest = sys.argv[3:]
        i = 0
        while i < len(rest):
            token = rest[i]
            if token in bool_flags:
                bool_flags[token] = True
                i += 1
                continue
            if token in flags:
                if i + 1 < len(rest):
                    flags[token] = rest[i + 1]
                    i += 2
                else:
                    print(f"Error: {token} given with no value.")
                    sys.exit(1)
                continue
            msg_tokens.append(token)
            i += 1
        project = flags["--project"]
        from_id = flags["--from"]
        send_thread_id = flags["--thread-id"]
        msg_parts = " ".join(msg_tokens).strip()
        body_file = flags["--body-file"]
        if body_file:
            # Ambiguity is refused rather than resolved by precedence: a caller who
            # passed both meant one of them, and silently dropping the other is the
            # emptied-body failure again wearing a different hat.
            if msg_parts:
                print(
                    "Error: --body-file and an inline message were both given. "
                    "Pass one. Nothing was sent.",
                    file=sys.stderr,
                )
                sys.exit(1)
            try:
                msg_parts = Path(body_file).read_text(encoding="utf-8").strip()
            except OSError as exc:
                print(f"Error: cannot read --body-file {body_file!r}: {exc}. Nothing was sent.",
                      file=sys.stderr)
                sys.exit(1)
        # A LABEL NOBODY CAN SET IS A FIELD NOBODY CAN USE. Until now `send` had no
        # --type at all, so inbox.send's default was written for every CLI send and the
        # `type` field carried no sender intent whatsoever. LiteSuite measured the cost
        # while trying to build on it: across 105 live messages on 2026-09-06 the field
        # held only "seat-message" (93), "notification" (11) and "message" (1) -- three
        # labels, not one of them chosen by a sender (T279-A).
        #
        # Validated against a CLOSED SET and REFUSED rather than corrected. A typo like
        # "REUSLT" stored verbatim would be read as an ordinary message forever -- this
        # file's recurring defect, a send that reports success on something it quietly
        # changed. What gets STORED is the canonical spelling, so a consumer can compare
        # exactly without knowing that five labels are upper-case and the default is not.
        msg_type = None
        if flags["--type"] is not None:
            msg_type = inbox.canonical_msg_type(flags["--type"])
            if msg_type is None:
                given = flags["--type"]
                known = ", ".join(inbox.MESSAGE_TYPES)
                print(
                    f"Error: unknown --type {given!r}. NOTHING WAS SENT.\n"
                    f"  Known types: {known}",
                    file=sys.stderr,
                )
                sys.exit(1)

        # Fail closed. A send that reports success on a body it emptied is worse than a
        # send that refuses: the caller believes the message landed and never re-sends.
        if not msg_parts:
            print(
                "Error: refusing to send an empty message body.\n"
                "  Usage: liteharness send <to-agent-id> <message> [--from <id>] "
                "[--thread-id <id>]"
            )
            sys.exit(1)
        cmd_send(
            sys.argv[2],
            msg_parts,
            project,
            from_id,
            send_thread_id,
            bool_flags["--force"],
            msg_type,
            direct=bool_flags["--direct"],
        )
    elif cmd == "list":
        cmd_list()
    elif cmd == "inbox":
        # 🔴 `--agent-id` USED TO BE SILENTLY IGNORED (T141-P). Only `--agent` was
        # read; an unknown flag fell straight through, the UUID after it did not
        # match the `isdigit()` count scan either, and `cmd_inbox` then answered
        # about the CALLER's own id. So asking about another agent returned a
        # confident "No messages involving <you>" — a WRONG ANSWER to a question
        # that was never asked, which is worse than an error. Measured 2026-09-02:
        # two reads of a predecessor's inbox came back empty this way, and the
        # spelling `--agent-id` is what the handoffs and `register` already use.
        #
        # Fixed at BOTH levels, because either alone leaves half the class open:
        # the alias fixes this spelling, and the unknown-flag rejection means the
        # NEXT wrong spelling fails loudly instead of lying.
        inbox_count = 10
        inbox_agent = None
        inbox_all = "--all" in sys.argv
        _INBOX_VALUE_FLAGS = ("--agent", "--agent-id")
        _INBOX_BARE_FLAGS = ("--all",)
        for flag in _INBOX_VALUE_FLAGS:
            if flag in sys.argv:
                idx = sys.argv.index(flag)
                if idx + 1 >= len(sys.argv):
                    print(f"Error: {flag} needs a value. NOTHING WAS READ.", file=sys.stderr)
                    sys.exit(2)
                inbox_agent = sys.argv[idx + 1]
                break
        consumed = set()
        for flag in _INBOX_VALUE_FLAGS:
            if flag in sys.argv:
                i = sys.argv.index(flag)
                consumed.update({i, i + 1})
        unknown = [
            tok for i, tok in enumerate(sys.argv[2:], start=2)
            if tok.startswith("--") and i not in consumed and tok not in _INBOX_BARE_FLAGS
        ]
        if unknown:
            print(
                f"Error: unknown option(s) for `inbox`: {', '.join(unknown)}. NOTHING WAS READ.\n"
                f"  Valid: [N] [--all] [--agent ID | --agent-id ID]\n"
                f"  An ignored flag would have answered about YOUR id instead, which looks "
                f"like a real result.",
                file=sys.stderr,
            )
            sys.exit(2)
        for i, tok in enumerate(sys.argv[2:], start=2):
            if i in consumed:
                continue
            if tok.isdigit():
                inbox_count = int(tok)
                break
        cmd_inbox(inbox_count, inbox_agent, inbox_all)
    elif cmd in ("sessions", "session"):
        from . import session_manager
        session_manager.main(sys.argv[2:])
    elif cmd == "register":
        reg_agent_id = None
        reg_cli = None
        reg_model = None
        reg_name = None
        reg_tier = None
        reg_team = None
        reg_pane_id = None
        reg_leaf_id = None
        reg_session_id = None
        reg_thread_id = None
        reg_workspace_id = None
        reg_project_id = None
        reg_canvas_session = None
        reg_takeover = False
        reg_strict_identity = False
        reg_session_pid = None
        reg_thinking_level = None
        reg_backend = None
        reg_spawned_by = None
        i = 2
        while i < len(sys.argv):
            if sys.argv[i] == "--strict-identity":
                reg_strict_identity = True
                i += 1
                continue
            if sys.argv[i] == "--takeover":
                reg_takeover = True
                i += 1
                continue
            if sys.argv[i] == "--session-pid" and i + 1 < len(sys.argv):
                try:
                    reg_session_pid = int(sys.argv[i + 1])
                except ValueError:
                    print(f"Error: --session-pid must be an integer, got {sys.argv[i + 1]!r}")
                    sys.exit(1)
                i += 2
                continue
            if sys.argv[i] == "--agent-id" and i + 1 < len(sys.argv):
                reg_agent_id = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--cli" and i + 1 < len(sys.argv):
                reg_cli = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--model" and i + 1 < len(sys.argv):
                reg_model = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--name" and i + 1 < len(sys.argv):
                reg_name = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--tier" and i + 1 < len(sys.argv):
                reg_tier = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--team" and i + 1 < len(sys.argv):
                reg_team = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--pane-id" and i + 1 < len(sys.argv):
                reg_pane_id = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--leaf-id" and i + 1 < len(sys.argv):
                reg_leaf_id = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--session-id" and i + 1 < len(sys.argv):
                reg_session_id = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--thread-id" and i + 1 < len(sys.argv):
                reg_thread_id = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--workspace-id" and i + 1 < len(sys.argv):
                reg_workspace_id = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--project-id" and i + 1 < len(sys.argv):
                reg_project_id = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--canvas-session" and i + 1 < len(sys.argv):
                reg_canvas_session = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--thinking-level" and i + 1 < len(sys.argv):
                reg_thinking_level = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--backend" and i + 1 < len(sys.argv):
                reg_backend = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--spawned-by" and i + 1 < len(sys.argv):
                reg_spawned_by = sys.argv[i + 1]
                i += 2
            else:
                i += 1
        if not reg_agent_id or reg_agent_id.startswith("-"):
            print("Error: --agent-id requires a non-empty identity that does not look like a flag.", file=sys.stderr)
            print("Usage: liteharness register --agent-id ID [--cli CLI] [--model MODEL] [--name NAME] [--tier TIER] [--team TEAM] [--takeover] [--session-pid PID] [--pane-id PANE] [--leaf-id LEAF] [--session-id SID] [--thread-id TID] [--workspace-id WID] [--project-id PID] [--canvas-session CSID] [--thinking-level LEVEL] [--backend BACKEND] [--spawned-by AGENT_ID]")
            sys.exit(1)
        cmd_register(reg_agent_id, reg_cli, reg_model, reg_name, reg_tier, reg_team, reg_pane_id, reg_leaf_id, reg_session_id, reg_thread_id, reg_workspace_id, reg_project_id, canvas_session=reg_canvas_session, takeover=reg_takeover, session_pid=reg_session_pid, thinking_level=reg_thinking_level, backend=reg_backend, spawned_by=reg_spawned_by, strict_identity=reg_strict_identity)
    elif cmd == "pty-daemon":
        from . import pty_daemon
        daemon = pty_daemon.PtyDaemon()
        daemon.start()
    elif cmd == "send-input":
        headed = "--headed" in sys.argv
        remaining = [a for a in sys.argv[2:] if a != "--headed"]
        if len(remaining) < 2:
            print("Usage: liteharness send-input [--headed] <agent-id|handle:pane> <text>")
            sys.exit(1)
        cmd_send_input(remaining[0], " ".join(remaining[1:]), headed=headed)
    elif cmd == "read-output":
        headed = "--headed" in sys.argv
        remaining = [a for a in sys.argv[2:] if a != "--headed"]
        if len(remaining) < 1:
            print("Usage: liteharness read-output [--headed] <agent-id|handle:pane> [lines]")
            sys.exit(1)
        ro_lines = int(remaining[1]) if len(remaining) > 1 else 50
        cmd_read_output(remaining[0], ro_lines, headed=headed)
    elif cmd == "wt-list-panes":
        wt_fmt = "text"
        if "--format" in sys.argv:
            idx = sys.argv.index("--format")
            if idx + 1 < len(sys.argv):
                wt_fmt = sys.argv[idx + 1]
        cmd_wt_list_panes(fmt=wt_fmt)
    elif cmd == "wt-focus":
        if len(sys.argv) < 4:
            print("Usage: liteharness wt-focus <window-handle> <pane-id>")
            sys.exit(1)
        cmd_wt_focus(int(sys.argv[2]), int(sys.argv[3]))
    elif cmd == "codex-desktop-list":
        cd_fmt = "text"
        if "--format" in sys.argv:
            idx = sys.argv.index("--format")
            if idx + 1 < len(sys.argv):
                cd_fmt = sys.argv[idx + 1]
        cmd_codex_desktop_list(fmt=cd_fmt)
    elif cmd == "codex-desktop-target":
        window_handle = None
        if "--handle" in sys.argv:
            idx = sys.argv.index("--handle")
            if idx + 1 < len(sys.argv):
                window_handle = int(sys.argv[idx + 1])
        cmd_codex_desktop_target(window_handle=window_handle)
    elif cmd == "codex-desktop-send":
        submit = "--no-submit" not in sys.argv
        dry_run = "--dry-run" in sys.argv
        probe_only = "--probe-only" in sys.argv
        restore_mouse = "--no-restore-mouse" not in sys.argv
        verify_paste = "--no-verify-paste" not in sys.argv
        window_handle = None
        click_x = None
        click_y = None
        text_parts = []
        i = 2
        while i < len(sys.argv):
            arg = sys.argv[i]
            if arg in ("--no-submit", "--dry-run", "--probe-only", "--no-restore-mouse", "--no-verify-paste"):
                i += 1
            elif arg == "--handle" and i + 1 < len(sys.argv):
                window_handle = int(sys.argv[i + 1])
                i += 2
            elif arg == "--x" and i + 1 < len(sys.argv):
                click_x = int(sys.argv[i + 1])
                i += 2
            elif arg == "--y" and i + 1 < len(sys.argv):
                click_y = int(sys.argv[i + 1])
                i += 2
            else:
                text_parts.append(arg)
                i += 1
        cd_text = " ".join(text_parts)
        if not cd_text and not dry_run and not probe_only:
            print("Usage: liteharness codex-desktop-send [--dry-run] [--probe-only] [--no-submit] [--no-verify-paste] [--handle N] [--x N --y N] <text>")
            sys.exit(1)
        cmd_codex_desktop_send(
            cd_text,
            submit=submit,
            restore_mouse=restore_mouse,
            window_handle=window_handle,
            click_x=click_x,
            click_y=click_y,
            dry_run=dry_run,
            probe_only=probe_only,
            verify_paste=verify_paste,
        )
    elif cmd == "stop-watch":
        cmd_stop_watch(sys.argv[2:])
    elif cmd == "pty-list":
        cmd_pty_list()
    elif cmd == "pty-kill":
        if len(sys.argv) < 3:
            print("Usage: liteharness pty-kill <agent-id>")
            sys.exit(1)
        cmd_pty_kill(sys.argv[2])
    elif cmd == "nudge-bot":
        nb_config = None
        nb_lmstudio = False
        nb_lmstudio_url = "http://localhost:1234"
        nb_lmstudio_model = "qwen/qwen3.6-27b"
        nb_lmstudio_timeout = 240.0
        i = 2
        while i < len(sys.argv):
            if sys.argv[i] == "--config" and i + 1 < len(sys.argv):
                nb_config = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--lmstudio":
                nb_lmstudio = True
                i += 1
            elif sys.argv[i] == "--lmstudio-url" and i + 1 < len(sys.argv):
                nb_lmstudio_url = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--lmstudio-model" and i + 1 < len(sys.argv):
                nb_lmstudio_model = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--lmstudio-timeout" and i + 1 < len(sys.argv):
                try:
                    nb_lmstudio_timeout = float(sys.argv[i + 1])
                except ValueError:
                    print("Error: --lmstudio-timeout must be a number")
                    sys.exit(1)
                i += 2
            else:
                i += 1
        from .nudge_bot import LMStudioConfig, NudgeBot
        if not nb_config:
            default_cfg = Path(__file__).parent / "nudge_bot_default.yaml"
            user_cfg = config.get_root() / "nudge-bot.yaml"
            nb_config = str(user_cfg if user_cfg.exists() else default_cfg)
        lmstudio_cfg = LMStudioConfig(
            enabled=nb_lmstudio,
            base_url=nb_lmstudio_url,
            model=nb_lmstudio_model,
            timeout_seconds=nb_lmstudio_timeout,
        )
        bot = NudgeBot(nb_config, lmstudio=lmstudio_cfg)
        bot.run()
    elif cmd == "memory-nudge":
        # Toggle / tune the every-other-turn durable-knowledge nudge emitted by
        # the UserPromptSubmit hook (liteharness.hooks memory-nudge). Distinct
        # from the nudge-bot (which drives idle agents via LM Studio).
        mn_cfg = config.load()
        mn = mn_cfg.get("memory_nudge")
        if not isinstance(mn, dict):
            mn = {}
        changed = False
        i = 2
        while i < len(sys.argv):
            if sys.argv[i] == "--on":
                mn["enabled"] = True
                changed = True
                i += 1
            elif sys.argv[i] == "--off":
                mn["enabled"] = False
                changed = True
                i += 1
            elif sys.argv[i] == "--cadence" and i + 1 < len(sys.argv):
                try:
                    cadence = int(sys.argv[i + 1])
                except ValueError:
                    print("Error: --cadence must be an integer")
                    sys.exit(1)
                if cadence < 1:
                    print("Error: --cadence must be >= 1")
                    sys.exit(1)
                mn["cadence"] = cadence
                changed = True
                i += 2
            else:
                i += 1
        if changed:
            mn_cfg["memory_nudge"] = mn
            config.save(mn_cfg)
        enabled = bool(mn.get("enabled", False))
        cadence = int(mn.get("cadence", 2))
        state = "ON" if enabled else "OFF"
        print(f"memory-nudge: {state} (cadence={cadence} — pointer every {cadence} UserPromptSubmit turn(s))")
    elif cmd == "spawn":
        cmd_spawn(**_parse_spawn_args(sys.argv[2:]))
    elif cmd == "names":
        cmd_names(sys.argv[2:])
    elif cmd == "ask-seat":
        from .ask_seat import main as ask_seat_main
        sys.exit(ask_seat_main(sys.argv[2:]))
    elif cmd == "fleet-check":
        cmd_fleet_check(sys.argv[2:])
    elif cmd == "handoffs":
        from .handoff_audit import cmd_handoffs
        sys.exit(cmd_handoffs(sys.argv[2:]))
    elif cmd == "lifecycle":
        import argparse
        from .seat_lifecycle import records, log_path, unexplained_since
        parser = argparse.ArgumentParser(prog="liteharness lifecycle")
        parser.add_argument("--since", help="ISO timestamp (orchestrator: previous successful tick)")
        parser.add_argument("--unexplained", action="store_true")
        args = parser.parse_args(sys.argv[2:])
        try:
            rows = unexplained_since(records(), args.since) if args.unexplained else records(since=args.since)
        except (OSError, ValueError) as exc:
            print(f"Lifecycle check failed: {exc}", file=sys.stderr)
            sys.exit(1)
        print(json.dumps({"path": str(log_path()), "records": rows, "count": len(rows)}, indent=2))
    elif cmd == "index":
        import argparse
        from . import project_index
        parser = argparse.ArgumentParser(prog="liteharness index")
        parser.add_argument("--check", action="store_true", required=True)
        parser.add_argument("--project", required=True, help="repo root holding AGENT_INDEX.md")
        args = parser.parse_args(sys.argv[2:])
        ok, report = project_index.check(args.project)
        print("\n".join(report))
        sys.exit(0 if ok else 1)
    elif cmd == "lore":
        import argparse
        from . import lore
        parser = argparse.ArgumentParser(prog="liteharness lore")
        parser.add_argument("--check", action="store_true", required=True)
        parser.add_argument("--file", help="lore file to check (default: the configured lore file)")
        args = parser.parse_args(sys.argv[2:])
        ok, report = lore.check(args.file)
        print("\n".join(report))
        sys.exit(0 if ok else 1)
    elif cmd == "discover":
        # `int(sys.argv[2])` consumed argv by POSITION, so the documented
        # `discover --all` died with ValueError: invalid literal for int().
        # Same family as the `send` truncation: a flag eaten as a positional.
        include_all = "--all" in sys.argv
        positional = [a for a in sys.argv[2:] if not a.startswith("-")]
        count = int(positional[0]) if positional and positional[0].isdigit() else 100
        cmd_discover(count, include_all=include_all)
    elif cmd == "query-patterns":
        qp_top = 5
        qp_fmt = "text"
        qp_query = None
        qp_project = None
        i = 2
        while i < len(sys.argv):
            if sys.argv[i] == "--top" and i + 1 < len(sys.argv):
                qp_top = int(sys.argv[i + 1])
                i += 2
            elif sys.argv[i] == "--format" and i + 1 < len(sys.argv):
                qp_fmt = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--query" and i + 1 < len(sys.argv):
                qp_query = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--project" and i + 1 < len(sys.argv):
                qp_project = sys.argv[i + 1]
                i += 2
            else:
                i += 1
        cmd_query_patterns(top=qp_top, fmt=qp_fmt, query=qp_query, project=qp_project)
    elif cmd == "embed-query":
        eq_query = ""
        eq_top = 5
        eq_fmt = "text"
        i = 2
        while i < len(sys.argv):
            if sys.argv[i] == "--query" and i + 1 < len(sys.argv):
                eq_query = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--top" and i + 1 < len(sys.argv):
                eq_top = int(sys.argv[i + 1])
                i += 2
            elif sys.argv[i] == "--format" and i + 1 < len(sys.argv):
                eq_fmt = sys.argv[i + 1]
                i += 2
            else:
                i += 1
        if not eq_query:
            print("Usage: liteharness embed-query --query STR [--top N] [--format text|json]")
            sys.exit(1)
        cmd_embed_query(query=eq_query, top=eq_top, fmt=eq_fmt)
    elif cmd == "record-pattern":
        rp_outcome = "unknown"
        rp_agent_id = None
        rp_task = None
        rp_project = None
        rp_supersedes: list[str] = []
        i = 2
        while i < len(sys.argv):
            if sys.argv[i] == "--outcome" and i + 1 < len(sys.argv):
                rp_outcome = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--agent-id" and i + 1 < len(sys.argv):
                rp_agent_id = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--task" and i + 1 < len(sys.argv):
                rp_task = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--project" and i + 1 < len(sys.argv):
                rp_project = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--supersedes" and i + 1 < len(sys.argv):
                rp_supersedes.extend(
                    t.strip() for t in sys.argv[i + 1].split(",") if t.strip()
                )
                i += 2
            else:
                # STRICT: an unknown flag silently eaten here is how a caller
                # comes to believe it self-promoted a record. There is no
                # level flag on record BY DESIGN — patterns are born
                # unverified; promotion is an attestation via verify-pattern.
                print(
                    f"[record-pattern] unknown argument: {sys.argv[i]} "
                    "(record accepts no verification level — use verify-pattern)",
                    file=sys.stderr,
                )
                sys.exit(2)
        cmd_record_pattern(
            outcome=rp_outcome,
            agent_id=rp_agent_id,
            task_desc=rp_task,
            project=rp_project,
            supersedes=rp_supersedes,
        )
    elif cmd == "verify-pattern":
        vp: dict[str, str | None] = {
            "--pattern-id": None, "--level": None, "--actor": None,
            "--evidence-ref": None, "--delegation-ref": None, "--run-id": None,
            "--project": None,
        }
        i = 2
        while i < len(sys.argv):
            if sys.argv[i] in vp and i + 1 < len(sys.argv):
                vp[sys.argv[i]] = sys.argv[i + 1]
                i += 2
            else:
                print(f"[verify-pattern] unknown argument: {sys.argv[i]}", file=sys.stderr)
                sys.exit(2)
        if not vp["--pattern-id"] or not vp["--level"]:
            print(
                "Usage: liteharness verify-pattern --pattern-id ID --level "
                "human|judgement|gauntlet --actor WHO --evidence-ref/"
                "--delegation-ref/--run-id EVIDENCE [--project ROOT]",
                file=sys.stderr,
            )
            sys.exit(2)
        cmd_verify_pattern(
            pattern_id=vp["--pattern-id"],
            level=vp["--level"],
            actor=vp["--actor"],
            evidence_ref=vp["--evidence-ref"],
            delegation_ref=vp["--delegation-ref"],
            run_id=vp["--run-id"],
            project=vp["--project"],
        )
    elif cmd == "revoke-pattern":
        rv: dict[str, str | None] = {
            "--pattern-id": None, "--reason": None,
            "--prior-attestation-id": None, "--actor": None, "--project": None,
        }
        i = 2
        while i < len(sys.argv):
            if sys.argv[i] in rv and i + 1 < len(sys.argv):
                rv[sys.argv[i]] = sys.argv[i + 1]
                i += 2
            else:
                print(f"[revoke-pattern] unknown argument: {sys.argv[i]}", file=sys.stderr)
                sys.exit(2)
        if not rv["--pattern-id"]:
            print(
                "Usage: liteharness revoke-pattern --pattern-id ID --reason WHY "
                "--prior-attestation-id AID --actor WHO [--project ROOT]",
                file=sys.stderr,
            )
            sys.exit(2)
        cmd_revoke_pattern(
            pattern_id=rv["--pattern-id"],
            reason=rv["--reason"],
            prior_attestation_id=rv["--prior-attestation-id"],
            actor=rv["--actor"],
            project=rv["--project"],
        )
    elif cmd == "librarian-tick":
        lt_job_id = None
        i = 2
        while i < len(sys.argv):
            if sys.argv[i] == "--job-id" and i + 1 < len(sys.argv):
                lt_job_id = sys.argv[i + 1]
                i += 2
            else:
                print(f"[librarian-tick] unknown argument: {sys.argv[i]}", file=sys.stderr)
                sys.exit(2)
        if not lt_job_id:
            print("Usage: liteharness librarian-tick --job-id <id>", file=sys.stderr)
            sys.exit(2)
        from .librarian_tick import run_tick
        sys.exit(run_tick(lt_job_id))
    elif cmd == "librarian-install":
        li_mode = None
        li_remove = False
        i = 2
        while i < len(sys.argv):
            if sys.argv[i] == "--mode" and i + 1 < len(sys.argv):
                li_mode = sys.argv[i + 1]
                i += 2
            elif sys.argv[i] == "--remove":
                li_remove = True
                i += 1
            else:
                print(f"[librarian-install] unknown argument: {sys.argv[i]}", file=sys.stderr)
                sys.exit(2)
        if not li_mode:
            print(
                "Usage: liteharness librarian-install --mode app|os|print [--remove]",
                file=sys.stderr,
            )
            sys.exit(2)
        from .librarian_install import install as _librarian_install
        sys.exit(_librarian_install(li_mode, remove=li_remove))
    elif cmd == "rag":
        cmd_rag()
    elif cmd == "install":
        cmd_install()
    else:
        print(f"Unknown command: {cmd}")
        sys.exit(1)


if __name__ == "__main__":
    main()
