"""CLI adapters for the three law section queries."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer
from pydantic import ValidationError

from ..contracts.laws import LawSearchResult, LawSupplementResult
from ..contracts.requests import LawSearchRequest, LawSupplementRequest, LawSupplementsRequest
from ..services.context import ServiceContext
from ..services.law_sections import get_supplement, list_supplements, search_law
from ..util.cli_common import build_global_opts, emit_json, handle_domain_error, make_client
from ..util.errors import LegalizeError
from .list_laws import laws_app


def _run(service, model, arguments, opts):
    try:
        request = model(**arguments)
    except ValidationError as exc:
        raise typer.BadParameter(str(exc)) from exc
    try:
        with ServiceContext(*make_client(opts)) as context:
            result = service(context, request)
    except LegalizeError as exc:
        raise handle_domain_error(exc) from exc
    if opts.json_output:
        payload = result.model_dump(mode="json", exclude={"schema_version", "kind", "version", "source"})
        version = result.version
        payload.update(
            semantic=version.semantic, requested_date=version.requested_date,
            resolved_version_date=version.resolved_version_date,
            resolved_commit_date=version.resolved_commit_date, resolved_commit_sha=result.source.ref,
            path=result.source.path, github_url=result.source.github_url, 출처=result.source.original_url,
            공포일자=version.promulgation_date, 시행일자=version.enforcement_date,
            법령ID=version.law_id, 법령MST=version.law_mst, file_effective_date_only=True,
        )
        emit_json(payload, kind=result.kind)
        return
    for warning in result.warnings:
        typer.echo(f"warning: {warning.message}", err=True)
    if isinstance(result, LawSearchResult):
        for item in result.items:
            where = "본문"
            if item.section == "supplement":
                where = f"부칙 {item.block_id or ''}"
                if item.supplement_no:
                    where += f" 제{item.supplement_no}호 {item.supplement_date or ''}"
            typer.echo(f"{item.line}:{item.column} {where} {item.article_no or ''} {item.excerpt}")
    elif isinstance(result, LawSupplementResult) and result.content is not None:
        typer.echo(result.content, nl=False)
    else:
        items = result.candidates if isinstance(result, LawSupplementResult) else result.items
        for item in items:
            typer.echo(f"{item.block_id} L{item.line} {item.header} {item.preview}")
    if result.next_cursor:
        typer.echo(f"--cursor {result.next_cursor}", err=True)


@laws_app.command("supplements")
def supplements_cmd(
    law_name: str = typer.Argument(...),
    supplement_date: Optional[str] = typer.Option(None, "--supplement-date"),
    supplement_no: Optional[str] = typer.Option(None, "--supplement-no"),
    category: str = typer.Option("법률", "--category"),
    date: Optional[str] = typer.Option(None, "--date"),
    semantic: str = typer.Option("공포일자", "--semantic"),
    limit: int = typer.Option(30, "--limit"),
    cursor: Optional[str] = typer.Option(None, "--cursor"),
    json_output: bool = typer.Option(False, "--json"),
    token: Optional[str] = typer.Option(None, "--token"),
    no_cache: bool = typer.Option(False, "--no-cache"),
    cache_dir: Optional[Path] = typer.Option(None, "--cache-dir"),
    offline: bool = typer.Option(False, "--offline"),
) -> None:
    """List supplementary provisions by promulgation date or number."""
    opts = build_global_opts(token, no_cache, cache_dir, offline, json_output)
    _run(list_supplements, LawSupplementsRequest, dict(
        law_name=law_name, supplement_date=supplement_date, supplement_no=supplement_no,
        category=category, date=date, semantic=semantic,
        limit=limit, cursor=cursor,
    ), opts)


@laws_app.command("supplement")
def supplement_cmd(
    law_name: str = typer.Argument(...),
    block_id: Optional[str] = typer.Option(None, "--block-id"),
    article_no: Optional[str] = typer.Option(None, "--article-no"),
    supplement_date: Optional[str] = typer.Option(None, "--supplement-date"),
    supplement_no: Optional[str] = typer.Option(None, "--supplement-no"),
    category: str = typer.Option("법률", "--category"),
    date: Optional[str] = typer.Option(None, "--date"),
    semantic: str = typer.Option("공포일자", "--semantic"),
    limit: int = typer.Option(30, "--limit"),
    cursor: Optional[str] = typer.Option(None, "--cursor"),
    json_output: bool = typer.Option(False, "--json"),
    token: Optional[str] = typer.Option(None, "--token"),
    no_cache: bool = typer.Option(False, "--no-cache"),
    cache_dir: Optional[Path] = typer.Option(None, "--cache-dir"),
    offline: bool = typer.Option(False, "--offline"),
) -> None:
    """Read a block or article by block ID or a date and number pair."""
    opts = build_global_opts(token, no_cache, cache_dir, offline, json_output)
    _run(get_supplement, LawSupplementRequest, dict(
        law_name=law_name, block_id=block_id, article_no=article_no,
        supplement_date=supplement_date, supplement_no=supplement_no, category=category,
        date=date, semantic=semantic, limit=limit,
        cursor=cursor,
    ), opts)


@laws_app.command("search")
def search_cmd(
    law_name: str = typer.Argument(...),
    keyword: str = typer.Argument(...),
    match: str = typer.Option("literal", "--match"),
    category: str = typer.Option("법률", "--category"),
    date: Optional[str] = typer.Option(None, "--date"),
    semantic: str = typer.Option("공포일자", "--semantic"),
    limit: int = typer.Option(30, "--limit"),
    cursor: Optional[str] = typer.Option(None, "--cursor"),
    json_output: bool = typer.Option(False, "--json"),
    token: Optional[str] = typer.Option(None, "--token"),
    no_cache: bool = typer.Option(False, "--no-cache"),
    cache_dir: Optional[Path] = typer.Option(None, "--cache-dir"),
    offline: bool = typer.Option(False, "--offline"),
) -> None:
    """Locate literal text or exact article numbers within one law."""
    opts = build_global_opts(token, no_cache, cache_dir, offline, json_output)
    _run(search_law, LawSearchRequest, dict(
        law_name=law_name, keyword=keyword, match=match,
        category=category, date=date, semantic=semantic,
        limit=limit, cursor=cursor,
    ), opts)
