from __future__ import annotations

import os
import sys
import copy
import time
import threading

from typing import cast
from typing import TypeVar
from typing import Callable
from typing import Generator
from dataclasses import fields
from contextvars import ContextVar
from collections import OrderedDict
from dataclasses import is_dataclass
from contextlib import contextmanager

from .auth import GhAuthError
from .auth import GhAuthSnapshot
from .errors import GhManagementError
from .auth import get_gh_auth_snapshot
from .rate_limiter import push_rate_limit_scope

T = TypeVar("T")
ReadKey = tuple[object, ...]
ScopeObserver = Callable[[str | None], None]

LIST_TTL_S = 45.0
THREAD_TTL_S = 90.0
_ERROR_TTL_S = 5.0
_MAX_CACHE_ENTRIES = 512
_MAX_CACHE_BYTES = 32 * 1024 * 1024
_MAX_CACHE_VALUE_BYTES = 4 * 1024 * 1024


class _CacheRecord:
    def __init__(self, value: object, error: Exception | None, expires_at: float, size: int) -> None:
        self.value = value
        self.error = error
        self.expires_at = expires_at
        self.size = size


class _ReadFlight:
    def __init__(self, *, force: bool) -> None:
        self.event = threading.Event()
        self.value: object = None
        self.error: Exception | None = None
        self.force = force
        self.force_requested = False


