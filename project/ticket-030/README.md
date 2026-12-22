# Ticket 030: Release the shared quota gate as 0.2.0

- **ID**: ticket-030
- **Owner**: unresolved:human
- **Status**: IN_PROGRESS
- **Workflow state**: EDIT
- **Created**: 2026-12-22

## Goal and scope

PyPI 0.1.0 (2026-12-03) lacks the shared quota gate added on 2026-12-21, but the
repository still calls itself 0.1.0. Give the current code its own version (issue #34).

## Acceptance criteria

- [x] AC-01: `VERSION` and `pyproject.toml` say 0.2.0, and a wheel built from this branch contains `record_quota`.

## Tracking boundary

This directory contains the minimal reviewed intent. Optional participant prose
and raw command logs are not required delivery output.
