---
name: moss-history-restore
description: Restore or inspect MOSS session history from SQLite snapshots when moving to another machine, resuming old work, exporting a prior MOSS session, or listing owner-scoped history snapshots.
---

# MOSS History Restore

Use this when the user needs to migrate or resume MOSS history on another machine.

## What Exists

MOSS writes local normalized history to:

`persist/session_history/moss_sessions.sqlite3`

MOSS periodically snapshots it to the configured snapshot directory:

`${MOSS_SESSION_SNAPSHOT_DIR:-${MOSS_HOME:-~/.moss}/session_history_snapshots}`

Owner-isolated snapshots live under:

`${MOSS_SESSION_SNAPSHOT_DIR:-${MOSS_HOME:-~/.moss}/session_history_snapshots}/users/<safe-owner-id>/moss_sessions.latest.sqlite3`

For username `alice`, owner id is usually `user:alice`, stored as directory `user-alice`.

## Workflow

1. Locate the user's snapshot.
2. List sessions if the target session is unclear.
3. Export a session to Markdown.
4. Use the Markdown as the handoff/resume context in a new agent session.

Use the bundled script:

```bash
python3 skills/moss-history-restore/scripts/moss_history_restore.py --owner alice --list
python3 skills/moss-history-restore/scripts/moss_history_restore.py --owner alice --session <session-id-or-key> --compact --out /tmp/moss_handoff.md
```

Range export:

```bash
python3 skills/moss-history-restore/scripts/moss_history_restore.py --owner alice --session <session-id-or-key> --turn-range 3-7 --out /tmp/moss_turns.md
```

## Notes

- Prefer owner snapshots over the global snapshot to preserve user isolation.
- If owner snapshot is missing, ask before using the global snapshot.
- This restores practical working context, not native Claude/Codex JSONL state.
- Do not copy another owner unless the user explicitly asks and has permission.
