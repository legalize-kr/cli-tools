"""Page a single resolved law before passing it to the CLI or MCP renderer."""

from __future__ import annotations

from itertools import islice

from ..contracts.laws import LawSearchResult, LawSupplementResult, LawSupplementsResult
from ..contracts.requests import LawSearchRequest, LawSupplementRequest, LawSupplementsRequest
from ..laws.sections import LawSections, article_number, fingerprint
from ..util.errors import InputValidationError, NotFoundError, ResponseTooLargeError
from .context import ServiceContext
from .laws import get_law
from .limits import MAX_CANONICAL_BYTES


def _load(context, request):
    loaded = get_law(context, request)
    law = loaded.result
    revision = fingerprint(law.source.path, law.source.ref)
    key = fingerprint(revision, type(request).__name__, request.model_dump_json(exclude={"cursor"}))
    offset = 0
    if request.cursor:
        prefix, position = request.cursor.split(":")
        if prefix != key:
            raise InputValidationError("판본 또는 조회 조건이 달라졌습니다. cursor 없이 다시 조회하세요.")
        offset = int(position)
    first_line = 1 + len(loaded.raw_text.splitlines()) - len(law.body.splitlines())
    sections = LawSections(law.body, first_line, revision)
    fields = dict(law=law.law, category=law.category, version=law.version,
                  source=law.source, warnings=law.warnings)
    return sections, fields, key, offset


def _page(values, limit, key, offset, build):
    """Read one extra item for lookahead. Include the cursor in the JSON budget."""
    if isinstance(values, str):
        window = values[offset:offset + limit + 1]
    else:
        window = list(islice(values, offset, offset + limit + 1))
    if offset and not window:
        raise InputValidationError("cursor가 조회 범위를 벗어났습니다.")
    size = min(limit, len(window))
    while True:
        if isinstance(window, str) and size < len(window):
            # Prefer a complete line unless the line itself exceeds a page.
            boundary = window.rfind("\n", 0, size)
            if boundary >= 0:
                size = boundary + 1
        cursor = f"{key}:{offset + size}" if size < len(window) else None
        result = build(window[:size], cursor)
        if len(result.model_dump_json(by_alias=True).encode()) <= MAX_CANONICAL_BYTES:
            return result
        if size <= 1:
            raise ResponseTooLargeError("단일 항목이 응답 한도를 초과합니다.", source=result.source.model_dump())
        size //= 2


def _filtered(sections, request):
    return [b for b in sections.blocks
            if (request.supplement_no is None or request.supplement_no == b.info.supplement_no)
            and (request.supplement_date is None or request.supplement_date == b.info.supplement_date)]


def list_supplements(context: ServiceContext, request: LawSupplementsRequest) -> LawSupplementsResult:
    sections, fields, key, offset = _load(context, request)
    return _page(
        (b.info for b in _filtered(sections, request)), request.limit, key, offset,
        lambda items, cursor: LawSupplementsResult(**fields, items=items, next_cursor=cursor),
    )


def get_supplement(context: ServiceContext, request: LawSupplementRequest) -> LawSupplementResult:
    if request.block_id and (request.supplement_no or request.supplement_date):
        raise InputValidationError("block_id와 공포번호·공포일자 조건은 함께 지정할 수 없습니다.")
    if not (request.block_id or request.supplement_no or request.supplement_date):
        raise InputValidationError("laws_supplements에서 block_id를 선택하거나 공포번호와 공포일자를 지정하세요.")
    number = article_number(request.article_no) if request.article_no is not None else None
    sections, fields, key, offset = _load(context, request)
    if request.block_id:
        block = next((b for b in sections.blocks if b.info.block_id == request.block_id), None)
        if block is None:
            raise InputValidationError("이 판본에 없는 block_id입니다. laws_supplements에서 다시 선택하세요.")
    else:
        matches = _filtered(sections, request)
        if not matches:
            raise NotFoundError("선택한 판본에 해당 부칙이 없습니다.")
        if len(matches) != 1 or not (request.supplement_no and request.supplement_date):
            return _page(
                (b.info for b in matches), request.limit, key, offset,
                lambda items, cursor: LawSupplementResult(**fields, candidates=items, next_cursor=cursor),
            )
        block = matches[0]
    return _page(
        sections.content(block, number), 60_000, key, offset,
        lambda text, cursor: LawSupplementResult(
            **fields, block=block.info, article_no=number, content=text, next_cursor=cursor,
        ),
    )


def search_law(context: ServiceContext, request: LawSearchRequest) -> LawSearchResult:
    exact = article_number(request.keyword) if request.match == "article_no" else None
    sections, fields, key, offset = _load(context, request)
    return _page(
        sections.matches(request.keyword, exact), request.limit, key, offset,
        lambda items, cursor: LawSearchResult(
            **fields, keyword=request.keyword, match=request.match, items=items, next_cursor=cursor,
        ),
    )
