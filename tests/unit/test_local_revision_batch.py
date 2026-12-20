"""Local effective-date lookups must visit every candidate in selector order."""

from __future__ import annotations

import os
import subprocess
from datetime import date

import pytest

from legalize_cli import local_git
from legalize_cli.config import LAWS_REPO
from legalize_cli.laws import lookup
from legalize_cli.local_git import LocalGitClient
from legalize_cli.services.limits import RequestBudget
from legalize_cli.util.errors import (
    LocalRepositoryError,
    NotFoundError,
    ParserError,
    RequestBudgetExceededError,
)

from ..conftest import LAW_PATH, law_text


def _resolve(client, day="2022-01-01", semantic="시행일자"):
    return lookup.resolve_law_file_as_of(client, None, LAW_PATH, date.fromisoformat(day), semantic)


def _record_batches(monkeypatch, client):
    calls = []
    git = client._git

    def record(repo, command, *args, **kwargs):
        if command == "cat-file":
            calls.append((args[0], kwargs["stdin"].splitlines(), kwargs.get("stdout") is not None))
        return git(repo, command, *args, **kwargs)

    monkeypatch.setattr(client, "_git", record)
    return calls


def test_two_pages_and_nonmonotone_dates(make_repo, monkeypatch):
    repo = make_repo(LAWS_REPO)
    # Import all revisions with one process. The oldest, on page two, wins.
    data = bytearray()
    for i in range(174):
        effective = "2022-01-01" if i == 0 else "2021-01-01"
        raw = law_text("2020-01-01", effective, f"규정 {i}").encode()
        data.extend((
            f"commit refs/heads/main\ncommitter T <t@example.test> {1577847600+i} +0900\n"
            f"data 1\nx\nM 100644 inline {LAW_PATH}\ndata {len(raw)}\n"
        ).encode() + raw + b"\n")
    subprocess.run(
        ["git", "fast-import", "--quiet"], cwd=repo.path, input=data, check=True,
        env={"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
    )
    oldest = repo.git("rev-list", "--max-parents=0", "HEAD")
    parsed = []
    parse = lookup.parse_frontmatter

    def observe(text):
        parsed.append(int(text.split("규정 ")[1].splitlines()[0]))
        return parse(text)

    monkeypatch.setattr(lookup, "parse_frontmatter", observe)
    budget = RequestBudget(max_requests=0)
    with LocalGitClient(repo.path.parent, budget=budget) as client:
        batches = _record_batches(monkeypatch, client)
        result = _resolve(client)
    assert result.resolution.commit.sha == oldest
    assert result.raw == law_text("2020-01-01", "2022-01-01", "규정 0").encode()
    assert result.resolution.frontmatter == parse(result.raw.decode())[0]
    assert parsed == list(reversed(range(174)))
    assert [(op, len(names)) for op, names, _ in batches] == [
        ("--batch-check", 174), *[("--batch", 32)] * 5, ("--batch", 14), ("--batch", 1)
    ]
    assert batches[0][1][0] == f"{oldest}:{LAW_PATH}".encode()
    assert batches[-1][1] == [batches[-2][1][-1]]
    assert budget.used_requests == 0


@pytest.mark.parametrize("semantic, day", [("공포일자", "2022-01-01"), ("시행일자", "2020-01-01")])
def test_single_reads_skip_preflight(local_repos, monkeypatch, semantic, day):
    with LocalGitClient(local_repos.root) as client:
        batches = _record_batches(monkeypatch, client)
        result = _resolve(client, day, semantic)
    assert len(batches) == 1
    assert batches[0][:2] == ("--batch", [f"{result.resolution.commit.sha}:{LAW_PATH}".encode()])


def test_byte_limit_and_oversize_singleton(make_repo, monkeypatch):
    repo = make_repo(LAWS_REPO)
    files = ["가" * 2, "나" * 3, "다" * 4, "라" * 5, ""]
    refs = [
        repo.commit({LAW_PATH: text}, date="2020-01-01T12:00:00+09:00") for text in files
    ]
    monkeypatch.setattr(local_git, "_REVISION_BATCH_BYTES", 15)
    with LocalGitClient(repo.path.parent) as client:
        batches = _record_batches(monkeypatch, client)
        assert [raw for _, raw in client.iter_law_revisions(LAW_PATH, refs)] == [
            text.encode() for text in files
        ]
        assert [len(names) for _, names, _ in batches[1:]] == [2, 1, 2]
        batches.clear()
        monkeypatch.setattr(local_git, "_REVISION_BATCH_BYTES", 10)
        assert [raw for _, raw in client.iter_law_revisions(LAW_PATH, refs)] == [
            text.encode() for text in files
        ]
        assert [spooled for _, _, spooled in batches[1:]] == [False, False, True, True, False]


@pytest.mark.parametrize("op, damage", [
    ("--batch-check", lambda data: data.split(b"\n", 1)[1]),
    ("--batch-check", lambda data: data + b"surplus"),
    ("--batch-check", lambda data: b"malformed\n" + data.split(b"\n", 1)[1]),
    ("--batch", lambda data: b"0" * 40 + data[40:]),
    ("--batch", lambda data: data.replace(b" blob ", b" tree ", 1)),
    ("--batch", lambda data: data.replace(b" blob ", b" blob 0", 1)),
    ("--batch", lambda data: data[:-10]),
    ("--batch", lambda data: data[:-1] + b"!"),
    ("--batch", lambda data: data + b"extra\n"),
])
def test_malformed_group_cannot_return_a_winner(local_repos, monkeypatch, op, damage, httpx_mock):
    run = subprocess.run

    def corrupt(command, **kwargs):
        proc = run(command, **kwargs)
        if op in command and kwargs["input"].count(b"\n") == 2:
            proc.stdout = damage(proc.stdout)
        return proc

    monkeypatch.setattr(local_git.subprocess, "run", corrupt)
    with LocalGitClient(local_repos.root) as client, pytest.raises(LocalRepositoryError):
        _resolve(client)
    assert not httpx_mock.get_requests()


@pytest.mark.parametrize("failure", ["missing", "deleted", "invalid-yaml-first"])
def test_errors_follow_selection_order(make_repo, failure, httpx_mock):
    repo = make_repo(LAWS_REPO)
    text = law_text("2020-01-01", "2020-01-01", "이전")
    repo.commit({LAW_PATH: text}, date="2020-01-01T12:00:00+09:00")
    oid = repo.blob(LAW_PATH)
    if failure == "deleted":
        repo.commit({LAW_PATH: None}, date="2020-02-01T12:00:00+09:00")
    latest = "---\n제목: [\n---\n" if failure == "invalid-yaml-first" else text + "신설"
    repo.commit({LAW_PATH: latest}, date="2020-03-01T12:00:00+09:00")
    if failure != "deleted":
        (repo.path / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
    expected = {"missing": LocalRepositoryError, "deleted": NotFoundError,
                "invalid-yaml-first": ParserError}
    with LocalGitClient(repo.path.parent) as client, pytest.raises(expected[failure]):
        _resolve(client)
    assert not httpx_mock.get_requests()


def test_deadline_checked_between_parses(local_repos, monkeypatch):
    now = [0.0]
    budget = RequestBudget(clock=lambda: now[0])
    parse = lookup.parse_frontmatter
    parsed = []

    def slow(text):
        parsed.append(text)
        now[0] += 61
        return parse(text)

    monkeypatch.setattr(lookup, "parse_frontmatter", slow)
    with LocalGitClient(local_repos.root, budget=budget) as client, pytest.raises(RequestBudgetExceededError):
        _resolve(client)
    assert len(parsed) == 1
    assert budget.used_requests == 0


@pytest.mark.parametrize("operation", ["--batch-check", "--batch"])
@pytest.mark.parametrize("invalid_yaml", [False, True])
def test_failed_git_process_preserves_earlier_parse_error(
    make_repo, monkeypatch, operation, invalid_yaml, httpx_mock
):
    repo = make_repo(LAWS_REPO)
    text = law_text("2020-01-01", "2020-01-01", "정상")
    repo.commit({LAW_PATH: text}, date="2020-01-01T12:00:00+09:00")
    current = "---\n제목: [\n---\n" if invalid_yaml else text + "신설"
    repo.commit({LAW_PATH: current}, date="2020-02-01T12:00:00+09:00")
    run = subprocess.run

    def fail_group(command, **kwargs):
        if operation in command and kwargs["input"].count(b"\n") == 2:
            return subprocess.CompletedProcess(command, 128, stdout=b"", stderr=b"private path")
        return run(command, **kwargs)

    monkeypatch.setattr(local_git.subprocess, "run", fail_group)
    with LocalGitClient(repo.path.parent) as client, pytest.raises(
        ParserError if invalid_yaml else LocalRepositoryError
    ) as caught:
        _resolve(client)
    assert "private path" not in str(caught.value)
    assert not httpx_mock.get_requests()


def test_head_moves_during_preflight(make_repo, monkeypatch):
    repo = make_repo(LAWS_REPO)
    text = law_text("2020-01-01", "2020-01-01", "이전")
    repo.commit({LAW_PATH: text}, date="2020-01-01T12:00:00+09:00")
    previous = repo.commit({LAW_PATH: text + "둘"}, date="2020-02-01T12:00:00+09:00")
    with LocalGitClient(repo.path.parent) as client:
        git = client._git

        def move_head(*args, **kwargs):
            if "--batch-check" in args:
                repo.commit({LAW_PATH: text + "셋"}, date="2020-03-01T12:00:00+09:00")
            return git(*args, **kwargs)

        monkeypatch.setattr(client, "_git", move_head)
        picked = _resolve(client)
        assert picked.resolution.commit.sha == previous
        assert picked.raw == (text + "둘").encode()
    with LocalGitClient(repo.path.parent) as client:
        assert _resolve(client).raw == (text + "셋").encode()


def test_no_eligible_frontmatter_skips_final_read(make_repo, monkeypatch):
    repo = make_repo(LAWS_REPO)
    repo.commit({LAW_PATH: "시행일자 미상"}, date="2020-01-01T12:00:00+09:00")
    repo.commit(
        {LAW_PATH: law_text("2021-01-01", "2023-01-01", "시행 예정")},
        date="2021-01-01T12:00:00+09:00",
    )
    with LocalGitClient(repo.path.parent) as client:
        batches = _record_batches(monkeypatch, client)
        assert _resolve(client) is None
    assert [(op, len(names)) for op, names, _ in batches] == [("--batch-check", 2), ("--batch", 2)]


def test_mixed_root_without_laws_keeps_github_reads(tmp_path, httpx_mock):
    (tmp_path / "precedent-kr").mkdir()
    refs = ["a" * 40, "b" * 40]
    httpx_mock.add_response(json=[
        {"sha": ref, "commit": {"author": {"date": f"2020-0{month}-01T03:00:00Z"}}}
        for ref, month in zip(refs, [2, 1])
    ])
    httpx_mock.add_response(text=law_text("2020-02-01", "2023-01-01", "미시행"))
    selected = law_text("2020-01-01", "2020-01-01", "시행")
    httpx_mock.add_response(text=selected)
    budget = RequestBudget(max_requests=3)
    with LocalGitClient(tmp_path, budget=budget) as client:
        assert _resolve(client).raw == selected.encode()
    assert [r.url.params.get("ref") for r in httpx_mock.get_requests()] == [None, *refs]
    assert budget.used_requests == 3


def test_clamped_history_keeps_date_and_sha_tiebreaks(make_repo):
    repo = make_repo(LAWS_REPO)
    versions = {}
    for prom, body in [("1959-01-01", "이전"), ("1960-01-01", "가"), ("1960-01-01", "나")]:
        text = law_text(prom, "1965-01-01", body)
        sha = repo.commit({LAW_PATH: text}, date="1970-01-01T12:00:00+09:00")
        if prom == "1960-01-01":
            versions[sha] = text.encode()
    with LocalGitClient(repo.path.parent) as client:
        result = _resolve(client, "1965-01-01")
    assert result.resolution.commit.sha == min(versions)
    assert result.raw == versions[min(versions)]
