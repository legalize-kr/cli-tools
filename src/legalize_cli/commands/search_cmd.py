"""``legalize search <keyword>`` — unified legal-document search."""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional

import typer

from ..config import ADMRULES_REPO, LAWS_REPO, ORDINANCES_REPO, OWNER, PRECEDENTS_REPO
from ..github.search_code import SearchIncompleteError, code_search_available
from ..search.code_search import code_search_items
from ..search.strategies import select_strategy
from ..search.tree_filter import tree_filter_items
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
    client, cache = make_client(opts)
    warnings: List[str] = []
    chosen = strategy

    try:
        repos = _SCOPE_REPOS.values() if scope == "all" else [_SCOPE_REPOS[scope]]
        chosen = select_strategy(
            # A local clone can be body-searched without a token. `auto` picks
            # body search only if that holds for every dataset in scope, so
            # `strategy_used` never claims more than was searched.
            token_present=all(code_search_available(client, f"{OWNER}/{repo}") for repo in repos),
            scope=scope,  # type: ignore[arg-type]
            user_choice=strategy,
        )

        items: List[dict] = []

        if scope in ("laws", "all"):
            items.extend(
                _laws_items(
                    client,
                    cache,
                    keyword,
                    chosen,
                    strategy,
                    heavy_content_scan,
                    yes_exhaust,
                    warnings,
                    limit,
                )
            )
        if scope in ("precedents", "all"):
            items.extend(
                _precedents_items(client, cache, keyword, chosen, strategy, warnings, limit)
            )
        if scope in ("admrules", "all"):
            items.extend(
                _repo_items(
                    client,
                    cache,
                    keyword,
                    chosen,
                    strategy,
                    warnings,
                    repo=ADMRULES_REPO,
                    source="admrules",
                    heavy=heavy_content_scan,
                    yes_exhaust=yes_exhaust,
                    limit=limit,
                )
            )
        if scope in ("ordinances", "all"):
            items.extend(
                _repo_items(
                    client,
                    cache,
                    keyword,
                    chosen,
                    strategy,
                    warnings,
                    repo=ORDINANCES_REPO,
                    source="ordinances",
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


def _warn_path_only(
    warnings: List[str], *, source: str, searchable: bool, chosen: str, requested: str
) -> None:
    """Say why ``source`` got a path search instead of the body search.

    An agent reading ``strategy_used`` alone cannot tell which datasets had
    their bodies searched, so every dataset left on paths gets a reason, except
    when the user asked for ``tree`` and body search was available.
    """
    if not searchable:
        scope = "" if source == "laws" else f" for {source}"
        warnings.append(f"no GITHUB_TOKEN — code-search unavailable{scope}; using tree strategy")
    elif chosen == "tree" and requested == "auto":
        warnings.append(
            f"{source} has a local clone, but auto used tree because another dataset in "
            "scope cannot be body-searched; pass --strategy code to search its body"
        )


def _laws_items(
    client,
    cache,
    keyword: str,
    chosen: str,
    requested: str,
    heavy: bool,
    yes_exhaust: bool,
    warnings: List[str],
    limit: int,
) -> List[dict]:
    searchable = code_search_available(client, f"{OWNER}/{LAWS_REPO}")
    if chosen == "code" and searchable:
        try:
            return code_search_items(
                client,
                keyword,
                repo=f"{OWNER}/{LAWS_REPO}",
                source="laws",
                limit=limit,
            )
        except AuthError:
            warnings.append("code-search failed — falling back to tree")
        except SearchIncompleteError as exc:
            warnings.append(f"{exc}; falling back to tree")
    _warn_path_only(
        warnings, source="laws", searchable=searchable, chosen=chosen, requested=requested
    )
    return tree_filter_items(
        client,
        cache,
        keyword,
        heavy_content_scan=heavy,
        yes_exhaust=yes_exhaust,
        source="laws",
    )


def _precedents_items(
    client,
    cache,
    keyword: str,
    chosen: str,
    requested: str,
    warnings: List[str],
    limit: int,
) -> List[dict]:
    searchable = code_search_available(client, f"{OWNER}/{PRECEDENTS_REPO}")
    if chosen == "code" and searchable:
        try:
            return code_search_items(
                client,
                keyword,
                repo=f"{OWNER}/{PRECEDENTS_REPO}",
                source="precedents",
                limit=limit,
            )
        except AuthError:
            warnings.append("code-search failed for precedents — falling back to tree")
        except SearchIncompleteError as exc:
            warnings.append(f"{exc}; falling back to tree")
    _warn_path_only(
        warnings, source="precedents", searchable=searchable, chosen=chosen, requested=requested
    )
    return tree_filter_items(
        client,
        cache,
        keyword,
        repo=PRECEDENTS_REPO,
        source="precedents",
    )


def _repo_items(
    client,
    cache,
    keyword: str,
    chosen: str,
    requested: str,
    warnings: List[str],
    *,
    repo: str,
    source: str,
    heavy: bool = False,
    yes_exhaust: bool = False,
    limit: int = 100,
) -> List[dict]:
    searchable = code_search_available(client, f"{OWNER}/{repo}")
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
            warnings.append(f"code-search failed for {source} — falling back to tree")
        except SearchIncompleteError as exc:
            warnings.append(f"{source} {exc}; falling back to tree")
    _warn_path_only(
        warnings, source=source, searchable=searchable, chosen=chosen, requested=requested
    )
    return tree_filter_items(
        client,
        cache,
        keyword,
        repo=repo,
        heavy_content_scan=heavy,
        yes_exhaust=yes_exhaust,
        source=source,
    )


__all__ = ["register", "search_cmd"]
