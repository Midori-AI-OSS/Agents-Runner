from __future__ import annotations

from typing import Callable
from dataclasses import dataclass

from .polling_reads import LIST_TTL_S
from .work_item_data import _safe_int
from .work_item_data import _safe_text
from .polling_reads import THREAD_TTL_S
from .work_item_data import GitHubReview
from .work_item_data import GitHubComment
from .work_item_data import GitHubWorkItem
from .work_item_data import _parse_comment
from .work_item_data import _as_object_dict
from .work_item_data import _as_object_list
from .work_item_data import _parse_work_item
from .polling_reads import read_polling_value

_GITHUB_API_PER_PAGE_MAX = 100
ReadJson = Callable[..., object]


@dataclass(frozen=True)
class _ApiReadOptions:
    limit: int
    keep_latest: bool = False
    newest_first_via_sort: bool = False
    timeout_s: float = 45.0
    retry_on_transient: bool = True


@dataclass(frozen=True)
class _ThreadReadOptions:
    number: int
    limit: int
    newest_first: bool
    retry_on_transient: bool


def _with_api_pagination(path: str, *, page: int, per_page: int) -> str:
    delimiter = "&" if "?" in path else "?"
    return f"{path}{delimiter}per_page={max(1, int(per_page))}&page={max(1, int(page))}"


def _list_api_rows_paginated(path: str, options: _ApiReadOptions, read_json: ReadJson) -> list[object]:
    safe_limit = max(1, int(options.limit))
    if options.newest_first_via_sort:
        path = f"{path}?sort=created&direction=desc"
    per_page = min(_GITHUB_API_PER_PAGE_MAX, safe_limit)
    rows: list[object] = []
    page = 1

    while True:
        data = read_json(
            [
                "api",
                _with_api_pagination(path, page=page, per_page=per_page),
                "-H",
                "Accept: application/vnd.github+json",
            ],
            timeout_s=options.timeout_s,
            retry_on_transient=options.retry_on_transient,
        )
        page_rows = _as_object_list(data) or []
        if not page_rows:
            break
        rows.extend(page_rows)
        if options.newest_first_via_sort and len(rows) >= safe_limit:
            rows = rows[:safe_limit]
            break
        if options.keep_latest and len(rows) > safe_limit:
            rows = rows[-safe_limit:]
        if not options.keep_latest and len(rows) >= safe_limit:
            break
        if len(page_rows) < per_page:
            break
        page += 1

    if options.keep_latest:
        return rows
    return rows[:safe_limit]


def list_open_pull_requests(repo: str, limit: int, read_json: ReadJson) -> list[GitHubWorkItem]:
    safe_limit = max(1, int(limit))
    return read_polling_value(
        key=("open-prs", repo.lower(), safe_limit),
        loader=lambda: _list_open_pull_requests_uncached(repo, safe_limit, read_json),
        ttl_s=LIST_TTL_S,
    )


def _list_open_pull_requests_uncached(repo: str, limit: int, read_json: ReadJson) -> list[GitHubWorkItem]:
    data = read_json(
        [
            "pr",
            "list",
            "--repo",
            repo,
            "--state",
            "open",
            "--limit",
            str(max(1, int(limit))),
            "--json",
            (
                "number,title,body,state,url,author,createdAt,updatedAt,isDraft,"
                "headRefName,baseRefName,isCrossRepository,headRepository,headRepositoryOwner"
            ),
        ],
        timeout_s=45.0,
        retry_on_transient=True,
    )
    rows = _as_object_list(data) or []
    items: list[GitHubWorkItem] = []
    for row in rows:
        parsed = _parse_work_item("pr", row)
        if parsed is not None:
            items.append(parsed)
    return items


def list_open_issues(repo: str, limit: int, read_json: ReadJson) -> list[GitHubWorkItem]:
    safe_limit = max(1, int(limit))
    return read_polling_value(
        key=("open-issues", repo.lower(), safe_limit),
        loader=lambda: _list_open_issues_uncached(repo, safe_limit, read_json),
        ttl_s=LIST_TTL_S,
    )


