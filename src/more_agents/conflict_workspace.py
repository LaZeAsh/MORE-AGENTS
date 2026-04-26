from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from more_agents.config import ConflictConfig
from more_agents.models import CommandResult, MentionedPullRequest


@dataclass
class WorkspaceResult:
    path: Path
    install_results: list[CommandResult] = field(default_factory=list)
    check_results: list[CommandResult] = field(default_factory=list)
    cleanup_warning: str | None = None


class ConflictWorkspace:
    def __init__(
        self,
        root: Path,
        config: ConflictConfig,
        *,
        token: str,
    ) -> None:
        self.root = root
        self.config = config
        self.token = token
        self.workspace_root = root / config.workspace_root

    def prepare(self, pr: MentionedPullRequest) -> Path:
        delivery = _safe_segment(pr.delivery_id or f"pr-{pr.number}")
        workspace = self.workspace_root / delivery / "repo"
        if workspace.exists():
            shutil.rmtree(workspace.parent)
        workspace.parent.mkdir(parents=True, exist_ok=True)
        clone_url = _authenticated_clone_url(pr.base.clone_url, self.token)
        _run(
            ["git", "clone", "--no-tags", clone_url, str(workspace)],
            cwd=self.root,
            timeout=self.config.install_timeout_seconds,
            redact=self.token,
        )
        _run(["git", "fetch", "origin", pr.base.sha, pr.head.sha], cwd=workspace)
        _run(["git", "checkout", "-B", _integration_branch(pr), pr.base.sha], cwd=workspace)
        return workspace

    def install_dependencies(self, workspace: Path) -> list[CommandResult]:
        results: list[CommandResult] = []
        for command in _install_commands(
            workspace,
            allow_scripts=self.config.allow_javascript_lifecycle_scripts,
        ):
            results.append(
                _run_shell(
                    command,
                    cwd=workspace,
                    timeout=self.config.install_timeout_seconds,
                    redact=self.token,
                )
            )
            if results[-1].return_code != 0:
                break
        return results

    def check_commands(self, workspace: Path, configured: list[str]) -> list[CommandResult]:
        commands = (
            configured
            or self.config.basic_check_commands
            or _default_check_commands(workspace)
        )
        results: list[CommandResult] = []
        for command in commands:
            results.append(
                _run_shell(
                    command,
                    cwd=workspace,
                    timeout=self.config.verification_timeout_seconds,
                    redact=self.token,
                )
            )
        return results

    def cleanup(self, workspace: Path) -> str | None:
        if not self.config.cleanup_workspaces:
            return None
        target = workspace.parent
        try:
            shutil.rmtree(target)
        except OSError as exc:
            return f"Workspace cleanup failed for {target}: {exc}"
        return None


def merge_pr_head(workspace: Path, pr: MentionedPullRequest) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=MORE AGENTS",
            "-c",
            "user.email=more-agents@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "merge",
            "--no-ff",
            "-m",
            f"Merge PR #{pr.number}: {pr.title}",
            pr.head.sha,
        ],
        cwd=workspace,
        text=True,
        capture_output=True,
        check=False,
    )


def conflict_files(workspace: Path) -> list[str]:
    completed = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=U"],
        cwd=workspace,
        text=True,
        capture_output=True,
        check=False,
    )
    return [line.strip() for line in completed.stdout.splitlines() if line.strip()]


def has_changes(workspace: Path) -> bool:
    completed = subprocess.run(
        ["git", "status", "--short"],
        cwd=workspace,
        text=True,
        capture_output=True,
        check=False,
    )
    return bool(completed.stdout.strip())


def remove_dependency_artifacts(workspace: Path) -> None:
    for rel in ("node_modules", ".more-agents-venv"):
        target = workspace / rel
        if target.exists():
            shutil.rmtree(target)


def commit_all(workspace: Path, message: str) -> str | None:
    _run(["git", "add", "-A"], cwd=workspace)
    if not has_changes(workspace):
        return current_sha(workspace)
    _run(
        [
            "git",
            "-c",
            "user.name=MORE AGENTS",
            "-c",
            "user.email=more-agents@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            message,
        ],
        cwd=workspace,
    )
    return current_sha(workspace)


