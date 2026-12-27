"""Tier-preamble + doctrine delivery — the piece that makes the prompt library REACH agents.

Before this module existed, the tier preambles (leader/worker/thinker/reviewer) and role
docs shipped in the installer but were delivered to NOBODY: the SessionStart hook told
every agent to "read your tier preamble before acting" without saying where, no Python
code loaded them, and the TS spawner that did load them (a) pointed at a directory absent
from packaged builds and (b) is dormant (worker_cli=litecode). Verified 2026-08-07.

Two delivery modes (the user's ruling, 2026-08-07 — "liteharness essentially has two modes"):

  litesuite   — the agent runs INSIDE a LiteSuite pane (bridge token / pane id present).
                LiteSuite itself teaches app operation via the Spatial Bootstrap cheatsheet
                (hooks.register_presence Block A), so this mode delivers tier doctrine +
                methodology and lets the app layer speak for itself.

  standalone  — a plain CLI session (like a Windows Terminal `claude`). Nothing else will
                ever teach this agent the harness, so it gets the WHOLE doctrine: tier
                file + methodology + its tier's protocol docs, inlined.

Composition is data (TIER_FILES / STANDALONE_EXTRAS below) — adjusting which mode gets
which layer is an edit to those tables, not to logic.

IMPORTANT CONSTRAINT NOTE (LiveArch, 2026-08-07): per-tier TOOL manifests were deleted in
496dbdd9 as never-enforced theater. Every agent gets every tool. The preamble text these
functions deliver is therefore the ONLY thing constraining tier behaviour — delivery
failing silently means an unconstrained agent, which is why every failure path here PRINTS.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional, Tuple

from . import roles as _roles

# ── Composition tables ───────────────────────────────────────────────────────

# The tables below are keyed by the doctrine FILE families (preambles/leader-preamble.md,
# cognitive-architectures/workers/...) whose names predate the role rename. Every public
# entry point takes a role OR an old tier word and resolves it with `_family()`.


def _family(tier, default: str = "") -> str:
    """A role or an old tier word -> the key the tables below use ('' / default if empty)."""
    word = (tier or "").strip().lower()
    return _roles.wire_tier(word) or default

#: tier → the role/preamble file that defines it. Unknown tiers fall back to the
#: worker preamble — a REAL file (the old TS fallback pointed at "worker.md",
#: which never existed: an inclusion-list-shaped dead path for every tier added
#: later). Fallback must be a file that exists, plus a printed warning.
TIER_FILES = {
    "orchestrator": "orchestrator-role.md",
    "leader": "preambles/leader-preamble.md",
    "worker": "preambles/worker-preamble.md",
    "thinker": "preambles/thinker-preamble.md",
    "reviewer": "preambles/reviewer-preamble.md",
    "librarian": "librarian-role.md",
}
FALLBACK_TIER_FILE = "preambles/worker-preamble.md"

#: Delivered in BOTH modes — the harness methodology (tiers, task board, branching,
#: commit trailers, HITL).
ALWAYS_FILES = ["bootstrap-harness.md"]

#: App-only doctrine: standalone seats may have neither the canvas nor this file.
LITESUITE_FILES = ["canvas-display.md"]

#: standalone-only doctrine layer, per tier ("the whole litesuite prompts" — outside
#: LiteSuite these are unreachable by path, so they ride inline).
STANDALONE_EXTRAS = {
    "orchestrator": ["agent-pool-guide.md", "hitl-clause.md"],
    "leader": [
        "protocols/convergence-signals.md",
        "protocols/review-verdicts.md",
        "protocols/github-issue-protocol.md",
    ],
    "worker": ["protocols/github-issue-protocol.md"],
    "thinker": [],
    "reviewer": ["protocols/review-verdicts.md"],
    "librarian": [],
}

# ── Prompts-dir resolution ───────────────────────────────────────────────────


def _plugin_cache_candidates() -> list:
    """Highest-version-first prompts dirs from the Claude plugin cache."""
    cache = Path.home() / ".claude" / "plugins" / "cache" / "liteharness" / "liteharness"
    if not cache.is_dir():
        return []

    def _ver_key(p: Path):
        try:
            return [int(x) for x in p.name.split(".")]
        except ValueError:
            return [-1]

    return [
        d / "prompts"
        for d in sorted(cache.iterdir(), key=_ver_key, reverse=True)
        if (d / "prompts").is_dir()
    ]


def resolve_prompts_dir() -> Tuple[Optional[Path], str]:
    """Locate the canonical prompt library. Returns (dir, source_label).

    Order (freshest wins on a dev box, packaged install wins for end users):
      1. $LITEHARNESS_PROMPTS_DIR                    — explicit override
      2. repo checkout (walk up from this file)      — editable installs
      3. LiteSuite packaged install                  — end-user runtime
      4. Claude plugin cache (highest version)       — plugin-only installs

    (None, searched-paths) when nothing resolves — callers must be LOUD about it.
    """
    override = os.environ.get("LITEHARNESS_PROMPTS_DIR", "").strip()
    if override:
        p = Path(override)
        if p.is_dir():
            # Include the PATH, not just the var name. This label is a diagnosis
            # surface - a log line that says only "env:LITEHARNESS_PROMPTS_DIR" makes
            # the reader go find the variable to learn which tree answered, which is
            # the exact question the label exists to answer.
            return p, f"env:LITEHARNESS_PROMPTS_DIR={p}"

    here = Path(__file__).resolve()
    for parent in list(here.parents)[:8]:
        candidate = parent / "resources" / "liteharness-plugin" / "prompts"
        if candidate.is_dir():
            return candidate, f"repo:{candidate}"

    # SIBLING checkout. The walk-up above only fires when this package sits INSIDE
    # LiteSuite, which was true while it lived at LiteSuite/packages/liteharness and
    # stopped being true the moment it moved to its own repo (2026-08-12). From
    # <workspace>/liteharness-oss the walk-up looks for <workspace>/resources/... and
    # C:\resources\..., neither of which exists, so a dev box silently lost its repo
    # root and fell through to the packaged install - which still ships the user.md.
    # Caught by diagnose() during the merge, not by any test: every resolution still
    # "worked", it just answered from the wrong tree.
    for parent in list(here.parents)[:8]:
        candidate = parent / "LiteSuite" / "resources" / "liteharness-plugin" / "prompts"
        if candidate.is_dir():
            return candidate, f"sibling-repo:{candidate}"

    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        packaged = (
            Path(local_app)
            / "Programs"
            / "litesuite-desktop"
            / "resources"
            / "liteharness-plugin"
            / "prompts"
        )
        if packaged.is_dir():
            return packaged, f"install:{packaged}"

    for candidate in _plugin_cache_candidates():
        return candidate, f"plugin-cache:{candidate}"

    return None, "searched: env override, repo walk-up, packaged install, plugin cache"


# All cognitive-architecture tier directories. The tree is organised by the
# polymath's DEFAULT tier, not the role it is serving this mission — linus.md
# lives under workers/ even when Linus sits as a reviewer (drmario run,
# 2026-08-07). Any resolver that looks only in the serving tier's directory
# silently misses every cross-tier assignment, so: prefer the serving tier's
# dir, then search ALL of them.
_COG_TIER_DIRS = ("thinkers", "reviewers", "workers", "leaders", "orchestrator")

# T0463-B: pure/ holds the bare architecture of every polymath, and for some (matas,
# poirot) it is the ONLY copy, so a resolver blind to it booted those seats generic.
# Searched only after every tier dir in every root: a tier file always wins.
_COG_LAST_DIRS = ("pure",)

# A fleet seat name carrying its card: Gamma-T0463-L, Carmack-T0306S-W2, Holmes-T0463-W.
_CARD_SUFFIX = re.compile(r"^(.+?)-T\d+[A-Za-z0-9]*(?:-[^-]+)*$")

_TIER_TO_COG_DIR = {
    "thinker": "thinkers",
    "reviewer": "reviewers",
    "worker": "workers",
    "leader": "leaders",
    "orchestrator": "orchestrator",
}


def resolve_cognitive_file(name: str, tier: str | None = None, *,
                           tier_default: bool = True) -> Optional[Path]:
    """Map a polymath name to its cognitive-architecture file, if one ships.

    Returns the file for e.g. name="Linus" regardless of which tier directory
    holds it. None when the library is unresolvable or no file matches — a
    plain agent name like "BottleRender" is the normal miss, not an error.
    """
    # MUST use the same slug function the WRITE path uses (resolve_orchestrator_target).
    # A bare .lower() matches it for single-word names and DIVERGES for every multi-word
    # one: "The Warden" is written as `the-warden.md` and was looked up as `the warden.md`,
    # which silently fell through to the tier default. Invisible for "the orchestrator" — the one
    # name the author tested — and broken for the first user who picks two words.
    if not name or not name.strip():
        return None

    preferred = _TIER_TO_COG_DIR.get(_family(tier))
    order = [preferred] if preferred else []
    order += [d for d in _COG_TIER_DIRS if d != preferred]
    user_base = user_prompts_dir() / "cognitive-architectures"
    libs: Optional[list[Path]] = None  # the shipped library, resolved once, on first need

    # The full name first, everywhere; only on a full miss the name without its card
    # suffix (T0463-B). A plain fleet name has no suffix and still misses quietly.
    stem = card_suffix_stem(name)
    for attempt in [name] + ([stem] if stem else []):
        slug = orchestrator_slug(attempt)

        # USER OVERLAY FIRST. Generated architectures live in a user-owned directory that
        # survives upgrades (see user_prompts_dir). Searched ahead of the shipped library so
        # a personalised file always beats the shipped exemplar of the same name — and so
        # write and read remain the same lookup, which is the property the old
        # derive-write-from-read design was protecting.
        hit = _first_cognitive_file([user_base], order, slug)
        if hit is not None:
            return hit

        # Nothing in the overlay: an older version may have written into a shipped tree, one
        # upgrade from destruction. Rescue it rather than resolving through it.
        # Only when the CALLER said orchestrator - never inferred - because every other tier
        # resolves SHIPPED polymath files, and copying one of those into a user overlay would
        # shadow the shipped version permanently and silently stop it receiving updates.
        if attempt is name and preferred == "orchestrator":
            migrated = migrate_generated_architecture(name, "orchestrator")
            if migrated is not None and migrated.is_file():
                return migrated

        if libs is None:
            pdir, _src = resolve_prompts_dir()
            libs = [pdir / "cognitive-architectures"] if pdir is not None else []
        hit = (_first_cognitive_file(libs, order, slug)
               or _first_cognitive_file([user_base, *libs], _COG_LAST_DIRS, slug))
        if hit is not None:
            return hit

    # Tier default. An orchestrator MUST have an architecture — orchestrator-role.md calls
    # it "your operating system" and marks the read MANDATORY — so a user whose orchestrator
    # is named anything other than the shipped exemplar must still resolve to something.
    # Before this, they resolved to None and the mandatory read silently loaded nothing.
    # Deliberately NARROW: only the PREFERRED tier, and only when that tier ships a
    # default.md. A worker named "BottleRender" still returns None, which the docstring
    # above promises and which a blanket fallback would have broken.
    # T0465: a NAME-derived lookup only. An explicit --cognitive passes tier_default=False,
    # so `--tier orchestrator --cognitive bogus` misses (and is refused) instead of booting this.
    if tier_default and preferred and libs:
        fallback = libs[0] / preferred / "default.md"
        if fallback.is_file():
            return fallback
    return None


def _first_cognitive_file(roots: list[Path], dirs, slug: str) -> Optional[Path]:
    for root in roots:
        for d in dirs:
            f = root / d / f"{slug}.md"
            if f.is_file():
                return f
    return None


def card_suffix_stem(name: str) -> Optional[str]:
    """'Gamma-T0463-L' -> 'Gamma'; None when the name carries no card suffix."""
    m = _CARD_SUFFIX.match((name or "").strip())
    return m.group(1) if m else None


def list_cognitive_names() -> list[str]:
    """Every name resolve_cognitive_file can answer for: the sorted union of file stems
    over the user overlay and the shipped library, tier dirs and pure/ alike."""
    roots = [user_prompts_dir() / "cognitive-architectures"]
    pdir, _src = resolve_prompts_dir()
    if pdir is not None:
        roots.append(pdir / "cognitive-architectures")
    return sorted({f.stem for root in roots for d in _COG_TIER_DIRS + _COG_LAST_DIRS
                   if (root / d).is_dir() for f in (root / d).glob("*.md")})


def orchestrator_slug(name: str) -> str:
    """Filesystem slug for an orchestrator name. 'The Warden' -> 'the-warden'."""
    cleaned = "".join(c if (c.isalnum() or c in " -_") else "" for c in (name or "").strip().lower())
    slug = "-".join(cleaned.replace("_", " ").split())
    return slug or "default"


def user_prompts_dir() -> Path:
    """The USER-OWNED overlay for generated prompt material. Never installer-managed.

    🔴 WHY THIS EXISTS (WhiteDuct, virgin Sandbox, 2026-08-12).

    resolve_orchestrator_target() used to derive the WRITE path from
    resolve_prompts_dir(), reasoning that "the write location cannot drift from the read
    location, because they are the same lookup". That instinct is right about DRIFT and
    catastrophic about LIFECYCLE: every location resolve_prompts_dir() returns is a
    SHIPPED tree — the packaged install under LOCALAPPDATA, or the version-pinned plugin
    cache at `.../liteharness/<version>/...`. Both are replaced wholesale by an upgrade.

    So the entire output of the user's interview was being written into a directory a
    package manager owns. On the next `plugin update` the architecture is orphaned and
    verify_orchestrator_identity() silently starts returning the SHIPPED DEFAULT for an
    orchestrator that worked yesterday — the the user.md failure again, with TIME as the axis
    instead of naming.

    ⭐⭐ The tell was an asymmetry already in this module: resolve_skill_target() writes to
    `~/.claude/skills/`, which is user-owned and survives everything. Two halves of one
    identity, written to two different lifecycles. Whenever generated content and shipped
    content share a directory, the generated half is on borrowed time.

    Deriving write-from-read is still the right idea; it just has to be derived from a
    root that OUTLIVES the package. Reads consult this overlay first, so the two locations
    still cannot drift.
    """
    override = os.environ.get("LITEHARNESS_USER_PROMPTS_DIR", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".liteharness" / "prompts"


def _user_architecture_path(name: str, tier: str = "orchestrator") -> Path:
    tier_dir = _TIER_TO_COG_DIR.get(_family(tier), "orchestrator")
    return user_prompts_dir() / "cognitive-architectures" / tier_dir / f"{orchestrator_slug(name)}.md"


def migrate_generated_architecture(name: str, tier: str = "orchestrator") -> Optional[Path]:
    """Rescue an architecture written into a shipped tree by an older version.

    Anyone who ran the interview on <=0.3.2 has their file inside the plugin cache or the
    packaged install, one upgrade from destruction. Copy it into the user overlay the
    first time we look for it — that is the only moment we still know the file exists.

    🔴 ORCHESTRATOR TIER ONLY, and this restriction is load-bearing. The first version of
    this function migrated any tier, which meant resolving a polymath — "Linus" as a
    worker, "Holmes" as a thinker — would COPY a SHIPPED library file into the user's
    overlay, where it would then shadow the shipped one forever and never receive updates.
    A rescue that cannot tell generated content from shipped content is a corruption.

    The orchestrator directory is the only place generated architectures live; everything
    else in it is `default.md`, which is never migrated because copying the template would
    manufacture a fake "personalised" file that verify_orchestrator_identity() would then
    happily accept — the precise failure it exists to catch.

    Returns the overlay path when a migration happened, else None.
    """
    if _family(tier) != "orchestrator":
        return None
    slug = orchestrator_slug(name)
    if slug == "default":
        return None
    dest = _user_architecture_path(name, "orchestrator")
    if dest.is_file():
        return None
    pdir, _src = resolve_prompts_dir()
    if pdir is None:
        return None
    src = pdir / "cognitive-architectures" / "orchestrator" / f"{slug}.md"
    if not src.is_file():
        return None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        # BYTES, not text. read_text()/write_text() round-trips through universal newlines
        # and re-encodes with os.linesep, so on Windows a rescued LF file came out CRLF -
        # 11,050 bytes in, 11,228 out, a silent 178-byte rewrite of content this function
        # exists to PRESERVE. A migration that alters what it is rescuing is not a copy.
        dest.write_bytes(src.read_bytes())
        return dest
    except OSError:
        return None


def resolve_orchestrator_target(name: str) -> Tuple[Optional[Path], str]:
    """Where a GENERATED orchestrator architecture must be written to be findable.

    Now the USER-OWNED overlay (see user_prompts_dir), not the shipped library. Reads
    consult the overlay first, so write and read still cannot drift — but the file now
    outlives app and plugin upgrades instead of being deleted by them.

    Three bugs this exists to prevent, all real:

      1. `/ls-init-liteharness` documented its output as
         `.liteharness/prompts/cognitive-architectures/orchestrator/<username>.md`, a path
         resolve_prompts_dir() never returns. A file written there is unfindable, and
         "read this file" has no failure mode, so nothing would report it.

      2. It named the file after the HUMAN (git user.name) while resolve_cognitive_file()
         looks up the AGENT's name. The human is not the key anyone searches by.

      3. It wrote into a version-pinned, installer-managed directory, so a successful
         interview was one upgrade away from silently reverting to the shipped default.

    Returns (path, reason). Never None any more: the overlay is derived from the home
    directory and does not depend on any library resolving, which is the point — identity
    generation must not be silently skipped because a shipped tree was missing.

    ⚠️ THE CALLER MUST `mkdir(parents=True, exist_ok=True)` the parent. The old target was
    inside the shipped library, which always exists because an installer put it there;
    this one is user-owned and is genuinely absent on a first run. Writers that relied on
    the directory already existing will raise FileNotFoundError on exactly the machine
    this feature is for.
    """
    target = _user_architecture_path(name, "orchestrator")
    return target, f"user overlay {target.parent} (survives app and plugin upgrades)"


# ── Mode detection ───────────────────────────────────────────────────────────


def detect_mode(litesuite_hint: Optional[bool] = None) -> str:
    """'litesuite' when the session runs inside a LiteSuite pane, else 'standalone'.

    $LITEHARNESS_MODE overrides everything (spawners may set it; the /canvas/claude
    fallback spawn is KNOWN to omit pane envs — the filed LITESUITE_PANE_ID gap —
    so an explicit override beats inference). Otherwise pane/bridge envs decide;
    callers that already computed the answer pass litesuite_hint.
    """
    explicit = os.environ.get("LITEHARNESS_MODE", "").strip().lower()
    if explicit in ("litesuite", "standalone"):
        return explicit
    if litesuite_hint is not None:
        return "litesuite" if litesuite_hint else "standalone"
    if (
        os.environ.get("LITESUITE_PANE_ID", "").strip()
        or os.environ.get("LITESUITE_BRIDGE_TOKEN", "").strip()
        or os.environ.get("LITESUITE_CANVAS_SESSION", "").strip()
    ):
        return "litesuite"
    return "standalone"


# ── Composition ──────────────────────────────────────────────────────────────


def _read(prompts_dir: Path, rel: str) -> Optional[str]:
    f = prompts_dir / rel
    if not f.is_file():
        return None
    try:
        return f.read_text(encoding="utf-8").strip()
    except OSError:
        return None


TEMPLATE_ONLY_START = "<!-- TEMPLATE-ONLY:START -->"
TEMPLATE_ONLY_END = "<!-- TEMPLATE-ONLY:END -->"
_SLOT_RE = re.compile(r"\{\{[A-Za-z0-9_]+\}\}")


def strip_template_scaffolding(text: str) -> str:
    """Remove blocks that describe the template's own PRE-generation state.

    🔴 WHY (WhiteDuct, virgin Sandbox, 2026-08-12). `default.md` opens with a blockquote
    reading *"This file is a TEMPLATE until you run /ls-init-liteharness ... Every
    `{{SLOT}}` below is a question the interview answers"*, while SKILL.md says
    **"Leave NO `{{SLOT}}` unreplaced."**

    That `{{SLOT}}` is not a slot. It is PROSE ABOUT slots, and there is no value to
    substitute it with — so the rule was literally unsatisfiable, and the generated
    architecture would either keep a placeholder or keep a notice telling its owner the
    file has not been generated yet. Scaffolding must be DELETED, not filled.

    ⭐ The literal `{{SLOT}}` is deliberately LEFT INSIDE the marked block. If a caller
    forgets to strip, unfilled_slots() reports it and render_architecture() refuses to
    write — so the thing that used to make the rule unsatisfiable is now the tripwire that
    detects the omission. A trap you cannot remove becomes a detector you cannot silence.
    """
    out, depth = [], 0
    for line in text.splitlines(keepends=True):
        marker = line.strip()
        if marker == TEMPLATE_ONLY_START:
            depth += 1
            continue
        if marker == TEMPLATE_ONLY_END:
            depth = max(0, depth - 1)
            continue
        if depth == 0:
            out.append(line)
    return "".join(out)


def unfilled_slots(text: str) -> list[str]:
    """Every `{{SLOT}}` still present, in order of first appearance, deduplicated."""
    seen, found = set(), []
    for m in _SLOT_RE.finditer(text):
        if m.group(0) not in seen:
            seen.add(m.group(0))
            found.append(m.group(0))
    return found


def render_architecture(template: str, values: dict[str, str]) -> str:
    """Substitute, strip scaffolding, and REFUSE to return anything still holding a slot.

    The 'leave no slot unreplaced' rule lived only in SKILL.md prose, which means it was
    enforced by whether the agent doing the generation remembered it. This makes it a
    function that raises. A rule stated in prose is a hope; a rule that returns non-zero
    is a gate.
    """
    text = template
    for key, val in values.items():
        text = text.replace("{{" + key + "}}", val)
    text = strip_template_scaffolding(text)
    remaining = unfilled_slots(text)
    if remaining:
        raise ValueError(
            "refusing to write an architecture with unreplaced placeholders: "
            + ", ".join(remaining)
            + ". If one of these is PROSE about slots rather than a slot, wrap that block "
            + f"in {TEMPLATE_ONLY_START} / {TEMPLATE_ONLY_END} so it is deleted, not filled."
        )
    return text


def _fill_slots(text: str) -> str:
    """Fill {{USER_TRUNK}} (orchestrator-role.md). Empty is a documented state —
    the role doc's default trunk fires when the slot is blank."""
    return text.replace("{{USER_TRUNK}}", os.environ.get("LITEHARNESS_USER_TRUNK", "").strip())