def _list_open_issues_uncached(repo: str, limit: int, read_json: ReadJson) -> list[GitHubWorkItem]:
    data = read_json(
        [
            "issue",
            "list",
            "--repo",
            repo,
            "--state",
            "open",
            "--limit",
            str(max(1, int(limit))),
            "--json",
            "number,title,body,state,url,author,createdAt,updatedAt",
        ],
        timeout_s=45.0,
        retry_on_transient=True,
    )
    rows = _as_object_list(data) or []
    items: list[GitHubWorkItem] = []
    for row in rows:
        parsed = _parse_work_item("issue", row)
        if parsed is not None:
            items.append(parsed)
    return items


def list_issue_comments(repo: str, options: _ThreadReadOptions, read_json: ReadJson) -> list[GitHubComment]:
    return read_polling_value(
        key=(
            "issue-comments",
            repo.lower(),
            options.number,
            options.limit,
            options.newest_first,
            options.retry_on_transient,
        ),
        loader=lambda: _list_issue_comments_uncached(repo, options, read_json),
        ttl_s=THREAD_TTL_S,
    )


def _list_issue_comments_uncached(repo: str, options: _ThreadReadOptions, read_json: ReadJson) -> list[GitHubComment]:
    rows = _list_api_rows_paginated(
        f"repos/{repo}/issues/{options.number}/comments",
        _ApiReadOptions(
            limit=options.limit,
            keep_latest=options.newest_first,
            retry_on_transient=options.retry_on_transient,
        ),
        read_json,
    )
    comments: list[GitHubComment] = []
    for row in rows:
        comment = _parse_comment(row)
        if comment is not None:
            comments.append(comment)
    return comments


def _read_pr_review_comments(repo: str, options: _ThreadReadOptions, read_json: ReadJson) -> list[GitHubComment]:
    return read_polling_value(
        key=(
            "pr-review-comments",
            repo.lower(),
            options.number,
            options.limit,
            options.newest_first,
            options.retry_on_transient,
        ),
        loader=lambda: _list_pr_comment_rows(repo, options, read_json),
        ttl_s=THREAD_TTL_S,
    )


def _list_pr_comment_rows(repo: str, options: _ThreadReadOptions, read_json: ReadJson) -> list[GitHubComment]:
    rows = _list_api_rows_paginated(
        f"repos/{repo}/pulls/{options.number}/comments",
        _ApiReadOptions(
            limit=options.limit,
            keep_latest=options.newest_first,
            newest_first_via_sort=options.newest_first,
            retry_on_transient=options.retry_on_transient,
        ),
        read_json,
    )
    comments: list[GitHubComment] = []
    for row in rows:
        comment = _parse_comment(row)
        if comment is not None:
            comments.append(comment)
    return comments


def _read_pr_reviews(repo: str, options: _ThreadReadOptions, read_json: ReadJson) -> list[GitHubReview]:
    return read_polling_value(
        key=(
            "pr-reviews",
            repo.lower(),
            options.number,
            options.limit,
            options.newest_first,
            options.retry_on_transient,
        ),
        loader=lambda: _list_pr_reviews_uncached(repo, options, read_json),
        ttl_s=THREAD_TTL_S,
    )


def _list_pr_reviews_uncached(repo: str, options: _ThreadReadOptions, read_json: ReadJson) -> list[GitHubReview]:
    rows = _list_api_rows_paginated(
        f"repos/{repo}/pulls/{options.number}/reviews",
        _ApiReadOptions(
            limit=options.limit,
            keep_latest=options.newest_first,
            retry_on_transient=options.retry_on_transient,
        ),
        read_json,
    )
    reviews: list[GitHubReview] = []
    for row in rows:
        row_dict = _as_object_dict(row)
        if row_dict is None:
            continue
        review_id = _safe_int(row_dict.get("id"))
        if review_id <= 0:
            continue
        user_dict = _as_object_dict(row_dict.get("user"))
        author = _safe_text(user_dict.get("login") if user_dict is not None else "")
        url = _safe_text(row_dict.get("html_url")) or _safe_text(row_dict.get("url"))
        reviews.append(
            GitHubReview(
                review_id=review_id,
                body=_safe_text(row_dict.get("body")),
                author=author,
                submitted_at=_safe_text(row_dict.get("submitted_at")),
                url=url,
            )
        )
    return reviews
