"""Integration tests for the CLI reading local clones via ``LEGALIZE_LOCAL_ROOT``.

The commands run through the real ``make_client`` so the environment variable
decides the backend. ``httpx_mock`` fails any request that was not registered,
which proves a local command never reaches GitHub.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Callable

import pytest
from typer.testing import CliRunner

from legalize_cli import local_git
from legalize_cli.__main__ import app
from legalize_cli.cache import TTLS
from legalize_cli.commands import asof_cmd

from ..conftest import (
    ADMRULE_PATH,
    LAW_PATH,
    ORDINANCE_PATH,
    ORDINANCE_TEXT,
    OTHER_LAW_PATH,
    PRECEDENT_PATH,
    LocalRepos,
)

Cli = Callable[..., dict]


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch, local_repos: LocalRepos, httpx_mock) -> Cli:
    """Run ``legalize <args> --json`` against the local root and return the payload."""
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(local_repos.root))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("LEGALIZE_GITHUB_TOKEN", raising=False)

    def run(*args: str) -> dict:
        result = CliRunner().invoke(app, [*args, "--json", "--no-cache"])
        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    return run


def test_law_article_by_promulgation_date(cli: Cli, local_repos: LocalRepos) -> None:
    payload = cli("laws", "article", "예시법", "1", "--date", "2021-04-01")
    assert payload["kind"] == "laws.article"
    assert payload["path"] == LAW_PATH
    assert payload["resolved_commit_sha"] == local_repos.law_v2
    assert payload["resolved_commit_date"] == "2021-03-01"
    assert "새 규정" in payload["content"]


def test_law_article_by_enforcement_date(cli: Cli, local_repos: LocalRepos) -> None:
    # The 2021 revision was promulgated in March but took effect in July.
    payload = cli("laws", "article", "예시법", "1", "--date", "2021-04-01", "--semantic", "시행일자")
    assert payload["resolved_commit_sha"] == local_repos.law_v1
    assert payload["시행일자"] == "2020-01-01"
    assert "이전 규정" in payload["content"]


@pytest.mark.parametrize(("semantic", "date"), [
    ("공포일자", "2021-04-01"),
    ("시행일자", "2021-07-01"),
    ("시행일자", "2021-04-01"),  # The damaged candidate would not win.
])
def test_law_get_rejects_truncated_revision(truncated_law, httpx_mock, semantic, date) -> None:
    result = CliRunner().invoke(app, [
        "laws", "get", "예시법", "--date", date, "--semantic", semantic, "--json", "--no-cache",
    ])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "legalize-kr/legalize-kr" in result.stderr
    assert str(truncated_law.path) not in result.stderr
    assert httpx_mock.get_requests() == []


def test_law_get_before_the_first_revision_is_not_found(
    monkeypatch: pytest.MonkeyPatch, local_repos: LocalRepos, httpx_mock
) -> None:
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(local_repos.root))
    result = CliRunner().invoke(app, ["laws", "get", "예시법", "--date", "2019-01-01", "--json", "--no-cache"])
    assert result.exit_code == 4, result.output


def test_law_as_of_needs_no_token(cli: Cli, local_repos: LocalRepos) -> None:
    payload = cli("laws", "as-of", "--date", "2021-04-01")
    assert [(item["path"], item["resolved_commit_sha"]) for item in payload["items"]] == [
        (LAW_PATH, local_repos.law_v2),
    ]


@pytest.mark.parametrize("token", [None, "fake-token"])
def test_large_law_as_of_scan_of_a_clone_has_to_be_asked_for(
    cli: Cli, local_repos: LocalRepos, monkeypatch: pytest.MonkeyPatch, token
) -> None:
    # The clone has two laws. No quota is at stake, but every law is one
    # history walk, so a token does not lift the size check either.
    monkeypatch.setattr(asof_cmd, "_DEFAULT_SCAN_LIMIT", 1)
    if token is not None:
        monkeypatch.setenv("GITHUB_TOKEN", token)
    walks: list[list[str]] = []
    run = subprocess.run

    def counting_run(command, **kwargs):
        if "rev-list" in command:
            walks.append(command)
        return run(command, **kwargs)

    monkeypatch.setattr(local_git.subprocess, "run", counting_run)
    refused = CliRunner().invoke(app, ["laws", "as-of", "--date", "2021-04-01", "--json", "--no-cache"])
    assert refused.exit_code == 1, refused.output
    assert "2 laws in the local clone" in refused.output and "--limit" in refused.output
    assert walks == []  # refused before the scan started

    for asked in (["--limit", "2"], ["--yes-exhaust-quota"]):
        payload = cli("laws", "as-of", "--date", "2021-04-01", *asked)
        assert [item["path"] for item in payload["items"]] == [LAW_PATH]


def test_law_diff_between_two_dates(cli: Cli, local_repos: LocalRepos) -> None:
    payload = cli(
        "laws", "diff", "예시법", "예시법",
        "--date-a", "2020-06-01", "--date-b", "2021-04-01", "--mode", "article",
    )
    assert payload["a"]["resolved_commit_sha"] == local_repos.law_v1
    assert payload["b"]["resolved_commit_sha"] == local_repos.law_v2
    assert [(change["article_no"]["조"], change["status"]) for change in payload["changes"]] == [
        ("1", "modified")
    ]


def test_law_list_comes_from_the_local_tree(cli: Cli) -> None:
    payload = cli("laws", "list")
    assert {item["path"] for item in payload["items"]} == {LAW_PATH, OTHER_LAW_PATH}


def test_precedent_by_case_number(cli: Cli) -> None:
    payload = cli("precedents", "get", "2024도10710")
    assert payload["path"] == PRECEDENT_PATH
    assert "가상자산사업자 신고 의무" in payload["body"]


def test_administrative_rule_by_name(cli: Cli) -> None:
    payload = cli("admrules", "get", "예시규정")
    assert payload["path"] == ADMRULE_PATH
    assert "예시규정 본문" in payload["body"]


def test_body_search_needs_no_token(cli: Cli) -> None:
    payload = cli("search", "손해배상", "--in", "laws")
    assert payload["strategy_used"] == "code"
    assert payload["token_used"] is False
    assert payload["items"] == [{"source": "laws", "path": LAW_PATH, "match_type": "body"}]
    assert payload["warnings"] == []


@pytest.mark.parametrize(
    ("scope", "keyword", "path"),
    [("precedents", "2024도10710", PRECEDENT_PATH), ("admrules", "예시규정", ADMRULE_PATH)],
)
def test_path_search_reads_the_local_tree(cli: Cli, scope: str, keyword: str, path: str) -> None:
    payload = cli("search", keyword, "--in", scope, "--strategy", "tree")
    assert payload["strategy_used"] == "tree"
    assert [item["path"] for item in payload["items"]] == [path]
    assert payload["warnings"] == []


def _ordinances_on_github(httpx_mock) -> None:
    """No ordinance clone exists, so that dataset alone is read from GitHub."""
    httpx_mock.add_response(
        url=re.compile(r"https://api\.github\.com/repos/legalize-kr/ordinance-kr/git/trees/HEAD\?.*"),
        json={"truncated": False, "tree": [
            {"path": "서울특별시/본청/조례/가상자산조례/본문.md", "type": "blob", "sha": "b" * 40},
        ]},
    )


def test_auto_search_stays_on_paths_unless_every_dataset_can_be_body_searched(
    cli: Cli, httpx_mock
) -> None:
    # Without a token the ordinances can only be searched by path, so `auto`
    # does not report a body search that covered three datasets out of four.
    _ordinances_on_github(httpx_mock)
    payload = cli("search", "가상자산", "--in", "all")
    assert payload["strategy_used"] == "tree"
    assert [(item["source"], item["match_type"]) for item in payload["items"]] == [
        ("ordinances", "title"),
    ]
    # Every dataset left on paths says why, the cloned ones included.
    assert payload["warnings"] == [
        *(
            f"{source} has a local clone, but auto used tree because another dataset in "
            "scope cannot be body-searched; pass --strategy code to search its body"
            for source in ("laws", "precedents", "admrules")
        ),
        "no GITHUB_TOKEN — code-search unavailable for ordinances; using tree strategy",
    ]


def test_explicit_body_search_warns_about_precedents_left_on_paths(
    cli: Cli, make_repo, monkeypatch: pytest.MonkeyPatch, httpx_mock
) -> None:
    # Only the laws are cloned and there is no token, so the precedents can be
    # searched by path alone, and the payload has to say so.
    laws = make_repo("legalize-kr")
    laws.commit({LAW_PATH: "가상자산사업자"}, date="2024-01-01T12:00:00+09:00")
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(laws.path.parent))
    httpx_mock.add_response(
        url=re.compile(r"https://api\.github\.com/repos/legalize-kr/precedent-kr/git/trees/HEAD\?.*"),
        json={"truncated": False, "tree": []},
    )
    payload = cli("search", "가상자산사업자", "--in", "precedents", "--strategy", "code")
    assert payload["strategy_used"] == "code"
    assert payload["warnings"] == [
        "no GITHUB_TOKEN — code-search unavailable for precedents; using tree strategy"
    ]


def test_explicit_body_search_mixes_local_clones_with_a_remote_dataset(cli: Cli, httpx_mock) -> None:
    _ordinances_on_github(httpx_mock)
    payload = cli("search", "가상자산", "--in", "all", "--strategy", "code")
    assert payload["strategy_used"] == "code"
    assert {(item["source"], item["match_type"]) for item in payload["items"]} == {
        ("laws", "body"), ("precedents", "body"), ("ordinances", "title"),
    }
    assert payload["warnings"] == [
        "no GITHUB_TOKEN — code-search unavailable for ordinances; using tree strategy"
    ]


def test_missing_laws_clone_is_named_even_without_path_hits(
    cli: Cli, make_repo, monkeypatch, httpx_mock, tmp_path: Path
) -> None:
    for name in ("precedent-kr", "admrule-kr", "ordinance-kr"):
        make_repo(name).commit({"doc.md": "가상자산사업자"}, date="2024-01-01T12:00:00+09:00")
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(tmp_path / "root"))
    httpx_mock.add_response(json={"tree": []})

    result = cli("search", "가상자산사업자", "--in", "all", "--strategy", "code")
    assert result["strategy_used"] == "code"
    assert [item["source"] for item in result["items"]] == ["precedents", "admrules", "ordinances"]
    assert result["warnings"] == [
        "no GITHUB_TOKEN — code-search unavailable for laws; using tree strategy"
    ]


@pytest.mark.parametrize("token", [None, "fake-token"])
def test_all_clones_use_code_even_when_heavy_scan_is_requested(
    cli: Cli, make_repo, monkeypatch, tmp_path: Path, token
) -> None:
    for name in ("legalize-kr", "precedent-kr", "admrule-kr", "ordinance-kr"):
        make_repo(name).commit({"doc.md": "가상자산"}, date="2024-01-01T12:00:00+09:00")
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(tmp_path / "root"))
    if token:
        monkeypatch.setenv("GITHUB_TOKEN", token)
    result = cli("search", "가상자산", "--in", "all", "--heavy-content-scan")
    assert result["strategy_used"] == "code" and result["token_used"] is False
    assert [item["source"] for item in result["items"]] == ["laws", "precedents", "admrules", "ordinances"]
    assert result["warnings"] == []


@pytest.mark.parametrize("strategy", ["auto", "tree", "metadata"])
@pytest.mark.parametrize("keyword", ["가상자산", "없는검색어"])
def test_heavy_scan_reports_body_reads_even_without_hits(cli: Cli, httpx_mock, strategy, keyword) -> None:
    httpx_mock.add_response(json={"tree": [{"path": "doc.md", "type": "blob", "sha": "a" * 40}]})
    httpx_mock.add_response(text="가상자산 조례")
    result = cli(
        "search", keyword, "--in", "all", "--strategy", strategy,
        "--heavy-content-scan", "--yes-exhaust-quota",
    )
    assert result["strategy_used"] == "tree"
    assert [(item["source"], item["match_type"]) for item in result["items"]] == (
        [("laws", "body"), ("ordinances", "body")] if keyword == "가상자산" else []
    )
    warnings = result["warnings"]
    assert len(warnings) == 4
    assert not any("--strategy code" in warning for warning in warnings)
    for dataset in ("laws", "admrules", "ordinances"):
        assert any(dataset in w and "scanned" in w for w in warnings)
    assert any("precedents" in w and "paths only" in w for w in warnings)


def test_heavy_scan_skips_files_already_matched_by_path(cli: Cli, httpx_mock) -> None:
    _ordinances_on_github(httpx_mock)
    result = cli("search", "가상자산", "--in", "ordinances", "--strategy", "code", "--heavy-content-scan")
    assert [item["match_type"] for item in result["items"]] == ["title"]
    assert len(httpx_mock.get_requests()) == 1
    assert any("ordinances" in w and "paths only" in w for w in result["warnings"])


@pytest.mark.parametrize("scope", ["laws", "precedents", "admrules", "ordinances"])
def test_incomplete_code_search_reports_actual_fallback(scope, httpx_mock) -> None:
    httpx_mock.add_response(json={"incomplete_results": True})
    httpx_mock.add_response(json={"tree": [{"path": "doc.md", "type": "blob", "sha": "a" * 40}]})
    if scope != "precedents":
        httpx_mock.add_response(text="no match")
    result = _invoke(
        "search", "가상자산", "--in", scope, "--strategy", "code",
        "--token", "fake-token", "--heavy-content-scan", "--yes-exhaust-quota",
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["strategy_used"] == "code" and payload["items"] == []
    (warning,) = payload["warnings"]
    assert scope in warning and "incomplete_results=true" in warning and "tree" in warning
    assert ("paths only" if scope == "precedents" else "scanned") in warning


def test_ordinances_are_read_from_their_own_clone(
    cli: Cli, make_repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo("ordinance-kr")
    repo.commit({ORDINANCE_PATH: ORDINANCE_TEXT}, date="2024-01-01T12:00:00+09:00")
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(repo.path.parent))

    listed = cli("ordinances", "list", "--jurisdiction", "서울특별시", "--type", "조례")
    assert [item["path"] for item in listed["items"]] == [ORDINANCE_PATH]
    fetched = cli(
        "ordinances", "get", "서울특별시 예시 조례", "--type", "조례", "--jurisdiction", "서울특별시"
    )
    assert (fetched["path"], fetched["body"]) == (ORDINANCE_PATH, "\n가상자산 조례 본문\n")
    found = cli("search", "가상자산", "--in", "ordinances")
    assert (found["strategy_used"], found["token_used"]) == ("code", False)
    assert [(item["path"], item["match_type"]) for item in found["items"]] == [(ORDINANCE_PATH, "body")]


def test_local_reads_leave_the_disk_cache_empty(
    monkeypatch: pytest.MonkeyPatch, local_repos: LocalRepos, tmp_path: Path, httpx_mock
) -> None:
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(local_repos.root))
    cache_dir = tmp_path / "cache"
    result = CliRunner().invoke(
        app, ["laws", "article", "예시법", "1", "--json", "--cache-dir", str(cache_dir)]
    )
    assert result.exit_code == 0, result.output
    assert not [path for path in cache_dir.rglob("*") if path.is_file()]


def test_missing_root_is_a_clean_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, httpx_mock) -> None:
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(tmp_path / "missing"))
    result = CliRunner().invoke(app, ["laws", "list", "--json", "--no-cache"])
    assert result.exit_code == 1
    assert "LEGALIZE_LOCAL_ROOT" in result.output
    assert "Traceback" not in result.output


def test_without_the_variable_requests_go_to_github(monkeypatch: pytest.MonkeyPatch, httpx_mock) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("LEGALIZE_GITHUB_TOKEN", raising=False)
    httpx_mock.add_response(
        url=re.compile(r"https://api\.github\.com/repos/legalize-kr/legalize-kr/git/trees/.*"),
        json={"truncated": False, "tree": [
            {"path": "kr/원격법/법률.md", "type": "blob", "sha": "b" * 40},
        ]},
    )
    result = CliRunner().invoke(app, ["laws", "list", "--json", "--no-cache"])
    assert result.exit_code == 0, result.output
    assert [item["path"] for item in json.loads(result.output)["items"]] == ["kr/원격법/법률.md"]


def _invoke(*args: str):
    return CliRunner().invoke(app, [*args, "--json", "--no-cache"])


def test_offline_reads_a_clone_without_sending_anything(cli: Cli) -> None:
    # httpx_mock has no response registered, so any request would fail the test.
    payload = cli("laws", "list", "--offline")
    assert {item["path"] for item in payload["items"]} == {LAW_PATH, OTHER_LAW_PATH}


def test_offline_law_history_uses_only_the_clone(cli: Cli, local_repos: LocalRepos, httpx_mock) -> None:
    payload = cli("laws", "get", "예시법", "--date", "2020-05-01", "--offline")
    assert payload["resolved_commit_sha"] == local_repos.law_v1
    assert httpx_mock.get_requests() == []


def test_offline_refuses_a_dataset_without_a_clone(cli: Cli) -> None:
    # The fixture root has no ordinance-kr clone, so GitHub would have to answer.
    result = _invoke("ordinances", "list", "--offline")
    assert result.exit_code == 9, result.output
    assert "--offline" in result.output


def test_offline_body_search_does_not_send_the_keyword(
    cli: Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With a token the ordinances would go to GitHub code search, keyword included.
    monkeypatch.setenv("GITHUB_TOKEN", "fake-token")
    result = _invoke("search", "가상자산", "--in", "all", "--strategy", "code", "--offline")
    assert result.exit_code == 9, result.output


@pytest.mark.parametrize(("dataset", "path"), [
    ("laws", LAW_PATH), ("precedents", PRECEDENT_PATH),
    ("admrules", ADMRULE_PATH), ("ordinances", ORDINANCE_PATH),
])
def test_offline_without_a_local_root_reads_only_the_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, httpx_mock, dataset, path
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("LEGALIZE_GITHUB_TOKEN", raising=False)
    cache_dir = tmp_path / "cache"
    command = [dataset, "list", "--page-size", "2", "--json", "--cache-dir", str(cache_dir)]

    # Nothing cached yet: GitHub would have to answer.
    refused = CliRunner().invoke(app, [*command, "--offline"])
    assert refused.exit_code == 9, refused.output

    httpx_mock.add_response(
        url=re.compile(r"https://api\.github\.com/repos/legalize-kr/[^/]+/git/trees/.*"),
        headers={"ETag": '"tree-v1"'},
        json={"truncated": False, "tree": [
            {"path": path, "type": "blob", "sha": "b" * 40},
        ]},
    )
    online = CliRunner().invoke(app, command)
    assert online.exit_code == 0, online.output

    # The cached tree answers without the If-None-Match request an online run sends.
    cached = CliRunner().invoke(app, [*command, "--offline"])
    assert cached.exit_code == 0, cached.output
    assert cached.output == online.output
    assert json.loads(cached.stdout)["total"] == 1

    bypass = CliRunner().invoke(app, [*command, "--offline", "--no-cache"])
    assert bypass.exit_code == 9, bypass.output
    (body,) = (cache_dir / "etag").glob("*.body")
    expired = body.stat().st_mtime - TTLS["etag"] - 1
    os.utime(body, (expired, expired))
    stale = CliRunner().invoke(app, [*command, "--offline"])
    assert stale.exit_code == 9, stale.output
    assert len(httpx_mock.get_requests()) == 1  # Only the online run.


@pytest.mark.parametrize("strategy", ["tree", "code"])
@pytest.mark.parametrize("etag", [True, False])
def test_offline_search_requires_etag_and_never_sends_a_token(
    strategy, etag, tmp_path: Path, httpx_mock
) -> None:
    response = (
        {"tree": [{"path": LAW_PATH, "type": "blob", "sha": "a" * 40}]}
        if strategy == "tree" else {"total_count": 0, "items": []}
    )
    httpx_mock.add_response(json=response, headers={"ETag": '"v1"'} if etag else {})
    args = [
        "search", "예시법", "--in", "laws", "--strategy", strategy,
        "--token", "fake-token", "--cache-dir", str(tmp_path), "--json",
    ]
    runner = CliRunner()
    online = runner.invoke(app, args)
    assert online.exit_code == 0, online.output
    offline = runner.invoke(app, [*args, "--offline"])
    assert offline.exit_code == (0 if etag else 9), offline.output
    if etag:
        assert json.loads(offline.stdout) == {**json.loads(online.stdout), "token_used": False}
    assert len(httpx_mock.get_requests()) == 1


def test_online_law_get_does_not_populate_a_replayable_cache(
    tmp_path: Path, httpx_mock, commits_fixture, mingbeop_2024_bytes
) -> None:
    path = "kr/민법/법률.md"
    httpx_mock.add_response(json=[{"type": "file", "path": path}], headers={"ETag": '"dir"'})
    httpx_mock.add_response(json=commits_fixture, headers={"ETag": '"history"'})
    httpx_mock.add_response(content=mingbeop_2024_bytes, headers={"ETag": '"body"'})
    options = ["--json", "--cache-dir", str(tmp_path)]
    runner = CliRunner()
    online = runner.invoke(app, ["laws", "get", "민법", *options])
    assert online.exit_code == 0, online.output
    for name, endpoint in [("민법", "/contents/"), (path, "/commits")]:
        offline = runner.invoke(app, ["laws", "get", name, *options, "--offline"])
        assert offline.exit_code == 9, offline.output
        assert endpoint in offline.output
    assert len(httpx_mock.get_requests()) == 3


def test_token_used_reports_a_token_github_saw(
    cli: Cli, monkeypatch: pytest.MonkeyPatch, httpx_mock
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "fake-token")
    # Laws are cloned: the configured token is never sent.
    local_only = cli("search", "손해배상", "--in", "laws")
    assert (local_only["strategy_used"], local_only["token_used"]) == ("code", False)

    # Ordinances are not cloned, so GitHub code search answers with the token.
    httpx_mock.add_response(
        url=re.compile(r"https://api\.github\.com/search/code\?.*"),
        match_headers={"Authorization": "Bearer fake-token"},
        json={"total_count": 0, "incomplete_results": False, "items": []},
    )
    remote = cli("search", "가상자산", "--in", "ordinances")
    assert (remote["strategy_used"], remote["token_used"]) == ("code", True)