def compose(tier: str, mode: str) -> str:
    """Build the full preamble payload for a tier+mode. ALWAYS returns printable
    text — on failure that text is a loud diagnostic, never empty/None, because a
    silently-undelivered preamble is an unconstrained agent (see module docstring).
    """
    prompts_dir, source = resolve_prompts_dir()
    if prompts_dir is None:
        return (
            "[LITEHARNESS] ⚠ ROLE PREAMBLE NOT DELIVERED — no prompt library found "
            f"({source}). You are operating WITHOUT role doctrine: stay within your "
            f"spawn prompt, make no destructive or outward-facing moves, and report "
            f"this delivery failure to your orchestrator/human immediately."
        )

    tier_key = _family(tier)
    tier_file = TIER_FILES.get(tier_key)
    warn = ""
    if tier_file is None:
        tier_file = FALLBACK_TIER_FILE
        warn = (
            f"\n> ⚠ Unknown role '{tier}' — delivering the builder preamble as the "
            f"safe default. If your role is real, add it to TIER_FILES in "
            f"liteharness/prompts.py and to the prompt library."
        )

    sections = []
    missing = []

    body = _read(prompts_dir, tier_file)
    if body is None:
        missing.append(tier_file)
    else:
        sections.append(_fill_slots(body))

    mode_files = (
        LITESUITE_FILES if mode == "litesuite"
        else STANDALONE_EXTRAS.get(tier_key, []) if mode == "standalone" else []
    )
    for rel in ALWAYS_FILES + mode_files:
        text = _read(prompts_dir, rel)
        if text is None:
            missing.append(rel)
        else:
            sections.append(f"<!-- {rel} -->\n{text}")

    where = (
        "INSIDE a LiteSuite pane — the Spatial Bootstrap above is your app cheatsheet"
        if mode == "litesuite"
        else "in a STANDALONE CLI (no LiteSuite pane around you) — app/bridge features "
        "need a running LiteSuite; your doctrine is inlined below in full"
    )
    header = (
        f"## Role Preamble — {_roles.canonical(tier_key)} ({mode})\n"
        f"You are running {where}.\n"
        f"Tool access is NOT role-gated: a scout/critic edits nothing because the "
        f"assigned scope is read-only, not because it can't.\n"
        f"Prompt library: {prompts_dir} (source {source}) — protocols/, "
        f"cognitive-architectures/ live there.{warn}"
    )
    if missing:
        header += (
            f"\n> ⚠ MISSING from the library and NOT delivered: {', '.join(missing)} — "
            f"report this to your orchestrator."
        )

    return header + "\n\n" + "\n\n---\n\n".join(sections)


