# Ticket 036: Reap dead thread SQLite connections in SQLiteResponseCache

- **ID**: ticket-036
- **Owner**: agent:antigravity
- **Status**: IN_PROGRESS
- **Workflow state**: EDIT
- **Created**: 2026-12-29

## Goal and scope

Fix ephemeral-thread SQLite file descriptor leaks in `SQLiteResponseCache` (`src/procache/cache.py`), observed in live `heyasa.service` where `$XDG_CACHE_HOME/subactor/github.sqlite3` FDs grew continuously (34 → 42 in ~60s) across `ThreadingHTTPServer` / worker threads that exited without calling `cache.close()`.

Changes:
- Track per-thread SQLite connections using `weakref.ref(threading.current_thread())` plus owning PID under a lightweight `_conn_lock`.
- Open SQLite connections with `check_same_thread=False` so confirmed-dead threads' connections can be closed safely from another thread while live threads keep strict thread-local reuse via `self._local`.
- Add `_reap_dead_connections(force=False)` to close exited threads' connections (and drop inherited connections across `fork()` without closing the parent's FD).
- Call `_reap_dead_connections` on new connection open, throttled (5s) on live-thread fast path when >1 connection is tracked, and on `close()`.
- Add `close_all()` to close all tracked connections belonging to the current PID.
- Add regression tests in `tests/test_cache.py`.

## Acceptance criteria

- [x] AC-01: Dead worker threads that exit without calling `cache.close()` have their SQLite connections deterministically closed and removed from `_thread_conns`.
- [x] AC-02: `close_all()` closes all tracked connections for the current PID and allows subsequent clean reopen.
- [x] AC-03: Existing thread-local reuse, close/reopen, and fork-refresh tests pass unchanged (`252 passed in 4.28s`).
- [x] AC-04: `./project/governance-check.sh` reports `GOV-PASS` and `wellman check` reports 0 errors.

## Verification evidence

- `PYTHONPATH=src python -m pytest -q`: `252 passed in 4.28s`
- `./project/governance-check.sh`: `GOV-PASS: passed (0 errors, 0 warnings)`
- `wellman check --root ...`: `Summary: 0 error(s), 3 warning(s)` (only unrelated pre-existing environment/dirty-tree warnings before commit)
