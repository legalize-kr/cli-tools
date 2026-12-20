"""Unit tests for the GitHub code search wrapper."""

from __future__ import annotations

import httpx
import pytest

from legalize_cli.github.search_code import SearchIncompleteError, search_code, search_code_detailed
from legalize_cli.http import GitHubClient
from legalize_cli.util.errors import LegalizeError


def _item(index: int) -> dict:
    return {
        "path": f"kr/테스트{index}/법률.md",
        "sha": f"sha-{index}",
        "name": "법률.md",
    }


def test_search_code_fetches_pages_up_to_limit() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        page = request.url.params.get("page")
        if page == "1":
            return httpx.Response(
                200,
                json={
                    "total_count": 101,
                    "incomplete_results": False,
                    "items": [_item(i) for i in range(100)],
                },
            )
        if page == "2":
            return httpx.Response(
                200,
                json={
                    "total_count": 101,
                    "incomplete_results": False,
                    "items": [_item(100)],
                },
            )
        return httpx.Response(404, json={"message": f"unexpected {url}"})

    client = GitHubClient(
        transport=httpx.MockTransport(handler),
        token="fake-token",
        token_source="flag",
    )

    matches = search_code(client, "테스트", repo="legalize-kr/legalize-kr", limit=101)

    assert len(matches) == 101
    assert matches[-1].path == "kr/테스트100/법률.md"
    assert any("page=2" in url for url in calls)


def test_search_code_raises_on_incomplete_results() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "total_count": 10,
                "incomplete_results": True,
                "items": [_item(1)],
            },
        )

    client = GitHubClient(
        transport=httpx.MockTransport(handler),
        token="fake-token",
        token_source="flag",
    )

    with pytest.raises(SearchIncompleteError):
        search_code(client, "테스트", repo="legalize-kr/legalize-kr")


@pytest.mark.parametrize("content", [
    b"not json", b'{"message":', b'{"message":42}', b'[]',
    b'{"message":"rejected input: ERROR_TYPE_QUERY_PARSING_FATAL"}',
])
def test_unconfirmed_422_does_not_blame_the_query(content) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(422, content=content))
    with GitHubClient(token="test", token_source="flag", transport=transport) as client:
        with pytest.raises(LegalizeError, match="검색 요청") as exc:
            search_code(client, "민법", repo="legalize-kr/legalize-kr")
    assert "검색식" not in str(exc.value)


def test_parse_diagnostic_in_validation_errors_is_recognized() -> None:
    payload = {
        "message": "Validation Failed",
        "errors": [{"message": "ERROR_TYPE_QUERY_PARSING_FATAL unable to parse query!"}],
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(422, json=payload))
    with GitHubClient(token="test", token_source="flag", transport=transport) as client:
        with pytest.raises(LegalizeError, match="검색식"):
            search_code(client, "제1조 (목적)", repo="legalize-kr/legalize-kr")


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_non_422_http_errors_are_preserved(status) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(status))
    with GitHubClient(token="test", token_source="flag", transport=transport) as client:
        with pytest.raises(httpx.HTTPStatusError) as exc:
            search_code(client, "민법", repo="legalize-kr/legalize-kr")
    assert exc.value.response.status_code == status


def test_github_total_count_is_capped_at_the_result_limit() -> None:
    # GitHub serves at most 1,000 results, so a larger total cannot be paged.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"total_count": 5794, "incomplete_results": False, "items": [_item(1)]},
        )

    client = GitHubClient(
        transport=httpx.MockTransport(handler),
        token="fake-token",
        token_source="flag",
    )

    result = search_code_detailed(client, "시행", repo="legalize-kr/legalize-kr", limit=1)

    assert (result.total_count, result.has_more) == (1000, True)
