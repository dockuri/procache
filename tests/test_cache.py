import gc
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import get_context

import pytest

from procache import ProviderCooldownError, SQLiteResponseCache, is_rate_limit_error


def test_connection_reuse_close_and_reopen(tmp_path, monkeypatch):
    import sqlite3
    original = sqlite3.connect
    opened = []
    def connect(*args, **kwargs):
        connection = original(*args, **kwargs)
        opened.append(connection)
        return connection
    monkeypatch.setattr(sqlite3, 'connect', connect)
    cache = SQLiteResponseCache(tmp_path / 'reused.sqlite3')
    cache.put('key', b'value', ttl=60)
    assert cache.get('key').value == b'value'
    assert len(opened) == 1
    cache.close()
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute('SELECT 1')
    assert cache.get('key').value == b'value'
    assert len(opened) == 2
    cache.close()
    cache.close()


def test_connection_context_closes_after_failure_and_preserves_default_durability(tmp_path):
    import sqlite3
    cache = SQLiteResponseCache(tmp_path / 'context.sqlite3')
    with pytest.raises(RuntimeError), cache:
        connection = cache._connect()
        assert connection.execute('PRAGMA synchronous').fetchone()[0] == 2
        raise RuntimeError('consumer failed')
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute('SELECT 1')
    cache.put('key', b'value', ttl=60)
    assert cache.get('key').value == b'value'
    cache.close()


def test_reused_connections_are_thread_local(tmp_path):
    cache = SQLiteResponseCache(tmp_path / 'threads.sqlite3')
    parent = cache._connect()
    observed = []
    def work():
        connection = cache._connect()
        assert connection is cache._connect()
        cache.put('worker', b'value', ttl=60)
        observed.append(connection)
        cache.close()
    worker = threading.Thread(target=work)
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert len(observed) == 1 and observed[0] is not parent
    assert cache._connect() is parent
    assert cache.get('worker').value == b'value'
    cache.close()


def _inherited_connection_worker(cache, inherited, results):
    connection = cache._connect()
    results.put((os.getpid(), connection is inherited, cache.get('key').value))
    cache.close()


def test_fork_refreshes_inherited_connection(tmp_path):
    cache = SQLiteResponseCache(tmp_path / 'fork.sqlite3')
    cache.put('key', b'value', ttl=60)
    inherited = cache._connect()
    context = get_context('fork')
    results = context.Queue()
    worker = context.Process(target=_inherited_connection_worker, args=(cache, inherited, results))
    worker.start()
    pid, reused, value = results.get(timeout=10)
    worker.join(timeout=10)
    assert worker.exitcode == 0 and pid != os.getpid()
    assert not reused and value == b'value'
    assert cache._connect() is inherited
    cache.close()


def test_completed_unique_reads_do_not_retain_synchronization_locks(tmp_path):
    cache = SQLiteResponseCache(tmp_path / 'bounded-locks.sqlite3')
    before = len(cache._locks)
    for index in range(100):
        assert cache.get_or_set(str(index), lambda: b'value', ttl=60)[0] == b'value'
    gc.collect()
    assert len(cache._locks) <= before


def test_handed_off_procache_alias_preserves_canonical_class():
    from procache import ProCache
    from procache.cache import ProCache as BackendAlias

    assert ProCache is SQLiteResponseCache
    assert BackendAlias is ProCache


def test_transient_busy_during_wal_setup_is_retried():
    import sqlite3
    class FirstOpen:
        calls = 0
        def execute(self, statement):
            assert statement == 'PRAGMA journal_mode=WAL'
            self.calls += 1
            if self.calls == 1:
                raise sqlite3.OperationalError('database is locked')
    connection = FirstOpen()
    SQLiteResponseCache._enable_wal(connection)
    assert connection.calls == 2


