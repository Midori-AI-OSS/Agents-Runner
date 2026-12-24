from __future__ import annotations

import time
import random

from .errors import GhManagementError
from .work_item_data import _safe_int
from .work_item_data import _safe_text
from .work_item_data import GitHubReview
from .work_item_data import GitHubComment
from .work_item_data import GitHubWorkItem
from .work_item_data import GitHubWorkroom
from .work_item_data import _as_object_dict
from .work_item_data import _as_object_list
from .work_item_data import _repo_full_name
from .work_item_reads import _ApiReadOptions
from .auth import resolve_authenticated_login
from .work_item_reads import _read_pr_reviews
from .work_item_commands import run_gh_gh_json
from .work_item_reads import _ThreadReadOptions
from .work_item_reads import _list_api_rows_paginated
from .work_item_reads import _read_pr_review_comments
from .work_item_commands import run_gh_gh as run_gh_gh
from .work_item_mutations import post_comment as post_comment
from .work_item_reads import list_open_issues as _read_open_issues
from .work_item_reads import list_issue_comments as _read_issue_comments
from .work_item_mutations import add_issue_reaction as add_issue_reaction
from .work_item_data import GitHubReactionSummary as GitHubReactionSummary
from .work_item_mutations import set_item_open_state as set_item_open_state
from .work_item_mutations import delete_issue_comment as delete_issue_comment
from .work_item_mutations import post_comment_with_id as post_comment_with_id
from .work_item_reads import list_open_pull_requests as _read_open_pull_requests
from .work_item_mutations import react_to_pr_review as _react_to_pr_review
from .work_item_mutations import add_issue_comment_reaction as add_issue_comment_reaction
from .work_item_mutations import react_to_pr_review_comment as _react_to_pr_review_comment

add_pull_request_review_reaction = _react_to_pr_review
add_pull_request_review_comment_reaction = _react_to_pr_review_comment

AUTO_REVIEW_MARKER_TOKEN = "<!-- midori-ai-agents-runner-auto-review-marker -->"
_READ_RETRY_MAX_ATTEMPTS = 4
_READ_RETRY_BASE_DELAY_S = 1.0
_READ_RETRY_JITTER_RATIO = 0.25

_NON_RETRYABLE_GH_ERROR_MARKERS = (
    "authentication",
    "unauthorized",
    "forbidden",
    "bad credentials",
    "not found",
    "validation failed",
    "resource not accessible",
    "graphql: could not resolve",
    "graphql: not found",
    "insufficient scopes",
    "requires authentication",
)

_TRANSIENT_GH_ERROR_MARKERS = (
    "timed out",
    "i/o timeout",
    "dial tcp",
    "temporary failure",
    "network is unreachable",
    "connection reset",
    "connection refused",
    "connection aborted",
    "no such host",
    "tls handshake timeout",
    "context deadline exceeded",
)

_REACTION_SCAN_LIMIT = 1000


def _is_retryable_read_error(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, OSError)):
        return True
    if not isinstance(exc, GhManagementError):
        return False
    text = str(exc or "").strip().lower()
    if not text:
        return False
    if any(marker in text for marker in _NON_RETRYABLE_GH_ERROR_MARKERS):
        return False
    return any(marker in text for marker in _TRANSIENT_GH_ERROR_MARKERS)


def run_gh_gh_json_read(args: list[str], *, timeout_s: float = 45.0, retry_on_transient: bool = True) -> object:
    max_attempts = _READ_RETRY_MAX_ATTEMPTS if retry_on_transient else 1
    last_exc: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            return run_gh_gh_json(args, timeout_s=timeout_s)
        except Exception as exc:
            if not retry_on_transient or not _is_retryable_read_error(exc):
                raise
            last_exc = exc
            if attempt >= max_attempts:
                raise
            base_delay = _READ_RETRY_BASE_DELAY_S * (2 ** (attempt - 1))
            jitter = random.uniform(0.0, base_delay * _READ_RETRY_JITTER_RATIO)
            time.sleep(base_delay + jitter)

    if last_exc is not None:
        raise last_exc
    raise GhManagementError(f"gh command failed: {' '.join(args)}")


