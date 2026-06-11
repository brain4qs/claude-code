#!/usr/bin/env python3
# bootstrap-hooks: v3
"""
Stop hook: advisory warning if the session produced repo edits without
updating WORKLOG.md, a separate advisory if recent WORKLOG entries
use ambiguous (non-strict) phase markers, and an advisory if a banned
``*_RU.md`` bilingual mirror sits next to WORKLOG.md (parent Agents.md
§11: docs language is English; RU mirrors are banned going forward).

Templated; distributed by the `bootstrap-hooks` skill. Auto-detects
project root by walking up from this file. Never blocks Stop; advisory
to stderr only.

Project-specific overrides go in `<project>/.claude/hooks/_local.py`:

    WORKLOG = "docs/WORKLOG.md"                  # alternate worklog path
    WORKLOG_HOOK_DISABLE_ENV = "MY_WORKLOG_OFF"  # alternate disable env var

Default env-var: `WORKLOG_HOOK_DISABLE=1` silences the advisory.

Reference rules (parent Agents.md §8): WORKLOG.md mandatory after each
non-trivial phase (PLAN / DO / CHECK / ACT). §6.1: phase markers are
strict-anchored case-sensitive `^(PLAN|DO|CHECK|ACT)(\\s|$)`; lowercase
or mid-sentence «plan» / «do» / «check» / «act» does NOT count as a
phase marker. This hook warns when WORKLOG entries violate the anchor.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path


WORKLOG = "WORKLOG.md"
WORKLOG_HOOK_DISABLE_ENV = "WORKLOG_HOOK_DISABLE"

# Strict phase-marker regex per parent Agents.md §6.1 (case-sensitive,
# anchored to start, must be followed by whitespace or end-of-string).
_PHASE_STRICT_RE = re.compile(r"^(PLAN|DO|CHECK|ACT)(\s|$)")

# Loose lowercase / mixed-case detector for ambiguity warnings.
_PHASE_LOOSE_RE = re.compile(r"^(plan|do|check|act)\b", re.IGNORECASE)


def _extract_phase_marker(text: str) -> tuple[str | None, str | None]:
    """Return (strict_match, loose_match) for a single header/line.

    strict_match is the uppercase PLAN/DO/CHECK/ACT iff anchored per §6.1;
    loose_match is the lowercase phase word iff present but not strict.

    >>> _extract_phase_marker("PLAN do the thing")
    ('PLAN', None)
    >>> _extract_phase_marker("CHECK")
    ('CHECK', None)
    >>> _extract_phase_marker("plan the feature")
    (None, 'plan')
    >>> _extract_phase_marker("Plan: foo")
    (None, 'plan')
    >>> _extract_phase_marker("just some text")
    (None, None)
    >>> _extract_phase_marker("PLANNING the work")
    (None, None)
    """
    text = text.strip()
    m_strict = _PHASE_STRICT_RE.match(text)
    if m_strict:
        return (m_strict.group(1), None)
    m_loose = _PHASE_LOOSE_RE.match(text)
    if m_loose:
        word = m_loose.group(1).lower()
        if word in {"plan", "do", "check", "act"}:
            after = text[m_loose.end():]
            if not after or not after[:1].isalpha():
                return (None, word)
    return (None, None)


def _find_ambiguous_worklog_headers(worklog_path: Path, scan_n: int = 10) -> list[str]:
    """Return up to ``scan_n`` recent H2/H3 lines from WORKLOG whose
    phase marker is ambiguous (loose match without strict anchor).

    Looks at lines beginning with `## ` or `### `; strips the leading
    ``YYYY-MM-DD —`` date stamp if present so the phase word is at the
    start. Returns the original header text for the operator.
    """
    if not worklog_path.is_file():
        return []
    try:
        lines = worklog_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    ambiguous: list[str] = []
    headers_scanned = 0
    for line in lines:
        if not (line.startswith("## ") or line.startswith("### ")):
            continue
        headers_scanned += 1
        body = line.lstrip("#").strip()
        # strip leading YYYY-MM-DD — date stamp if present
        body_no_date = re.sub(r"^\d{4}-\d{2}-\d{2}\s*[—\-:]\s*", "", body)
        _, loose = _extract_phase_marker(body_no_date)
        if loose is not None:
            ambiguous.append(line)
        if headers_scanned >= scan_n:
            break
    return ambiguous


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
        WORKLOG = getattr(_local_overrides, "WORKLOG", WORKLOG)
        WORKLOG_HOOK_DISABLE_ENV = getattr(
            _local_overrides, "WORKLOG_HOOK_DISABLE_ENV", WORKLOG_HOOK_DISABLE_ENV
        )
    except ImportError:
        pass
    finally:
        sys.path.pop(0)


def main() -> int:
    if os.environ.get(WORKLOG_HOOK_DISABLE_ENV) == "1":
        return 0

    try:
        result = subprocess.run(
            ["git", "-C", str(PROJECT_ROOT), "status", "--short"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return 0

    if result.returncode != 0:
        return 0

    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        return 0

    edited: list[str] = []
    worklog_touched = False
    for line in lines:
        path = line[3:].strip()
        edited.append(path)
        if path == WORKLOG or path.startswith(f"{WORKLOG} "):
            worklog_touched = True

    if not worklog_touched:
        sample = ", ".join(edited[:6])
        if len(edited) > 6:
            sample += f", ... (+{len(edited) - 6} more)"

        print(
            f"[worklog_reminder] ADVISORY: session produced repo edits but "
            f"{WORKLOG} was not updated.\n"
            f"  edited : {sample}\n"
            f"  rule   : parent Agents.md section 8 (WORKLOG mandatory after each phase)\n"
            f"  action : prepend a short PLAN/DO/CHECK/ACT entry to {WORKLOG} before closing out.\n"
            f"  bypass : set {WORKLOG_HOOK_DISABLE_ENV}=1 only when WORKLOG update is intentionally deferred.",
            file=sys.stderr,
        )

    # Phase-marker discipline (§6.1 strict anchor). Independent of WORKLOG
    # update — runs even if operator updated WORKLOG, since the recent
    # entry may have been written with an ambiguous header.
    # RU-mirror discipline (parent Agents.md §11): warn if any *_RU.md file
    # sits in the same directory as WORKLOG.md. Advisory only, never blocks.
    worklog_dir = (PROJECT_ROOT / WORKLOG).parent
    try:
        ru_mirrors = sorted(p.name for p in worklog_dir.glob("*_RU.md"))
    except OSError:
        ru_mirrors = []
    if ru_mirrors:
        print(
            f"[worklog_reminder] ADVISORY: bilingual RU mirror(s) found next to "
            f"{WORKLOG}: {', '.join(ru_mirrors)}\n"
            f"  rule   : parent Agents.md section 11 (docs language = English; "
            f"*_RU.md mirrors banned going forward)\n"
            f"  action : archive via templates/methodology/scripts/archive_bilingual.py "
            f"--apply and add *_RU.md to .gitignore.",
            file=sys.stderr,
        )

    ambiguous = _find_ambiguous_worklog_headers(PROJECT_ROOT / WORKLOG, scan_n=10)
    if ambiguous:
        print(
            f"[worklog_reminder] ADVISORY: phase-marker ambiguity detected in "
            f"recent {WORKLOG} headers.\n"
            f"  ambiguous : {ambiguous[0]!r}"
            + (f"  (+{len(ambiguous) - 1} more)" if len(ambiguous) > 1 else "")
            + f"\n  rule    : parent Agents.md section 6.1 (phase markers strict-anchored)\n"
            f"  action  : use case-sensitive PLAN/DO/CHECK/ACT as the first token, "
            f"or omit phase from the header entirely.\n"
            f"  bypass  : set {WORKLOG_HOOK_DISABLE_ENV}=1 if the lowercase usage is intentional prose.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    try:
        from _timing import instrument  # shared latency/gate-fire shim (same dir)
    except ImportError:  # standalone copy without _timing.py — run plain
        sys.exit(main())
    sys.exit(instrument(__file__, main))
