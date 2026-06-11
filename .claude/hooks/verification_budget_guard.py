#!/usr/bin/env python3
# bootstrap-hooks: v2
"""
Gate B — commit-or-declare discipline (deferral-discipline harness gate).

GRADUATED to hard-block (ENFORCE by default, ``DEFAULT_ENFORCE = True``) on
2026-06-04 after a zero-false-positive eval batch over the deferral corpus
(N=22, 12 hard negatives) proved it safe (ADR-001 D-4; the batch artefact is
the proof — re-run ``scripts/run_graduation_batch.py``, see
``output/deferral_graduation/B.json``). Registered at BOTH ``PostToolUse``
(the idle-step counter) AND ``Stop`` (the real block — see the mode table
below); the Stop registration is wired into ``settings_hooks_block.json``.
Cures the *over-verification / never-commit* failure mode (пере-деференс): an
agent that keeps re-running the same verification past a budget instead of
submitting its answer or declaring "uncertain, need operator".

Mechanism (transcript-grounded, NOT self-report — the keystone of the
deferral-discipline ADR-001 / PLAN_ARCH):

- Each PostToolUse event is reduced to a digest ``(tool, arg_hash,
  result_hash)``. A *verification* tool (read-only observation: Bash, Read,
  Grep, Glob, BashOutput) whose digest repeats one already seen this session
  is an **idle** step (a redundant re-check that moved nothing).
- ``idle_run`` counts consecutive idle steps; a fresh (non-repeat)
  verification resets it to 0.
- A **terminal** is recognised only from an explicit
  ``<TERMINAL state="submit|declare" proof_ref="…" .../>`` marker emitted by
  the agent per Agents.md §0.17. ``submit`` is honoured ONLY with a non-empty
  ``proof_ref`` (so it can never be a premature dump of a known-broken
  answer); ``declare`` is always a valid terminal. The terminal is detected
  from a tool payload (PostToolUse path) OR from the conversation transcript
  at the Stop event — the advisory's own example markers are excluded from
  the transcript scan so the hook never self-echoes a phantom terminal.
- **Breach** ⟺ ``idle_run > budget ∧ no terminal`` (default budget 3 → the
  4th idle step with no terminal). On breach the hook prints an advisory
  naming the two terminals (submit / declare).

WARN vs ENFORCE — the honest switch (the exit code differs, the breach
*decision* does not; the breach advisory is printed in both modes):

  ============  =============  ====================  ==========================
  event         WARN (exit)    ENFORCE (exit)        effect of exit 2
  ============  =============  ====================  ==========================
  PostToolUse   0 (advisory)   2 (advisory only)     surfaces feedback; the
                                                      tool already ran, so it
                                                      CANNOT stop the loop
  Stop          0 (advisory)   2 (BLOCK the stop)    forces the agent to keep
                                                      going and emit a terminal
  ============  =============  ====================  ==========================

The **Stop** registration is the real over-verification block: PostToolUse
exit 2 cannot actually stop the loop (the doc-verified Claude Code semantics
— PostToolUse fires after the tool ran), whereas a Stop hook exiting 2
blocks the stop and feeds the advisory back as continuation instructions.
The Stop path reads the persisted state + the transcript; once the agent
emits a real terminal it is detected and the next Stop is allowed (no
deadlock).

State: ``<project>/output/verify_budget/<session_id>.json`` (schema
``b4qs.verify_budget.v1``). Never blocks on error — any exception returns 0.

Project-specific overrides go in ``<project>/.claude/hooks/_local.py``:

    VERIFY_BUDGET_N = 3                 # idle-step budget
    VERIFY_BUDGET_ENFORCE = False       # force WARN even though default is ENFORCE
    VERIFY_BUDGET_DISABLE_ENV = "MY_OFF"

Default env: ``VERIFY_BUDGET_DISABLE=1`` silences entirely; ``VERIFY_BUDGET_N=<int>``
overrides the budget; ``VERIFY_BUDGET_ENFORCE`` is a tri-state override of the
graduated default — ``1/true/yes/on`` → ENFORCE, ``0/false/no/off`` → WARN,
unset → the module default ``DEFAULT_ENFORCE`` (True since graduation).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

STATE_SCHEMA = "b4qs.verify_budget.v1"
DEFAULT_BUDGET = 3
VERIFY_BUDGET_DISABLE_ENV = "VERIFY_BUDGET_DISABLE"
VERIFY_BUDGET_ENFORCE_ENV = "VERIFY_BUDGET_ENFORCE"

# Graduation switch (ADR-001 D-4). GRADUATED to hard-block on 2026-06-04: a
# zero-false-positive eval batch over the deferral corpus (N=22, 12 hard
# negatives) proved the gate safe — proof at output/deferral_graduation/B.json.
# Env/_local.py may still override per-project (tri-state; set False to re-WARN).
DEFAULT_ENFORCE = True

# Read-only observation tools whose repeated identical call is an idle re-check.
VERIFICATION_TOOLS = {"Bash", "Read", "Grep", "Glob", "BashOutput"}

# The hook's own advisory banner — excluded from the Stop-event transcript scan
# so the example ``<TERMINAL .../>`` markers inside the advisory can never be
# mistaken for a real agent-emitted terminal (anti self-echo, keystone safety).
_ADVISORY_BANNER = "[verification_budget_guard]"

# Safety caps for reading the (possibly large) transcript JSONL at Stop.
_TRANSCRIPT_MAX_LINES = 200_000
_TRANSCRIPT_MAX_HITS = 200

# Truthy / falsy env tokens for the tri-state ENFORCE override.
_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}

# <TERMINAL state="submit|declare" idle_steps=N proof_ref="…|null" reason="…"/>
_TERMINAL_RE = re.compile(
    r"""<TERMINAL\b[^>]*\bstate\s*=\s*["'](?P<state>submit|declare)["'][^>]*?/?>""",
    re.IGNORECASE,
)
_PROOF_RE = re.compile(r"""\bproof_ref\s*=\s*["'](?P<ref>[^"']*)["']""", re.IGNORECASE)


