# Ticket 025: Ignore .venv and fix twine dist glob in goal.yaml

- **ID**: ticket-025
- **Owner**: agent:antigravity
- **Status**: IN_PROGRESS
- **Workflow state**: PUBLICATION
- **Created**: 2026-12-03

## Goal and scope

Add `.venv/` and `.goal_test_report.xml` to `.gitignore` so `goal -a --delivery-mode publish-only`
bootstrap does not dirty the source tree, and simplify `strategies.python.publish`
in `goal.yaml` to `dist/subactor_procache-{version}*` so `twine upload` never
fails on an unmatched hyphenated glob.

SESSION_EXECUTION_AUTHORIZATION: Continues the user's confirmed `goal -a`
publication workflow (`tak`) for `subactor-procache==0.1.0`. This ticket authorizes
the fix, verification, and requesting protected CI / Validator publication.

## Acceptance criteria

- [x] AC-01: `.gitignore` ignores `.venv/` and `.goal_test_report.xml`.
- [x] AC-02: `goal.yaml` `strategies.python.publish` uses `dist/subactor_procache-{version}*`.
- [x] AC-03: `wellman check --standard wellmanifest/python`, unit tests, and
  `./project/governance-check.sh --base origin/main` pass cleanly.

## Tracking boundary

This directory contains the minimal reviewed intent. Optional participant prose
and raw command logs are not required delivery output.
