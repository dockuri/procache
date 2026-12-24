# Error Catalog — dockuri/procache

Consumer error catalog required by the `wellmanifest/logs` standard for `dockuri/procache`.

## Operational Error Surface

Operational error handling across `src/procache/` (`cache.py`, `commands.py`, `http.py`, `pygithub.py`, `urtlog_bridge.py`) covers shared provider rate-limit cooldowns, bounded SQLite WAL lock contention retries, and direct pass-through of uncached failed command/HTTP responses and standard Python exceptions rather than custom `PROCACHE-*` error codes.

## Emitted Structured Error Codes

| Code | Runbook | Summary |
| --- | --- | --- |

## Runbook Registration Rule

Per `wellmanifest/logs`, whenever `src/procache/` introduces a custom structured error code `{CODE}`, register it in the table above with a corresponding `errors/{CODE}.md` runbook.