@pytest.mark.parametrize('message,timeout', [('database is locked', 0), ('disk I/O error', 30)])
def test_wal_setup_does_not_hide_persistent_lock_or_storage_errors(message, timeout):
    import sqlite3
    class Broken:
        calls = 0
        def execute(self, statement):
            self.calls += 1
            raise sqlite3.OperationalError(message)
    connection = Broken()
    with pytest.raises(sqlite3.OperationalError, match=message):
        SQLiteResponseCache._enable_wal(connection, timeout=timeout)
    assert connection.calls == 1


@pytest.mark.parametrize("message", [
    "no required checks reported on the 'ticket/030-distinguish-authority-denial-from-remote-rate-limiting' branch",
    "HTTP 404: repository acme/rate-limit-tools not found",
    "cannot open '/tmp/rate limit exceeded.log'",
    "missing https://example.test/secondary-limit and docs/abuse-detection.md",
    "HTTP 403: permission denied",
    "provider unavailable",
    "Issue 429 is missing",
])
def test_resource_names_and_ordinary_errors_are_not_throttling(message):
    assert not is_rate_limit_error(RuntimeError(message))


@pytest.mark.parametrize("message", [
    "HTTP 429 Too Many Requests",
    "gh: HTTP 403: API rate limit exceeded",
    "You have exceeded a secondary rate limit. Please wait.",
    "secondary limit; try again later",
    "You have triggered an abuse detection mechanism",
    "Requests are temporarily rate-limited",
    '{"message":"API rate limit exceeded"}',
])
def test_explicit_provider_throttling_diagnostics_are_preserved(message):
    assert is_rate_limit_error(RuntimeError(message))


@pytest.mark.parametrize("status,headers,expected", [
    (429, {}, True),
    (403, {"X-RateLimit-Remaining": "0"}, True),
    (403, {"Retry-After": "60"}, True),
    (403, {"X-RateLimit-Remaining": "100"}, False),
    (403, {}, False),
])
def test_structured_throttling_evidence_takes_precedence(status, headers, expected):
    error = RuntimeError("request denied")
    error.status_code = status
    error.headers = headers
    assert is_rate_limit_error(error) is expected


def test_cache_persists_and_expires(tmp_path):
    cache = SQLiteResponseCache(tmp_path / "cache.sqlite3", namespace="github")
    key = cache.key("GET", "/repos/acme/demo")
    assert cache.get(key) is None
    cache.put(key, b"payload", ttl=60)
    assert cache.get(key).value == b"payload"
    assert cache.prune(now=time.time() + 61) == 1
    assert cache.get(key) is None


def test_same_key_load_is_coalesced(tmp_path):
    cache = SQLiteResponseCache(tmp_path / "cache.sqlite3")
    calls = 0
    lock = threading.Lock()

    def loader():
        nonlocal calls
        with lock:
            calls += 1
        time.sleep(0.02)
        return b"ok"

    results = []
    threads = [threading.Thread(target=lambda: results.append(cache.get_or_set("k", loader, ttl=60))) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert calls == 1
    assert all(value == b"ok" for value, _ in results)


@pytest.mark.parametrize("separation", ["database", "namespace-key"])
def test_unrelated_records_load_while_another_loader_is_held(tmp_path, separation):
    if separation == "database":
        first = SQLiteResponseCache(tmp_path / "first.sqlite3", namespace="projects")
        second = SQLiteResponseCache(tmp_path / "second.sqlite3", namespace="projects")
        first_key = second_key = "catalog"
    else:
        first = SQLiteResponseCache(tmp_path / "shared.sqlite3", namespace="a:b")
        second = SQLiteResponseCache(tmp_path / "shared.sqlite3", namespace="a")
        first_key, second_key = "c", "b:c"
    entered = threading.Event()
    release = threading.Event()
    second_loaded = threading.Event()

    def load_first():
        entered.set()
        assert release.wait(timeout=10)
        return b"first"

    def load_second():
        second_loaded.set()
        return b"second"

    def run(cache, key, loader):
        try:
            return cache.get_or_set(key, loader, ttl=60)
        finally:
            cache.close()

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first_result = pool.submit(run, first, first_key, load_first)
            try:
                assert entered.wait(timeout=5)
                second_result = pool.submit(run, second, second_key, load_second)
                independent = second_loaded.wait(timeout=5)
            finally:
                release.set()
            results = [first_result.result(timeout=10), second_result.result(timeout=10)]
    finally:
        first.close()
        second.close()
    assert independent, "an unrelated cache record waited for the held loader"
    assert results == [(b"first", False), (b"second", False)]


def test_equivalent_database_paths_still_coalesce_between_instances(tmp_path):
    first = SQLiteResponseCache(tmp_path / "same.sqlite3")
    second = SQLiteResponseCache(tmp_path / "alias" / ".." / "same.sqlite3")
    calls = []
    started = threading.Barrier(2)

    def loader():
        calls.append("load")
        return b"shared"

    def run(cache):
        try:
            started.wait(timeout=5)
            return cache.get_or_set("record", loader, ttl=60)
        finally:
            cache.close()

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run, cache) for cache in (first, second)]
            results = [future.result(timeout=10) for future in futures]
    finally:
        first.close()
        second.close()
    assert calls == ["load"]
    assert sorted(results) == [(b"shared", False), (b"shared", True)]


