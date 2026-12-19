"""Match paths in the tree, optionally scanning the remaining file bodies.

For remote scans, check the available rate-limit budget against twice the
number of tree entries unless the user passes ``--yes-exhaust-quota``.
"""

from __future__ import annotations

from typing import Dict, List, Optional

from ..cache import DiskCache
from ..config import LAWS_REPO, OWNER
from ..github.contents import get_file_raw
from ..github.trees import get_tree
from ..http import GitHubClient
from ..local_git import is_local_repo
from ..util.errors import LegalizeError
from .unicode import normalize_query, query_variants


def tree_filter_items(
    client: GitHubClient,
    cache: Optional[DiskCache],
    query: str,
    *,
    owner: str = OWNER,
    repo: str = LAWS_REPO,
    ref: str = "HEAD",
    heavy_content_scan: bool = False,
    yes_exhaust: bool = False,
    source: str = "laws",
) -> List[Dict[str, str]]:
    """Return ``items[]`` from the tree-filter strategy."""
    items, _ = tree_filter_detailed(
        client, query, owner=owner, repo=repo, ref=ref,
        heavy_content_scan=heavy_content_scan, yes_exhaust=yes_exhaust, source=source,
    )
    return items


def tree_filter_detailed(
    client: GitHubClient,
    query: str,
    *,
    owner: str = OWNER,
    repo: str = LAWS_REPO,
    ref: str = "HEAD",
    heavy_content_scan: bool = False,
    yes_exhaust: bool = False,
    source: str = "laws",
) -> tuple[List[Dict[str, str]], int]:
    """Return matches and the number of file bodies actually searched."""
    canonical, alt = query_variants(query)
    entries = get_tree(client, owner, repo, ref)

    candidates: List[str] = []
    for entry in entries:
        if entry.type != "blob":
            continue
        path = entry.path
        if canonical in path or alt in path:
            candidates.append(path)

    items: List[Dict[str, str]] = [
        {"source": source, "path": p, "match_type": "title"} for p in candidates
    ]

    if not heavy_content_scan:
        return items, 0

    # Heavy scan: pre-flight the budget. A local clone spends none of it, and the
    # last rate limit seen then belongs to a request for another dataset.
    rl = getattr(client, "last_rate_limit", None)
    if rl is not None and not is_local_repo(client, owner, repo):
        needed = 2 * len(entries)  # worst-case: fetch every blob
        if needed > rl.remaining and not yes_exhaust:
            raise LegalizeError(
                f"would exceed rate-limit budget (need {needed}, have {rl.remaining}); "
                "pass --yes-exhaust-quota to proceed or set GITHUB_TOKEN"
            )

    # Only files that did not match by path need a body read.
    scanned = 0
    canonical_lower = canonical.lower()
    alt_lower = alt.lower()
    for entry in entries:
        if entry.type != "blob" or entry.path in candidates:
            continue
        body = get_file_raw(client, owner, repo, entry.path).decode(
            "utf-8", errors="replace"
        )
        normalized = normalize_query(body).lower()
        scanned += 1
        if canonical_lower in normalized or alt_lower in normalized:
            items.append({"source": source, "path": entry.path, "match_type": "body"})

    return items, scanned


__all__ = ["tree_filter_detailed", "tree_filter_items"]
