"""`gw-mcp` ergonomic CLI for configuring and operating github-workspace-mcp on a small VPS."""

from __future__ import annotations

import asyncio
import getpass
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import httpx
import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from github_workspace_mcp import __version__
from github_workspace_mcp.config.registry import (
    PagesConfig,
    PresetsConfig,
    ReadingNotesPresetConfig,
    RepoConfig,
    RepoRegistry,
)
from github_workspace_mcp.config.settings import LOCAL_BIND_HOSTS, Settings
from github_workspace_mcp.core.github_api import GitHubAPIError, GitHubClient
from github_workspace_mcp.server.app import run_cli_server
from github_workspace_mcp.storage.store import StateStore

app = typer.Typer(
    name="gw-mcp",
    help="Manage github-workspace-mcp repositories, OAuth config, systemd service, and VPS health.",
    no_args_is_help=True,
)
repo_app = typer.Typer(help="Manage repositories in repos.yaml.", no_args_is_help=True)
config_app = typer.Typer(help="Inspect and validate server configuration.", no_args_is_help=True)
service_app = typer.Typer(help="Install and control the systemd background service.", no_args_is_help=True)
tunnel_app = typer.Typer(help="Cloudflare Tunnel setup helpers (zero exposed ports).", no_args_is_help=True)

app.add_typer(repo_app, name="repo")
app.add_typer(config_app, name="config")
app.add_typer(service_app, name="service")
app.add_typer(tunnel_app, name="tunnel")

console = Console()


def _load_settings(env_file: Path | None = None) -> Settings:
    if env_file is not None:
        return Settings(_env_file=env_file)  # type: ignore[call-arg]
    return Settings()


def _load_or_empty_registry(path: Path) -> RepoRegistry:
    if path.exists():
        return RepoRegistry.load(path)
    return RepoRegistry()


def _build_pages_config(
    provider: Literal["cloudflare_pages", "github_pages", "none"],
    github_slug: str,
    pages_project: str | None,
) -> PagesConfig:
    owner, repo_name = github_slug.split("/", 1)
    project = pages_project or repo_name
    if provider == "cloudflare_pages":
        return PagesConfig(
            provider="cloudflare_pages",
            preview_url_template=f"https://{{branch_slug}}.{project}.pages.dev/{{path}}",
            published_url_template=f"https://{project}.pages.dev/{{path}}",
        )
    if provider == "github_pages":
        return PagesConfig(
            provider="github_pages",
            published_url_template=f"https://{owner}.github.io/{repo_name}/{{path}}",
        )
    return PagesConfig(provider="none")


# ----------------------------------------------------------------------
# Top-level commands: init, serve, doctor, clean, version
# ----------------------------------------------------------------------


@app.command()
def version() -> None:
    """Print github-workspace-mcp version."""
    console.print(f"github-workspace-mcp {__version__}")


