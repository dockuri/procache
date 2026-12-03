# Ticket 022: Serialize SQLite writes and retry transient lock contention

- **ID**: ticket-022
- **Owner**: unresolved:human
- **Status**: IN_PROGRESS
- **Workflow state**: EDIT
- **Created**: 2026-12-03

## Goal and scope

To be completed from human-owned input.

Proposed by the agent (pending owner approval): under concurrent multi-thread and
multi-process access on `~/.cache/subactor/github.sqlite3`,
`SQLiteResponseCache._claim_flight` and concurrent writes can raise
`sqlite3.OperationalError: database is locked` during WAL contention or
`SQLITE_BUSY` bursts despite `busy_timeout=30000`.

- `src/procache/cache.py`: serialize intra-process SQLite writes per process and
  resolved database path (`_write_locks`), close query/statement cursors cleanly,
  and share bounded jittered retry handling (`_retry_locked`) across schema
  initialization, WAL setup, reads, and writes for transient SQLite lock
  errors while letting storage/timeout errors fail loudly.
- `tests/test_cache.py`: verify concurrent multi-thread distinct writes across
  aliased instances, retry/re-raise bounds for transient vs persistent/storage
  errors, and recovery after an external `BEGIN IMMEDIATE` writer commits.

## Acceptance criteria

- [ ] AC-01: Scope is approved by a human owner.
- [ ] AC-02: Concurrent in-process writes to the same SQLite database path are
      serialized without breaking independent singleflight loads.
- [ ] AC-03: Transient SQLite lock errors are retried within the configured
      timeout while non-lock storage errors fail immediately.

## Tracking boundary

This directory contains the minimal reviewed intent. Optional participant prose
and raw command logs are not required delivery output.