def test_rate_limit_cooldown_is_shared_and_blocks_loader(tmp_path):
    cache = SQLiteResponseCache(tmp_path / "cache.sqlite3", namespace="github")
    calls = 0

    def loader():
        nonlocal calls
        calls += 1
        error = RuntimeError("HTTP 429 rate limit exceeded")
        error.status_code = 429
        raise error

    with pytest.raises(RuntimeError):
        cache.get_or_set(
            "read",
            loader,
            ttl=60,
            cooldown_key="provider",
            cooldown_seconds=60,
            is_rate_limit=lambda exc: getattr(exc, "status_code", None) == 429,
        )
    with pytest.raises(ProviderCooldownError):
        cache.get_or_set(
            "other-read",
            loader,
            ttl=60,
            cooldown_key="provider",
            is_rate_limit=lambda exc: getattr(exc, "status_code", None) == 429,
        )
    assert calls == 1


def _process_loader(path, ready, calls, result):
    cache = SQLiteResponseCache(path, namespace="processes")
    ready.wait()

    def loader():
        with calls.get_lock():
            calls.value += 1
        time.sleep(0.2)
        return b"shared"

    result.put(cache.get_or_set("same", loader, ttl=60))


def test_same_key_load_is_coalesced_across_processes(tmp_path):
    context = get_context("fork")
    ready = context.Barrier(2)
    calls = context.Value("i", 0)
    results = context.Queue()
    processes = [
        context.Process(target=_process_loader, args=(tmp_path / "cache.sqlite3", ready, calls, results))
        for _ in range(2)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(10)
    assert all(process.exitcode == 0 for process in processes)
    assert calls.value == 1
    assert sorted(results.get() for _ in processes) == [(b"shared", False), (b"shared", True)]


def test_injected_clock_controls_expiry_and_cooldown(tmp_path):
    moments = [1_000.0]
    cache = SQLiteResponseCache(
        tmp_path / "cache.sqlite3", namespace="github", clock=lambda: moments[0]
    )
    key = cache.key("GET", "/user")
    cache.put(key, b"payload", ttl=15)
    assert cache.get(key).value == b"payload"
    cache.cooldown("provider", ttl=60)
    assert cache.cooldown_remaining("provider") == pytest.approx(60.0)
    moments[0] += 16
    assert cache.get(key) is None
    assert cache.cooldown_remaining("provider") == pytest.approx(44.0)
    moments[0] += 45
    assert cache.cooldown_remaining("provider") == 0.0


def test_injected_clock_applies_to_get_or_set(tmp_path):
    moments = [2_000.0]
    calls = []

    def loader():
        calls.append(1)
        return b"value"

    first = SQLiteResponseCache(tmp_path / "cache.sqlite3", clock=lambda: moments[0])
    second = SQLiteResponseCache(tmp_path / "cache.sqlite3", clock=lambda: moments[0])
    assert first.get_or_set("k", loader, ttl=15) == (b"value", False)
    assert second.get_or_set("k", loader, ttl=15) == (b"value", True)
    moments[0] += 16
    assert second.get_or_set("k", loader, ttl=15) == (b"value", False)
    assert len(calls) == 2


def test_writes_retire_expired_reads_in_bounded_batches(tmp_path):
    moments = [3_000.0]
    cache = SQLiteResponseCache(tmp_path / "cache.sqlite3", namespace="github", clock=lambda: moments[0])
    other = SQLiteResponseCache(tmp_path / "cache.sqlite3", namespace="other", clock=lambda: moments[0])
    for i in range(cache.PRUNE_BATCH + 10):
        cache.put(f"old{i}", b"x", ttl=5)
    other.put("theirs", b"y", ttl=5)
    cache.put("live", b"z", ttl=600)
    moments[0] += 10

    def rows(namespace):
        with cache._connect() as db:
            return db.execute("SELECT count(*) FROM responses WHERE namespace=?", (namespace,)).fetchone()[0]

    def writer():
        return SQLiteResponseCache(cache.path, namespace="github", clock=lambda: moments[0])

    first = writer()
    first.put("new", b"n", ttl=60)
    assert rows("github") == 10 + 2
    for i in range(first.PRUNE_EVERY - 1):
        first.put(f"between{i}", b"n", ttl=60)
    assert rows("github") == 10 + 2 + first.PRUNE_EVERY - 1
    first.put("pruning", b"n", ttl=60)
    assert rows("github") == 2 + first.PRUNE_EVERY
    assert cache.get("live").value == b"z"
    assert rows("other") == 1


def test_waiter_does_not_take_the_write_lock_while_a_flight_is_active(tmp_path, monkeypatch):
    cache = SQLiteResponseCache(tmp_path / "cache.sqlite3")
    assert cache._claim_flight("k", "other-process")
    claims = []
    original = cache._claim_flight
    monkeypatch.setattr(cache, "_claim_flight", lambda key, owner: claims.append(key) or original(key, owner))
    threading.Timer(0.4, lambda: (cache.put("k", b"loaded", ttl=60), cache._release_flight("k", "other-process"))).start()
    assert cache.get_or_set("k", lambda: b"own", ttl=60) == (b"loaded", True)
    assert claims == []


def test_stale_flight_is_reclaimed_by_the_next_waiter(tmp_path):
    moments = [4_000.0]
    cache = SQLiteResponseCache(tmp_path / "cache.sqlite3", clock=lambda: moments[0])
    assert cache._claim_flight("k", "crashed-process")
    moments[0] += 121
    assert cache.get_or_set("k", lambda: b"fresh", ttl=60) == (b"fresh", False)


def test_concurrent_distinct_writes_across_aliased_instances_succeed(tmp_path):
    db_path = tmp_path / "concurrent.sqlite3"
    alias_path = tmp_path / "sub" / ".." / "concurrent.sqlite3"
    first = SQLiteResponseCache(db_path, namespace="github")
    second = SQLiteResponseCache(alias_path, namespace="github")
    assert first._write_lock() is second._write_lock()

    workers = 16
    writes_per_worker = 12
    barrier = threading.Barrier(workers)

    def run(worker_id: int) -> None:
        cache = first if worker_id % 2 == 0 else second
        try:
            barrier.wait(timeout=5)
            for step in range(writes_per_worker):
                key = f"worker-{worker_id}-step-{step}"
                payload = f"value-{worker_id}-{step}".encode()
                value, hit = cache.get_or_set(key, lambda p=payload: p, ttl=60)
                assert value == payload and not hit
                assert cache.get(key).value == payload
        finally:
            cache.close()

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(run, worker_id) for worker_id in range(workers)]
            for future in futures:
                future.result(timeout=15)
    finally:
        first.close()
        second.close()

    assert first._writes + second._writes == workers * writes_per_worker


