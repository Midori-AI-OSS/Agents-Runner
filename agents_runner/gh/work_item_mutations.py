from __future__ import annotations

from .errors import GhManagementError
from .work_item_commands import run_gh_gh
from .work_item_commands import run_gh_gh_json
from .work_item_data import _as_object_dict
from .work_item_data import _repo_full_name
from .work_item_data import _safe_int
from .work_item_data import _safe_text


def post_comment_with_id(
    repo_owner: str,
    repo_name: str,
    *,
    item_type: str,
    number: int,
    body: str,
) -> int:
    repo = _repo_full_name(repo_owner, repo_name)
    text = _safe_text(body)
    if not text:
        raise GhManagementError("comment body is empty")

    normalized = _safe_text(item_type).lower()
    if normalized not in {"issue", "pr"}:
        raise GhManagementError(f"unsupported item type: {item_type}")

    data = run_gh_gh_json(
        [
            "api",
            "--method",
            "POST",
            f"repos/{repo}/issues/{int(number)}/comments",
            "-H",
            "Accept: application/vnd.github+json",
            "-f",
            f"body={text}",
        ],
        timeout_s=45.0,
    )
    data_dict = _as_object_dict(data)
    comment_id = _safe_int(data_dict.get("id") if data_dict is not None else 0)
    if comment_id <= 0:
        raise GhManagementError("comment create succeeded without returning an id")
    return comment_id


def post_comment(
    repo_owner: str,
    repo_name: str,
    *,
    item_type: str,
    number: int,
    body: str,
) -> None:
    _ = post_comment_with_id(
        repo_owner,
        repo_name,
        item_type=item_type,
        number=number,
        body=body,
    )


def delete_issue_comment(
    repo_owner: str,
    repo_name: str,
    *,
    comment_id: int,
) -> None:
    repo = _repo_full_name(repo_owner, repo_name)
    comment_id_value = int(comment_id)
    if comment_id_value <= 0:
        raise GhManagementError("invalid comment id")

    run_gh_gh(
        [
            "api",
            "--method",
            "DELETE",
            f"repos/{repo}/issues/comments/{comment_id_value}",
            "-H",
            "Accept: application/vnd.github+json",
        ],
        timeout_s=30.0,
    )


def set_item_open_state(
    repo_owner: str,
    repo_name: str,
    *,
    item_type: str,
    number: int,
    open_state: bool,
) -> None:
    repo = _repo_full_name(repo_owner, repo_name)
    normalized = _safe_text(item_type).lower()

    if normalized == "pr":
        subcommand = "reopen" if bool(open_state) else "close"
        run_gh_gh(
            [
                "pr",
                subcommand,
                str(int(number)),
                "--repo",
                repo,
            ],
            timeout_s=45.0,
        )
        return

    if normalized == "issue":
        subcommand = "reopen" if bool(open_state) else "close"
        run_gh_gh(
            [
                "issue",
                subcommand,
                str(int(number)),
                "--repo",
                repo,
            ],
            timeout_s=45.0,
        )
        return

    raise GhManagementError(f"unsupported item type: {item_type}")


def add_issue_comment_reaction(
    repo_owner: str,
    repo_name: str,
    *,
    comment_id: int,
    reaction: str,
) -> None:
    repo = _repo_full_name(repo_owner, repo_name)
    reaction_value = _safe_text(reaction)
    if reaction_value not in {"+1", "-1", "eyes", "rocket", "hooray"}:
        raise GhManagementError(f"unsupported reaction: {reaction_value}")

    run_gh_gh_json(
        [
            "api",
            "--method",
            "POST",
            f"repos/{repo}/issues/comments/{int(comment_id)}/reactions",
            "-H",
            "Accept: application/vnd.github+json",
            "-f",
            f"content={reaction_value}",
        ],
        timeout_s=30.0,
    )


def add_pull_request_review_comment_reaction(
    repo_owner: str,
    repo_name: str,
    *,
    comment_id: int,
    reaction: str,
) -> None:
    repo = _repo_full_name(repo_owner, repo_name)
    reaction_value = _safe_text(reaction)
    if reaction_value not in {"+1", "-1", "eyes", "rocket", "hooray"}:
        raise GhManagementError(f"unsupported reaction: {reaction_value}")

    run_gh_gh_json(
        [
            "api",
            "--method",
            "POST",
            f"repos/{repo}/pulls/comments/{int(comment_id)}/reactions",
            "-H",
            "Accept: application/vnd.github+json",
            "-f",
            f"content={reaction_value}",
        ],
        timeout_s=30.0,
    )


def add_pull_request_review_reaction(
    repo_owner: str,
    repo_name: str,
    *,
    pull_number: int,
    review_id: int,
    reaction: str,
) -> None:
    repo = _repo_full_name(repo_owner, repo_name)
    reaction_value = _safe_text(reaction)
    if reaction_value not in {"+1", "-1", "eyes", "rocket", "hooray"}:
        raise GhManagementError(f"unsupported reaction: {reaction_value}")

    run_gh_gh_json(
        [
            "api",
            "--method",
            "POST",
            f"repos/{repo}/pulls/{int(pull_number)}/reviews/{int(review_id)}/reactions",
            "-H",
            "Accept: application/vnd.github+json",
            "-f",
            f"content={reaction_value}",
        ],
        timeout_s=30.0,
    )


def add_issue_reaction(
    repo_owner: str,
    repo_name: str,
    *,
    issue_number: int,
    reaction: str,
) -> None:
    repo = _repo_full_name(repo_owner, repo_name)
    reaction_value = _safe_text(reaction)
    if reaction_value not in {"+1", "-1", "eyes", "rocket", "hooray"}:
        raise GhManagementError(f"unsupported reaction: {reaction_value}")

    run_gh_gh_json(
        [
            "api",
            "--method",
            "POST",
            f"repos/{repo}/issues/{int(issue_number)}/reactions",
            "-H",
            "Accept: application/vnd.github+json",
            "-f",
            f"content={reaction_value}",
        ],
        timeout_s=30.0,
    )
