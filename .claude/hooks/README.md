# `.claude/hooks/` — mechanical gates

This directory holds the `.claude/hooks/*` scripts installed by the
`bootstrap-hooks` skill at
`templates/skills/dev/bootstrap-hooks/`. They implement parent
`Agents.md` §7.3 «Mechanical gates as hooks».

## Installed hooks

- **`project_lock_guard.py`** (`PreToolUse Edit|Write|MultiEdit|NotebookEdit`)
  Blocks (exit 2) any write outside the project root; blocks writes
  into project-defined forbidden parallel-owner surfaces.

- **`worklog_reminder.py`** (`Stop`)
  Advisory (never blocks): if the session produced repo edits but
  `WORKLOG.md` was not updated, print a warning to stderr.

## Project-specific overrides

Create `<project>/.claude/hooks/_local.py` (gitignored or committed —
project's choice) with one or more of:

```python
# project_lock_guard.py — extra forbidden prefixes
FORBIDDEN_PREFIXES = (
    "docs/superpowers/",
    "owner-side-tracker/",
)

# worklog_reminder.py — alternate worklog path or env var name
WORKLOG = "docs/WORKLOG.md"
WORKLOG_HOOK_DISABLE_ENV = "MY_PROJECT_WORKLOG_DISABLE"
```

## Disabling temporarily

`WORKLOG_HOOK_DISABLE=1 claude ...` silences the advisory hook for one
invocation. `project_lock_guard.py` cannot be disabled (it is a hard
gate); if its block is wrong, fix the path or expand allow-scope.

## Refreshing the hooks

Re-run the installer from inside this project:

```bash
bash /Users/SI/Projects/templates/skills/dev/bootstrap-hooks/scripts/install.sh \
  --target "$(pwd)/Agents.md"
```

The installer is idempotent — identical content is skipped, settings.json
hooks-block is merged not overwritten.
