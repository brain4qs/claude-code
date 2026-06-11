#!/usr/bin/env python3
# bootstrap-hooks: v2
"""Stop hook — narrow mechanical proxy for parent Agents.md §1 Rule 1.

Rule 1 «Evidence-tool-first» is intrinsically behavioural (per cycle 3
grandfather rationale in parent ``WORKLOG.md``). This hook implements
the narrowest enforceable proxy: detect when the assistant's final
text claims «tests pass» / «all green» / «verified» / «I ran X» but
no matching test/verification tool call appears in the recent
transcript window.

The Stop hook payload is documented at
https://docs.claude.com/en/docs/claude-code/hooks and includes
``transcript_path`` pointing at a JSONL file with all turn events.
The hook reads the last ``WINDOW_TOOL_USES`` tool calls and the last
``WINDOW_ASSISTANT_MSGS`` assistant text blocks, then matches claim
phrases against tool-name evidence.

**Advisory only** — exits 0 always, regardless of finding. Output goes
to stderr so operator sees it without breaking the session.

Operator override per project at ``<project>/.claude/hooks/_local.py``::

    EVIDENCE_ANCHOR_HOOK_DISABLE_ENV = "MY_EAH_OFF"
    EXTRA_CLAIM_PATTERNS = (re.compile(r"my-org-claim-phrase"),)
    EXTRA_EVIDENCE_TOOLS = ("MyCustomTestRunner",)

Default bypass: ``EVIDENCE_ANCHOR_HOOK_DISABLE=1`` silences this hook.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path


EVIDENCE_ANCHOR_HOOK_DISABLE_ENV = "EVIDENCE_ANCHOR_HOOK_DISABLE"

# How many recent messages/tool uses to scan back through.
WINDOW_TOOL_USES = 20
WINDOW_ASSISTANT_MSGS = 5


# Claim phrases that imply «I tested this» / «I verified this». Each
# regex is searched case-insensitively against the assistant text.
# Conservative — these are confident-tone phrases unlikely to appear
# in routine narration.
CLAIM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\btests?\s+(?:pass|passed|are\s+passing|are\s+green)\b", re.IGNORECASE),
    re.compile(r"\ball\s+(?:tests|green|passing)\b", re.IGNORECASE),
    re.compile(r"\bverified\s+(?:that|the|via|by)\b", re.IGNORECASE),
    re.compile(r"\bsmoke[d]?\s+(?:test|tested)\b", re.IGNORECASE),
)


# Tool calls that count as evidence for the claims above. A claim is
# only flagged if NONE of these tools appear in the recent window.
# Bash is included with an extra command-substring filter — only Bash
# commands that look like test runners count.
EVIDENCE_BASH_CMD_FRAGMENTS: tuple[str, ...] = (
    "unittest", "pytest", "npm test", "npm run test",
    "cargo test", "go test", "phpunit", "rspec",
    "vitest", "jest", "mocha", "gradle test", "mvn test",
)


_local_path = Path(__file__).resolve().parent / "_local.py"
if _local_path.exists():
    sys.path.insert(0, str(_local_path.parent))
    try:
        import _local as _local_overrides  # type: ignore

        env_override = getattr(_local_overrides, "EVIDENCE_ANCHOR_HOOK_DISABLE_ENV", None)
        if env_override:
            EVIDENCE_ANCHOR_HOOK_DISABLE_ENV = env_override
        extra_claims = getattr(_local_overrides, "EXTRA_CLAIM_PATTERNS", ())
        if extra_claims:
            CLAIM_PATTERNS = (
                *CLAIM_PATTERNS,
                *(p if isinstance(p, re.Pattern) else re.compile(p, re.IGNORECASE)
                  for p in extra_claims),
            )
        extra_evidence = getattr(_local_overrides, "EXTRA_EVIDENCE_TOOLS", ())
        if extra_evidence:
            EVIDENCE_BASH_CMD_FRAGMENTS = (*EVIDENCE_BASH_CMD_FRAGMENTS, *extra_evidence)
    except ImportError:
        pass
    finally:
        sys.path.pop(0)


def _iter_transcript_tail(path: Path, max_lines: int = 500) -> list[dict]:
    """Return the last `max_lines` JSONL entries from `path`, parsed."""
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


def _extract_assistant_texts(entries: list[dict], limit: int) -> list[str]:
    """Walk entries from newest backwards; collect last `limit` assistant text blocks."""
    texts: list[str] = []
    for entry in reversed(entries):
        if entry.get("type") != "assistant":
            continue
        msg = entry.get("message") or {}
        content = msg.get("content")
        if isinstance(content, list):
            blob: list[str] = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    t = block.get("text") or ""
                    if t:
                        blob.append(t)
            if blob:
                texts.append("\n".join(blob))
        elif isinstance(content, str) and content:
            texts.append(content)
        if len(texts) >= limit:
            break
    return texts


def _extract_recent_tool_uses(entries: list[dict], limit: int) -> list[tuple[str, str]]:
    """Walk entries from newest backwards; collect last `limit` tool uses as (name, input_repr)."""
    tools: list[tuple[str, str]] = []
    for entry in reversed(entries):
        if entry.get("type") != "assistant":
            continue
        msg = entry.get("message") or {}
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = block.get("name") or ""
                inp = block.get("input") or {}
                # Capture Bash command for substring matching; otherwise empty.
                cmd = inp.get("command") if isinstance(inp, dict) else ""
                tools.append((name, cmd or ""))
                if len(tools) >= limit:
                    return tools
    return tools


def _tool_uses_contain_evidence(tools: list[tuple[str, str]]) -> bool:
    """True if any recent tool use looks like a test runner / verification."""
    for name, cmd in tools:
        if name == "Bash":
            cmd_low = cmd.lower()
            if any(frag in cmd_low for frag in EVIDENCE_BASH_CMD_FRAGMENTS):
                return True
        # Future: other test-runner tool integrations (NotebookEdit running a cell,
        # MCP test runners) could be added here.
    return False


def _find_claims(texts: list[str]) -> list[tuple[str, str]]:
    """Return (matched_phrase, source_text_snippet) for each claim hit."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for t in texts:
        for pat in CLAIM_PATTERNS:
            m = pat.search(t)
            if not m:
                continue
            phrase = m.group(0)
            if phrase.lower() in seen:
                continue
            seen.add(phrase.lower())
            start = max(0, m.start() - 30)
            end = min(len(t), m.end() + 30)
            snippet = t[start:end].replace("\n", " ").strip()
            out.append((phrase, snippet))
    return out


