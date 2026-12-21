from __future__ import annotations

import hashlib
import json
import os
import random
import re
import subprocess
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .cache import ProviderCooldownError, SQLiteResponseCache, is_rate_limit_error


@dataclass(frozen=True)
class CachedCommandResult:
    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str = ""
    cache_hit: bool = False


class CachedReadCommand:
    """Run allowlisted read commands through a shared SQLite response cache."""

    def __init__(
        self,
        cache: SQLiteResponseCache,
        *,
        ttl: float = 15.0,
        min_remaining: int = 0,
    ) -> None:
        if isinstance(min_remaining, bool) or not isinstance(min_remaining, int) or min_remaining < 0:
            raise ValueError("min_remaining must be a non-negative integer")
        self.cache = cache
        self.ttl = ttl
        self.min_remaining = min_remaining
        self.cooldown_seconds = 60.0

    @staticmethod
    def is_read(args: Sequence[str]) -> bool:
        argv = tuple(args)
        if not argv or Path(argv[0]).name != "gh":
            return False
        if "--web" in argv or "--watch" in argv:
            return False
        if len(argv) >= 3 and argv[1] == "search":
            return argv[2] in {"prs", "issues", "repos", "commits", "code"}
        if len(argv) >= 3 and argv[1] in {"pr", "issue", "repo"}:
            return argv[2] in {"list", "view", "status", "checks"}
        if len(argv) >= 2 and argv[1] == "api":
            return _api_is_read(argv[2:])
        return False

    def run(self, args: Sequence[str], *, timeout: int | None = None, env: dict[str, str] | None = None) -> CachedCommandResult:
        argv = tuple(str(item) for item in args)
        if not self.is_read(argv):
            return self._execute(argv, timeout=timeout, env=env)
        effective_env = os.environ if env is None else env
        # gh can keep its effective token in the system credential store,
        # independently of hosts.yml. A username or unchanged config file is
        # therefore not enough to identify that credential across requests.
        if not _cacheable_credential(argv, effective_env):
            return self._execute(argv, timeout=timeout, env=env)
        scope = tuple(
            (name, effective_env.get(name, ""))
            for name in ("GH_HOST", "GH_REPO", "GH_CONFIG_DIR")
        )
        try:
            identity = _credential_scope(effective_env)
        except OSError:
            # If identity cannot be established, execute once without sharing.
            return self._execute(argv, timeout=timeout, env=env)
        # With an explicit host and repository the working directory cannot
        # change the result, so services in different directories share it.
        # Other reads stay partitioned by the repository context of the cwd.
        explicit = argv[1] != "api" and _explicit_host_repository_read(argv, effective_env, True, True)
        context = "explicit-repository" if explicit else os.getcwd()
        key = self.cache.key("command-v2", argv, "scope", scope, context, identity)
        cached = self.cache.get(key)
        if cached is not None:
            decoded = json.loads(cached.value)
            return CachedCommandResult(
                argv,
                int(decoded["returncode"]),
                decoded["stdout"],
                decoded["stderr"],
                cache_hit=True,
            )
        host = effective_env.get("GH_HOST", "github.com")
        family = _api_family(argv)
        quota_cred = f"{host}:{identity}"
        quota = self.cache.quota_status(quota_cred, family, min_remaining=self.min_remaining)
        if not quota["allowed"]:
            retry_after = max(0.0, float(quota.get("retry_after") or 0.0))
            return CachedCommandResult(
                argv,
                75,
                "",
                f"provider {self.cache.namespace!r} is cooling down for {retry_after:.1f}s",
            )
        cooldown_key = self.cache.key("provider-v3", host, identity, family)

        def load() -> bytes:
            result = self._execute(argv, timeout=timeout, env=env)
            if result.returncode and is_rate_limit_error(RuntimeError(result.stderr)):
                self.cache.cooldown(
                    cooldown_key,
                    ttl=self._cooldown_until_reset(family, env, quota_cred=quota_cred),
                )
            return json.dumps(
                {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr},
                separators=(",", ":"),
            ).encode()

        try:
            value, hit = self.cache.get_or_set(
                key,
                load,
                ttl=self.ttl,
                should_cache=lambda payload: json.loads(payload)["returncode"] == 0,
                cooldown_key=cooldown_key,
                cooldown_seconds=self.cooldown_seconds,
                is_rate_limit=is_rate_limit_error,
            )
        except ProviderCooldownError as exc:
            return CachedCommandResult(argv, 75, "", str(exc))
        result = json.loads(value)
        return CachedCommandResult(
            argv,
            int(result["returncode"]),
            result["stdout"],
            result["stderr"],
            cache_hit=hit,
        )

    def _cooldown_until_reset(
        self,
        family: str,
        env: dict[str, str] | None,
        *,
        quota_cred: str | None = None,
    ) -> float:
        """Cool down until the exhausted resource resets (bounded, jittered); 60 s without evidence.

        ``gh api rate_limit`` does not count against the primary rate limit. A
        secondary limit leaves the resource with quota, so the default applies.
        """
        now = float(self.cache._clock())
        resources: dict | None = None
        try:
            observed = self._execute(("gh", "api", "rate_limit"), timeout=10, env=env)
            payload = json.loads(observed.stdout) if observed.returncode == 0 else None
            raw_resources = payload.get("resources") if isinstance(payload, dict) else None
            if isinstance(raw_resources, dict):
                resources = raw_resources
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            resources = None
        if quota_cred:
            if isinstance(resources, dict):
                for res_name in ("core", "graphql", "search"):
                    entry = resources.get(res_name)
                    if not isinstance(entry, dict):
                        continue
                    rem = entry.get("remaining")
                    lim = entry.get("limit", 5000)
                    reset_raw = entry.get("reset")
                    if (
                        isinstance(rem, bool) or not isinstance(rem, int) or rem < 0
                        or isinstance(lim, bool) or not isinstance(lim, int) or lim < 0
                        or isinstance(reset_raw, bool) or not isinstance(reset_raw, (int, float))
                    ):
                        continue
                    sec_until = (now + self.cooldown_seconds) if (res_name == family and rem > 0) else 0.0
                    self.cache.record_quota(
                        quota_cred,
                        res_name,
                        remaining=rem,
                        limit_value=lim,
                        reset_at=float(reset_raw),
                        secondary_until=sec_until,
                    )
            else:
                self.cache.record_quota(
                    quota_cred,
                    family,
                    remaining=0,
                    limit_value=0,
                    reset_at=now + self.cooldown_seconds,
                    secondary_until=now + self.cooldown_seconds,
                )
        resource = resources.get(family) if isinstance(resources, dict) else None
        if not isinstance(resource, dict) or resource.get("remaining") != 0:
            return self.cooldown_seconds
        reset = resource.get("reset")
        if isinstance(reset, bool) or not isinstance(reset, (int, float)):
            return self.cooldown_seconds
        wait = float(reset) - now + random.uniform(1.0, 15.0)
        return min(MAX_COOLDOWN_SECONDS, max(self.cooldown_seconds, wait))

    @staticmethod
    def _execute(args: tuple[str, ...], *, timeout: int | None, env: dict[str, str] | None) -> CachedCommandResult:
        proc = subprocess.run(args, check=False, timeout=timeout, env=env, capture_output=True, text=True)
        return CachedCommandResult(args, proc.returncode, proc.stdout, proc.stderr)


