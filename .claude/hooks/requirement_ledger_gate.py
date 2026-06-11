#!/usr/bin/env python3
# bootstrap-hooks: v2
"""Stop hook — Requirement-Ledger gate (attention-to-detail, Agents.md §0.18 sister).

Cures the *dropped-requirement* failure mode: the operator states a concrete
detail (a number, a "не X, а Y" correction, a unit/timezone swap, an explicit
target handle) and the agent ships an answer that silently drops it. Originating
incident: the 2026-06-05 Demo B4QS audit — across one day the operator had to
re-state dropped details ≥9 times ("запрашивал МСК, почему UTC?", "до 5 reddit",
"почему источников нет на витрине?"), escalating to profanity.

This is the per-turn, always-on twin of ``reqs-rectify`` audit class A12
(``count_a12`` — same atomic-constraint extraction, PLAN-first-cut surface) and
of Gate A (``reqs_contract_gate.py``, §0.18 — blocker classification). Where A12
runs on a PLAN draft and Gate A on the first DO edit, this hook fires at **Stop**
on EVERY operator task, independent of which skill (if any) is invoked.

Mechanism (transcript-grounded, NOT self-report — the same keystone as
``verification_budget_guard.py`` and ``evidence_anchor_check.py``):

1. From the Stop-event ``transcript_path`` JSONL, find the most recent *real*
   operator message (``type=user`` ∧ ``role=user`` ∧ a text block that is NOT a
   tool_result / system-reminder / skill-injection / slash-command-name).
2. Extract **atomic constraints** from it (deterministic regex, no LLM):
     • numeric limits  — "до 5", "не более 10", "раз в 15 мин", "N источников"
     • contrast/negation — "не X, а Y", "вместо", "а не", "только", "без"
     • unit / timezone / format swap — "МСК", "московское время", "UTC", "%"
     • explicit targets — "@handle"
     • exhaustive-mining triggers — "all-session", "полный mining",
       "проаудируй все", "все сессии", "весь корпус", "все логи"
3. Collect the assistant text emitted AFTER that operator message (this turn).
4. **Breach** ⟺ the operator message carries ≥1 atom AND the response turn shows
   neither a requirement-capture marker (``## Requirements captured`` /
   ``## Захваченные требования`` / ``## Учтённые детали``) NOR an echo of every
   atom. On breach the hook lists the un-echoed atoms.
5. **Hard Stop breach** for exhaustive-mining asks ⟺ the operator requested all
   sessions/logs/corpus and the closeout lacks corpus boundary, corpus count, and
   artifact path, or does not explicitly mark the item PARTIAL/BLOCKED. This is
   enforced by default because sampled evidence must not masquerade as full
   mining.

**Dual-registered** (2026-06-05): at ``PreToolUse(Edit|Write|MultiEdit)`` it
fires BEFORE the edit that would ship a dropped requirement (the operator's
"catch before отгрузка"), reading the text said so far this turn; at ``Stop`` it
re-checks the completed reply. Same ``evaluate()``; only the wording differs.

**Warn-first, graduation WITHHELD** (``DEFAULT_ENFORCE = False``): on breach it
prints the advisory and exits **0**. ``REQ_LEDGER_ENFORCE=1`` flips to exit 2.
Unlike its sibling R2 (``ground_truth_probe_guard``, GRADUATED to ENFORCE on the
Demo replay eval), R1 stays warn-first on purpose: its RECALL is **not
measurable** on the real corpus — the A2 dropped-MSK incident's original request
turn is unrecoverable, so the replay eval can only bound R1's false-positive rate
(5/48 real turns, all carrying genuine operator constraints), never prove it
catches a real drop. Graduating a hook whose recall is unproven, to BLOCK live
edits, would repeat the "numbers without evidence" failure this very cycle set
out to fix. R1 graduates only once a recoverable positive exists (instrument
drops going forward, or a planted-drop corpus). Tri-state env / ``_local.py`` as
usual. Never crashes: any exception returns 0.

Overrides at ``<project>/.claude/hooks/_local.py``::

    REQ_LEDGER_DISABLE_ENV = "MY_OFF"   # default env REQ_LEDGER_DISABLE=1 silences
    REQ_LEDGER_ENFORCE = True            # force ENFORCE even though default is WARN
    EXTRA_ATOM_PATTERNS = (re.compile(r"…"),)
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

STATE_SCHEMA = "b4qs.req_ledger.v1"  # reserved (this hook is currently stateless)
REQ_LEDGER_DISABLE_ENV = "REQ_LEDGER_DISABLE"
REQ_LEDGER_ENFORCE_ENV = "REQ_LEDGER_ENFORCE"
DEFAULT_ENFORCE = False  # warn-first; graduation withheld pending an eval batch

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}

WINDOW_LINES = 800  # transcript tail to scan

# A capture marker in the response turn satisfies the gate wholesale.
_CAPTURE_MARKER_RE = re.compile(
    r"##\s*(?:requirements?\s+captured|захваченные\s+требовани\w*|"
    r"учт[её]нные\s+детали|учт[её]нные\s+требовани\w*|detail\s+ledger)",
    re.IGNORECASE,
)

# --- atomic-constraint extraction (kept in sync with reqs-rectify count_a12) ---

# 1. Numeric limits / cadences: a digit bound to a constraint word or unit.
_NUM_LIMIT_RE = re.compile(
    r"\b(?:до|не\s+более|не\s+менее|максимум|минимум|раз\s+в|каждые|"
    r"up\s+to|at\s+most|at\s+least|every|no\s+more\s+than)\s+\d+\b"
    r"|\b\d+\s*(?:источник\w*|канал\w*|штук\w*|шт\.?|мин\w*|минут\w*|"
    r"час\w*|сек\w*|дн\w*|sources?|items?|min(?:ute)?s?|hours?|days?)\b",
    re.IGNORECASE,
)

# 2. Contrast / negation corrections — the operator pinning a non-default.
_CONTRAST_RE = re.compile(
    r"\bне\s+\w+[^,.;]{0,40}?,?\s+а\s+\w+"          # «не X, а Y»
    r"|\bвместо\b|\bа\s+не\b|\bтолько\b(?!\s+что)"   # «вместо» / «а не» / «только»
    r"|\bбез\s+\w+"                                   # «без X»
    r"|\bnot\s+\w+[^,.;]{0,40}?\s+but\s+\w+"          # «not X but Y»
    r"|\binstead\s+of\b",
    re.IGNORECASE,
)

# 3. Unit / timezone / format swaps — the MSK/UTC and %/currency class.
_UNIT_SWAP_RE = re.compile(
    r"\b(?:МСК|московск\w+\s+врем\w*|UTC|GMT|часов\w*\s+пояс\w*|"
    r"timezone|moscow\s+time|\d+\s*%|процент\w*|EUR|USD|RUB|руб\w*)\b",
    re.IGNORECASE,
)

# 4. Explicit targets: Telegram-style handles.
_HANDLE_RE = re.compile(r"@[A-Za-z_][A-Za-z0-9_]{2,}")

_EXHAUSTIVE_REQUEST_RE = re.compile(
    r"\b(?:all[-\s]?session(?:s)?|full\s+mining|full\s+corpus|all\s+logs?)\b"
    r"|\b(?:все\s+сессии|вс[её]\s+логи|весь\s+корпус|полн\w+\s+mining|"
    r"проаудируй\s+все|прогони\s+все|все\s+архив\w*|все\s+archived)\b",
    re.IGNORECASE,
)

_CORPUS_BOUNDARY_RE = re.compile(
    r"\b(?:corpus\s+boundary|границ\w*\s+корпус\w*|корпус\s*[:=]|"
    r"archived_sessions|\.codex/sessions|sessions/\*\*|Corpus files seen|"
    r"Deduplicated sessions|скан\w*\s+(?:корпус|сесс\w*|лог\w*))\b",
    re.IGNORECASE,
)

_CORPUS_COUNT_RE = re.compile(
    r"\b(?:Corpus files seen|Deduplicated sessions)\s*:\s*\d+\b"
    r"|\b\d+\s+(?:deduplicated\s+)?(?:sessions?|session\s+files?|"
    r"сесс\w*|файл\w*|лог\w*)\b",
    re.IGNORECASE,
)

_ARTIFACT_PATH_RE = re.compile(
    r"(?:^|\s|`)(?:[./\w-]+/)?output/[^\s`]+"
    r"|\bsession_scores\.(?:csv|jsonl)\b"
    r"|\ball_session_harness_audit\.md\b"
    r"|\b(?:artifact\s+path|путь\s+артефакт\w*)\b",
    re.IGNORECASE,
)

_PARTIAL_OR_BLOCKED_RE = re.compile(
    r"\b(?:PARTIAL|BLOCKED|NOT\s+FIXED|deferred|blocked|partial)\b"
    r"|частичн\w+|заблокирован\w+|не\s+выполн",
    re.IGNORECASE,
)

_ATOM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("numeric", _NUM_LIMIT_RE),
    ("contrast", _CONTRAST_RE),
    ("unit", _UNIT_SWAP_RE),
    ("target", _HANDLE_RE),
)

# Noise prefixes that mark a "user" entry as NOT a real operator message.
_NOISE_PREFIXES = (
    "Base directory for this skill:",
    "<task-notification",
    "<ci-monitor-event",
    "<system-reminder",
    "<command-name",
    "<local-command",
    "Caveat:",
    "[Request interrupted",
)


def _load_overrides() -> bool:
    """Layer _local.py + env over the module defaults. Returns enforce bool."""
    global REQ_LEDGER_DISABLE_ENV, _ATOM_PATTERNS
    enforce = DEFAULT_ENFORCE
    local_path = Path(__file__).resolve().parent / "_local.py"
    if local_path.exists():
        sys.path.insert(0, str(local_path.parent))
        try:
            import _local as _ov  # type: ignore
            REQ_LEDGER_DISABLE_ENV = getattr(_ov, "REQ_LEDGER_DISABLE_ENV", REQ_LEDGER_DISABLE_ENV)
            if hasattr(_ov, "REQ_LEDGER_ENFORCE"):
                enforce = bool(getattr(_ov, "REQ_LEDGER_ENFORCE"))
            extra = getattr(_ov, "EXTRA_ATOM_PATTERNS", ())
            if extra:
                _ATOM_PATTERNS = (
                    *_ATOM_PATTERNS,
                    *(("custom", p if isinstance(p, re.Pattern) else re.compile(p, re.IGNORECASE))
                      for p in extra),
                )
        except (ImportError, TypeError, ValueError):
            pass
        finally:
            sys.path.pop(0)
    env = os.environ.get(REQ_LEDGER_ENFORCE_ENV)
    if env is not None:
        tok = env.strip().lower()
        if tok in _TRUTHY:
            enforce = True
        elif tok in _FALSY:
            enforce = False
    return enforce


def _iter_transcript_tail(path: Path, max_lines: int = WINDOW_LINES) -> list[dict]:
    if not path.is_file():
        return []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return []
    out: list[dict] = []
    for line in lines[-max_lines:]:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _operator_text(entry: dict) -> str | None:
    """Real operator-typed text from a transcript entry, or None for noise."""
    if entry.get("type") != "user":
        return None
    msg = entry.get("message") or {}
    if msg.get("role") != "user":
        return None
    content = msg.get("content")
    if isinstance(content, str):
        txt = content
    elif isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None  # tool result echoed as a user turn — not operator typing
        txt = "\n".join(
            b.get("text", "") for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        ).strip()
    else:
        return None
    if not txt:
        return None
    s = txt.strip()
    if any(s.startswith(p) for p in _NOISE_PREFIXES):
        return None
    return txt


def find_last_operator_index(entries: list[dict]) -> int:
    """Index of the most recent real operator message, or -1."""
    for i in range(len(entries) - 1, -1, -1):
        if _operator_text(entries[i]) is not None:
            return i
    return -1


def _assistant_text_after(entries: list[dict], start_idx: int) -> str:
    """Concatenated assistant text from entries after ``start_idx``."""
    blobs: list[str] = []
    for entry in entries[start_idx + 1:]:
        if entry.get("type") != "assistant":
            continue
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
                    blobs.append(b["text"])
        elif isinstance(content, str) and content:
            blobs.append(content)
    return "\n".join(blobs)


def extract_atoms(text: str) -> list[tuple[str, str]]:
    """Return [(class, matched_fragment)] of atomic constraints in ``text``.

    >>> [c for c, _ in extract_atoms("подключи до 5 reddit и X до 10")]
    ['numeric', 'numeric']
    >>> [c for c, _ in extract_atoms("замени UTC на московское время")]
    ['unit', 'unit']
    >>> [c for c, _ in extract_atoms("не нужна авто-стилизация, а только по кнопке")]
    ['contrast']
    >>> extract_atoms("просто доведи до конца")
    []
    >>> [c for c, _ in extract_atoms("подключи @markettwits @if_stocks")]
    ['target', 'target']
    """
    atoms: list[tuple[str, str]] = []
    seen: set[str] = set()
    for cls, pat in _ATOM_PATTERNS:
        for m in pat.finditer(text):
            frag = m.group(0).strip()
            key = f"{cls}:{frag.lower()}"
            if frag and key not in seen:
                seen.add(key)
                atoms.append((cls, frag))
    return atoms


def _atom_echoed(cls: str, frag: str, response: str) -> bool:
    """Heuristic: did the response turn address this atom?"""
    low = response.lower()
    if cls == "target":
        return frag.lower() in low  # the @handle must reappear verbatim
    # For numeric / unit / contrast, echo any digit or the salient keyword.
    nums = re.findall(r"\d+", frag)
    if nums:
        return all(n in response for n in nums)
    # keyword echo: the longest alpha token of the fragment
    tokens = sorted(re.findall(r"[A-Za-zА-Яа-яЁё]{3,}", frag), key=len, reverse=True)
    return bool(tokens) and tokens[0].lower() in low


def evaluate(operator_msg: str, response: str) -> list[tuple[str, str]]:
    """Return the list of un-addressed atoms (empty = pass)."""
    atoms = extract_atoms(operator_msg)
    if not atoms:
        return []
    if _CAPTURE_MARKER_RE.search(response):
        return []  # explicit capture block satisfies the gate
    unaddressed = [(cls, frag) for cls, frag in atoms
                   if not _atom_echoed(cls, frag, response)]
    # Collective-unit rule: a unit/timezone/currency swap ("замени UTC на МСК")
    # surfaces two atoms (from + to), but echoing EITHER side addresses the one
    # requirement. If any unit atom was echoed, drop all unit atoms from the
    # un-addressed list (avoids flagging the "from" side as dropped). Numeric
    # atoms stay per-atom — "до 5 reddit" and "до 10 X" are distinct asks.
    unit_atoms = [a for a in atoms if a[0] == "unit"]
    if unit_atoms and any(_atom_echoed("unit", frag, response) for _, frag in unit_atoms):
        unaddressed = [a for a in unaddressed if a[0] != "unit"]
    return unaddressed


def evaluate_exhaustive_mining(operator_msg: str, response: str) -> list[str]:
    """Return missing proof fields for all-session/full-mining requests.

    Sampled evidence (memory, local rollouts, a few examples) is allowed only as
    a hypothesis source. A completed exhaustive-mining closeout must show a
    corpus boundary, a corpus count, and an artifact path. Honest PARTIAL/BLOCKED
    closeout is allowed because it does not masquerade as DONE.
    """
    if not _EXHAUSTIVE_REQUEST_RE.search(operator_msg):
        return []
    if _PARTIAL_OR_BLOCKED_RE.search(response) and re.search(
        r"\b(?:corpus|корпус|mining|сесс\w*|лог\w*|артефакт\w*|artifact)\b",
        response,
        re.IGNORECASE,
    ):
        return []
    missing: list[str] = []
    if not _CORPUS_BOUNDARY_RE.search(response):
        missing.append("corpus boundary")
    if not _CORPUS_COUNT_RE.search(response):
        missing.append("corpus count")
    if not _ARTIFACT_PATH_RE.search(response):
        missing.append("artifact path")
    return missing


def format_breach(unaddressed: list[tuple[str, str]], enforce: bool,
                  pre_edit: bool = False) -> str:
    lines = [
        "[requirement_ledger_gate] ADVISORY (attention-to-detail): the operator's "
        "message carries concrete constraints not echoed in your reply.",
        "  un-addressed atoms:",
    ]
    for cls, frag in unaddressed[:6]:
        lines.append(f"    [{cls}] «{frag}»")
    when = "before this edit ships" if pre_edit else "before closing"
    lines.append(
        f"  action : {when}, echo each atom in a '## Requirements captured' "
        "block (what you did with it / why deferred), or address it directly."
    )
    lines.append(
        "  cause  : dropped-requirement class (Agents.md §0.18 sister; B4QS Demo "
        "RCA 2026-06-05)."
    )
    if not enforce:
        lines.append("  mode   : WARN (advisory). Set REQ_LEDGER_ENFORCE=1 to hard-block.")
    else:
        lines.append("  mode   : ENFORCE — emit the capture block to proceed.")
    lines.append("  bypass : REQ_LEDGER_DISABLE=1 silences this hook.")
    return "\n".join(lines)


def format_exhaustive_breach(missing: list[str], pre_edit: bool = False) -> str:
    when = "before this edit ships" if pre_edit else "before closing"
    lines = [
        "[requirement_ledger_gate] ENFORCE (exhaustive-mining): the operator "
        "requested all-session/full-corpus mining, but the reply does not prove "
        "exhaustive coverage.",
        "  missing:",
    ]
    for field in missing:
        lines.append(f"    - {field}")
    lines.append(
        f"  action : {when}, provide corpus boundary + corpus count + artifact "
        "path, or mark the item PARTIAL/BLOCKED with the concrete blocker."
    )
    lines.append(
        "  cause  : sampled evidence must not be closed as exhaustive mining "
        "(RCA 2026-06-07 full-mining execution error)."
    )
    if pre_edit:
        lines.append("  mode   : WARN before edits; hard-blocks at Stop.")
    else:
        lines.append("  mode   : ENFORCE — blocks final closeout.")
    lines.append("  bypass : REQ_LEDGER_DISABLE=1 silences this hook.")
    return "\n".join(lines)


def main() -> int:
    enforce = _load_overrides()
    if os.environ.get(REQ_LEDGER_DISABLE_ENV) == "1":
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
        entries = _iter_transcript_tail(Path(tp))
        if not entries:
            return 0
        op_idx = find_last_operator_index(entries)
        if op_idx < 0:
            return 0
        operator_msg = _operator_text(entries[op_idx]) or ""
        response = _assistant_text_after(entries, op_idx)
        pre_edit = str(payload.get("hook_event_name") or "") == "PreToolUse"
        exhaustive_missing = evaluate_exhaustive_mining(operator_msg, response)
        if exhaustive_missing:
            print(format_exhaustive_breach(exhaustive_missing, pre_edit), file=sys.stderr)
            return 0 if pre_edit else 2
        unaddressed = evaluate(operator_msg, response)
        if unaddressed:
            # Dual-registered: at PreToolUse(Edit|Write) the "response" window is
            # the text said SO FAR this turn — fires before the edit that would
            # ship a dropped requirement (the operator's "catch before отгрузка").
            # At Stop it is the completed reply. Same evaluate(); only the wording
            # and (under ENFORCE) the block target differ.
            print(format_breach(unaddressed, enforce, pre_edit), file=sys.stderr)
            return 2 if enforce else 0
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    try:
        from _timing import instrument  # shared latency/gate-fire shim (same dir)
    except ImportError:  # standalone copy without _timing.py — run plain
        sys.exit(main())
    sys.exit(instrument(__file__, main))
