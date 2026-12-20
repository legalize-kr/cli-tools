"""Serve GitHub REST reads from local git clones of the mirror repositories.

:class:`LocalGitClient` is a :class:`~legalize_cli.http.GitHubClient` whose
``get_json`` / ``get_raw`` answer a repository request from
``<root>/<repo>`` (or ``<root>/<repo>.git``, a bare clone's default name) when
that directory exists, and forward every other request to the GitHub API. The
``github/*`` wrappers keep building the same request paths, so commands, MCP
tools, and response contracts stay as they are.

How a clone is read:

- Only the object database is used (``rev-list``, ``cat-file``, ``ls-tree``,
  ``grep <commit>``). The working tree is never read, so bare clones work,
  uncommitted edits are invisible, and a request path can only name an entry
  of a git tree — never a file elsewhere on disk.
- The default branch is served from the clone's ``HEAD``; any other revision
  must be a full 40-hex SHA. Paths and search terms reach git on stdin, never
  as arguments.
- One client pins each repository to the ``HEAD`` it first sees, so a command
  or tool call reads a single snapshot even if the clone is updated meanwhile.
- Git never fetches. A partial clone that lacks an object fails with
  :class:`LocalRepositoryError`; it neither downloads the object nor reports
  the document as absent.
- Local answers skip the ETag disk cache and GitHub's rate limit. They do not
  spend a :class:`RequestBudget`'s request count either, which guards GitHub's
  quota; the budget's deadline still bounds them.
"""

from __future__ import annotations

import base64
import io
import json as _json
import os
import re
import subprocess
import tempfile
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator, Mapping, NoReturn, Optional, Union
from urllib.parse import quote, unquote

import httpx
from dateutil import parser as dateparser

from .auth import TokenSource
from .cache import DiskCache
from .config import (
    ADMRULES_REPO,
    DEFAULT_BRANCH,
    GITHUB_API_ROOT,
    LAWS_REPO,
    LOCAL_ROOT_ENV,
    ORDINANCES_REPO,
    OWNER,
    PRECEDENTS_REPO,
    resolve_local_root,
)
from .http import _ACCEPT_JSON, GitHubClient
from .search.unicode import query_variants
from .services.limits import RequestBudget
from .util.errors import LocalRepositoryError, NotFoundError

#: Repositories that can be served locally, by directory name under the root.
_LOCAL_REPOS = (LAWS_REPO, PRECEDENTS_REPO, ADMRULES_REPO, ORDINANCES_REPO)

#: Request refs that mean "the default branch", served from the clone's HEAD.
_SNAPSHOT_REFS = ("HEAD", DEFAULT_BRANCH)

