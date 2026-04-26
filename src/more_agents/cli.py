from __future__ import annotations

import asyncio
import json
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, TypeVar

import typer
from rich.console import Console

from more_agents.config import load_config, load_env_files
from more_agents.git_service import GitService, RepositoryError
from more_agents.github import GitHubService
from more_agents.models import ProjectGoal
from more_agents.orchestrator import Orchestrator
from more_agents.webhook_server import serve_webhooks

app = typer.Typer(help="Coordinate many coding agents across git worktrees.")
T = TypeVar("T")


def _echo_info(message: str) -> None:
    typer.secho(message, fg=typer.colors.BLUE)


def _echo_success(message: str) -> None:
    typer.secho(message, fg=typer.colors.GREEN, bold=True)


def _echo_warning(message: str) -> None:
    typer.secho(message, fg=typer.colors.YELLOW, bold=True)


def _echo_error(message: str) -> None:
    typer.secho(message, fg=typer.colors.RED, bold=True)


def _progress_color(message: str) -> tuple[str, bool]:
    lower = message.lower()
    if "completed=false" in lower:
        return typer.colors.RED, True
    if "completed=true" in lower:
        return typer.colors.GREEN, True
    if any(term in lower for term in ("failed", "failure", "error", "blocked", "conflict")):
        return typer.colors.RED, True
    if any(term in lower for term in ("skipping pr", "no successful")):
        return typer.colors.YELLOW, True
    if any(term in lower for term in ("completed", "agent done", "pushed", "recorded pr")):
        return typer.colors.GREEN, False
    if any(term in lower for term in ("launching", "agent start", "starting")):
        return typer.colors.CYAN, False
    if any(term in lower for term in ("planned", "assigned")):
        return typer.colors.BLUE, False
    if "consolidation" in lower:
        return typer.colors.MAGENTA, False
    return typer.colors.WHITE, False


def _echo_progress(message: str) -> None:
    prefix = typer.style("[more-agents]", fg=typer.colors.BRIGHT_BLACK)
    color, bold = _progress_color(message)
    typer.echo(f"{prefix} {typer.style(message, fg=color, bold=bold)}")


def _echo_run_result(run_id: str, completed: bool) -> None:
    if completed:
        _echo_success(f"Run {run_id} completed=True")
    else:
        _echo_error(f"Run {run_id} completed=False")


def _status_message(message: str) -> str:
    lower = message.lower()
    if lower.startswith("agent start"):
        return f"[cyan]Working: {message}"
    if lower.startswith("agent done") and "failed" in lower:
        return f"[red]Agent failed: {message}"
    if lower.startswith("agent done"):
        return f"[green]Agent completed: {message}"
    if lower.startswith("launching"):
        return f"[cyan]{message}"
    if lower.startswith("planned"):
        return f"[blue]{message}"
    if lower.startswith("assigned"):
        return f"[blue]{message}"
    if "consolidation" in lower:
        return f"[magenta]{message}"
    if any(term in lower for term in ("failed", "blocked", "conflict", "error")):
        return f"[red]{message}"
    if "skipping" in lower:
        return f"[yellow]{message}"
    return f"[cyan]{message}"


def _with_spinner(
    initial_message: str,
    action: Callable[[Callable[[str], None]], T],
) -> T:
    console = Console()
    if not console.is_terminal:
        return action(_echo_progress)

    with console.status(_status_message(initial_message), spinner="dots") as status:

        def progress(message: str) -> None:
            status.update(_status_message(message))
            _echo_progress(message)

        return action(progress)


