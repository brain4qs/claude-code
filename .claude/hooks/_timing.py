#!/usr/bin/env python3
"""_timing.py — shared hook instrumentation: latency line + gate-fire ledger.

Audit origin: B4QS deep audit 2026-06-10, finding HARNESS-2 («eval surface
measures skill BER, but no production gate-fire metrics exist») + critic gap
#5 («synchronous hook latency, no timeout guard»). This module is the
observability half; the timeout half lives in the settings blocks
(`settings_hooks_block.json` / `codex_hooks_block.json`, `"timeout": 30`).

Every hook in this pack routes its ``__main__`` through :func:`instrument`:

    if __name__ == "__main__":
        try:
            from _timing import instrument  # same-dir shared shim
        except ImportError:                  # standalone copy — degrade silently
            sys.exit(main())
        sys.exit(instrument(__file__, main))

What instrument() does (fail-open at every step — instrumentation must never
change a hook's verdict or block a session):

1. **Latency line** — always prints ``HOOK_LATENCY <hook-name> <ms>`` to the
   real stderr after main() returns. Measures the hook *body* (interpreter
   startup is not included — the bench script measures wall-clock around the
   subprocess for the operator-felt number).
2. **Gate-fire ledger** — when the run is a *fire* (verdict != pass), appends
   one JSON line to ``~/.openclaw/state/harness_gate_fires.jsonl``:

       {"ts": ..., "event": ..., "hook": ..., "verdict": "block"|"warn",
        "ms": ..., "runtime": "claude"|"codex"|"unknown", "session_id": ...}

   Verdict classification is uniform across the pack, no per-hook wiring:
   ``exit 2`` → ``block``; ``exit 0`` with non-empty stderr → ``warn``
   (every pack hook signals advisories via stderr and never prints to stderr
   on the clean path); silent ``exit 0`` → ``pass`` (not recorded, so the
   ledger stays breach/warn-only and small).

Consumers: `_dashboard_hub/scripts/harness_eval_build.py` aggregates the
ledger into «гейт → срабатываний за 7 дней» on http://localhost:8770/harness.

Env overrides:
- ``HOOK_TIMING_DISABLE=1`` — bypass instrumentation entirely (plain main()).
- ``HARNESS_GATE_FIRES_PATH=<path>`` — redirect the ledger (tests/bench).
- Under pytest (``PYTEST_CURRENT_TEST`` set) the ledger write is skipped
  unless ``HARNESS_GATE_FIRES_PATH`` is set explicitly — suite runs must not
  pollute the production ledger.

Distributed by `bootstrap-hooks` skill alongside the hook files; the module
itself is NOT registered as a hook in settings.
"""
from __future__ import annotations

import io
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

DISABLE_ENV = "HOOK_TIMING_DISABLE"
GATE_FIRES_ENV = "HARNESS_GATE_FIRES_PATH"
DEFAULT_GATE_FIRES_PATH = Path.home() / ".openclaw" / "state" / "harness_gate_fires.jsonl"


class _Tee(io.TextIOBase):
    """Mirror writes to several streams; per-stream errors are swallowed so a
    broken capture buffer can never eat a hook's real advisory output."""

    def __init__(self, *streams) -> None:
        self._streams = streams

    def write(self, s: str) -> int:  # noqa: D102 — io API
        for stream in self._streams:
            try:
                stream.write(s)
            except Exception:
                pass
        return len(s)

    def flush(self) -> None:  # noqa: D102 — io API
        for stream in self._streams:
            try:
                stream.flush()
            except Exception:
                pass


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _runtime() -> str:
    if os.environ.get("CLAUDE_PROJECT_DIR"):
        return "claude"
    if any(k.startswith("CODEX_") for k in os.environ):
        return "codex"
    return "unknown"


def _normalize_exit(code) -> int:
    if code is None:
        return 0
    if isinstance(code, bool):
        return int(code)
    if isinstance(code, int):
        return code
    return 1


def append_gate_fire(record: dict) -> None:
    """Append one record to the gate-fire ledger. Single O_APPEND write —
    atomic for line-sized payloads, no lock file needed."""
    if "PYTEST_CURRENT_TEST" in os.environ and GATE_FIRES_ENV not in os.environ:
        return
    path = Path(os.environ.get(GATE_FIRES_ENV) or DEFAULT_GATE_FIRES_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


def instrument(hook: str, main) -> int:
    """Run a hook ``main()`` with latency + gate-fire instrumentation.

    ``hook`` is the hook's ``__file__`` (or a bare name); the stem is used as
    the ledger/latency name. Returns main()'s exit code unchanged.
    """
    if os.environ.get(DISABLE_ENV) == "1":
        return _normalize_exit(main())

    name = Path(str(hook)).stem or "unknown_hook"
    t0 = time.perf_counter()

    # Read stdin once and re-inject, so main() can json.load(sys.stdin) as usual.
    try:
        raw_stdin = sys.stdin.read()
    except Exception:
        raw_stdin = ""
    sys.stdin = io.StringIO(raw_stdin)

    real_stderr = sys.stderr
    captured = io.StringIO()
    sys.stderr = _Tee(real_stderr, captured)
    code = 0
    try:
        code = _normalize_exit(main())
    except SystemExit as exc:
        code = _normalize_exit(exc.code)
    except Exception:
        import traceback

        traceback.print_exc(file=sys.stderr)
        code = 1
    finally:
        sys.stderr = real_stderr

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    try:
        print(f"HOOK_LATENCY {name} {elapsed_ms:.1f}", file=real_stderr)
    except Exception:
        pass

    verdict = "block" if code == 2 else ("warn" if captured.getvalue().strip() else "pass")
    if verdict != "pass":
        event = session_id = None
        try:
            payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
            if isinstance(payload, dict):
                event = payload.get("hook_event_name") or payload.get("hookEventName")
                session_id = payload.get("session_id")
        except Exception:
            pass
        try:
            append_gate_fire(
                {
                    "ts": _utc_now_iso(),
                    "event": event or "unknown",
                    "hook": name,
                    "verdict": verdict,
                    "ms": round(elapsed_ms, 1),
                    "runtime": _runtime(),
                    "session_id": session_id,
                }
            )
        except Exception as exc:
            try:
                print(f"[_timing] gate-fire append failed: {exc}", file=real_stderr)
            except Exception:
                pass
    return code
