"""``GET /search/code`` wrapper — requires a GitHub token or a local clone."""

from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, ConfigDict

from ..http import GitHubClient
from ..local_git import is_local_repo
from ..util.errors import AuthError, LegalizeError

GITHUB_SEARCH_RESULT_LIMIT = 1000


class SearchIncompleteError(LegalizeError):
    """Raised when GitHub reports ``incomplete_results`` for code search."""

    exit_code = 11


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
    # GitHub serves at most 1,000 results and caps total_count to match. A
    # local clone has no such cap, so its count is the real number of files.
    cap = None if is_local_repo(client, owner, name) else GITHUB_SEARCH_RESULT_LIMIT
    target = max(limit, 1) if cap is None else min(max(limit, 1), cap)
    per_page = min(target, 100)
    page = 1
    items: list[dict] = []
    reported_total = 0

    while len(items) < target:
        payload = client.get_json(
            "/search/code",
            params={"q": q, "per_page": per_page, "page": page},
            cache_ttl=3600,
        )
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
    "code_search_available",
    "search_code",
    "search_code_detailed",
]
