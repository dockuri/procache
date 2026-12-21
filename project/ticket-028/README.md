# Ticket 028: Fix GraphQL RATE_LIMIT detection and add shared cross-process quota gate

- **ID**: ticket-028
- **Owner**: agent:antigravity
- **Status**: IN_PROGRESS
- **Workflow state**: EDIT
- **Created**: 2026-12-21

## Goal and scope

Recognize underscore-formatted GraphQL `RATE_LIMIT` / `github_rate_limit` diagnostics
in `is_rate_limit_error()` without false positives on branch/repo names, and add
a cross-namespace SQLite quota gate (`quota_states`, `record_quota`, `quota_status`)
in `SQLiteResponseCache` so processes sharing one cache database enforce reserve
thresholds and reset windows consistently.

## Acceptance criteria

- [x] AC-01: `is_rate_limit_error` matches GraphQL `RATE_LIMIT` and `github_rate_limit`/`rate_limit_exceeded` tokens while preserving all negative test cases.
- [x] AC-02: `SQLiteResponseCache` persists cross-namespace `(credential_key, resource)` quota states and exposes `record_quota()` and `quota_status()`.
- [x] AC-03: `pytest -q tests` passes with new unit coverage in `tests/test_cache.py`.
- [x] AC-04: `./project/governance-check.sh` passes with 0 errors and `wellman check` adds no new errors relative to `main` (pre-existing `GOV-DOCS-INDEX-MISSING` / `GOV-LOGS-MISSING` / `GOV-PLANFILE-SYNC-002` baseline untouched).

## Tracking boundary

This directory contains the minimal reviewed intent. Optional participant prose
and raw command logs are not required delivery output.
