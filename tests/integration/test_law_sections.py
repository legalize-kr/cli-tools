from __future__ import annotations

import json
from pathlib import Path

import anyio
import httpx
import jsonschema
from mcp import Client
from typer.testing import CliRunner

from legalize_cli.__main__ import app
from legalize_cli.http import GitHubClient
from legalize_cli.mcp.server import build_server
from legalize_cli.services.context import ServiceContext

from ..conftest import GitRepo, LAW_PATH, law_text

SCHEMAS = Path(__file__).resolve().parents[2] / "schemas" / "mcp-v2"
BODY = law_text("2024-01-01", "2024-06-01", "제43조의3 제43조의30") + """##### 제43조의2 (공개)
제43조제2항
##### 제107조 (벌칙)
제43조, 제44조 또는 제43조를 위반한 자
## 부칙

부칙 <제1호,2020.1.1>
제2조부터 제11조까지 생략

부칙(다른 법률) <제1호,2020.1.1>
제1조 (시행일) 제43조, 제44조
부칙 제12조제2항을 삭제한다.
제2조부터 제5조까지 생략
제6조(다른 법률의 개정) 다른 법 제7조를 다음과 같이 한다.
제7조(인용문) 내용

부칙 <제2호,2020.1.1>
① 이 법은 공포한 날부터 시행한다.
"""
ARGS = {"law_name": LAW_PATH, "date": "2024-03-01"}


def github_client(body=BODY, ref="a" * 40):
    def handler(request):
        if request.url.path.endswith("/commits"):
            assert request.url.params["path"] == LAW_PATH
            stamp = {"date": "2024-01-01T00:00:00Z"}
            return httpx.Response(200, json=[{"sha": ref, "commit": {"author": stamp, "committer": stamp}}])
        assert "/contents/" in request.url.path and request.url.params["ref"] == ref
        return httpx.Response(200, text=body)

    return GitHubClient(token=None, token_source="none", transport=httpx.MockTransport(handler))


async def call(client, name, **kwargs):
    result = await client.call_tool(name, {**ARGS, **kwargs})
    assert not result.is_error, result.content
    data = result.structured_content
    assert json.loads(result.content[0].text) == data
    jsonschema.validate(data, json.loads((SCHEMAS / f"{name}.json").read_text()))
    return data


async def error(client, name, code, **kwargs):
    result = await client.call_tool(name, {**ARGS, **kwargs})
    assert result.is_error
    detail = json.loads(result.content[0].text)["error"]
    assert detail["code"] == code
    return detail["message"]


def test_supplement_selection_and_search(monkeypatch, tmp_path):
    repo = GitRepo(tmp_path / "legalize-kr")
    old = repo.commit({LAW_PATH: law_text("2020-01-01", "2020-01-01", "이전")}, date="2020-01-01T00:00:00Z")
    new = repo.commit({LAW_PATH: BODY}, date="2024-01-01T00:00:00Z")
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(tmp_path))
    monkeypatch.setattr("legalize_cli.services.context.DEFAULT_CACHE_DIR", tmp_path / "cache")

    async def run():
        async with Client(build_server()) as client:
            first = await call(client, "laws_supplements", supplement_date="2020-01-01", limit=1)
            assert first["source"]["ref"] == new
            assert "NOT_YET_EFFECTIVE" in [w["code"] for w in first["warnings"]]
            assert first["items"][0]["preview"].startswith("제2조부터")
            second = await call(client, "laws_supplements", supplement_date="2020-01-01",
                                limit=1, cursor=first["next_cursor"])
            block = second["items"][0]
            assert block["title"] == "다른 법률"
            by_date = await call(client, "laws_supplement", supplement_date="2020-01-01")
            assert [item["supplement_no"] for item in by_date["candidates"]] == ["1", "1", "2"]
            pair = dict(supplement_no="1", supplement_date="2020-01-01")
            await error(client, "laws_supplement", "INVALID_INPUT", block_id=block["block_id"], **pair)
            candidates = await call(client, "laws_supplement", **pair, article_no="1")
            assert candidates["content"] is None
            assert candidates["candidates"] == first["items"] + second["items"]
            selected = await call(client, "laws_supplement", block_id=block["block_id"], article_no="1")
            assert selected["content"].strip() == "제1조 (시행일) 제43조, 제44조\n부칙 제12조제2항을 삭제한다."
            unnumbered = await call(client, "laws_supplement", **{**pair, "supplement_no": "2"})
            assert "①" in unnumbered["content"]
            for number in ["2", "7"]:
                await error(client, "laws_supplement", "ARTICLE_NOT_FOUND", block_id=block["block_id"], article_no=number)
            assert "laws_supplements" in await error(client, "laws_article", "INVALID_INPUT", article_no="부칙 제1조")
            earlier = await call(client, "laws_supplements", semantic="시행일자")
            assert earlier["source"]["ref"] == old and earlier["items"] == []
            await error(client, "laws_supplement", "INVALID_INPUT", block_id=block["block_id"], semantic="시행일자")
            await error(client, "laws_supplements", "INVALID_INPUT", cursor=first["next_cursor"])
            await error(client, "laws_supplements", "INVALID_INPUT", cursor=first["next_cursor"],
                        supplement_date="2020-01-01", limit=1, semantic="시행일자")
            await error(client, "laws_supplement", "INVALID_INPUT", article_no="1")
            await error(client, "laws_supplements", "INVALID_INPUT", supplement_date="2020-02-31")
            await error(client, "laws_search", "INVALID_INPUT", keyword="제43조를", match="article_no")
            args = dict(keyword="제43조", match="article_no", limit=2)
            page = await call(client, "laws_search", **args)
            assert [i["article_no"] for i in page["items"]] == ["제43조의2", "제107조"]
            more = await call(client, "laws_search", **args, cursor=page["next_cursor"])
            assert more["next_cursor"] is None
            same, supp = more["items"]
            assert same["line"] == page["items"][1]["line"] and same["column"] > page["items"][1]["column"]
            assert supp["section"] == "supplement" and supp["article_no"] == "제1조"
            assert supp["block_id"] == block["block_id"]
            assert BODY.splitlines()[supp["line"] - 1] == supp["excerpt"]
            assert not (await call(client, "laws_search", keyword="법령MST"))["items"]
            branch = await call(client, "laws_search", keyword="43-3", match="article_no")
            assert len(branch["items"]) == 1
            invalid = CliRunner().invoke(app, ["laws", "article", LAW_PATH, "부칙 제1조", "--json"])
            assert invalid.exit_code == 2 and "laws supplements" in invalid.output

            for command, args, result in [
                ("supplements", ["--supplement-date", "2020-01-01", "--limit", "1"], first),
                ("supplement", ["--block-id", block["block_id"], "--article-no", "1"], selected),
                ("search", ["제43조", "--match", "article_no", "--limit", "2"], page),
            ]:
                cli = CliRunner().invoke(app, ["laws", command, LAW_PATH, *args, "--date", ARGS["date"],
                                              "--json", "--offline", "--no-cache"])
                assert cli.exit_code == 0, cli.output
                data = json.loads(cli.output)
                assert data["schema_version"] == "1.0"
                assert data["resolved_commit_sha"] == result["source"]["ref"]
                assert data["path"] == result["source"]["path"]
                assert data["resolved_version_date"] == result["version"]["resolved_version_date"]
                for key in result.keys() - {"schema_version", "source", "version"}:
                    assert data[key] == result[key]

    anyio.run(run)


