from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import anyio
from mcp import Client, StdioServerParameters

from ..conftest import PRECEDENT_PATH, LocalRepos

ROOT = Path(__file__).resolve().parents[2]


def test_fixture_subprocess_uses_stdio_protocol() -> None:
    async def run() -> None:
        env = {
            key: value for key, value in os.environ.items()
            if key not in ("GITHUB_TOKEN", "LEGALIZE_GITHUB_TOKEN")
        }
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(ROOT / "tests/fixtures/mcp/stdio_server.py")],
            env=env,
            cwd=str(ROOT),
        )
        async with Client(params) as client:
            listed = await client.list_tools()
            assert len(listed.tools) == 14
            result = await client.call_tool("laws_list", {})
            assert not result.is_error
            assert json.loads(result.content[0].text) == result.structured_content
            invalid = await client.call_tool("laws_list", {"page": "1"})
            assert invalid.is_error
            assert json.loads(invalid.content[0].text)["error"]["code"] == "INVALID_INPUT"
    anyio.run(run)


def test_default_server_reads_local_clones_over_stdio(local_repos: LocalRepos, tmp_path: Path) -> None:
    async def run() -> None:
        env = {
            key: value for key, value in os.environ.items()
            if key not in ("GITHUB_TOKEN", "LEGALIZE_GITHUB_TOKEN")
        }
        env.update(
            LEGALIZE_LOCAL_ROOT=str(local_repos.root),
            LEGALIZE_CLI_CACHE_DIR=str(tmp_path / "cache"),
            # Nothing listens here, so a request to GitHub would fail the call.
            HTTPS_PROXY="http://127.0.0.1:9",
        )
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "legalize_cli.mcp_server"], env=env, cwd=str(ROOT),
        )
        async with Client(params) as client:
            article = await client.call_tool("laws_article", {"law_name": "예시법", "article_no": "1"})
            assert not article.is_error, article.content
            assert article.structured_content["source"]["ref"] == local_repos.law_v2
            hits = await client.call_tool("laws_search", {"law_name": "예시법", "keyword": "손해배상"})
            assert hits.structured_content["items"][0]["article_no"] == "제2조"
            listing = await client.call_tool("laws_supplements", {"law_name": "예시법"})
            assert listing.structured_content["items"] == []
            missing = await client.call_tool("laws_supplement", {"law_name": "예시법", "supplement_no": "1"})
            assert missing.is_error and json.loads(missing.content[0].text)["error"]["code"] == "NOT_FOUND"
            found = await client.call_tool("search", {"keyword": "가상자산사업자", "scope": "precedents"})
            assert [item["path"] for item in found.structured_content["items"]] == [PRECEDENT_PATH]
    anyio.run(run)
