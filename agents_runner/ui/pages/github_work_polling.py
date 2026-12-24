from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import as_completed
from dataclasses import dataclass
from dataclasses import field
from typing import Callable

from agents_runner.environments import Environment
from agents_runner.environments import GitHubRepoContext
from agents_runner.gh.rate_limiter import Priority
from agents_runner.gh.rate_limiter import push_priority
from agents_runner.gh.work_items import GitHubComment
from agents_runner.gh.work_items import GitHubReview
from agents_runner.gh.work_items import GitHubWorkItem
from agents_runner.gh.work_items import has_issue_reaction
from agents_runner.gh.work_items import has_pull_request_review_reaction
from agents_runner.gh.work_items import list_issue_comments
from agents_runner.gh.work_items import list_pull_request_review_comments
from agents_runner.gh.work_items import list_pull_request_reviews
from agents_runner.gh.polling_reads import GitHubPollingReadSession
from agents_runner.gh.polling_reads import polling_api_scope
from agents_runner.gh.polling_reads import use_polling_read_session
from agents_runner.gh.polling_reads import validate_polling_scope
from agents_runner.prompts.github_prompting import has_agentsnova_mention

AutoReview = dict[str, object]
AutoReviews = list[AutoReview]
WorkItems = list[GitHubWorkItem]
ReviewsByEnvironment = dict[str, AutoReviews]
CandidateKey = tuple[str, int, str, str]
EnvironmentGetter = Callable[[str], tuple[Environment | None, int]]
RepoResolver = Callable[[Environment | None, int], GitHubRepoContext | None]
RefreshCheck = Callable[[str, str], bool]
WorkKeyCheck = Callable[[str, str], bool]
WorkKeyStart = Callable[[str, str], bool]
GenerationCheck = Callable[[str, int, int], bool]
WorkItemFetcher = Callable[[str, str, int], WorkItems]
ReviewCollector = Callable[[Environment | None, GitHubRepoContext, WorkItems, Callable[[], bool]], AutoReviews]
ReactionApplier = Callable[[GitHubRepoContext, AutoReview], None]
ReviewDispatcher = Callable[[str, GitHubRepoContext, AutoReviews], None]
AuthScopeCheck = Callable[[str | None], bool]
ScopeObserver = Callable[[str | None], None]
RepoGroup = list[tuple[str, int, GitHubRepoContext, tuple[str, ...]]]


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


ResultEmitter = Callable[[GitHubWorkFetchResult], None]


@dataclass(frozen=True)
class GitHubWorkFetchRequest:
    item_type: str
    env_id: str
    env_generation: int
    config_generation: int
    force: bool = False
    priority: Priority = Priority.LOW


@dataclass(frozen=True)
class GitHubWorkFetchData:
    items: WorkItems = field(default_factory=list)
    repo_context: GitHubRepoContext | None = None
    error: str = ""
    auto_reviews: AutoReviews = field(default_factory=list)
    auth_scope: str | None = None


@dataclass(frozen=True)
class CandidateValidation:
    reviews_by_environment: ReviewsByEnvironment
    items: WorkItems | None = None
    errors: dict[str, str] = field(default_factory=dict)
    error: str = ""


@dataclass(frozen=True)
class CandidateValidationRequest:
    item_type: str
    context: GitHubRepoContext
    reviews_by_environment: ReviewsByEnvironment


@dataclass(frozen=True)
class AutoReviewDispatchRequest:
    env_id: str
    env_generation: int
    config_generation: int
    context: GitHubRepoContext
    reviews: AutoReviews
    auth_scope: str | None


@dataclass(frozen=True)
class GitHubWorkPollerHooks:
    get_environment: EnvironmentGetter
    resolve_repo: RepoResolver
    needs_refresh: RefreshCheck
    is_inflight: WorkKeyCheck
    begin_fetch: WorkKeyStart
    is_current: GenerationCheck
    fetch_pull_requests: WorkItemFetcher
    fetch_issues: WorkItemFetcher
    collect_auto_reviews: ReviewCollector
    apply_auto_reaction: ReactionApplier
    dispatch_auto_reviews: ReviewDispatcher
    is_auth_scope_current: AuthScopeCheck
    seed_auto_reviews: Callable[[], None]
    auth_scope_observed: ScopeObserver
    emit_result: ResultEmitter


