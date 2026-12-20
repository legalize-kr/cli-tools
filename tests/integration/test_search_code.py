"""Integration test for code-search strategy (token-backed)."""

from __future__ import annotations

import json

import httpx
import pytest
from typer.testing import CliRunner

from legalize_cli.__main__ import app
from legalize_cli.http import GitHubClient

from .conftest import install_client_factory


@pytest.mark.parametrize("strategy", ["auto", "code"])
@pytest.mark.parametrize("flags", [[], ["--json"]])
@pytest.mark.parametrize(("message", "diagnostic"), [
    ("ERROR_TYPE_QUERY_PARSING_FATAL unable to parse query!", "검색식"),
    ("Validation Failed", "검색 요청"),
])
def test_search_rejection_is_a_safe_cli_error(
    httpx_mock, strategy, flags, message, diagnostic
) -> None:
    httpx_mock.add_response(json={
        "total_count": 1, "items": [{"name": "a.md", "path": "a.md", "sha": "a" * 40}],
    })
    httpx_mock.add_response(status_code=422, json={"message": message + " private-data"})
    result = CliRunner().invoke(app, [
        "search", "제1조 (목적)", "--in", "all", "--strategy", strategy,
        "--token", "test-token", "--no-cache", *flags,
    ])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "legalize-kr/precedent-kr" in result.stderr
    assert "HTTP 422" in result.stderr and diagnostic in result.stderr
    for secret in ("Traceback", "https://", "test-token", "제1조", "private-data"):
        assert secret not in result.stderr
    requests = httpx_mock.get_requests()
    assert all(request.url.path == "/search/code" for request in requests)
    assert [request.url.params["q"] for request in requests] == [
        f"제1조 (목적) repo:legalize-kr/{repo} extension:md"
        for repo in ("legalize-kr", "precedent-kr")
    ]


def test_search_with_token_uses_code_strategy(monkeypatch) -> None:
    search_payload = {
        "total_count": 1,
        "items": [
            {
                "path": "kr/민법/법률.md",
                "sha": "abc123",
                "name": "법률.md",
                "html_url": "https://github.com/legalize-kr/legalize-kr/blob/main/kr/민법/법률.md",
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/search/code" in url:
            return httpx.Response(200, json=search_payload)
        # Precedents index fetched via raw CDN (scope=all fallbacks).
        if "raw.githubusercontent.com" in url:
            return httpx.Response(200, content=b"{}")
        return httpx.Response(404, json={"message": f"no route for {url}"})

    install_client_factory(
        monkeypatch,
        lambda opts: (
            GitHubClient(
                transport=httpx.MockTransport(handler),
                token="fake-token",
                token_source="flag",
            ),
            None,
        ),
    )

    runner = CliRunner()
    result = runner.invoke(
        app,
        ["search", "재산분할", "--in", "laws", "--json", "--token", "fake-token"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["schema_version"] == "1.0"
    assert payload["kind"] == "search.result"
    assert payload["strategy_used"] == "code"
    assert payload["token_used"] is True
    assert payload["items"] == [
        {"source": "laws", "path": "kr/민법/법률.md", "match_type": "body"}
    ]


def test_search_falls_back_to_tree_on_incomplete_code_search(monkeypatch) -> None:
    search_payload = {
        "total_count": 1,
        "incomplete_results": True,
        "items": [
            {
                "path": "kr/민법/법률.md",
                "sha": "abc123",
                "name": "법률.md",
            }
        ],
    }
    tree_payload = {
        "truncated": False,
        "tree": [
            {
                "path": "kr/민법/법률.md",
                "type": "blob",
                "sha": "abc123",
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/search/code" in url:
            return httpx.Response(200, json=search_payload)
        if "/git/trees/" in url:
            return httpx.Response(200, json=tree_payload)
        return httpx.Response(404, json={"message": f"no route for {url}"})

    install_client_factory(
        monkeypatch,
        lambda opts: (
            GitHubClient(
                transport=httpx.MockTransport(handler),
                token="fake-token",
                token_source="flag",
            ),
            None,
        ),
    )

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "search",
            "민법",
            "--in",
            "laws",
            "--strategy",
            "code",
            "--json",
            "--token",
            "fake-token",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["items"] == [
        {"source": "laws", "path": "kr/민법/법률.md", "match_type": "title"}
    ]
    assert any("incomplete_results=true" in warning for warning in payload["warnings"])