def test_transient_locked_errors_are_retried_and_non_lock_errors_fail_fast(tmp_path, monkeypatch):
    import sqlite3

    cache = SQLiteResponseCache(tmp_path / "retry.sqlite3", namespace="github")
    monkeypatch.setattr(cache, "MAX_RETRY_INTERVAL", 0.005)
    original_execute_in_db = cache._execute_in_db

    attempts = 0

    def flaky_execute(action):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise sqlite3.OperationalError("database is locked")
        return original_execute_in_db(action)

    monkeypatch.setattr(cache, "_execute_in_db", flaky_execute)
    assert cache._claim_flight("flight-key", "owner-1")
    assert attempts == 3

    attempts = 0
    cache.put("stored-key", b"payload", ttl=60)
    assert attempts == 3

    attempts = 0
    assert cache.get("stored-key").value == b"payload"
    assert attempts == 3

    monkeypatch.setattr(cache, "SQLITE_TIMEOUT", 0.02)
    persistent_attempts = 0

    def always_locked(action):
        nonlocal persistent_attempts
        persistent_attempts += 1
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cache, "_execute_in_db", always_locked)
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        cache._claim_flight("blocked-key", "owner-2")
    assert persistent_attempts >= 2

    storage_attempts = 0

    def storage_failure(action):
        nonlocal storage_attempts
        storage_attempts += 1
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(cache, "_execute_in_db", storage_failure)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        cache.put("broken-key", b"value", ttl=60)
    assert storage_attempts == 1
    cache.close()


