from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, TypeVar
from weakref import WeakValueDictionary, ref

T = TypeVar("T")


@dataclass(frozen=True)
class CacheEntry:
    key: str
    value: bytes
    expires_at: float
    etag: str | None = None


class ProviderCooldownError(RuntimeError):
    """Raised while a provider rate-limit cooldown is active."""

    def __init__(self, provider: str, remaining: float) -> None:
        self.provider = provider
        self.remaining = max(0.0, remaining)
        super().__init__(f"provider {provider!r} is cooling down for {self.remaining:.1f}s")


def is_rate_limit_error(error: Exception) -> bool:
    """Recognize common 429/secondary-limit provider errors without dependencies."""
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(error, "status", None)
    if status is None:
        status = getattr(error, "code", None)
    message = str(error).lower()
    if status == 429 or re.search(r"\bhttp(?:/\d(?:\.\d)?)?[ :]+429\b", message):
        return True
    headers = getattr(error, "headers", None)
    headers = {str(k).lower(): str(v) for k, v in headers.items()} if isinstance(headers, dict) else {}
    if status == 403 and (headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers):
        return True
    # CLI stderr can contain branch names, paths and URLs. Those identifiers
    # are not provider evidence, even when named rate-limit or similar.
    message = re.sub(r"(['\"`])(?:\.{0,2}/|[\w.-]+/|https?://)[^\r\n]*?\1", " ", message)
    message = re.sub(r"(?<!\w)(?:https?://|(?:[\w.-]+/)+)\S+", " ", message)
    diagnostics = (
        r"\brate[ _-]limits?\s+(?:exceeded|exhausted|reached)\b",
        r"\b(?:exceeded|hit|reached|triggered)\s+(?:(?:an?|the|your|api|secondary)\s+){0,4}rate[ -]limits?\b",
        r"\bsecondary[ -](?:rate[ -])?limit\b",
        r"\babuse detection mechanism\b",
        r"\brate-limited\b|\btoo many requests\b",
        r"^\s*(?:error[: ]+)?(?:api )?rate[ -]limit[.!]?\s*$",
        r"(?:^|[:;\s(\[{,\"'])(?:(?:api|github)[ _-])?rate_limit(?:_exceeded)?(?:$|[:;,\s)\]}!\"'])",
    )
    return any(re.search(pattern, message) for pattern in diagnostics)


