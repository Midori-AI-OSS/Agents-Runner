from __future__ import annotations

import re

from pydantic import BaseModel

from agents_runner.prompts.loader import load_prompt


_AGENTS_NOVA_MENTION_RE = re.compile(r"(?i)@agentsnova\b")


def has_agentsnova_mention(text: str) -> bool:
    return bool(_AGENTS_NOVA_MENTION_RE.search(str(text or "")))


def strip_agentsnova_mention(text: str) -> str:
    cleaned = _AGENTS_NOVA_MENTION_RE.sub("", str(text or ""))
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def escape_prompt_braces(text: str) -> str:
    return str(text or "").replace("{", "{{").replace("}", "}}")


def build_default_request_line(
    *,
    item_type: str,
    repo_owner: str,
    repo_name: str,
    number: int,
) -> str:
    normalized = str(item_type or "").strip().lower()
    if normalized == "pr":
        return f"Review GitHub pull request #{int(number)} for repository {repo_owner}/{repo_name}."
    return f"Fix GitHub issue #{int(number)} for repository {repo_owner}/{repo_name}."


def build_primary_request(*, mention_text: str, fallback: str) -> str:
    cleaned = strip_agentsnova_mention(mention_text)
    if cleaned:
        return f"User request (from GitHub):\n{escape_prompt_braces(cleaned)}"
    return escape_prompt_braces(fallback)


class GitHubWorkItemPromptContext(BaseModel):
    item_type: str
    repo_owner: str
    repo_name: str
    number: int
    url: str
    title: str
    mention_text: str


def build_github_work_item_prompt(context: GitHubWorkItemPromptContext) -> str:
    item_type = str(context.item_type or "").strip().lower()
    default_request = build_default_request_line(
        item_type=item_type,
        repo_owner=context.repo_owner,
        repo_name=context.repo_name,
        number=context.number,
    )
    primary_request = build_primary_request(mention_text=context.mention_text, fallback=default_request)
    if item_type == "pr":
        return load_prompt(
            "pr_review_template",
            REPO_OWNER=context.repo_owner,
            REPO_NAME=context.repo_name,
            PR_NUMBER=context.number,
            PR_URL=context.url,
            PR_TITLE=context.title,
            PRIMARY_REQUEST=primary_request,
        ).strip()
    return load_prompt(
        "issue_fix_template",
        REPO_OWNER=context.repo_owner,
        REPO_NAME=context.repo_name,
        ISSUE_NUMBER=context.number,
        ISSUE_URL=context.url,
        ISSUE_TITLE=context.title,
        PRIMARY_REQUEST=primary_request,
    ).strip()
