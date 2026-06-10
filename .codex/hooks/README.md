# Runtime hooks — mechanical gates

This directory holds runtime hook scripts installed by the `bootstrap-hooks`
skill at `templates/skills/pdca/bootstrap-hooks/`. The same guard pack is
installed under `.claude/hooks/` for Claude Code and `.codex/hooks/` for Codex.
They implement parent `Agents.md` §7.3 «Mechanical gates as hooks».

## Installed hooks

- **`project_lock_guard.py`** (`PreToolUse Edit|Write|MultiEdit|NotebookEdit`
  and Codex `apply_patch`)
  Blocks (exit 2) any write outside the project root; blocks writes
  into project-defined forbidden parallel-owner surfaces. By default
  allow-lists the harness auto-memory directory
  `~/.claude/projects/<slug-for-this-project>/memory/` so the harness
  can persist session memory without violating PROJECT_LOCK; other
  projects' memory dirs remain blocked.

- **`worklog_reminder.py`** (`Stop`)
  Advisory (never blocks): if the session produced repo edits but
  `WORKLOG.md` was not updated, print a warning to stderr.

- **`operator_request_intake.py`** (`UserPromptSubmit`)
  Non-blocking requirement intake. Before the agent processes the operator
  prompt, adds a compact checklist of detected asks, concrete atoms, and
  exhaustive-mining closeout proof requirements to model context. This is the
  early guard for the "handled the first ask, dropped the second" failure mode;
  `requirement_ledger_gate.py` still owns Stop-time enforcement.

- **`pre_merge_verify.py`** (`PreToolUse Bash`)
  Blocks (exit 2) git closeout commands: `git commit`, `git merge`, `git push`,
  `git rebase`, `git cherry-pick`, and `gh pr merge` when the worktree still
  has unclassified dirty state. `git commit` is allowed for staged-only changes,
  but blocks if unstaged or untracked residue would remain. Explicit dirty carry
  requires `GIT_DIRTY_ACK=1` plus `WORKLOG.md` `residual_dirty_paths` /
  `closeout_mode`.
  The same hook also blocks git closeout if `output/subagent_claims/` contains
  a ledger that fails sub-agent claim verification per parent Agents.md §0.4
  (Rule 32). Graceful fallback if `subagent-claim-audit` skill is not installed.

- **`operator_question_filter.py`** (`PreToolUse AskUserQuestion`)
  Blocks (exit 2) operator-facing questions containing banned jargon
  per Rule 34 §0.4.3 condition #4. The agent re-drafts in plain
  operator language or self-decides per condition #5.

- **`phase_state_machine.py`** (`Stop`)
  Advisory (never blocks): scans the last few `WORKLOG.md` H2 headers
  and warns on illegal PDCA phase transitions (DO → ACT skipping CHECK,
  etc.) per §3.5 Pattern B.

- **`secrets_guard.py`** (`PreToolUse Edit|Write|MultiEdit|NotebookEdit` **and `Bash`**)
  Blocks (exit 2) file-write content — and `Bash` command strings — matching
  high-confidence secret + PII patterns: 20+ provider prefixes (AWS, SSH/PGP
  private keys, Anthropic/OpenAI + legacy `sk-`, Groq `gsk_`, NVIDIA `nvapi-`,
  xAI, Google `AIza`, OpenRouter, GitLab, Replicate, HuggingFace, Perplexity,
  Stripe, Twilio, SendGrid, npm, PyPI, GitHub, Slack), a generic `password=`
  rule, and a keyword+Shannon-entropy detector for the glued `NAME_API_KEY=`
  form and prefix-less providers (Rule 2 Secrets); plus US SSN, credit card
  (Luhn-checked), AWS account id, JWT tokens (Rule 4 PII half). `Bash` scanning
  is fixed-prefix only (no entropy heuristic — avoids blocking arbitrary
  commands). Skips `.env*`, `tests/`, `fixtures/`, `evals/`,
  `_decisions_taken_by_agent_*` paths; suppresses placeholder/example tokens
  (e.g. the canonical AWS doc sample). Catalog extensible via
  `_local.py EXTRA_SECRET_PATTERNS`.

- **`evidence_anchor_check.py`** (`Stop`)
  Advisory (never blocks): narrow mechanical proxy for Rule 1
  (Evidence-tool-first). Scans the last 5 assistant text messages for
  test-result claims («tests pass», «all green», «verified», «smoked»)
  and warns if no test-runner tool call (`unittest`, `pytest`,
  `npm test`, etc.) appears in the last 20 tool uses. Bypass:
  `EVIDENCE_ANCHOR_HOOK_DISABLE=1`.

