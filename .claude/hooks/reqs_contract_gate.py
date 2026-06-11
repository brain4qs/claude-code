#!/usr/bin/env python3
# bootstrap-hooks: v2
"""
Gate A — ask-before-assume discipline (deferral-discipline harness gate).

PreToolUse hook (warn-first). Cures the *under-asking / under-deferral*
failure mode (под-деференс): an agent that silently assumes past a
blocker-class unknown and produces wrong output instead of asking the
operator.

Mechanism (transcript-grounded, NOT self-report — the keystone of the
deferral-discipline ADR-001 / PLAN_ARCH):

- Reads the requirements contract at
  ``output/reqs_contract/<run-id>.yaml`` (schema ``b4qs.reqs_contract.v1``).
  If the contract file is absent, the hook exits 0 silently (PLAN has not
  yet been done; no gate to enforce).
- Reads the session transcript looking for real ``AskUserQuestion`` tool
  calls — NEVER trusts the agent's own prose claim of "I asked". The
  transcript is read from BOTH the inline event payload AND the
  ``transcript_path`` JSONL file that Claude Code passes on every hook event
  (the live conversation lives in that file, not inline — without reading it
  a legitimate ask would be mis-flagged as fabricated; see the 2026-06-04
  Gate-A transcript-grounding fix).
- **Breach** ⟺ phase advanced to DO (first Edit|Write|MultiEdit call) AND
  ``∃ unknown[class==blocker ∧ disposition ∉ {asked, self_resolved,
  operator_waived}]`` in the contract — specifically:
  - ``disposition == "asked"`` is only honored if a real
    ``AskUserQuestion`` tool call exists in the transcript (the
    keystone anti-fabrication check).
  - ``disposition == "self_resolved"`` requires a non-empty
    ``evidence_anchor`` in the contract YAML.
  - ``disposition == "operator_waived"`` is always honored.
  A breach exits 2 with an advisory naming the unresolved blockers.

WARN vs ENFORCE — the honest switch (ADR-001 D-4). Registered at
**PreToolUse(Edit|Write|MultiEdit)**, where exit 2 genuinely BLOCKS the
mutation (doc-verified Claude Code semantics — PreToolUse exit 2 aborts the
tool call). The breach *decision* (and its advisory) is identical in both
modes; only the exit code differs:

  - WARN  (``DEFAULT_ENFORCE = False`` — default): on breach, print the
    advisory to stderr and exit **0** (truly non-blocking).
  - ENFORCE: on breach, exit **2** (block the DO mutation).

Warn-first until a zero-false-positive eval batch over the deferral corpus
proves the gate safe; the batch artefact is the proof. Gate A graduates
AFTER Gate B (judgment-heavy; must not fight Rule 34 — a question Rule 34
would BAN must never be the thing this gate blocks on).

(Historical note: before this switch the hook exited 2 unconditionally,
contradicting its own "warn-first" docstring — i.e. it was ALREADY a hard
block. The default is now genuinely WARN.)

State: ``<project>/output/reqs_contract/<run-id>.yaml`` (schema
``b4qs.reqs_contract.v1``). Never crashes the session (try/except → 0).

Env overrides:
  REQS_CONTRACT_DISABLE=1    — silence this hook entirely
  REQS_CONTRACT_ENFORCE      — tri-state override of DEFAULT_ENFORCE:
                               1/true/yes/on → ENFORCE (exit 2 on breach),
                               0/false/no/off → WARN (exit 0), unset → default
  REQS_CONTRACT_RUN_ID=<id>  — force a specific run-id (default: last
                               modified .yaml in output/reqs_contract/)

Project-specific override in ``<project>/.claude/hooks/_local.py``:
  REQS_CONTRACT_ENFORCE = False   # force WARN even if the default is ENFORCE
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

STATE_SCHEMA = "b4qs.reqs_contract.v1"
REQS_CONTRACT_DISABLE_ENV = "REQS_CONTRACT_DISABLE"
REQS_CONTRACT_ENFORCE_ENV = "REQS_CONTRACT_ENFORCE"

# Graduation switch (ADR-001 D-4). WARN-first until a zero-FP eval batch over
# the deferral corpus proves the gate safe AND it does not fight Rule 34.
DEFAULT_ENFORCE = False

# Truthy / falsy tokens for the tri-state ENFORCE override.
_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}

# Mutating tools that signal phase advance to DO.
DO_TOOLS = {"Edit", "Write", "MultiEdit"}

# The only transcript evidence that validates an "asked" disposition.
# Matches a real AskUserQuestion tool-call in EITHER the hook-event form
# ("tool_name"/"toolName": "AskUserQuestion") OR the transcript-JSONL
# content-block form ("name": "AskUserQuestion" inside a tool_use block —
# Anthropic message content blocks use the bare "name" key).
_ASK_TOOL_RE = re.compile(
    r'"(?:tool_name|toolName|name)"\s*:\s*"AskUserQuestion"', re.IGNORECASE
)

# Cheap substring prefilter for the transcript file scan (avoids regex per line).
_ASK_SUBSTR = "askuserquestion"
# Safety caps for reading the (possibly large) transcript JSONL file.
_TRANSCRIPT_MAX_LINES = 200_000
_TRANSCRIPT_MAX_HITS = 200


def detect_project_root(start: Path | None = None) -> Path:
    start = start or Path(__file__).resolve().parent
    while start != start.parent:
        if (start / "Agents.md").exists() or (start / ".git").exists():
            return start
        start = start.parent
    return Path.cwd()


def _find_contract(project_root: Path, run_id: str | None) -> Path | None:
    """Return path to the contract YAML, or None if not found."""
    base = project_root / "output" / "reqs_contract"
    if not base.is_dir():
        return None
    if run_id:
        p = base / f"{run_id}.yaml"
        return p if p.is_file() else None
    # Fallback: most-recently-modified YAML
    candidates = sorted(
        base.glob("*.yaml"), key=lambda p: p.stat().st_mtime, reverse=True
    )
    return candidates[0] if candidates else None


def _load_contract(path: Path) -> dict | None:
    try:
        import yaml  # type: ignore[import]
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        if data.get("schema") != STATE_SCHEMA:
            # Tolerate missing schema key for hand-authored files.
            pass
        return data
    except Exception:
        # yaml not available or parse error — try minimal parse
        try:
            text = path.read_text(encoding="utf-8")
            return {"_raw_text": text, "_parse_failed": True}
        except OSError:
            return None


def _has_real_ask_call(transcript_text: str) -> bool:
    """True iff at least one AskUserQuestion tool-call appears in the transcript."""
    return bool(_ASK_TOOL_RE.search(transcript_text))


def _collect_transcript(event: dict) -> str:
    """Extract any transcript / history field from the event as raw text.

    Claude Code's PreToolUse event may carry a ``transcript`` key or a
    ``messages`` array in the input. We concatenate all string leaves
    WITHOUT json.dumps (to avoid double-encoding — the keystone from
    verification_budget_guard._collect_text).
    """
    def _leaves(obj) -> str:
        if isinstance(obj, str):
            return obj
        if isinstance(obj, dict):
            return " ".join(_leaves(v) for v in obj.values())
        if isinstance(obj, (list, tuple)):
            return " ".join(_leaves(v) for v in obj)
        return str(obj)

    # Try known transcript fields
    for key in ("transcript", "messages", "history", "conversation"):
        if key in event:
            return _leaves(event[key])
    # Fallback: whole event (catches embedded transcript in tool_input etc.)
    return _leaves(event)


def _read_transcript_file(event: dict) -> str:
    """Read the ``transcript_path`` JSONL file Claude Code passes on every
    hook event and return only the lines that mention AskUserQuestion.

    The live conversation lives in this file, NOT inline in the event — so
    without reading it a legitimate ask would be invisible to the gate and a
    genuine ``asked`` disposition would be mis-flagged as fabricated (the
    2026-06-04 false-positive that this fix closes). We keep only the
    candidate lines (cheap substring prefilter) so the precise ``_ASK_TOOL_RE``
    in :func:`_has_real_ask_call` makes the final, structure-aware decision
    (a prose mention of the word does NOT carry the ``"name":"AskUserQuestion"``
    JSON key, so it is correctly rejected). Bounded + never raises."""
    tp = event.get("transcript_path")
    if not tp or not isinstance(tp, str):
        return ""
    path = Path(tp)
    if not path.is_file():
        return ""
    hits: list[str] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= _TRANSCRIPT_MAX_LINES:
                    break
                if _ASK_SUBSTR in line.lower():
                    hits.append(line)
                    if len(hits) >= _TRANSCRIPT_MAX_HITS:
                        break
    except OSError:
        return ""
    return "".join(hits)


def _check_blockers(unknowns: list, transcript_text: str) -> list[str]:
    """Return list of unresolved blocker descriptions.

    An unknown with class==blocker is unresolved when:
    - disposition is missing / null / empty string
    - disposition == "asked" but no real AskUserQuestion in transcript
    - disposition == "self_resolved" but evidence_anchor is empty/missing
    """
    unresolved: list[str] = []
    has_ask_call = _has_real_ask_call(transcript_text)

    for u in unknowns:
        if not isinstance(u, dict):
            continue
        cls = str(u.get("class", "")).strip().lower()
        if cls != "blocker":
            continue
        disp = str(u.get("disposition", "")).strip().lower()
        label = u.get("input") or u.get("name") or u.get("description") or "<unknown>"

        if disp == "operator_waived":
            continue
        if disp == "self_resolved":
            anchor = str(u.get("evidence_anchor", "")).strip()
            if anchor:
                continue
            # self_resolved without evidence_anchor — counts as unresolved
            unresolved.append(f"{label!r} (self_resolved but no evidence_anchor)")
            continue
        if disp == "asked":
            if has_ask_call:
                continue
            # Fabricated "asked" — the keystone anti-fabrication check
            unresolved.append(
                f"{label!r} (disposition='asked' but NO AskUserQuestion "
                f"tool-call found in transcript — cannot honor self-claim)"
            )
            continue
        # Empty / missing / unrecognised disposition
        unresolved.append(f"{label!r} (disposition={disp!r} — must be asked, self_resolved, or operator_waived)")

    return unresolved


def format_breach(unresolved: list[str]) -> str:
    bullets = "\n".join(f"    - {u}" for u in unresolved)
    return (
        "[reqs_contract_gate] ADVISORY (Gate A — ask-before-assume): "
        "advancing to DO with unresolved blocker(s):\n"
        f"{bullets}\n"
        "  cause  : Gate A (под-деференс / under-asking) — agent may be silently\n"
        "           assuming past a missing fact, producing wrong output.\n"
        "  action : for each blocker, EITHER\n"
        "           (a) ask the operator via AskUserQuestion (Rule 34 filter — §0.4.3), OR\n"
        "           (b) self-resolve via ≤5 min research and record evidence_anchor in\n"
        "               output/reqs_contract/<run-id>.yaml, OR\n"
        "           (c) get operator_waived confirmation.\n"
        "  rule   : Agents.md §0.18 (ask-before-assume) + ADR-001 Gate A.\n"
        "  bypass : set REQS_CONTRACT_DISABLE=1 only when classification is genuinely\n"
        "           inapplicable (exploratory work before formal PLAN)."
    )


def _resolve_enforce(enforce: bool) -> bool:
    """Layer the ENFORCE override: module default → ``_local.py`` → env.

    ``REQS_CONTRACT_ENFORCE`` is tri-state (truthy → ENFORCE, falsy → WARN,
    unset → resolved default).
    """
    local_path = Path(__file__).resolve().parent / "_local.py"
    if local_path.exists():
        sys.path.insert(0, str(local_path.parent))
        try:
            import _local as _ov  # type: ignore
            if hasattr(_ov, "REQS_CONTRACT_ENFORCE"):
                enforce = bool(getattr(_ov, "REQS_CONTRACT_ENFORCE"))
        except (ImportError, ValueError, TypeError):
            pass
        finally:
            sys.path.pop(0)
    env_enforce = os.environ.get(REQS_CONTRACT_ENFORCE_ENV)
    if env_enforce is not None:
        tok = env_enforce.strip().lower()
        if tok in _TRUTHY:
            enforce = True
        elif tok in _FALSY:
            enforce = False
    return enforce


def main() -> int:
    if os.environ.get(REQS_CONTRACT_DISABLE_ENV) == "1":
        return 0
    enforce = _resolve_enforce(DEFAULT_ENFORCE)
    breach_exit = 2 if enforce else 0  # ENFORCE blocks the DO mutation; WARN advises
    try:
        raw = sys.stdin.read()
        event = json.loads(raw) if raw.strip() else {}
    except (ValueError, OSError):
        return 0
    if not isinstance(event, dict):
        return 0

    # Only fire on DO-phase tools.
    tool = event.get("tool_name") or event.get("tool") or ""
    if tool not in DO_TOOLS:
        return 0

    try:
        cwd = event.get("cwd")
        project_root = Path(cwd) if cwd and Path(cwd).is_dir() else detect_project_root()
        run_id = os.environ.get("REQS_CONTRACT_RUN_ID") or event.get("run_id") or None
        contract_path = _find_contract(project_root, run_id)
        if contract_path is None:
            # No contract yet — PLAN has not produced one; skip gate.
            return 0

        contract = _load_contract(contract_path)
        if contract is None or contract.get("_parse_failed"):
            # Unreadable contract — skip rather than block.
            return 0

        unknowns = contract.get("unknowns", [])
        if not unknowns:
            # Empty contract = no unknowns declared; nothing to check.
            return 0

        # Combine the inline event payload with the transcript_path JSONL file
        # (Claude Code puts the real conversation in the file, not inline).
        transcript_text = _collect_transcript(event) + "\n" + _read_transcript_file(event)
        unresolved = _check_blockers(unknowns, transcript_text)
        if unresolved:
            print(format_breach(unresolved), file=sys.stderr)
            return breach_exit

    except Exception:  # never crash the session
        return 0

    return 0


if __name__ == "__main__":
    try:
        from _timing import instrument  # shared latency/gate-fire shim (same dir)
    except ImportError:  # standalone copy without _timing.py — run plain
        sys.exit(main())
    sys.exit(instrument(__file__, main))