TIER_CARDS_FILE = Path(__file__).with_name("tier_cards.json")

#: the user's ceiling for what a compaction re-injects: "A <=2 KB tier card + pointer".
TIER_CARD_MAX_BYTES = 2048


#: Hard rule for EVERY tier while LiteSuite is running (the user 2026-11-25: "litesuite running = all
#: media is displayed threw it to me"). It is printed in the SessionStart cheatsheet, in the role card
#: after every compaction (a long-lived seat compacts many times and the startup text is gone), and
#: taught by the LiteSuite plugin's canvas-display.md. One line so the card stays under TIER_CARD_MAX_BYTES.
MEDIA_RULE = (
    "Every image, video, audio clip or page the human should see is shown through LiteSuite: "
    "`ask action=media path=<abs path> title=...` (MCP `ask`, or `lst run ask action=media`; "
    "interactive pages: Theater). A bare file path in chat is not shown. "
    "Only when LiteSuite is down, give the path."
)


def tier_card(tier: str, litesuite_hint: Optional[bool] = None) -> str:
    """The <=2 KB card SessionStart(source=compact) prints instead of the full doctrine.

    Composed from tier_cards.json, so ratified wording is a one-file edit: the LOOP
    (only where the tier's include_loop is true), the tier's own five rules, and the
    pointer to the full doctrine plus the command that reprints it. A tier with no
    entry gets the pointer alone. While LiteSuite is running (detect_mode) the media
    hard rule (MEDIA_RULE) sits just above that pointer, for every tier.
    """
    import json

    data = json.loads(TIER_CARDS_FILE.read_text(encoding="utf-8"))
    key = _family(tier, "worker")
    entry = data.get("tiers", {}).get(key, {})
    shown = _roles.canonical(key)
    lines = [f"## Role card: {shown} (after compaction; the full doctrine is one Read away)"]
    if entry.get("include_loop"):
        lines.append("THE LOOP (outranks everything):")
        lines += [f"{i}. {r['rule']}" for i, r in enumerate(data.get("loop", []), 1)]
    if entry.get("rules"):
        lines.append(f"Your {shown} rules:")
        lines += [f"{i}. {r['rule']}" for i, r in enumerate(entry["rules"], 1)]
    if detect_mode(litesuite_hint) == "litesuite":
        lines.append(f"LiteSuite is running, so media goes through it (hard rule, the user 2026-11-25): {MEDIA_RULE}")
    prompts_dir, source = resolve_prompts_dir()
    doctrine = entry.get("doctrine") or TIER_FILES.get(key) or FALLBACK_TIER_FILE
    if prompts_dir is not None:
        where = f"{prompts_dir / doctrine} and {prompts_dir / ALWAYS_FILES[0]}"
    else:
        where = f"<prompt library not found: {source}>"
    lines.append(f"Full doctrine: {where}. "
                 f"Reprint it with your architecture: python -m liteharness.hooks doctrine")
    return "\n".join(lines)


