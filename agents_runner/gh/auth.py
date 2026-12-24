"""Shared, single-flight GitHub CLI authentication state."""

from __future__ import annotations

import json
import hashlib
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid

from dataclasses import dataclass
from dataclasses import replace
from enum import Enum
from typing import Callable
from typing import cast

from .errors import GhManagementError
from .process import run_gh
from .rate_limiter import GhRateLimitPauseError
from .rate_limiter import parse_rate_limit_seconds
from .rate_limiter import pause_rate_limit_scope
from .rate_limiter import push_rate_limit_scope
from .rate_limiter import rate_limit_pause_remaining
from agents_runner.persistence import default_state_path

_AUTH_CACHE_TTL_S = 300.0
_AUTH_FAILURE_BACKOFF_S = 30.0
_SHARED_AUTH_CACHE_TIMEOUT_S = 30.0
_SHARED_AUTH_CACHE_TABLE = "gh_auth_snapshot_v1"
_AUTH_PROBE_RATE_LIMIT_SCOPE = "__gh_auth_status_probe__"
_SHARED_GENERATION_CHECK_TTL_S = 1.0
_HOSTS_FILE_CHECK_TTL_S = 1.0
_AUTH_LOGIN_PATTERN = re.compile(r"Logged in to\s+(\S+)\s+account\s+([A-Za-z0-9-]+)", re.IGNORECASE)
_ACTIVE_ACCOUNT_PATTERN = re.compile(r"Active account:\s*(true|false)", re.IGNORECASE)


class GhAuthError(Enum):
    """Failure state for an authentication status refresh."""

    NONE = "none"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    RATE_LIMITED = "rate_limited"


@dataclass(frozen=True)
class GhAuthSnapshot:
    """Authentication state, error category, and reuse scope valid until ``expires_at``."""

    authenticated: bool
    login: str
    expires_at: float
    error: GhAuthError = GhAuthError.NONE
    cache_scope: str | None = None


_RefreshResult = tuple[GhAuthSnapshot, str | None]


_cache_condition = threading.Condition()
_cached_snapshot: GhAuthSnapshot | None = None
_cached_shared_generation: str | None = None
_cached_context_key: str | None = None
_refreshing = False
_invalidation_generation = 0
_monotonic: Callable[[], float] = time.monotonic
_shared_generation_lock = threading.Lock()
_shared_generation_checked_at = 0.0
_shared_generation_path: str | None = None
_shared_generation_value = ""
_shared_paths_lock = threading.Lock()
_shared_paths_state_file: str | None = None
_shared_paths_value: tuple[str, str] | None = None
_hosts_file_lock = threading.Lock()
_hosts_file_path: str | None = None
_hosts_file_checked_at = 0.0
_hosts_file_identity = "missing"


def _safe_text(value: object) -> str:
    return str(value or "").strip()


def _as_object_dict(value: object) -> dict[object, object] | None:
    if not isinstance(value, dict):
        return None
    return cast(dict[object, object], value)


def _active_host() -> str:
    return (_safe_text(os.environ.get("GH_HOST")) or "github.com").lower()


def _normalized_config_dir() -> str:
    config_dir = os.environ.get("GH_CONFIG_DIR")
    if not config_dir:
        config_root = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
        config_dir = os.path.join(config_root, "gh")
    return os.path.normcase(os.path.abspath(os.path.expanduser(config_dir)))


def _hosts_file_stat(config_dir: str) -> str:
    global _hosts_file_checked_at, _hosts_file_identity, _hosts_file_path
    hosts_path = os.path.join(config_dir, "hosts.yml")
    now = time.monotonic()
    with _hosts_file_lock:
        if _hosts_file_path != hosts_path or now - _hosts_file_checked_at >= _HOSTS_FILE_CHECK_TTL_S:
            try:
                stat = os.stat(hosts_path)
                _hosts_file_identity = (
                    f"{stat.st_dev}:{stat.st_ino}:{stat.st_mtime_ns}:{stat.st_ctime_ns}:{stat.st_size}"
                )
            except OSError:
                _hosts_file_identity = "missing"
            _hosts_file_path = hosts_path
            _hosts_file_checked_at = now
        return _hosts_file_identity


def _auth_context_key() -> str:
    host = _active_host()
    config_dir = _normalized_config_dir()
    config_identity = f"{config_dir}\n{_hosts_file_stat(config_dir)}"
    token_values = [
        f"{name}={os.environ.get(name, '')}"
        for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
        if os.environ.get(name)
    ]
    token_context = "\n".join(token_values) if token_values else "cli-managed"
    return hashlib.sha256(f"gh-auth-context-v2\n{host}\n{config_identity}\n{token_context}".encode("utf-8")).hexdigest()


