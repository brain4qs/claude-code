#!/usr/bin/env python3
"""PreToolUse Bash hook — enforce Rule 32 sub-agent claim verification.

Fires before any Bash invocation. When the command matches a git
state-mutating verb (commit, merge, push), the hook scans the project's
``output/subagent_claims/`` directory for ledger files; for each ledger
without a matching ``*.verdict.yaml`` it runs the ``verify.py`` script
from the ``subagent-claim-audit`` skill. Any BLOCK verdict ⇒ exit 2
with detailed stderr; otherwise exit 0.

If the ``subagent-claim-audit`` skill is not installed (no symlink under
``~/.claude/skills/`` or ``<project>/.agents/skills/``), the hook is a
silent no-op so projects that don't use the skill stay unaffected.

References: parent ``Agents.md`` §0.4.1 (Rule 32 — sub-agent output is a
claim, not a fact); skill home ``templates/skills/pdca/subagent-claim-audit/``.

Templated for cross-project use; distributed by the ``bootstrap-hooks``
skill at ``templates/skills/pdca/bootstrap-hooks/``. The project root is
auto-detected by walking up until ``Agents.md`` or ``.git`` is found.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path


GIT_MUTATING_RE = re.compile(r"\bgit\s+(commit|merge|push)\b")


def detect_project_root() -> Path:
    start = Path(__file__).resolve().parent
    while start != start.parent:
        if (start / "Agents.md").exists() or (start / ".git").exists():
            return start
        start = start.parent
    return Path.cwd()


PROJECT_ROOT = detect_project_root()


def _candidate_verify_paths() -> list[Path]:
    home = Path.home()
    return [
        home / ".claude" / "skills" / "subagent-claim-audit" / "scripts" / "verify.py",
        PROJECT_ROOT / ".agents" / "skills" / "subagent-claim-audit" / "scripts" / "verify.py",
        PROJECT_ROOT / ".claude" / "skills" / "subagent-claim-audit" / "scripts" / "verify.py",
    ]


def find_verify_script() -> Path | None:
    for p in _candidate_verify_paths():
        if p.exists():
            return p
    return None


def find_ledgers(repo_root: Path) -> list[Path]:
    claims_dir = repo_root / "output" / "subagent_claims"
    if not claims_dir.is_dir():
        return []
    return sorted(
        p for p in claims_dir.glob("*.yaml")
        if not p.name.endswith(".verdict.yaml")
    )


def verify_one(verify_script: Path, ledger: Path) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, str(verify_script), "--ledger", str(ledger)],
        capture_output=True,
        text=True,
    )
    return proc.returncode, (proc.stderr or proc.stdout)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception as exc:
        print(f"[pre_merge_verify] could not parse hook payload: {exc}", file=sys.stderr)
        return 0

    tool_name = payload.get("tool_name") or payload.get("toolName") or ""
    if tool_name != "Bash":
        return 0

    tool_input = payload.get("tool_input") or {}
    command = tool_input.get("command") or ""
    if not GIT_MUTATING_RE.search(command):
        return 0

    ledgers = find_ledgers(PROJECT_ROOT)
    if not ledgers:
        return 0

    verify_script = find_verify_script()
    if verify_script is None:
        return 0

    blocking: list[str] = []
    for ledger in ledgers:
        verdict_file = ledger.with_suffix(".verdict.yaml")
        if verdict_file.exists():
            continue
        code, output = verify_one(verify_script, ledger)
        if code != 0:
            blocking.append(f"{ledger.name}: exit {code}\n{output.strip()}")

    if blocking:
        print(
            f"[pre_merge_verify] BLOCK: {tool_name} {command!r} cannot proceed — "
            f"{len(blocking)} unverified sub-agent claim ledger(s) require verify.py run:\n"
            + "\n---\n".join(blocking)
            + f"\n  rule: Agents.md §0.4.1 (Rule 32)\n"
            + f"  fix : run subagent-claim-audit verify.py --ledger <path> on each, "
            + f"or document override in <project>/output/subagent_claims/<id>.verdict.yaml",
            file=sys.stderr,
        )
        return 2

    return 0


if __name__ == "__main__":
    sys.exit(main())
