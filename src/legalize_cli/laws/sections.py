"""Locate law text in the selected Markdown file, without interpreting applicability."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from typing import Iterator

from ..contracts.laws import LawMatch, SupplementInfo
from ..util.article_parse import parse_article_query
from ..util.errors import ArticleNotFoundError, InputValidationError, ParserError
from .articles import article_spans

_SECTION = re.compile(r"^##\s+부칙\s*$")
# Two observed headers have an unmatched parenthesis around the amending law.
_HEADER = re.compile(
    r"^부칙\s*(?P<title>\(.*|[^<]*\))?\s*<제(?P<no>\d+)호,\s*"
    r"(?P<year>\d{4})\.\s*(?P<month>\d{1,2})\.\s*(?P<day>\d{1,2})\.?\s*>\s*$"
)
_TOKEN = re.compile(r"제\s*(?P<jo>\d+)\s*조(?:\s*의\s*(?P<ui>\d+))?")
_HEADING = re.compile(r"(?P<number>" + _TOKEN.pattern + r")\s*\([^)]+\)(?!\s*제\d+항|[을를]\s)")
_OMITTED = re.compile(r"제\d+조(?:의\d+)?(?:\s*(?:부터|및|ㆍ|,).*?)?\s*생략\.?\s*$")
_BRANCH_RANGE = re.compile(r"제(?P<jo>\d+)조의(?P<first>\d{1,9})\s*(?:부터|내지)\s*제(?P=jo)조의(?P<last>\d{1,9})")
_QUOTE = re.compile(r"다음과\s*같이\s*(?:한다|하고|신설|개정|변경)")


def article_number(text: str) -> str:
    try:
        query = parse_article_query(text)
    except ParserError as exc:
        raise InputValidationError("제43조 또는 제43조의2처럼 조문 번호 하나를 입력하세요.") from exc
    return f"제{query.jo}조" + (f"의{query.ui}" if query.ui else "")


def fingerprint(*parts: str) -> str:
    return sha256("\0".join(parts).encode()).hexdigest()[:32]


@dataclass(frozen=True)
class Block:
    start: int
    end: int
    info: SupplementInfo


def blocks(lines: list[str], section: int, first_line: int, revision: str) -> list[Block]:
    starts: list[tuple[int, re.Match | None]] = [
        (i, m) for i in range(section + 1, len(lines)) if (m := _HEADER.match(lines[i]))
    ]
    # Keep a headerless introduction (or a completely unstructured section) readable.
    first = starts[0][0] if starts else len(lines)
    if any(line.strip() for line in lines[section + 1:first]):
        starts.insert(0, (section, None))
    result = []
    for index, (start, header) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else len(lines)
        title = number = stamp = None
        if header:
            number = header["no"]
            title = (header["title"] or "").strip().removeprefix("(").removesuffix(")") or None
            try:
                stamp = date(int(header["year"]), int(header["month"]), int(header["day"])).isoformat()
            except ValueError:
                pass  # Retain the original header and ID even for an invalid source date.
        line = first_line + start
        preview = next((s.strip()[:100] for s in lines[start + 1:end] if s.strip()), "")
        info = SupplementInfo(
            block_id=fingerprint(revision, str(line)), line=line, supplement_no=number,
            supplement_date=stamp, title=title, header=lines[start].rstrip(), preview=preview,
        )
        result.append(Block(start, end, info))
    return result


def supplement_spans(lines: list[str], block: Block) -> Iterator[tuple[int, int, str]]:
    """Only titled, top-level lines can start an addressable supplementary article."""
    quoted: set[str] = set()
    branches = None
    start = block.start
    active = None
    for i in range(block.start + 1, block.end):
        line = lines[i]
        if not line.strip():
            continue
        heading = _HEADING.match(line)
        number = re.sub(r"\s", "", heading["number"]) if heading else None
        # A single instruction can introduce several replacement articles.
        if number and number in quoted:
            quoted.remove(number)
            continue
        if branches and heading and heading["jo"] == branches["jo"] and heading["ui"]:
            if len(heading["ui"]) <= 9 and int(branches["first"]) <= int(heading["ui"]) <= int(branches["last"]):
                continue
        if heading:
            quoted.clear()
            branches = None
        if _QUOTE.search(line):
            quoted = {re.sub(r"\s", "", m[0]) for m in _TOKEN.finditer(line)}
            if number:
                quoted.discard(number)
            branches = _BRANCH_RANGE.search(line)
        if heading or _OMITTED.match(line):
            if active:
                yield start, i, active
            start = i
            active = number
    if active:
        yield start, block.end, active


class LawSections:
    def __init__(self, body: str, first_line: int, revision: str):
        self.lines = body.splitlines(keepends=True)
        self.first_line = first_line
        self.section = next((i for i, s in enumerate(self.lines) if _SECTION.match(s)), len(self.lines))
        self.blocks = blocks(self.lines, self.section, first_line, revision)

    def content(self, block: Block, number: str | None) -> str:
        if number is None:
            return "".join(self.lines[block.start:block.end])
        spans = [(a, b) for a, b, n in supplement_spans(self.lines, block) if n == number]
        if len(spans) != 1:
            raise ArticleNotFoundError(
                "이 부칙에서 해당 조문을 하나로 식별할 수 없습니다. article_no 없이 부칙 전문을 확인하세요."
            )
        start, end = spans[0]
        return "".join(self.lines[start:end])

    def matches(self, keyword: str, exact: str | None) -> Iterator[LawMatch]:
        pattern = _TOKEN if exact else re.compile(re.escape(keyword))
        articles = {}
        owners = {}
        for start, end, number in article_spans(self.lines[:self.section]):
            articles.update(dict.fromkeys(range(start, end), number))
        for block in self.blocks:
            owners.update(dict.fromkeys(range(block.start, block.end), block.info))
            spans = list(supplement_spans(self.lines, block))
            counts = Counter(number for _, _, number in spans)
            for start, end, number in spans:
                if counts[number] == 1:
                    articles.update(dict.fromkeys(range(start, end), number))
        for i, line in enumerate(self.lines):
            for hit in pattern.finditer(line):
                if exact and re.sub(r"\s", "", hit[0]) != exact:
                    continue
                info = owners.get(i)
                yield LawMatch(
                    section="main" if i < self.section else "supplement",
                    article_no=articles.get(i), line=self.first_line + i, column=hit.start() + 1,
                    excerpt=line[max(0, hit.start() - 60):hit.end() + 60].rstrip("\r\n"),
                    block_id=info.block_id if info else None,
                    supplement_no=info.supplement_no if info else None,
                    supplement_date=info.supplement_date if info else None,
                )