def emit(tier: str, litesuite_hint: Optional[bool] = None) -> None:
    """Print the composed preamble into SessionStart stdout (→ agent context).

    Called from hooks.register_presence. $LITEHARNESS_NO_PREAMBLE=1 skips (escape
    hatch for probes/tests). Any exception is CAUGHT AND PRINTED by the caller —
    never let preamble delivery break session start, never let it fail silently.
    """
    if os.environ.get("LITEHARNESS_NO_PREAMBLE", "").strip() == "1":
        return
    print("\n" + compose(tier, detect_mode(litesuite_hint)) + "\n")


# ---------------------------------------------------------------------------
# Generated orchestrator IDENTITY — the slash-command skill and its personality
# ---------------------------------------------------------------------------


def identity_cli(cli: str | None = None) -> str:
    """Normalize supported identity hosts; omitted CLI preserves Claude callers."""
    if cli is not None and not isinstance(cli, str):
        raise ValueError("identity CLI must be claude-code or codex-cli")
    key = "claude-code" if cli is None else cli.strip().lower()
    aliases = {"claude": "claude-code", "claude-code": "claude-code",
               "codex": "codex-cli", "codex-cli": "codex-cli"}
    if key not in aliases:
        raise ValueError(f"unsupported identity CLI {cli!r}; choose claude-code or codex-cli")
    return aliases[key]