@app.command()
def init(
    env_path: Path = typer.Option(Path(".env"), "--env", help="Path to write .env file."),
    repos_path: Path = typer.Option(Path("repos.yaml"), "--repos", help="Path to write repos.yaml."),
    non_interactive: bool = typer.Option(False, "--non-interactive", help="Use defaults without prompts."),
    public_url: str = typer.Option("https://mcp.example.com", "--public-url"),
    allowed_user: str = typer.Option("cheese1QAQ", "--allowed-user"),
    port: int = typer.Option(8080, "--port"),
) -> None:
    """Interactive setup wizard generating .env and repos.yaml safely bound to 127.0.0.1."""
    if not non_interactive:
        console.print(
            Panel.fit(
                "github-workspace-mcp Setup Wizard\n"
                "Server binds strictly to 127.0.0.1 (never exposes port 8080 directly).",
                title="gw-mcp init",
            )
        )
        public_url = typer.prompt("Public HTTPS URL (via Cloudflare Tunnel)", default=public_url).rstrip("/")
        port = typer.prompt("Local loopback port (127.0.0.1)", default=port, type=int)
        allowed_user = typer.prompt("Allowed GitHub username(s), comma-separated", default=allowed_user)
        oauth_client_id = typer.prompt("GitHub OAuth App Client ID", default="")
        oauth_client_secret = typer.prompt("GitHub OAuth App Client Secret", default="", hide_input=True)
        github_token = typer.prompt("Fine-grained GitHub PAT (Contents & PRs R/W)", default="", hide_input=True)
        add_initial = typer.confirm("Add an initial repository to repos.yaml now?", default=True)
    else:
        oauth_client_id = ""
        oauth_client_secret = ""
        github_token = ""
        add_initial = False

    session_secret = secrets.token_urlsafe(32)
    env_content = "\n".join(
        [
            "MCP_HOST=127.0.0.1",
            f"MCP_PORT={port}",
            "MCP_ALLOW_NON_LOCAL_BIND=false",
            f"MCP_PUBLIC_BASE_URL={public_url}",
            f"MCP_REPOS_CONFIG_PATH={repos_path}",
            "MCP_DATA_DIR=./data",
            "MCP_LOG_DIR=./logs",
            "MCP_DRAFT_QUOTA_MB=30",
            "MCP_DRAFT_TTL_HOURS=72",
            f"GITHUB_TOKEN={github_token}",
            "MCP_AUTH_MODE=github_oauth",
            f"GITHUB_OAUTH_CLIENT_ID={oauth_client_id}",
            f"GITHUB_OAUTH_CLIENT_SECRET={oauth_client_secret}",
            f"ALLOWED_GITHUB_USERS={allowed_user}",
            f"MCP_SESSION_SECRET={session_secret}",
            "MCP_ACCESS_TOKEN_TTL_SECONDS=3600",
            "MCP_REFRESH_TOKEN_TTL_SECONDS=2592000",
            "",
        ]
    )
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(env_content, encoding="utf-8")
    env_path.chmod(0o600)
    console.print(f"[green]Wrote {env_path} (chmod 600).[/green]")

    registry = _load_or_empty_registry(repos_path)
    if add_initial and not non_interactive:
        alias = typer.prompt("Repository alias", default="edge-mt-lab")
        gh_slug = typer.prompt("GitHub owner/repo", default="cheese1QAQ/edge-mt-lab")
        desc = typer.prompt("Short description", default="Research notes and experiments")
        pages_choice = typer.prompt(
            "Static pages provider (cloudflare_pages / github_pages / none)",
            default="cloudflare_pages",
        )
        provider: Literal["cloudflare_pages", "github_pages", "none"] = (
            pages_choice
            if pages_choice in {"cloudflare_pages", "github_pages", "none"}
            else "none"
        )
        enable_notes = typer.confirm("Enable reading_notes preset?", default=True)
        cfg = RepoConfig(
            github=gh_slug,
            description=desc,
            pages=_build_pages_config(provider, gh_slug, None),
            presets=PresetsConfig(
                reading_notes=ReadingNotesPresetConfig(enabled=True) if enable_notes else None
            ),
        )
        registry.add(alias, cfg)

    registry.save(repos_path)
    console.print(f"[green]Saved repository registry at {repos_path}.[/green]")
    console.print(
        f"\n[bold]Next steps:[/bold]\n"
        f"  1. Set GitHub OAuth App callback URL to: [cyan]{public_url}/oauth/github/callback[/cyan]\n"
        f"  2. Run [cyan]gw-mcp tunnel guide[/cyan] to wire Cloudflare Tunnel to 127.0.0.1:{port}\n"
        f"  3. Run [cyan]gw-mcp config check[/cyan] and [cyan]gw-mcp doctor[/cyan]"
    )


@app.command()
def serve() -> None:
    """Start the Streamable HTTP MCP server in the foreground."""
    run_cli_server()