def _has_reaction_on_endpoint(
    repo_owner: str,
    repo_name: str,
    *,
    endpoint: str,
    reaction: str,
    actor_login: str | None = None,
    limit: int = _REACTION_SCAN_LIMIT,
    retry_on_transient: bool = True,
) -> bool:
    repo = _repo_full_name(repo_owner, repo_name)
    content_value = _safe_text(reaction).lower()
    if content_value not in {"+1", "-1", "eyes", "rocket", "hooray"}:
        raise GhManagementError(f"unsupported reaction: {content_value}")
    actor = _safe_text(actor_login).lower()
    actor_filter_enabled = bool(actor)
    rows = _list_api_rows_paginated(
        f"repos/{repo}/{endpoint}",
        _ApiReadOptions(limit=limit, retry_on_transient=retry_on_transient),
        run_gh_gh_json_read,
    )
    for row in rows:
        row_dict = _as_object_dict(row)
        if row_dict is None:
            continue
        content = _safe_text(row_dict.get("content")).lower()
        if content != content_value:
            continue
        if not actor_filter_enabled:
            return True
        user_dict = _as_object_dict(row_dict.get("user"))
        user_login = _safe_text(user_dict.get("login") if user_dict else "").lower()
        if user_login == actor:
            return True
    return False


def list_open_pull_requests(repo_owner: str, repo_name: str, *, limit: int = 30) -> list[GitHubWorkItem]:
    return _read_open_pull_requests(_repo_full_name(repo_owner, repo_name), limit, run_gh_gh_json_read)


def list_open_issues(repo_owner: str, repo_name: str, *, limit: int = 30) -> list[GitHubWorkItem]:
    return _read_open_issues(_repo_full_name(repo_owner, repo_name), limit, run_gh_gh_json_read)


def list_issue_comments(
    repo_owner: str,
    repo_name: str,
    *,
    issue_number: int,
    limit: int = 100,
    newest_first: bool = False,
    retry_on_transient: bool = True,
) -> list[GitHubComment]:
    options = _ThreadReadOptions(int(issue_number), max(1, int(limit)), bool(newest_first), bool(retry_on_transient))
    return _read_issue_comments(_repo_full_name(repo_owner, repo_name), options, run_gh_gh_json_read)


def list_pull_request_review_comments(
    repo_owner: str,
    repo_name: str,
    *,
    pull_number: int,
    limit: int = 100,
    newest_first: bool = False,
    retry_on_transient: bool = True,
) -> list[GitHubComment]:
    options = _ThreadReadOptions(int(pull_number), max(1, int(limit)), bool(newest_first), bool(retry_on_transient))
    return _read_pr_review_comments(_repo_full_name(repo_owner, repo_name), options, run_gh_gh_json_read)


def list_pull_request_reviews(
    repo_owner: str,
    repo_name: str,
    *,
    pull_number: int,
    limit: int = 100,
    newest_first: bool = False,
    retry_on_transient: bool = True,
) -> list[GitHubReview]:
    options = _ThreadReadOptions(int(pull_number), max(1, int(limit)), bool(newest_first), bool(retry_on_transient))
    return _read_pr_reviews(_repo_full_name(repo_owner, repo_name), options, run_gh_gh_json_read)


