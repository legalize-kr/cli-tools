"""Tests for the local git clone backend (``LocalGitClient``).

Every repository is built under pytest's temp directory. The ``github/*``
wrappers are called as production code calls them, so each test also checks
that a local answer has the shape the wrapper expects from GitHub.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator
from urllib.parse import quote, unquote

import httpx
import pytest

from legalize_cli import local_git
from legalize_cli.cache import DiskCache
from legalize_cli.commands import asof_cmd
from legalize_cli.config import LAWS_REPO, ORDINANCES_REPO, OWNER, PRECEDENTS_REPO
from legalize_cli.github.blobs import get_blob_raw
from legalize_cli.github.commits import list_commits
from legalize_cli.github.contents import get_file_raw
from legalize_cli.github.refs import resolve_default_branch_head
from legalize_cli.github import search_code as search_code_module
from legalize_cli.github.search_code import search_code, search_code_detailed
from legalize_cli.github.trees import get_tree
from legalize_cli.http import GitHubClient
from legalize_cli.laws.revisions import get_revisions
from legalize_cli.local_git import LocalGitClient, build_client, is_local_repo
from legalize_cli.rate_limit import RateLimit
from legalize_cli.search.tree_filter import tree_filter_items
from legalize_cli.services.limits import RequestBudget
from legalize_cli.util.errors import (
    AuthError,
    LegalizeError,
    LocalRepositoryError,
    NotFoundError,
    RequestBudgetExceededError,
)

from ..conftest import (
    LAW_PATH,
    OTHER_LAW_PATH,
    OTHER_PRECEDENT_PATH,
    PRECEDENT_PATH,
    GitRepo,
    LocalRepos,
    law_text,
)

KST = timezone(timedelta(hours=9))
LAWS = f"{OWNER}/{LAWS_REPO}"
LAW_V1 = law_text("2020-01-01", "2020-01-01", "이전 규정")
LAW_V2 = law_text("2021-03-01", "2021-07-01", "새 규정")


def _no_github(request: httpx.Request) -> httpx.Response:
    pytest.fail(f"unexpected GitHub request: {request.url}")


def _local(root: Path, **kwargs) -> LocalGitClient:
    """A token-less client that fails the test if it talks to GitHub."""
    kwargs.setdefault("transport", httpx.MockTransport(_no_github))
    return LocalGitClient(root, token="", token_source="none", **kwargs)


@pytest.fixture
def client(local_repos: LocalRepos) -> Iterator[LocalGitClient]:
    local = _local(local_repos.root)
    with local:
        yield local


def _git_version() -> tuple[int, ...]:
    out = subprocess.run(["git", "version"], capture_output=True, text=True, check=True).stdout
    return tuple(int(number) for number in re.findall(r"\d+", out)[:2])


#: Older git ignores GIT_NO_LAZY_FETCH and downloads what a partial clone lacks.
needs_no_lazy_fetch = pytest.mark.skipif(
    _git_version() < (2, 45), reason="git older than 2.45 cannot disable lazy fetch"
)


def _partial_origin(make_repo) -> tuple[GitRepo, str]:
    """A repository that serves blobless clones, and its first of two commits."""
    origin = make_repo("origin")
    origin.git("config", "uploadpack.allowFilter", "true")
    old = origin.commit({"kr/a.md": "이전 본문\n"}, date="2020-01-01T12:00:00+09:00")
    origin.commit({"kr/a.md": "현재 본문\n"}, date="2021-01-01T12:00:00+09:00")
    return origin, old


# ---- endpoints ------------------------------------------------------------


def test_default_branch_ref_is_the_clone_head(client, local_repos) -> None:
    head = local_repos.laws.git("rev-parse", "HEAD")
    assert resolve_default_branch_head(client, OWNER, LAWS_REPO) == head


def test_tree_lists_blobs_and_directories(client, local_repos) -> None:
    entries = {entry.path: entry for entry in get_tree(client, OWNER, LAWS_REPO)}
    assert entries["kr"].type == entries["kr/예시법"].type == "tree"
    law = entries[LAW_PATH]
    assert (law.type, law.sha) == ("blob", local_repos.laws.blob(LAW_PATH))
    assert law.size == len(LAW_V2.encode("utf-8"))

    top_level = get_tree(client, OWNER, LAWS_REPO, recursive=False)
    assert [entry.path for entry in top_level] == ["README.md", "kr", "notes.txt"]


def test_tree_at_named_default_branch_and_at_a_past_commit(client, local_repos) -> None:
    at_head = {entry.path: entry.sha for entry in get_tree(client, OWNER, LAWS_REPO, "main")}
    at_v1 = {entry.path: entry.sha for entry in get_tree(client, OWNER, LAWS_REPO, local_repos.law_v1)}
    assert at_head.keys() == at_v1.keys()
    assert at_head[LAW_PATH] != at_v1[LAW_PATH]


def test_file_contents_at_head_and_at_a_past_commit(client, local_repos) -> None:
    assert get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH).decode("utf-8") == LAW_V2
    assert get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH, ref="main").decode("utf-8") == LAW_V2
    old = get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH, ref=local_repos.law_v1)
    assert old.decode("utf-8") == LAW_V1


def test_directory_listing_accepts_a_percent_encoded_path(client, local_repos) -> None:
    listing = client.get_json(f"/repos/{LAWS}/contents/{quote('kr/예시법')}")
    assert listing == [{
        "name": "법률.md", "path": LAW_PATH, "sha": local_repos.laws.blob(LAW_PATH),
        "size": len(LAW_V2.encode("utf-8")), "type": "file",
    }]
    assert [entry["type"] for entry in client.get_json(f"/repos/{LAWS}/contents/kr")] == ["dir", "dir"]


def test_file_as_json_and_directory_as_raw(client) -> None:
    as_json = client.get_json(f"/repos/{LAWS}/contents/{LAW_PATH}")
    assert (as_json["type"], as_json["encoding"], as_json["path"]) == ("file", "base64", LAW_PATH)
    assert base64.b64decode(as_json["content"]).decode("utf-8") == LAW_V2

    as_raw = client.get_raw(f"/repos/{LAWS}/contents/kr/예시법")
    assert [entry["path"] for entry in json.loads(as_raw)] == [LAW_PATH]


def test_blob_by_sha(client, local_repos) -> None:
    sha = local_repos.laws.blob(LAW_PATH)
    assert get_blob_raw(client, OWNER, LAWS_REPO, sha).decode("utf-8") == LAW_V2
    for not_a_blob in (local_repos.law_v1, "0" * 40, "HEAD", "--batch-all-objects"):
        with pytest.raises(NotFoundError):
            get_blob_raw(client, OWNER, LAWS_REPO, not_a_blob)


def test_commits_for_a_path_are_newest_first_with_kst_dates(client, local_repos) -> None:
    commits = list_commits(client, OWNER, LAWS_REPO, LAW_PATH)
    assert [commit.sha for commit in commits] == [local_repos.law_v2, local_repos.law_v1]
    assert commits[0].author_date == datetime(2021, 3, 1, 12, tzinfo=KST)
    assert commits[0].author_date.utcoffset() == timedelta(hours=9)
    assert commits[1].committer_date == datetime(2020, 1, 1, 12, tzinfo=KST)
    assert commits[1].message == "법률: 예시법 (제정)\n\n법령 전문: https://example.test/law"


def test_commit_pagination_and_until(client, local_repos) -> None:
    v1, v2 = local_repos.law_v1, local_repos.law_v2
    paged = list_commits(client, OWNER, LAWS_REPO, LAW_PATH, per_page=1)
    assert [commit.sha for commit in paged] == [v2, v1]
    second_page = client.get_json(
        f"/repos/{LAWS}/commits", params={"path": LAW_PATH, "per_page": 1, "page": 2}
    )
    assert [item["sha"] for item in second_page] == [v1]

    older = list_commits(client, OWNER, LAWS_REPO, LAW_PATH, until="2020-12-31T23:59:59+09:00")
    assert [commit.sha for commit in older] == [v1]
    # A bound without an offset is UTC on every machine; the first revision is 03:00:00Z.
    for bound, expected in (("2020-01-01T03:00:00", [v1]), ("2020-01-01T02:59:59", [])):
        found = client.get_json(f"/repos/{LAWS}/commits", params={"path": LAW_PATH, "until": bound})
        assert [item["sha"] for item in found] == expected
    assert list_commits(client, OWNER, LAWS_REPO, "kr/없는법/법률.md") == []


# ---- body search ----------------------------------------------------------


def test_search_reads_markdown_bodies_without_a_token(client, local_repos) -> None:
    result = search_code_detailed(client, '"손해배상"', repo=LAWS)
    # notes.txt also contains the phrase; only Markdown is searched.
    assert [match.path for match in result.items] == [LAW_PATH]
    assert (result.total_count, result.has_more) == (1, False)
    match = result.items[0]
    assert match.sha == local_repos.laws.blob(LAW_PATH)
    assert match.repository == {"full_name": LAWS}
    assert match.html_url is not None
    assert f"/blob/{local_repos.laws.git('rev-parse', 'HEAD')}/" in match.html_url


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("가상자산 감독한다", [OTHER_LAW_PATH]),  # every term, anywhere in the file
        ("가상자산 손해", []),  # no single file has both
        ('"가상자산 사업자"', [OTHER_LAW_PATH]),  # a quoted phrase is contiguous
        ('"가상자산 감독한다"', []),
        ("github", ["README.md"]),  # ASCII case is ignored
        ("제1조", [OTHER_LAW_PATH, LAW_PATH]),  # sorted by path
        ("이전", []),  # only HEAD is searched, not history
        ('"repo:other/x \\"손해\\""', []),  # qualifiers and escapes stay literal
    ],
)
def test_search_term_semantics(client, query, expected) -> None:
    assert [match.path for match in search_code(client, query, repo=LAWS)] == expected


def test_search_finds_both_middle_dot_spellings(client) -> None:
    # 다른법 spells it with U+318D, the precedent with U+00B7.
    for spelling in ("시ㆍ도지사", "시·도지사"):
        laws = search_code(client, spelling, repo=LAWS)
        precedents = search_code(client, spelling, repo=f"{OWNER}/{PRECEDENTS_REPO}")
        assert [match.path for match in laws] == [OTHER_LAW_PATH]
        assert [match.path for match in precedents] == [OTHER_PRECEDENT_PATH]


def test_search_limit_reports_more_results(client) -> None:
    result = search_code_detailed(client, "제1조", repo=LAWS, limit=1)
    assert [match.path for match in result.items] == [OTHER_LAW_PATH]
    assert (result.total_count, result.has_more) == (2, True)


def test_search_total_count_is_not_capped_at_github_result_limit(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    # GitHub caps total_count at 1,000; a clone reports every matching file.
    monkeypatch.setattr(search_code_module, "GITHUB_SEARCH_RESULT_LIMIT", 1)
    result = search_code_detailed(client, "제1조", repo=LAWS, limit=1)
    assert [match.path for match in result.items] == [OTHER_LAW_PATH]
    assert (result.total_count, result.has_more) == (2, True)


@pytest.mark.parametrize(
    ("term", "expected"),
    [
        ("--help", []),
        ("-e", []),
        ("--and", []),
        ("--no-index", []),
        ("$(id)", []),
        ("a\nb", []),  # no line of text holds a line break
        ("(", [OTHER_LAW_PATH, LAW_PATH]),  # a grep operator elsewhere; here the headings' "("
    ],
)
def test_search_terms_are_never_git_options(client, term, expected) -> None:
    assert [match.path for match in search_code(client, f'"{term}"', repo=LAWS)] == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (r"a\E.*b", ["kr/literal.md"]),  # as a pattern, a.*b would match kr/pattern.md too
        (r"A\E.*B", ["kr/literal.md"]),  # ASCII case is still ignored
        (r"^\E$", ["kr/anchors.md"]),
        (r"*\E[x]*", ["kr/star.md"]),
    ],
)
def test_search_text_that_would_end_pcre_quoting_stays_literal(make_repo, text, expected) -> None:
    repo = make_repo(LAWS_REPO)
    repo.commit(
        {
            "kr/literal.md": "x a\\E.*b y\n",
            "kr/pattern.md": "aXbbb\n",
            "kr/anchors.md": "p ^\\E$ q\n",
            "kr/star.md": "*\\E[x]* and more\n",
        },
        date="2020-01-01T12:00:00+09:00",
    )
    with _local(repo.path.parent) as client:
        assert [match.path for match in search_code(client, text, repo=LAWS)] == expected


def test_search_fails_when_a_file_cannot_be_read(make_repo) -> None:
    repo = make_repo(LAWS_REPO)
    repo.commit(
        {"kr/a.md": "유일한 구절\n", "kr/b.md": "다른 본문\n"}, date="2020-01-01T12:00:00+09:00"
    )
    sha = repo.blob("kr/a.md")
    (repo.path / ".git" / "objects" / sha[:2] / sha[2:]).unlink()
    with _local(repo.path.parent) as client:
        # git grep skips the blob and exits as usual: "no hits" would be a wrong answer.
        for text in ("유일한", "다른"):
            with pytest.raises(LocalRepositoryError):
                search_code(client, text, repo=LAWS)


def test_heavy_content_scan_of_a_clone_ignores_the_github_quota(client) -> None:
    # Left by a request for a dataset that has no clone.
    client.last_rate_limit = RateLimit(
        remaining=0, limit=60, reset=datetime.now(timezone.utc), used=60
    )
    items = tree_filter_items(client, None, "손해배상", repo=LAWS_REPO, heavy_content_scan=True)
    assert [(item["path"], item["match_type"]) for item in items] == [
        (LAW_PATH, "body"), ("notes.txt", "body"),
    ]


@pytest.mark.parametrize("token_present", [True, False])
@pytest.mark.parametrize(
    ("candidates", "limit", "yes_exhaust", "refused"),
    [
        (2, None, False, False),  # within the default limit
        (3, None, False, True),  # one history walk per law: this many has to be asked for
        (3, 3, False, False),  # --limit asks for it
        (3, None, True, False),  # and so does --yes-exhaust-quota
    ],
)
def test_as_of_scan_of_a_clone_is_bounded_by_size_not_by_quota(
    client, token_present, candidates, limit, yes_exhaust, refused
) -> None:
    # Left by a request for a dataset that has no clone.
    client.last_rate_limit = RateLimit(
        remaining=0, limit=60, reset=datetime.now(timezone.utc), used=60
    )

    def preflight() -> None:
        asof_cmd._preflight_budget(
            client, candidates=candidates, yes_exhaust=yes_exhaust,
            token_present=token_present, default_limit=2, limit=limit,
        )

    if not refused:
        preflight()
        return
    with pytest.raises(LegalizeError, match="3 laws in the local clone") as caught:
        preflight()
    assert "--limit" in str(caught.value) and "--yes-exhaust-quota" in str(caught.value)
    assert "GITHUB_TOKEN" not in str(caught.value)  # a token would not make the scan shorter


def test_search_pages_come_from_one_grep(client, monkeypatch) -> None:
    greps: list[list[str]] = []
    run = subprocess.run

    def counting_run(command, **kwargs):
        if "grep" in command:
            greps.append(command)
        return run(command, **kwargs)

    monkeypatch.setattr(local_git.subprocess, "run", counting_run)
    query = {"q": f"제1조 repo:{LAWS} extension:md", "per_page": 1}
    pages = [client.get_json("/search/code", params={**query, "page": page}) for page in (1, 2, 3)]
    assert [page["total_count"] for page in pages] == [2, 2, 2]
    assert [[item["path"] for item in page["items"]] for page in pages] == [[OTHER_LAW_PATH], [LAW_PATH], []]
    assert len(greps) == 1


def test_file_names_that_are_not_utf8_cannot_be_requested() -> None:
    # A name git grep printed in other bytes decodes to surrogates; no request can spell it.
    assert not local_git._is_tree_path(b"kr/\xff.md".decode("utf-8", errors="surrogateescape"))
    assert local_git._is_tree_path(LAW_PATH)


@pytest.mark.skipif(sys.platform == "win32", reason="file names cannot hold a line break")
def test_search_skips_paths_it_could_not_serve_back(make_repo) -> None:
    repo = make_repo(LAWS_REPO)
    repo.commit({"plain.md": "검색어\n", "line\nbreak.md": "검색어\n"}, date="2020-01-01T12:00:00+09:00")
    with _local(repo.path.parent) as client:
        matches = search_code(client, "검색어", repo=LAWS)
    assert [(match.path, match.sha) for match in matches] == [("plain.md", repo.blob("plain.md"))]


@pytest.mark.parametrize(
    ("text", "terms"),
    [
        ("가상자산 사업자", ["가상자산", "사업자"]),
        ('"가상자산 사업자" 신고', ["가상자산 사업자", "신고"]),
        ('"a \\"b\\" c\\\\d"', ['a "b" c\\d']),
        ('back\\slash "" ', ["back\\slash"]),
    ],
)
def test_search_text_is_split_like_a_github_query(text, terms) -> None:
    assert local_git._search_terms(text) == terms


# ---- routing --------------------------------------------------------------


def test_repository_without_a_local_clone_goes_to_github(local_repos) -> None:
    requested: list[str] = []

    def github(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        return httpx.Response(200, json={"object": {"type": "commit", "sha": "c" * 40}})

    with _local(local_repos.root, transport=httpx.MockTransport(github)) as client:
        assert resolve_default_branch_head(client, OWNER, ORDINANCES_REPO) == "c" * 40
        assert resolve_default_branch_head(client, OWNER, LAWS_REPO) != "c" * 40
        assert is_local_repo(client, OWNER, LAWS_REPO)
        assert not is_local_repo(client, OWNER, ORDINANCES_REPO)
        assert not is_local_repo(client, "someone-else", LAWS_REPO)
    assert requested == [f"/repos/{OWNER}/{ORDINANCES_REPO}/git/ref/heads/main"]


def test_requests_no_local_clone_answers_are_forwarded(local_repos) -> None:
    requested: list[str] = []

    def github(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path == "/search/code":
            return httpx.Response(200, json={"total_count": 0, "incomplete_results": False, "items": []})
        if request.url.path == "/rate_limit":
            return httpx.Response(200, json={"resources": {}})
        return httpx.Response(200, content="조례 본문\n".encode("utf-8"))

    ordinances = f"{OWNER}/{ORDINANCES_REPO}"
    with LocalGitClient(
        local_repos.root, token="t", token_source="GITHUB_TOKEN",
        transport=httpx.MockTransport(github),
    ) as client:
        assert client.get_json("/rate_limit") == {"resources": {}}
        assert get_file_raw(client, OWNER, ORDINANCES_REPO, "서울특별시/본문.md") == "조례 본문\n".encode("utf-8")
        assert search_code(client, "조례", repo=ordinances) == []
        # Not the query github.search_code builds, so it is not interpreted here.
        assert client.get_json("/search/code", params={"q": "조례"})["items"] == []
    assert requested == [
        "/rate_limit", f"/repos/{ordinances}/contents/서울특별시/본문.md", "/search/code", "/search/code",
    ]


def test_only_github_revision_lists_are_recorded_in_the_cache(local_repos, tmp_path) -> None:
    def github(request: httpx.Request) -> httpx.Response:
        stamp = {"date": "2020-01-01T03:00:00Z"}
        return httpx.Response(200, json=[
            {"sha": "a" * 40, "commit": {"author": stamp, "committer": stamp, "message": "법률: 예시법"}},
        ])

    remote_cache = DiskCache(tmp_path / "remote")
    with GitHubClient(token="", token_source="none", transport=httpx.MockTransport(github)) as remote:
        assert len(get_revisions(remote, remote_cache, LAW_PATH)) == 1
    assert remote_cache.get_list_fingerprint(LAWS, LAW_PATH) is not None

    # A clone may sit at another commit; its list must not look like a force-push later.
    local_cache = DiskCache(tmp_path / "local")
    with _local(local_repos.root) as client:
        assert len(get_revisions(client, local_cache, LAW_PATH)) == 2
    assert local_cache.get_list_fingerprint(LAWS, LAW_PATH) is None


def test_remote_body_search_still_needs_a_token(local_repos) -> None:
    with _local(local_repos.root) as client, pytest.raises(AuthError):
        search_code(client, "조례", repo=f"{OWNER}/{ORDINANCES_REPO}")


def test_unsupported_local_request_fails_instead_of_calling_github(client) -> None:
    for path, params in (
        (f"/repos/{LAWS}/pulls", None),
        (f"/repos/{LAWS}/commits", None),  # history of the whole repository
        (f"/repos/{LAWS}/commits", {"path": LAW_PATH, "author": "someone"}),
        (f"/repos/{LAWS}/contents/{LAW_PATH}", {"ref": "main", "extra": "1"}),
    ):
        with pytest.raises(LocalRepositoryError, match="지원하지 않는"):
            client.get_json(path, params=params)


def test_build_client_is_local_only_when_the_root_is_set(monkeypatch, local_repos) -> None:
    with build_client(token="", token_source="none") as plain:
        assert type(plain) is GitHubClient
        assert not is_local_repo(plain, OWNER, LAWS_REPO)

    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(local_repos.root))
    with build_client(token="", token_source="none") as local:
        assert is_local_repo(local, OWNER, LAWS_REPO)
        assert not is_local_repo(local, OWNER, ORDINANCES_REPO)

    class DuckTypedClient:
        token_source = "none"

    assert not is_local_repo(DuckTypedClient(), OWNER, LAWS_REPO)


# ---- which commit is read -------------------------------------------------


def test_client_keeps_the_head_it_first_read(make_repo) -> None:
    repo = make_repo(LAWS_REPO)
    first = repo.commit({"a.md": "one\n"}, date="2020-01-01T12:00:00+09:00")
    with _local(repo.path.parent) as client:
        assert resolve_default_branch_head(client, OWNER, LAWS_REPO) == first
        second = repo.commit({"a.md": "two\n"}, date="2021-01-01T12:00:00+09:00")
        assert resolve_default_branch_head(client, OWNER, LAWS_REPO) == first
        assert get_file_raw(client, OWNER, LAWS_REPO, "a.md") == b"one\n"
    with _local(repo.path.parent) as later:
        assert resolve_default_branch_head(later, OWNER, LAWS_REPO) == second


def test_detached_head_is_served_as_the_default_branch(make_repo) -> None:
    repo = make_repo(LAWS_REPO)
    pinned = repo.commit({"a.md": "one\n"}, date="2020-01-01T12:00:00+09:00")
    repo.commit({"a.md": "two\n"}, date="2021-01-01T12:00:00+09:00")
    repo.git("checkout", "-q", "--detach", pinned)
    with _local(repo.path.parent) as client:
        assert resolve_default_branch_head(client, OWNER, LAWS_REPO) == pinned
        assert get_file_raw(client, OWNER, LAWS_REPO, "a.md", ref="main") == b"one\n"
        assert [commit.sha for commit in list_commits(client, OWNER, LAWS_REPO, "a.md")] == [pinned]


_URL_LIKE_PATHS = {
    "기관/고시/예시%20규정/본문.md": "퍼센트 이름\n",
    "기관/고시/예시 규정/본문.md": "공백 이름\n",
    "기관/고시/나눔&#12539;감사/본문.md": "샵 이름\n",
}


def test_paths_that_look_url_encoded_name_their_own_file(make_repo) -> None:
    repo = make_repo(LAWS_REPO)
    repo.commit(_URL_LIKE_PATHS, date="2020-01-01T12:00:00+09:00")
    with _local(repo.path.parent) as client:
        for path, text in _URL_LIKE_PATHS.items():
            assert get_file_raw(client, OWNER, LAWS_REPO, path).decode("utf-8") == text


def test_github_receives_the_same_file_names() -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.raw_path.decode("ascii"))
        return httpx.Response(200, content=b"body")

    with GitHubClient(transport=httpx.MockTransport(handler), token="", token_source="none") as client:
        for path in _URL_LIKE_PATHS:
            get_file_raw(client, OWNER, LAWS_REPO, path)
    # GitHub decodes the path once, so each request names the file as written.
    assert [unquote(raw.split("/contents/", 1)[1]) for raw in requested] == list(_URL_LIKE_PATHS)


def test_working_tree_changes_are_invisible(make_repo) -> None:
    repo = make_repo(LAWS_REPO)
    repo.commit({"a.md": "committed\n"}, date="2020-01-01T12:00:00+09:00")
    (repo.path / "a.md").write_text("edited 초안\n", encoding="utf-8")
    (repo.path / "untracked.md").write_text("초안\n", encoding="utf-8")
    with _local(repo.path.parent) as client:
        assert get_file_raw(client, OWNER, LAWS_REPO, "a.md") == b"committed\n"
        with pytest.raises(NotFoundError):
            get_file_raw(client, OWNER, LAWS_REPO, "untracked.md")
        assert search_code(client, "초안", repo=LAWS) == []


@pytest.mark.parametrize("directory", [LAWS_REPO, f"{LAWS_REPO}.git"])
def test_bare_clone_is_served(local_repos, tmp_path, directory) -> None:
    root = tmp_path / "root"
    local_repos.laws.git("clone", "-q", "--bare", str(local_repos.laws.path), str(root / directory))
    with _local(root) as client:
        assert get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH).decode("utf-8") == LAW_V2
        assert len(list_commits(client, OWNER, LAWS_REPO, LAW_PATH)) == 2
        assert [match.path for match in search_code(client, "손해배상", repo=LAWS)] == [LAW_PATH]


def test_repository_name_is_preferred_to_the_bare_clone_name(make_repo) -> None:
    plain = make_repo(LAWS_REPO)
    plain.commit({"a.md": "plain\n"}, date="2020-01-01T12:00:00+09:00")
    make_repo(f"{LAWS_REPO}.git").commit({"a.md": "dot-git\n"}, date="2020-01-01T12:00:00+09:00")
    with _local(plain.path.parent) as client:
        assert get_file_raw(client, OWNER, LAWS_REPO, "a.md") == b"plain\n"


@pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs a privilege")
def test_symlinked_clone_is_served(local_repos, tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / LAWS_REPO).symlink_to(local_repos.laws.path, target_is_directory=True)
    with _local(root) as client:
        assert get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH).decode("utf-8") == LAW_V2


@pytest.mark.parametrize(
    "kind",
    [
        "file",
        pytest.param(
            "dangling symlink",
            marks=pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs a privilege"),
        ),
    ],
)
def test_clone_path_that_is_not_a_directory_is_not_sent_to_github(local_repos, tmp_path, kind) -> None:
    root = tmp_path / "root"
    root.mkdir()
    if kind == "file":
        (root / LAWS_REPO).write_text("not a clone\n", encoding="utf-8")
    else:
        (root / LAWS_REPO).symlink_to(tmp_path / "unmounted" / LAWS_REPO, target_is_directory=True)
    local_repos.precedents.git(
        "clone", "-q", str(local_repos.precedents.path), str(root / PRECEDENTS_REPO)
    )
    with _local(root) as client:  # any request to GitHub fails the test
        with pytest.raises(LocalRepositoryError):
            get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH)
        # The other clone under the same root is unaffected.
        assert get_file_raw(client, OWNER, PRECEDENTS_REPO, PRECEDENT_PATH)

    # The name was meant to be the clone: a bare one next to it is not read instead.
    bare = str(root / f"{LAWS_REPO}.git")
    local_repos.laws.git("clone", "-q", "--bare", str(local_repos.laws.path), bare)
    with _local(root) as client:
        with pytest.raises(LocalRepositoryError):
            get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH)


def test_shallow_clone_serves_files_but_refuses_history(local_repos, tmp_path) -> None:
    root = tmp_path / "root"
    source = local_repos.laws.path.as_uri()  # --depth is ignored for plain local paths
    local_repos.laws.git("clone", "-q", "--depth", "1", source, str(root / LAWS_REPO))
    with _local(root) as client:
        assert get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH).decode("utf-8") == LAW_V2
        with pytest.raises(LocalRepositoryError, match="git fetch --unshallow"):
            list_commits(client, OWNER, LAWS_REPO, LAW_PATH)


@needs_no_lazy_fetch
def test_partial_clone_fails_on_an_object_it_lacks_and_never_fetches(make_repo, tmp_path) -> None:
    origin, old = _partial_origin(make_repo)
    clone = tmp_path / "partial" / LAWS_REPO
    # The checkout fetched the blobs of HEAD; older blobs stay on the remote.
    origin.git("clone", "-q", "--filter=blob:none", origin.path.as_uri(), str(clone))
    packs = sorted(path.name for path in (clone / ".git/objects/pack").iterdir())
    with _local(clone.parent) as client:
        assert get_file_raw(client, OWNER, LAWS_REPO, "kr/a.md").decode("utf-8") == "현재 본문\n"
        assert len(list_commits(client, OWNER, LAWS_REPO, "kr/a.md")) == 2
        assert [match.path for match in search_code(client, "현재", repo=LAWS)] == ["kr/a.md"]
        # The file exists at that commit: "not found" would be a wrong answer.
        with pytest.raises(LocalRepositoryError, match="partial clone"):
            get_file_raw(client, OWNER, LAWS_REPO, "kr/a.md", ref=old)
        with pytest.raises(NotFoundError):
            get_file_raw(client, OWNER, LAWS_REPO, "kr/b.md", ref=old)
    assert sorted(path.name for path in (clone / ".git/objects/pack").iterdir()) == packs


@needs_no_lazy_fetch
def test_partial_clone_never_fetches_without_the_lazy_fetch_switch(
    make_repo, tmp_path, monkeypatch
) -> None:
    """What a git older than 2.45 does: it ignores ``GIT_NO_LAZY_FETCH``."""
    origin, old = _partial_origin(make_repo)
    clone = tmp_path / "partial" / LAWS_REPO
    origin.git("clone", "-q", "--filter=blob:none", origin.path.as_uri(), str(clone))
    packs = sorted(path.name for path in (clone / ".git/objects/pack").iterdir())
    run = subprocess.run

    def run_as_older_git(command, **kwargs):
        env = dict(kwargs["env"])
        del env["GIT_NO_LAZY_FETCH"]
        return run(command, **{**kwargs, "env": env})

    monkeypatch.setattr(local_git.subprocess, "run", run_as_older_git)
    with _local(clone.parent) as client:
        assert get_file_raw(client, OWNER, LAWS_REPO, "kr/a.md").decode("utf-8") == "현재 본문\n"
        with pytest.raises(LocalRepositoryError, match="partial clone"):
            get_file_raw(client, OWNER, LAWS_REPO, "kr/a.md", ref=old)
    assert sorted(path.name for path in (clone / ".git/objects/pack").iterdir()) == packs


@needs_no_lazy_fetch
def test_partial_clone_without_blobs_is_refused(make_repo, tmp_path) -> None:
    origin, _ = _partial_origin(make_repo)
    clone = tmp_path / "partial" / LAWS_REPO
    origin.git("clone", "-q", "--bare", "--filter=blob:none", origin.path.as_uri(), str(clone))
    with _local(clone.parent) as client:
        head = resolve_default_branch_head(client, OWNER, LAWS_REPO)
        for read in (
            lambda: get_file_raw(client, OWNER, LAWS_REPO, "kr/a.md"),
            lambda: get_tree(client, OWNER, LAWS_REPO, head),
            lambda: search_code(client, "현재", repo=LAWS),
        ):
            with pytest.raises(LocalRepositoryError, match="partial clone"):
                read()


@needs_no_lazy_fetch
def test_partial_clone_without_trees_is_refused(make_repo, tmp_path) -> None:
    origin, _ = _partial_origin(make_repo)
    clone = tmp_path / "partial" / LAWS_REPO
    origin.git("clone", "-q", "--bare", "--filter=tree:0", origin.path.as_uri(), str(clone))
    with _local(clone.parent) as client:
        head = resolve_default_branch_head(client, OWNER, LAWS_REPO)
        for read in (
            lambda: get_file_raw(client, OWNER, LAWS_REPO, "kr/a.md"),
            lambda: get_tree(client, OWNER, LAWS_REPO, head),
            lambda: list_commits(client, OWNER, LAWS_REPO, "kr/a.md"),
            lambda: search_code(client, "현재", repo=LAWS),
        ):
            with pytest.raises(LocalRepositoryError, match="partial clone"):
                read()


def test_history_is_walked_once_per_head(make_repo, monkeypatch) -> None:
    repo = make_repo(LAWS_REPO)
    first = repo.commit({"a.md": "one\n"}, date="2020-01-01T12:00:00+09:00")
    walks: list[list[str]] = []
    run = subprocess.run

    def counting_run(command, **kwargs):
        if "rev-list" in command:
            walks.append(command)
        return run(command, **kwargs)

    monkeypatch.setattr(local_git.subprocess, "run", counting_run)
    for _ in range(2):  # a new client per MCP tool call
        with _local(repo.path.parent) as client:
            assert [commit.sha for commit in list_commits(client, OWNER, LAWS_REPO, "a.md")] == [first]
    assert len(walks) == 1

    second = repo.commit({"a.md": "two\n"}, date="2021-01-01T12:00:00+09:00")
    with _local(repo.path.parent) as client:
        commits = list_commits(client, OWNER, LAWS_REPO, "a.md")
    assert [commit.sha for commit in commits] == [second, first]
    assert len(walks) == 2


def test_history_cache_is_bounded(make_repo, monkeypatch) -> None:
    monkeypatch.setattr(local_git, "_HISTORY_CACHE_SIZE", 1)
    repo = make_repo(LAWS_REPO)
    repo.commit({"a.md": "one\n", "b.md": "two\n"}, date="2020-01-01T12:00:00+09:00")
    with _local(repo.path.parent) as client:
        for path in ("a.md", "b.md"):
            assert len(list_commits(client, OWNER, LAWS_REPO, path)) == 1
    assert [path for _, _, path in local_git._HISTORY_CACHE] == ["b.md"]


# ---- hostile input --------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "../outside.md",
        "kr/../../outside.md",
        "/etc/passwd",
        "kr//예시법/법률.md",
        "./README.md",
        "..",
        "README.md\n",
        "README.md\x00",
    ],
)
def test_paths_that_leave_the_tree_are_not_found(client, local_repos, path) -> None:
    assert (local_repos.root / "outside.md").is_file()
    with pytest.raises(NotFoundError):
        get_file_raw(client, OWNER, LAWS_REPO, path)
    with pytest.raises(NotFoundError):
        list_commits(client, OWNER, LAWS_REPO, path)


@pytest.mark.parametrize(
    "path", ["kr/예시법/없음.md", "kr/없는법/법률.md", "없음/없음/없음.md", "README.md/법률.md"]
)
def test_absent_paths_are_not_found(client, local_repos, path) -> None:
    with pytest.raises(NotFoundError):
        get_file_raw(client, OWNER, LAWS_REPO, path)
    with pytest.raises(NotFoundError):
        get_file_raw(client, OWNER, LAWS_REPO, path, ref=local_repos.law_v1)


def test_percent_encoded_traversal_is_decoded_before_the_check(client) -> None:
    encoded = "kr/%2e%2e/%2e%2e/outside.md"
    with pytest.raises(NotFoundError):  # a URL path is decoded, then refused
        get_file_raw(client, OWNER, LAWS_REPO, encoded)
    # A query value is not URL-decoded: it names a directory literally called "%2e%2e".
    assert list_commits(client, OWNER, LAWS_REPO, encoded) == []


@pytest.mark.parametrize(
    "ref",
    ["--help", "-n1", "main~1", "HEAD^", "refs/heads/main", "v1.0", "abc1234", "A" * 40, "main:kr", "0" * 40],
)
def test_only_the_default_branch_and_full_shas_are_revisions(client, ref) -> None:
    with pytest.raises(NotFoundError):
        get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH, ref=ref)
    with pytest.raises(NotFoundError):
        get_tree(client, OWNER, LAWS_REPO, ref)


@pytest.mark.parametrize("ref", ["heads/other", "heads/main/x", "tags/v1"])
def test_only_the_default_branch_ref_is_answered(client, ref) -> None:
    with pytest.raises(NotFoundError):
        client.get_json(f"/repos/{LAWS}/git/ref/{ref}")


def test_submodule_entry_is_listed_but_is_not_a_document(make_repo) -> None:
    repo = make_repo(LAWS_REPO)
    first = repo.commit({"kr/a.md": "본문\n"}, date="2020-01-01T12:00:00+09:00")
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{first},kr/module")
    repo.git("commit", "-q", "-m", "gitlink", date="2021-01-01T12:00:00+09:00")
    with _local(repo.path.parent) as client:
        listing = client.get_json(f"/repos/{LAWS}/contents/kr")
        assert {entry["name"]: entry["type"] for entry in listing} == {"a.md": "file", "module": "submodule"}
        with pytest.raises(NotFoundError):
            get_file_raw(client, OWNER, LAWS_REPO, "kr/module")


@pytest.mark.parametrize("path", ["kr/*/법률.md", "*.md", ":(glob)kr/**", ":!README.md", "--all"])
def test_commit_paths_are_literal(client, path) -> None:
    assert list_commits(client, OWNER, LAWS_REPO, path) == []


@pytest.mark.parametrize(
    "name",
    [
        "GIT_DIR", "GIT_OBJECT_DIRECTORY", "GIT_WORK_TREE", "GIT_INDEX_FILE",  # set inside a git hook
        "GIT_LITERAL_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_GLOB_PATHSPECS",  # change what "*.md" means
    ],
)
def test_callers_git_environment_does_not_change_reads(local_repos, tmp_path, monkeypatch, name) -> None:
    monkeypatch.setenv(name, "1" if name.endswith("_PATHSPECS") else str(tmp_path / "elsewhere"))
    monkeypatch.setattr(local_git, "_HISTORY_CACHE", type(local_git._HISTORY_CACHE)())
    with _local(local_repos.root) as client:
        assert get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH).decode("utf-8") == LAW_V2
        assert [match.path for match in search_code(client, "손해배상", repo=LAWS)] == [LAW_PATH]
        assert len(list_commits(client, OWNER, LAWS_REPO, LAW_PATH)) == 2


def test_git_keeps_the_callers_configuration_location(local_repos, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_TRACE", "1")
    environments: list[dict[str, str]] = []
    run = subprocess.run

    def recording_run(command, **kwargs):
        environments.append(kwargs["env"])
        return run(command, **kwargs)

    monkeypatch.setattr(local_git.subprocess, "run", recording_run)
    with _local(local_repos.root) as client:
        get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH)
    assert environments
    for env in environments:
        assert env["GIT_CONFIG_GLOBAL"] == str(tmp_path / "gitconfig")
        assert "GIT_TRACE" not in env


# ---- failures -------------------------------------------------------------


def test_misconfigured_root_fails_without_echoing_the_path(tmp_path) -> None:
    for root, problem in (
        (tmp_path / "missing", "디렉터리를 찾을 수 없습니다"),  # no such directory
        (tmp_path, "어느 디렉터리도 없습니다"),  # a directory with no repository inside
    ):
        with _local(root) as client, pytest.raises(LocalRepositoryError, match=problem) as caught:
            resolve_default_branch_head(client, OWNER, LAWS_REPO)
        assert "LEGALIZE_LOCAL_ROOT" in str(caught.value)
        assert str(tmp_path) not in str(caught.value)


def test_relative_root_is_refused(local_repos, monkeypatch) -> None:
    # A relative value names another directory from every working directory,
    # and no message says which one was read. Here it would have been the clones.
    monkeypatch.chdir(local_repos.root.parent)
    relative = Path(local_repos.root.name)
    assert (relative / LAWS_REPO).is_dir()
    with _local(relative) as client, pytest.raises(LocalRepositoryError, match="절대 경로") as caught:
        get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH)
    assert "LEGALIZE_LOCAL_ROOT" in str(caught.value)


def test_root_may_start_at_the_home_directory(local_repos, monkeypatch) -> None:
    # An MCP host passes `env` values as written: no shell expands the `~`.
    home = str(local_repos.root.parent)
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("USERPROFILE", home)
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", f"~/{local_repos.root.name}")
    with build_client(token="", token_source="none") as client:
        assert get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH).decode("utf-8") == LAW_V2


def test_root_under_an_unknown_home_is_a_clean_error(monkeypatch) -> None:
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", "~legalize-no-such-user/data")
    with build_client(token="", token_source="none") as client:
        with pytest.raises(LocalRepositoryError):
            resolve_default_branch_head(client, OWNER, LAWS_REPO)


def test_directory_that_is_not_a_repository_fails(make_repo, tmp_path) -> None:
    make_repo(PRECEDENTS_REPO)  # initialized, but no commit yet
    (tmp_path / "root" / LAWS_REPO).mkdir()
    with _local(tmp_path / "root") as client:
        for repo in (LAWS_REPO, PRECEDENTS_REPO):
            with pytest.raises(LocalRepositoryError) as caught:
                get_file_raw(client, OWNER, repo, "a.md")
            assert str(tmp_path) not in str(caught.value)


def test_unreadable_clone_says_how_to_see_what_git_reports(make_repo, tmp_path) -> None:
    repo = make_repo(LAWS_REPO)
    repo.commit({"a.md": "one\n"}, date="2020-01-01T12:00:00+09:00")
    with (repo.path / ".git" / "config").open("a", encoding="utf-8") as config:
        config.write("this is not a config line [[[\n")
    with _local(repo.path.parent) as client, pytest.raises(LocalRepositoryError) as caught:
        get_file_raw(client, OWNER, LAWS_REPO, "a.md")
    message = str(caught.value)
    # git's own words name the cause next to a local path, so they are not
    # passed on. The message says how to read them instead of guessing a cause.
    assert "git log -1" in message and "git fsck" in message
    assert "bad config" not in message and str(tmp_path) not in message


def test_missing_git_is_reported(client, monkeypatch) -> None:
    monkeypatch.setenv("PATH", "")
    with pytest.raises(LocalRepositoryError, match="git을 실행하지 못했습니다"):
        resolve_default_branch_head(client, OWNER, LAWS_REPO)


def test_git_timeout_is_reported(local_repos) -> None:
    with _local(local_repos.root, local_timeout=0) as client, pytest.raises(
        LocalRepositoryError, match="제한 시간"
    ):
        resolve_default_branch_head(client, OWNER, LAWS_REPO)


@pytest.mark.parametrize("with_budget", [True, False])
def test_slow_history_walk_names_the_fix(make_repo, monkeypatch, with_budget) -> None:
    repo = make_repo(LAWS_REPO)
    repo.commit({"a.md": "one\n"}, date="2020-01-01T12:00:00+09:00")
    now = [0.0]
    budget = RequestBudget(deadline_seconds=60.0, clock=lambda: now[0]) if with_budget else None
    run = subprocess.run

    def slow_walk(command, **kwargs):
        if "rev-list" not in command:
            return run(command, **kwargs)
        now[0] += kwargs["timeout"] + 1  # the walk outlasts the tool call's deadline
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(local_git.subprocess, "run", slow_walk)
    # Not RequestBudgetExceededError: the message has to say what fixes the clone.
    with _local(repo.path.parent, budget=budget) as client, pytest.raises(
        LocalRepositoryError, match="git commit-graph write --reachable --changed-paths"
    ):
        list_commits(client, OWNER, LAWS_REPO, "a.md")


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (lambda asked: b"", "해석하지 못했습니다"),  # fewer lines than names
        (lambda asked: b"name missing\n" * asked, "git 객체가 없습니다"),  # grep read it, cat-file cannot
    ],
)
def test_search_fails_when_a_hit_cannot_be_identified(client, monkeypatch, answer, message) -> None:
    run = subprocess.run

    def odd_batch_check(command, **kwargs):
        if "--batch-check" not in command:
            return run(command, **kwargs)
        return subprocess.CompletedProcess(command, 0, stdout=answer(kwargs["input"].count(b"\n")), stderr=b"")

    monkeypatch.setattr(local_git.subprocess, "run", odd_batch_check)
    with pytest.raises(LocalRepositoryError, match=message):
        search_code(client, "손해배상", repo=LAWS)


@pytest.mark.parametrize("frame", [
    b"",
    b"wrong object missing\n",
    b"a" * 40 + b" missing\nextra",
    b"b" * 40 + b" blob 3\nabc\n",
    b"a" * 40 + b" blob 0",
    b"a" * 40 + b" blob 3\nab\n",
    b"a" * 40 + b" blob 3\nabc",
    b"a" * 40 + b" blob 3\nabc!",
    b"a" * 40 + b" blob 3\nabc\nextra\n",
])
def test_malformed_single_object_is_not_a_missing_or_valid_blob(client, monkeypatch, frame) -> None:
    def damaged_frame(command, **kwargs):
        assert "--batch" in command
        return subprocess.CompletedProcess(command, 0, stdout=frame, stderr=b"")

    monkeypatch.setattr(local_git.subprocess, "run", damaged_frame)
    with pytest.raises(LocalRepositoryError):
        get_blob_raw(client, OWNER, LAWS_REPO, "a" * 40)


def test_blob_framing_preserves_empty_and_multibyte_bodies(make_repo) -> None:
    repo = make_repo(LAWS_REPO)
    files = {"empty.md": "", "text.md": "한글\n\n", "no-lf.md": "한글"}
    repo.commit(files, date="2020-01-01T12:00:00+09:00")
    with _local(repo.path.parent) as client:
        for path, text in files.items():
            assert get_blob_raw(client, OWNER, LAWS_REPO, repo.blob(path)) == text.encode()


# ---- request budget -------------------------------------------------------


def test_local_requests_do_not_spend_the_request_count(local_repos) -> None:
    budget = RequestBudget(max_requests=1)
    with _local(local_repos.root, budget=budget) as client:
        for _ in range(3):
            get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH)
            resolve_default_branch_head(client, OWNER, LAWS_REPO)
    assert budget.used_requests == 0


def test_local_request_after_the_deadline_never_reaches_git(local_repos, monkeypatch) -> None:
    now = [0.0]
    budget = RequestBudget(deadline_seconds=60.0, clock=lambda: now[0])
    with _local(local_repos.root, budget=budget) as client:
        resolve_default_branch_head(client, OWNER, LAWS_REPO)
        now[0] = 61.0
        monkeypatch.setattr(local_git.subprocess, "run", lambda *a, **k: pytest.fail("git ran"))
        with pytest.raises(RequestBudgetExceededError):
            get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH)


def test_git_gets_only_the_time_left_in_the_budget(local_repos, monkeypatch) -> None:
    now = [0.0]
    budget = RequestBudget(deadline_seconds=60.0, clock=lambda: now[0])

    def overrun(command, **kwargs):
        assert kwargs["timeout"] <= 60.0
        now[0] += kwargs["timeout"] + 1
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(local_git.subprocess, "run", overrun)
    with _local(local_repos.root, budget=budget) as client:
        with pytest.raises(RequestBudgetExceededError):
            resolve_default_branch_head(client, OWNER, LAWS_REPO)
        # The deadline has passed, so the next request never reaches git.
        monkeypatch.setattr(local_git.subprocess, "run", lambda *a, **k: pytest.fail("git ran"))
        with pytest.raises(RequestBudgetExceededError):
            get_file_raw(client, OWNER, LAWS_REPO, LAW_PATH)


def test_precedent_file_is_served_from_its_own_clone(client) -> None:
    body = get_file_raw(client, OWNER, PRECEDENTS_REPO, PRECEDENT_PATH).decode("utf-8")
    assert "가상자산사업자 신고 의무" in body