def test_write_recovers_after_external_connection_releases_immediate_lock(tmp_path, monkeypatch):
    import sqlite3

    cache = SQLiteResponseCache(tmp_path / "external-lock.sqlite3", namespace="github")
    monkeypatch.setattr(cache, "SQLITE_TIMEOUT", 2.0)
    locked = threading.Event()
    errors: list[BaseException] = []

    def hold_lock() -> None:
        external = sqlite3.connect(cache.path, isolation_level=None)
        try:
            external.execute("BEGIN IMMEDIATE")
            locked.set()
            time.sleep(0.06)
            external.execute("COMMIT")
        except BaseException as exc:
            errors.append(exc)
            locked.set()
        finally:
            external.close()

    locker = threading.Thread(target=hold_lock)
    locker.start()
    try:
        assert locked.wait(timeout=5)
        assert cache._claim_flight("shared-key", "owner-a")
        cache.put("shared-key", b"after-lock", ttl=60)
        assert cache.get("shared-key").value == b"after-lock"
    finally:
        locker.join(timeout=5)
        cache._release_flight("shared-key", "owner-a")
        cache.close()
    assert not errors


@pytest.mark.parametrize("message", [
    "GitHub discovery incomplete: RATE_LIMIT",
    '{"errors":[{"type":"RATE_LIMIT"}]}',
    "github_rate_limit",
    "rate_limit_exceeded",
])
def test_underscore_rate_limit_tokens_are_detected(message):
    assert is_rate_limit_error(RuntimeError(message))