@app.command()
def doctor(
    env_file: Path | None = typer.Option(None, "--env", help="Optional .env file path."),
    check_health_endpoint: bool = typer.Option(
        False, "--ping", help="Also probe local http://127.0.0.1:<port>/health."
    ),
) -> None:
    """Run VPS health diagnostics: disk free space, loopback binding, storage usage, and config."""
    settings = _load_settings(env_file)
    table = Table(title="gw-mcp doctor")
    table.add_column("Check", style="bold")
    table.add_column("Status")
    table.add_column("Details")

    # 1. Disk space check (critical for 10GB VPS)
    disk = shutil.disk_usage(settings.mcp_data_dir if settings.mcp_data_dir.exists() else Path("."))
    free_gb = disk.free / (1024**3)
    total_gb = disk.total / (1024**3)
    disk_status = "[green]OK[/green]" if free_gb >= 1.0 else "[red]LOW[/red]"
    table.add_row("VPS Disk Space", disk_status, f"{free_gb:.2f} GB free / {total_gb:.2f} GB total")

    # 2. Network bind check
    if settings.mcp_host in LOCAL_BIND_HOSTS:
        table.add_row("Network Binding", "[green]SAFE[/green]", f"{settings.mcp_host}:{settings.mcp_port} (loopback only)")
    else:
        table.add_row("Network Binding", "[yellow]WARN[/yellow]", f"Non-local host {settings.mcp_host}:{settings.mcp_port}")

    # 3. Auth configuration check
    try:
        settings.validate_auth_config()
        table.add_row(
            "Auth Config",
            "[green]OK[/green]",
            f"mode={settings.mcp_auth_mode}, allowed_users={sorted(settings.allowed_users_set) or ['(bearer)']}",
        )
    except ValueError as exc:
        table.add_row("Auth Config", "[red]FAIL[/red]", str(exc))

    # 4. Repos registry
    if settings.mcp_repos_config_path.exists():
        try:
            reg = RepoRegistry.load(settings.mcp_repos_config_path)
            table.add_row("Repos Registry", "[green]OK[/green]", f"{len(reg)} repo(s) in {settings.mcp_repos_config_path}")
        except Exception as exc:
            table.add_row("Repos Registry", "[red]FAIL[/red]", str(exc))
    else:
        table.add_row("Repos Registry", "[yellow]MISSING[/yellow]", str(settings.mcp_repos_config_path))

    # 5. SQLite storage footprint
    if settings.db_path.exists():
        store = StateStore(settings.db_path, draft_quota_bytes=settings.draft_quota_bytes)
        stats = store.stats()
        store.close()
        table.add_row(
            "SQLite Store",
            "[green]OK[/green]",
            f"db={stats.db_file_bytes / 1024:.1f} KB, drafts={stats.draft_count} ({stats.draft_bytes / 1024:.1f} KB / {settings.mcp_draft_quota_mb} MB), clients={stats.oauth_clients}",
        )
    else:
        table.add_row("SQLite Store", "[cyan]EMPTY[/cyan]", f"Not created yet ({settings.db_path})")

    # 6. Optional local /health ping
    if check_health_endpoint:
        url = f"http://{settings.mcp_host}:{settings.mcp_port}/health"
        try:
            resp = httpx.get(url, timeout=3.0)
            status_txt = "[green]UP[/green]" if resp.status_code == 200 else f"[red]{resp.status_code}[/red]"
            table.add_row("Local /health", status_txt, resp.text[:120])
        except Exception as exc:
            table.add_row("Local /health", "[red]DOWN[/red]", str(exc))

    console.print(table)


@app.command()
def clean(
    env_file: Path | None = typer.Option(None, "--env"),
    all_drafts: bool = typer.Option(False, "--all-drafts", help="Also wipe ALL staged drafts regardless of TTL."),
) -> None:
    """Clean expired drafts, OAuth tokens, and VACUUM SQLite to keep VPS disk minimal."""
    settings = _load_settings(env_file)
    if not settings.db_path.exists():
        console.print("[yellow]No SQLite database found; nothing to clean.[/yellow]")
        return

    store = StateStore(settings.db_path, draft_quota_bytes=settings.draft_quota_bytes)
    before = store.stats().db_file_bytes
    wiped_drafts = 0
    if all_drafts and settings.mcp_repos_config_path.exists():
        for repo in RepoRegistry.load(settings.mcp_repos_config_path).list_all():
            wiped_drafts += store.clear_repo_state(repo.alias)
    summary = store.cleanup_expired(draft_ttl_hours=settings.mcp_draft_ttl_hours)
    after = store.stats().db_file_bytes
    store.close()

    console.print(
        f"[green]Cleanup complete:[/green] {summary}, force_wiped_drafts={wiped_drafts}, "
        f"db_size: {before / 1024:.1f} KB -> {after / 1024:.1f} KB"
    )


