#!/usr/bin/env python3
# bootstrap-hooks: v2
"""UserPromptSubmit hook — inject a lightweight operator-request checklist.

This hook is deliberately deterministic and non-blocking. It runs before the
agent sees the operator prompt and adds compact developer context listing the
detected concrete asks, attention atoms, and exhaustive-mining closeout proof.
The later `requirement_ledger_gate.py` Stop hook still owns enforcement.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path


_ACTION_RE = re.compile(
    r"\b("
    r"B4QS|PDCA|PLAN|DO|CHECK|ACT|merge|deploy|fix|audit|review|implement|"
    r"сделай|реализуй|проаудируй|аудит|проверь|предложи|обнови|почини|"
    r"усиль|усиливай|перечисли|структурируй|добавь|запусти|доведи|"
    r"разбери|изучи|сравни|закрепи|поставь|загрузи"
    r")\b",
    re.IGNORECASE,
)
_NUMBERED_RE = re.compile(r"^\s*(?:\d+[.)]|[-*])\s+")
_SPACE_RE = re.compile(r"\s+")


def _compact(text: str, limit: int = 180) -> str:
    value = _SPACE_RE.sub(" ", text).strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "..."


def _split_prompt(prompt: str) -> list[str]:
    chunks = re.split(r"(?:\n+|(?<=[.!?])\s+|;\s+)", prompt)
    return [_compact(chunk) for chunk in chunks if _compact(chunk)]


def extract_asks(prompt: str, limit: int = 10) -> list[str]:
    asks: list[str] = []
    for chunk in _split_prompt(prompt):
        if _ACTION_RE.search(chunk) or _NUMBERED_RE.search(chunk):
            asks.append(chunk)
    if not asks and len(prompt.strip()) >= 160:
        asks.append(_compact(prompt, 220))
    unique: list[str] = []
    seen: set[str] = set()
    for ask in asks:
        key = ask.lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(ask)
        if len(unique) >= limit:
            break
    return unique


def _load_requirement_ledger():
    hook_dir = Path(__file__).resolve().parent
    sys.path.insert(0, str(hook_dir))
    try:
        import requirement_ledger_gate as req_ledger  # type: ignore
    except Exception:
        return None
    return req_ledger


def extract_atoms(prompt: str, limit: int = 12) -> list[str]:
    req_ledger = _load_requirement_ledger()
    if req_ledger is None:
        return []
    atoms: list[str] = []
    seen: set[str] = set()
    for atom_class, value in req_ledger.extract_atoms(prompt):
        item = f"{atom_class}: {_compact(value, 80)}"
        if item in seen:
            continue
        seen.add(item)
        atoms.append(item)
        if len(atoms) >= limit:
            break
    return atoms


def has_exhaustive_mining_request(prompt: str) -> bool:
    req_ledger = _load_requirement_ledger()
    if req_ledger is None:
        return bool(
            re.search(
                r"\b(all[-\s]?session|full\s+mining|full\s+corpus)\b"
                r"|проаудируй\s+все|все\s+сессии|весь\s+корпус|все\s+логи",
                prompt,
                re.IGNORECASE,
            )
        )
    return bool(req_ledger._EXHAUSTIVE_REQUEST_RE.search(prompt))


def build_context(prompt: str) -> str:
    asks = extract_asks(prompt)
    atoms = extract_atoms(prompt)
    exhaustive = has_exhaustive_mining_request(prompt)
    if not asks and not atoms and not exhaustive:
        return ""

    lines = [
        "## Operator Request Intake (hook-generated)",
        "Track every detected item before DO. Close each as done, PARTIAL/BLOCKED with evidence, or explicitly deferred.",
    ]
    if asks:
        lines.append("Detected asks:")
        lines.extend(f"- {ask}" for ask in asks)
    if atoms:
        lines.append("Concrete atoms to preserve:")
        lines.extend(f"- {atom}" for atom in atoms)
    if exhaustive:
        lines.append(
            "Exhaustive-mining closeout required: corpus boundary + corpus count + artifact path, or honest PARTIAL/BLOCKED."
        )
    return "\n".join(lines)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        prompt = str(payload.get("prompt") or "")
        context = build_context(prompt)
        if context:
            print(context)
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    try:
        from _timing import instrument  # shared latency/gate-fire shim (same dir)
    except ImportError:  # standalone copy without _timing.py — run plain
        raise SystemExit(main())
    raise SystemExit(instrument(__file__, main))