class SQLiteResponseCache:
    """A bounded persistent cache for provider reads.

    The cache is deliberately blind to provider payloads. Callers choose the
    stable key and TTL, while mutations never enter this class. SQLite WAL and
    a per-key process lock make concurrent agent processes converge on one
    value instead of issuing a request storm.
    """

    # The first write of each instance and every PRUNE_EVERY-th after it
    # retires up to PRUNE_BATCH expired rows: on average four per write, which
    # outpaces insertion so the file stops growing, while the write lock and
    # the per-write cost stay small.
    PRUNE_BATCH = 64
    PRUNE_EVERY = 16
    # Longest pause between checks while another process loads the same key.
    MAX_WAIT_INTERVAL = 0.5
    SQLITE_TIMEOUT = 30.0
    MAX_RETRY_INTERVAL = 0.05
    _LOCKED_ERRORS = frozenset({
        "database is locked",
        "database table is locked",
        "database schema is locked",
    })

    _locks: ClassVar[WeakValueDictionary[str, threading.Lock]] = WeakValueDictionary()
    _locks_guard = threading.Lock()
    _write_locks: ClassVar[WeakValueDictionary[str, threading.Lock]] = WeakValueDictionary()
    _write_locks_guard = threading.Lock()

    def __init__(
        self,
        path: str | Path,
        *,
        namespace: str = "default",
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.path = Path(path)
        self.namespace = namespace
        self._clock = time.time if clock is None else clock
        self._writes = 0
        self._local = threading.local()
        self._conn_lock = threading.Lock()
        self._thread_conns: dict[int, tuple[ref[threading.Thread], int, sqlite3.Connection]] = {}
        self._last_reap = 0.0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._resolved_path = str(self.path.resolve())
        self._cached_write_lock: threading.Lock | None = None
        self._write_lock_pid: int | None = None
        self._run_write(self._ensure_schema)

    @staticmethod
    def _ensure_schema(db: sqlite3.Connection) -> None:
        for statement in (
            """
                CREATE TABLE IF NOT EXISTS responses (
                    namespace TEXT NOT NULL,
                    cache_key TEXT NOT NULL,
                    value BLOB NOT NULL,
                    expires_at REAL NOT NULL,
                    etag TEXT,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (namespace, cache_key)
                )
            """,
            "CREATE INDEX IF NOT EXISTS responses_expiry ON responses(expires_at)",
            """
                CREATE TABLE IF NOT EXISTS flights (
                    namespace TEXT NOT NULL,
                    cache_key TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    PRIMARY KEY (namespace, cache_key)
                )
            """,
            """
                CREATE TABLE IF NOT EXISTS cooldowns (
                    namespace TEXT NOT NULL,
                    cooldown_key TEXT NOT NULL,
                    until_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (namespace, cooldown_key)
                )
            """,
            """
                CREATE TABLE IF NOT EXISTS quota_states (
                    credential_key TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    remaining INTEGER NOT NULL,
                    limit_value INTEGER NOT NULL,
                    reset_at REAL NOT NULL,
                    secondary_until REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (credential_key, resource)
                )
            """,
        ):
            with closing(db.execute(statement)):
                pass

    @classmethod
    def _is_locked_error(cls, error: sqlite3.OperationalError) -> bool:
        return str(error).strip().lower() in cls._LOCKED_ERRORS

    @classmethod
    def _retry_locked(
        cls,
        operation: Callable[[], T],
        *,
        timeout: float | None = None,
        max_interval: float | None = None,
    ) -> T:
        limit = cls.SQLITE_TIMEOUT if timeout is None else timeout
        cap = cls.MAX_RETRY_INTERVAL if max_interval is None else max_interval
        deadline = time.monotonic() + limit
        delay = 0.005
        while True:
            try:
                return operation()
            except sqlite3.OperationalError as error:
                remaining = deadline - time.monotonic()
                if not cls._is_locked_error(error) or remaining <= 0:
                    raise
                # Jittered backoff spreads waking callers after WAL or busy-lock contention.
                step = min(delay, remaining)
                time.sleep(step * (0.5 + 0.5 * random.random()))
                delay = min(delay * 1.5, cap)

    def _reap_dead_connections(self, *, force: bool = False) -> int:
        pid = os.getpid()
        now = time.monotonic()
        if not force and (len(self._thread_conns) <= 1 or now - self._last_reap < 5.0):
            return 0
        to_close: list[sqlite3.Connection] = []
        with self._conn_lock:
            if not force and (len(self._thread_conns) <= 1 or now - self._last_reap < 5.0):
                return 0
            self._last_reap = now
            for tid, (thread_ref, conn_pid, conn) in list(self._thread_conns.items()):
                if conn_pid != pid:
                    self._thread_conns.pop(tid, None)
                    continue
                thread = thread_ref()
                if thread is None or not thread.is_alive():
                    self._thread_conns.pop(tid, None)
                    to_close.append(conn)
        closed = 0
        for conn in to_close:
            try:
                conn.close()
                closed += 1
            except sqlite3.Error:
                pass
        return closed

    def _connect(self) -> sqlite3.Connection:
        pid = os.getpid()
        db = getattr(self._local, "connection", None)
        if db is not None and getattr(self._local, "pid", None) == pid:
            if len(self._thread_conns) > 1:
                self._reap_dead_connections(force=False)
            return db
        self._reap_dead_connections(force=True)
        timeout = self.SQLITE_TIMEOUT
        db = sqlite3.connect(
            self.path,
            timeout=timeout,
            isolation_level="IMMEDIATE",
            check_same_thread=False,
        )
        try:
            db.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
            self._enable_wal(db, timeout=timeout)
        except BaseException:
            db.close()
            raise
        self._local.connection = db
        self._local.pid = pid
        tid = threading.get_ident()
        stale: sqlite3.Connection | None = None
        with self._conn_lock:
            prev = self._thread_conns.get(tid)
            if prev is not None and prev[1] == pid and prev[2] is not db:
                stale = prev[2]
            self._thread_conns[tid] = (ref(threading.current_thread()), pid, db)
        if stale is not None:
            try:
                stale.close()
            except sqlite3.Error:
                pass
        return db

    @classmethod
    def _enable_wal(cls, db: sqlite3.Connection, *, timeout: float | None = None) -> None:
        # Concurrent first open can return SQLITE_BUSY from the mode change
        # without honoring busy_timeout. Keep retries within the same bound.
        cls._retry_locked(lambda: db.execute("PRAGMA journal_mode=WAL"), timeout=timeout)

    def close(self) -> None:
        """Close this instance's connection in the current thread and reap dead threads."""
        db = getattr(self._local, "connection", None)
        self._local.connection = None
        self._local.pid = None
        if db is not None:
            tid = threading.get_ident()
            with self._conn_lock:
                entry = self._thread_conns.get(tid)
                if entry is not None and entry[2] is db:
                    self._thread_conns.pop(tid, None)
            db.close()
        self._reap_dead_connections(force=True)

    def close_all(self) -> None:
        """Close all tracked SQLite connections belonging to the current process."""
        pid = os.getpid()
        self._local.connection = None
        self._local.pid = None
        to_close: list[sqlite3.Connection] = []
        with self._conn_lock:
            for tid, (_thread_ref, conn_pid, conn) in list(self._thread_conns.items()):
                self._thread_conns.pop(tid, None)
                if conn_pid == pid:
                    to_close.append(conn)
        for conn in to_close:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    @staticmethod
    def _named_lock(
        pool: WeakValueDictionary[str, threading.Lock],
        guard: threading.Lock,
        key: str,
    ) -> threading.Lock:
        with guard:
            return pool.setdefault(key, threading.Lock())

    @classmethod
    def _lock_for(cls, key: str) -> threading.Lock:
        # Holders and waiters retain strong references. Completed one-use keys
        # disappear once nobody can still acquire that lock.
        return cls._named_lock(cls._locks, cls._locks_guard, key)

    def _write_lock(self) -> threading.Lock:
        pid = os.getpid()
        lock = self._cached_write_lock
        if lock is None or self._write_lock_pid != pid:
            lock = self._named_lock(
                self._write_locks,
                self._write_locks_guard,
                f"{pid}:{self._resolved_path}",
            )
            self._cached_write_lock = lock
            self._write_lock_pid = pid
        return lock

    def _execute_in_db(self, action: Callable[[sqlite3.Connection], T]) -> T:
        with self._connect() as db:
            return action(db)

    def _run_read(self, action: Callable[[sqlite3.Connection], T]) -> T:
        return self._retry_locked(
            lambda: self._execute_in_db(action),
            timeout=self.SQLITE_TIMEOUT,
            max_interval=self.MAX_RETRY_INTERVAL,
        )

    def _run_write(
        self,
        action: Callable[[sqlite3.Connection], T],
        *,
        on_commit: Callable[[], None] | None = None,
    ) -> T:
        with self._write_lock():
            result = self._retry_locked(
                lambda: self._execute_in_db(action),
                timeout=self.SQLITE_TIMEOUT,
                max_interval=self.MAX_RETRY_INTERVAL,
            )
            if on_commit is not None:
                on_commit()
            return result

    @staticmethod
    def _fetchone(
        db: sqlite3.Connection,
        sql: str,
        params: tuple[object, ...],
    ) -> tuple[object, ...] | None:
        with closing(db.execute(sql, params)) as cursor:
            return cursor.fetchone()

    @staticmethod
    def _execute(
        db: sqlite3.Connection,
        sql: str,
        params: tuple[object, ...],
    ) -> int:
        with closing(db.execute(sql, params)) as cursor:
            return int(cursor.rowcount)

    @staticmethod
    def key(*parts: object) -> str:
        encoded = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(encoded.encode()).hexdigest()

    def get(self, key: str, *, now: float | None = None) -> CacheEntry | None:
        moment = self._clock() if now is None else now
        row = self._run_read(
            lambda db: self._fetchone(
                db,
                "SELECT cache_key, value, expires_at, etag FROM responses "
                "WHERE namespace=? AND cache_key=? AND expires_at>?",
                (self.namespace, key, moment),
            )
        )
        if row is None:
            return None
        return CacheEntry(key=str(row[0]), value=bytes(row[1]), expires_at=float(row[2]), etag=row[3])

    def put(self, key: str, value: bytes, *, ttl: float, etag: str | None = None) -> CacheEntry:
        if ttl <= 0:
            raise ValueError("cache TTL must be positive")
        now = self._clock()
        expires_at = now + ttl

        def write(db: sqlite3.Connection) -> None:
            self._execute(
                db,
                "INSERT OR REPLACE INTO responses(namespace,cache_key,value,expires_at,etag,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (self.namespace, key, sqlite3.Binary(value), expires_at, etag, now),
            )
            # Nothing else removes expired reads, so writes retire a bounded
            # batch inside the transaction they already hold.
            if self._writes % self.PRUNE_EVERY == 0:
                self._execute(
                    db,
                    "DELETE FROM responses WHERE rowid IN (SELECT rowid FROM responses "
                    "WHERE namespace=? AND expires_at<=? LIMIT ?)",
                    (self.namespace, now, self.PRUNE_BATCH),
                )
                self._execute(db, "DELETE FROM flights WHERE namespace=? AND expires_at<=?", (self.namespace, now))

        def advance_writes() -> None:
            self._writes += 1

        self._run_write(write, on_commit=advance_writes)
        return CacheEntry(key=key, value=value, expires_at=expires_at, etag=etag)

    def get_or_set(
        self,
        key: str,
        loader: Callable[[], bytes],
        *,
        ttl: float,
        etag: str | None = None,
        should_cache: Callable[[bytes], bool] | None = None,
        cooldown_key: str | None = None,
        cooldown_seconds: float = 60.0,
        is_rate_limit: Callable[[Exception], bool] | None = None,
    ) -> tuple[bytes, bool]:
        """Return ``(value, hit)`` while coalescing callers across processes."""
        if cooldown_key is not None:
            self.raise_if_cooling_down(cooldown_key)
        cached = self.get(key)
        if cached is not None:
            return cached.value, True
        lock_key = SQLiteResponseCache.key("singleflight", str(self.path.resolve()), self.namespace, key)
        with self._lock_for(lock_key):
            owner = uuid.uuid4().hex
            interval = 0.05
            while True:
                if cooldown_key is not None:
                    self.raise_if_cooling_down(cooldown_key)
                cached = self.get(key)
                if cached is not None:
                    return cached.value, True
                # Waiters only read while another process holds the flight;
                # claiming takes the database write lock.
                if not self._flight_active(key) and self._claim_flight(key, owner):
                    break
                time.sleep(interval)
                interval = min(interval * 2, self.MAX_WAIT_INTERVAL)
            try:
                # A previous flight may have completed between the cache check
                # and the claim if it was released just before our transaction.
                cached = self.get(key)
                if cached is not None:
                    return cached.value, True
                try:
                    value = loader()
                except Exception as exc:
                    if cooldown_key is not None and is_rate_limit is not None and is_rate_limit(exc):
                        self.cooldown(cooldown_key, ttl=cooldown_seconds)
                    raise
                if should_cache is None or should_cache(value):
                    self.put(key, value, ttl=ttl, etag=etag)
                return value, False
            finally:
                self._release_flight(key, owner)

    def _flight_active(self, key: str) -> bool:
        row = self._run_read(
            lambda db: self._fetchone(
                db,
                "SELECT 1 FROM flights WHERE namespace=? AND cache_key=? AND expires_at>?",
                (self.namespace, key, self._clock()),
            )
        )
        return row is not None

    def _claim_flight(self, key: str, owner: str, *, ttl: float = 120.0) -> bool:
        now = self._clock()

        def claim(db: sqlite3.Connection) -> bool:
            self._execute(
                db,
                "DELETE FROM flights WHERE namespace=? AND cache_key=? AND expires_at<=?",
                (self.namespace, key, now),
            )
            return (
                self._execute(
                    db,
                    "INSERT OR IGNORE INTO flights(namespace,cache_key,owner,expires_at) VALUES(?,?,?,?)",
                    (self.namespace, key, owner, now + ttl),
                )
                == 1
            )

        return self._run_write(claim)

    def _release_flight(self, key: str, owner: str) -> None:
        self._run_write(
            lambda db: self._execute(
                db,
                "DELETE FROM flights WHERE namespace=? AND cache_key=? AND owner=?",
                (self.namespace, key, owner),
            )
        )

    def cooldown(self, key: str, *, ttl: float) -> float:
        if ttl <= 0:
            raise ValueError("cooldown TTL must be positive")
        now = self._clock()
        until = now + ttl
        self._run_write(
            lambda db: self._execute(
                db,
                "INSERT OR REPLACE INTO cooldowns(namespace,cooldown_key,until_at,updated_at) "
                "VALUES(?,?,?,?)",
                (self.namespace, key, until, now),
            )
        )
        return until

    def cooldown_remaining(self, key: str, *, now: float | None = None) -> float:
        moment = self._clock() if now is None else now
        row = self._run_read(
            lambda db: self._fetchone(
                db,
                "SELECT until_at FROM cooldowns WHERE namespace=? AND cooldown_key=?",
                (self.namespace, key),
            )
        )
        if row is None:
            return 0.0
        remaining = float(row[0]) - moment
        if remaining <= 0:
            self._run_write(
                lambda db: self._execute(
                    db,
                    "DELETE FROM cooldowns WHERE namespace=? AND cooldown_key=? AND until_at<=?",
                    (self.namespace, key, moment),
                )
            )
            return 0.0
        return remaining

    def raise_if_cooling_down(self, key: str) -> None:
        remaining = self.cooldown_remaining(key)
        if remaining > 0:
            raise ProviderCooldownError(self.namespace, remaining)

    def record_quota(
        self,
        credential_key: str,
        resource: str,
        *,
        remaining: int,
        reset_at: float,
        limit_value: int = 5000,
        secondary_until: float = 0.0,
    ) -> None:
        """Persist shared quota state across namespaces for one credential and resource."""
        if not isinstance(credential_key, str) or not credential_key.strip():
            raise ValueError("credential_key must be a non-empty string")
        if not isinstance(resource, str) or not resource.strip():
            raise ValueError("resource must be a non-empty string")
        if isinstance(remaining, bool) or not isinstance(remaining, int) or remaining < 0:
            raise ValueError("remaining must be a non-negative integer")
        if isinstance(limit_value, bool) or not isinstance(limit_value, int) or limit_value < 0:
            raise ValueError("limit_value must be a non-negative integer")
        reset_val = float(reset_at)
        secondary_val = float(secondary_until)
        if not math.isfinite(reset_val) or reset_val < 0:
            raise ValueError("reset_at must be a non-negative finite number")
        if not math.isfinite(secondary_val) or secondary_val < 0:
            raise ValueError("secondary_until must be a non-negative finite number")

        now = self._clock()

        def write(db: sqlite3.Connection) -> None:
            effective_secondary = secondary_val
            if effective_secondary == 0.0:
                existing = self._fetchone(
                    db,
                    "SELECT secondary_until FROM quota_states WHERE credential_key=? AND resource=?",
                    (credential_key, resource),
                )
                if existing is not None:
                    prev_secondary = float(existing[0])
                    if prev_secondary > now:
                        effective_secondary = prev_secondary
            self._execute(
                db,
                "INSERT OR REPLACE INTO quota_states("
                "credential_key,resource,remaining,limit_value,reset_at,secondary_until,updated_at"
                ") VALUES(?,?,?,?,?,?,?)",
                (credential_key, resource, remaining, limit_value, reset_val, effective_secondary, now),
            )

        self._run_write(write)

    def quota_status(
        self,
        credential_key: str,
        resource: str,
        *,
        min_remaining: int = 0,
        now: float | None = None,
    ) -> dict[str, object]:
        """Return whether requests under ``(credential_key, resource)`` are allowed."""
        if not isinstance(credential_key, str) or not credential_key.strip():
            raise ValueError("credential_key must be a non-empty string")
        if not isinstance(resource, str) or not resource.strip():
            raise ValueError("resource must be a non-empty string")
        if isinstance(min_remaining, bool) or not isinstance(min_remaining, int) or min_remaining < 0:
            raise ValueError("min_remaining must be a non-negative integer")
        moment = self._clock() if now is None else float(now)
        row = self._run_read(
            lambda db: self._fetchone(
                db,
                "SELECT remaining, limit_value, reset_at, secondary_until "
                "FROM quota_states WHERE credential_key=? AND resource=?",
                (credential_key, resource),
            )
        )
        if row is None:
            return {
                "allowed": True,
                "remaining": None,
                "limit": None,
                "reset_at": None,
                "retry_after": 0.0,
                "reason": "unknown",
            }
        remaining = int(row[0])
        limit_value = int(row[1])
        reset_at = float(row[2])
        secondary_until = float(row[3])
        if secondary_until > moment:
            return {
                "allowed": False,
                "remaining": remaining,
                "limit": limit_value,
                "reset_at": reset_at,
                "retry_after": secondary_until - moment,
                "reason": "secondary_rate_limit",
            }
        if reset_at > moment and remaining <= min_remaining:
            return {
                "allowed": False,
                "remaining": remaining,
                "limit": limit_value,
                "reset_at": reset_at,
                "retry_after": reset_at - moment,
                "reason": "quota_exhausted" if remaining == 0 else "quota_reserve_low",
            }
        if reset_at <= moment and secondary_until <= moment:
            return {
                "allowed": True,
                "remaining": remaining,
                "limit": limit_value,
                "reset_at": reset_at,
                "retry_after": 0.0,
                "reason": "window_reset",
            }
        return {
            "allowed": True,
            "remaining": remaining,
            "limit": limit_value,
            "reset_at": reset_at,
            "retry_after": 0.0,
            "reason": "ok",
        }

    def prune(self, *, now: float | None = None) -> int:
        moment = self._clock() if now is None else now
        return self._run_write(
            lambda db: self._execute(
                db,
                "DELETE FROM responses WHERE namespace=? AND expires_at<=?",
                (self.namespace, moment),
            )
        )

    def clear(self) -> None:
        """Drop cached reads and cooldowns for this provider namespace."""

        def drop(db: sqlite3.Connection) -> None:
            self._execute(db, "DELETE FROM responses WHERE namespace=?", (self.namespace,))
            self._execute(db, "DELETE FROM cooldowns WHERE namespace=?", (self.namespace,))
            self._execute(db, "DELETE FROM flights WHERE namespace=?", (self.namespace,))

        self._run_write(drop)


ProCache = SQLiteResponseCache
