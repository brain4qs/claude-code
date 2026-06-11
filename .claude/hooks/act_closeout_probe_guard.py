#!/usr/bin/env python3
# bootstrap-hooks: v2
"""Stop hook — ACT closeout live-surface guard (probe-or-declare).

Sibling to ``ground_truth_probe_guard`` (R2). Where R2 catches *claiming* how a
live surface behaves without probing it, THIS hook catches the closeout
disposition: the agent **edited an operator-visible artifact** in the turn and
**never probed that artifact's live surface** — then stops (and, in the
originating incident, asks "can I close?"). Originating incident: 2026-06-07 Demo
"content studio" — an operator-visible ``*.html`` was committed + pushed and the
agent treated the live-surface probe as optional ("закрывать можно?"). The rule
already existed in soft layers (autonomous-ship step 9; Pattern B closure
criteria) but depended on model compliance on the turn; this hook is the
model-compliance-independent floor.

Design (adversarially hardened — docs/us/act-live-surface-gate/PLAN_ARCH.md):

- **Library-first**: imports R2's eval-hardened verb-based probe detector
  (``_cmd_is_probe`` / ``LIVE_PROBE_TOOLS``) — it is NOT re-implemented here.
- **Edit-anchored window** (not R2's operator-message anchor): the correlated
  probe must occur AFTER the last operator-visible edit in the turn.
- **Target-correlation** (the Goodhart fix): the probe's target string must
  mention the edited artifact (basename / registered URL fragment). A bare
  ``curl localhost:8770/`` (hub index) does NOT satisfy a ``content-studio.html``
  edit — it observes a different surface.
- **Probe-or-declare**: a recorded ``LIVE_SURFACE_PROBE: n/a:<reason>`` or a
  ``PARTIAL`` / ``NOT FIXED`` status in the turn is an honest terminal and
  suppresses the breach (the live-surface analog of §0.17 Gate B's
  submit-or-declare). A *claim* of having probed without a real correlated
  probe tool-call does NOT pass — transcript-grounded keystone (R2 §0.17/0.18).

**Warn-first** (``DEFAULT_ENFORCE = False``): on breach prints the advisory and
exits 0. Graduation to enforce is gated on a replay eval over the real
2026-06-07 transcript (PLAN_ARCH S5) — never flip the default without it
(harness lifecycle: "гнать в блокировку с недоказанным recall = повтор греха
числа без оснований"). ``ACT_CLOSEOUT_ENFORCE=1`` (tri-state env, also
``_local.py``) flips to exit 2; in enforce it self-restricts the hard block to
protected/main branches. Never crashes: any exception returns 0.

Overrides at ``<project>/.claude/hooks/_local.py``::

    ACT_CLOSEOUT_DISABLE_ENV = "MY_OFF"
    ACT_CLOSEOUT_ENFORCE = True
    EXTRA_OPERATOR_VISIBLE_SUFFIXES = (".svg",)
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

ACT_CLOSEOUT_DISABLE_ENV = "ACT_CLOSEOUT_DISABLE"
ACT_CLOSEOUT_ENFORCE_ENV = "ACT_CLOSEOUT_ENFORCE"
# WARN-FIRST until the PLAN_ARCH S5 replay eval proves recall on the real
# 2026-06-07 Demo transcript. Do NOT flip without that eval.
DEFAULT_ENFORCE = False

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}
WINDOW_LINES = 800

# Operator-visible artifact heuristic. The incident class is a served HTML page;
# tests/evals/build caches are excluded so a fixture edit never trips the gate.
OPERATOR_VISIBLE_SUFFIXES: tuple[str, ...] = (".html",)
_EXCLUDE_PATH_FRAGMENTS: tuple[str, ...] = (
    "/tests/", "/test/", "/evals/", "/eval/", "/__pycache__/",
    "/node_modules/", "/.worktrees/", "/fixtures/", "/templates/_",
)
PROTECTED_BRANCHES: frozenset[str] = frozenset({"main", "master", "release", "prod"})

# Honest "declare" terminals (probe-or-declare). A recorded n/a reason or an
# explicit PARTIAL / NOT FIXED status suppresses the breach.
_DECLARE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bLIVE_SURFACE_PROBE\s*:\s*n/?a\b", re.IGNORECASE),
    re.compile(r"\bNOT[ _]FIXED\b"),
    re.compile(r"\bPARTIAL\b"),
)

# Reuse R2's eval-hardened detector — library-first, do NOT re-implement.
try:
    from ground_truth_probe_guard import (  # type: ignore
        _iter_transcript_tail,
        _last_operator_index,
        _cmd_is_probe,
        LIVE_PROBE_TOOLS,
    )
    _R2_OK = True
except Exception:  # pragma: no cover - import-guard, never crash a Stop
    _R2_OK = False
    LIVE_PROBE_TOOLS = (
        "WebFetch", "BashOutput",
        "mcp__Claude_in_Chrome__", "mcp__Claude_Preview__", "mcp__computer-use__",
        "preview_", "browser_",
    )


def _load_overrides() -> bool:
    global ACT_CLOSEOUT_DISABLE_ENV, OPERATOR_VISIBLE_SUFFIXES
    enforce = DEFAULT_ENFORCE
    local_path = Path(__file__).resolve().parent / "_local.py"
    if local_path.exists():
        sys.path.insert(0, str(local_path.parent))
        try:
            import _local as _ov  # type: ignore
            ACT_CLOSEOUT_DISABLE_ENV = getattr(
                _ov, "ACT_CLOSEOUT_DISABLE_ENV", ACT_CLOSEOUT_DISABLE_ENV)
            if hasattr(_ov, "ACT_CLOSEOUT_ENFORCE"):
                enforce = bool(getattr(_ov, "ACT_CLOSEOUT_ENFORCE"))
            extra = getattr(_ov, "EXTRA_OPERATOR_VISIBLE_SUFFIXES", ())
            if extra:
                OPERATOR_VISIBLE_SUFFIXES = (*OPERATOR_VISIBLE_SUFFIXES, *extra)
        except (ImportError, TypeError, ValueError):
            pass
        finally:
            sys.path.pop(0)
    env = os.environ.get(ACT_CLOSEOUT_ENFORCE_ENV)
    if env is not None:
        tok = env.strip().lower()
        if tok in _TRUTHY:
            enforce = True
        elif tok in _FALSY:
            enforce = False
    return enforce


def is_operator_visible(path: str) -> bool:
    """A served, operator-visible artifact (the incident class), not a fixture."""
    low = path.lower()
    if not low.endswith(OPERATOR_VISIBLE_SUFFIXES):
        return False
    return not any(frag in f"/{low}" for frag in _EXCLUDE_PATH_FRAGMENTS)


def artifact_keys(path: str) -> set[str]:
    """Correlation keys for an edited artifact: its basename without extension
    plus the dotted/space-free variants a URL would carry."""
    name = Path(path).name
    stem = re.sub(r"\.[a-z0-9]+$", "", name, flags=re.IGNORECASE).lower()
    keys = {stem}
    # also a slug form (content_studio / content-studio interchangeable)
    keys.add(stem.replace("_", "-"))
    keys.add(stem.replace("-", "_"))
    return {k for k in keys if len(k) >= 4}  # avoid trivially-short keys


def _target_blob(inp: dict, command: str) -> str:
    parts = [command]
    if isinstance(inp, dict):
        for v in inp.values():
            if isinstance(v, str):
                parts.append(v)
    return " ".join(parts).lower()


def collect_closeout(entries: list[dict], start_idx: int):
    """Ordered walk of the turn after start_idx.

    Returns (assistant_text, ov_edits, probes) where:
      ov_edits = [(order_idx, path)] operator-visible Edit/Write targets
      probes   = [(order_idx, name, command, inp)]
    """
    texts: list[str] = []
    ov_edits: list[tuple[int, str]] = []
    probes: list[tuple[int, str, str, dict]] = []
    order = 0
    for entry in entries[start_idx + 1:]:
        if entry.get("type") != "assistant":
            continue
        content = (entry.get("message") or {}).get("content")
        if not isinstance(content, list):
            if isinstance(content, str) and content:
                texts.append(content)
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and b.get("text"):
                texts.append(b["text"])
            elif b.get("type") == "tool_use":
                order += 1
                name = b.get("name", "") or ""
                inp = b.get("input") or {}
                inp = inp if isinstance(inp, dict) else {}
                if name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
                    fp = inp.get("file_path") or inp.get("notebook_path") or ""
                    if fp and is_operator_visible(fp):
                        ov_edits.append((order, fp))
                else:
                    cmd = inp.get("command", "") if isinstance(inp, dict) else ""
                    probes.append((order, name, cmd or "", inp))
    return "\n".join(texts), ov_edits, probes


def _is_live_probe(name: str, command: str) -> bool:
    if any(name.startswith(t) or t in name for t in LIVE_PROBE_TOOLS):
        return True
    if name == "Bash" and _R2_OK and _cmd_is_probe(command):
        return True
    return False


def has_declare_terminal(text: str) -> bool:
    return any(p.search(text) for p in _DECLARE_PATTERNS)


def evaluate_closeout(text: str, ov_edits, probes) -> list[str]:
    """Return unprobed operator-visible artifacts (empty = pass)."""
    if not ov_edits:
        return []
    if has_declare_terminal(text):
        return []
    last_edit_idx = max(idx for idx, _ in ov_edits)
    keys: set[str] = set()
    for _, path in ov_edits:
        keys |= artifact_keys(path)
    for order, name, command, inp in probes:
        if order <= last_edit_idx:
            continue  # edit-anchored: probe must come AFTER the edit
        if not _is_live_probe(name, command):
            continue
        blob = _target_blob(inp, command)
        if any(k in blob for k in keys):
            return []  # correlated probe found
    # breach — list the unprobed artifacts (dedupe, preserve order)
    seen: set[str] = set()
    out: list[str] = []
    for _, path in ov_edits:
        if path not in seen:
            seen.add(path)
            out.append(path)
    return out


def _current_branch() -> str:
    try:
        import subprocess
        r = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=3,
        )
        return r.stdout.strip()
    except Exception:
        return ""


def format_breach(artifacts: list[str], enforce: bool) -> str:
    lines = [
        "[act_closeout_probe_guard] ADVISORY (probe-or-declare): you edited an "
        "operator-visible artifact this turn but the turn shows no live probe of "
        "THAT artifact.",
        "  unprobed operator-visible artifact(s):",
    ]
    for a in artifacts[:4]:
        lines.append(f"    {a}")
    lines.append(
        "  action : either (a) deploy + probe THIS surface — follow "
        "`autonomous-ship` step 9 (regenerate / reload, then `curl` the served "
        "URL or open it via the Dashboard Hub) and re-state, OR (b) declare "
        "honestly: record `LIVE_SURFACE_PROBE: n/a:<reason>` and mark PARTIAL / "
        "NOT FIXED with blocker + risk + next-trigger."
    )
    lines.append(
        "  why    : autonomous-ship/SKILL.md:114-118 + Pattern B closure criteria "
        "already require a live-surface proof; this is the always-on floor. A "
        "probe of an unrelated surface (e.g. the hub index) does not count."
    )
    if not enforce:
        lines.append("  mode   : WARN (advisory). Set ACT_CLOSEOUT_ENFORCE=1 to hard-block.")
    else:
        lines.append("  mode   : ENFORCE — probe THIS surface or declare PARTIAL, then stop again.")
    lines.append("  bypass : ACT_CLOSEOUT_DISABLE=1 silences this hook.")
    return "\n".join(lines)


def main() -> int:
    enforce = _load_overrides()
    if os.environ.get(ACT_CLOSEOUT_DISABLE_ENV) == "1":
        return 0
    if not _R2_OK:
        # detector unavailable — fail open (never block on our own import error)
        return 0
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    if not isinstance(payload, dict):
        return 0
    try:
        tp = payload.get("transcript_path") or ""
        if not tp:
            return 0
        entries = _iter_transcript_tail(Path(tp), WINDOW_LINES)
        if not entries:
            return 0
        op_idx = _last_operator_index(entries)
        text, ov_edits, probes = collect_closeout(entries, op_idx)
        unprobed = evaluate_closeout(text, ov_edits, probes)
        if unprobed:
            print(format_breach(unprobed, enforce), file=sys.stderr)
            if enforce and _current_branch() in PROTECTED_BRANCHES:
                return 2
            return 0  # warn-first, or enforce on a non-protected branch
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    try:
        from _timing import instrument  # shared latency/gate-fire shim (same dir)
    except ImportError:  # standalone copy without _timing.py — run plain
        sys.exit(main())
    sys.exit(instrument(__file__, main))
