{
  "schema": "project_lock.boundaries.v1",
  "_note": "Multi-boundary manifest for project_lock_guard.py. Drop this file at <project>/.claude/BOUNDARIES.json (rename from .tpl) to opt into manifest-driven enforcement. Absent file = current ALLOWED_OUTSIDE_PREFIXES default behavior preserved.",
  "scopes": {
    "project_root": {
      "policy": "allow_all",
      "_doc": "All writes inside PROJECT_ROOT are allowed (subject to forbidden.prefixes below). This scope is implicit and cannot be removed."
    },
    "auto_memory": {
      "policy": "allow",
      "paths": [
        "~/.claude/projects/{slug}/memory/"
      ],
      "_doc": "Harness auto-memory directory for THIS project. {slug} placeholder is resolved at runtime to '-Users-SI-Projects-<project-name>' style. Other projects' memory dirs are NOT allowed; add more entries here only for genuinely shared paths."
    },
    "forbidden": {
      "policy": "deny",
      "prefixes": [],
      "_doc": "Project-relative path prefixes that are blocked even though they're inside PROJECT_ROOT. Example: docs/superpowers/, owner-side-tracker/. Equivalent to the legacy _local.py FORBIDDEN_PREFIXES."
    }
  }
}