def test_shared_quota_gate_enforces_reserves_and_resets_across_namespaces(tmp_path):
    now = [1000.0]
    db_path = tmp_path / "shared-quota.sqlite3"
    writer = SQLiteResponseCache(db_path, namespace="fleet-pr-sweep", clock=lambda: now[0])
    observer = SQLiteResponseCache(db_path, namespace="autonom", clock=lambda: now[0])
    try:
        initial = observer.quota_status("github.com:default", "graphql", min_remaining=1500)
        assert initial == {
            "allowed": True,
            "remaining": None,
            "limit": None,
            "reset_at": None,
            "retry_after": 0.0,
            "reason": "unknown",
        }

        writer.record_quota(
            "github.com:default",
            "graphql",
            remaining=800,
            reset_at=1600.0,
            limit_value=5000,
        )
        obs_blocked = observer.quota_status("github.com:default", "graphql", min_remaining=1500)
        assert obs_blocked["allowed"] is False
        assert obs_blocked["reason"] == "quota_reserve_low"
        assert obs_blocked["retry_after"] == pytest.approx(600.0)

        delivery_ok = observer.quota_status("github.com:default", "graphql", min_remaining=400)
        assert delivery_ok["allowed"] is True
        assert delivery_ok["reason"] == "ok"

        writer.record_quota(
            "github.com:default",
            "graphql",
            remaining=2000,
            reset_at=1600.0,
            secondary_until=1120.0,
        )
        sec_blocked = observer.quota_status("github.com:default", "graphql", min_remaining=400)
        assert sec_blocked["allowed"] is False
        assert sec_blocked["reason"] == "secondary_rate_limit"
        assert sec_blocked["retry_after"] == pytest.approx(120.0)

        # Updating core remaining must not clear an active future secondary_until.
        writer.record_quota("github.com:default", "graphql", remaining=2000, reset_at=1600.0)
        assert observer.quota_status("github.com:default", "graphql", min_remaining=400)["allowed"] is False

        now[0] = 1130.0
        writer.record_quota("github.com:default", "graphql", remaining=0, reset_at=1600.0)
        exhausted = observer.quota_status("github.com:default", "graphql", min_remaining=0)
        assert exhausted["allowed"] is False
        assert exhausted["reason"] == "quota_exhausted"

        now[0] = 1600.0
        reset_ok = observer.quota_status("github.com:default", "graphql", min_remaining=1500)
        assert reset_ok["allowed"] is True
        assert reset_ok["reason"] == "window_reset"
        assert reset_ok["retry_after"] == 0.0
    finally:
        writer.close()
        observer.close()


def test_dead_worker_thread_connections_are_reaped(tmp_path, monkeypatch):
    import sqlite3

    original = sqlite3.connect
    opened = []

    def connect(*args, **kwargs):
        connection = original(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", connect)
    cache = SQLiteResponseCache(tmp_path / "reap-dead.sqlite3")
    cache.put("k", b"v", ttl=60)
    cache.close()
    opened.clear()

    for _ in range(12):
        worker = threading.Thread(target=lambda: cache.get("k"))
        worker.start()
        worker.join(timeout=10)
        assert not worker.is_alive()

    # Trigger reaping from a fresh thread without workers calling cache.close().
    reaper = threading.Thread(target=lambda: assert_value(cache.get("k")))
    reaper.start()
    reaper.join(timeout=10)
    assert not reaper.is_alive()

    assert len(opened) >= 1
    for connection in opened[:-1]:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")
    cache.close()
    assert len(cache._thread_conns) == 0


def assert_value(entry):
    assert entry is not None and entry.value == b"v"


def test_close_all_closes_tracked_connections(tmp_path):
    import sqlite3

    cache = SQLiteResponseCache(tmp_path / "close-all.sqlite3")
    cache.put("k", b"v", ttl=60)
    parent = cache._connect()
    ready = threading.Event()
    release = threading.Event()
    observed = []

    def worker():
        observed.append(cache._connect())
        ready.set()
        release.wait(timeout=10)

    thread = threading.Thread(target=worker)
    thread.start()
    assert ready.wait(timeout=10)

    cache.close_all()
    release.set()
    thread.join(timeout=10)
    assert not thread.is_alive()

    with pytest.raises(sqlite3.ProgrammingError):
        parent.execute("SELECT 1")
    assert len(observed) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        observed[0].execute("SELECT 1")
    assert len(cache._thread_conns) == 0
    assert cache.get("k").value == b"v"
    cache.close_all()