_FINGERPRINT_LIMIT = 16
_TOKEN_ENVIRONMENT = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
_API_VALUES = {"-X", "--method", "-f", "--raw-field", "-F", "--field",
               "-H", "--header", "--hostname", "-q", "--jq", "-t", "--template", "-p", "--preview"}
_fingerprints: OrderedDict[Path, tuple[tuple[int, ...], str]] = OrderedDict()
_fingerprint_lock = threading.Lock()


def _file_identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _github_config_fingerprint(path: Path) -> str:
    """Reuse bounded hashes, never raw credentials, across stable file reads."""
    path = path.absolute()
    try:
        identity = _file_identity(path.stat())
    except FileNotFoundError:
        with _fingerprint_lock:
            _fingerprints.pop(path, None)
        return hashlib.sha256(b"").hexdigest()
    with _fingerprint_lock:
        cached = _fingerprints.get(path)
        if cached is not None and cached[0] == identity:
            _fingerprints.move_to_end(path)
            return cached[1]
    with path.open("rb") as stream:
        if _file_identity(os.fstat(stream.fileno())) != identity:
            raise OSError("Credential configuration changed before read")
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
        fingerprint = digest.hexdigest()
        if _file_identity(os.fstat(stream.fileno())) != identity:
            raise OSError("Credential configuration changed during read")
    if _file_identity(path.stat()) != identity:
        raise OSError("Credential configuration replaced during read")
    with _fingerprint_lock:
        _fingerprints[path] = (identity, fingerprint)
        _fingerprints.move_to_end(path)
        while len(_fingerprints) > _FINGERPRINT_LIMIT:
            _fingerprints.popitem(last=False)
    return fingerprint