def _snapshot_scope(context_key: str, login: str, generation: str = "") -> str | None:
    if not login:
        return None
    return hashlib.sha256(f"gh-auth-scope-v1\n{context_key}\n{generation}\n{login.lower()}".encode("utf-8")).hexdigest()


def _auth_probe_rate_limit_scope() -> tuple[str, str]:
    return f"{_AUTH_PROBE_RATE_LIMIT_SCOPE}:{_auth_context_key()}", _active_host()


def _parse_login_from_auth_status(text: str, host: str) -> str:
    accounts: list[tuple[str, str, bool | None]] = []
    for line in str(text or "").splitlines():
        match = _AUTH_LOGIN_PATTERN.search(line)
        if match:
            accounts.append((match.group(1).strip().lower(), match.group(2).strip().lower(), None))
            continue
        active_match = _ACTIVE_ACCOUNT_PATTERN.search(line)
        if active_match and accounts:
            account_host, login, _ = accounts[-1]
            accounts[-1] = (account_host, login, active_match.group(1).lower() == "true")
    matching_accounts = [account for account in accounts if account[0] == host.lower()]
    active_accounts = [account for account in matching_accounts if account[2] is True]
    if len(active_accounts) == 1:
        return active_accounts[0][1]
    if any(account[2] is not None for account in matching_accounts):
        return ""
    return matching_accounts[0][1] if len(matching_accounts) == 1 else ""


def _is_explicitly_logged_out(text: str) -> bool:
    combined = text.lower()
    return not _AUTH_LOGIN_PATTERN.search(combined) and any(
        marker in combined for marker in ("not logged in", "not logged into", "not authenticated")
    )


def _failure_ttl(*, background: bool) -> float:
    return _AUTH_FAILURE_BACKOFF_S if background else 0.0


def _rate_limited_snapshot(retry_after_s: float) -> GhAuthSnapshot:
    return GhAuthSnapshot(False, "", _monotonic() + max(0.0, retry_after_s), GhAuthError.RATE_LIMITED)


def _resolve_login_from_api(*, timeout_s: float, background: bool) -> GhAuthSnapshot:
    scope = _auth_probe_rate_limit_scope()
    pause_remaining = rate_limit_pause_remaining(scope)
    if pause_remaining > 0.0:
        return _rate_limited_snapshot(pause_remaining)
    try:
        with push_rate_limit_scope(scope, fail_fast=True):
            proc = run_gh(["gh", "api", "user", "-H", "Accept: application/vnd.github+json"], timeout_s=timeout_s)
    except GhRateLimitPauseError as exc:
        return _rate_limited_snapshot(exc.retry_after_s)
    except GhManagementError as exc:
        error = GhAuthError.TIMEOUT if "timed out" in str(exc).lower() else GhAuthError.UNAVAILABLE
        return GhAuthSnapshot(False, "", _monotonic() + _failure_ttl(background=background), error)
    output = "\n".join(part for part in (_safe_text(proc.stdout), _safe_text(proc.stderr)) if part)
    retry_after_s = parse_rate_limit_seconds(proc.stderr or "", proc.stdout or "")
    if retry_after_s is not None:
        return _rate_limited_snapshot(retry_after_s)
    if proc.returncode != 0:
        if any(
            marker in output.lower()
            for marker in ("http 401", "bad credentials", "unauthorized", "not logged in", "to authenticate")
        ):
            return GhAuthSnapshot(False, "", _monotonic() + _AUTH_CACHE_TTL_S)
        error = GhAuthError.UNAVAILABLE
        return GhAuthSnapshot(
            False,
            "",
            _monotonic() + _failure_ttl(background=background),
            error,
        )
    try:
        data = json.loads(_safe_text(proc.stdout))
    except (TypeError, ValueError):
        data = None
    data_dict = _as_object_dict(data)
    login = _safe_text(data_dict.get("login") if data_dict is not None else "").lower()
    if not login:
        error = GhAuthError.UNAVAILABLE
        return GhAuthSnapshot(False, "", _monotonic() + _failure_ttl(background=background), error)
    return GhAuthSnapshot(
        True,
        login,
        _monotonic() + _AUTH_CACHE_TTL_S,
        cache_scope=_snapshot_scope(_auth_context_key(), login),
    )


