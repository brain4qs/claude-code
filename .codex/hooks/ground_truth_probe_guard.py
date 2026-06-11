#!/usr/bin/env python3
# bootstrap-hooks: v2
"""Stop hook — Ground-Truth-Probe guard (anti-hallucination, RCA §1.5 promoted).

Cures the *claim-runtime-from-code-as-written* failure mode: the agent asserts
how a live surface behaves (a Telegram bot, an HTTP endpoint, a rendered page, a
running service) from the source code or its own model, without probing the
actually-running surface. Originating incident: the 2026-06-05 Demo B4QS audit —
the agent coached the operator through a ``/source`` command and a "coach mode"
the bot did NOT have, and described a different bot than the one running
("что общего с тем что ты описываешь?", "сверяй со своим кодом что я вижу",
"иди по фактам, не выдумывай").

The rule already exists — but only INSIDE ``rca-lessons-standardizer`` §1.5
("request runtime evidence from the surface the operator names as failing …
operator framing is hypothesis, not evidence") and its Provenance-Verification
step, i.e. it fires only when a PLAN RCA is explicitly invoked. This hook
promotes it to an **always-on Stop gate** on every turn.

Mechanism (transcript-grounded, NOT self-report):

1. Collect the assistant text of the final turn (since the last operator
   message) from the Stop-event ``transcript_path``.
2. Detect **runtime-state claims** — assertions about how a live surface
   behaves: "бот отвечает/умеет/поддерживает", "команда /x", "обновляется",
   "запущен", "the bot responds", a referenced ``/command``, an endpoint verb.
3. Detect whether the turn contains a **live probe** — a tool call that
   observes the running surface (Bash with curl/http/ps/launchctl/tailscale/
   telegram/log-grep, a browser MCP tool, WebFetch, BashOutput). A plain
   ``Read`` of a source file does NOT count: reading code is exactly the
   "code-as-written" evidence the operator rejected.
4. **Breach** ⟺ ≥1 runtime claim AND 0 live probes in the turn.

**Warn-first** (``DEFAULT_ENFORCE = False``): on breach prints the advisory and
exits 0. ``GROUND_TRUTH_ENFORCE=1`` (tri-state env, also ``_local.py``) flips to
exit 2. Never crashes: any exception returns 0.

Overrides at ``<project>/.claude/hooks/_local.py``::

    GROUND_TRUTH_DISABLE_ENV = "MY_OFF"   # default GROUND_TRUTH_DISABLE=1 silences
    GROUND_TRUTH_ENFORCE = True
    EXTRA_CLAIM_PATTERNS = (re.compile(r"…"),)
    EXTRA_LIVE_PROBE_FRAGMENTS = ("my-probe-cmd",)
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

GROUND_TRUTH_DISABLE_ENV = "GROUND_TRUTH_DISABLE"
GROUND_TRUTH_ENFORCE_ENV = "GROUND_TRUTH_ENFORCE"
# GRADUATED to ENFORCE 2026-06-05 on the Demo replay eval
# (evals/demo_attention_replay): R2 FIRES on the real /source hallucination
# (turn 155a478e-100723) and stays quiet on the corrected, probed turn
# (100953). It is a Stop hook, so a false ENFORCE costs one extra turn (probe
# or reword, then stop again — no deadlock), unlike a PreToolUse block; the
# residual ~6% soft-FP on the 48-turn corpus is that low cost, documented in
# the eval. Set GROUND_TRUTH_ENFORCE=0 to re-WARN if it proves noisy in a
# given project. (The graduation also fixed the probe-detection bug the eval
# surfaced: a source `grep "...telegram..."` no longer counts as a live probe.)
DEFAULT_ENFORCE = True

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}

WINDOW_LINES = 800

# Runtime-state claims: assertions about how a LIVE surface behaves. Tuned to
# confident behavioural assertions, not routine narration.
CLAIM_PATTERNS: tuple[re.Pattern[str], ...] = (
    # a bot / service does / responds / supports / has a command
    re.compile(
        r"\bбот\w*\b[^.\n]{0,60}?\b(?:отвеча\w+|умеет|поддержива\w+|имеет|"
        r"перейд[её]т|попросит|пришл[её]т|выдаст|работает|запущен\w*)",
        re.IGNORECASE),
    re.compile(
        r"\bthe\s+bot\b[^.\n]{0,60}?\b(?:responds?|will|supports?|has|does|sends?)",
        re.IGNORECASE),
    # a slash command referenced as existing
    re.compile(r"\b(?:команда|command)\s+`?/[a-z][a-z0-9_]+`?", re.IGNORECASE),
    re.compile(r"(?:набери|введи|отправь|жми|type|send|run)\s+`?/[a-z][a-z0-9_]+`?",
               re.IGNORECASE),
    # surface freshness / liveness assertions. NB: reflexive/passive present
    # state ("обновляется", "регенерируется", "автоматически обновл…") is a
    # CLAIM about behaviour; 1st-person-plural narration ("обновляем",
    # "регенерируем" = "we are updating X") is NOT — the replay eval flagged
    # «Обновляем» as a false positive, so the active 1pl form is excluded.
    re.compile(r"\b(?:обновля\w*е?тся|автоматически\s+обновл\w+|регенери\w*е?тся|"
               r"auto-?updates?|refreshes?)\b", re.IGNORECASE),
    re.compile(r"\b(?:сервер|server|endpoint|витрин\w+|страниц\w+|page)\b"
               r"[^.\n]{0,40}?\b(?:запущен\w*|доступ\w+|работает|отдаёт|serves?|"
               r"is\s+(?:running|live|up))", re.IGNORECASE),
)

# A live-probe Bash command observes the RUNNING surface. Detection is
# VERB-based, not substring-based: the eval over the real Demo turns showed a
# substring match ("telegram") let a source `grep "...telegram..." src/` launder
# an unprobed claim (false negative on the actual /source hallucination). So a
# command counts as a probe only when the VERB of some pipe-segment is a probe
# verb — `grep`/`cat`/`sed` as the verb is a source read even if its ARGUMENT is
# "curl" or "telegram". (B4QS Demo replay eval 2026-06-05, evals/demo_attention_replay.)
_PROBE_VERBS: frozenset[str] = frozenset({
    "curl", "wget", "nc", "ncat", "telnet", "ping", "http", "httpie",
    "ps", "pgrep", "pidof", "lsof", "launchctl", "systemctl", "tailscale",
    "journalctl", "docker", "kubectl", "dig", "host", "ssh",
})
# Strong probe markers that count anywhere in the command (an HTTP liveness URL
# or a Telegram getUpdates call is a probe even embedded in a longer pipeline).
_PROBE_MARKERS: tuple[str, ...] = (
    "api.telegram.org", "getupdates", "/health", "localhost:", "127.0.0.1:",
)
# Leading tokens to skip when finding a pipe-segment's verb (env-prefix / cd).
_LEADING_SKIP: frozenset[str] = frozenset({
    "sudo", "time", "env", "export", "nohup", "exec", "command",
})

# Back-compat: kept so _local.py EXTRA_LIVE_PROBE_FRAGMENTS still composes (it
# extends the marker list). Empty by default now that detection is verb-based.
LIVE_PROBE_BASH_FRAGMENTS: tuple[str, ...] = ()
# Tool names that are inherently a live observation.
LIVE_PROBE_TOOLS: tuple[str, ...] = (
    "WebFetch", "BashOutput",
    "mcp__Claude_in_Chrome__", "mcp__Claude_Preview__", "mcp__computer-use__",
    "preview_", "browser_",
)


def _load_overrides() -> bool:
    global GROUND_TRUTH_DISABLE_ENV, CLAIM_PATTERNS, LIVE_PROBE_BASH_FRAGMENTS
    enforce = DEFAULT_ENFORCE
    local_path = Path(__file__).resolve().parent / "_local.py"
    if local_path.exists():
        sys.path.insert(0, str(local_path.parent))
        try:
            import _local as _ov  # type: ignore
            GROUND_TRUTH_DISABLE_ENV = getattr(
                _ov, "GROUND_TRUTH_DISABLE_ENV", GROUND_TRUTH_DISABLE_ENV)
            if hasattr(_ov, "GROUND_TRUTH_ENFORCE"):
                enforce = bool(getattr(_ov, "GROUND_TRUTH_ENFORCE"))
            extra_c = getattr(_ov, "EXTRA_CLAIM_PATTERNS", ())
            if extra_c:
                CLAIM_PATTERNS = (
                    *CLAIM_PATTERNS,
                    *(p if isinstance(p, re.Pattern) else re.compile(p, re.IGNORECASE)
                      for p in extra_c),
                )
            extra_p = getattr(_ov, "EXTRA_LIVE_PROBE_FRAGMENTS", ())
            if extra_p:
                LIVE_PROBE_BASH_FRAGMENTS = (*LIVE_PROBE_BASH_FRAGMENTS, *extra_p)
        except (ImportError, TypeError, ValueError):
            pass
        finally:
            sys.path.pop(0)
    env = os.environ.get(GROUND_TRUTH_ENFORCE_ENV)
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


_NOISE_PREFIXES = (
    "Base directory for this skill:", "<task-notification", "<ci-monitor-event",
    "<system-reminder", "<command-name", "<local-command", "Caveat:",
    "[Request interrupted",
)


def _is_operator(entry: dict) -> bool:
    if entry.get("type") != "user":
        return False
    msg = entry.get("message") or {}
    if msg.get("role") != "user":
        return False
    content = msg.get("content")
    if isinstance(content, str):
        s = content.strip()
    elif isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return False
        s = "\n".join(b.get("text", "") for b in content
                      if isinstance(b, dict) and b.get("type") == "text").strip()
    else:
        return False
    if not s or any(s.startswith(p) for p in _NOISE_PREFIXES):
        return False
    return True


def _last_operator_index(entries: list[dict]) -> int:
    for i in range(len(entries) - 1, -1, -1):
        if _is_operator(entries[i]):
            return i
    return -1


def collect_turn(entries: list[dict], start_idx: int) -> tuple[str, list[tuple[str, str]]]:
    """Return (assistant_text, tool_uses) for entries after ``start_idx``."""
    texts: list[str] = []
    tools: list[tuple[str, str]] = []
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
                inp = b.get("input") or {}
                cmd = inp.get("command", "") if isinstance(inp, dict) else ""
                tools.append((b.get("name", ""), cmd or ""))
    return "\n".join(texts), tools


def find_claims(text: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for pat in CLAIM_PATTERNS:
        for m in pat.finditer(text):
            frag = re.sub(r"\s+", " ", m.group(0)).strip()
            if frag and frag.lower() not in seen:
                seen.add(frag.lower())
                out.append(frag)
    return out


def _segment_verb(seg: str) -> str:
    """First real command verb of a pipe-segment, skipping cd / env-prefixes.

    >>> _segment_verb("ps aux ")
    'ps'
    >>> _segment_verb("cd /repo")                 # cd + its arg consumed -> empty
    ''
    >>> _segment_verb("PYTHONPATH=src python -m rag.bot")
    'python'
    >>> _segment_verb("sudo systemctl status bot")
    'systemctl'
    """
    toks = seg.strip().split()
    i = 0
    while i < len(toks):
        tok = toks[i]
        if tok == "cd":            # skip `cd` AND its path argument
            i += 2
            continue
        if "=" in tok.split("/")[0] or tok in _LEADING_SKIP:
            i += 1
            continue
        return toks[i].rsplit("/", 1)[-1]  # strip any path: /usr/bin/curl -> curl
    return ""


def _cmd_is_probe(cmd: str, extra_markers: tuple[str, ...] = ()) -> bool:
    """True iff a Bash command observes a live surface (verb-based).

    A source read (`grep`/`cat`/`sed`/`find` as the segment verb) is NOT a
    probe even when its ARGUMENT contains a probe word like "curl"/"telegram".

    >>> _cmd_is_probe('grep -r "bot|telegram" src/ --include=*.py')   # source read
    False
    >>> _cmd_is_probe('pgrep -fl "rag.bot"')
    True
    >>> _cmd_is_probe('ps aux | grep python.*bot | grep -v grep')
    True
    >>> _cmd_is_probe('curl -s localhost:8770/health')
    True
    >>> _cmd_is_probe('cat src/rag/bot.py | grep curl')              # reads source
    False
    """
    low = cmd.lower()
    if any(m in low for m in _PROBE_MARKERS) or any(m in low for m in extra_markers):
        return True
    for seg in re.split(r"\||;|&&|\$\(|`", cmd):
        if _segment_verb(seg).lower() in _PROBE_VERBS:
            return True
    return False


def has_live_probe(tools: list[tuple[str, str]]) -> bool:
    extra = tuple(f.lower() for f in LIVE_PROBE_BASH_FRAGMENTS)
    for name, cmd in tools:
        if any(name.startswith(t) or t in name for t in LIVE_PROBE_TOOLS):
            return True
        if name == "Bash" and _cmd_is_probe(cmd, extra):
            return True
    return False


def evaluate(text: str, tools: list[tuple[str, str]]) -> list[str]:
    """Return runtime claims that lack a live probe (empty = pass)."""
    claims = find_claims(text)
    if not claims:
        return []
    if has_live_probe(tools):
        return []
    return claims


def format_breach(claims: list[str], enforce: bool) -> str:
    lines = [
        "[ground_truth_probe_guard] ADVISORY (anti-hallucination): your reply "
        "asserts how a LIVE surface behaves, but the turn shows no probe of it.",
        "  runtime claims (unprobed):",
    ]
    for c in claims[:4]:
        lines.append(f"    «{c[:90]}»")
    lines.append(
        "  action : probe the running surface the operator named (curl the "
        "endpoint, GET /health, query the bot, read the rendered page / logs)"
    )
    lines.append(
        "           BEFORE asserting its behaviour. Reading source ≠ probing the "
        "live surface (RCA §1.5: operator framing — and code-as-written — is "
        "hypothesis, not evidence)."
    )
    if not enforce:
        lines.append("  mode   : WARN (advisory). Set GROUND_TRUTH_ENFORCE=1 to hard-block.")
    else:
        lines.append("  mode   : ENFORCE — probe the surface, then re-state.")
    lines.append("  bypass : GROUND_TRUTH_DISABLE=1 silences this hook.")
    return "\n".join(lines)


def main() -> int:
    enforce = _load_overrides()
    if os.environ.get(GROUND_TRUTH_DISABLE_ENV) == "1":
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
        op_idx = _last_operator_index(entries)
        # If no operator message found, scan the whole tail as one turn.
        text, tools = collect_turn(entries, op_idx)
        claims = evaluate(text, tools)
        if claims:
            print(format_breach(claims, enforce), file=sys.stderr)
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