_SHA_RE = re.compile(r"[0-9a-f]{40}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
#: Characters a one-line ``git grep -f`` pattern cannot hold.
_LINE_BREAK_RE = re.compile(r"[\x00\r\n]")
_REPO_PATH_RE = re.compile(r"/?repos/(?P<owner>[^/]+)/(?P<repo>[^/]+)(?:/(?P<rest>.*))?", re.DOTALL)
#: ``github.search_code`` appends ``repo:`` and ``extension:`` to the user's
#: text. Matching them from the right keeps a ``repo:`` typed inside the text
#: from choosing the repository.
_SEARCH_QUERY_RE = re.compile(
    r"(?P<text>.*) repo:(?P<owner>[^\s/]+)/(?P<repo>[^\s/]+) extension:(?P<ext>[A-Za-z0-9]+)",
    re.DOTALL,
)
_BATCH_HEADER_RE = re.compile(rb"(?P<sha>[0-9a-f]{40}) (?P<type>blob|tree|commit|tag) (?P<size>\d+)")
_REVISION_BATCH_COUNT = 32
_REVISION_BATCH_BYTES = 8 * 1024 * 1024
#: A problem git reported on stderr (``LC_ALL=C`` keeps the prefix untranslated).
_GIT_ERROR_RE = re.compile(rb"^(?:error|fatal): ", re.MULTILINE)

#: ``rev-list`` fields, NUL-terminated: sha, author time, committer time,
#: parents, tree, raw message.
_COMMIT_FORMAT = "%H%x00%at%x00%ct%x00%P%x00%T%x00%B%x00"
_COMMIT_FIELDS = 6

#: The caller's git variables that still apply: where git finds itself and
#: its configuration files. Every other ``GIT_*`` variable is dropped, because
#: it could point git at another repository (``GIT_DIR``, set inside a git
#: hook) or change how paths are matched (``GIT_LITERAL_PATHSPECS``).
_GIT_ENV_KEPT = frozenset(
    {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_SYSTEM", "GIT_EXEC_PATH"}
)


@dataclass(frozen=True)
class _Commit:
    sha: str
    author_time: int
    committer_time: int
    parents: tuple[str, ...]
    tree: str
    message: str

    def to_github(self) -> dict[str, Any]:
        return {
            "sha": self.sha,
            "commit": {
                "author": {"date": _github_time(self.author_time)},
                "committer": {"date": _github_time(self.committer_time)},
                "message": self.message,
                "tree": {"sha": self.tree},
            },
            "parents": [{"sha": parent} for parent in self.parents],
        }


#: Path histories by ``(git dir, start commit, path)``. Walking the history of
#: one file takes seconds on the laws repository unless the clone has
#: changed-path Bloom filters, and an MCP server asks for the same law again
#: on every tool call. The start commit in the key makes an entry immutable.
_HISTORY_CACHE: OrderedDict[tuple[str, str, str], tuple[_Commit, ...]] = OrderedDict()
_HISTORY_CACHE_SIZE = 256
_HISTORY_LOCK = threading.Lock()


@dataclass
class _LocalRepo:
    owner: str
    name: str
    path: Path
    git_dir: Path
    head: Optional[str] = None
    shallow: Optional[bool] = None
    searches: dict[tuple[str, str], tuple[str, ...]] = field(default_factory=dict)

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True)
class _Answer:
    """A local response in both media types of the GitHub API."""

    payload: Any = None
    content: Optional[bytes] = None
    blob: Optional[dict[str, Any]] = None

    def as_json(self) -> Any:
        if self.content is None:
            return self.payload
        return {
            **(self.blob or {}),
            "size": len(self.content),
            "encoding": "base64",
            "content": base64.encodebytes(self.content).decode("ascii"),
        }

    def as_raw(self) -> bytes:
        if self.content is not None:
            return self.content
        return _json.dumps(self.payload, ensure_ascii=False).encode("utf-8")


class _GitExitError(LocalRepositoryError):
    """A git process returned a non-zero exit status."""


class LocalGitClient(GitHubClient):
    """A :class:`GitHubClient` that prefers local clones under ``local_root``."""

    def __init__(
        self,
        local_root: Union[Path, str],
        token: Optional[str] = None,
        token_source: TokenSource = "none",
        *,
        api_root: str = GITHUB_API_ROOT,
        transport: Optional[httpx.BaseTransport] = None,
        timeout: float = 30.0,
        cache: Optional[DiskCache] = None,
        budget: Optional[RequestBudget] = None,
        local_timeout: float = 120.0,
        offline: bool = False,
    ) -> None:
        super().__init__(
            token,
            token_source,
            api_root=api_root,
            transport=transport,
            timeout=timeout,
            cache=cache,
            budget=budget,
            offline=offline,
        )
        self._local_root = _expanded(Path(local_root))
        self._local_timeout = local_timeout
        self._local_repos: dict[str, Optional[_LocalRepo]] = {}
        self._local_root_checked = False

    # ---- public API ----------------------------------------------------

    def get_json(
        self,
        path: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        accept: str = _ACCEPT_JSON,
        cache_ttl: Optional[int] = None,
    ) -> Any:
        answer = self._answer_locally(path, params)
        if answer is None:
            return super().get_json(path, params=params, accept=accept, cache_ttl=cache_ttl)
        return answer.as_json()

    def get_raw(
        self,
        path: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
    ) -> bytes:
        answer = self._answer_locally(path, params)
        if answer is None:
            return super().get_raw(path, params=params)
        return answer.as_raw()

    def is_local(self, owner: str, repo: str) -> bool:
        """Whether requests for ``owner/repo`` are answered from a local clone."""
        return self._repo(owner, repo) is not None

    def iter_law_revisions(self, path: str, refs: list[str]) -> Iterator[tuple[str, bytes]]:
        """Yield blob IDs and bytes in selection order, with bounded read-ahead."""
        repo = self._repo(OWNER, LAWS_REPO)
        if repo is None:
            raise LocalRepositoryError("법령 로컬 저장소가 없습니다.")
        tree_path = _tree_path(repo, path)
        names = [f"{self._resolve(repo, ref)}:{tree_path}" for ref in refs]
        self._checkpoint()
        try:
            # Older trees first improves pack locality. Only the metadata pass
            # is reversed: parse and surface errors in the original order.
            headers = self._headers(repo, names[::-1])[::-1]
        except _GitExitError:
            yield from self._individual_revisions(repo, path, refs)
            raise
        self._checkpoint()
        group: list[re.Match[bytes]] = []
        total = 0
        for i, header in enumerate(headers):
            if header is not None and (header["type"] != b"blob" or len(header["size"]) > 18):
                header = None
            size = int(header["size"]) if header is not None else 0
            if group and (
                header is None or len(group) == _REVISION_BATCH_COUNT
                or total + size > _REVISION_BATCH_BYTES
            ):
                yield from self._revision_group(repo, path, refs[i - len(group):i], group, total)
                group = []
                total = 0
            if header is None:
                # Let the usual path distinguish deletions, trees and incomplete
                # clones. A valid blob here contradicts a malformed preflight.
                for oid, raw in self._individual_revisions(repo, path, [refs[i]]):
                    if oid:
                        raise _invalid_object(repo)
                    yield oid, raw
                continue
            group.append(header)
            total += size
        if group:
            yield from self._revision_group(repo, path, refs[-len(group):], group, total)

    def _checkpoint(self) -> None:
        if self._budget is not None:
            self._budget.checkpoint()

    def _individual_revisions(
        self, repo: _LocalRepo, path: str, refs: list[str]
    ) -> Iterator[tuple[str, bytes]]:
        # A failed git process may have read ahead past an earlier YAML error.
        for ref in refs:
            self._checkpoint()
            answer = self._contents(repo, path, {"ref": ref})
            self._checkpoint()
            yield (answer.blob or {}).get("sha", ""), answer.as_raw()
            self._checkpoint()

    def _revision_group(
        self, repo: _LocalRepo, path: str, refs: list[str], group: list[re.Match[bytes]], total: int
    ) -> Iterator[tuple[str, bytes]]:
        query = b"".join(h["sha"] + b"\n" for h in group)
        self._checkpoint()
        try:
            # A single large revision is never skipped. Spool it directly from
            # Git, avoiding subprocess.run's additional full-size pipe buffers.
            if total > _REVISION_BATCH_BYTES:
                with tempfile.TemporaryFile() as stream:
                    self._git(repo, "cat-file", "--batch", stdin=query, stdout=stream)
                    if stream.tell() != total + len(group[0][0]) + 2:
                        raise _invalid_object(repo)
                    stream.seek(0)
                    yield from self._revision_frames(repo, group, stream)
            else:
                out = self._git(repo, "cat-file", "--batch", stdin=query).stdout
                yield from self._revision_frames(repo, group, io.BytesIO(out))
        except _GitExitError:
            yield from self._individual_revisions(repo, path, refs)
            raise
        except OSError as exc:
            raise LocalRepositoryError(f"{repo.slug}: 로컬 git 임시 파일을 읽지 못했습니다.") from exc

    def _revision_frames(
        self, repo: _LocalRepo, group: list[re.Match[bytes]], stream: BinaryIO
    ) -> Iterator[tuple[str, bytes]]:
        self._checkpoint()
        for i, header in enumerate(group):
            size = int(header["size"])
            if stream.readline(80) != header[0] + b"\n" or header["size"] != str(size).encode():
                raise _invalid_object(repo)
            raw = stream.read(size)
            if len(raw) != size or stream.read(1) != b"\n":
                raise _invalid_object(repo)
            if i == len(group) - 1 and stream.read(1):
                raise _invalid_object(repo)
            self._checkpoint()
            yield header["sha"].decode("ascii"), raw
            self._checkpoint()

    # ---- routing -------------------------------------------------------

    def _answer_locally(
        self, path: str, params: Optional[Mapping[str, Any]]
    ) -> Optional[_Answer]:
        handler = self._route(path, dict(params or {}))
        if handler is None:
            return None
        # The request count protects GitHub's quota, which a clone does not use;
        # the deadline still bounds the call. A file-level as-of lookup reads one
        # frontmatter per revision, so a much-amended law needs more than 100.
        if self._budget is not None:
            self._budget.checkpoint()
        answer = handler()
        if self._budget is not None:
            self._budget.checkpoint()
        return answer

    def _route(self, path: str, params: dict[str, Any]) -> Optional[Callable[[], _Answer]]:
        """Return the local handler for a request, or ``None`` to send it to GitHub."""
        if path.strip("/") == "search/code":
            query = params.get("q")
            found = _SEARCH_QUERY_RE.fullmatch(query) if isinstance(query, str) else None
            if found is None:
                return None
            repo = self._repo(found["owner"], found["repo"])
            if repo is None:
                return None
            return partial(self._search, repo, found["text"], found["ext"], params)

        matched = _REPO_PATH_RE.fullmatch(path)
        if matched is None:
            return None
        repo = self._repo(matched["owner"], matched["repo"])
        if repo is None:
            return None
        rest = unquote(matched["rest"] or "")
        if rest == "commits":
            return partial(self._commits, repo, params)
        for prefix, handler in (
            ("contents/", self._contents),
            ("git/trees/", self._tree),
            ("git/blobs/", self._blob),
            ("git/ref/", self._ref),
        ):
            if rest.startswith(prefix):
                return partial(handler, repo, rest[len(prefix):], params)
        return partial(_unsupported, repo, "요청")

    def _repo(self, owner: str, name: str) -> Optional[_LocalRepo]:
        if owner != OWNER or name not in _LOCAL_REPOS:
            return None
        if name not in self._local_repos:
            self._check_root()
            path = self._clone_dir(name)
            repo: Optional[_LocalRepo] = None
            if path is not None:
                path = path.resolve()
                dot_git = path / ".git"
                repo = _LocalRepo(owner, name, path, dot_git if dot_git.exists() else path)
            self._local_repos[name] = repo
        return self._local_repos[name]

    def _clone_dir(self, name: str) -> Optional[Path]:
        """Return ``<root>/<name>``, else ``<root>/<name>.git`` as ``git clone --bare`` names it.

        A name that exists without being a directory (a symlink whose target
        is gone, a file) still counts. Reading it fails, which beats sending
        the dataset to GitHub as if no clone had been set up.
        """
        for candidate in (self._local_root / name, self._local_root / f"{name}.git"):
            if os.path.lexists(candidate):
                return candidate
        return None

    def _check_root(self) -> None:
        if self._local_root_checked:
            return
        if not self._local_root.is_absolute():
            # It would name another directory from every working directory,
            # and an MCP host picks that directory, not the user. No message
            # shows a path, so nothing would say which one had been read.
            raise LocalRepositoryError(
                f"{LOCAL_ROOT_ENV}는 절대 경로로 지정하세요. "
                "상대 경로는 실행한 디렉터리에 따라 다른 곳을 가리킵니다."
            )
        if not self._local_root.is_dir():
            raise LocalRepositoryError(f"{LOCAL_ROOT_ENV}가 가리키는 디렉터리를 찾을 수 없습니다.")
        if not any(self._clone_dir(name) for name in _LOCAL_REPOS):
            raise LocalRepositoryError(
                f"{LOCAL_ROOT_ENV} 아래에 {', '.join(_LOCAL_REPOS)} 중 어느 디렉터리도 없습니다. "
                "저장소 이름과 같은 하위 디렉터리로 clone하세요."
            )
        self._local_root_checked = True

    # ---- endpoints -----------------------------------------------------

    def _ref(self, repo: _LocalRepo, ref: str, params: dict[str, Any]) -> _Answer:
        _only(repo, params)
        if ref != f"heads/{DEFAULT_BRANCH}":
            raise NotFoundError(f"{repo.slug}: ref {ref!r} is not served by the local repository")
        return _Answer(
            payload={
                "ref": f"refs/heads/{DEFAULT_BRANCH}",
                "object": {"type": "commit", "sha": self._head(repo)},
            }
        )

    def _tree(self, repo: _LocalRepo, ref: str, params: dict[str, Any]) -> _Answer:
        _only(repo, params, "recursive")
        revision = self._resolve(repo, ref)
        tree = self._peel(repo, revision, "tree")
        if tree is None:
            (header,) = self._headers(repo, [revision])
            if header is not None and header["type"] == b"commit":
                raise _incomplete(repo)  # the commit is here but its tree is not
            raise NotFoundError(f"{repo.slug}: tree {ref!r} not found in the local repository")
        # GitHub recurses when the parameter is present, whatever its value.
        entries = self._entries(repo, tree, recursive="recursive" in params)
        return _Answer(payload={"sha": tree, "tree": entries, "truncated": False})

    def _contents(self, repo: _LocalRepo, path: str, params: dict[str, Any]) -> _Answer:
        _only(repo, params, "ref")
        commit = self._resolve(repo, params.get("ref"))
        tree_path = _tree_path(repo, path)
        found = self._object(repo, f"{commit}:{tree_path}")
        if found is None:
            if self._is_listed(repo, commit, tree_path):
                raise _incomplete(repo)
            raise NotFoundError(f"{repo.slug}: {path!r} not found at {commit} in the local repository")
        sha, kind, content = found
        if kind == "tree":
            return _Answer(payload=self._directory(repo, sha, path))
        if kind != "blob":
            raise NotFoundError(f"{repo.slug}: {path!r} is not a file or directory")
        return _Answer(
            content=content,
            blob={"type": "file", "name": path.rsplit("/", 1)[-1], "path": path, "sha": sha},
        )

    def _blob(self, repo: _LocalRepo, sha: str, params: dict[str, Any]) -> _Answer:
        _only(repo, params)
        found = self._object(repo, sha) if _SHA_RE.fullmatch(sha) else None
        if found is None or found[1] != "blob":
            raise NotFoundError(f"{repo.slug}: blob {sha!r} not found in the local repository")
        return _Answer(content=found[2], blob={"sha": sha})

    def _commits(self, repo: _LocalRepo, params: dict[str, Any]) -> _Answer:
        _only(repo, params, "path", "until", "per_page", "page")
        path = params.get("path")
        if not isinstance(path, str) or not path:
            _unsupported(repo, "path 없는 commit 목록")
        commits = self._history(repo, self._head(repo), _tree_path(repo, path))
        if params.get("until"):
            until = _timestamp(params["until"])
            commits = tuple(commit for commit in commits if commit.committer_time <= until)
        start, stop = _page(params)
        return _Answer(payload=[commit.to_github() for commit in commits[start:stop]])

    def _search(self, repo: _LocalRepo, text: str, ext: str, params: dict[str, Any]) -> _Answer:
        _only(repo, params, "q", "per_page", "page")
        head = self._head(repo)
        if (text, ext) not in repo.searches:
            repo.searches[(text, ext)] = self._grep(repo, head, _search_terms(text), ext)
        paths = repo.searches[(text, ext)]
        start, stop = _page(params)
        window = paths[start:stop]
        items = [
            {
                "name": path.rsplit("/", 1)[-1],
                "path": path,
                "sha": sha,
                "html_url": f"https://github.com/{repo.slug}/blob/{head}/{quote(path, safe='/')}",
                "repository": {"full_name": repo.slug},
            }
            for path, sha in zip(window, self._blob_shas(repo, head, window))
        ]
        return _Answer(
            payload={"total_count": len(paths), "incomplete_results": False, "items": items}
        )

    # ---- git reads -----------------------------------------------------

    def _head(self, repo: _LocalRepo) -> str:
        if repo.head is None:
            repo.head = self._peel(repo, "HEAD", "commit")
            if repo.head is None:
                raise LocalRepositoryError(
                    f"{repo.slug}: 로컬 저장소에 HEAD commit이 없습니다. clone이 끝났는지 확인하세요."
                )
        return repo.head

    def _resolve(self, repo: _LocalRepo, ref: Any) -> str:
        if ref is None or ref in _SNAPSHOT_REFS:
            return self._head(repo)
        if isinstance(ref, str) and _SHA_RE.fullmatch(ref):
            return ref
        raise NotFoundError(f"{repo.slug}: ref {ref!r} is not served by the local repository")

    def _peel(self, repo: _LocalRepo, rev: str, kind: str) -> Optional[str]:
        proc = self._git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{{kind}}}", ok=(0, 1))
        return proc.stdout.decode("ascii").strip() if proc.returncode == 0 else None

    def _object(self, repo: _LocalRepo, name: str) -> Optional[tuple[str, str, bytes]]:
        """Return ``(sha, type, content)`` of ``name``, or ``None`` if it is missing."""
        query = name.encode("utf-8")
        out = self._git(repo, "cat-file", "--batch", stdin=query + b"\n").stdout
        if out == query + b" missing\n":
            return None
        header, _, body = out.partition(b"\n")
        found = _BATCH_HEADER_RE.fullmatch(header)
        # Git can exit successfully after a short read. Only the last LF is framing.
        if (
            found is None
            or not body.endswith(b"\n")
            or found["size"] != str(len(body) - 1).encode("ascii")
            or (_SHA_RE.fullmatch(name) and found["sha"] != query)
        ):
            raise _invalid_object(repo)
        return found["sha"].decode("ascii"), found["type"].decode("ascii"), body[:-1]

    def _is_listed(self, repo: _LocalRepo, commit: str, path: str) -> bool:
        """Whether ``commit`` lists ``path`` although ``cat-file`` could not read it.

        ``cat-file`` answers "missing" both for a path that is in no tree and
        for an object that is not in the clone. The first is a 404; the second
        must not read as "no such document".
        """
        parts = path.split("/")
        prefixes = ["/".join(parts[:depth]) for depth in range(len(parts))]  # "" is the root
        commit_header, *trees = self._headers(
            repo, [commit, *(f"{commit}:{prefix}" for prefix in prefixes)]
        )
        if commit_header is None:
            return False  # the commit is not in this clone
        # parts[:depth] is the first prefix cat-file cannot read; its parent can be.
        depth = next((index for index, tree in enumerate(trees) if tree is None), len(parts))
        if depth == 0:
            return True  # the commit is here but its root tree is not
        parent = trees[depth - 1]
        if parent is None or parent["type"] != b"tree":
            return False
        names = self._git(repo, "ls-tree", "-z", "--name-only", parent["sha"].decode("ascii"))
        return parts[depth - 1].encode("utf-8") in names.stdout.split(b"\x00")

    def _entries(self, repo: _LocalRepo, tree: str, *, recursive: bool = False) -> list[dict[str, Any]]:
        depth = ("-r", "-t") if recursive else ()
        entries = _parse_tree(self._git(repo, "ls-tree", "--long", "-z", *depth, tree).stdout)
        if entries is None:
            raise _incomplete(repo)
        return entries

    def _directory(self, repo: _LocalRepo, tree: str, prefix: str) -> list[dict[str, Any]]:
        kinds = {"blob": "file", "tree": "dir", "commit": "submodule"}
        return [
            {
                "name": entry["path"],
                "path": f"{prefix}/{entry['path']}",
                "sha": entry["sha"],
                "size": entry.get("size", 0),
                "type": "symlink" if entry["mode"] == "120000" else kinds[entry["type"]],
            }
            for entry in self._entries(repo, tree)
        ]

    def _history(self, repo: _LocalRepo, start: str, path: str) -> tuple[_Commit, ...]:
        if repo.shallow is None:
            shallow = self._git(repo, "rev-parse", "--is-shallow-repository").stdout
            repo.shallow = shallow.strip() == b"true"
        if repo.shallow:
            # A truncated history would resolve dates to the wrong revision.
            raise LocalRepositoryError(
                f"{repo.slug}: shallow clone에서는 개정 이력을 조회할 수 없습니다. "
                "`git fetch --unshallow`로 전체 이력을 받은 뒤 다시 시도하세요."
            )
        key = (str(repo.git_dir), start, path)
        with _HISTORY_LOCK:
            cached = _HISTORY_CACHE.get(key)
            if cached is not None:
                _HISTORY_CACHE.move_to_end(key)
                return cached
        out = self._git(
            repo, "rev-list", f"--format={_COMMIT_FORMAT}", "--encoding=UTF-8", "--stdin",
            stdin=f"{start}\n--\n{path}\n".encode("utf-8"),
            # Reported as a repository problem, not as a spent budget: asking
            # again cannot help, and the clone's owner can fix it once.
            timeout_message=(
                f"{repo.slug}: 개정 이력 조회가 제한 시간 안에 끝나지 않았습니다. 로컬 clone에서 "
                "`git commit-graph write --reachable --changed-paths`를 한 번 실행한 뒤 다시 시도하세요."
            ),
        ).stdout
        commits = _parse_commits(out)
        with _HISTORY_LOCK:
            _HISTORY_CACHE[key] = commits
            while len(_HISTORY_CACHE) > _HISTORY_CACHE_SIZE:
                _HISTORY_CACHE.popitem(last=False)
        return commits

    def _grep(self, repo: _LocalRepo, head: str, terms: list[str], ext: str) -> tuple[str, ...]:
        """Return the paths whose content has every term, sorted by path.

        A term matches as a literal substring, ignoring ASCII case. Each term
        is one ``git grep`` whose patterns are its middle-dot spellings; the
        file sets are intersected here, so no ``--all-match`` expression.
        """
        if any(_LINE_BREAK_RE.search(term) for term in terms):
            return ()  # grep matches within a line; such a term matches nothing
        matched: Optional[set[str]] = None
        for term in terms:
            patterns = sorted(set(query_variants(term)))
            mode = "-F"
            if "\\E" in term:
                # git may hand a -F pattern to PCRE2 as \Q...\E, which a "\E" in
                # the text would end. Such a term is quoted here instead.
                mode, patterns = "-G", [_basic_regex(pattern) for pattern in patterns]
            proc = self._git(
                repo, "grep", "-l", "-z", mode, "-i", "--no-color", "-f", "-",
                head, "--", f"*.{ext}",
                stdin="\n".join(patterns).encode("utf-8") + b"\n",
                ok=(0, 1), literal_pathspecs=False,
            )
            if _GIT_ERROR_RE.search(proc.stderr):
                # grep skips a blob it cannot read and still exits with 0 or 1.
                raise _incomplete(repo)
            names = (
                entry.partition(b":")[2].decode("utf-8", errors="surrogateescape")
                for entry in proc.stdout.split(b"\x00") if entry
            )
            # Keep only paths the contents endpoint can serve back.
            found = {name for name in names if _is_tree_path(name)}
            matched = found if matched is None else matched & found
            if not matched:
                break
        return tuple(sorted(matched or ()))

    def _blob_shas(self, repo: _LocalRepo, head: str, paths: tuple[str, ...]) -> list[str]:
        headers = self._headers(repo, [f"{head}:{path}" for path in paths])
        if None in headers:
            raise _incomplete(repo)
        return [header["sha"].decode("ascii") for header in headers if header]

    def _headers(self, repo: _LocalRepo, names: list[str]) -> list[Optional[re.Match[bytes]]]:
        """Return the ``cat-file`` header of each name, ``None`` where git has no object."""
        if not names:
            return []
        stdin = "".join(f"{name}\n" for name in names).encode("utf-8")
        lines = self._git(repo, "cat-file", "--batch-check", stdin=stdin).stdout.split(b"\n")
        if len(lines) != len(names) + 1 or lines[-1]:
            raise LocalRepositoryError(f"{repo.slug}: 로컬 저장소의 git 응답을 해석하지 못했습니다.")
        return [_BATCH_HEADER_RE.fullmatch(line) for line in lines[:-1]]

    def _git(
        self,
        repo: _LocalRepo,
        *args: str,
        stdin: Optional[bytes] = None,
        stdout: Optional[BinaryIO] = None,
        ok: tuple[int, ...] = (0,),
        literal_pathspecs: bool = True,
        timeout_message: Optional[str] = None,
    ) -> subprocess.CompletedProcess[bytes]:
        timeout = self._local_timeout
        if self._budget is not None:
            timeout = min(timeout, max(self._budget.remaining_seconds, 0.001))
        command = ["git", "--no-pager", "--no-replace-objects", f"--git-dir={repo.git_dir}"]
        if literal_pathspecs:
            command.append("--literal-pathspecs")
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("GIT_") or key in _GIT_ENV_KEPT
        }
        # LC_ALL=C: grep folds ASCII case only, so results match on every machine.
        # A partial clone must not download what it lacks. GIT_NO_LAZY_FETCH stops
        # the fetch (git 2.45+); an older git still tries, and fails because
        # GIT_ALLOW_PROTOCOL names no transport it could use.
        env.update(
            GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="none", LC_ALL="C",
        )
        try:
            # Never inherit stdin: under an MCP stdio server it is the protocol stream.
            proc = subprocess.run(
                [*command, *args],
                input=stdin,
                stdin=subprocess.DEVNULL if stdin is None else None,
                stdout=subprocess.PIPE if stdout is None else stdout,
                stderr=subprocess.PIPE,
                timeout=timeout,
                cwd=repo.path,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            if timeout_message is None:
                if self._budget is not None:
                    self._budget.checkpoint()
                timeout_message = f"{repo.slug}: 로컬 git 명령이 제한 시간 안에 끝나지 않았습니다."
            raise LocalRepositoryError(timeout_message) from exc
        except OSError as exc:
            raise LocalRepositoryError(
                "git을 실행하지 못했습니다. git 설치와 로컬 저장소 디렉터리를 확인하세요."
            ) from exc
        if proc.returncode not in ok:
            # git's stderr names the cause, but next to local paths (the clone,
            # a config file), and this text reaches MCP clients. The message
            # says how to read it rather than pass it on or guess one cause.
            raise _GitExitError(
                f"{repo.slug}: 로컬 저장소를 읽지 못했습니다(git {args[0]} 종료 코드 "
                f"{proc.returncode}). 원인은 clone 디렉터리에서 `git log -1`이나 `git fsck`를 "
                "실행하면 git이 알려 줍니다. 흔한 원인은 git 저장소가 아닌 디렉터리, "
                "끝나지 않은 clone, partial clone(`--filter`)입니다."
            )
        return proc


# ---- helpers for callers --------------------------------------------------


def build_client(
    *,
    token: Optional[str],
    token_source: TokenSource,
    cache: Optional[DiskCache] = None,
    budget: Optional[RequestBudget] = None,
    offline: bool = False,
) -> GitHubClient:
    """Return the client for this process: local-first when the root is set.

    With ``offline`` the client sends nothing: a request a local clone cannot
    answer fails with :class:`~legalize_cli.util.errors.OfflineError`.
    """
    local_root = resolve_local_root()
    if local_root is None:
        return GitHubClient(
            token=token, token_source=token_source, cache=cache, budget=budget, offline=offline
        )
    return LocalGitClient(
        local_root,
        token=token,
        token_source=token_source,
        cache=cache,
        budget=budget,
        offline=offline,
    )


def is_local_repo(client: object, owner: str, repo: str) -> bool:
    """Whether ``client`` answers ``owner/repo`` from a local clone.

    ``False`` for a plain :class:`GitHubClient` and for the duck-typed clients
    tests pass in, so callers need no ``isinstance`` check.
    """
    probe = getattr(client, "is_local", None)
    return callable(probe) and bool(probe(owner, repo))


# ---- parsing --------------------------------------------------------------


def _expanded(path: Path) -> Path:
    """Expand a leading ``~``. A ``~user`` that names nobody stays as written."""
    try:
        return path.expanduser()
    except RuntimeError:
        return path


def _unsupported(repo: _LocalRepo, what: str) -> NoReturn:
    # Failing beats forwarding to GitHub: the answer would come from another
    # snapshot and spend the rate limit the local root is meant to spare.
    raise LocalRepositoryError(f"{repo.slug}: 로컬 저장소 백엔드가 지원하지 않는 {what}입니다.")


def _invalid_object(repo: _LocalRepo) -> LocalRepositoryError:
    return LocalRepositoryError(
        f"{repo.slug}: 로컬 git 객체 응답이 불완전하거나 잘못되었습니다. "
        "`git fsck`로 저장소를 확인하세요."
    )


def _incomplete(repo: _LocalRepo) -> LocalRepositoryError:
    return LocalRepositoryError(
        f"{repo.slug}: 로컬 저장소에 필요한 git 객체가 없습니다. "
        "partial clone(`--filter`)이면 필터 없이 다시 clone하세요."
    )


def _only(repo: _LocalRepo, params: Mapping[str, Any], *allowed: str) -> None:
    extra = sorted(set(params) - set(allowed))
    if extra:
        _unsupported(repo, f"매개변수({', '.join(extra)})")


def _is_tree_path(path: str) -> bool:
    """Whether ``path`` can name an entry of a git tree on a ``cat-file`` line."""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return not _CONTROL_RE.search(path) and all(
        part not in ("", ".", "..") for part in path.split("/")
    )


def _basic_regex(text: str) -> str:
    """Quote ``text`` so that a POSIX basic regular expression matches it literally.

    ``*`` is not special at the start, ``^`` only there, and ``$`` only at the end.
    """
    last = len(text) - 1
    return "".join(
        "\\" + char
        if char in ".[\\"
        or (char == "*" and index > 0)
        or (char == "^" and index == 0)
        or (char == "$" and index == last)
        else char
        for index, char in enumerate(text)
    )


def _tree_path(repo: _LocalRepo, path: str) -> str:
    if not _is_tree_path(path):
        raise NotFoundError(f"{repo.slug}: {path!r} is not a path inside the repository tree")
    return path


def _parse_tree(listing: bytes) -> Optional[list[dict[str, Any]]]:
    """Parse ``git ls-tree --long -z`` into GitHub tree entries.

    ``None`` if git could not size a blob because the clone does not have it.
    """
    entries: list[dict[str, Any]] = []
    for record in listing.split(b"\x00"):
        if not record:
            continue
        meta, _, name = record.partition(b"\t")
        mode, kind, sha, size = meta.decode("ascii").split()
        entry: dict[str, Any] = {
            "path": name.decode("utf-8", errors="replace"),
            "mode": mode,
            "type": kind,
            "sha": sha,
        }
        if kind == "blob":
            if not size.isdigit():
                return None
            entry["size"] = int(size)
        entries.append(entry)
    return entries


def _parse_commits(out: bytes) -> tuple[_Commit, ...]:
    """Parse ``git rev-list --format=_COMMIT_FORMAT`` output."""
    fields = out.split(b"\x00")
    commits: list[_Commit] = []
    for index in range(0, len(fields) - _COMMIT_FIELDS + 1, _COMMIT_FIELDS):
        # rev-list prints "commit <sha>\n" before each formatted record.
        sha, author, committer, parents, tree, message = fields[index : index + _COMMIT_FIELDS]
        commits.append(
            _Commit(
                sha=sha[-40:].decode("ascii"),
                author_time=int(author),
                committer_time=int(committer),
                parents=tuple(parents.decode("ascii").split()),
                tree=tree.decode("ascii"),
                message=message.decode("utf-8", errors="replace").rstrip("\n"),
            )
        )
    return tuple(commits)


def _search_terms(text: str) -> list[str]:
    """Split search text into literal terms, honoring double-quoted phrases.

    Reverses the quoting of ``services.search._literal_query``.
    """
    terms: list[str] = []
    current: list[str] = []
    quoted = False
    index = 0
    while index < len(text):
        char = text[index]
        if quoted and char == "\\" and text[index + 1 : index + 2] in ('"', "\\"):
            current.append(text[index + 1])
            index += 2
            continue
        if char == '"':
            quoted = not quoted
        elif char.isspace() and not quoted:
            if current:
                terms.append("".join(current))
                current = []
        else:
            current.append(char)
        index += 1
    if current:
        terms.append("".join(current))
    return terms


def _page(params: Mapping[str, Any]) -> tuple[int, int]:
    """Return the slice for GitHub's ``per_page`` (default 30, max 100) and ``page``."""
    per_page = min(max(int(params.get("per_page", 30)), 1), 100)
    page = max(int(params.get("page", 1)), 1)
    return (page - 1) * per_page, page * per_page


def _timestamp(value: Any) -> float:
    parsed = dateparser.isoparse(str(value))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _github_time(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


__all__ = ["LocalGitClient", "build_client", "is_local_repo"]