def current_sha(workspace: Path) -> str:
    return _run(["git", "rev-parse", "HEAD"], cwd=workspace).stdout.strip()


def push_head(workspace: Path, pr: MentionedPullRequest) -> CommandResult:
    destination = f"HEAD:{pr.head.ref}"
    return _run_shell(f"git push origin {destination}", cwd=workspace)


def _run(
    command: list[str],
    *,
    cwd: Path,
    timeout: int = 1200,
    redact: str | None = None,
) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        command,
        cwd=cwd,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        stdout = _redact(completed.stdout, redact)
        stderr = _redact(completed.stderr, redact)
        raise RuntimeError(
            f"Command failed ({completed.returncode}): {' '.join(command)}\n{stdout}\n{stderr}"
        )
    return completed


def _run_shell(
    command: str,
    *,
    cwd: Path,
    timeout: int = 1200,
    redact: str | None = None,
) -> CommandResult:
    completed = subprocess.run(
        command,
        cwd=cwd,
        shell=True,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    return CommandResult(
        command=command,
        return_code=completed.returncode,
        stdout=_redact(completed.stdout, redact),
        stderr=_redact(completed.stderr, redact),
    )


def _install_commands(workspace: Path, *, allow_scripts: bool) -> list[str]:
    commands: list[str] = []
    if (workspace / "uv.lock").exists():
        commands.append("uv sync --frozen --all-extras")
    elif (workspace / "poetry.lock").exists():
        commands.append("poetry install --sync --no-interaction")
    elif (workspace / "requirements.txt").exists():
        commands.append(
            "python -m venv .more-agents-venv && "
            ". .more-agents-venv/bin/activate && "
            "pip install -r requirements.txt"
        )
    if (workspace / "package-lock.json").exists():
        commands.append("npm ci" + ("" if allow_scripts else " --ignore-scripts"))
    elif (workspace / "pnpm-lock.yaml").exists():
        commands.append(
            "pnpm install --frozen-lockfile" + ("" if allow_scripts else " --ignore-scripts")
        )
    elif (workspace / "yarn.lock").exists():
        commands.append(
            "yarn install --frozen-lockfile" + ("" if allow_scripts else " --ignore-scripts")
        )
    if (workspace / "go.sum").exists():
        commands.append("go mod download")
    if (workspace / "Cargo.lock").exists():
        commands.append("cargo fetch --locked")
    return commands


def _default_check_commands(workspace: Path) -> list[str]:
    commands: list[str] = []
    if (workspace / "pyproject.toml").exists():
        commands.extend(_python_check_commands(workspace))
    if (workspace / "package.json").exists():
        commands.append("npm run lint --if-present")
        commands.append("npm test --if-present")
    if (workspace / "go.mod").exists():
        commands.append("go test ./...")
    if (workspace / "Cargo.toml").exists():
        commands.append("cargo test --locked")
    return commands


def _python_check_commands(workspace: Path) -> list[str]:
    if (workspace / "uv.lock").exists():
        return ["uv run pytest", "uv run ruff check ."]
    if (workspace / "poetry.lock").exists():
        return ["poetry run pytest", "poetry run ruff check ."]
    if (workspace / ".more-agents-venv").exists():
        activate = ". .more-agents-venv/bin/activate"
        return [
            f"{activate} && python -m pytest",
            f"{activate} && python -m ruff check .",
        ]
    return ["python -m pytest", "python -m ruff check ."]


def _authenticated_clone_url(clone_url: str, token: str) -> str:
    if not clone_url.startswith("https://"):
        return clone_url
    return clone_url.replace("https://", f"https://x-access-token:{quote(token)}@", 1)


def _integration_branch(pr: MentionedPullRequest) -> str:
    return f"more-agents/pr-{pr.number}-integration"


def _safe_segment(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in {"-", "_"} else "-" for ch in value)


def _redact(text: str, secret: str | None) -> str:
    if not secret:
        return text
    return text.replace(secret, "[redacted]")