@app.command()
def run(
    idea: Annotated[str, typer.Option("--idea", "-i", help="Project idea or plan to build.")],
    repo: Annotated[str | None, typer.Option("--repo", help="GitHub repo as owner/name.")] = None,
    max_agents: Annotated[int | None, typer.Option("--max-agents", min=1, max=10)] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Use mock providers and skip GitHub writes."),
    ] = False,
    root: Annotated[Path | None, typer.Option("--root", help="Repository root.")] = None,
) -> None:
    if root is None and repo and not dry_run:
        raise typer.BadParameter(
            "Pass --root for non-dry-run repo work so the harness does not modify itself."
        )
    root = (root or Path(".")).resolve()
    try:
        repository_status = GitService(root).ensure_repository(idea=idea)
    except RepositoryError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if repository_status == "created":
        _echo_success(f"Created git repository at {root}")
    elif repository_status == "initialized":
        _echo_success(f"Initialized git repository at {root}")

    loaded_env_files = load_env_files(Path.cwd(), root)
    for env_file in loaded_env_files:
        _echo_info(f"Loaded environment from {env_file}")

    config = load_config(root)
    if max_agents is not None:
        config.max_agents = max_agents
    if repo and not dry_run:
        _ensure_github_remote(root, repo, config.github_token_env)
    goal = ProjectGoal(idea=idea, repo=repo)
    _echo_info(f"Starting MORE AGENTS with max_agents={config.max_agents} dry_run={dry_run}")

    def execute(progress: Callable[[str], None]):
        orchestrator = Orchestrator(
            root,
            config,
            progress=progress,
        )
        return asyncio.run(
            orchestrator.run(
                goal,
                dry_run=dry_run,
            )
        )

    state = _with_spinner("Preparing MORE AGENTS run", execute)
    _echo_run_result(state.run_id, state.completed)
    _echo_info(f"State: {root / '.more-agents' / 'runs' / state.run_id / 'state.json'}")


@app.command()
def status(
    run_id: Annotated[str, typer.Option("--run-id")],
    root: Annotated[Path, typer.Option("--root", help="Repository root.")] = Path("."),
) -> None:
    root = root.resolve()
    path = root / ".more-agents" / "runs" / run_id / "state.json"
    if not path.exists():
        raise typer.BadParameter(f"Run not found: {run_id}")
    data = json.loads(path.read_text(encoding="utf-8"))
    typer.secho(f"Run {data['run_id']}", fg=typer.colors.BLUE, bold=True)
    if data["completed"]:
        _echo_success("Completed: True")
    else:
        _echo_error("Completed: False")
    typer.echo(f"Phase: {data.get('phase', 'unknown')}")
    if "checklist" in data:
        checklist = data["checklist"]
        typer.echo(f"Repository: {data.get('repo', 'unknown')}")
        typer.echo(f"Pull request: #{checklist['pr_number']} {checklist['title']}")
        typer.echo(f"Status: {checklist['status']}")
        if checklist.get("blocked_reason"):
            typer.echo(f"Blocked: {checklist['blocked_reason']}")
        if data.get("checklist_path"):
            typer.echo(f"Merge checklist: {data['checklist_path']}")
        return
    typer.echo(f"Iteration: {data.get('iteration', 1)}")
    typer.echo(f"Work packages: {len(data['work_packages'])}")
    typer.echo(f"Results: {len(data['results'])}")
    completed_tasks = len(data.get("completed_task_ids", []))
    blocked_tasks = len(data.get("blocked_task_ids", []))
    active_tasks = max(0, len(data.get("assignments", [])) - len(data["results"]))
    typer.echo(f"Active tasks: {active_tasks}")
    typer.echo(f"Completed tasks: {completed_tasks}")
    typer.echo(f"Blocked tasks: {blocked_tasks}")
    typer.echo(f"PRs: {len(data['pull_requests'])}")
    for pr in data.get("pull_requests", []):
        location = pr.get("url") or pr["branch"]
        remote = "remote-merged" if pr.get("remote_merge_succeeded") else "remote-open"
        local = "local-integrated" if pr.get("local_integration_succeeded") else "local-pending"
        typer.echo(f"  - {location} ({local}, {remote})")
        if pr.get("blocked_reason"):
            typer.echo(f"    blocked: {pr['blocked_reason']}")
    metadata = data.get("metadata", {})
    if metadata.get("final_report_path"):
        typer.echo(f"Final report: {metadata['final_report_path']}")
    if metadata.get("checklist_path"):
        typer.echo(f"Merge checklist: {metadata['checklist_path']}")
    if metadata.get("consolidated_changed_files"):
        typer.echo(f"Consolidated changed files: {metadata['consolidated_changed_files']}")
    typer.echo(f"Logs: {root / '.more-agents' / 'runs' / run_id / 'logs'}")