def _credential_scope(env: dict[str, str]) -> str:
    """Hash identity inputs; credentials never become persisted cache metadata."""
    tokens = tuple(env.get(name, "") for name in _TOKEN_ENVIRONMENT)
    config = Path(env.get("GH_CONFIG_DIR") or
                  str(Path(env.get("XDG_CONFIG_HOME") or
                           str(Path(env.get("HOME") or str(Path.home())) / ".config")) / "gh"))
    fingerprint = _github_config_fingerprint(config / "hosts.yml")
    return SQLiteResponseCache.key("auth-v2", tokens, fingerprint)


def _cacheable_credential(argv: Sequence[str], env: dict[str, str]) -> bool:
    public = bool(env.get("GH_TOKEN") or env.get("GITHUB_TOKEN"))
    enterprise = bool(env.get("GH_ENTERPRISE_TOKEN") or env.get("GITHUB_ENTERPRISE_TOKEN"))
    if public and enterprise:
        return True
    if not (public or enterprise) or len(argv) < 2:
        return False
    if argv[1] != "api":
        return _explicit_host_repository_read(argv, env, public, enterprise)
    # A host-qualified repository can affect host selection. Avoid guessing how
    # it interacts with gh's repository context when only one token is known.
    if str(env.get("GH_REPO", "")).count("/") >= 2:
        return False
    host = None
    arguments = argv[2:]
    index = 0
    while index < len(arguments):
        token = arguments[index]
        option, separator, value = token.partition("=")
        if not separator and len(token) > 2 and token[:2] in {"-X", "-f", "-F", "-H", "-q", "-t", "-p"}:
            option, value, separator = token[:2], token[2:], "="
        if option in _API_VALUES:
            if not separator:
                index += 1
                if index >= len(arguments):
                    return False
                value = arguments[index]
            if option == "--hostname":
                if host is not None:
                    return False
                host = value
        elif not token.startswith("-") and re.match(r"(?i)^https?://", token):
            # A URL-shaped endpoint may select a host independently of flags.
            return False
        index += 1
    # gh may choose its sole configured host as the default, so absence of an
    # explicit hostname or GH_HOST is not proof that the target is github.com.
    host = host or env.get("GH_HOST")
    if not host:
        return False
    host = host.lower()
    if not _valid_host(host):
        return False
    return public if _public_host(host) else enterprise


_HOST_PATTERN = re.compile(r"[a-z0-9][a-z0-9.-]*")
_REPOSITORY_PATTERN = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_REPOSITORY_OPTIONS = {"--repo", "-R"}


def _valid_host(host: str) -> bool:
    return bool(_HOST_PATTERN.fullmatch(host))


def _public_host(host: str) -> bool:
    return (host in {"github.com", "github.localhost"}
            or host.endswith((".github.com", ".github.localhost", ".ghe.com")))


def _explicit_host_repository_read(
    argv: Sequence[str], env: dict[str, str], public: bool, enterprise: bool
) -> bool:
    """Admit non-API reads only when GH_HOST alone selects the host.

    ``gh pr``/``gh issue`` resolve the host from the repository context, so the
    repository must be explicit (``--repo``/``-R`` or ``GH_REPO``) and must not
    carry a host or URL. ``gh search`` has no repository context and is only
    admitted for github.com. Anything ambiguous keeps bypassing the cache.
    """
    host = str(env.get("GH_HOST", "")).lower()
    if not host or not _valid_host(host):
        return False
    if any(re.match(r"(?i)^https?://", str(token)) for token in argv[2:]):
        return False
    env_repository = str(env.get("GH_REPO", ""))
    if env_repository and not _REPOSITORY_PATTERN.fullmatch(env_repository):
        return False
    if argv[1] == "search":
        if host != "github.com":
            return False
    elif argv[1] in {"pr", "issue"}:
        repositories = []
        arguments = list(argv[2:])
        for index, token in enumerate(arguments):
            if token in _REPOSITORY_OPTIONS:
                if index + 1 >= len(arguments):
                    return False
                repositories.append(arguments[index + 1])
            elif token.startswith("--repo="):
                repositories.append(token.partition("=")[2])
            elif token.startswith("-R") and len(token) > 2:
                repositories.append(token[2:])
        if len(repositories) > 1:
            return False
        repository = repositories[0] if repositories else env_repository
        if not repository or not _REPOSITORY_PATTERN.fullmatch(repository):
            return False
    else:
        return False
    return public if _public_host(host) else enterprise


