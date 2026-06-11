#!/usr/bin/env python3
# bootstrap-hooks: v2
"""
SessionStart / user_prompt_submit hook — one-shot model-tier policy hint.

Emits a 3-line tier reference to stdout at the start of the first session
per calendar day, then silences itself (state flag under /tmp).  Designed
for both Claude Code (``SessionStart`` event) and Codex CLI
(``user_prompt_submit`` event).

State file path:
    /tmp/model_routing_hint_<uid>_<YYYYMMDD>_<session-key>.flag

Session key is resolved from (in order):
  1. payload field ``session_id``
  2. ``os.getppid()`` (process-lineage proxy)

Disable: SESSION_MODEL_HINT_DISABLE=1

Any exception → exit 0 (fail-open). Output goes to stdout so Claude Code
surfaces it as a context message (not an error banner).

Ref: methodology/model_routing/MODEL_ROUTING_POLICY.md
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_DISABLE_ENV = "SESSION_MODEL_HINT_DISABLE"

_HINT_LINES = (
    "Model-tier policy active — see methodology/model_routing/MODEL_ROUTING_POLICY.md",
    "  T2 (haiku/low)   = mechanical: grep, tests-run, lint, doc-sync, transcript-mining",
    "  T1 (sonnet/mid)  = dev/tests/review: coding, test-writing, code-review, rca-drafting",
    "  T0 (opus/xhigh)  = PLAN-ARCH / security-verdict / merge-deploy (protected floor)",
)


def _state_flag_path(session_key: str) -> Path:
    """Return the /tmp flag path for this session + day."""
    import time

    uid = os.getuid()
    day = time.strftime("%Y%m%d")
    # Sanitize session_key to be filesystem-safe.
    safe_key = str(session_key).replace("/", "_").replace(" ", "_")[:40]
    return Path(f"/tmp/model_routing_hint_{uid}_{day}_{safe_key}.flag")


def main() -> int:
    if os.environ.get(_DISABLE_ENV) == "1":
        return 0

    try:
        raw = sys.stdin.read()
        event = json.loads(raw) if raw.strip() else {}
    except Exception:
        return 0

    if not isinstance(event, dict):
        return 0

    try:
        session_key = str(event.get("session_id") or os.getppid())
        flag_path = _state_flag_path(session_key)

        if flag_path.exists():
            return 0  # already emitted for this session+day

        # Emit the hint.
        for line in _HINT_LINES:
            print(line)

        # Write the flag (best-effort; failure is non-fatal).
        try:
            flag_path.touch()
        except OSError:
            pass

        return 0

    except Exception:
        return 0


if __name__ == "__main__":
    try:
        from _timing import instrument  # shared latency/gate-fire shim (same dir)
    except ImportError:  # standalone copy without _timing.py — run plain
        sys.exit(main())
    sys.exit(instrument(__file__, main))