class BoundedGitHubReadCache:
    """Share bounded, short-lived immutable GitHub read results across poll workers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[object, ...], _CacheRecord] = OrderedDict()
        self._flights: dict[tuple[object, ...], _ReadFlight] = {}
        self._size_bytes = 0
        self._active_scope = ""
        self._scope_generation = 0

    def activate_scope(self, scope: str) -> int:
        with self._lock:
            if self._active_scope != scope:
                self._active_scope = scope
                self._scope_generation += 1
                self._entries.clear()
                self._size_bytes = 0
            return self._scope_generation

    def read(self, *, key: ReadKey, loader: Callable[[], T], ttl_s: float, auth_expires_at: float, force: bool) -> T:
        while True:
            with self._lock:
                now_s = time.monotonic()
                self._expire_locked(now_s)
                record = self._entries.get(key)
                if force:
                    self._remove_locked(key)
                elif record is not None and record.expires_at > now_s:
                    self._entries.move_to_end(key)
                    if record.error is not None:
                        raise record.error
                    return cast(T, copy.copy(record.value))

                flight = self._flights.get(key)
                is_owner = flight is None
                if flight is None:
                    flight = _ReadFlight(force=force)
                    self._flights[key] = flight
                    generation = self._scope_generation
                else:
                    if force and not flight.force:
                        flight.force_requested = True
                    generation = self._scope_generation

            if not is_owner:
                flight.event.wait()
                if force and not flight.force:
                    continue
                if flight.error is not None:
                    raise flight.error
                return cast(T, copy.copy(flight.value))

            try:
                value = loader()
            except Exception as exc:
                with self._lock:
                    flight.error = exc
                    expires_at = min(time.monotonic() + _ERROR_TTL_S, auth_expires_at)
                    if (
                        not flight.force_requested
                        and generation == self._scope_generation
                        and expires_at > time.monotonic()
                    ):
                        self._store_locked(key, _CacheRecord(None, exc, expires_at, 0))
                    self._flights.pop(key, None)
                    flight.event.set()
                raise
            else:
                with self._lock:
                    flight.value = value
                    expires_at = min(time.monotonic() + max(0.0, ttl_s), auth_expires_at)
                    size = _estimate_size(value)
                    if (
                        not flight.force_requested
                        and generation == self._scope_generation
                        and size <= _MAX_CACHE_VALUE_BYTES
                        and expires_at > time.monotonic()
                    ):
                        self._store_locked(key, _CacheRecord(value, None, expires_at, size))
                    self._flights.pop(key, None)
                    flight.event.set()
                return copy.copy(value)

    def _remove_locked(self, key: ReadKey) -> None:
        record = self._entries.pop(key, None)
        if record is not None:
            self._size_bytes -= record.size

    def _store_locked(self, key: tuple[object, ...], record: _CacheRecord) -> None:
        previous = self._entries.pop(key, None)
        if previous is not None:
            self._size_bytes -= previous.size
        self._entries[key] = record
        self._size_bytes += record.size
        while len(self._entries) > _MAX_CACHE_ENTRIES or self._size_bytes > _MAX_CACHE_BYTES:
            _, removed = self._entries.popitem(last=False)
            self._size_bytes -= removed.size

    def _expire_locked(self, now_s: float) -> None:
        expired = [key for key, record in self._entries.items() if record.expires_at <= now_s]
        for key in expired:
            record = self._entries.pop(key)
            self._size_bytes -= record.size


def _estimate_size(value: object) -> int:
    seen: set[int] = set()

    def visit(current: object) -> int:
        current_id = id(current)
        if current_id in seen:
            return 0
        seen.add(current_id)
        size = sys.getsizeof(current)
        if isinstance(current, dict):
            mapping = cast(dict[object, object], current)
            size += sum(visit(key) + visit(item) for key, item in mapping.items())
        elif isinstance(current, (list, tuple, set, frozenset)):
            size += sum(
                visit(item)
                for item in cast(list[object] | tuple[object, ...] | set[object] | frozenset[object], current)
            )
        elif is_dataclass(current):
            size += sum(visit(getattr(current, field.name)) for field in fields(current))
        return size

    return visit(value)


_read_cache = BoundedGitHubReadCache()
_active_session: ContextVar[GitHubPollingReadSession | None] = ContextVar("github_polling_read_session", default=None)


class GitHubPollingReadSession:
    """Lazily validate auth in a worker and share account-scoped polling reads."""

    def __init__(self, *, force: bool = False, on_scope_observed: ScopeObserver | None = None) -> None:
        self.force = bool(force)
        self._on_scope_observed = on_scope_observed
        self._lock = threading.Lock()
        self._snapshot: GhAuthSnapshot | None = None
        self._snapshot_error: Exception | None = None
        self._scope_reported = False
        self._reported_scope: str | None = None

    @contextmanager
    def activate(self) -> Generator[None, None, None]:
        token = _active_session.set(self)
        try:
            yield
        finally:
            _active_session.reset(token)

    def snapshot(self) -> GhAuthSnapshot:
        with self._lock:
            if self._snapshot_error is not None:
                raise self._snapshot_error
            try:
                snapshot = get_gh_auth_snapshot(timeout_s=10.0, use_cache=True, background=True)
                self._validate_snapshot(snapshot)
            except Exception as exc:
                _read_cache.activate_scope("")
                self._report_scope(None)
                self._snapshot_error = exc
                raise
            if self._snapshot is not None and snapshot.cache_scope != self._snapshot.cache_scope:
                _read_cache.activate_scope(str(snapshot.cache_scope))
                self._report_scope(snapshot.cache_scope)
                self._snapshot_error = GhManagementError(
                    "GitHub auth context changed during polling; discarded stale results"
                )
                raise self._snapshot_error
            self._snapshot = snapshot
            _read_cache.activate_scope(str(snapshot.cache_scope))
            self._report_scope(snapshot.cache_scope)
            return snapshot

    def validate_current_scope(self) -> str:
        snapshot = self.snapshot()
        return str(snapshot.cache_scope)

    def validate_if_active(self) -> str | None:
        with self._lock:
            if self._snapshot_error is not None:
                raise self._snapshot_error
            active = self._snapshot is not None
        return self.validate_current_scope() if active else None

    def read(self, *, key: tuple[object, ...], loader: Callable[[], T], ttl_s: float) -> T:
        snapshot = self.snapshot()
        host = (os.environ.get("GH_HOST") or "github.com").strip().lower()
        scoped_key = (snapshot.cache_scope, host, *key)
        with push_rate_limit_scope((snapshot.login, host)):
            return _read_cache.read(
                key=scoped_key,
                loader=loader,
                ttl_s=ttl_s,
                auth_expires_at=snapshot.expires_at,
                force=self.force,
            )

    @staticmethod
    def _validate_snapshot(snapshot: GhAuthSnapshot) -> None:
        if snapshot.error != GhAuthError.NONE:
            raise GhManagementError(f"GitHub authentication unavailable ({snapshot.error.value})")
        if not snapshot.authenticated or not snapshot.login:
            raise GhManagementError("GitHub CLI is not authenticated; sign in before polling work items")
        if not snapshot.cache_scope:
            raise GhManagementError("GitHub authentication scope is unavailable; polling was skipped")
        if snapshot.expires_at <= time.monotonic():
            raise GhManagementError("GitHub authentication snapshot expired; polling was skipped")

    def _report_scope(self, scope: str | None) -> None:
        if self._scope_reported and self._reported_scope == scope:
            return
        self._scope_reported = True
        self._reported_scope = scope
        if self._on_scope_observed is not None:
            self._on_scope_observed(scope)


@contextmanager
def use_polling_read_session(session: GitHubPollingReadSession) -> Generator[None, None, None]:
    with session.activate():
        yield


@contextmanager
def polling_api_scope() -> Generator[None, None, None]:
    session = _active_session.get()
    if session is None:
        yield
        return
    snapshot = session.snapshot()
    host = (os.environ.get("GH_HOST") or "github.com").strip().lower()
    with push_rate_limit_scope((snapshot.login, host)):
        yield


def read_polling_value(*, key: tuple[object, ...], loader: Callable[[], T], ttl_s: float) -> T:
    session = _active_session.get()
    if session is None:
        return loader()
    return session.read(key=key, loader=loader, ttl_s=ttl_s)


def validate_polling_scope() -> str | None:
    session = _active_session.get()
    return None if session is None else session.validate_if_active()
