# Ticket 024: Add goal.yaml for governed Python distribution lifecycle

- **ID**: ticket-024
- **Owner**: agent:antigravity
- **Status**: IN_PROGRESS
- **Workflow state**: PUBLICATION
- **Created**: 2026-12-03

## Goal and scope

Add `goal.yaml` in `dockuri/procache` declaring `governance.delivery.require_goal_a: true`,
`versioning.files` (`VERSION` and `pyproject.toml:version`), and `strategies.python`
publishing settings so `wellman check` (`wellmanifest/python` `PYTHON-GOAL-001/002`)
and `goal -a` pass cleanly.

SESSION_EXECUTION_AUTHORIZATION: The user requested continuation (`kontynuuj`)
for Python `goal -a` / `goal.yaml` rollout after `wellman#138`. This ticket
authorizes adding `goal.yaml`, running tests/governance checks, and requesting
protected CI / independent Validator publication; it is not trusted review or
merge approval.

## Acceptance criteria

- [x] AC-01: `goal.yaml` tracks `VERSION` and `pyproject.toml:version`, enables
  `governance.delivery.require_goal_a: true`, and configures `strategies.python`.
- [x] AC-02: `wellman check --standard wellmanifest/python --json` passes with
  `valid: true` (`0` errors, `0` warnings).
- [x] AC-03: Unit tests (`python -m pytest -q`) and `./project/governance-check.sh --base origin/main`
  pass cleanly.

## Tracking boundary

This directory contains the minimal reviewed intent. Optional participant prose
and raw command logs are not required delivery output.
