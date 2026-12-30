# MOSS Session History Store

Local database:

- `persist/session_history/moss_sessions.sqlite3`

Local snapshots:

- Default directory: `${MOSS_HOME:-~/.moss}/session_history_snapshots`
- Override with `MOSS_SESSION_SNAPSHOT_DIR`
- `moss_sessions.latest.sqlite3` is refreshed after each successful sync.
- `moss_sessions.latest.json` records snapshot metadata.
- Owner-isolated snapshots are also written to `users/<safe-owner-id>/moss_sessions.latest.sqlite3`.
  - Example: `user:alice` becomes `users/user-alice/`.
  - Owner snapshots contain only sessions whose `owner_user_id` matches that owner.
- Timestamped snapshots are pruned after each successful snapshot.
  - Default retention: keep snapshots from the last 7 days and at least the newest 24 timestamped snapshots per directory.
  - Override with `MOSS_SESSION_SNAPSHOT_RETENTION_DAYS` and `MOSS_SESSION_SNAPSHOT_RETENTION_COUNT`.
  - Set both to `0` to disable pruning.

Object storage backup (optional):

- Disabled by default unless `MOSS_SESSION_BOS_PREFIX` is configured.
- Enable/configure with `MOSS_SESSION_BOS_PREFIX=bos://<your-bucket>/<prefix>` and `MOSS_SESSION_BOS_BACKUP_ENABLED=1`.
- Default upload mode is `latest`: only `moss_sessions.latest.sqlite3`, owner `latest` snapshots, and metadata are uploaded.
- Uploads are object-incremental: unchanged latest snapshots are skipped using `moss_sessions.bos_manifest.json`.
- Set `MOSS_SESSION_BOS_UPLOAD_MODE=all` to also upload timestamped immutable snapshots.
- Upload command defaults to repo-local `bin/bcecmd` (override with `MOSS_SESSION_BCECMD` or `BCECMD`).
- Credentials default to repo-local `config/bos_config` when present, then `$BOS_CONFIG_DIR/bos_config` (override with `MOSS_SESSION_BOS_CONF_PATH`).
- Do not commit credentials; `config/bos_config/` is gitignored.

UI status:

- The sidebar History status shows latest GPFS/BOS state, retained owner count, retained session count, and last snapshot freshness.
- Expanding it shows per-owner retained session/message counts and provides `Refresh` and `Sync now`.

## Tables

- `sessions`: one row per normalized agent session.
  - Primary key: `session_key`, usually `local:<harness>:<session_id>`.
  - Stores harness, cwd, owner, tmux mapping, status, capabilities, raw metadata, and seen timestamps.
- `messages`: one row per normalized message.
  - Unique key: `(session_key, message_key)`.
  - `message_key` uses the harness uuid when available; otherwise a generated stable hash.
  - Stores role, timestamp, extracted text, raw JSON, ordinal, and content hash.
- `sync_runs`: one row per background sync attempt.
  - Stores start/end time, status, session count, message count, and error if any.
- `snapshots`: one row per generated GPFS snapshot.
  - Stores snapshot path, size, and row counts.

## Sync

The periodic History DB sync loop is opt-in. It starts only when both
`MOSS_SESSION_HISTORY_STORE_ENABLED=1` and `MOSS_SESSION_DB_SYNC_ENABLED=1` are
set. `MOSS_DISABLE_BACKGROUND_TASKS=1` still disables all background tasks,
including this loop.

The interval defaults to 300 seconds and can be changed with
`MOSS_SESSION_DB_SYNC_INTERVAL`. Each sync updates metadata for all discovered
sessions, then backfills message history for at most 4 queued sessions with the
latest 1000 messages per session. Tune with `MOSS_SESSION_DB_MAX_HISTORY_SESSIONS`
and `MOSS_SESSION_DB_HISTORY_LIMIT`. Set `MOSS_SESSION_DB_HISTORY_LIMIT=0` to read
full per-session histories.

Manual endpoints:

- `GET /api/agent/history-store/status`
- `POST /api/agent/history-store/sync`

Restore helper skill:

- `skills/moss-history-restore`
- List sessions: `python3 skills/moss-history-restore/scripts/moss_history_restore.py --owner alice --list`
- Export handoff: `python3 skills/moss-history-restore/scripts/moss_history_restore.py --owner alice --session <session-id> --compact --out /tmp/moss_handoff.md`

Claude owner homes:

- MOSS-created Claude sessions use per-owner homes under `~/.moss/agent_homes/<owner-slug>/claude`.
- Discovery scans these homes in addition to `~/.claude`, so owner-scoped `sessions/*.json` and `projects/**/*.jsonl` are visible in the UI.
