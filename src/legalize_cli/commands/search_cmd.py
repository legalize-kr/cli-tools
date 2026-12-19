"""``legalize search <keyword>`` — unified legal-document search."""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional

import typer

from ..config import ADMRULES_REPO, LAWS_REPO, ORDINANCES_REPO, OWNER, PRECEDENTS_REPO
from ..github.search_code import SearchIncompleteError, code_search_available
from ..search.code_search import code_search_items
from ..search.strategies import select_strategy
from ..search.tree_filter import tree_filter_detailed
from ..util.cli_common import (
    build_global_opts,
    emit_json,
    handle_domain_error,
    make_client,
)
from ..util.errors import AuthError, LegalizeError

_SCOPE_REPOS = {
    "laws": LAWS_REPO,
    "precedents": PRECEDENTS_REPO,
    "admrules": ADMRULES_REPO,
    "ordinances": ORDINANCES_REPO,
}


def register(app: typer.Typer) -> None:
    """Attach the ``search`` command to ``app``."""
    app.command("search", help="Keyword search over legalize-kr document repos.")(
        search_cmd
    )


def search_cmd(
    keyword: str = typer.Argument(..., metavar="<keyword>"),
    scope: str = typer.Option("all", "--in"),
    category: Optional[str] = typer.Option(None, "--category"),
    limit: int = typer.Option(50, "--limit", min=1, max=500),
    strategy: str = typer.Option("auto", "--strategy"),
    heavy_content_scan: bool = typer.Option(False, "--heavy-content-scan"),
    yes_exhaust: bool = typer.Option(False, "--yes-exhaust-quota"),
    json_output: bool = typer.Option(False, "--json"),
    token: Optional[str] = typer.Option(None, "--token"),
    no_cache: bool = typer.Option(False, "--no-cache"),
    cache_dir: Optional[Path] = typer.Option(None, "--cache-dir"),
    offline: bool = typer.Option(False, "--offline"),
) -> None:
    """Search mirrored legal document repos by keyword."""
    if scope not in ("laws", "precedents", "admrules", "ordinances", "all"):
        raise typer.BadParameter(
            "--in must be laws|precedents|admrules|ordinances|all"
        )
    if strategy not in ("auto", "code", "tree", "metadata"):
        raise typer.BadParameter("--strategy must be auto|code|tree|metadata")

    opts = build_global_opts(token, no_cache, cache_dir, offline, json_output)
    client, _ = make_client(opts)
    warnings: List[str] = []
    chosen = strategy

    try:
        repos = _SCOPE_REPOS if scope == "all" else {scope: _SCOPE_REPOS[scope]}
        chosen = select_strategy(
            # CLI auto selects one strategy for the whole scope. Report any
            # per-dataset fallback separately in warnings.
            token_present=all(
                code_search_available(client, f"{OWNER}/{repo}") for repo in repos.values()
            ),
            scope=scope,  # type: ignore[arg-type]
            user_choice=strategy,
        )

        items: List[dict] = []

        for source, repo in repos.items():
            items.extend(
                _repo_items(
                    client,
                    keyword,
                    chosen,
                    strategy,
                    warnings,
                    repo=repo,
                    source=source,
                    heavy=heavy_content_scan,
                    yes_exhaust=yes_exhaust,
                    limit=limit,
                )
            )

        items = items[:limit]
    except LegalizeError as exc:
        raise handle_domain_error(exc) from exc
    finally:
        client.close()

    if json_output:
        emit_json(
            {
                "query": keyword,
                "strategy_used": chosen,
                # Whether GitHub saw the token, not whether one is configured:
                # a search answered by local clones alone sends nothing.
                "token_used": client.used_token,
                "items": items,
                "warnings": warnings,
            },
            kind="search.result",
        )
        return

    for item in items:
        typer.echo(f"[{item.get('source', '?')}] {item.get('match_type', '?'):<8}  {item['path']}")
    for warning in warnings:
        typer.echo(f"[warn] {warning}", err=True)


# ---- internals --------------------------------------------------------


def _repo_items(
    client,
    keyword: str,
    chosen: str,
    requested: str,
    warnings: List[str],
    *,
    repo: str,
    source: str,
    heavy: bool,
    yes_exhaust: bool,
    limit: int,
) -> List[dict]:
    searchable = code_search_available(client, f"{OWNER}/{repo}")
    fallback = ""
    if chosen == "code" and searchable:
        try:
            return code_search_items(
                client,
                keyword,
                repo=f"{OWNER}/{repo}",
                source=source,
                limit=limit,
            )
        except AuthError:
            fallback = "code-search failed"
        except SearchIncompleteError:
            fallback = "GitHub code search returned incomplete_results=true"

    items, scanned = tree_filter_detailed(
        client,
        keyword,
        repo=repo,
        heavy_content_scan=heavy and source != "precedents",
        yes_exhaust=yes_exhaust,
        source=source,
    )

    # A scan can read bodies without finding a hit, or skip every file
    # because its path already matched. Report coverage before --limit.
    if heavy or fallback:
        if not searchable and chosen == "code":
            fallback = "code-search unavailable without GITHUB_TOKEN"
        reason = f"{fallback}. " if fallback else ""
        if scanned:
            coverage = f"searched paths and scanned the remaining file bodies ({scanned})"
        elif heavy and source == "precedents":
            coverage = "searched paths only (--heavy-content-scan does not apply to precedents)"
        elif heavy:
            coverage = "searched paths only (no remaining files to scan)"
        else:
            coverage = "searched paths only"
        warnings.append(f"{source} — {reason}tree {coverage}")
    elif not searchable:
        warnings.append(f"no GITHUB_TOKEN — code-search unavailable for {source}; using tree strategy")
    elif requested == "auto":
        warnings.append(
            f"{source} has a local clone, but auto used tree because another dataset in "
            "scope cannot be body-searched; pass --strategy code to search its body"
        )
    return items


__all__ = ["register", "search_cmd"]
