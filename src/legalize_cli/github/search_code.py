"""``GET /search/code`` wrapper — requires a GitHub token or a local clone."""

from __future__ import annotations

import re
from typing import List, Optional

import httpx
from pydantic import BaseModel, ConfigDict

from ..http import GitHubClient
from ..local_git import is_local_repo
from ..util.errors import AuthError, LegalizeError

GITHUB_SEARCH_RESULT_LIMIT = 1000


class SearchIncompleteError(LegalizeError):
    """Raised when GitHub reports ``incomplete_results`` for code search."""

    exit_code = 11


class SearchRejectedError(LegalizeError):
    """A non-retryable 422 from GitHub code search. Never echo the query or response."""

    def __init__(self, repo: str, *, invalid_query: bool) -> None:
        if invalid_query:
            self.code = "SEARCH_QUERY_INVALID"
            message = "GitHub 코드 검색식 오류(HTTP 422). 공백과 따옴표를 확인하세요."
        else:
            self.code = "SEARCH_REQUEST_REJECTED"
            message = "GitHub가 코드 검색 요청을 거절했습니다(HTTP 422)."
        super().__init__(f"{repo}: {message}")


def _query_parse_failed(response: httpx.Response) -> bool:
    # A general validation failure does not identify a query syntax problem.
    try:
        payload = response.json()
    except (ValueError, RecursionError):
        return False
    if not isinstance(payload, dict):
        return False
    messages = [payload.get("message")]
    errors = payload.get("errors")
    if isinstance(errors, list):
        messages.extend(item.get("message") for item in errors if isinstance(item, dict))
    return any(
        isinstance(message, str) and re.match(r"ERROR_TYPE_QUERY_PARSING_FATAL\b", message)
        for message in messages
    )


class CodeMatch(BaseModel):
    """A single ``/search/code`` item."""

    model_config = ConfigDict(extra="ignore")

    path: str
    sha: str
    name: str
    html_url: Optional[str] = None
    repository: Optional[dict] = None


class CodeSearchResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: List[CodeMatch]
    total_count: int
    has_more: bool


def code_search_available(client: GitHubClient, repo: str) -> bool:
    """Whether body search can run on ``repo`` (``owner/name``).

    GitHub's code search needs a token; a local clone is searched without one.
    """
    owner, _, name = repo.partition("/")
    return client.token_source != "none" or is_local_repo(client, owner, name)


def search_code(
    client: GitHubClient,
    query: str,
    *,
    repo: str,
    limit: int = 100,
) -> List[CodeMatch]:
    """Run a ``/search/code`` query restricted to ``repo``.

    :raises AuthError: if ``repo`` is on GitHub and the client has no token.
    :raises SearchIncompleteError: if GitHub reports a timed-out search.
    """
    return search_code_detailed(client, query, repo=repo, limit=limit).items


def search_code_detailed(
    client: GitHubClient,
    query: str,
    *,
    repo: str,
    limit: int = 100,
) -> CodeSearchResult:
    """Run code search while preserving count and pagination metadata."""
    if not code_search_available(client, repo):
        raise AuthError(
            "/search/code requires a GitHub token; set GITHUB_TOKEN or pass --token"
        )

    q = f"{query} repo:{repo} extension:md"
    owner, _, name = repo.partition("/")
    # Cap the reported remote count at GitHub's retrieval limit. A local
    # clone has no such cap, so its count is the real number of files.
    cap = None if is_local_repo(client, owner, name) else GITHUB_SEARCH_RESULT_LIMIT
    target = max(limit, 1) if cap is None else min(max(limit, 1), cap)
    per_page = min(target, 100)
    page = 1
    items: list[dict] = []
    reported_total = 0

    while len(items) < target:
        try:
            payload = client.get_json(
                "/search/code",
                params={"q": q, "per_page": per_page, "page": page},
                cache_ttl=3600,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 422:
                raise
            raise SearchRejectedError(repo, invalid_query=_query_parse_failed(exc.response)) from None
        if payload.get("incomplete_results"):
            raise SearchIncompleteError(
                "GitHub code search returned incomplete_results=true; "
                "retry with --strategy tree"
            )

        page_items = payload.get("items", [])
        items.extend(page_items)

        total_count = payload.get("total_count", 0)
        if cap is not None:
            total_count = min(total_count, cap)
        reported_total = total_count
        if len(items) >= total_count or len(page_items) < per_page:
            break
        page += 1

    parsed = [CodeMatch.model_validate(item) for item in items[:target]]
    return CodeSearchResult(
        items=parsed,
        total_count=reported_total,
        has_more=reported_total > len(parsed),
    )


__all__ = [
    "CodeMatch",
    "CodeSearchResult",
    "GITHUB_SEARCH_RESULT_LIMIT",
    "SearchIncompleteError",
    "SearchRejectedError",
    "code_search_available",
    "search_code",
    "search_code_detailed",
]
