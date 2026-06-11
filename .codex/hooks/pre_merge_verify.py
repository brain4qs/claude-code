#!/usr/bin/env python3
# bootstrap-hooks: v2
"""PreToolUse Bash hook — enforce git closeout and Rule 32 gates.

Fires before any Bash invocation. When the command matches a git state-mutating
closeout verb (commit, merge, push, rebase, cherry-pick, or ``gh pr merge``),
the hook first checks the worktree. Dirty-tree closeout is blocked unless the
operator/agent made the risk explicit with ``GIT_DIRTY_ACK=1`` in the command
environment. This prevents the recurring failure where an agent merely narrates
"the tree is dirty" instead of isolating, cleaning, or explicitly carrying the
residual dirty state through ACT.

For the same git-mutating verbs, the hook also scans the project's
``output/subagent_claims/`` directory for ledger files; for each ledger without a
matching ``*.verdict.yaml`` it runs the ``verify.py`` script from the
``subagent-claim-audit`` skill. Any BLOCK verdict ⇒ exit 2 with detailed stderr;
otherwise exit 0.

If the ``subagent-claim-audit`` skill is not installed (no symlink under
``~/.claude/skills/`` or ``<project>/.agents/skills/``), the hook is a
silent no-op so projects that don't use the skill stay unaffected.

References: parent ``Agents.md`` §0.4.1 (Rule 32 — sub-agent output is a
claim, not a fact), §1.7/§1.8 (git state gate / dirty-tree isolation); skill
home ``templates/skills/pdca/subagent-claim-audit/``.

Templated for cross-project use; distributed by the ``bootstrap-hooks``
skill at ``templates/skills/pdca/bootstrap-hooks/``. The project root is
auto-detected by walking up until ``Agents.md`` or ``.git`` is found.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path


GIT_MUTATING_RE = re.compile(
    r"\bgit\s+(commit|merge|push|rebase|cherry-pick)\b|\bgh\s+pr\s+merge\b"
)
DIRTY_ACK_RE = re.compile(r"\bGIT_DIRTY_ACK\s*=\s*(?:1|true|yes|on)\b", re.IGNORECASE)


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


def _git_status(repo_root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "status", "--porcelain=v1", "--branch"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=5,
    )
    if proc.returncode != 0:
        return []
    return [line for line in proc.stdout.splitlines() if line and not line.startswith("## ")]


def _dirty_paths(status_lines: list[str]) -> list[str]:
    paths: list[str] = []
    for line in status_lines:
        payload = line[3:] if len(line) > 3 else line
        if " -> " in payload:
            payload = payload.split(" -> ", 1)[1]
        payload = payload.strip()
        if payload:
            paths.append(payload)
    return sorted(dict.fromkeys(paths))


def _commit_has_residual_dirty(status_lines: list[str]) -> bool:
    """True when `git commit` would leave unstaged/untracked residue behind."""
    for line in status_lines:
        if line.startswith("?? "):
            return True
        if len(line) >= 2 and line[1] != " ":
            return True
    return False


def _is_commit_command(command: str) -> bool:
    return re.search(r"\bgit\s+commit\b", command) is not None


def evaluate_dirty_tree(command: str, repo_root: Path, env: dict[str, str] | None = None) -> list[str]:
    """Return dirty paths that block the git command; empty means pass.

    `git commit` is allowed when all dirty paths are staged because the command
    consumes that state. If unstaged or untracked paths would remain, block
    unless explicit `GIT_DIRTY_ACK=1` is present. Merge/push/rebase/cherry-pick
    block on any dirty state without the same explicit acknowledgement.
    """
    env = env or os.environ
    if env.get("GIT_DIRTY_ACK", "").lower() in {"1", "true", "yes", "on"}:
        return []
    if DIRTY_ACK_RE.search(command):
        return []

    status_lines = _git_status(repo_root)
    if not status_lines:
        return []
    paths = _dirty_paths(status_lines)
    if _is_commit_command(command):
        return paths if _commit_has_residual_dirty(status_lines) else []
    return paths


def format_dirty_block(command: str, dirty_paths: list[str]) -> str:
    listed = "\n".join(f"    {p}" for p in dirty_paths[:12])
    more = "" if len(dirty_paths) <= 12 else f"\n    ... +{len(dirty_paths) - 12} more"
    return (
        f"[pre_merge_verify] BLOCK: git closeout command {command!r} is running in a dirty tree.\n"
        f"  dirty paths:\n{listed}{more}\n"
        "  rule: Agents.md §1.7/§1.8 git state gate + dirty-tree isolation.\n"
        "  fix : classify the tree, isolate in a worktree, stage only in-scope changes, "
        "or record residual_dirty_paths/closeout_mode in WORKLOG.md and rerun with "
        "GIT_DIRTY_ACK=1 when carrying the dirty state is intentional."
    )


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

    dirty_paths = evaluate_dirty_tree(command, PROJECT_ROOT)
    if dirty_paths:
        print(format_dirty_block(command, dirty_paths), file=sys.stderr)
        return 2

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
    try:
        from _timing import instrument  # shared latency/gate-fire shim (same dir)
    except ImportError:  # standalone copy without _timing.py — run plain
        sys.exit(main())
    sys.exit(instrument(__file__, main))