def resolve_skill_target(name: str, cli: str | None = None) -> Tuple[Optional[Path], str]:
    """Where the GENERATED slash-command skill for an orchestrator must be written.

    `/ls-init-liteharness` produced a personality file and nothing else, so the
    command that loads it — the user's `/marker` — was a hand-built personal skill that
    existed on exactly one machine. Every other user finished the interview with an
    architecture they had no way to invoke.

    Claude Code discovers skills at `~/.claude/skills/<dir>/SKILL.md` and exposes each
    as `/<dir>`, so the directory name IS the command name. We slug it with the same
    `orchestrator_slug()` the architecture file uses, which is what keeps the two
    halves addressable by one key.

    Returns (path, reason). Never invents a fallback location: a skill written
    somewhere Claude Code does not scan is not a command, it is an unread file.
    """
    host = identity_cli(cli)
    home = Path.home()
    if not home or not str(home).strip():
        return None, "no home directory resolved"
    slug = orchestrator_slug(name)
    directory = ".claude" if host == "claude-code" else ".agents"
    return home / directory / "skills" / slug / "SKILL.md", f"{host} skills dir for {slug!r}"


def verify_orchestrator_identity(name: str, cli: str | None = None) -> Tuple[bool, str]:
    """Assert a generated orchestrator is actually LOADABLE under its own name.

    Generation is not done when the files exist — it is done when the RESOLVER
    returns them. Two distinct failures this catches, both of which were live:

      1. The architecture resolves to `default.md`. `resolve_cognitive_file()` falls
         back to the tier default so an orchestrator always has SOMETHING, which is
         correct behaviour and also means a personalised file that landed in the wrong
         place is indistinguishable from success. Checking only "did it resolve" can
         never see this; you must check WHICH FILE resolved.
      2. The architecture is named after the HUMAN. A `the user.md` sitting beside
         `default.md` looks like a completed interview and is never loaded by anything,
         because the resolver keys on the AGENT's name.

    Returns (ok, detail). Callers must be LOUD on False — an orchestrator silently
    running the generic architecture is the exact outcome the interview exists to avoid.
    """
    identity_cli(cli)  # Reject unsupported hosts before architecture early returns.
    slug = orchestrator_slug(name)
    arch = resolve_cognitive_file(name, "orchestrator")
    if arch is None:
        return False, f"no architecture resolves for {name!r} (slug {slug!r})"
    if arch.stem.lower() == "default" and slug != "default":
        return (
            False,
            f"{name!r} resolves to the SHIPPED DEFAULT ({arch}), not a generated "
            f"architecture — the personalised file is missing or was written where the "
            f"resolver cannot see it",
        )
    if arch.stat().st_size == 0:
        return False, f"architecture for {name!r} is EMPTY ({arch})"

    skill, why = resolve_skill_target(name, cli)
    if skill is None:
        return False, f"no skill target resolved: {why}"
    if not skill.is_file():
        return False, f"architecture OK ({arch.name}) but NO SKILL at {skill} — the user has a personality with no command to invoke it"
    if arch.name not in skill.read_text(encoding="utf-8", errors="replace"):
        return (
            False,
            f"skill {skill} does not reference its architecture {arch.name} — the two "
            f"halves are not linked, so the command will load nothing",
        )
    return True, f"{name!r}: architecture {arch} + skill {skill}, linked"