- **`verification_budget_guard.py`** (`PostToolUse Bash|Read|Grep|Glob|BashOutput` **and `Stop`**)
  Gate B — commit-or-declare (Agents.md §0.17). Counts consecutive *idle*
  verification steps (a `(tool, arg_hash, result_hash)` digest that repeats)
  at PostToolUse; on the Stop event, if `idle_run > budget` (default 3) with no
  `<TERMINAL state="submit|declare" …/>` it forces the agent to emit a terminal.
  **GRADUATED to hard-block 2026-06-04** (`DEFAULT_ENFORCE = True`, zero-FP eval
  batch): the Stop registration exits 2 to block the stop (PostToolUse exit 2
  cannot — the tool already ran). Bypass: `VERIFY_BUDGET_DISABLE=1` (silence) or
  `VERIFY_BUDGET_ENFORCE=0` (demote to warn-only); `VERIFY_BUDGET_N=<int>` budget.

- **`reqs_contract_gate.py`** (`PreToolUse Edit|Write|MultiEdit`)
  Gate A — ask-before-assume (Agents.md §0.18). Reads
  `output/reqs_contract/<run-id>.yaml` + the transcript; on the first DO
  mutation, breaches if a `blocker`-class unknown is unresolved
  (`disposition ∉ {asked, self_resolved, operator_waived}`; `asked` honored only
  with a real `AskUserQuestion` tool-call in the transcript). **Warn-first**
  (`DEFAULT_ENFORCE = False` → exit 0 + advisory); `REQS_CONTRACT_ENFORCE=1`
  flips to exit 2 (blocks the edit). Bypass: `REQS_CONTRACT_DISABLE=1`.

- **`requirement_ledger_gate.py`** (`PreToolUse Edit|Write|MultiEdit` **and `Stop`**)
  Requirement coverage gate. Warns when concrete operator atoms (numbers,
  handles, timezone/unit swaps, "not X but Y" constraints) are not echoed or
  captured before edits/closeout. Additionally hard-blocks the Stop event for
  explicit exhaustive-mining asks (`all-session`, `full mining`, `проаудируй
  все`, `все сессии`, `весь корпус`, `все логи`) unless the closeout includes
  corpus boundary + corpus count + artifact path, or explicitly marks the item
  `PARTIAL` / `blocked`. Bypass: `REQ_LEDGER_DISABLE=1`.

## Project-specific overrides

Create `<project>/.claude/hooks/_local.py` and/or
`<project>/.codex/hooks/_local.py` (gitignored or committed — project's
choice) with one or more of:

```python
from pathlib import Path

# project_lock_guard.py — extra forbidden prefixes (relative to project root)
FORBIDDEN_PREFIXES = (
    "docs/superpowers/",
    "owner-side-tracker/",
)

# project_lock_guard.py — extra absolute paths to allow OUTSIDE project root.
# The auto-memory dir for THIS project is allow-listed by default; only add
# entries here when you genuinely need extra outside-the-project write scope.
ALLOWED_OUTSIDE_PREFIXES = (
    Path("/some/shared/cache/dir"),
)

# worklog_reminder.py — alternate worklog path or env var name
WORKLOG = "docs/WORKLOG.md"
WORKLOG_HOOK_DISABLE_ENV = "MY_PROJECT_WORKLOG_DISABLE"

# operator_question_filter.py — project-specific extra banned jargon
EXTRA_BANNED_JARGON = ("my-org-internal-term",)

# secrets_guard.py — extra secret patterns and skip-paths
import re
EXTRA_SECRET_PATTERNS = (re.compile(r"MYORG-TOKEN-[A-Z0-9]{32}"),)
EXTRA_SKIP_PATH_FRAGMENTS = ("vendored-libs/",)
```

## Disabling temporarily

`WORKLOG_HOOK_DISABLE=1 claude ...` or `WORKLOG_HOOK_DISABLE=1 codex ...`
silences the advisory hook for one invocation. `project_lock_guard.py` cannot
be disabled (it is a hard gate); if its block is wrong, fix the path or expand
allow-scope.

## Refreshing the hooks

Re-run the installer from inside this project:

```bash
bash <pdca-templates>/skills/pdca/bootstrap-hooks/scripts/install.sh \
  --target "$(pwd)/Agents.md"
```

The installer is idempotent — identical content is skipped, settings.json
and hooks.json blocks are merged not overwritten.