# ----------------------------------------------------------------------
# `gw-mcp repo ...`
# ----------------------------------------------------------------------


@repo_app.command("list")
def repo_list(
    repos_path: Path | None = typer.Option(None, "--repos", help="Override repos.yaml path."),
    env_file: Path | None = typer.Option(None, "--env"),
) -> None:
    """List all configured repositories."""
    settings = _load_settings(env_file)
    path = repos_path or settings.mcp_repos_config_path
    registry = RepoRegistry.load(path)

    table = Table(title=f"Configured Repositories ({path})")
    table.add_column("Alias", style="cyan bold")
    table.add_column("GitHub")
    table.add_column("Default")
    table.add_column("Pages")
    table.add_column("Reading Notes")
    table.add_column("Description")

    for cfg in registry.list_all():
        table.add_row(
            cfg.alias,
            cfg.github,
            cfg.default_branch,
            cfg.pages.provider,
            "enabled" if cfg.reading_notes_preset else "-",
            cfg.description[:45],
        )
    console.print(table)


@repo_app.command("add")
def repo_add(
    alias: str = typer.Argument(..., help="Short alias used in MCP tool calls (e.g. edge-mt-lab)."),
    github: str = typer.Argument(..., help="GitHub repository in owner/repo format."),
    description: str = typer.Option("", "--description", "-d"),
    default_branch: str = typer.Option("main", "--default-branch"),
    pages: Literal["cloudflare_pages", "github_pages", "none"] = typer.Option(
        "cloudflare_pages", "--pages"
    ),
    pages_project: str | None = typer.Option(None, "--pages-project"),
    preset_reading_notes: bool = typer.Option(False, "--preset-reading-notes"),
    repos_path: Path | None = typer.Option(None, "--repos"),
    env_file: Path | None = typer.Option(None, "--env"),
) -> None:
    """Add or update a repository in repos.yaml."""
    settings = _load_settings(env_file)
    path = repos_path or settings.mcp_repos_config_path
    registry = _load_or_empty_registry(path)

    cfg = RepoConfig(
        github=github,
        description=description,
        default_branch=default_branch,
        protected_branches=[default_branch],
        pages=_build_pages_config(pages, github, pages_project),
        presets=PresetsConfig(
            reading_notes=ReadingNotesPresetConfig(enabled=True) if preset_reading_notes else None
        ),
    )
    registry.add(alias, cfg)
    registry.save(path)
    console.print(f"[green]Saved repository '{alias}' ({github}) to {path}.[/green]")


@repo_app.command("remove")
def repo_remove(
    alias: str = typer.Argument(..., help="Alias of the repository to remove."),
    keep_drafts: bool = typer.Option(False, "--keep-drafts"),
    repos_path: Path | None = typer.Option(None, "--repos"),
    env_file: Path | None = typer.Option(None, "--env"),
) -> None:
    """Remove a repository from repos.yaml and clear its local drafts."""
    settings = _load_settings(env_file)
    path = repos_path or settings.mcp_repos_config_path
    registry = RepoRegistry.load(path)
    if not registry.remove(alias):
        console.print(f"[red]Repository '{alias}' not found in {path}.[/red]")
        raise typer.Exit(code=1)
    registry.save(path)
    if not keep_drafts and settings.db_path.exists():
        store = StateStore(settings.db_path, draft_quota_bytes=settings.draft_quota_bytes)
        removed = store.clear_repo_state(alias)
        store.close()
        console.print(f"[green]Removed '{alias}' and cleared {removed} staged draft(s).[/green]")
    else:
        console.print(f"[green]Removed '{alias}' from {path}.[/green]")


