"""Smoke test: every subcommand's ``--help`` exits 0."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from legalize_cli import __version__
from legalize_cli.__main__ import app


@pytest.mark.parametrize(
    "argv",
    [
        ["--help"],
        ["laws", "--help"],
        ["laws", "list", "--help"],
        ["laws", "get", "--help"],
        ["laws", "as-of", "--help"],
        ["laws", "article", "--help"],
        ["laws", "diff", "--help"],
        ["laws", "supplements", "--help"],
        ["laws", "supplement", "--help"],
        ["laws", "search", "--help"],
        ["precedents", "--help"],
        ["precedents", "list", "--help"],
        ["precedents", "get", "--help"],
        ["admrules", "--help"],
        ["admrules", "list", "--help"],
        ["admrules", "get", "--help"],
        ["ordinances", "--help"],
        ["ordinances", "list", "--help"],
        ["ordinances", "get", "--help"],
        ["search", "--help"],
        ["cache", "--help"],
        ["cache", "info", "--help"],
        ["cache", "clear", "--help"],
        ["auth", "--help"],
        ["auth", "status", "--help"],
        ["mcp", "--help"],
    ],
)
def test_help_exits_zero(argv) -> None:
    runner = CliRunner()
    result = runner.invoke(app, argv)
    assert result.exit_code == 0, f"{argv} → {result.exit_code}\n{result.output}"


def test_readme_mentions_budget_and_current_uvx_commands() -> None:
    from pathlib import Path

    readme = (Path(__file__).parent.parent.parent / "README.md").read_text()
    assert "시간당 60회" in readme
    assert f"uvx --from 'legalize-cli=={__version__}' legalize laws list --json" in readme
    assert f"uvx --from 'legalize-cli[mcp]=={__version__}' legalize-mcp" in readme
