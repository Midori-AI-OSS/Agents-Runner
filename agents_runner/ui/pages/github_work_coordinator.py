from __future__ import annotations

import threading
import time

from dataclasses import dataclass
from dataclasses import replace
from typing import Any, cast

from PySide6.QtCore import QObject
from PySide6.QtCore import QTimer
from PySide6.QtCore import Signal

from agents_runner.environments import Environment
from agents_runner.environments import GitHubRepoContext
from agents_runner.environments import resolve_environment_github_repo
from agents_runner.gh.git_ops import parse_github_url
from agents_runner.gh.work_items import GitHubWorkItem
from agents_runner.gh.work_items import list_open_issues
from agents_runner.gh.work_items import list_open_pull_requests
from agents_runner.gh.rate_limiter import Priority
from agents_runner.gh.polling_state import get_polling_state_store
from agents_runner.ui.pages.github_auto_review import AutoReviewCollector
from agents_runner.ui.pages.github_work_auto_review import GitHubWorkAutoReviewDispatcher
from agents_runner.ui.pages.github_work_auto_review import GitHubWorkAutoReviewHooks
from agents_runner.ui.pages.github_work_polling import GitHubWorkFetchResult
from agents_runner.ui.pages.github_work_polling import GitHubWorkFetchRequest
from agents_runner.ui.pages.github_work_polling import GitHubWorkPoller
from agents_runner.ui.pages.github_work_polling import GitHubWorkPollerHooks
from midori_ai_logger import MidoriAiLogger

logger = MidoriAiLogger(channel=None, name=__name__)


@dataclass(frozen=True)
class GitHubWorkCacheEntry:
    item_type: str
    env_id: str
    items: list[GitHubWorkItem]
    repo_context: GitHubRepoContext | None
    error: str
    fetched_at: float
    expires_at: float
    refreshing: bool = False
    auth_scope: str | None = None