class GitHubWorkPoller:
    """Run GitHub reads off the UI thread and share them by repository and auth scope."""

    def __init__(self, hooks: GitHubWorkPollerHooks) -> None:
        self._get_environment = hooks.get_environment
        self._resolve_repo = hooks.resolve_repo
        self._needs_refresh = hooks.needs_refresh
        self._is_inflight = hooks.is_inflight
        self._begin_fetch = hooks.begin_fetch
        self._is_current = hooks.is_current
        self._fetch_pull_requests = hooks.fetch_pull_requests
        self._fetch_issues = hooks.fetch_issues
        self._collect_auto_reviews = hooks.collect_auto_reviews
        self._apply_auto_reaction = hooks.apply_auto_reaction
        self._dispatch_auto_reviews = hooks.dispatch_auto_reviews
        self._is_auth_scope_current = hooks.is_auth_scope_current
        self._seed_auto_reviews = hooks.seed_auto_reviews
        self._auth_scope_observed = hooks.auth_scope_observed
        self._emit_result = hooks.emit_result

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
                request = GitHubWorkFetchRequest(
                    item_type=item_type,
                    env_id=env_id,
                    env_generation=env_generation,
                    config_generation=config_generation,
                )
                self._emit_result(self._result(request, GitHubWorkFetchData(error=error)))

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

    def fetch_one(self, request: GitHubWorkFetchRequest) -> None:
        env, current_generation = self._get_environment(request.env_id)
        if env is None or current_generation != request.env_generation:
            self._emit_result(self._result(request, GitHubWorkFetchData()))
            return
        if not self._is_current(request.env_id, request.env_generation, request.config_generation):
            self._emit_result(self._result(request, GitHubWorkFetchData()))
            return

        try:
            context = self._resolve_repo(env, request.env_generation)
        except Exception as exc:
            self._emit_result(self._result(request, GitHubWorkFetchData(error=str(exc))))
            return
        if context is None:
            error = "transient repo detection unavailable" if env.workspace_type == "mounted" else ""
            self._emit_result(self._result(request, GitHubWorkFetchData(error=error)))
            return
        if not self._is_current(request.env_id, request.env_generation, request.config_generation):
            self._emit_result(self._result(request, GitHubWorkFetchData(repo_context=context)))
            return

        session = GitHubPollingReadSession(force=request.force, on_scope_observed=self._auth_scope_observed)
        items: list[GitHubWorkItem] = []
        auto_reviews: AutoReviews = []
        error = ""
        auth_scope: str | None = None
        with push_priority(request.priority), use_polling_read_session(session):
            try:
                items = self._fetch_items(request.item_type, context)
                self._seed_auto_reviews()
                if self._is_current(request.env_id, request.env_generation, request.config_generation):
                    try:
                        auto_reviews = self._collect_auto_reviews(
                            env,
                            context,
                            items,
                            lambda: self._is_current(request.env_id, request.env_generation, request.config_generation),
                        )
                    except Exception as exc:
                        error = str(exc)
            except Exception as exc:
                error = str(exc)
            if auto_reviews and not error:
                validation = self._validate_auto_reviews(
                    CandidateValidationRequest(request.item_type, context, {request.env_id: auto_reviews})
                )
                if validation.items is not None:
                    items = validation.items
                if validation.error:
                    error = validation.error
                    auto_reviews = []
                else:
                    auto_reviews = validation.reviews_by_environment.get(request.env_id, [])
                    error = validation.errors.get(request.env_id, error)
            try:
                auth_scope = validate_polling_scope()
            except Exception as exc:
                error = str(exc)
                auth_scope = None
                items = []
                auto_reviews = []
            if not error and auto_reviews:
                error = self._dispatch_validated_auto_reviews(
                    AutoReviewDispatchRequest(
                        request.env_id,
                        request.env_generation,
                        request.config_generation,
                        context,
                        auto_reviews,
                        auth_scope,
                    )
                )
        data = GitHubWorkFetchData(
            items=items,
            repo_context=context,
            error=error,
            auto_reviews=auto_reviews,
            auth_scope=auth_scope,
        )
        self._emit_result(self._result(request, data))

    def _poll_repo_group(self, contexts: RepoGroup, session: GitHubPollingReadSession, generation: int) -> None:
        config_generation = generation
        context = contexts[0][2]
        with push_priority(Priority.LOW), use_polling_read_session(session):
            for item_type in ("pr", "issue"):
                active = [entry for entry in contexts if item_type in entry[3]]
                if not active:
                    continue
                current_active = [entry for entry in active if self._is_current(entry[0], entry[1], config_generation)]
                if not current_active:
                    for env_id, env_generation, env_context, _ in active:
                        request = GitHubWorkFetchRequest(
                            item_type=item_type,
                            env_id=env_id,
                            env_generation=env_generation,
                            config_generation=config_generation,
                        )
                        data = GitHubWorkFetchData(repo_context=env_context)
                        self._emit_result(self._result(request, data))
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

                if any(results.values()):
                    validation = self._validate_auto_reviews(CandidateValidationRequest(item_type, context, results))
                    if validation.items is not None:
                        items = validation.items
                    if validation.error:
                        fetch_error = validation.error
                        results.clear()
                        errors.clear()
                    else:
                        results = validation.reviews_by_environment
                        errors.update(validation.errors)

                try:
                    auth_scope = validate_polling_scope()
                except Exception as exc:
                    auth_scope = None
                    fetch_error = str(exc)
                    items = []
                    results.clear()
                    errors.clear()

                if not fetch_error and auth_scope is not None:
                    for env_id, env_generation, env_context, _ in current_active:
                        env_reviews = results.get(env_id, [])
                        if not env_reviews or env_id in errors:
                            continue
                        error = self._dispatch_validated_auto_reviews(
                            AutoReviewDispatchRequest(
                                env_id,
                                env_generation,
                                config_generation,
                                env_context,
                                env_reviews,
                                auth_scope,
                            )
                        )
                        if error:
                            errors[env_id] = error

                for env_id, env_generation, env_context, _ in active:
                    request = GitHubWorkFetchRequest(
                        item_type=item_type,
                        env_id=env_id,
                        env_generation=env_generation,
                        config_generation=config_generation,
                    )
                    data = GitHubWorkFetchData(
                        items=items,
                        repo_context=env_context,
                        error=errors.get(env_id, fetch_error),
                        auto_reviews=results.get(env_id, []),
                        auth_scope=auth_scope,
                    )
                    self._emit_result(self._result(request, data))

    def _validate_auto_reviews(self, request: CandidateValidationRequest) -> CandidateValidation:
        item_type = request.item_type
        context = request.context
        reviews_by_environment = request.reviews_by_environment
        candidates: dict[CandidateKey, AutoReview] = {}
        candidates_by_environment: dict[str, list[tuple[CandidateKey, AutoReview]]] = {}
        for env_id, reviews in reviews_by_environment.items():
            env_candidates = candidates_by_environment.setdefault(env_id, [])
            for review in reviews:
                key = self._candidate_key(review)
                if key is not None:
                    candidates.setdefault(key, review)
                    env_candidates.append((key, review))
        if not candidates:
            return CandidateValidation({env_id: [] for env_id in reviews_by_environment})

        session = GitHubPollingReadSession(force=True, on_scope_observed=self._auth_scope_observed)
        live_items: WorkItems | None = None
        endpoint_rows: dict[tuple[str, int], Sequence[GitHubComment | GitHubReview]] = {}
        endpoint_errors: dict[tuple[str, int], str] = {}
        candidate_errors: dict[CandidateKey, str] = {}
        valid_keys: set[CandidateKey] = set()
        with use_polling_read_session(session):
            try:
                live_items = self._fetch_items(item_type, context)
                item_by_number = {item.number: item for item in live_items}
            except Exception as exc:
                return CandidateValidation({}, error=str(exc))

            endpoints = {(key[2], key[1]) for key in candidates if key[0] == item_type}
            for source, number in sorted(endpoints):
                try:
                    if source == "issue_comment":
                        rows: Sequence[GitHubComment | GitHubReview] = list_issue_comments(
                            context.repo_owner, context.repo_name, issue_number=number, limit=300, newest_first=True
                        )
                    elif source == "review_comment":
                        rows = list_pull_request_review_comments(
                            context.repo_owner, context.repo_name, pull_number=number, limit=300, newest_first=True
                        )
                    elif source == "review_body":
                        rows = list_pull_request_reviews(
                            context.repo_owner, context.repo_name, pull_number=number, limit=300, newest_first=True
                        )
                    else:
                        continue
                    endpoint_rows[(source, number)] = rows
                except Exception as exc:
                    endpoint_errors[(source, number)] = str(exc)

            for key, review in candidates.items():
                candidate_type, number, source, mention_key = key
                if candidate_type != item_type:
                    continue
                live_item = item_by_number.get(number)
                if live_item is None:
                    continue
                if source in {"pr_body", "issue_body"}:
                    if source != f"{item_type}_body":
                        continue
                    body = str(live_item.body or "")
                    title = str(live_item.title or "")
                    live_text = body if has_agentsnova_mention(body) else title
                    if not self._candidate_matches(review, live_text, live_item.author):
                        continue
                    try:
                        with polling_api_scope():
                            blocked = has_issue_reaction(
                                context.repo_owner, context.repo_name, issue_number=number, reaction="eyes"
                            )
                    except Exception as exc:
                        candidate_errors[key] = str(exc)
                        continue
                    if not blocked:
                        valid_keys.add(key)
                    continue

                endpoint = (source, number)
                if endpoint in endpoint_errors:
                    candidate_errors[key] = endpoint_errors[endpoint]
                    continue
                rows = endpoint_rows.get(endpoint, [])
                try:
                    anchor_id = int(mention_key.rsplit(":", 1)[-1])
                except (TypeError, ValueError):
                    continue
                if source == "review_body":
                    anchor = next(
                        (row for row in rows if isinstance(row, GitHubReview) and row.review_id == anchor_id), None
                    )
                else:
                    anchor = next(
                        (row for row in rows if isinstance(row, GitHubComment) and row.comment_id == anchor_id), None
                    )
                if anchor is None or not self._candidate_matches(review, anchor.body, anchor.author):
                    continue
                if isinstance(anchor, GitHubComment):
                    if anchor.reactions.eyes == 0:
                        valid_keys.add(key)
                    continue
                try:
                    with polling_api_scope():
                        blocked = has_pull_request_review_reaction(
                            context.repo_owner,
                            context.repo_name,
                            pull_number=number,
                            review_id=anchor_id,
                            reaction="eyes",
                        )
                except Exception as exc:
                    candidate_errors[key] = str(exc)
                    continue
                if not blocked:
                    valid_keys.add(key)

            try:
                validate_polling_scope()
            except Exception as exc:
                return CandidateValidation({}, live_items, error=str(exc))

        validated: ReviewsByEnvironment = {}
        errors: dict[str, str] = {}
        for env_id, env_candidates in candidates_by_environment.items():
            valid_reviews = [review for key, review in env_candidates if key in valid_keys]
            validated[env_id] = valid_reviews
            failed = next((candidate_errors[key] for key, _ in env_candidates if key in candidate_errors), "")
            if failed:
                errors[env_id] = failed
        return CandidateValidation(validated, live_items, errors)

    @staticmethod
    def _candidate_key(review: AutoReview) -> CandidateKey | None:
        try:
            number = int(str(review.get("number") or 0))
        except (TypeError, ValueError):
            return None
        item_type = "pr" if str(review.get("item_type") or "").strip().lower() == "pr" else "issue"
        source = str(review.get("trigger_source") or "").strip().lower()
        mention_key = str(review.get("mention_key") or "").strip()
        if number <= 0 or not source or not mention_key.startswith(f"{source}:"):
            return None
        return item_type, number, source, mention_key

    @staticmethod
    def _candidate_matches(review: AutoReview, live_text: str, live_author: str) -> bool:
        expected_text = str(review.get("mention_text") or "")
        expected_author = str(review.get("mention_author") or "").strip().lower()
        return bool(
            live_text == expected_text
            and has_agentsnova_mention(live_text)
            and expected_author
            and live_author.strip().lower() == expected_author
        )

    def _dispatch_validated_auto_reviews(self, request: AutoReviewDispatchRequest) -> str:
        env_id = request.env_id
        env_generation = request.env_generation
        config_generation = request.config_generation
        context = request.context
        reviews = request.reviews
        auth_scope = request.auth_scope
        if not self._is_current(env_id, env_generation, config_generation):
            return ""
        if not self._is_auth_scope_current(auth_scope):
            return ""
        for review in reviews:
            if bool(review.get("auto_reactions_enabled")):
                self._apply_auto_reaction(context, review)
        if not self._is_current(env_id, env_generation, config_generation):
            return ""
        if not self._is_auth_scope_current(auth_scope):
            return ""
        try:
            self._dispatch_auto_reviews(env_id, context, reviews)
        except Exception as exc:
            return str(exc)
        return ""

    def _fetch_items(self, item_type: str, context: GitHubRepoContext) -> WorkItems:
        if item_type == "pr":
            return self._fetch_pull_requests(context.repo_owner, context.repo_name, 30)
        return self._fetch_issues(context.repo_owner, context.repo_name, 30)

    @staticmethod
    def _result(request: GitHubWorkFetchRequest, data: GitHubWorkFetchData) -> GitHubWorkFetchResult:
        return GitHubWorkFetchResult(
            item_type=request.item_type,
            env_id=request.env_id,
            env_generation=request.env_generation,
            config_generation=request.config_generation,
            items=data.items,
            repo_context=data.repo_context,
            error=data.error,
            auto_reviews=data.auto_reviews,
            auth_scope=data.auth_scope,
        )
