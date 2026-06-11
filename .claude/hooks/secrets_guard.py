#!/usr/bin/env python3
# bootstrap-hooks: v2
"""PreToolUse Edit|Write|MultiEdit hook — enforce Rule 2 (Secrets) + Rule 4 PII half.

Implements parent Agents.md §1 Rule 2: «never ask for or repeat
keys/passwords in chat», and the «PII leakage» half of §1 Rule 4
(Safety). Scans the payload for high-confidence secret + PII patterns:

- Credentials (v0.1.0 cycle 3): AWS keys, SSH/PGP private keys, generic
  password=/api_key=/secret= assignments, Anthropic/OpenAI/GitHub/Slack
  tokens.
- PII (v0.2.0 cycle 4 b2): US SSN (`123-45-6789`), credit card (regex
  pre-filter + Luhn checksum), AWS account id assignment, JWT tokens.

Email/phone/IP intentionally OMITTED — false-positive cost dominates
signal in mixed dev/test code. Operator adds via `_local.py
EXTRA_SECRET_PATTERNS`.

Exits 2 on a hit so the agent is forced to redact or move the secret
to `.env` per Rule 2 / Rule 4.

Skip-paths (false-positive escape hatch):

- Any path with `.env` in its name — env files are the canonical secret
  storage location and routinely contain real-looking keys.
- Any path under `tests/`, `fixtures/`, `mocks/`, `__fixtures__/`,
  `evals/` — fixture files routinely embed test keys that look real.
- `*.md` files where the secret appears inside a fenced code block
  marked as an example (the heuristic is the fence has a language tag
  AND the file path contains `docs/` or `README`).

Operator override per project at ``.claude/hooks/_local.py``:

    EXTRA_SECRET_PATTERNS = (
        re.compile(r"my-org-token-[A-Z0-9]{32}"),
    )
    EXTRA_SKIP_PATH_FRAGMENTS = ("vendored-libs/",)

These are appended to the defaults — operator can raise the bar but
not lower it.

Distributed by `bootstrap-hooks` skill. Templated for cross-project
use.
"""
from __future__ import annotations

import json
import math
import re
import subprocess
import sys
from pathlib import Path