def github_env(
    host: str = "github.com",
    env: dict[str, str] | None = None,
    *,
    runner=subprocess.run,
    timeout: float = 10.0,
) -> dict[str, str]:
    """Return a child environment that makes the GitHub identity explicit.

    GitHub CLI may keep its token in the system keyring, which procache cannot
    fingerprint, so such reads are never shared. This helper pins ``GH_HOST``
    and copies the token ``gh`` would use for that host into the returned
    environment, read locally with ``gh auth token`` (no network request). The
    token only lives in the returned mapping; the cache stores a hash of it.
    If resolution fails the mapping carries no resolved token and
    ``CachedReadCommand`` keeps bypassing the cache.
    """
    host = str(host).lower()
    if not _valid_host(host):
        raise ValueError("invalid GitHub host")
    result = dict(os.environ if env is None else env)
    result["GH_HOST"] = host
    if _public_host(host):
        variable, existing = "GH_TOKEN", ("GH_TOKEN", "GITHUB_TOKEN")
    else:
        variable, existing = "GH_ENTERPRISE_TOKEN", ("GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
    if any(result.get(name) for name in existing):
        return result
    try:
        completed = runner(
            ["gh", "auth", "token", "--hostname", host],
            capture_output=True, text=True, timeout=timeout, check=False, env=result,
        )
    except (OSError, subprocess.SubprocessError):
        return result
    token = (completed.stdout or "").strip() if completed.returncode == 0 else ""
    if token and not any(character.isspace() for character in token):
        result[variable] = token
    return result


MAX_COOLDOWN_SECONDS = 3600.0
_REST_COMMANDS = frozenset({"run", "workflow", "release", "cache", "secret", "variable", "gist", "ruleset", "attestation"})


def _api_family(argv: Sequence[str]) -> str:
    """GitHub rate-limit resource a gh read draws from: ``core``, ``graphql`` or ``search``."""
    command = argv[1] if len(argv) > 1 else ""
    if command == "search":
        return "search"
    if command == "api":
        positional = [item for item in argv[2:] if not item.startswith("-")]
        endpoint = next((item for item in positional if item not in {"GET", "HEAD"}), "")
        if endpoint == "graphql":
            return "graphql"
        return "search" if endpoint.lstrip("/").startswith("search/") else "core"
    return "core" if command in _REST_COMMANDS else "graphql"


def _api_is_read(arguments: Sequence[str]) -> bool:
    """Recognize gh's effective method; ambiguous request bodies bypass caching."""
    switches = {"--paginate", "--slurp", "-i", "--include", "--silent", "--verbose"}
    endpoint = None
    method = None
    fields = []
    index = 0
    while index < len(arguments):
        token = arguments[index]
        option, separator, value = token.partition("=")
        if not separator and len(token) > 2 and token[:2] in {"-X", "-f", "-F", "-H", "-q", "-t", "-p"}:
            option, value, separator = token[:2], token[2:], "="
        if option in _API_VALUES:
            if not separator:
                index += 1
                if index >= len(arguments):
                    return False
                value = arguments[index]
            if option in {"-X", "--method"}:
                if method is not None:
                    return False
                method = value.upper()
            elif option in {"-f", "--raw-field", "-F", "--field"}:
                if "=" not in value or value.split("=", 1)[1].startswith("@"):
                    return False
                fields.append(value)
        elif token in switches:
            pass
        elif token.startswith("-") or endpoint is not None:
            return False
        else:
            endpoint = token
        index += 1
    if not endpoint:
        return False
    effective_method = method or ("POST" if fields else "GET")
    if endpoint != "graphql":
        return effective_method == "GET"
    queries = [value.split("=", 1)[1] for value in fields if value.startswith("query=")]
    if effective_method not in {"GET", "POST"} or len(queries) != 1:
        return False
    # Strip strings before comments so a '#' in a string cannot hide a mutation.
    document = re.sub(r'"(?:\\.|[^"\\])*"', '""', queries[0])
    document = re.sub(r"#[^\r\n]*", "", document).lstrip("\ufeff \t\r\n,")
    return bool(re.match(r"(?:query\b|\{)", document)) and not re.search(r"\b(?:mutation|subscription)\b", document)