@app.command("webhook-server")
def webhook_server(
    root: Annotated[Path | None, typer.Option("--root", help="MORE AGENTS state root.")] = None,
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", min=1, max=65535)] = 8080,
) -> None:
    root = _prepare_webhook_root(root)
    load_env_files(Path.cwd(), root)
    config = load_config(root)
    _echo_info(f"Using webhook state root: {root}")
    _echo_info(f"Starting GitHub App webhook server on http://{host}:{port}/webhook")
    serve_webhooks(root, config, host, port)


@app.command()
def resume(
    run_id: Annotated[str, typer.Option("--run-id")],
    root: Annotated[Path, typer.Option("--root", help="Repository root.")] = Path("."),
) -> None:
    root = root.resolve()
    path = root / ".more-agents" / "runs" / run_id / "state.json"
    if not path.exists():
        raise typer.BadParameter(f"Run not found: {run_id}")
    load_env_files(Path.cwd(), root)
    config = load_config(root)

    def execute(progress: Callable[[str], None]):
        orchestrator = Orchestrator(
            root,
            config,
            progress=progress,
        )
        return asyncio.run(orchestrator.resume(run_id))

    state = _with_spinner(f"Resuming run {run_id}", execute)
    _echo_run_result(state.run_id, state.completed)
    _echo_info(f"State: {path}")


@app.command("setup-github")
def setup_github(
    repo: Annotated[str, typer.Option("--repo", help="GitHub repo as owner/name.")],
    root: Annotated[Path, typer.Option("--root", help="Repository root.")] = Path("."),
    create_repo: Annotated[
        bool,
        typer.Option("--create-repo", help="Create the GitHub repository if it is missing."),
    ] = False,
    private: Annotated[bool, typer.Option("--private/--public")] = True,
) -> None:
    root = root.resolve()
    load_env_files(Path.cwd(), root)
    git = GitService(root)
    if create_repo:
        name = repo.split("/", maxsplit=1)[-1]
        asyncio.run(GitHubService(repo).create_repo(name, private=private))
    status = git.ensure_remote(repo)
    _echo_success(f"GitHub origin {status}: https://github.com/{repo}.git")


def _ensure_github_remote(root: Path, repo: str, token_env: str) -> None:
    git = GitService(root)
    github = GitHubService(repo, token_env=token_env)
    repo_status = "not checked"
    try:
        repo_status = asyncio.run(github.ensure_repo())
    except RuntimeError as exc:
        if "denied repository creation" not in str(exc):
            raise typer.BadParameter(str(exc)) from exc
        _echo_warning(str(exc))
    except Exception as exc:
        raise typer.BadParameter(f"Could not ensure GitHub repository {repo}: {exc}") from exc
    remote_status = git.ensure_remote(repo)
    branch = git.current_branch() or "main"
    push = git.push_branch(branch)
    if push.returncode != 0:
        reason = push.stderr or push.stdout or f"git push failed for {branch}"
        raise typer.BadParameter(reason)
    _echo_success(f"GitHub repo {repo_status}; origin {remote_status}; pushed {branch}.")


def _default_webhook_root() -> Path:
    configured = os.getenv("MORE_AGENTS_STATE_ROOT")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".more-agents-state"


def _prepare_webhook_root(root: Path | None) -> Path:
    target = (root or _default_webhook_root()).expanduser().resolve()
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe = target / ".write-test"
        probe.write_text("", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except OSError as exc:
        raise typer.BadParameter(
            f"Cannot write MORE AGENTS state root `{target}`. "
            "Pass --root to a writable directory or set MORE_AGENTS_STATE_ROOT."
        ) from exc
    return target


@app.command()
def cleanup(
    root: Annotated[Path, typer.Option("--root", help="Repository root.")] = Path("."),
    run_id: Annotated[str | None, typer.Option("--run-id")] = None,
) -> None:
    root = root.resolve()
    worktrees_root = root / ".more-agents" / "worktrees"
    removed = 0
    targets = [worktrees_root / run_id] if run_id else list(worktrees_root.glob("*"))
    for target in targets:
        if target.exists() and target.is_dir():
            shutil.rmtree(target)
            removed += 1
    prune = GitService(root).prune_worktrees()
    if prune.returncode != 0:
        _echo_warning(prune.stderr or prune.stdout or "git worktree prune failed")
    _echo_success(f"Removed {removed} worktree director{'y' if removed == 1 else 'ies'}")