class GitHubWorkCoordinator(QObject):
    cache_updated = Signal(str, str)
    auto_review_requested = Signal(str, object)
    task_completed = Signal(str)

    _fetch_completed = Signal(object)
    _cycle_finished = Signal()

    _CACHE_TTL_S = 45.0
    _ERROR_TTL_S = 5.0

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._settings: dict[str, object] = {}
        self._settings_initialized = False
        self._config_generation = 0
        self._environments: dict[str, Environment] = {}
        self._environment_fingerprints: dict[str, tuple[object, ...]] = {}
        self._environment_generations: dict[str, int] = {}
        self._repo_context_cache: dict[str, tuple[int, GitHubRepoContext | None, float]] = {}
        self._cache: dict[tuple[str, str], GitHubWorkCacheEntry] = {}
        self._inflight_keys: set[tuple[str, str]] = set()
        self._inflight_events: dict[tuple[str, str], threading.Event] = {}
        self._pending_forced_refresh: set[tuple[str, str]] = set()
        self._observed_auth_scope: str | None = None
        self._has_observed_auth_scope = False

        self._auto_review = AutoReviewCollector(
            store=get_polling_state_store(),
            settings_provider=lambda: self._settings,
            environments_provider=lambda: self._environments,
        )
        self._auto_review_seeded = False
        self._active_task_by_item: dict[str, float] = {}

        self._state_lock = threading.Lock()
        self._poll_cycle_running = False
        self._task_dispatcher = GitHubWorkAutoReviewDispatcher(
            GitHubWorkAutoReviewHooks(
                collector=self._auto_review,
                request_task=self.auto_review_requested.emit,
                is_item_active=self._is_task_active,
                mark_item_active=self._mark_task_active,
            )
        )

        self._poller = GitHubWorkPoller(
            GitHubWorkPollerHooks(
                get_environment=self._get_environment_state,
                resolve_repo=self._resolve_repository_context,
                needs_refresh=self._needs_refresh,
                is_inflight=lambda item_type, env_id: self._is_key_inflight(
                    self._cache_key(item_type=item_type, env_id=env_id)
                ),
                begin_fetch=lambda item_type, env_id: self._begin_fetch(
                    key=self._cache_key(item_type=item_type, env_id=env_id)
                ),
                is_current=self._is_result_current,
                fetch_pull_requests=lambda owner, repo, limit: list_open_pull_requests(owner, repo, limit=limit),
                fetch_issues=lambda owner, repo, limit: list_open_issues(owner, repo, limit=limit),
                collect_auto_reviews=lambda env, context, items, is_current: self._auto_review.collect(
                    env=env,
                    repo_owner=context.repo_owner,
                    repo_name=context.repo_name,
                    items=items,
                    is_current=is_current,
                ),
                apply_auto_reaction=lambda context, review: self._auto_review.apply_candidate_reaction(
                    context.repo_owner, context.repo_name, review
                ),
                dispatch_auto_reviews=lambda env_id, context, reviews: self._task_dispatcher.dispatch(
                    env_id=env_id, repo_context=context, reviews=reviews
                ),
                is_auth_scope_current=self._is_auth_scope_current,
                seed_auto_reviews=self._seed_auto_reviews,
                auth_scope_observed=self._auth_scope_observed,
                emit_result=self._fetch_completed.emit,
            ),
        )

        self._poll_timer = QTimer(self)
        self._poll_timer.setSingleShot(False)
        self._poll_timer.timeout.connect(self._on_poll_timer_tick)

        self._startup_timer = QTimer(self)
        self._startup_timer.setSingleShot(True)
        self._startup_timer.timeout.connect(self._on_startup_timer_tick)
        self._startup_poll_started = False

        self._fetch_completed.connect(self._on_fetch_completed)
        self._cycle_finished.connect(self._on_cycle_finished)

    def set_settings_data(self, settings_data: dict[str, object]) -> None:
        previous_global_polling_enabled = self.is_global_polling_enabled() if self._settings_initialized else None
        updated_settings = dict(settings_data or {})
        with self._state_lock:
            if updated_settings != self._settings:
                self._config_generation += 1
            self._settings = updated_settings
        self._poll_timer.setInterval(self._poll_interval_s() * 1000)
        runtime_enable_requested = bool(
            self._settings_initialized and previous_global_polling_enabled is False and self.is_global_polling_enabled()
        )
        self._reconfigure_polling_timers(start_immediately=runtime_enable_requested)
        self._settings_initialized = True

    def set_environments(self, environments: dict[str, Environment]) -> None:
        updated = dict(environments or {})
        with self._state_lock:
            new_fingerprints = {env_id: self._environment_fingerprint(env) for env_id, env in updated.items()}
            changed_ids = {
                env_id
                for env_id in set(self._environment_fingerprints) | set(new_fingerprints)
                if self._environment_fingerprints.get(env_id) != new_fingerprints.get(env_id)
            }
            self._environments = updated
            for env_id in changed_ids:
                self._environment_generations[env_id] = self._environment_generations.get(env_id, 0) + 1
                self._repo_context_cache.pop(env_id, None)
                self._pending_forced_refresh = {key for key in self._pending_forced_refresh if key[1] != env_id}
                for key in [key for key in self._cache if key[1] == env_id]:
                    self._cache.pop(key, None)
            self._environment_fingerprints = new_fingerprints
            if changed_ids:
                self._config_generation += 1
        self._reconfigure_polling_timers()

    def get_cache_entry(self, *, item_type: str, env_id: str) -> GitHubWorkCacheEntry | None:
        key = self._cache_key(item_type=item_type, env_id=env_id)
        with self._state_lock:
            entry = self._cache.get(key)
        return entry

    def request_refresh(self, *, item_type: str, env_id: str, force: bool) -> None:
        normalized_env = str(env_id or "").strip()
        if not normalized_env:
            return
        normalized_type = self._normalize_item_type(item_type)
        key = self._cache_key(item_type=normalized_type, env_id=normalized_env)
        entry = self.get_cache_entry(item_type=normalized_type, env_id=normalized_env)
        now = time.time()
        if not force and entry is not None and entry.expires_at > now:
            return
        if entry is not None and entry.refreshing:
            if force:
                with self._state_lock:
                    self._pending_forced_refresh.add(key)
            return
        if not self._begin_fetch(key=key):
            if force:
                with self._state_lock:
                    self._pending_forced_refresh.add(key)
            return
        fetch_priority = Priority.HIGH if force else Priority.LOW
        _, env_generation = self._get_environment_state(normalized_env)
        config_generation = self._config_generation
        request = GitHubWorkFetchRequest(
            item_type=normalized_type,
            env_id=normalized_env,
            env_generation=env_generation,
            config_generation=config_generation,
            force=force,
            priority=fetch_priority,
        )
        threading.Thread(
            target=self._poller.fetch_one,
            args=(request,),
            daemon=True,
        ).start()

    def request_refresh_if_stale(self, *, item_type: str, env_id: str) -> None:
        normalized_env = str(env_id or "").strip()
        if not normalized_env:
            return
        normalized_type = self._normalize_item_type(item_type)
        entry = self.get_cache_entry(item_type=normalized_type, env_id=normalized_env)
        if entry is None:
            self.request_refresh(
                item_type=normalized_type,
                env_id=normalized_env,
                force=False,
            )
            return
        if entry.refreshing:
            return
        if entry.expires_at <= time.time():
            self.request_refresh(
                item_type=normalized_type,
                env_id=normalized_env,
                force=False,
            )

    def notify_task_completed(self, *, item_key: str) -> None:
        normalized = str(item_key or "").strip()
        if not normalized:
            return
        with self._state_lock:
            self._active_task_by_item.pop(normalized, None)
        try:
            repo, item_type, number_text = normalized.split(":", 2)
            owner, name = repo.split("/", 1)
            number = int(number_text)
            store = self._auto_review.store
            if store is not None:
                store.ack_item_mentions(
                    repo=f"{owner}/{name}", item_type=item_type, number=number, now_epoch=time.time()
                )
        except Exception as exc:
            self._auto_review._warn_once(
                key="store_ack", message=f"[github-auto-review] polling state acknowledgement failed: {exc}"
            )

    def is_global_polling_enabled(self) -> bool:
        return bool(self._settings.get("github_polling_enabled") or False)

    def is_polling_effective_for_env(self, env_id: str) -> bool:
        if not self.is_global_polling_enabled():
            return False
        env = self._environments.get(str(env_id or "").strip())
        if env is None:
            return False
        workspace_type = str(env.workspace_type or "").strip().lower()
        target = str(env.workspace_target or "").strip()
        if workspace_type == "mounted":
            with self._state_lock:
                generation = self._environment_generations.get(env.env_id, 0)
                cached_context = self._repo_context_cache.get(env.env_id)
            if cached_context is not None and cached_context[0] == generation and cached_context[2] > time.monotonic():
                return cached_context[1] is not None
            return bool(target)
        if workspace_type != "cloned" or not target:
            return False
        owner, repo = parse_github_url(target)
        return bool(owner and repo)

    def _reconfigure_polling_timers(self, *, start_immediately: bool = False) -> None:
        if not self.is_global_polling_enabled():
            self._poll_timer.stop()
            self._startup_timer.stop()
            self._startup_poll_started = False
            return

        self._poll_timer.setInterval(self._poll_interval_s() * 1000)
        if self._startup_poll_started:
            if not self._poll_timer.isActive():
                self._poll_timer.start()
            return

        if start_immediately:
            self._startup_timer.stop()
            self._startup_poll_started = True
            self._start_poll_cycle()
            if not self._poll_timer.isActive():
                self._poll_timer.start()
            return

        delay_s = self._startup_delay_s()
        if delay_s <= 0:
            self._startup_poll_started = True
            self._start_poll_cycle()
            if not self._poll_timer.isActive():
                self._poll_timer.start()
            return

        if not self._startup_timer.isActive():
            self._startup_timer.start(delay_s * 1000)

    def _on_startup_timer_tick(self) -> None:
        if not self.is_global_polling_enabled():
            return
        self._startup_poll_started = True
        self._start_poll_cycle()
        if not self._poll_timer.isActive():
            self._poll_timer.start()

    def _on_poll_timer_tick(self) -> None:
        self._start_poll_cycle()

    def _start_poll_cycle(self) -> None:
        if not self.is_global_polling_enabled():
            return

        def _clear_cycle_running_flag() -> None:
            with self._state_lock:
                self._poll_cycle_running = False

        with self._state_lock:
            if self._poll_cycle_running:
                return
            self._poll_cycle_running = True

        try:
            env_ids = self._eligible_poll_environment_ids()
        except Exception:
            _clear_cycle_running_flag()
            return

        if not env_ids:
            _clear_cycle_running_flag()
            return

        try:
            threading.Thread(
                target=self._run_poll_cycle,
                args=(env_ids,),
                daemon=True,
            ).start()
        except Exception:
            _clear_cycle_running_flag()

    def _run_poll_cycle(self, env_ids: list[str]) -> None:
        try:
            self._poller.run_cycle(env_ids, config_generation=self._config_generation)
        finally:
            self._cycle_finished.emit()

    def _begin_fetch(self, *, key: tuple[str, str]) -> bool:
        with self._state_lock:
            if key in self._inflight_keys:
                return False
            self._inflight_keys.add(key)
            event = self._inflight_events.get(key)
            if event is not None:
                event.clear()
            else:
                self._inflight_events[key] = threading.Event()

            current = self._cache.get(key)
            if current is None:
                self._cache[key] = GitHubWorkCacheEntry(
                    item_type=key[0],
                    env_id=key[1],
                    items=[],
                    repo_context=None,
                    error="",
                    fetched_at=0.0,
                    expires_at=0.0,
                    refreshing=True,
                )
            else:
                self._cache[key] = replace(current, refreshing=True)
        return True

    def _is_key_inflight(self, key: tuple[str, str]) -> bool:
        with self._state_lock:
            return key in self._inflight_keys

    def _on_fetch_completed(self, result: object) -> None:
        if not isinstance(result, GitHubWorkFetchResult):
            return
        item_type = result.item_type
        env_id = result.env_id
        key = self._cache_key(item_type=item_type, env_id=env_id)
        now_s = time.time()
        stale_result = False
        pending_force = False

        with self._state_lock:
            previous = self._cache.get(key)
            self._inflight_keys.discard(key)
            event = self._inflight_events.pop(key, None)
            if event is not None:
                event.set()
            pending_force = key in self._pending_forced_refresh
            self._pending_forced_refresh.discard(key)

            current_generation = self._environment_generations.get(env_id, 0)
            auth_scope_mismatch = result.auth_scope is not None and result.auth_scope != self._observed_auth_scope
            if (
                result.env_generation != current_generation
                or result.config_generation != self._config_generation
                or env_id not in self._environments
                or auth_scope_mismatch
                or (bool(result.auto_reviews) and result.auth_scope is None)
            ):
                stale_result = True
                if previous is not None and previous.refreshing:
                    self._cache.pop(key, None)
            else:
                same_scope = bool(result.auth_scope and previous and previous.auth_scope == result.auth_scope)
                same_repo = bool(
                    previous
                    and previous.repo_context
                    and result.repo_context
                    and self._same_repo(previous.repo_context, result.repo_context)
                )
                if result.error:
                    keep_previous = same_scope and (same_repo or result.repo_context is None)
                    if keep_previous and previous is not None:
                        items = list(result.items or previous.items)
                    elif result.auth_scope and result.repo_context is not None:
                        items = list(result.items)
                    else:
                        items = []
                    context = result.repo_context or (
                        previous.repo_context if keep_previous and previous is not None else None
                    )
                    entry = GitHubWorkCacheEntry(
                        item_type=item_type,
                        env_id=env_id,
                        items=items,
                        repo_context=context,
                        error=str(result.error or "").strip(),
                        fetched_at=now_s,
                        expires_at=now_s + self._ERROR_TTL_S,
                        auth_scope=result.auth_scope,
                        refreshing=False,
                    )
                else:
                    entry = GitHubWorkCacheEntry(
                        item_type=item_type,
                        env_id=env_id,
                        items=list(result.items),
                        repo_context=result.repo_context,
                        error="",
                        fetched_at=now_s,
                        expires_at=now_s + self._CACHE_TTL_S,
                        auth_scope=result.auth_scope,
                        refreshing=False,
                    )

                self._cache[key] = entry

        if stale_result:
            self.cache_updated.emit(item_type, env_id)
            if pending_force:
                self.request_refresh(item_type=item_type, env_id=env_id, force=True)
            return
        self.cache_updated.emit(item_type, env_id)
        if pending_force:
            self.request_refresh(item_type=item_type, env_id=env_id, force=True)

    @staticmethod
    def _same_repo(left: GitHubRepoContext, right: GitHubRepoContext) -> bool:
        return (
            left.repo_owner.casefold() == right.repo_owner.casefold()
            and left.repo_name.casefold() == right.repo_name.casefold()
        )

    @staticmethod
    def _environment_fingerprint(env: Environment) -> tuple[object, ...]:
        return (
            env.workspace_type,
            env.workspace_target,
            env.github_polling_enabled,
            env.github_poll_inactive_filter_mode,
            env.github_poll_inactive_max_age_days,
            tuple(env.agentsnova_trusted_users_env),
            env.agentsnova_trusted_mode,
            env.agentsnova_auto_review_mode,
            env.agentsnova_auto_reactions_mode,
            env.agentsnova_marker_comment_mode,
        )

    def _get_environment_state(self, env_id: str) -> tuple[Environment | None, int]:
        with self._state_lock:
            return self._environments.get(env_id), self._environment_generations.get(env_id, 0)

    def _resolve_repository_context(self, env: Environment | None, generation: int) -> GitHubRepoContext | None:
        if env is None:
            return None
        env_id = str(env.env_id or "").strip()
        with self._state_lock:
            cached = self._repo_context_cache.get(env_id)
            if cached is not None and cached[0] == generation and cached[2] > time.monotonic():
                return cached[1]
        context = resolve_environment_github_repo(env)
        with self._state_lock:
            if self._environment_generations.get(env_id, 0) == generation and env_id in self._environments:
                ttl_s = 30.0 if context is not None else 5.0
                self._repo_context_cache[env_id] = (generation, context, time.monotonic() + ttl_s)
        return context

    def _needs_refresh(self, item_type: str, env_id: str) -> bool:
        entry = self.get_cache_entry(item_type=item_type, env_id=env_id)
        return entry is None or entry.expires_at <= time.time()

    def _is_result_current(self, env_id: str, env_generation: int, config_generation: int) -> bool:
        with self._state_lock:
            return (
                env_id in self._environments
                and self._environment_generations.get(env_id, 0) == env_generation
                and self._config_generation == config_generation
            )

    def _seed_auto_reviews(self) -> None:
        with self._state_lock:
            if self._auto_review_seeded:
                return
            self._auto_review.seed_from_store(now_epoch=time.time())
            self._auto_review_seeded = True

    def _auth_scope_observed(self, auth_scope: str | None) -> None:
        changed: list[tuple[str, str]] = []
        with self._state_lock:
            self._observed_auth_scope = auth_scope
            self._has_observed_auth_scope = True
            for key, entry in list(self._cache.items()):
                if entry.auth_scope == auth_scope:
                    continue
                if entry.auth_scope is None and not entry.items:
                    continue
                self._cache.pop(key, None)
                changed.append(key)
        for item_type, env_id in changed:
            self.cache_updated.emit(item_type, env_id)

    def _is_auth_scope_current(self, auth_scope: str | None) -> bool:
        with self._state_lock:
            return bool(auth_scope) and self._has_observed_auth_scope and self._observed_auth_scope == auth_scope

    def _is_task_active(self, item_key: str) -> bool:
        with self._state_lock:
            return item_key in self._active_task_by_item

    def _mark_task_active(self, item_key: str) -> None:
        with self._state_lock:
            self._active_task_by_item[item_key] = time.time()

    @staticmethod
    def _normalize_item_type(value: object) -> str:
        normalized = str(value or "").strip().lower()
        return "pr" if normalized == "pr" else "issue"

    @staticmethod
    def _cache_key(*, item_type: str, env_id: str) -> tuple[str, str]:
        return (str(item_type or "").strip().lower(), str(env_id or "").strip())

    def _eligible_poll_environment_ids(self) -> list[str]:
        ordered = sorted(
            self._environments.values(),
            key=lambda env: (str(env.name or env.env_id).lower(), str(env.env_id)),
        )
        env_ids: list[str] = []
        for env in ordered:
            env_id = str(env.env_id or "").strip()
            if not env_id:
                continue
            if not self.is_polling_effective_for_env(env_id):
                continue
            env_ids.append(env_id)
        return env_ids

    def _poll_interval_s(self) -> int:
        try:
            interval = int(cast(Any, self._settings.get("github_poll_interval_s", 30)))
        except Exception:
            interval = 30
        return max(5, interval)

    def _startup_delay_s(self) -> int:
        try:
            delay = int(cast(Any, self._settings.get("github_poll_startup_delay_s", 35)))
        except Exception:
            delay = 35
        return max(0, delay)

    def _on_cycle_finished(self) -> None:
        with self._state_lock:
            self._poll_cycle_running = False