def get_pull_request_workroom(
    repo_owner: str,
    repo_name: str,
    *,
    number: int,
) -> GitHubWorkroom:
    repo = _repo_full_name(repo_owner, repo_name)
    data = run_gh_gh_json(
        [
            "pr",
            "view",
            str(int(number)),
            "--repo",
            repo,
            "--json",
            "number,title,body,state,url,author,createdAt,updatedAt,isDraft",
        ],
        timeout_s=45.0,
    )
    data_dict = _as_object_dict(data)
    if data_dict is None:
        raise GhManagementError("invalid pull request payload")

    author = ""
    raw_author = _as_object_dict(data_dict.get("author"))
    if raw_author is not None:
        author = _safe_text(raw_author.get("login"))

    comments = list_issue_comments(
        repo_owner,
        repo_name,
        issue_number=int(number),
        limit=100,
        retry_on_transient=False,
    )

    return GitHubWorkroom(
        item_type="pr",
        repo_owner=_safe_text(repo_owner),
        repo_name=_safe_text(repo_name),
        number=max(1, _safe_int(data_dict.get("number"), int(number))),
        title=_safe_text(data_dict.get("title")) or f"PR #{int(number)}",
        body=_safe_text(data_dict.get("body")),
        state=_safe_text(data_dict.get("state")).lower() or "open",
        url=_safe_text(data_dict.get("url")),
        author=author,
        created_at=_safe_text(data_dict.get("createdAt")),
        updated_at=_safe_text(data_dict.get("updatedAt")),
        is_draft=bool(data_dict.get("isDraft") or False),
        comments=comments,
    )


def get_issue_workroom(
    repo_owner: str,
    repo_name: str,
    *,
    number: int,
) -> GitHubWorkroom:
    repo = _repo_full_name(repo_owner, repo_name)
    data = run_gh_gh_json(
        [
            "issue",
            "view",
            str(int(number)),
            "--repo",
            repo,
            "--json",
            "number,title,body,state,url,author,createdAt,updatedAt",
        ],
        timeout_s=45.0,
    )
    data_dict = _as_object_dict(data)
    if data_dict is None:
        raise GhManagementError("invalid issue payload")

    author = ""
    raw_author = _as_object_dict(data_dict.get("author"))
    if raw_author is not None:
        author = _safe_text(raw_author.get("login"))

    comments = list_issue_comments(
        repo_owner,
        repo_name,
        issue_number=int(number),
        limit=100,
        retry_on_transient=False,
    )

    return GitHubWorkroom(
        item_type="issue",
        repo_owner=_safe_text(repo_owner),
        repo_name=_safe_text(repo_name),
        number=max(1, _safe_int(data_dict.get("number"), int(number))),
        title=_safe_text(data_dict.get("title")) or f"Issue #{int(number)}",
        body=_safe_text(data_dict.get("body")),
        state=_safe_text(data_dict.get("state")).lower() or "open",
        url=_safe_text(data_dict.get("url")),
        author=author,
        created_at=_safe_text(data_dict.get("createdAt")),
        updated_at=_safe_text(data_dict.get("updatedAt")),
        is_draft=False,
        comments=comments,
    )


def has_actor_issue_reaction(
    repo_owner: str,
    repo_name: str,
    *,
    issue_number: int,
    reaction: str,
    actor_login: str,
    limit: int = _REACTION_SCAN_LIMIT,
    retry_on_transient: bool = True,
) -> bool:
    actor = _safe_text(actor_login).lower()
    if not actor:
        raise GhManagementError("missing actor login for reaction check")
    return _has_reaction_on_endpoint(
        repo_owner,
        repo_name,
        endpoint=f"issues/{int(issue_number)}/reactions",
        reaction=reaction,
        actor_login=actor,
        limit=limit,
        retry_on_transient=retry_on_transient,
    )


def has_actor_issue_comment_reaction(
    repo_owner: str,
    repo_name: str,
    *,
    comment_id: int,
    reaction: str,
    actor_login: str,
    limit: int = _REACTION_SCAN_LIMIT,
    retry_on_transient: bool = True,
) -> bool:
    actor = _safe_text(actor_login).lower()
    if not actor:
        raise GhManagementError("missing actor login for reaction check")
    return _has_reaction_on_endpoint(
        repo_owner,
        repo_name,
        endpoint=f"issues/comments/{int(comment_id)}/reactions",
        reaction=reaction,
        actor_login=actor,
        limit=limit,
        retry_on_transient=retry_on_transient,
    )


