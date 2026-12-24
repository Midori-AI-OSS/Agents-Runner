from __future__ import annotations

import time

from collections.abc import Callable
from typing import Any
from typing import cast

from agents_runner.environments import GitHubRepoContext
from agents_runner.ui.pages.github_auto_review import AutoReviewCollector
from agents_runner.ui.pages.github_auto_review import mention_item_key
from agents_runner.prompts import load_prompt
from agents_runner.prompts.github_prompting import build_default_request_line
from agents_runner.prompts.github_prompting import build_primary_request


class GitHubWorkAutoReviewDispatcher:
    """Turn environment-scoped mention decisions into isolated task requests."""

    def __init__(
        self,
        *,
        collector: AutoReviewCollector,
        request_task: Callable[[str, dict[str, object]], None],
        is_item_active: Callable[[str], bool],
        mark_item_active: Callable[[str], None],
    ) -> None:
        self._collector = collector
        self._request_task = request_task
        self._is_item_active = is_item_active
        self._mark_item_active = mark_item_active

    def dispatch(
        self,
        *,
        env_id: str,
        repo_context: GitHubRepoContext | None,
        reviews: list[dict[str, object]],
    ) -> None:
        if repo_context is None:
            return

        repo_owner = str(repo_context.repo_owner or "")
        repo_name = str(repo_context.repo_name or "")
        repo_slug = f"{repo_owner.strip().lower()}/{repo_name.strip().lower()}"
        for review in reviews:
            item_type = "pr" if str(review.get("item_type") or "").strip().lower() == "pr" else "issue"
            try:
                number = int(cast(Any, review.get("number") or 0))
            except Exception:
                number = 0
            if number <= 0:
                continue

            trigger_source = str(review.get("trigger_source") or "").strip().lower()
            mention_key = str(review.get("mention_key") or "").strip()
            if not mention_key:
                continue
            item_key = str(review.get("item_key") or "").strip() or mention_item_key(
                repo_owner=repo_owner,
                repo_name=repo_name,
                item_type=item_type,
                number=number,
            )
            emit_key = f"{repo_slug}:{item_type}:{number}:{trigger_source}:{mention_key}"
            if not self._collector.emit_decision(
                emit_key=emit_key,
                mention_key=mention_key,
                repo_slug=repo_slug,
                item_type=item_type,
                number=number,
                item_key=item_key,
                is_item_active=self._is_item_active,
                now_epoch=time.time(),
            ):
                continue

            mention_text = str(review.get("mention_text") or "")
            prompt = build_task_prompt(
                item_type=item_type,
                repo_owner=repo_owner,
                repo_name=repo_name,
                number=number,
                url=str(review.get("url") or "").strip(),
                title=str(review.get("title") or "").strip(),
                mention_text=mention_text,
            )
            if not prompt:
                continue
            self._request_task(
                env_id,
                {
                    "prompt": prompt,
                    "repo_owner": repo_owner,
                    "repo_name": repo_name,
                    "item_type": item_type,
                    "number": number,
                    "trigger_source": trigger_source,
                    "mention_source": trigger_source,
                    "mention_text": mention_text,
                    "mention_url": str(review.get("mention_url") or ""),
                    "mention_author": str(review.get("mention_author") or ""),
                    "mention_created_at": str(review.get("mention_created_at") or ""),
                    "mention_key": mention_key,
                    "pr_head_ref": str(review.get("pr_head_ref") or ""),
                    "pr_base_ref": str(review.get("pr_base_ref") or ""),
                    "pr_head_repo_owner": str(review.get("pr_head_repo_owner") or ""),
                    "pr_head_repo_name": str(review.get("pr_head_repo_name") or ""),
                    "pr_is_cross_repo": bool(review.get("pr_is_cross_repo") or False),
                },
            )
            self._mark_item_active(item_key)


def build_task_prompt(
    *,
    item_type: str,
    repo_owner: str,
    repo_name: str,
    number: int,
    url: str,
    title: str,
    mention_text: str,
) -> str:
    normalized_item_type = str(item_type or "").strip().lower()
    default_request = build_default_request_line(
        item_type=normalized_item_type,
        repo_owner=repo_owner,
        repo_name=repo_name,
        number=number,
    )
    primary_request = build_primary_request(mention_text=mention_text, fallback=default_request)
    if normalized_item_type == "pr":
        return load_prompt(
            "pr_review_template",
            REPO_OWNER=repo_owner,
            REPO_NAME=repo_name,
            PR_NUMBER=number,
            PR_URL=url,
            PR_TITLE=title,
            PRIMARY_REQUEST=primary_request,
        ).strip()
    return load_prompt(
        "issue_fix_template",
        REPO_OWNER=repo_owner,
        REPO_NAME=repo_name,
        ISSUE_NUMBER=number,
        ISSUE_URL=url,
        ISSUE_TITLE=title,
        PRIMARY_REQUEST=primary_request,
    ).strip()