# Catalog of high-confidence secret patterns. Each entry is (label, regex).
# Patterns intentionally err on the side of high precision — false
# positives waste operator time, so the catalog ships only well-known
# fixed-prefix tokens or strict structural signatures.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Cloud / VCS / messaging (v0.1.0 cycle 3 + 2026-06-03 provider expansion)
    ("AWS access key id", re.compile(r"\b(?:A3T[A-Z0-9]|AKIA|ASIA|ABIA|ACCA)[A-Z2-7]{16}\b")),
    ("AWS secret access key", re.compile(r"\baws_secret_access_key\s*[=:]\s*['\"]?[A-Za-z0-9/+=]{40}['\"]?", re.IGNORECASE)),
    ("SSH private key header", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |)PRIVATE KEY-----")),
    ("PGP private key header", re.compile(r"-----BEGIN PGP PRIVATE KEY BLOCK-----")),
    ("GitHub token", re.compile(r"\bgh[opsur]_[A-Za-z0-9]{36,}")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{82}\b")),
    ("GitLab PAT", re.compile(r"\bglpat-[A-Za-z0-9_\-]{20}")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    # LLM / AI provider keys (the 2026-06-03 gsk_ leak class). Prefixes cited in
    # docs/RESEARCH_secret_leak_prevention_2026-06-03.md.
    ("OpenAI API key (project/svc/admin)", re.compile(r"\bsk-(?:proj|svcacct|admin)-[A-Za-z0-9_\-]{20,}")),
    ("OpenAI API key (legacy)", re.compile(r"\bsk-[A-Za-z0-9]{32,}\b")),
    ("Anthropic API key", re.compile(r"\bsk-ant-(?:api03|admin01|oat01)-[A-Za-z0-9_\-]{20,}")),
    ("Groq API key", re.compile(r"\bgsk_[A-Za-z0-9]{20,}")),
    ("Google AI / Gemini key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("xAI (Grok) key", re.compile(r"\bxai-[A-Za-z0-9]{20,}")),
    ("NVIDIA NIM key", re.compile(r"\bnvapi-[A-Za-z0-9_\-]{20,}")),
    ("OpenRouter key", re.compile(r"\bsk-or-v1-[A-Za-z0-9]{40,}")),
    ("Perplexity key", re.compile(r"\bpplx-[A-Za-z0-9]{40,}")),
    ("HuggingFace token", re.compile(r"\bhf_[A-Za-z]{34}\b")),
    ("Replicate token", re.compile(r"\br8_[A-Za-z0-9]{37}\b")),
    # Payments / comms / registries
    ("Stripe key", re.compile(r"\b(?:sk|rk)_(?:live|test|prod)_[A-Za-z0-9]{10,99}")),
    ("Twilio API key SID", re.compile(r"\bSK[0-9a-fA-F]{32}\b")),
    ("SendGrid token", re.compile(r"\bSG\.[A-Za-z0-9=_\-.]{40,}")),
    ("npm token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b")),
    ("PyPI token", re.compile(r"\bpypi-AgEIcHlwaS5vcmc[A-Za-z0-9_\-]{50,}")),
    ("Generic password assignment", re.compile(r"\b(?:password|passwd|pwd)\s*[=:]\s*['\"][^'\"\s]{8,}['\"]", re.IGNORECASE)),
    # PII (v0.2.0 — cycle 4 b2). Conservative — email/phone/IP omitted.
    ("US SSN", re.compile(r"\b(?!000|666|9\d{2})\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")),
    ("AWS account id", re.compile(r"\baws[_-]?account[_-]?id\s*[=:]\s*['\"]?\d{12}['\"]?", re.IGNORECASE)),
    ("JWT token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
)

# Placeholder substrings that mark a sample as a documentation example, not a
# real secret (the hook FP'd on the AWS canonical example before this was added).
PLACEHOLDER_TOKENS: tuple[str, ...] = (
    "AKIAIOSFODNN7EXAMPLE",  # canonical AWS doc example
    "EXAMPLE",
    "REDACTED",
    "your-api-key",
    "your_api_key",
    "<your",
    "xxxx",
    "XXXX",
    "REPLACE_ME",
    "REPLACEME",
    "CHANGE_ME",
    "CHANGEME",
    "placeholder",
    "PLACEHOLDER",
    "<TODO",
)

# Generic high-entropy secret assignment (file-writes only — too noisy for Bash
# command strings). Name-keyword gate + Shannon entropy gate; catches the dominant
# NAME_API_KEY= form and prefix-less providers (Cohere/Mistral/Together/DeepSeek).
SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b("
    r"[A-Za-z0-9_]*"
    r"(?:API[_-]?KEY|APIKEY|SECRET|TOKEN|PASSWORD|PASSWD|"
    r"ACCESS[_-]?KEY|PRIVATE[_-]?KEY|CREDENTIAL|AUTH[_-]?TOKEN|BEARER)"
    r"[A-Za-z0-9_]*"
    r")\s*[:=]\s*['\"]?([A-Za-z0-9+/=_\-.]{20,})['\"]?"
)


def _luhn_valid(digits: str) -> bool:
    """Standard Luhn check used for credit-card validation."""
    try:
        nums = [int(c) for c in digits]
    except ValueError:
        return False
    if not nums:
        return False
    total = 0
    for i, d in enumerate(reversed(nums)):
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


# Credit card pre-filter: 13-19 digits with optional separators.
CC_CANDIDATE_RE = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")


# Path fragments that switch off secret scanning. Real keys here are
# expected (env files, fixtures, eval corpora). Match is substring on
# the absolute file path so any depth works.
SKIP_PATH_FRAGMENTS: tuple[str, ...] = (
    ".env",
    "/tests/",
    "/fixtures/",
    "/mocks/",
    "/__fixtures__/",
    "/evals/",
    "/test_",
    "/_decisions_taken_by_agent_",  # operator-audit ledger, may cite token names
    "/hooks/secrets_guard.py",  # self-reference: hook source contains pattern literals
)


_local_path = Path(__file__).resolve().parent / "_local.py"
if _local_path.exists():
    sys.path.insert(0, str(_local_path.parent))
    try:
        import _local as _local_overrides  # type: ignore

        extra_patterns = getattr(_local_overrides, "EXTRA_SECRET_PATTERNS", ())
        if extra_patterns:
            SECRET_PATTERNS = (
                *SECRET_PATTERNS,
                *(("operator-extra", p if isinstance(p, re.Pattern) else re.compile(p)) for p in extra_patterns),
            )
        extra_skips = getattr(_local_overrides, "EXTRA_SKIP_PATH_FRAGMENTS", ())
        if extra_skips:
            SKIP_PATH_FRAGMENTS = (*SKIP_PATH_FRAGMENTS, *extra_skips)
    except ImportError:
        pass
    finally:
        sys.path.pop(0)


def _extract_targets(payload: dict) -> list[tuple[str, str]]:
    """Return (path, content) tuples extracted from a PreToolUse payload.

    Handles Edit (single `new_string`), Write (single `content`),
    MultiEdit (a list of edits with `new_string` each), and Bash (the
    command string, scanned for secret literals).
    """
    tool_input = payload.get("tool_input") or {}
    tool_name = payload.get("tool_name") or payload.get("toolName") or ""
    if tool_name == "Bash":
        return [("<bash-command>", tool_input.get("command") or "")]
    path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
    pairs: list[tuple[str, str]] = []
    if "content" in tool_input:  # Write
        pairs.append((path, tool_input.get("content") or ""))
    if "new_string" in tool_input:  # Edit
        pairs.append((path, tool_input.get("new_string") or ""))
    if "edits" in tool_input and isinstance(tool_input["edits"], list):  # MultiEdit
        for edit in tool_input["edits"]:
            if isinstance(edit, dict):
                pairs.append((path, edit.get("new_string") or ""))
    return pairs


def _path_is_skipped(path: str) -> bool:
    if not path:
        return False
    for fragment in SKIP_PATH_FRAGMENTS:
        if fragment in path:
            return True
    return False


def _shorten(sample: str) -> str:
    if len(sample) > 24:
        return sample[:12] + "...(" + str(len(sample)) + " chars)"
    return sample


def _is_placeholder(sample: str) -> bool:
    return any(tok in sample for tok in PLACEHOLDER_TOKENS)


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    counts: dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _value_looks_secret(value: str) -> bool:
    is_hex = re.fullmatch(r"[0-9a-fA-F]+", value) is not None
    ent = _shannon_entropy(value)
    if is_hex:
        return len(value) >= 24 and ent >= 3.0
    return ent >= 4.0


def _check_tracked_env(path: str) -> bool:
    """Return True if path is a .env file AND is currently tracked by git.

    A tracked .env file is always a security error: every clone and history
    entry exposes its secrets. We block writes regardless of content so the
    fix message fires even when the operator edits an already-tracked file.
    The regular secret-pattern scan is suppressed for .env files via
    SKIP_PATH_FRAGMENTS — this is a separate, earlier gate.
    """
    if not path:
        return False
    p = Path(path)
    name = p.name
    if not (name == ".env" or name.startswith(".env.")):
        return False
    parent = str(p.parent) if str(p.parent) != str(p) else "."
    try:
        result = subprocess.run(
            ["git", "ls-files", "--error-unmatch", name],
            cwd=parent,
            capture_output=True,
            timeout=5,
        )
        return result.returncode == 0
    except Exception:
        return False


def scan_for_secrets(content: str, include_generic: bool = True) -> list[tuple[str, str]]:
    """Return (label, matched_substring) for each unique hit.

    ``include_generic=False`` (Bash command strings) runs only the high-confidence
    fixed-prefix catalog and skips the entropy heuristic, so legitimate commands
    are not blocked. File-writes run the full set.
    """
    hits: list[tuple[str, str]] = []
    seen_labels: set[str] = set()
    for label, pat in SECRET_PATTERNS:
        m = pat.search(content)
        if m and label not in seen_labels:
            sample = m.group(0)
            if _is_placeholder(sample):
                continue
            seen_labels.add(label)
            hits.append((label, _shorten(sample)))
    # Credit-card check: regex pre-filter + Luhn validate every candidate.
    if "Credit card (Luhn-valid)" not in seen_labels:
        for m in CC_CANDIDATE_RE.finditer(content):
            raw = m.group(0)
            digits = re.sub(r"[ -]", "", raw)
            if 13 <= len(digits) <= 19 and _luhn_valid(digits):
                hits.append(("Credit card (Luhn-valid)", _shorten(raw)))
                break
    # Generic high-entropy keyworded assignment (file-writes only).
    if include_generic:
        gm = SECRET_ASSIGNMENT_RE.search(content)
        if gm and not _is_placeholder(gm.group(0)) and _value_looks_secret(gm.group(2)):
            hits.append(("High-entropy secret assignment", _shorten(gm.group(0))))
    return hits


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception as exc:
        print(f"[secrets_guard] could not parse payload: {exc}", file=sys.stderr)
        return 0

    tool_name = payload.get("tool_name") or payload.get("toolName") or ""
    if tool_name not in ("Edit", "Write", "MultiEdit", "NotebookEdit", "Bash"):
        return 0

    is_bash = tool_name == "Bash"
    for path, content in _extract_targets(payload):
        if not is_bash and _check_tracked_env(path):
            env_name = Path(path).name
            print(
                f"[secrets_guard] BLOCK: {tool_name} target is a git-tracked .env file\n"
                f"  path   : {path}\n"
                f"  risk   : git-tracked .env exposes all credentials in every clone and\n"
                f"           history. Treat all values as compromised.\n"
                f"  fix    : git rm --cached {env_name}\n"
                f"           echo '{env_name}' >> .gitignore\n"
                f"           Rotate all credentials in this file.\n"
                f"  rule   : parent Agents.md §1 Rule 2 (Secrets) — RR-A2 tracked-env gate",
                file=sys.stderr,
            )
            return 2
        if _path_is_skipped(path):
            continue
        hits = scan_for_secrets(content, include_generic=not is_bash)
        if not hits:
            continue
        formatted = "\n".join(f"    {label}: {sample}" for label, sample in hits)
        if is_bash:
            fix = (
                "  fix    : do NOT put a secret literal in a command string — an interactive\n"
                "           CLI can echo it into the transcript / shell history (the 2026-06-03\n"
                "           gsk_ leak). Reference it via $ENV_VAR or a 0600 file and use a\n"
                "           non-interactive / file-based auth path (RUNBOOK §Credential handling)."
            )
        else:
            fix = (
                "  fix    : move the secret to .env (or a secret store) and reference it\n"
                "           by env-var name. If this is a fixture / example, move the\n"
                "           file under tests/ or fixtures/ to opt out of this check."
            )
        print(
            f"[secrets_guard] BLOCK: {tool_name} target contains likely secret(s)\n"
            f"  path   : {path or '<unknown>'}\n"
            f"  rule   : parent Agents.md §1 Rule 2 (Secrets) + RUNBOOK §Credential handling\n"
            f"  hits   :\n{formatted}\n"
            f"{fix}",
            file=sys.stderr,
        )
        return 2

    return 0


if __name__ == "__main__":
    try:
        from _timing import instrument  # shared latency/gate-fire shim (same dir)
    except ImportError:  # standalone copy without _timing.py — run plain
        sys.exit(main())
    sys.exit(instrument(__file__, main))
