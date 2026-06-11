#!/usr/bin/env python3
# bootstrap-hooks: v2
"""PreToolUse AskUserQuestion hook — enforce Rule 34 jargon-ban.

Reads the proposed ``AskUserQuestion`` payload, scans all question text
plus option labels/descriptions for banned jargon. If a banned term is
found, exits 2 with the violation list so the agent re-drafts in the
operator's plain language.

Implements parent Agents.md §0.4.3 condition **#4 (operator's language)**.
Conditions #1 (business goal not method), #2 (visibly distinct outcomes),
#3 (insufficient ground truth), and #5 (bypass = act) stay prompt-level —
they require semantic judgement or harness-permission inspection that
this hook cannot make from the PreToolUse payload alone.

Templated for cross-project use; distributed by the ``bootstrap-hooks``
skill at ``templates/skills/pdca/bootstrap-hooks/``. Auto-detects
project root by walking up until ``Agents.md`` or ``.git`` is found.

Project-specific extension goes via ``<project>/.claude/hooks/_local.py``:

    EXTRA_BANNED_JARGON = ("project-specific-term", "another-term")

These are appended to the default list; nothing is removed by a local
override (operator can always raise the bar, never lower it).
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path


# Per Rule 34 §0.4.3 — these terms require plain-language gloss or
# substitution in operator-facing prompts. Word-boundary anchored,
# case-insensitive scan.
BANNED_JARGON: tuple[str, ...] = (
    "provenance",
    "frontmatter",
    "evidence-anchored",
    "evidence anchoring",
    "schema strictness",
    "ground truth",
    "fail-loud",
    "fail loud",
    "TODO_PRE_RUN",
    "mandatory section",
    "claim ledger",
    "falsifier",
)


def detect_project_root() -> Path:
    start = Path(__file__).resolve().parent
    while start != start.parent:
        if (start / "Agents.md").exists() or (start / ".git").exists():
            return start
        start = start.parent
    return Path.cwd()


PROJECT_ROOT = detect_project_root()


_local_path = Path(__file__).resolve().parent / "_local.py"
if _local_path.exists():
    sys.path.insert(0, str(_local_path.parent))
    try:
        import _local as _local_overrides  # type: ignore
        extra = getattr(_local_overrides, "EXTRA_BANNED_JARGON", ())
        if extra:
            BANNED_JARGON = (*BANNED_JARGON, *extra)
    except ImportError:
        pass
    finally:
        sys.path.pop(0)


def _extract_text(payload: dict) -> str:
    tool_input = payload.get("tool_input") or {}
    questions = tool_input.get("questions") or []
    blobs: list[str] = []
    for q in questions:
        if not isinstance(q, dict):
            continue
        for k in ("question", "header"):
            v = q.get(k)
            if isinstance(v, str):
                blobs.append(v)
        for opt in (q.get("options") or []):
            if not isinstance(opt, dict):
                continue
            for k in ("label", "description"):
                v = opt.get(k)
                if isinstance(v, str):
                    blobs.append(v)
    return "\n".join(blobs)


def find_jargon(text: str) -> list[str]:
    hits: list[str] = []
    lower = text.lower()
    for term in BANNED_JARGON:
        if re.search(r"\b" + re.escape(term.lower()) + r"\b", lower):
            hits.append(term)
    return hits


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception as exc:
        print(f"[operator_question_filter] could not parse payload: {exc}", file=sys.stderr)
        return 0

    tool_name = payload.get("tool_name") or payload.get("toolName") or ""
    if tool_name != "AskUserQuestion":
        return 0

    text = _extract_text(payload)
    if not text.strip():
        return 0

    hits = find_jargon(text)
    if not hits:
        return 0

    print(
        f"[operator_question_filter] BLOCK: AskUserQuestion contains banned jargon "
        f"(Rule 34 §0.4.3 condition #4 — operator's language):\n"
        f"  jargon : {', '.join(hits)}\n"
        f"  rule   : parent Agents.md §0.4.3 (operator-question filter)\n"
        f"  fix    : rewrite each term in operator's plain language or add an inline gloss; "
        f"or self-decide and skip the question per condition #5 (bypass = act).",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    try:
        from _timing import instrument  # shared latency/gate-fire shim (same dir)
    except ImportError:  # standalone copy without _timing.py — run plain
        sys.exit(main())
    sys.exit(instrument(__file__, main))