def _refresh_snapshot(*, timeout_s: float, background: bool = False) -> GhAuthSnapshot:
    host = _active_host()
    scope = _auth_probe_rate_limit_scope()
    pause_remaining = rate_limit_pause_remaining(scope)
    if pause_remaining > 0.0:
        return _rate_limited_snapshot(pause_remaining)
    status_args = ["gh", "auth", "status"]
    if host != "github.com":
        status_args.extend(["--hostname", host])
    try:
        with push_rate_limit_scope(scope, fail_fast=True):
            proc = run_gh(status_args, timeout_s=timeout_s)
    except GhRateLimitPauseError as exc:
        return _rate_limited_snapshot(exc.retry_after_s)
    except GhManagementError as exc:
        error = GhAuthError.TIMEOUT if "timed out" in str(exc).lower() else GhAuthError.UNAVAILABLE
        return GhAuthSnapshot(False, "", _monotonic() + _failure_ttl(background=background), error)
    stderr = proc.stderr or ""
    stdout = proc.stdout or ""
    output = "\n".join(part for part in (_safe_text(stdout), _safe_text(stderr)) if part)
    rate_limit_s = parse_rate_limit_seconds(stderr, stdout)
    if rate_limit_s is not None:
        return _rate_limited_snapshot(rate_limit_s)
    login = _parse_login_from_auth_status(output, host)
    if proc.returncode == 0 and login:
        return GhAuthSnapshot(
            True, login, _monotonic() + _AUTH_CACHE_TTL_S, cache_scope=_snapshot_scope(_auth_context_key(), login)
        )
    if _is_explicitly_logged_out(output):
        return GhAuthSnapshot(False, "", _monotonic() + _AUTH_CACHE_TTL_S)
    return _resolve_login_from_api(timeout_s=timeout_s, background=background)


def _shared_cache_key() -> str | None:
    if _monotonic is not time.monotonic:
        return None
    if any(
        os.environ.get(name) for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
    ):
        return None
    config_dir = _normalized_config_dir()
    config_identity = f"{config_dir}\n{_hosts_file_stat(config_dir)}"
    return hashlib.sha256(f"{config_identity}\n{_active_host()}".encode("utf-8")).hexdigest()


def _shared_cache_paths() -> tuple[str, str] | None:
    global _shared_paths_state_file, _shared_paths_value
    try:
        state_file = os.path.abspath(default_state_path())
    except (OSError, ValueError):
        return None
    with _shared_paths_lock:
        if state_file != _shared_paths_state_file:
            state_dir = os.path.dirname(state_file)
            try:
                os.makedirs(state_dir, exist_ok=True)
            except OSError:
                return None
            _shared_paths_state_file = state_file
            _shared_paths_value = (
                os.path.join(state_dir, "gh-auth-cache.sqlite3"),
                os.path.join(state_dir, "gh-auth-cache-generation"),
            )
        return _shared_paths_value


