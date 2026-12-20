"""Shared pytest fixtures for legalize-cli.

The fixtures here build small git repositories for the local clone backend
(``LEGALIZE_LOCAL_ROOT``). HTTP mocks live in ``tests/integration/conftest.py``.
"""

from __future__ import annotations

import os
import subprocess
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Optional

import pytest

LAW_PATH = "kr/예시법/법률.md"
OTHER_LAW_PATH = "kr/다른법/법률.md"
PRECEDENT_PATH = "형사/대법원/대법원_2024-12-12_2024도10710.md"
OTHER_PRECEDENT_PATH = "민사/대법원/대법원_2023-01-01_2022다1.md"
ADMRULE_PATH = "금융위원회/고시/예시규정/본문.md"
ORDINANCE_PATH = "서울특별시/_본청/조례/서울특별시 예시 조례/본문.md"
ORDINANCE_TEXT = (
    "---\n자치법규명: '서울특별시 예시 조례'\n출처: https://example.test/ordinance\n---\n"
    "\n가상자산 조례 본문\n"
)


@pytest.fixture(autouse=True)
def _no_local_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a developer's ``LEGALIZE_LOCAL_ROOT`` from sending tests to real clones."""
    monkeypatch.delenv("LEGALIZE_LOCAL_ROOT", raising=False)


class GitRepo:
    """A git repository created under pytest's temp directory."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir(parents=True)
        self.git("init", "-q")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")  # `init -b` needs git 2.28

    def git(self, *args: str, date: Optional[str] = None) -> str:
        env = {
            "PATH": os.environ["PATH"],
            # The developer's git config (signing, hooks, templates) must not apply.
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "tester",
            "GIT_AUTHOR_EMAIL": "tester@example.test",
            "GIT_COMMITTER_NAME": "tester",
            "GIT_COMMITTER_EMAIL": "tester@example.test",
        }
        if date is not None:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = date
        done = subprocess.run(
            ["git", *args], cwd=self.path, env=env, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def commit(
        self, files: Mapping[str, Optional[str]], *, date: str, message: str = "update"
    ) -> str:
        """Write ``files`` (``None`` deletes one), commit at ``date``, return the SHA."""
        for name, text in files.items():
            target = self.path / name
            if text is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message, date=date)
        return self.git("rev-parse", "HEAD")

    def blob(self, path: str) -> str:
        """Return the blob SHA of ``path`` at ``HEAD``."""
        return self.git("rev-parse", f"HEAD:{path}")


def law_text(promulgated: str, enforced: str, purpose: str) -> str:
    return (
        "---\n제목: 예시법\n법령ID: '000100'\n법령MST: 101\n"
        f"공포일자: {promulgated}\n시행일자: {enforced}\n"
        "출처: https://example.test/law\n---\n"
        f"##### 제1조 (목적)\n\n{purpose}\n\n"
        "##### 제2조 (손해배상)\n\n고의 또는 과실로 타인에게 손해를 가한 자는 배상할 책임이 있다.\n"
    )


@dataclass(frozen=True)
class LocalRepos:
    """Clones of three mirror repositories under one root. Tests must not change them."""

    root: Path
    laws: GitRepo
    precedents: GitRepo
    admrules: GitRepo
    law_v1: str
    law_v2: str


@pytest.fixture(scope="session")
def local_repos(tmp_path_factory: pytest.TempPathFactory) -> LocalRepos:
    """A local root holding laws, precedents, and administrative rules — no ordinances.

    ``예시법`` has two revisions; the laws ``HEAD`` is a later commit that only
    touches ``다른법``, so "the latest revision of a law" and "HEAD" differ.
    """
    root = tmp_path_factory.mktemp("local-root")
    (root / "outside.md").write_text("outside every repository\n", encoding="utf-8")

    laws = GitRepo(root / "legalize-kr")
    law_v1 = laws.commit(
        {
            LAW_PATH: law_text("2020-01-01", "2020-01-01", "이전 규정"),
            OTHER_LAW_PATH: "---\n제목: 다른법\n---\n##### 제1조 (권한)\n\n시ㆍ도지사는 가상자산 업무를 맡는다.\n",
            "README.md": "# GitHub mirror\n",
            "notes.txt": "손해배상\n",
        },
        date="2020-01-01T12:00:00+09:00",
        message="법률: 예시법 (제정)\n\n법령 전문: https://example.test/law",
    )
    law_v2 = laws.commit(
        {LAW_PATH: law_text("2021-03-01", "2021-07-01", "새 규정")},
        date="2021-03-01T12:00:00+09:00",
        message="법률: 예시법 (일부개정)",
    )
    laws.commit(
        {OTHER_LAW_PATH: "---\n제목: 다른법\n---\n##### 제1조 (권한)\n\n시ㆍ도지사는 가상자산 사업자를 감독한다.\n"},
        date="2022-02-01T12:00:00+09:00",
    )

    precedents = GitRepo(root / "precedent-kr")
    precedents.commit(
        {
            PRECEDENT_PATH: "---\n사건번호: 2024도10710\n출처: https://example.test/case\n---\n가상자산사업자 신고 의무\n",
            OTHER_PRECEDENT_PATH: "---\n사건번호: 2022다1\n---\n시·도지사의 처분\n",
        },
        date="2024-12-12T12:00:00+09:00",
    )

    admrules = GitRepo(root / "admrule-kr")
    admrules.commit(
        {ADMRULE_PATH: "---\n출처: https://example.test/rule\n---\n예시규정 본문\n"},
        date="2023-05-01T12:00:00+09:00",
    )
    return LocalRepos(root, laws, precedents, admrules, law_v1, law_v2)


@pytest.fixture
def make_repo(tmp_path: Path) -> Callable[[str], GitRepo]:
    """Create ``<tmp_path>/root/<name>`` as an empty git repository a test may change."""
    return lambda name: GitRepo(tmp_path / "root" / name)


@pytest.fixture
def truncated_law(make_repo, monkeypatch) -> GitRepo:
    """Damage only a private fixture, keeping valid YAML and the entire first article."""
    repo = make_repo("legalize-kr")
    first = law_text("2020-01-01", "2020-01-01", "이전 규정")
    second = law_text("2021-03-01", "2021-07-01", "새 규정")
    repo.commit({LAW_PATH: first}, date="2020-01-01T12:00:00+09:00")
    repo.commit({LAW_PATH: second}, date="2021-03-01T12:00:00+09:00")
    sha = repo.blob(LAW_PATH)
    obj = repo.path / ".git" / "objects" / sha[:2] / sha[2:]
    obj.chmod(0o600)
    header = f"blob {len(second.encode())}\0".encode()
    obj.write_bytes(zlib.compress(header + second.split("##### 제2조")[0].encode()))
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(repo.path.parent))
    return repo
