from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import as_completed
from dataclasses import dataclass
from typing import Callable

from agents_runner.environments import Environment
from agents_runner.environments import GitHubRepoContext
from agents_runner.gh.rate_limiter import Priority
from agents_runner.gh.rate_limiter import push_priority
from agents_runner.gh.work_items import GitHubWorkItem
from agents_runner.gh.polling_reads import GitHubPollingReadSession
from agents_runner.gh.polling_reads import use_polling_read_session
from agents_runner.gh.polling_reads import validate_polling_scope


@dataclass(frozen=True)
class GitHubWorkFetchResult:
    item_type: str
    env_id: str
    env_generation: int
    config_generation: int
    items: list[GitHubWorkItem]
    repo_context: GitHubRepoContext | None
    error: str
    auto_reviews: list[dict[str, object]]
    auth_scope: str | None


class GitHubWorkPoller:
    """Run GitHub reads off the UI thread and share them by repository and auth scope."""

    def __init__(
        self,
        *,
        get_environment: Callable[[str], tuple[Environment | None, int]],
        resolve_repo: Callable[[Environment | None, int], GitHubRepoContext | None],
        needs_refresh: Callable[[str, str], bool],
        is_inflight: Callable[[str, str], bool],
        begin_fetch: Callable[[str, str], bool],
        is_current: Callable[[str, int, int], bool],
        fetch_pull_requests: Callable[[str, str, int], list[GitHubWorkItem]],
        fetch_issues: Callable[[str, str, int], list[GitHubWorkItem]],
        collect_auto_reviews: Callable[
            [Environment | None, GitHubRepoContext, list[GitHubWorkItem], Callable[[], bool]],
            list[dict[str, object]],
        ],
        seed_auto_reviews: Callable[[], None],
        auth_scope_observed: Callable[[str | None], None],
        emit_result: Callable[[GitHubWorkFetchResult], None],
    ) -> None:
        self._get_environment = get_environment
        self._resolve_repo = resolve_repo
        self._needs_refresh = needs_refresh
        self._is_inflight = is_inflight
        self._begin_fetch = begin_fetch
        self._is_current = is_current
        self._fetch_pull_requests = fetch_pull_requests
        self._fetch_issues = fetch_issues
        self._collect_auto_reviews = collect_auto_reviews
        self._seed_auto_reviews = seed_auto_reviews
        self._auth_scope_observed = auth_scope_observed
        self._emit_result = emit_result

    def run_cycle(self, env_ids: list[str], *, config_generation: int) -> None:
        repo_groups: dict[str, list[tuple[str, int, GitHubRepoContext, tuple[str, ...]]]] = {}
        unresolved: list[tuple[str, int, tuple[str, ...], str]] = []

        for env_id in env_ids:
            env, env_generation = self._get_environment(env_id)
            if env is None:
                continue
            stale_types = tuple(
                item_type
                for item_type in ("pr", "issue")
                if self._needs_refresh(item_type, env_id) and not self._is_inflight(item_type, env_id)
            )
            if not stale_types:
                continue
            started_types = tuple(item_type for item_type in stale_types if self._begin_fetch(item_type, env_id))
            if not started_types:
                continue
            try:
                context = self._resolve_repo(env, env_generation)
            except Exception as exc:
                unresolved.append((env_id, env_generation, started_types, str(exc)))
                continue
            if context is None:
                unresolved.append((env_id, env_generation, started_types, ""))
                continue
            repo_key = f"{context.repo_owner.strip().lower()}/{context.repo_name.strip().lower()}"
            repo_groups.setdefault(repo_key, []).append((env_id, env_generation, context, started_types))

        for env_id, env_generation, item_types, error in unresolved:
            for item_type in item_types:
                self._emit_result(
                    GitHubWorkFetchResult(
                        item_type=item_type,
                        env_id=env_id,
                        env_generation=env_generation,
                        config_generation=config_generation,
                        items=[],
                        repo_context=None,
                        error=error,
                        auto_reviews=[],
                        auth_scope=None,
                    )
                )

        if not repo_groups:
            return

        session = GitHubPollingReadSession(on_scope_observed=self._auth_scope_observed)
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="github-work-poll") as executor:
            futures = [
                executor.submit(self._poll_repo_group, contexts, session, config_generation)
                for contexts in repo_groups.values()
            ]
            for future in as_completed(futures):
                future.result()

    def fetch_one(
        self,
        *,
        item_type: str,
        env_id: str,
        env_generation: int,
        config_generation: int,
        force: bool,
        priority: Priority,
    ) -> None:
        env, current_generation = self._get_environment(env_id)
        if env is None or current_generation != env_generation:
            self._emit_result(
                self._result(item_type, env_id, env_generation, config_generation, [], None, "", [], None)
            )
            return
        if not self._is_current(env_id, env_generation, config_generation):
            self._emit_result(
                self._result(item_type, env_id, env_generation, config_generation, [], None, "", [], None)
            )
            return

        try:
            context = self._resolve_repo(env, env_generation)
        except Exception as exc:
            self._emit_result(
                self._result(item_type, env_id, env_generation, config_generation, [], None, str(exc), [], None)
            )
            return
        if context is None:
            error = "transient repo detection unavailable" if env.workspace_type == "mounted" else ""
            self._emit_result(
                self._result(item_type, env_id, env_generation, config_generation, [], None, error, [], None)
            )
            return
        if not self._is_current(env_id, env_generation, config_generation):
            self._emit_result(
                self._result(item_type, env_id, env_generation, config_generation, [], context, "", [], None)
            )
            return

        session = GitHubPollingReadSession(force=force, on_scope_observed=self._auth_scope_observed)
        items: list[GitHubWorkItem] = []
        auto_reviews: list[dict[str, object]] = []
        error = ""
        auth_scope: str | None = None
        with push_priority(priority), use_polling_read_session(session):
            try:
                items = self._fetch_items(item_type, context)
                self._seed_auto_reviews()
                if self._is_current(env_id, env_generation, config_generation):
                    try:
                        auto_reviews = self._collect_auto_reviews(
                            env,
                            context,
                            items,
                            lambda: self._is_current(env_id, env_generation, config_generation),
                        )
                    except Exception as exc:
                        error = str(exc)
            except Exception as exc:
                error = str(exc)
            try:
                auth_scope = validate_polling_scope()
            except Exception as exc:
                error = str(exc)
                auth_scope = None
                items = []
                auto_reviews = []
        self._emit_result(
            self._result(
                item_type, env_id, env_generation, config_generation, items, context, error, auto_reviews, auth_scope
            )
        )

    def _poll_repo_group(
        self,
        env_contexts: list[tuple[str, int, GitHubRepoContext, tuple[str, ...]]],
        session: GitHubPollingReadSession,
        config_generation: int,
    ) -> None:
        context = env_contexts[0][2]
        with push_priority(Priority.LOW), use_polling_read_session(session):
            for item_type in ("pr", "issue"):
                active = [entry for entry in env_contexts if item_type in entry[3]]
                if not active:
                    continue
                current_active = [entry for entry in active if self._is_current(entry[0], entry[1], config_generation)]
                if not current_active:
                    for env_id, env_generation, env_context, _ in active:
                        self._emit_result(
                            self._result(
                                item_type, env_id, env_generation, config_generation, [], env_context, "", [], None
                            )
                        )
                    continue
                items: list[GitHubWorkItem] = []
                fetch_error = ""
                try:
                    items = self._fetch_items(item_type, context)
                    self._seed_auto_reviews()
                except Exception as exc:
                    fetch_error = str(exc)

                results: dict[str, list[dict[str, object]]] = {}
                errors: dict[str, str] = {}
                if not fetch_error:
                    for env_id, env_generation, env_context, _ in current_active:
                        if not self._is_current(env_id, env_generation, config_generation):
                            continue
                        env, current_generation = self._get_environment(env_id)
                        if env is None or current_generation != env_generation:
                            continue
                        try:
                            results[env_id] = self._collect_auto_reviews(
                                env,
                                env_context,
                                items,
                                lambda: self._is_current(env_id, env_generation, config_generation),
                            )
                        except Exception as exc:
                            errors[env_id] = str(exc)

                try:
                    auth_scope = validate_polling_scope()
                except Exception as exc:
                    auth_scope = None
                    fetch_error = str(exc)
                    items = []
                    results.clear()
                    errors.clear()

                for env_id, env_generation, env_context, _ in active:
                    self._emit_result(
                        self._result(
                            item_type,
                            env_id,
                            env_generation,
                            config_generation,
                            items,
                            env_context,
                            errors.get(env_id, fetch_error),
                            results.get(env_id, []),
                            auth_scope,
                        )
                    )

    def _fetch_items(self, item_type: str, context: GitHubRepoContext) -> list[GitHubWorkItem]:
        if item_type == "pr":
            return self._fetch_pull_requests(context.repo_owner, context.repo_name, 30)
        return self._fetch_issues(context.repo_owner, context.repo_name, 30)

    @staticmethod
    def _result(
        item_type: str,
        env_id: str,
        env_generation: int,
        config_generation: int,
        items: list[GitHubWorkItem],
        context: GitHubRepoContext | None,
        error: str,
        auto_reviews: list[dict[str, object]],
        auth_scope: str | None,
    ) -> GitHubWorkFetchResult:
        return GitHubWorkFetchResult(
            item_type=item_type,
            env_id=env_id,
            env_generation=env_generation,
            config_generation=config_generation,
            items=items,
            repo_context=context,
            error=error,
            auto_reviews=auto_reviews,
            auth_scope=auth_scope,
        )