# ---------------------------------------------------------------------------
# Divergence diagnosis
# ---------------------------------------------------------------------------


def diagnose(name: str, tier: str = "orchestrator") -> str:
    """Show what EVERY candidate root holds, not just the winner.

    `resolve_prompts_dir()` returns the FIRST root that exists, which is the right
    behaviour and also means a single resolved path cannot reveal that two roots
    DISAGREE. Disagreeing roots is not hypothetical: on 2026-08-12 the repo tree
    carried `marker.md` while the installed plugin cache still carried `the user.md`,
    so the same call answered differently depending on which machine ran it, with no
    error either way.

    Reading one path tells you what you got. This tells you what you could have got.
    """
    slug = orchestrator_slug(name)
    lines = [f"cognitive architecture for {name!r} (slug {slug!r}) at tier {tier!r}", ""]

    # Same candidate order resolve_prompts_dir() uses, walked exhaustively instead of
    # stopping at the first hit.
    roots: list[tuple[str, Path]] = []
    override = os.environ.get("LITEHARNESS_PROMPTS_DIR", "").strip()
    if override:
        roots.append(("env", Path(override)))
    here = Path(__file__).resolve()
    for parent in list(here.parents)[:8]:
        cand = parent / "resources" / "liteharness-plugin" / "prompts"
        if cand.is_dir():
            roots.append(("repo", cand))
            break
    for parent in list(here.parents)[:8]:
        cand = parent / "LiteSuite" / "resources" / "liteharness-plugin" / "prompts"
        if cand.is_dir():
            roots.append(("sibling-repo", cand))
            break
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        packaged = (
            Path(local_app) / "Programs" / "litesuite-desktop"
            / "resources" / "liteharness-plugin" / "prompts"
        )
        if packaged.is_dir():
            roots.append(("install", packaged))
    for cand in _plugin_cache_candidates():
        roots.append((f"plugin-cache:{cand.parent.name}", cand))

    if not roots:
        return "no prompt library resolved in ANY known location"

    for label, root in roots:
        tier_dir = root / "cognitive-architectures" / (_TIER_TO_COG_DIR.get(_family(tier), tier))
        present = sorted(p.stem for p in tier_dir.glob("*.md")) if tier_dir.is_dir() else []
        mark = "HIT " if slug in present else "miss"
        lines.append(f"  [{mark}] {label:<22} {tier_dir}")
        lines.append(f"         holds: {', '.join(present) if present else '(nothing)'}")

    ok, detail = verify_orchestrator_identity(name)
    lines += ["", f"  => {'OK' if ok else 'PROBLEM'}: {detail}"]
    return "\n".join(lines)


if __name__ == "__main__":  # pragma: no cover
    import sys

    if len(sys.argv) != 2 or not sys.argv[1].strip():
        raise SystemExit("Usage: python -m liteharness.prompts <chosen-orchestrator-name>")
    print(diagnose(sys.argv[1]))
