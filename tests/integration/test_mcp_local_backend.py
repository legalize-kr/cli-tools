"""MCP tools served from local clones keep the published 2.0 contract.

The server is built the way ``legalize-mcp`` builds it — default context
factory, backend chosen by ``LEGALIZE_LOCAL_ROOT`` — and ``httpx_mock`` fails
any GitHub request a test did not register.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import anyio
import httpx
import jsonschema
import pytest
from mcp import Client
from mcp.types import CallToolResult, TextContent

from legalize_cli import local_git
from legalize_cli.contracts.requests import LawListRequest
from legalize_cli.mcp.errors import error_result
from legalize_cli.mcp.server import build_server
from legalize_cli.services import context as context_module
from legalize_cli.services.laws import list_laws
from legalize_cli.services.limits import RequestBudget
from legalize_cli.util.errors import LocalRepositoryError, RequestBudgetExceededError

from ..conftest import LAW_PATH, ORDINANCE_PATH, ORDINANCE_TEXT, PRECEDENT_PATH, LocalRepos, law_text

SCHEMAS = Path(__file__).resolve().parents[2] / "schemas" / "mcp-v2"
GITHUB = r"https://api\.github\.com"

LOCAL_CALLS = [
    ("laws_list", {}),
    ("laws_get", {"law_name": "예시법", "date": "2021-04-01"}),
    ("laws_article", {"law_name": "예시법", "article_no": "1", "date": "2021-04-01"}),
    ("laws_diff", {"law_name": "예시법", "date_a": "2020-06-01", "date_b": "2021-04-01"}),
    ("precedents_list", {}),
    ("precedents_get", {"identifier": "2024도10710"}),
    ("admrules_list", {}),
    ("admrules_get", {"identifier": "예시규정"}),
    ("search", {"keyword": "가상자산"}),
    ("search", {"keyword": "예시법", "scope": "laws", "strategy": "tree"}),
]


@pytest.fixture
def local_root(monkeypatch: pytest.MonkeyPatch, local_repos: LocalRepos, tmp_path: Path, httpx_mock) -> Path:
    """Point the default context factory at the fixture clones, with no token."""
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(local_repos.root))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("LEGALIZE_GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(context_module, "DEFAULT_CACHE_DIR", tmp_path / "cache")
    return local_repos.root


def _call(name: str, arguments: dict) -> CallToolResult:
    async def run() -> CallToolResult:
        async with Client(build_server()) as client:
            return await client.call_tool(name, arguments)

    return anyio.run(run)


def _text(result: CallToolResult) -> str:
    block = result.content[0]
    assert isinstance(block, TextContent)
    return block.text


def _error(result: CallToolResult) -> dict:
    assert result.is_error
    return json.loads(_text(result))["error"]


def _ordinances_on_github(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://api.github.com/repos/legalize-kr/ordinance-kr/git/ref/heads/main",
        json={"object": {"type": "commit", "sha": "c" * 40}},
    )
    httpx_mock.add_response(
        url=re.compile(GITHUB + r"/repos/legalize-kr/ordinance-kr/git/trees/.*"),
        json={"truncated": False, "tree": [
            {"path": "서울특별시/본청/조례/가상자산조례/본문.md", "type": "blob", "sha": "b" * 40},
        ]},
    )


@pytest.mark.parametrize(("name", "arguments"), LOCAL_CALLS)
def test_local_results_match_the_published_schema(local_root, httpx_mock, name, arguments) -> None:
    if arguments.get("scope", "all") == "all" and name == "search":
        _ordinances_on_github(httpx_mock)  # the one dataset without a clone
    result = _call(name, arguments)
    assert result.is_error is False, result.content
    data = result.structured_content
    assert json.loads(_text(result)) == data
    schema = json.loads((SCHEMAS / f"{name}.json").read_text(encoding="utf-8"))
    jsonschema.validate(data, schema)
    assert "LOCAL_SNAPSHOT" in [warning["code"] for warning in data["warnings"]]
    assert str(local_root) not in _text(result)


def test_law_version_selection_uses_local_history(local_root, local_repos) -> None:
    arguments = {"law_name": "예시법", "article_no": "1", "date": "2021-04-01"}
    promulgated = _call("laws_article", arguments).structured_content
    assert promulgated["source"]["ref"] == local_repos.law_v2
    assert promulgated["source"]["path"] == LAW_PATH
    assert "NOT_YET_EFFECTIVE" in [warning["code"] for warning in promulgated["warnings"]]

    effective = _call("laws_article", {**arguments, "semantic": "시행일자"}).structured_content
    assert effective["source"]["ref"] == local_repos.law_v1
    assert "이전 규정" in effective["content"]


def test_list_snapshot_is_the_local_head(local_root, local_repos) -> None:
    listed = _call("laws_list", {}).structured_content
    assert listed["snapshot"]["ref"] == local_repos.laws.git("rev-parse", "HEAD")
    assert listed["total"] == 2


def test_body_search_runs_locally_and_pins_the_commit(local_root, local_repos) -> None:
    data = _call("search", {"keyword": "가상자산사업자", "scope": "precedents"}).structured_content
    assert data["outcomes"] == [{
        "dataset": "precedents", "actual_strategy": "code", "searched_fields": ["body"],
        "status": "ok", "total_matches": 1, "has_more": False, "error_code": None,
    }]
    source = data["items"][0]["source"]
    assert (source["path"], source["ref_type"]) == (PRECEDENT_PATH, "commit")
    assert source["ref"] == local_repos.precedents.git("rev-parse", "HEAD")
    # The hit is tied to a commit, so the GitHub-index caveat does not apply.
    assert [warning["code"] for warning in data["warnings"]] == ["LOCAL_SNAPSHOT"]


def test_search_keeps_remote_datasets_on_github(local_root, httpx_mock) -> None:
    _ordinances_on_github(httpx_mock)
    data = _call("search", {"keyword": "가상자산"}).structured_content
    strategies = {outcome["dataset"]: outcome["actual_strategy"] for outcome in data["outcomes"]}
    assert strategies == {"laws": "code", "precedents": "code", "admrules": "code", "ordinances": "tree"}
    assert data["complete"] is True
    warned = {(warning["dataset"], warning["code"]) for warning in data["warnings"]}
    assert warned == {
        ("laws", "LOCAL_SNAPSHOT"), ("precedents", "LOCAL_SNAPSHOT"), ("admrules", "LOCAL_SNAPSHOT"),
        ("ordinances", "PATH_SEARCH_ONLY"),
    }


def test_explicit_code_search_reports_the_dataset_that_needs_a_token(local_root) -> None:
    data = _call("search", {"keyword": "가상자산", "strategy": "code"}).structured_content
    errors = {outcome["dataset"]: outcome["error_code"] for outcome in data["outcomes"]}
    assert errors == {"laws": None, "precedents": None, "admrules": None, "ordinances": "AUTH_REQUIRED"}
    assert "PARTIAL_SEARCH" in [warning["code"] for warning in data["warnings"]]


def test_remote_dataset_result_has_no_local_warning(local_root, httpx_mock) -> None:
    _ordinances_on_github(httpx_mock)
    listed = _call("ordinances_list", {}).structured_content
    assert listed["snapshot"]["ref"] == "c" * 40
    assert listed["warnings"] == []


def test_paths_cannot_leave_the_repository(local_root) -> None:
    assert _error(_call("precedents_get", {"identifier": "../outside.md"}))["code"] == "INVALID_INPUT"
    missing = _call("precedents_get", {"identifier": "형사/outside.md"})
    assert _error(missing)["code"] == "NOT_FOUND"
    assert "outside every repository" not in _text(missing)


@pytest.mark.parametrize("semantic", ["공포일자", "시행일자"])
def test_intact_first_article_in_truncated_law_is_not_returned(
    truncated_law, httpx_mock, tmp_path, monkeypatch, semantic
) -> None:
    monkeypatch.setattr(context_module, "DEFAULT_CACHE_DIR", tmp_path / "cache")
    result = _call("laws_article", {
        "law_name": "예시법", "article_no": "1", "date": "2021-04-01", "semantic": semantic,
    })
    assert _error(result)["code"] == "LOCAL_REPOSITORY_ERROR"
    assert "새 규정" not in _text(result)
    assert str(truncated_law.path) not in _text(result)
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize(("operation", "code"), [
    ("rev-list", "LOCAL_REPOSITORY_ERROR"),
    ("cat-file", "REQUEST_BUDGET_EXCEEDED"),
    ("--batch-check", "REQUEST_BUDGET_EXCEEDED"),
    ("--batch", "REQUEST_BUDGET_EXCEEDED"),
])
def test_timed_out_law_read_recovers_on_next_call(
    local_root, make_repo, monkeypatch, operation, code
) -> None:
    repo = make_repo("legalize-kr")
    if operation in ("--batch-check", "--batch"):
        repo.commit(
            {LAW_PATH: law_text("2019-01-01", "2019-01-01", "이전")},
            date="2019-01-01T12:00:00+09:00",
        )
    head = repo.commit(
        {LAW_PATH: law_text("2020-01-01", "2020-01-01", "정상")},
        date="2020-01-01T12:00:00+09:00",
    )
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(repo.path.parent))
    now = [0.0]
    monkeypatch.setattr(context_module, "RequestBudget", lambda: RequestBudget(clock=lambda: now[0]))
    run = subprocess.run

    def stall_once(command, **kwargs):
        query = kwargs.get("input") or b""
        revision = query.count(b"\n") == 2 if operation == "--batch" else LAW_PATH.encode() in query
        if operation in command and now[0] == 0 and revision:
            now[0] += kwargs["timeout"] + 1
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return run(command, **kwargs)

    monkeypatch.setattr(local_git.subprocess, "run", stall_once)

    async def check() -> None:
        args = {"law_name": "예시법", "article_no": "1", "semantic": "시행일자"}
        async with Client(build_server()) as client:
            assert _error(await client.call_tool("laws_article", args))["code"] == code
            recovered = await client.call_tool("laws_article", args)
            assert recovered.structured_content["source"]["ref"] == head

    anyio.run(check)


def test_shallow_clone_error_explains_the_fix_without_the_path(
    local_root, local_repos, tmp_path, monkeypatch
) -> None:
    shallow_root = tmp_path / "shallow"
    source = local_repos.laws.path.as_uri()
    local_repos.laws.git("clone", "-q", "--depth", "1", source, str(shallow_root / "legalize-kr"))
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(shallow_root))

    result = _call("laws_article", {"law_name": "예시법", "article_no": "1"})
    error = _error(result)
    assert error["code"] == "LOCAL_REPOSITORY_ERROR"
    assert "git fetch --unshallow" in error["message"]
    assert str(tmp_path) not in _text(result)
    jsonschema.validate(
        json.loads(_text(result)),
        json.loads((SCHEMAS / "error.json").read_text(encoding="utf-8")),
    )
    # Listing needs no history, so the same clone still answers it.
    assert _call("laws_list", {}).is_error is False


@pytest.mark.parametrize("strategy", ["auto", "code"])
@pytest.mark.parametrize(("message", "code"), [
    ("ERROR_TYPE_QUERY_PARSING_FATAL unable to parse query!", "SEARCH_QUERY_INVALID"),
    ("Validation Failed", "SEARCH_REQUEST_REJECTED"),
])
def test_remote_rejection_returns_non_retryable_tool_error(
    local_root, monkeypatch, httpx_mock, strategy, message, code
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    httpx_mock.add_response(status_code=422, json={"message": message + " private-data"})
    result = _call("search", {"keyword": "제1조 (목적)", "scope": "ordinances", "strategy": strategy})
    error = _error(result)
    assert (error["code"], error["retryable"]) == (code, False)
    assert "HTTP 422" in error["message"]
    assert all(s not in _text(result) for s in ("test-token", "private-data", "제1조", "https://"))
    jsonschema.validate(json.loads(_text(result)), json.loads((SCHEMAS / "error.json").read_text()))
    [request] = httpx_mock.get_requests()
    assert request.url.params["q"] == '"제1조 (목적)" repo:legalize-kr/ordinance-kr extension:md'


@pytest.mark.parametrize("strategy", ["auto", "code"])
@pytest.mark.parametrize("limit", [1, 100])
def test_remote_rejection_keeps_local_and_remote_hits_before_and_after(
    local_root, make_repo, monkeypatch, httpx_mock, strategy, limit
) -> None:
    repo = make_repo("precedent-kr")
    repo.commit({PRECEDENT_PATH: "가상자산"}, date="2024-01-01T12:00:00+09:00")
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(repo.path.parent))
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    hit = {"total_count": 1, "items": [{"name": "a.md", "path": "a.md", "sha": "a" * 40}]}
    httpx_mock.add_response(json=hit)
    httpx_mock.add_response(status_code=422, json={"message": "ERROR_TYPE_QUERY_PARSING_FATAL"})
    httpx_mock.add_response(json=hit)
    result = _call("search", {"keyword": "가상자산", "strategy": strategy, "limit": limit})
    assert not result.is_error
    data = result.structured_content
    jsonschema.validate(data, json.loads((SCHEMAS / "search.json").read_text()))
    assert not data["complete"] and data["truncated"] == (limit == 1)
    assert [item["dataset"] for item in data["items"]] == ["laws", "precedents", "ordinances"][:limit]
    assert [o["status"] for o in data["outcomes"]] == ["ok", "ok", "error", "ok"]
    assert data["outcomes"][2] == {
        "dataset": "admrules", "status": "error", "error_code": "SEARCH_QUERY_INVALID",
        "actual_strategy": "none", "searched_fields": [], "total_matches": None, "has_more": False,
    }
    warnings = {w["code"] for w in data["warnings"]}
    assert "PARTIAL_SEARCH" in warnings and "SEARCH_FALLBACK" not in warnings
    assert [r.url.params["q"] for r in httpx_mock.get_requests()] == [
        f'"가상자산" repo:legalize-kr/{name} extension:md'
        for name in ("legalize-kr", "admrule-kr", "ordinance-kr")
    ]


@pytest.mark.parametrize("broken_clone", [False, True])
def test_all_failed_search_prioritizes_local_error_then_first_rejection(
    local_root, tmp_path, monkeypatch, httpx_mock, broken_clone
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    httpx_mock.add_response(status_code=401)
    httpx_mock.add_response(status_code=422, json={"message": "ERROR_TYPE_QUERY_PARSING_FATAL"})
    httpx_mock.add_response(status_code=422, text="unknown")
    if broken_clone:
        monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(tmp_path))
        (tmp_path / "ordinance-kr").mkdir()
    else:
        monkeypatch.delenv("LEGALIZE_LOCAL_ROOT")
        httpx_mock.add_response(status_code=429)
    error = _error(_call("search", {"keyword": "주택", "strategy": "code"}))
    assert error["code"] == ("LOCAL_REPOSITORY_ERROR" if broken_clone else "SEARCH_QUERY_INVALID")
    assert not error["retryable"]


@pytest.mark.parametrize("strategy", ["auto", "code"])
def test_local_search_past_the_deadline_keeps_the_other_datasets(
    local_root, monkeypatch, httpx_mock, strategy
) -> None:
    # A git grep that runs out of the tool call's time raises the budget error.
    # Under `auto` it used to abort the call and drop the datasets already found.
    grep = local_git.LocalGitClient._grep

    def slow_admrules(self, repo, *args, **kwargs):
        if repo.name == "admrule-kr":
            raise RequestBudgetExceededError("MCP 도구 호출 시간 한도를 넘었습니다.")
        return grep(self, repo, *args, **kwargs)

    monkeypatch.setattr(local_git.LocalGitClient, "_grep", slow_admrules)
    if strategy == "auto":
        _ordinances_on_github(httpx_mock)  # searched by path; body search needs a token there

    data = _call("search", {"keyword": "가상자산", "strategy": strategy}).structured_content
    errors = {outcome["dataset"]: outcome["error_code"] for outcome in data["outcomes"]}
    assert errors == {
        "laws": None, "precedents": None, "admrules": "REQUEST_BUDGET_EXCEEDED",
        "ordinances": None if strategy == "auto" else "AUTH_REQUIRED",
    }
    assert data["complete"] is False
    assert {item["dataset"] for item in data["items"]} >= {"laws", "precedents"}
    assert "PARTIAL_SEARCH" in [warning["code"] for warning in data["warnings"]]


@pytest.mark.parametrize("strategy", ["auto", "code", "tree"])
def test_broken_clone_is_reported_for_its_dataset_only(
    local_root, local_repos, tmp_path, monkeypatch, httpx_mock, strategy
) -> None:
    root = tmp_path / "root"
    local_repos.laws.git("clone", "-q", str(local_repos.laws.path), str(root / "legalize-kr"))
    local_repos.admrules.git("clone", "-q", str(local_repos.admrules.path), str(root / "admrule-kr"))
    (root / "precedent-kr").mkdir()  # a directory, but not a repository
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(root))
    if strategy != "code":
        _ordinances_on_github(httpx_mock)  # searched by path; body search needs a token there

    data = _call("search", {"keyword": "가상자산", "strategy": strategy}).structured_content
    errors = {outcome["dataset"]: outcome["error_code"] for outcome in data["outcomes"]}
    assert errors == {
        "laws": None, "precedents": "LOCAL_REPOSITORY_ERROR", "admrules": None,
        "ordinances": "AUTH_REQUIRED" if strategy == "code" else None,
    }
    assert "PARTIAL_SEARCH" in [warning["code"] for warning in data["warnings"]]
    assert "SEARCH_FALLBACK" not in [warning["code"] for warning in data["warnings"]]

    # With nothing else to return, the call itself fails and names the cause.
    failed = _call("search", {"keyword": "가상자산", "scope": "precedents", "strategy": strategy})
    assert _error(failed)["code"] == "LOCAL_REPOSITORY_ERROR"
    assert str(tmp_path) not in _text(failed)


def test_broken_clone_is_named_when_every_dataset_fails(local_root, tmp_path, monkeypatch) -> None:
    root = tmp_path / "root"
    (root / "legalize-kr").mkdir(parents=True)  # a directory, but not a repository
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(root))
    # The other three have neither a clone nor a token. Two kinds of failure
    # must not add up to a GitHub outage that the caller is told to retry.
    error = _error(_call("search", {"keyword": "가상자산", "strategy": "code"}))
    assert (error["code"], error["retryable"]) == ("LOCAL_REPOSITORY_ERROR", False)


def test_ordinances_are_served_from_their_own_clone(local_root, make_repo, monkeypatch) -> None:
    repo = make_repo("ordinance-kr")
    head = repo.commit({ORDINANCE_PATH: ORDINANCE_TEXT}, date="2024-01-01T12:00:00+09:00")
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(repo.path.parent))
    for name, arguments in (
        ("ordinances_list", {}),
        ("ordinances_get", {"identifier": ORDINANCE_PATH}),
        ("search", {"keyword": "가상자산", "scope": "ordinances"}),
    ):
        result = _call(name, arguments)
        assert result.is_error is False, result.content
        data = result.structured_content
        jsonschema.validate(data, json.loads((SCHEMAS / f"{name}.json").read_text(encoding="utf-8")))
        assert [(warning["code"], warning["dataset"]) for warning in data["warnings"]] == [
            ("LOCAL_SNAPSHOT", "ordinances"),
        ]
        assert head in _text(result)


def test_local_error_code_does_not_take_over_other_failures() -> None:
    assert error_result(LocalRepositoryError("clone")).error.code == "LOCAL_REPOSITORY_ERROR"
    assert error_result(httpx.ReadTimeout("slow")).error.code == "UPSTREAM_TIMEOUT"
    assert error_result(RequestBudgetExceededError("deadline")).error.code == "REQUEST_BUDGET_EXCEEDED"


def test_missing_root_is_reported_without_the_path(local_root, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(tmp_path / "missing"))
    result = _call("laws_list", {})
    assert _error(result)["code"] == "LOCAL_REPOSITORY_ERROR"
    assert str(tmp_path) not in _text(result)


@pytest.mark.parametrize("root", ["relative/data", "~legalize-no-such-user/data"])
def test_root_that_is_not_an_absolute_path_is_reported(local_root, monkeypatch, root) -> None:
    # The host starts the server from a directory the user does not choose.
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", root)
    error = _error(_call("laws_list", {}))
    assert (error["code"], error["retryable"]) == ("LOCAL_REPOSITORY_ERROR", False)
    assert "절대 경로" in error["message"]


def test_default_context_does_not_count_local_requests(local_root) -> None:
    with context_module.default_context_factory() as context:
        list_laws(context, LawListRequest())
        assert context.budget is not None
        assert context.budget.used_requests == 0  # the ref and the tree came from the clone