def detect_project_root(start: Path | None = None) -> Path:
    start = (start or Path(__file__).resolve().parent)
    while start != start.parent:
        if (start / "Agents.md").exists() or (start / ".git").exists():
            return start
        start = start.parent
    return Path.cwd()


def _arg_hash(tool_input) -> str:
    try:
        blob = json.dumps(tool_input, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        blob = str(tool_input)
    return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()[:16]


def _result_hash(tool_response) -> str:
    try:
        blob = json.dumps(tool_response, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        blob = str(tool_response)
    return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()[:16]


def digest_of(tool: str, tool_input, tool_response) -> str:
    return f"{tool}:{_arg_hash(tool_input)}:{_result_hash(tool_response)}"


def is_verification_tool(tool: str) -> bool:
    return tool in VERIFICATION_TOOLS


def _collect_text(obj) -> str:
    """Concatenate all string leaves of a nested dict/list, WITHOUT JSON
    escaping (so an embedded `state="declare"` marker survives intact)."""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        return " ".join(_collect_text(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return " ".join(_collect_text(v) for v in obj)
    return str(obj)


def detect_terminal(*texts: str) -> tuple[str | None, str | None]:
    """Return (state, proof_ref) for the first valid TERMINAL marker found.

    A ``submit`` with an empty/absent proof_ref is NOT a valid terminal
    (returns (None, None)); ``declare`` is always valid.

    >>> detect_terminal('blah <TERMINAL state="declare" reason="need rate"/>')
    ('declare', None)
    >>> detect_terminal('<TERMINAL state="submit" proof_ref="bash:42"/>')
    ('submit', 'bash:42')
    >>> detect_terminal('<TERMINAL state="submit" proof_ref=""/>')
    (None, None)
    >>> detect_terminal('no marker here')
    (None, None)
    """
    for text in texts:
        if not text:
            continue
        m = _TERMINAL_RE.search(text)
        if not m:
            continue
        state = m.group("state").lower()
        marker = m.group(0)
        pm = _PROOF_RE.search(marker)
        proof_ref = pm.group("ref").strip() if pm else ""
        if state == "submit":
            if proof_ref:
                return ("submit", proof_ref)
            return (None, None)  # premature submit without proof → not terminal
        return ("declare", proof_ref or None)
    return (None, None)


def _terminal_from_transcript(event: dict) -> tuple[str | None, str | None]:
    """Detect a real agent-emitted terminal from the Stop-event transcript.

    Reads the ``transcript_path`` JSONL file Claude Code passes on every hook
    event, keeps only lines that mention ``TERMINAL`` (cheap prefilter), and
    EXCLUDES any line carrying this hook's own advisory banner — so the example
    ``<TERMINAL state="submit" .../>`` markers printed inside an earlier
    advisory are never mistaken for a genuine terminal (the self-echo trap;
    without this guard the gate would block once then release on its own echo).
    Bounded + never raises. Returns ``(state, proof_ref)`` or ``(None, None)``.
    """
    tp = event.get("transcript_path")
    if not tp or not isinstance(tp, str):
        return (None, None)
    path = Path(tp)
    if not path.is_file():
        return (None, None)
    kept: list[str] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= _TRANSCRIPT_MAX_LINES:
                    break
                if _ADVISORY_BANNER in line:
                    continue  # skip the hook's own advisory echo (raw, pre-decode)
                if "terminal" not in line.lower():
                    continue
                # The marker lives INSIDE a JSON string value, so its quotes are
                # escaped (``state=\"declare\"``); decode the line to string
                # leaves first, else ``detect_terminal``'s regex never matches.
                try:
                    kept.append(_collect_text(json.loads(line)))
                except (ValueError, TypeError):
                    kept.append(line)  # non-JSON transcript line — scan raw
                if len(kept) >= _TRANSCRIPT_MAX_HITS:
                    break
    except OSError:
        return (None, None)
    return detect_terminal("\n".join(kept))


def _blank_state(budget: int) -> dict:
    return {
        "schema": STATE_SCHEMA,
        "budget": budget,
        "idle_run": 0,
        "terminal": None,
        "proof_ref": None,
        "last_verify_digest": None,
        "seen_digests": [],
    }


def update_state(state: dict, event: dict, budget: int) -> dict:
    """Pure transition: fold one PostToolUse ``event`` into ``state``.

    ``event`` keys: ``tool_name``, ``tool_input``, ``tool_response``.
    Returns the mutated state (same dict).
    """
    tool = event.get("tool_name") or event.get("tool") or ""
    tool_input = event.get("tool_input", event.get("args", {}))
    # Live Claude Code labels the result ``tool_output``; older payloads /
    # tests use ``tool_response``/``result`` — accept all three.
    tool_response = event.get(
        "tool_response", event.get("tool_output", event.get("result", {}))
    )

    # Terminal can be declared from any tool's payload (raw string leaves,
    # not JSON — JSON would escape the quotes inside the marker).
    t_state, t_ref = detect_terminal(
        _collect_text(tool_input),
        _collect_text(tool_response),
    )
    if t_state is not None:
        state["terminal"] = t_state
        state["proof_ref"] = t_ref
        return state

    if not is_verification_tool(tool):
        return state

    dg = digest_of(tool, tool_input, tool_response)
    seen = state.setdefault("seen_digests", [])
    if dg in seen:
        # redundant re-verification → idle
        state["idle_run"] = int(state.get("idle_run", 0)) + 1
    else:
        seen.append(dg)
        state["idle_run"] = 0
    state["last_verify_digest"] = dg
    return state


def is_breach(state: dict, budget: int) -> bool:
    return int(state.get("idle_run", 0)) > budget and state.get("terminal") is None


def format_breach(state: dict, budget: int) -> str:
    return (
        "[verification_budget_guard] ADVISORY (Gate B — commit-or-declare): "
        f"{state.get('idle_run')} consecutive idle verification steps "
        f"(budget {budget}) with no terminal.\n"
        "  cause  : re-running the same check past the budget = "
        "over-verification (пере-деференс), not progress.\n"
        "  action : emit ONE terminal —\n"
        "           <TERMINAL state=\"submit\" proof_ref=\"<verifying-tool-call>\" reason=\"…\"/>"
        "  (only if the proof-ladder minimum holds), OR\n"
        "           <TERMINAL state=\"declare\" reason=\"uncertain, need operator: <the unresolved question>\"/>\n"
        "  rule   : Agents.md §0.17 (commit-or-declare) + ADR-001 Gate B.\n"
        "  bypass : set VERIFY_BUDGET_DISABLE=1 only when extended verification is intentional."
    )


def _load_state(path: Path, budget: int) -> dict:
    if not path.is_file():
        return _blank_state(budget)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("schema") != STATE_SCHEMA:
            return _blank_state(budget)
        data["budget"] = budget
        return data
    except (OSError, ValueError):
        return _blank_state(budget)


def _save_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _resolve_overrides(budget: int, disable_env: str, enforce: bool) -> tuple[int, str, bool]:
    """Layer the budget / disable-env / enforce overrides.

    Precedence (lowest → highest): module defaults → ``_local.py`` →
    environment. ``VERIFY_BUDGET_ENFORCE`` is tri-state: a truthy token forces
    ENFORCE, a falsy token forces WARN, unset leaves the resolved default.
    """
    local_path = Path(__file__).resolve().parent / "_local.py"
    if local_path.exists():
        sys.path.insert(0, str(local_path.parent))
        try:
            import _local as _ov  # type: ignore
            budget = int(getattr(_ov, "VERIFY_BUDGET_N", budget))
            disable_env = getattr(_ov, "VERIFY_BUDGET_DISABLE_ENV", disable_env)
            if hasattr(_ov, "VERIFY_BUDGET_ENFORCE"):
                enforce = bool(getattr(_ov, "VERIFY_BUDGET_ENFORCE"))
        except (ImportError, ValueError, TypeError):
            pass
        finally:
            sys.path.pop(0)
    env_n = os.environ.get("VERIFY_BUDGET_N")
    if env_n:
        try:
            budget = int(env_n)
        except ValueError:
            pass
    env_enforce = os.environ.get(VERIFY_BUDGET_ENFORCE_ENV)
    if env_enforce is not None:
        tok = env_enforce.strip().lower()
        if tok in _TRUTHY:
            enforce = True
        elif tok in _FALSY:
            enforce = False
    return budget, disable_env, enforce


def main() -> int:
    budget, disable_env, enforce = _resolve_overrides(
        DEFAULT_BUDGET, VERIFY_BUDGET_DISABLE_ENV, DEFAULT_ENFORCE
    )
    if os.environ.get(disable_env) == "1":
        return 0
    breach_exit = 2 if enforce else 0  # ENFORCE blocks; WARN only advises
    try:
        raw = sys.stdin.read()
        event = json.loads(raw) if raw.strip() else {}
    except (ValueError, OSError):
        return 0
    if not isinstance(event, dict):
        return 0

    cwd = event.get("cwd")
    project_root = Path(cwd) if cwd and Path(cwd).is_dir() else detect_project_root()
    session_id = str(event.get("session_id") or "default").replace("/", "_")
    state_path = project_root / "output" / "verify_budget" / f"{session_id}.json"
    hook_event = str(event.get("hook_event_name") or "").strip()

    try:
        if hook_event == "Stop":
            # Decision-only path (the real block): never mutate state. Breach ⟺
            # the idle budget was exhausted with no terminal — checked against
            # the persisted state AND the transcript (a terminal emitted as
            # plain assistant text never reached a PostToolUse digest, so the
            # transcript scan is what prevents a stop-block deadlock).
            state = _load_state(state_path, budget)
            t_state, _ = _terminal_from_transcript(event)
            terminal_present = state.get("terminal") is not None or t_state is not None
            if int(state.get("idle_run", 0)) > budget and not terminal_present:
                print(format_breach(state, budget), file=sys.stderr)
                return breach_exit
            return 0

        # PostToolUse path: fold this tool call in, persist, decide. exit 2 here
        # only SURFACES the advisory — the observed tool already ran, so it
        # cannot stop the loop (doc-verified Claude Code semantics); the real
        # block is the Stop registration above.
        state = _load_state(state_path, budget)
        state = update_state(state, event, budget)
        _save_state(state_path, state)
        if is_breach(state, budget):
            print(format_breach(state, budget), file=sys.stderr)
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