def main() -> int:
    if os.environ.get(EVIDENCE_ANCHOR_HOOK_DISABLE_ENV) == "1":
        return 0
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0  # silent — Stop hooks must never block the session

    transcript_path_str = payload.get("transcript_path") or ""
    if not transcript_path_str:
        return 0
    transcript_path = Path(transcript_path_str)
    entries = _iter_transcript_tail(transcript_path)
    if not entries:
        return 0

    texts = _extract_assistant_texts(entries, WINDOW_ASSISTANT_MSGS)
    if not texts:
        return 0

    claims = _find_claims(texts)
    if not claims:
        return 0

    tools = _extract_recent_tool_uses(entries, WINDOW_TOOL_USES)
    if _tool_uses_contain_evidence(tools):
        return 0  # claim is anchored — nothing to flag

    formatted = "\n".join(f"    «{phrase}» (near: «{snippet[:80]}…»)" for phrase, snippet in claims[:3])
    print(
        f"[evidence_anchor_check] ADVISORY: assistant text contains test-result "
        f"claim(s) but no test-runner tool call in last {WINDOW_TOOL_USES} tool uses.\n"
        f"  rule   : parent Agents.md §1 Rule 1 (Evidence-tool-first)\n"
        f"  claims :\n{formatted}\n"
        f"  fix    : if tests were actually run, the runner tool call should appear "
        f"in the recent transcript. If the claim was paraphrased / referenced from\n"
        f"           prior context, reword to make the indirect source explicit "
        f"(«CI shows green» vs «tests pass»). Hook never blocks — this is advisory only.",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    try:
        from _timing import instrument  # shared latency/gate-fire shim (same dir)
    except ImportError:  # standalone copy without _timing.py — run plain
        sys.exit(main())
    sys.exit(instrument(__file__, main))
