"""Project-wide configuration constants.

These are intentionally simple module-level constants rather than a class —
the values are process-lifetime-immutable and callers want cheap import-time
access. Any runtime overrides (e.g. cache dir via env var) are resolved here
so downstream modules can treat the resulting values as canonical.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from . import __version__

#: GitHub org that owns the mirror repos.
OWNER: str = "legalize-kr"

#: Repository holding Korean laws as Markdown (author-dated commits).
LAWS_REPO: str = "legalize-kr"

#: Repository holding Korean court precedents as Markdown + metadata.json.
PRECEDENTS_REPO: str = "precedent-kr"

#: Repository holding Korean administrative rules as Markdown.
ADMRULES_REPO: str = "admrule-kr"

#: Repository holding Korean local ordinances as Markdown.
ORDINANCES_REPO: str = "ordinance-kr"

#: Default branch used by both mirror repos.
DEFAULT_BRANCH: str = "main"

#: User-Agent string sent on every HTTP request.
USER_AGENT: str = f"legalize-cli/{__version__} (+https://github.com/legalize-kr)"


def _resolve_default_cache_dir() -> Path:
    """Resolve the default on-disk cache directory.

    Precedence:
    1. ``$LEGALIZE_CLI_CACHE_DIR`` — explicit override wins.
    2. ``$XDG_CACHE_HOME/legalize-cli`` — XDG spec, used on Linux & respected
       on macOS when the user has set it.
    3. ``~/.cache/legalize-cli`` — portable fallback.
    """
    override = os.environ.get("LEGALIZE_CLI_CACHE_DIR")
    if override:
        return Path(override).expanduser()

    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path("~/.cache").expanduser()
    return base / "legalize-cli"


#: Default on-disk cache directory. Computed at import time; callers that
#: want to honor runtime env changes should call :func:`_resolve_default_cache_dir`.
DEFAULT_CACHE_DIR: Path = _resolve_default_cache_dir()

#: Environment variable naming the directory that holds local clones of the
#: mirror repos, each under its repository name (``<root>/legalize-kr``, ...).
LOCAL_ROOT_ENV: str = "LEGALIZE_LOCAL_ROOT"


def resolve_local_root() -> Optional[Path]:
    """Return the local clone root from ``$LEGALIZE_LOCAL_ROOT``, if set.

    Read at call time so a long-lived process and tests see the current
    environment. ``None`` means every request goes to the GitHub API. The
    value is returned as written: the client expands a leading ``~`` and
    refuses a path that is not absolute.
    """
    raw = os.environ.get(LOCAL_ROOT_ENV)
    if not raw:
        return None
    return Path(raw)


#: GitHub REST API root.
GITHUB_API_ROOT: str = "https://api.github.com"

#: Host for raw file downloads (not rate-limit charged).
GITHUB_RAW_HOST: str = "https://raw.githubusercontent.com"