def has_actor_pull_request_review_comment_reaction(
    repo_owner: str,
    repo_name: str,
    *,
    comment_id: int,
    reaction: str,
    actor_login: str,
    limit: int = _REACTION_SCAN_LIMIT,
    retry_on_transient: bool = True,
) -> bool:
    actor = _safe_text(actor_login).lower()
    if not actor:
        raise GhManagementError("missing actor login for reaction check")
    return _has_reaction_on_endpoint(
        repo_owner,
        repo_name,
        endpoint=f"pulls/comments/{int(comment_id)}/reactions",
        reaction=reaction,
        actor_login=actor,
        limit=limit,
        retry_on_transient=retry_on_transient,
    )


def has_actor_pull_request_review_reaction(
    repo_owner: str,
    repo_name: str,
    *,
    pull_number: int,
    review_id: int,
    reaction: str,
    actor_login: str,
    limit: int = _REACTION_SCAN_LIMIT,
    retry_on_transient: bool = True,
) -> bool:
    actor = _safe_text(actor_login).lower()
    if not actor:
        raise GhManagementError("missing actor login for reaction check")
    return _has_reaction_on_endpoint(
        repo_owner,
        repo_name,
        endpoint=f"pulls/{int(pull_number)}/reviews/{int(review_id)}/reactions",
        reaction=reaction,
        actor_login=actor,
        limit=limit,
        retry_on_transient=retry_on_transient,
    )


def has_issue_reaction(
    repo_owner: str,
    repo_name: str,
    *,
    issue_number: int,
    reaction: str,
    limit: int = _REACTION_SCAN_LIMIT,
    retry_on_transient: bool = True,
) -> bool:
    return _has_reaction_on_endpoint(
        repo_owner,
        repo_name,
        endpoint=f"issues/{int(issue_number)}/reactions",
        reaction=reaction,
        limit=limit,
        retry_on_transient=retry_on_transient,
    )


def has_pull_request_review_reaction(
    repo_owner: str,
    repo_name: str,
    *,
    pull_number: int,
    review_id: int,
    reaction: str,
    limit: int = _REACTION_SCAN_LIMIT,
    retry_on_transient: bool = True,
) -> bool:
    return _has_reaction_on_endpoint(
        repo_owner,
        repo_name,
        endpoint=f"pulls/{int(pull_number)}/reviews/{int(review_id)}/reactions",
        reaction=reaction,
        limit=limit,
        retry_on_transient=retry_on_transient,
    )


def get_authenticated_github_login() -> str:
    """Return the currently authenticated ``gh`` login (or empty string)."""
    try:
        return resolve_authenticated_login(timeout_s=20.0, use_cache=True)
    except Exception:
        return ""


def list_org_members(owner: str, *, limit: int = 100) -> list[str]:
    """Best-effort list of org members for ``owner``.

    Returns an empty list when owner is not an organization or when API access
    is unavailable.
    """
    owner_text = _safe_text(owner)
    if not owner_text:
        return []
    try:
        per_page = max(1, min(100, int(limit)))
    except Exception:
        per_page = 100

    try:
        data = run_gh_gh_json(
            [
                "api",
                f"orgs/{owner_text}/members?per_page={per_page}",
                "-H",
                "Accept: application/vnd.github+json",
            ],
            timeout_s=30.0,
        )
    except Exception:
        return []

    rows = _as_object_list(data) or []
    members: list[str] = []
    seen: set[str] = set()
    for row in rows:
        row_dict = _as_object_dict(row)
        if row_dict is None:
            continue
        login = _safe_text(row_dict.get("login")).lower()
        if not login or login in seen:
            continue
        members.append(login)
        seen.add(login)
    return members
