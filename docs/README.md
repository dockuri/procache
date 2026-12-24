# Documentation Index — dockuri/procache

Central documentation index conforming to the `wellmanifest/docs` standard for `dockuri/procache`.

## Architecture & Modules (`src/procache/`)

| Module | Responsibility |
| --- | --- |
| `src/procache/cache.py` | `SQLiteResponseCache` in WAL mode with single-flight coalescing and shared cooldown windows |
| `src/procache/commands.py` | `CachedReadCommand` adapter for read-only CLI calls (`gh` reads and GraphQL queries) |
| `src/procache/http.py` | HTTP read-side cache with ETag revalidation and explicit cache boundaries |
| `src/procache/pygithub.py` | `CachedPyGithubRequester` read adapter for PyGithub REST clients |
| `src/procache/urtlog_bridge.py` | Optional `uritime`/`urtlog` observation bridge (non-fatal when unconfigured) |

## Repository References

- [Project README](../README.md)
- [Changelog](../CHANGELOG.md)
- [Consumer Error Catalog](../errors/README.md)
- [Backlog / TODO](../TODO.md)
