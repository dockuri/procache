# Ticket 029: Share cross-namespace quota gate in CachedReadCommand and preserve cache hits during cooldown

- **ID**: ticket-029
- **Owner**: agent:antigravity
- **Status**: IN_PROGRESS
- **Workflow state**: EDIT
- **Created**: 2026-12-21

## Goal and scope

Wire `CachedReadCommand` in `src/procache/commands.py` into the shared cross-namespace
`quota_states` table in `SQLiteResponseCache` (`ticket-028`), record `core`/`graphql`/`search`
budgets after rate-limit probes, support `min_remaining` reserve thresholds, and serve
fresh local cache hits before checking cooldown/quota gates.

## Acceptance criteria

- [x] AC-01: `CachedReadCommand` accepts optional `min_remaining >= 0`, serves fresh local cache hits during active cooldown/exhaustion, and checks `quota_status()` before executing reads.
- [x] AC-02: `_cooldown_until_reset()` records observed `core`/`graphql`/`search` quota states (and bounded fallback on failed probe) into `quota_states` so other namespaces sharing the SQLite file back off cleanly.
- [x] AC-03: `pytest -q tests` passes with new cross-namespace, multi-family, reserve, and cache-hit-during-cooldown tests in `tests/test_commands.py`.
- [x] AC-04: `./project/governance-check.sh` passes with 0 errors and `wellman check` adds no new errors over `main`.

## Tracking boundary

This directory contains the minimal reviewed intent. Optional participant prose
and raw command logs are not required delivery output.
