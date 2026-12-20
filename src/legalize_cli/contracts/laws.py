from __future__ import annotations

from typing import Literal, Optional

from pydantic import Field

from ..laws.model import ArticleNo, Frontmatter
from ..laws.list import LawEntry
from .common import ContractModel, LawVersion, RepositorySnapshot, ResultBase, SourceReference


class LawResult(ResultBase):
    kind: Literal["laws.get"] = "laws.get"
    law: str
    category: str
    version: LawVersion
    source: SourceReference
    frontmatter: Frontmatter
    body: str


class LawArticleResult(ResultBase):
    kind: Literal["laws.article"] = "laws.article"
    law: str
    category: str
    version: LawVersion
    source: SourceReference
    article_no: ArticleNo
    status: Literal["active", "deleted"]
    annotations: list[str]
    parent_structure: list[str]
    content: str


class SupplementInfo(ContractModel):
    block_id: str
    supplement_no: Optional[str]
    supplement_date: Optional[str]
    title: Optional[str]
    header: str
    line: int
    preview: str


class LawMatch(ContractModel):
    section: Literal["main", "supplement"]
    article_no: Optional[str]
    line: int
    column: int
    excerpt: str
    block_id: Optional[str] = None
    supplement_no: Optional[str] = None
    supplement_date: Optional[str] = None


class LawSectionResult(ResultBase):
    law: str
    category: str
    version: LawVersion
    source: SourceReference
    next_cursor: Optional[str] = None


class LawSupplementsResult(LawSectionResult):
    kind: Literal["laws.supplements"] = "laws.supplements"
    items: list[SupplementInfo]


class LawSupplementResult(LawSectionResult):
    kind: Literal["laws.supplement"] = "laws.supplement"
    candidates: list[SupplementInfo] = Field(default_factory=list)
    block: Optional[SupplementInfo] = None
    article_no: Optional[str] = None
    content: Optional[str] = None


class LawSearchResult(LawSectionResult):
    kind: Literal["laws.search"] = "laws.search"
    keyword: str
    match: Literal["literal", "article_no"]
    items: list[LawMatch]


class LawListResult(ResultBase):
    kind: Literal["laws.list"] = "laws.list"
    snapshot: RepositorySnapshot
    total: int
    page: int
    page_size: int
    next_page: Optional[int]
    items: list[LawEntry]


class LawDiffVersion(ContractModel):
    version: LawVersion
    source: SourceReference


class ArticleChangeResult(ContractModel):
    article_no: ArticleNo
    status: Literal["modified", "added", "removed", "renamed", "whitespace-only", "unchanged"]
    hunk: Optional[str] = None
    from_article_no: Optional[ArticleNo] = None
    similarity: Optional[float] = None


class LawDiffResult(ResultBase):
    kind: Literal["laws.diff"] = "laws.diff"
    law: str
    category: str
    a: LawDiffVersion
    b: LawDiffVersion
    mode: Literal["article", "unified"]
    changes: list[ArticleChangeResult] = Field(default_factory=list)
    text: Optional[str] = None


__all__ = [
    "ArticleChangeResult", "LawArticleResult", "LawDiffResult", "LawDiffVersion",
    "LawListResult", "LawResult", "LawMatch", "LawSearchResult",
    "LawSupplementsResult", "LawSupplementResult", "SupplementInfo",
]
