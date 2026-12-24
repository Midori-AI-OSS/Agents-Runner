from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from typing import cast

from .errors import GhManagementError


@dataclass(frozen=True)
class GitHubReactionSummary:
    thumbs_up: int = 0
    thumbs_down: int = 0
    eyes: int = 0
    rocket: int = 0
    hooray: int = 0


@dataclass(frozen=True)
class GitHubComment:
    comment_id: int
    node_id: str
    body: str
    author: str
    created_at: str
    updated_at: str
    url: str
    reactions: GitHubReactionSummary


@dataclass(frozen=True)
class GitHubReview:
    review_id: int
    body: str
    author: str
    submitted_at: str
    url: str


@dataclass(frozen=True)
class GitHubWorkItem:
    item_type: str
    number: int
    title: str
    state: str
    url: str
    author: str
    created_at: str
    updated_at: str
    body: str = ""
    is_draft: bool = False
    head_ref: str = ""
    base_ref: str = ""
    head_repo_owner: str = ""
    head_repo_name: str = ""
    is_cross_repo: bool = False


@dataclass(frozen=True)
class GitHubWorkroom:
    item_type: str
    repo_owner: str
    repo_name: str
    number: int
    title: str
    body: str
    state: str
    url: str
    author: str
    created_at: str
    updated_at: str
    is_draft: bool
    comments: list[GitHubComment]


def _as_object_dict(value: object) -> dict[object, object] | None:
    if not isinstance(value, dict):
        return None
    return cast(dict[object, object], value)


def _as_object_list(value: object) -> list[object] | None:
    if not isinstance(value, list):
        return None
    return cast(list[object], value)


def _safe_int(value: object, default: int = 0) -> int:
    try:
        return int(cast(Any, value))
    except Exception:
        return int(default)


def _safe_text(value: object) -> str:
    return str(value or "").strip()


def _parse_reaction_summary(raw: object) -> GitHubReactionSummary:
    raw_dict = _as_object_dict(raw)
    if raw_dict is not None:
        return GitHubReactionSummary(
            thumbs_up=max(0, _safe_int(raw_dict.get("+1"))),
            thumbs_down=max(0, _safe_int(raw_dict.get("-1"))),
            eyes=max(0, _safe_int(raw_dict.get("eyes"))),
            rocket=max(0, _safe_int(raw_dict.get("rocket"))),
            hooray=max(0, _safe_int(raw_dict.get("hooray"))),
        )

    groups = _as_object_list(raw) or []
    up = 0
    down = 0
    eyes = 0
    rocket = 0
    hooray = 0
    for item in groups:
        item_dict = _as_object_dict(item)
        if item_dict is None:
            continue
        content = _safe_text(item_dict.get("content")).upper()
        total = 0
        users_dict = _as_object_dict(item_dict.get("users"))
        if users_dict is not None:
            total = _safe_int(users_dict.get("totalCount"))
        total = max(0, total)
        if content == "THUMBS_UP":
            up = total
        elif content == "THUMBS_DOWN":
            down = total
        elif content == "EYES":
            eyes = total
        elif content == "ROCKET":
            rocket = total
        elif content == "HOORAY":
            hooray = total

    return GitHubReactionSummary(
        thumbs_up=up,
        thumbs_down=down,
        eyes=eyes,
        rocket=rocket,
        hooray=hooray,
    )


def _parse_work_item(item_type: str, raw: object) -> GitHubWorkItem | None:
    raw_dict = _as_object_dict(raw)
    if raw_dict is None:
        return None

    number = _safe_int(raw_dict.get("number"))
    if number <= 0:
        return None

    author = ""
    raw_author = _as_object_dict(raw_dict.get("author"))
    if raw_author is not None:
        author = _safe_text(raw_author.get("login"))

    head_ref = ""
    base_ref = ""
    head_repo_owner = ""
    head_repo_name = ""
    is_cross_repo = False
    if item_type == "pr":
        head_ref = _safe_text(raw_dict.get("headRefName"))
        base_ref = _safe_text(raw_dict.get("baseRefName"))
        is_cross_repo = bool(raw_dict.get("isCrossRepository") or False)

        head_repo_owner_data = raw_dict.get("headRepositoryOwner")
        if isinstance(head_repo_owner_data, str):
            head_repo_owner = _safe_text(head_repo_owner_data)
        else:
            owner_dict = _as_object_dict(head_repo_owner_data)
            if owner_dict is not None:
                head_repo_owner = _safe_text(owner_dict.get("login"))

        head_repo_data = raw_dict.get("headRepository")
        if isinstance(head_repo_data, str):
            head_repo_text = _safe_text(head_repo_data)
            if "/" in head_repo_text:
                owner_part, name_part = head_repo_text.split("/", 1)
                if not head_repo_owner:
                    head_repo_owner = _safe_text(owner_part)
                head_repo_name = _safe_text(name_part)
            else:
                head_repo_name = head_repo_text
        else:
            repo_dict = _as_object_dict(head_repo_data)
            if repo_dict is not None:
                head_repo_name = _safe_text(repo_dict.get("name"))
                if not head_repo_owner:
                    repo_owner = _as_object_dict(repo_dict.get("owner"))
                    if repo_owner is not None:
                        head_repo_owner = _safe_text(repo_owner.get("login"))

    return GitHubWorkItem(
        item_type=item_type,
        number=number,
        title=_safe_text(raw_dict.get("title")) or f"#{number}",
        body=_safe_text(raw_dict.get("body")),
        state=_safe_text(raw_dict.get("state")).lower() or "open",
        url=_safe_text(raw_dict.get("url")),
        author=author,
        created_at=_safe_text(raw_dict.get("createdAt")),
        updated_at=_safe_text(raw_dict.get("updatedAt")),
        is_draft=bool(raw_dict.get("isDraft") or False),
        head_ref=head_ref,
        base_ref=base_ref,
        head_repo_owner=head_repo_owner,
        head_repo_name=head_repo_name,
        is_cross_repo=is_cross_repo,
    )


def _parse_comment(raw: object) -> GitHubComment | None:
    row_dict = _as_object_dict(raw)
    if row_dict is None:
        return None
    comment_id = _safe_int(row_dict.get("id"))
    if comment_id <= 0:
        return None
    user_dict = _as_object_dict(row_dict.get("user"))
    return GitHubComment(
        comment_id=comment_id,
        node_id=_safe_text(row_dict.get("node_id")),
        body=_safe_text(row_dict.get("body")),
        author=_safe_text(user_dict.get("login") if user_dict is not None else ""),
        created_at=_safe_text(row_dict.get("created_at")),
        updated_at=_safe_text(row_dict.get("updated_at")),
        url=_safe_text(row_dict.get("html_url")),
        reactions=_parse_reaction_summary(row_dict.get("reactions")),
    )


def _repo_full_name(repo_owner: str, repo_name: str) -> str:
    owner = _safe_text(repo_owner)
    name = _safe_text(repo_name)
    if not owner or not name:
        raise GhManagementError("missing repository owner/name")
    return f"{owner}/{name}"
