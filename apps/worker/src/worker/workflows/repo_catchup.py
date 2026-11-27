import json
import re
from datetime import date, timedelta
from typing import Any

import pydantic
import mistralai.workflows as workflows
from mistralai.workflows import Depends
from mistralai.workflows.client import get_mistral_client
from mistralai.workflows.plugins.mistralai.connectors import (
    ToolCallClient,
    connector,
    uses_connectors,
)

from ..anti_image_guard import clean_messages

github_connector = connector("github_app")
slack_connector = connector("slack")

SUMMARY_MODEL = "mistral-small-latest"
MAX_PER_SECTION = 15
MAX_DIGEST_CHARS = 4800
MAX_BODY_CHARS = 1500


class RepoCatchupInput(pydantic.BaseModel):
    repo: str = pydantic.Field(description="Repository handle, e.g. 'owner/name'")
    since: str = pydantic.Field(description="Only PRs merged on/after this date (YYYY-MM-DD) are listed")
    max_per_section: int = pydantic.Field(default=MAX_PER_SECTION, ge=1, le=100)


class PullRequest(pydantic.BaseModel):
    number: int
    title: str
    url: str
    author: str
    body: str = ""
    merged_at: str | None = None
    updated_at: str | None = None
    summary: str = ""


def _items(payload: Any) -> list[dict]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("items", "results", "data"):
            if isinstance(payload.get(key), list):
                return payload[key]
        content = payload.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    try:
                        return _items(json.loads(block["text"]))
                    except (ValueError, TypeError):
                        continue
        return [payload]
    return []


def _to_pr(item: dict) -> PullRequest:
    pr = item.get("pull_request") or {}
    return PullRequest(
        number=int(item.get("number") or 0),
        title=str(item.get("title") or ""),
        url=str(item.get("html_url") or ""),
        author=str((item.get("user") or {}).get("login") or ""),
        body=str(item.get("body") or "")[:MAX_BODY_CHARS],
        merged_at=pr.get("merged_at"),
        updated_at=item.get("updated_at"),
    )


@workflows.activity(start_to_close_timeout=timedelta(minutes=2))
async def fetch_merged_prs(
    repo: str,
    since: str,
    max_items: int,
    github: ToolCallClient = Depends(github_connector),
) -> list[PullRequest]:
    query = f"repo:{repo} is:pr is:merged merged:>={since}"
    payload = await github.call_tool(
        "search_pull_requests",
        {
            "query": query,
            "perPage": max_items,
            "sort": "updated",
            "order": "desc",
            "fields": ["number", "title", "body", "html_url", "user", "pull_request", "created_at", "closed_at", "updated_at"],
        },
    )
    return [_to_pr(i) for i in _items(payload)][:max_items]


@workflows.activity(start_to_close_timeout=timedelta(minutes=2))
async def fetch_open_prs(
    repo: str,
    max_items: int,
    github: ToolCallClient = Depends(github_connector),
) -> list[PullRequest]:
    query = f"repo:{repo} is:pr is:open -is:draft"
    payload = await github.call_tool(
        "search_pull_requests",
        {
            "query": query,
            "perPage": max_items,
            "sort": "updated",
            "order": "desc",
            "fields": ["number", "title", "body", "html_url", "user", "pull_request", "created_at", "updated_at"],
        },
    )
    return [_to_pr(i) for i in _items(payload)][:max_items]


@workflows.activity(start_to_close_timeout=timedelta(minutes=2))
async def summarize_prs(
    repo: str,
    prs: list[PullRequest],
    client=Depends(get_mistral_client),
) -> list[PullRequest]:
    if not prs:
        return prs
    listing = "\n".join(
        f"- #{p.number} {p.title} by @{p.author}\n  body: {(p.body or '').strip()[:400]}" for p in prs
    )
    prompt = (
        f"For each pull request below in {repo}, write ONE short line (max 15 words) describing what it does, "
        "based on its title and body. Reply with only a JSON object mapping PR number (as string) to the "
        f"one-line summary, e.g. {{\"42\": \"...\"}}.\n\nPRs:\n{listing}"
    )
    response = await client.chat.complete_async(
        model=SUMMARY_MODEL,
        messages=clean_messages([{"role": "user", "content": prompt}]),
    )
    content = response.choices[0].message.content or ""
    data: dict[str, str] = {}
    try:
        data = json.loads(content)
    except ValueError:
        match = re.search(r"\{.*\}", content, re.S)
        if match:
            data = json.loads(match.group(0))
    for p in prs:
        p.summary = str(data.get(str(p.number), "")).strip() or p.title
    return prs


@workflows.activity(start_to_close_timeout=timedelta(minutes=2))
async def post_digest_to_slack(
    digest: str,
    slack: ToolCallClient = Depends(slack_connector),
) -> dict:
    profile = await slack.call_tool("slack_read_user_profile", {"response_format": "detailed"})
    match = re.search(r"User ID:\s*([A-Z0-9]+)", json.dumps(profile))
    if not match:
        raise ValueError(f"could not resolve own Slack user id from profile: {json.dumps(profile)[:300]}")
    user_id = match.group(1)
    result = await slack.call_tool(
        "slack_send_message",
        {"channel_id": user_id, "message": digest, "unfurl_app_links": True},
    )
    return {"slack_user_id": user_id, "slack_response": result}


def _sanitize(text: str) -> str:
    return text.replace("<", "").replace(">", "").replace("|", "/").strip()


def _line(p: PullRequest) -> str:
    label = _sanitize(f"#{p.number} {p.title}")
    summary = _sanitize((p.summary or p.title))[:120]
    return f"• <{p.url}|{label}> — {summary} (@{p.author})"


def _render(repo: str, since: str, merged: list[PullRequest], open_prs: list[PullRequest]) -> str:
    lines = [
        f"*Repo catch-up: `{repo}`*",
        f"Merged since *{since}* and PRs waiting on review, posted by `repo-catchup-digest`.",
        "",
        f"*Merged since {since} ({len(merged)})*",
    ]
    lines += [_line(p) for p in merged] or ["_None_"]
    lines += ["", f"*Waiting on review ({len(open_prs)})*"]
    lines += [_line(p) for p in open_prs] or ["_None_"]
    digest = "\n".join(lines)
    if len(digest) > MAX_DIGEST_CHARS:
        digest = digest[: MAX_DIGEST_CHARS - 60] + "\n… _(truncated; raise max_per_section for more)_"
    return digest


@workflows.workflow.define(
    name="repo-catchup-digest",
    workflow_display_name="Repo catch-up digest",
    workflow_description=(
        "Given a repo handle and a date, list PRs merged since that date and open PRs waiting on "
        "review (one-line summary + link each) and post the digest to your Slack self-DM."
    ),
    on_behalf_of=True,
)
@uses_connectors(github_connector, slack_connector)
class RepoCatchupDigestWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: RepoCatchupInput) -> dict:
        repo = input.repo.strip().strip("/")
        if "/" not in repo:
            raise ValueError(f"repo must be 'owner/name', got {input.repo!r}")
        date.fromisoformat(input.since)
        merged = await fetch_merged_prs(repo, input.since, input.max_per_section)
        open_prs = await fetch_open_prs(repo, input.max_per_section)
        merged = await summarize_prs(repo, merged)
        open_prs = await summarize_prs(repo, open_prs)
        digest = _render(repo, input.since, merged, open_prs)
        post = await post_digest_to_slack(digest)
        return {
            "repo": repo,
            "since": input.since,
            "merged_count": len(merged),
            "open_count": len(open_prs),
            "slack_user_id": post["slack_user_id"],
            "digest": digest,
        }