def test_github_and_local_return_same_locations(tmp_path, monkeypatch):
    repo = GitRepo(tmp_path / "legalize-kr")
    ref = repo.commit({LAW_PATH: BODY}, date="2024-01-01T00:00:00Z")
    monkeypatch.setenv("LEGALIZE_LOCAL_ROOT", str(tmp_path))
    monkeypatch.setattr("legalize_cli.services.context.DEFAULT_CACHE_DIR", tmp_path / "cache")

    def factory():
        return ServiceContext(github_client(body=BODY, ref=ref), None)

    async def run():
        async with Client(build_server(factory)) as github, Client(build_server()) as local:
            for tool, arguments in [
                ("laws_supplements", {"supplement_no": "1"}),
                ("laws_supplement", {"supplement_date": "2020-01-01", "supplement_no": "2"}),
                ("laws_search", {"keyword": "제43조, 제44조"}),
            ]:
                remote = await call(github, tool, **arguments)
                clone = await call(local, tool, **arguments)
                assert remote["source"] == clone["source"]
                assert remote.get("items") == clone.get("items")
                assert remote.get("content") == clone.get("content")
                assert remote.get("block") == clone.get("block")
                if tool == "laws_search":
                    assert [hit["section"] for hit in remote["items"]] == ["main", "supplement"]
            await error(github, "laws_supplement", "NOT_FOUND", supplement_no="777")
            await error(github, "laws_search", "INVALID_INPUT", keyword="제1조", limit=True)
            await error(github, "laws_search", "INVALID_INPUT", keyword="제1조", cursor="invalid")

    anyio.run(run)


def test_oversized_supplement_reassembles_exactly():
    block = "부칙 <제3호,2024.1.1>\n제1조(시행일)\n" + ("큰줄\\\"😀" * 30000) + "\n다음 줄\n"

    def factory():
        return ServiceContext(github_client(body=BODY + block), None)

    async def run():
        async with Client(build_server(factory)) as client:
            await error(client, "laws_get", "RESPONSE_TOO_LARGE")
            args = dict(supplement_date="2024-01-01", supplement_no="3")
            page = await call(client, "laws_supplement", **args)
            assert page["next_cursor"]
            await error(client, "laws_supplement", "INVALID_INPUT", **args,
                        cursor=page["next_cursor"], article_no="1")
            parts = [page["content"]]
            while page["next_cursor"]:
                page = await call(client, "laws_supplement", **args, cursor=page["next_cursor"])
                assert page["content"]
                parts.append(page["content"])
            assert "".join(parts) == block

    anyio.run(run)
