# Ticket 035: Add PyPI ownership metadata and bump procache to 0.2.1

- **ID**: ticket-035
- **Owner**: agent:antigravity
- **Status**: IN_PROGRESS
- **Workflow state**: EDIT
- **Created**: 2026-12-26

## Goal and scope

Add `[project].authors` (`Tom Sapletta <tom@sapletta.com>`) and `[project.urls]` (`Homepage`, `Repository`, `Issues` pointing to `https://github.com/dockuri/procache`) to `pyproject.toml`, and bump `VERSION` + `pyproject.toml` from `0.2.0` to `0.2.1` without modifying runtime cache behavior or overwriting `procache 0.2.0`. Closes the `r6.10` import-ownership metadata gap.

## Acceptance criteria

- [x] AC-01: `VERSION` and `pyproject.toml` declare `0.2.1`, with explicit `authors` and `[project.urls]`.
- [x] AC-02: `procache-0.2.1-py3-none-any.whl` and `procache-0.2.1.tar.gz` pass `twine check`, `pytest` (`249 passed, 1 skipped in 4.39s`), and publish cleanly to PyPI with live author/URL metadata.
- [x] AC-03: `./project/governance-check.sh` reports `GOV-PASS`.

## Verification evidence

- `procache-0.2.1-py3-none-any.whl` SHA-256: `cbe844b043cb0044251da0ea4b9809e2071dcfcb7b02e9d4f27176d0a4e2f64d`
- `procache-0.2.1.tar.gz` SHA-256: `62a7f37cb08405674e1ee31489fd3bacc411e20df05961b8e7f8d56e3df8b805`
- Isolated CPython 3.13.12 wheel install: `dist: 0.2.1 Tom Sapletta <tom@sapletta.com> ['Homepage, https://github.com/dockuri/procache', 'Repository, https://github.com/dockuri/procache', 'Issues, https://github.com/dockuri/procache/issues']`
- Published URL: `https://pypi.org/project/procache/0.2.1/`
