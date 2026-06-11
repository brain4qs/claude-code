#!/usr/bin/env python3
# bootstrap-hooks: v2
"""
PreToolUse hook: enforce PROJECT_LOCK and forbidden parallel-owner surfaces.

Templated for cross-project use; distributed by the `bootstrap-hooks`
skill at templates/skills/pdca/bootstrap-hooks/. The project root is
auto-detected by walking up from this file until `Agents.md` or `.git`
is found, so the same file works in every project without edits.

Project-specific overrides go in `<project>/.claude/hooks/_local.py`:

    from pathlib import Path
    FORBIDDEN_PREFIXES = ("docs/superpowers/", "owner-side-tracker/")
    ALLOWED_OUTSIDE_PREFIXES = (Path("/some/extra/absolute/path"),)

The auto-memory path `~/.claude/projects/<slug>/memory/` (where `<slug>`
is the harness encoding of the project path, e.g.
`-Users-SI-Projects-templates`) is allow-listed by default for the
current project only — the harness writes session memory there and
that path lives outside PROJECT_LOCK by design. Other projects' memory
remains blocked.

Reference rules (parent Agents.md):
- Rule 6  Project-only visibility (PROJECT_LOCK) — §1 bullet 6 in current numbering
- Rule 23 No new parallel owner surfaces (project-defined)

Hook contract: https://docs.claude.com/en/docs/claude-code/hooks
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch"}


def detect_project_root() -> Path:
    """Walk up from this file until Agents.md or .git boundary, else cwd."""
    start = Path(__file__).resolve().parent
    while start != start.parent:
        if (start / "Agents.md").exists() or (start / ".git").exists():
            return start
        start = start.parent
    return Path.cwd()


PROJECT_ROOT = detect_project_root()


def _project_slug(root: Path) -> str:
    """Encode an absolute path the way the Claude Code harness names its
    per-project memory dir: both '/' and '_' map to '-'. Examples:
        /Users/SI/Projects/templates   -> -Users-SI-Projects-templates
        /Users/SI/Projects/b4qs_hermes -> -Users-SI-Projects-b4qs-hermes
    Keep the '_' replacement: dropping it mis-resolves the auto-memory dir
    and blocks legitimate writes for any underscore-named project (BL-229).
    """
    return str(root).replace("/", "-").replace("_", "-")


# Default deny-list is empty. Override via .claude/hooks/_local.py.
FORBIDDEN_PREFIXES: tuple[str, ...] = ()

# Default allow-list of absolute paths OUTSIDE PROJECT_ROOT that should be
# permitted (silently) instead of blocked. Scoped narrowly to THIS project's
# auto-memory directory; other projects' memory dirs remain outside the
# allowlist on purpose.
ALLOWED_OUTSIDE_PREFIXES: tuple[Path, ...] = (
    Path.home() / ".claude" / "projects" / _project_slug(PROJECT_ROOT) / "memory",
)

_local_path = Path(__file__).resolve().parent / "_local.py"
if _local_path.exists():
    sys.path.insert(0, str(_local_path.parent))
    try:
        import _local as _local_overrides  # type: ignore
        extra = getattr(_local_overrides, "FORBIDDEN_PREFIXES", ())
        if extra:
            FORBIDDEN_PREFIXES = (*FORBIDDEN_PREFIXES, *extra)
        extra_allow = getattr(_local_overrides, "ALLOWED_OUTSIDE_PREFIXES", ())
        if extra_allow:
            ALLOWED_OUTSIDE_PREFIXES = (*ALLOWED_OUTSIDE_PREFIXES, *extra_allow)
    except ImportError:
        pass
    finally:
        sys.path.pop(0)


# Manifest-driven boundaries (opt-in per project). If
# <project>/.claude/BOUNDARIES.json exists, it REPLACES the defaults above
# (operator wants explicit control). Absent file = current default
# behavior preserved. See templates/skills/pdca/bootstrap-hooks/templates/
# BOUNDARIES.json.tpl for the v0.1.0 schema.

def _load_boundaries_manifest(repo_root: Path) -> dict | None:
    for rel in (".claude/BOUNDARIES.json", ".codex/BOUNDARIES.json"):
        p = repo_root / rel
        if not p.is_file():
            continue
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
    return None


def _apply_manifest(manifest: dict, slug: str) -> tuple[tuple[Path, ...], tuple[str, ...]]:
    allow: list[Path] = []
    forbidden: list[str] = []
    scopes = manifest.get("scopes", {}) or {}

    auto_memory = scopes.get("auto_memory", {}) or {}
    if auto_memory.get("policy") == "allow":
        for raw in (auto_memory.get("paths", []) or []):
            if not isinstance(raw, str):
                continue
            resolved = raw.replace("{slug}", slug)
            allow.append(Path(resolved).expanduser())

    forbidden_scope = scopes.get("forbidden", {}) or {}
    if forbidden_scope.get("policy") == "deny":
        for prefix in (forbidden_scope.get("prefixes", []) or []):
            if isinstance(prefix, str):
                forbidden.append(prefix)

    return tuple(allow), tuple(forbidden)


_manifest = _load_boundaries_manifest(PROJECT_ROOT)
if _manifest is not None:
    _m_allow, _m_forbidden = _apply_manifest(_manifest, _project_slug(PROJECT_ROOT))
    ALLOWED_OUTSIDE_PREFIXES = _m_allow
    FORBIDDEN_PREFIXES = _m_forbidden


def is_inside_any(path: Path, prefixes: tuple[Path, ...]) -> bool:
    for prefix in prefixes:
        try:
            path.relative_to(prefix)
            return True
        except ValueError:
            continue
    return False


def extract_target_paths(payload: dict) -> list[str]:
    tool_input = payload.get("tool_input") or {}
    paths: list[str] = []
    for key in ("file_path", "filePath", "path", "notebook_path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            paths.append(value)
    command = tool_input.get("command")
    if isinstance(command, str) and command:
        for line in command.splitlines():
            line = line.strip()
            for marker in (
                "*** Update File: ",
                "*** Add File: ",
                "*** Delete File: ",
                "*** Move to: ",
            ):
                if line.startswith(marker):
                    paths.append(line[len(marker):].strip())
                    break
    return paths


def is_inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root)
    except ValueError:
        return False
    return True


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception as exc:
        print(f"[project_lock_guard] could not parse hook payload: {exc}", file=sys.stderr)
        return 0

    tool_name = payload.get("tool_name") or payload.get("toolName") or ""
    if tool_name not in WRITE_TOOLS:
        return 0

    raw_targets = extract_target_paths(payload)
    if not raw_targets:
        return 0

    for raw_target in raw_targets:
        target = Path(raw_target).expanduser()
        if not target.is_absolute():
            target = (Path(os.getcwd()) / target).resolve()
        else:
            target = target.resolve()

        if is_inside_any(target, ALLOWED_OUTSIDE_PREFIXES):
            continue

        if not is_inside(target, PROJECT_ROOT):
            print(
                f"[project_lock_guard] BLOCK: {tool_name} target is outside PROJECT_LOCK\n"
                f"  target : {target}\n"
                f"  allowed: {PROJECT_ROOT}\n"
                f"  rule   : Agents.md rule 7 (project-only visibility)\n"
                f"  fix    : ask the operator to expand scope, or write inside the project root.",
                file=sys.stderr,
            )
            return 2

        try:
            rel = target.relative_to(PROJECT_ROOT).as_posix()
        except ValueError:
            rel = ""
        for prefix in FORBIDDEN_PREFIXES:
            if not rel.startswith(prefix):
                continue
            print(
                f"[project_lock_guard] BLOCK: {tool_name} would create a forbidden parallel owner surface\n"
                f"  target : {target}\n"
                f"  prefix : {prefix}\n"
                f"  rule   : Agents.md rule 23 (no new parallel owner surfaces)\n"
                f"  fix    : write into a canonical owner surface.",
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