def _read_shared_cache_generation(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as generation_file:
            return generation_file.read().strip()
    except OSError:
        return ""


def _active_shared_cache_generation() -> str | None:
    global _shared_generation_checked_at, _shared_generation_path, _shared_generation_value
    cache_key = _shared_cache_key()
    if cache_key is None:
        return None
    paths = _shared_cache_paths()
    if paths is None:
        return None
    generation_path = paths[1]
    now = time.monotonic()
    with _shared_generation_lock:
        if (
            _shared_generation_path != generation_path
            or now - _shared_generation_checked_at >= _SHARED_GENERATION_CHECK_TTL_S
        ):
            _shared_generation_path = generation_path
            _shared_generation_value = _read_shared_cache_generation(generation_path)
            _shared_generation_checked_at = now
        generation = _shared_generation_value
    return f"{paths[0]}:{cache_key}:{generation}"


def _invalidate_shared_generation_check() -> None:
    global _shared_generation_checked_at
    with _shared_generation_lock:
        _shared_generation_checked_at = 0.0


def _advance_shared_cache_generation(path: str) -> None:
    """Invalidate disk snapshots without waiting for an in-progress auth probe."""

    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, temporary_path = tempfile.mkstemp(prefix="gh-auth-cache-generation-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as generation_file:
            generation_file.write(uuid.uuid4().hex)
        os.replace(temporary_path, path)
    finally:
        try:
            if os.path.exists(temporary_path):
                os.unlink(temporary_path)
        except OSError:
            pass


def _snapshot_from_shared_row(row: tuple[object, ...], *, reuse_expired: bool = False) -> GhAuthSnapshot | None:
    try:
        authenticated, login, error_value, expires_at_epoch = row
        if not isinstance(expires_at_epoch, (int, float)) or isinstance(expires_at_epoch, bool):
            return None
        remaining_s = float(expires_at_epoch) - time.time()
        error = GhAuthError(_safe_text(error_value))
        if remaining_s <= 0.0 and (not reuse_expired or error == GhAuthError.NONE):
            return None
        return GhAuthSnapshot(
            authenticated=bool(authenticated),
            login=_safe_text(login),
            expires_at=_monotonic() + max(0.0, remaining_s),
            error=error,
        )
    except (TypeError, ValueError):
        return None


def _refresh_shared(*, timeout_s: float, use_cache: bool, request_ns: int, background: bool = False) -> _RefreshResult:
    cache_key = _shared_cache_key()
    if cache_key is None:
        return _refresh_snapshot(timeout_s=timeout_s, background=background), None
    paths = _shared_cache_paths()
    if paths is None:
        return _refresh_snapshot(timeout_s=timeout_s, background=background), None

    database_path, generation_path = paths
    connection = sqlite3.connect(database_path, timeout=_SHARED_AUTH_CACHE_TIMEOUT_S, isolation_level=None)
    try:
        connection.execute(
            f"CREATE TABLE IF NOT EXISTS {_SHARED_AUTH_CACHE_TABLE} ("
            "cache_key TEXT PRIMARY KEY, authenticated INTEGER NOT NULL, login TEXT NOT NULL, "
            "error TEXT NOT NULL, expires_at REAL NOT NULL, refreshed_at_ns INTEGER NOT NULL, generation TEXT NOT NULL)"
        )
        while True:
            connection.execute("BEGIN IMMEDIATE")
            try:
                generation = _read_shared_cache_generation(generation_path)
                row = connection.execute(
                    f"SELECT authenticated, login, error, expires_at, refreshed_at_ns, generation "
                    f"FROM {_SHARED_AUTH_CACHE_TABLE} WHERE cache_key = ?",
                    (cache_key,),
                ).fetchone()
                if row is not None:
                    try:
                        request_started_before_refresh = int(row[4]) > request_ns
                        cached_snapshot = _snapshot_from_shared_row(
                            row[:4],
                            reuse_expired=request_started_before_refresh,
                        )
                        request_is_coalesced = request_started_before_refresh or (
                            cached_snapshot is not None
                            and (
                                cached_snapshot.error == GhAuthError.RATE_LIMITED
                                or (use_cache and (background or cached_snapshot.error == GhAuthError.NONE))
                            )
                        )
                        if cached_snapshot is not None and row[5] == generation and request_is_coalesced:
                            connection.execute("COMMIT")
                            return cached_snapshot, f"{database_path}:{cache_key}:{generation}"
                    except (IndexError, TypeError, ValueError):
                        pass

                snapshot = _refresh_snapshot(timeout_s=timeout_s, background=background)
                current_generation = _read_shared_cache_generation(generation_path)
                if current_generation != generation:
                    connection.execute("ROLLBACK")
                    continue
                refreshed_at_ns = time.time_ns()
                expires_at_epoch = time.time() + max(0.0, snapshot.expires_at - _monotonic())
                connection.execute(
                    f"INSERT INTO {_SHARED_AUTH_CACHE_TABLE} "
                    "(cache_key, authenticated, login, error, expires_at, refreshed_at_ns, generation) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(cache_key) DO UPDATE SET authenticated = excluded.authenticated, "
                    "login = excluded.login, error = excluded.error, expires_at = excluded.expires_at, "
                    "refreshed_at_ns = excluded.refreshed_at_ns, generation = excluded.generation",
                    (
                        cache_key,
                        int(snapshot.authenticated),
                        snapshot.login,
                        snapshot.error.value,
                        expires_at_epoch,
                        refreshed_at_ns,
                        generation,
                    ),
                )
                connection.execute("COMMIT")
                return snapshot, f"{database_path}:{cache_key}:{generation}"
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
    finally:
        connection.close()


def get_gh_auth_snapshot(*, timeout_s: float = 10, use_cache: bool = True, background: bool = False) -> GhAuthSnapshot:
    """Return shared auth state; background reads briefly reuse transient failures."""

    global _cached_context_key, _cached_shared_generation, _cached_snapshot, _refreshing
    context_key = _auth_context_key()
    with _cache_condition:
        now_s = _monotonic()
        if (
            _cached_snapshot is not None
            and _cached_context_key == context_key
            and _cached_snapshot.expires_at > now_s
            and (
                _cached_snapshot.error == GhAuthError.RATE_LIMITED
                or (use_cache and (background or _cached_snapshot.error == GhAuthError.NONE))
            )
        ):
            if _cached_shared_generation == _active_shared_cache_generation():
                return _cached_snapshot
            _cached_snapshot = None
            _cached_shared_generation = None
        if _refreshing:
            while _refreshing:
                _cache_condition.wait()
            if _cached_snapshot is not None and _cached_context_key == _auth_context_key():
                return _cached_snapshot
        _refreshing = True
        refresh_generation = _invalidation_generation
        requested_at_ns = time.time_ns()
        context_key = _auth_context_key()

    while True:
        try:
            try:
                snapshot, shared_generation = _refresh_shared(
                    timeout_s=timeout_s,
                    use_cache=use_cache,
                    request_ns=requested_at_ns,
                    background=background,
                )
            except (OSError, sqlite3.Error):
                snapshot = _refresh_snapshot(timeout_s=timeout_s, background=background)
                shared_generation = _active_shared_cache_generation()
        except BaseException:
            with _cache_condition:
                _refreshing = False
                _cache_condition.notify_all()
            raise
        with _cache_condition:
            if context_key != _auth_context_key():
                context_key = _auth_context_key()
                requested_at_ns = time.time_ns()
                continue
            if refresh_generation != _invalidation_generation:
                refresh_generation = _invalidation_generation
                continue
            if snapshot.authenticated:
                scope_generation = shared_generation or "local"
                scope_generation = f"{scope_generation}:{refresh_generation}"
                snapshot = replace(snapshot, cache_scope=_snapshot_scope(context_key, snapshot.login, scope_generation))
            _cached_snapshot = snapshot
            _cached_shared_generation = shared_generation
            _cached_context_key = context_key
            _refreshing = False
            _cache_condition.notify_all()
            return snapshot


def invalidate_gh_auth_cache() -> None:
    """Expire local and shared snapshots so the next query refreshes authentication."""

    global _cached_context_key, _cached_shared_generation, _cached_snapshot, _invalidation_generation
    with _cache_condition:
        _cached_snapshot = None
        _cached_shared_generation = None
        _cached_context_key = None
        _invalidation_generation += 1
    paths = _shared_cache_paths() if _shared_cache_key() is not None else None
    if paths is not None:
        try:
            _advance_shared_cache_generation(paths[1])
            _invalidate_shared_generation_check()
        except OSError:
            pass
    from .rate_limiter import invalidate_all as _invalidate_rate_limiter

    _invalidate_rate_limiter()


def reset_gh_auth_cache(*, monotonic: Callable[[], float] = time.monotonic) -> None:
    """Reset local and shared cached state and its clock for deterministic verification."""

    global _cached_context_key, _cached_shared_generation, _cached_snapshot, _invalidation_generation, _monotonic
    with _cache_condition:
        if _refreshing:
            raise RuntimeError("cannot reset GitHub authentication cache during a refresh")
        _cached_snapshot = None
        _cached_shared_generation = None
        _cached_context_key = None
        _invalidation_generation = 0
        _monotonic = monotonic
    paths = _shared_cache_paths() if _shared_cache_key() is not None else None
    if paths is not None:
        try:
            _advance_shared_cache_generation(paths[1])
            _invalidate_shared_generation_check()
        except OSError:
            pass


def is_gh_authenticated(*, timeout_s: float = 10.0, use_cache: bool = True) -> bool:
    return get_gh_auth_snapshot(timeout_s=timeout_s, use_cache=use_cache).authenticated


def resolve_authenticated_login(*, timeout_s: float = 10.0, use_cache: bool = True) -> str:
    return get_gh_auth_snapshot(timeout_s=timeout_s, use_cache=use_cache).login


def _rate_limit_resolver() -> str:
    snapshot = get_gh_auth_snapshot(timeout_s=20.0, use_cache=True, background=True)
    if snapshot.error != GhAuthError.RATE_LIMITED:
        return snapshot.login
    scope = _auth_probe_rate_limit_scope()
    pause_rate_limit_scope(scope, max(0.0, snapshot.expires_at - _monotonic()))
    return scope[0]


from .rate_limiter import set_login_resolver as _set_login_resolver

_set_login_resolver(_rate_limit_resolver)
