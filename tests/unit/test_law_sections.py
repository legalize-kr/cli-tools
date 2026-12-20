from __future__ import annotations

import pytest

from legalize_cli.laws.sections import LawSections
from legalize_cli.util.errors import ArticleNotFoundError


def test_occurrences_are_distinct_and_exact_at_article_boundaries():
    law = LawSections(
        "##### 제107조 (벌칙)\n① 제43조, 제44조\n"
        "② 제43조, 제44조. 다만 제43조의2는 제43조, 제44조\n"
        "## 다음 장\n제43조제2항\n## 부칙\n부칙 <제1호,2021.1.1>\n제1조(시행일) 제43조 의 3\n",
        1, "ref",
    )
    phrase = list(law.matches("제43조, 제44조", None))
    assert [hit.line for hit in phrase] == [2, 3, 3]
    assert phrase[1].column < phrase[2].column
    assert {hit.article_no for hit in phrase} == {"제107조"}
    exact = list(law.matches("제43조", "제43조"))
    assert [hit.line for hit in exact] == [2, 3, 3, 5]
    assert exact[-1].article_no is None
    assert len(list(law.matches("제43조", None))) == 6


def test_supplement_boundaries_and_quoted_replacement_articles():
    law = LawSections(
        "## 부칙\n부칙(다른 법) <제99호, 2020.5.6>\n"
        "제4조(다른 법률의 개정)\n제34조를 다음과 같이 하고, 제35조는 삭제한다.\n"
        "제34조(구조대) 인용\n제70조 및 제71조를 각각 다음과 같이 한다.\n"
        "제70조(등기) 인용\n\n제71조(준용) 인용\n제5조(위원장)제4항중 용어를 변경한다.\n"
        "제19조의3부터 제19조의5까지를 각각 다음과 같이 신설한다.\n"
        "제19조의3(범위) 신설\n제19조의4(신청) 신설\n제19조의5(요건) 신설\n"
        "제23조(제목)를 삭제한다.\n"
        "제5조(관계) 원문\n제5조의2 (적용례) 가지\n제6조 및 제7조 생략\n",
        10, "rev",
    )
    block, = law.blocks
    assert block.info.line == 11
    assert block.info.title == "다른 법"
    assert law.content(block, "제4조").count("인용") == 3
    assert "제23조(제목)를 삭제한다." in law.content(block, "제4조")
    assert {hit.article_no for hit in law.matches("신설", None)} == {"제4조"}
    assert law.content(block, "제5조") == "제5조(관계) 원문\n"
    assert law.content(block, "제5조의2") == "제5조의2 (적용례) 가지\n"
    assert {hit.article_no for hit in law.matches("인용", None)} == {"제4조"}
    assert next(law.matches("생략", None)).article_no is None
    with pytest.raises(ArticleNotFoundError):
        law.content(block, "제71조")


def test_headerless_blocks_malformed_titles_and_duplicate_articles():
    law = LawSections(
        "## 부칙\n이 법은 즉시 시행한다.\n부칙(다른 법 <제129호, 2015.1.6>\n"
        "제5조(첫째) 내용\n제5조(둘째) 내용\n부칙또 다른 법) <제130호,2015.1.7>\n① 내용",
        1, "ref",
    )
    intro, duplicate, last = law.blocks
    assert intro.info.supplement_date is None and "즉시" in law.content(intro, None)
    assert last.info.supplement_date == "2015-01-07"
    assert duplicate.info.supplement_no == "129"
    with pytest.raises(ArticleNotFoundError):
        law.content(duplicate, "제5조")
    assert law.content(duplicate, None).count("제5조") == 2
    assert next(law.matches("둘째", None)).article_no is None
