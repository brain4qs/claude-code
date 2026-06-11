#!/usr/bin/env python3
# bootstrap-hooks: v2
"""Stop hook — phase-transition state machine for WORKLOG.md entries.

Scans the last N (default 10) H2 headers of ``WORKLOG.md``, extracts
their PDCA phase markers (strict-anchored per parent Agents.md §6.1),
then walks the resulting chronological sequence and warns on illegal
transitions per the state machine below.

Allowed transitions (per parent Agents.md §6.1 + cross-project PDCA
contract §3.5 Pattern B):

    PLAN  → PLAN | DO
    DO    → DO | CHECK | PLAN (restart this task)
    CHECK → CHECK | ACT | DO (revision)
    ACT   → (closed) | PLAN (next task)

Illegal transitions (warned, advisory only — never blocks Stop):

    DO    → ACT    (skip CHECK)
    PLAN  → ACT    (skip DO + CHECK)
    PLAN  → CHECK  (skip DO)
    CHECK → PLAN   (next task without ACT)

Skips trivially-tasked sequences (§7.1 allows skipping CHECK for trivial
tasks) — the hook's job is to surface the pattern so operator can
acknowledge it intentionally in WORKLOG.

Project-specific overrides go in ``<project>/.claude/hooks/_local.py``::

    WORKLOG = "docs/WORKLOG.md"   # alternate worklog path
    PHASE_STATE_HOOK_DISABLE_ENV = "MY_PSM_OFF"   # bypass env-var name

Default bypass: ``PHASE_STATE_HOOK_DISABLE=1`` silences the warning.

Distributed by the ``bootstrap-hooks`` skill at
``templates/skills/pdca/bootstrap-hooks/``. Auto-detects project root
by walking up from this file until ``Agents.md`` or ``.git`` is found.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path


WORKLOG = "WORKLOG.md"
PHASE_STATE_HOOK_DISABLE_ENV = "PHASE_STATE_HOOK_DISABLE"


# Extraction regex: uppercase phase word at start of (post-date-stamp) body,
# followed by word boundary. Accepts WORKLOG-style separators (`DO:`,
# `DO+`, `PLAN ARCH`, etc.). Stricter than d5a worklog_reminder's
# ambiguity-warning regex; d5a is for «is operator using lowercase by
# mistake?»; this one is for «what phase did the entry actually run?».
_PHASE_STRICT_RE = re.compile(r"^(PLAN|DO|CHECK|ACT)\b")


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
        PHASE_STATE_HOOK_DISABLE_ENV = getattr(
            _local_overrides,
            "PHASE_STATE_HOOK_DISABLE_ENV",
            PHASE_STATE_HOOK_DISABLE_ENV,
        )
    except ImportError:
        pass
    finally:
        sys.path.pop(0)


def _extract_strict_phase(line: str) -> str | None:
    """Return PLAN/DO/CHECK/ACT iff the line's body starts with the
    strict-anchored marker (post-date-stamp stripping). Else None."""
    body = line.lstrip("#").strip()
    body_no_date = re.sub(r"^\d{4}-\d{2}-\d{2}\s*[—\-:]\s*", "", body)
    m = _PHASE_STRICT_RE.match(body_no_date)
    return m.group(1) if m else None


def extract_recent_phases(worklog_path: Path, scan_n: int = 10) -> list[str]:
    """Return the last ``scan_n`` H2/H3 phase markers in newest-first order."""
    if not worklog_path.is_file():
        return []
    try:
        lines = worklog_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    phases: list[str] = []
    for line in lines:
        if not (line.startswith("## ") or line.startswith("### ")):
            continue
        marker = _extract_strict_phase(line)
        if marker:
            phases.append(marker)
        if len(phases) >= scan_n:
            break
    return phases


ILLEGAL_TRANSITIONS: dict[tuple[str, str], str] = {
    ("DO", "ACT"): "skip CHECK between DO and ACT",
    ("PLAN", "ACT"): "skip DO and CHECK between PLAN and ACT",
    ("PLAN", "CHECK"): "skip DO between PLAN and CHECK",
    ("CHECK", "PLAN"): "next task started without closing previous via ACT",
}


def detect_violations(phases_newest_first: list[str]) -> list[str]:
    """Walk chronological sequence; return list of human-readable violations."""
    if len(phases_newest_first) < 2:
        return []
    seq = list(reversed(phases_newest_first))  # oldest → newest
    out: list[str] = []
    for i in range(1, len(seq)):
        key = (seq[i - 1], seq[i])
        if key in ILLEGAL_TRANSITIONS:
            out.append(
                f"{seq[i - 1]} → {seq[i]}: {ILLEGAL_TRANSITIONS[key]}"
            )
    return out


def main() -> int:
    if os.environ.get(PHASE_STATE_HOOK_DISABLE_ENV) == "1":
        return 0

    worklog_path = PROJECT_ROOT / WORKLOG
    phases = extract_recent_phases(worklog_path, scan_n=10)
    violations = detect_violations(phases)
    if not violations:
        return 0

    sample = ", ".join(violations[:3])
    if len(violations) > 3:
        sample += f", ... (+{len(violations) - 3} more)"

    print(
        f"[phase_state_machine] ADVISORY: illegal PDCA transitions detected in "
        f"recent {WORKLOG} headers.\n"
        f"  violations : {sample}\n"
        f"  recent_seq : {' → '.join(reversed(phases[:5]))}\n"
        f"  rule       : parent Agents.md §6.1 phase ordering + §3.5 Pattern B "
        f"(PLAN → DO → CHECK → ACT end-to-end contract)\n"
        f"  action     : either acknowledge the skip explicitly in WORKLOG with "
        f"`skip-CHECK rationale: ...` or insert a CHECK/DO entry to repair sequence.\n"
        f"  bypass     : set {PHASE_STATE_HOOK_DISABLE_ENV}=1 if intentional "
        f"(e.g. trivial task per §7.1).",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    try:
        from _timing import instrument  # shared latency/gate-fire shim (same dir)
    except ImportError:  # standalone copy without _timing.py — run plain
        sys.exit(main())
    sys.exit(instrument(__file__, main))
