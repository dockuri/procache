# procache

`procache` is a small provider-neutral cache for read-side API work.
It uses SQLite in WAL mode, coalesces concurrent loads for the same key, and
keeps mutations outside the cache path. The same database can be shared by
several agent processes.

The `CachedReadCommand` adapter currently covers safe `gh` reads, including
read-only GraphQL queries. Failed commands are returned to the caller but are
never cached. Cache keys include the command and the non-secret GitHub scope
(`GH_HOST`, `GH_REPO`, and `GH_CONFIG_DIR`); tokens are never persisted.

```python
from procache import CachedReadCommand, SQLiteResponseCache

runner = CachedReadCommand(
    SQLiteResponseCache("/var/cache/subactor/github.sqlite3", namespace="github"),
    ttl=15,
)
result = runner.run(["gh", "pr", "view", "136", "--json", "state"])
```

Install it with `pip install procache`. Versions up to 0.1.0 were published as
`subactor-procache`. Both packages contain the same `procache` module, so remove
the old one first: `pip uninstall subactor-procache && pip install procache`.

Mutating commands must continue to use the existing command runner directly.

When a provider returns a recognized rate-limit error, the cache records a
shared cooldown (60 seconds by default). Other processes using the same cache
namespace fail locally during that window instead of starting another request
storm. The PyGithub adapter is available as `CachedPyGithubRequester` for
libraries that delegate REST transport to PyGithub.