@repo_app.command("set-preset")
def repo_set_preset(
    alias: str = typer.Argument(...),
    enable: bool = typer.Option(True, "--enable/--disable"),
    repos_path: Path | None = typer.Option(None, "--repos"),
    env_file: Path | None = typer.Option(None, "--env"),
) -> None:
    """Enable or disable the reading_notes preset for a repository."""
    settings = _load_settings(env_file)
    path = repos_path or settings.mcp_repos_config_path
    registry = RepoRegistry.load(path)
    cfg = registry.get(alias)
    updated = cfg.model_copy(
        update={
            "presets": PresetsConfig(
                reading_notes=ReadingNotesPresetConfig(enabled=enable) if enable else None
            )
        }
    )
    registry.add(alias, updated)
    registry.save(path)
    state_label = "enabled" if enable else "disabled"
    console.print(f"[green]reading_notes preset {state_label} for '{alias}'.[/green]")


# ----------------------------------------------------------------------
# `gw-mcp config ...`
# ----------------------------------------------------------------------


@config_app.command("check")
def config_check(
    env_file: Path | None = typer.Option(None, "--env"),
    offline: bool = typer.Option(False, "--offline", help="Skip live GitHub API token check."),
) -> None:
    """Validate .env, repos.yaml, and optionally test GitHub PAT access to every repo."""
    settings = _load_settings(env_file)
    try:
        settings.validate_network_binding()
        settings.validate_auth_config()
        registry = RepoRegistry.load(settings.mcp_repos_config_path)
    except Exception as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(
        f"[green]Local config OK[/green]: host={settings.mcp_host}:{settings.mcp_port}, "
        f"auth={settings.mcp_auth_mode}, repos={len(registry)}"
    )

    if offline:
        return

    if not settings.github_token:
        console.print("[red]GITHUB_TOKEN is empty; cannot verify GitHub API access.[/red]")
        raise typer.Exit(code=1)

    async def _verify_live() -> None:
        gh = GitHubClient(settings.github_token)
        try:
            user = await gh.get_authenticated_user()
            console.print(f"[green]GitHub Token valid for user:[/green] {user.get('login')}")
            for repo in registry.list_all():
                info = await gh.get_repo(repo.owner, repo.name)
                perms = info.get("permissions") or {}
                console.print(
                    f"  - [cyan]{repo.alias}[/cyan] ({repo.github}): "
                    f"default={info.get('default_branch')}, push={perms.get('push')}"
                )
        finally:
            await gh.aclose()

    try:
        asyncio.run(_verify_live())
    except GitHubAPIError as exc:
        console.print(f"[red]GitHub API verification failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc


# ----------------------------------------------------------------------
# `gw-mcp service ...`
# ----------------------------------------------------------------------


@service_app.command("install")
def service_install(
    service_name: str = typer.Option("github-workspace-mcp", "--name"),
    user: str | None = typer.Option(None, "--user"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print systemd unit instead of writing."),
    env_file: Path | None = typer.Option(None, "--env"),
) -> None:
    """Generate (or install) the systemd unit file."""
    settings = _load_settings(env_file)
    workdir = Path.cwd().resolve()
    env_abs = (env_file or Path(".env")).resolve()
    data_abs = settings.mcp_data_dir.resolve()
    log_abs = settings.mcp_log_dir.resolve()
    uv_bin = shutil.which("uv") or "/usr/local/bin/uv"
    run_user = user or getpass.getuser()

    template_path = workdir / "deploy" / "github-workspace-mcp.service.template"
    if template_path.exists():
        raw = template_path.read_text(encoding="utf-8")
    else:
        raw = (
            "[Unit]\nDescription=github-workspace-mcp\nAfter=network-online.target\n\n"
            "[Service]\nType=simple\nUser=__USER__\nWorkingDirectory=__WORKDIR__\n"
            "EnvironmentFile=__ENV_FILE__\nExecStart=__UV_BIN__ run --frozen github-workspace-mcp\n"
            "Restart=on-failure\n\n[Install]\nWantedBy=multi-user.target\n"
        )

    rendered = (
        raw.replace("__USER__", run_user)
        .replace("__WORKDIR__", str(workdir))
        .replace("__ENV_FILE__", str(env_abs))
        .replace("__UV_BIN__", uv_bin)
        .replace("__DATA_DIR__", str(data_abs))
        .replace("__LOG_DIR__", str(log_abs))
    )

    if dry_run:
        console.print(Panel(rendered, title=f"/etc/systemd/system/{service_name}.service"))
        return

    target = Path(f"/etc/systemd/system/{service_name}.service")
    data_abs.mkdir(parents=True, exist_ok=True)
    log_abs.mkdir(parents=True, exist_ok=True)
    try:
        target.write_text(rendered, encoding="utf-8")
        subprocess.run(["systemctl", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "enable", service_name], check=True)
        console.print(f"[green]Installed and enabled {target}.[/green]")
    except PermissionError:
        console.print(
            "[yellow]Need root privileges to write /etc/systemd/system/. "
            "Re-run with sudo or use --dry-run to inspect the unit file.[/yellow]"
        )
        raise typer.Exit(code=1) from None


def _systemctl(action: str, service_name: str) -> None:
    cmd = ["systemctl", action, service_name]
    result = subprocess.run(cmd, check=False)
    if result.returncode != 0:
        raise typer.Exit(code=result.returncode)


@service_app.command("start")
def service_start(name: str = typer.Option("github-workspace-mcp", "--name")) -> None:
    """Start the systemd service."""
    _systemctl("start", name)


@service_app.command("stop")
def service_stop(name: str = typer.Option("github-workspace-mcp", "--name")) -> None:
    """Stop the systemd service."""
    _systemctl("stop", name)


@service_app.command("restart")
def service_restart(name: str = typer.Option("github-workspace-mcp", "--name")) -> None:
    """Restart the systemd service."""
    _systemctl("restart", name)


@service_app.command("status")
def service_status(name: str = typer.Option("github-workspace-mcp", "--name")) -> None:
    """Show systemd service status."""
    _systemctl("status", name)


@service_app.command("logs")
def service_logs(
    name: str = typer.Option("github-workspace-mcp", "--name"),
    lines: int = typer.Option(50, "--lines", "-n"),
) -> None:
    """Tail recent journald logs for the service."""
    result = subprocess.run(["journalctl", "-u", name, "-n", str(lines), "--no-pager"], check=False)
    if result.returncode != 0:
        raise typer.Exit(code=result.returncode)


# ----------------------------------------------------------------------
# `gw-mcp tunnel ...`
# ----------------------------------------------------------------------


@tunnel_app.command("guide")
def tunnel_guide(env_file: Path | None = typer.Option(None, "--env")) -> None:
    """Print ready-to-use Cloudflare Tunnel setup instructions for zero exposed ports."""
    settings = _load_settings(env_file)
    host = urlparse(settings.mcp_public_base_url).hostname or "mcp.example.com"
    port = settings.mcp_port
    snippet = (
        f"tunnel: <TUNNEL_UUID>\n"
        f"credentials-file: ~/.cloudflared/<TUNNEL_UUID>.json\n\n"
        f"ingress:\n"
        f"  - hostname: {host}\n"
        f"    service: http://127.0.0.1:{port}\n"
        f"  - service: http_status:404\n"
    )
    console.print(
        Panel(
            f"[bold]1. Login & create tunnel[/bold]\n"
            f"  cloudflared tunnel login\n"
            f"  cloudflared tunnel create github-workspace-mcp\n"
            f"  cloudflared tunnel route dns github-workspace-mcp {host}\n\n"
            f"[bold]2. Save ~/.cloudflared/config.yml[/bold]\n{snippet}\n"
            f"[bold]3. GitHub OAuth App Callback URL[/bold]\n"
            f"  {settings.mcp_public_base_url}/oauth/github/callback\n\n"
            f"[bold]4. MCP Endpoint URL (for Gemini Connected Apps)[/bold]\n"
            f"  {settings.mcp_public_base_url}/mcp",
            title="Cloudflare Tunnel Zero-Port Deployment Guide",
        )
    )
