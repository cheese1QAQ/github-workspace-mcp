"""Tests for the `gw-mcp` shell CLI management commands."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from github_workspace_mcp.cli.main import app

runner = CliRunner()


def test_cli_init_repo_lifecycle_and_diagnostics(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    repos_file = tmp_path / "repos.yaml"

    # 1. Non-interactive init
    res_init = runner.invoke(
        app,
        [
            "init",
            "--non-interactive",
            "--env",
            str(env_file),
            "--repos",
            str(repos_file),
            "--public-url",
            "https://mcp.cheese.dev",
            "--allowed-user",
            "cheese1QAQ",
        ],
    )
    assert res_init.exit_code == 0, res_init.stdout
    assert env_file.exists()
    assert repos_file.exists()

    # 2. Add two repositories
    res_add1 = runner.invoke(
        app,
        [
            "repo",
            "add",
            "edge-mt-lab",
            "cheese1QAQ/edge-mt-lab",
            "--pages",
            "cloudflare_pages",
            "--preset-reading-notes",
            "--repos",
            str(repos_file),
            "--env",
            str(env_file),
        ],
    )
    assert res_add1.exit_code == 0, res_add1.stdout

    res_add2 = runner.invoke(
        app,
        [
            "repo",
            "add",
            "notes-site",
            "cheese1QAQ/notes-site",
            "--pages",
            "github_pages",
            "--repos",
            str(repos_file),
            "--env",
            str(env_file),
        ],
    )
    assert res_add2.exit_code == 0, res_add2.stdout

    # 3. List repos
    res_list = runner.invoke(app, ["repo", "list", "--repos", str(repos_file), "--env", str(env_file)])
    assert res_list.exit_code == 0
    assert "edge-mt-lab" in res_list.stdout
    assert "notes-site" in res_list.stdout

    # 4. Toggle preset
    res_preset = runner.invoke(
        app, ["repo", "set-preset", "notes-site", "--enable", "--repos", str(repos_file), "--env", str(env_file)]
    )
    assert res_preset.exit_code == 0

    # 5. Doctor & tunnel guide & service dry-run
    res_doc = runner.invoke(app, ["doctor", "--env", str(env_file)])
    assert res_doc.exit_code == 0
    assert "SAFE" in res_doc.stdout

    res_tunnel = runner.invoke(app, ["tunnel", "guide", "--env", str(env_file)])
    assert res_tunnel.exit_code == 0
    assert "mcp.cheese.dev" in res_tunnel.stdout

    res_svc = runner.invoke(app, ["service", "install", "--dry-run", "--env", str(env_file)])
    assert res_svc.exit_code == 0
    assert "ExecStart=" in res_svc.stdout

    # 6. Remove repo & clean
    res_rm = runner.invoke(
        app, ["repo", "remove", "notes-site", "--repos", str(repos_file), "--env", str(env_file)]
    )
    assert res_rm.exit_code == 0

    res_clean = runner.invoke(app, ["clean", "--env", str(env_file)])
    assert res_clean.exit_code == 0
