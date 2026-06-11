#!/usr/bin/env python3
# bootstrap-hooks: v2
"""
PreToolUse hook — model-routing spawn advisor.

Fires on Agent and Task tool invocations. When the spawn has no explicit
``model`` override AND the prompt text classifies as T1 (mid-synthesis) or
T2 (cheap-mechanical) per the model-routing policy, emits a one-line
advisory to stderr recommending the appropriate model alias.

Behaviour matrix:
  - tool_name not Agent|Task            → exit 0 (not a spawn)
  - tool_input.model is set             → exit 0 (already overridden)
  - ENFORCE=1 AND class is T2           → exit 2 (block)  [downgrade-eligible only]
  - otherwise                           → advisory on stderr, exit 0

Disable:  MODEL_ROUTING_ADVISOR_DISABLE=1
Enforce:  MODEL_ROUTING_ADVISOR_ENFORCE=1  (defaults to warn-first per §0.17)

Policy file resolution order (first found wins):
  1. $MODEL_ROUTING_POLICY env var (absolute or relative path)
  2. Walk up from CWD to methodology/model_routing/policy.yaml
  3. ~/.claude/skills/model-routing/../../../methodology/model_routing/policy.yaml
  4. Not found → exit 0 (fail-open)

Any exception → exit 0 (fail-open). No heavy imports at top level.

Ref: methodology/model_routing/MODEL_ROUTING_POLICY.md
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# Spawn tool names this hook monitors.
_SPAWN_TOOLS = {"Agent", "Task"}

# Disable / enforce env vars.
_DISABLE_ENV = "MODEL_ROUTING_ADVISOR_DISABLE"
_ENFORCE_ENV = "MODEL_ROUTING_ADVISOR_ENFORCE"

# Default enforcement mode — warn-first per §0.17 graduation discipline.
DEFAULT_ENFORCE = False

# Tier constants.
_T0 = "T0"
_T1 = "T1"
_T2 = "T2"

# Built-in keyword classifier — loaded from policy.yaml at startup.
# Maps class_id → list[keywords].  Built in _build_keyword_map().
_KEYWORD_MAP: dict[str, list[str]] = {}
_CLASS_TIER: dict[str, str] = {}
_TIER_ALIAS: dict[str, str] = {}  # tier → claude alias


def _find_policy_path() -> Path | None:
    """Resolve policy.yaml using the documented fallback chain."""
    env_val = os.environ.get("MODEL_ROUTING_POLICY")
    if env_val:
        p = Path(env_val).expanduser()
        if p.is_file():
            return p

    # Walk-up from CWD.
    start = Path.cwd().resolve()
    while start != start.parent:
        candidate = start / "methodology" / "model_routing" / "policy.yaml"
        if candidate.is_file():
            return candidate
        start = start.parent

    # Global skill farm fallback.
    try:
        skill_dir = (
            Path.home()
            / ".claude"
            / "skills"
            / "model-routing"
        )
        # canonical layout: skill_dir → templates/skills/pdca/model-routing
        # policy lives at templates/methodology/model_routing/policy.yaml
        candidate = (skill_dir / ".." / ".." / ".." / "methodology" / "model_routing" / "policy.yaml").resolve()
        if candidate.is_file():
            return candidate
    except Exception:
        pass

    return None


def _load_policy(path: Path) -> dict:
    """Load policy.yaml; returns {} on any error."""
    try:
        import yaml  # type: ignore  # stdlib-only where available; guarded
        with path.open("r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _build_keyword_map(policy: dict) -> None:
    """Populate module-level _KEYWORD_MAP and _CLASS_TIER from policy."""
    global _KEYWORD_MAP, _CLASS_TIER, _TIER_ALIAS
    for cls in policy.get("operation_classes", []):
        cid = cls.get("id", "")
        tier = cls.get("tier", _T1)
        examples = cls.get("examples", [])
        # Keywords = id tokens + example tokens (lowercased, 3+ chars).
        kws: list[str] = []
        for token in cid.replace("-", " ").split():
            if len(token) >= 3:
                kws.append(token.lower())
        for ex in examples:
            for token in str(ex).lower().replace("-", " ").replace(",", " ").split():
                if len(token) >= 3 and token not in kws:
                    kws.append(token)
        _KEYWORD_MAP[cid] = kws
        _CLASS_TIER[cid] = tier

    # Tier → claude alias.
    for tier_id, tier_data in policy.get("tiers", {}).items():
        alias = tier_data.get("claude", tier_id.lower())
        _TIER_ALIAS[tier_id] = alias


def _classify(text: str) -> tuple[str, str]:
    """Return (class_id, tier) for the best-matching operation class.

    Scoring: count how many of a class's keywords appear in the text.
    Tie-break: higher tier (T0 > T1 > T2) wins, then alphabetical class id.
    Returns ("unknown", "T1") when nothing matches (conservative default).
    """
    if not _KEYWORD_MAP:
        return ("unknown", _T1)
    text_lower = text.lower()
    best_class = "unknown"
    best_tier = _T1
    best_score = 0
    _tier_rank = {_T0: 3, _T1: 2, _T2: 1}
    for cid, kws in _KEYWORD_MAP.items():
        score = sum(1 for kw in kws if kw in text_lower)
        if score == 0:
            continue
        tier = _CLASS_TIER.get(cid, _T1)
        if (
            score > best_score
            or (score == best_score and _tier_rank.get(tier, 0) > _tier_rank.get(best_tier, 0))
        ):
            best_score = score
            best_class = cid
            best_tier = tier
    return (best_class, best_tier)


def _get_prompt_text(tool_input: dict) -> str:
    """Extract the most descriptive text field from a spawn's tool_input."""
    for key in ("prompt", "description", "task", "content", "message"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return json.dumps(tool_input, ensure_ascii=False)[:500]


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
        tool_name = str(event.get("tool_name") or "")
        if tool_name not in _SPAWN_TOOLS:
            return 0

        tool_input = event.get("tool_input") or {}
        if not isinstance(tool_input, dict):
            tool_input = {}

        # Model already overridden — nothing to advise.
        if tool_input.get("model"):
            return 0

        # Load policy and build classifier.
        policy_path = _find_policy_path()
        if policy_path is None:
            return 0
        policy = _load_policy(policy_path)
        if not policy:
            return 0
        _build_keyword_map(policy)

        prompt_text = _get_prompt_text(tool_input)
        class_id, tier = _classify(prompt_text)

        if tier == _T0:
            # T0 — top tier; no advisory (using a lower tier here would be a forbidden downgrade).
            return 0

        alias = _TIER_ALIAS.get(tier, tier.lower())
        tier_num = tier

        enforce_raw = os.environ.get(_ENFORCE_ENV)
        enforce = DEFAULT_ENFORCE
        if enforce_raw is not None:
            enforce = enforce_raw.strip().lower() in {"1", "true", "yes", "on"}

        # ENFORCE mode: block T2 spawns without model override (downgrade-eligible direction only).
        if enforce and tier == _T2:
            print(
                f"[model_routing_advisor] BLOCK: spawn classed '{class_id}' (tier {tier_num}) "
                f"has no model override — set model='{alias}' to proceed. "
                f"Ref: methodology/model_routing/MODEL_ROUTING_POLICY.md",
                file=sys.stderr,
            )
            return 2

        print(
            f"[model_routing_advisor] ADVISORY: spawn classed '{class_id}' (tier {tier_num}) "
            f"has no model override — consider model='{alias}'. "
            f"Ref: methodology/model_routing/MODEL_ROUTING_POLICY.md",
            file=sys.stderr,
        )
        return 0

    except Exception:
        return 0


if __name__ == "__main__":
    try:
        from _timing import instrument  # shared latency/gate-fire shim (same dir)
    except ImportError:  # standalone copy without _timing.py — run plain
        sys.exit(main())
    sys.exit(instrument(__file__, main))
