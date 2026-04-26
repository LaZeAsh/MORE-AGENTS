from __future__ import annotations

import subprocess
from pathlib import Path


class RepositoryError(RuntimeError):
    pass


class GitService:
    def __init__(self, root: Path) -> None:
        self.root = root

    def run(
        self,
        args: list[str],
        cwd: Path | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.root,
            check=check,
            text=True,
            capture_output=True,
        )

    def ensure_repository(self, idea: str | None = None) -> str:
        if self.root.exists() and not self.root.is_dir():
            raise RepositoryError(f"Repository root is not a directory: {self.root}")

        created_directory = False
        if not self.root.exists():
            self.root.mkdir(parents=True)
            created_directory = True

        initialized_git = False
        if not self.is_git_repo_root():
            self.run(["init", "-b", "main"])
            initialized_git = True

        if not self.has_commits():
            self._create_bootstrap_commit(idea=idea, created_directory=created_directory)
            return "created"

        if initialized_git:
            return "initialized"
        return "existing"

    def is_git_repo(self) -> bool:
        if not self.root.exists() or not self.root.is_dir():
            return False
        result = self.run(["rev-parse", "--is-inside-work-tree"], check=False)
        return result.returncode == 0 and result.stdout.strip() == "true"

    def is_git_repo_root(self) -> bool:
        if not self.is_git_repo():
            return False
        result = self.run(["rev-parse", "--show-toplevel"], check=False)
        if result.returncode != 0:
            return False
        return Path(result.stdout.strip()).resolve() == self.root.resolve()

    def create_worktree(self, branch: str, path: Path, base: str = "HEAD") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            return
        self.run(["worktree", "add", "-B", branch, str(path), base])

    def has_commits(self) -> bool:
        if not self.is_git_repo():
            return False
        result = self.run(["rev-parse", "--verify", "HEAD"], check=False)
        return result.returncode == 0

    def push(self, branch: str) -> None:
        self.run(["push", "-u", "origin", branch])

    def push_branch(self, branch: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return self.run(["push", "-u", "origin", branch], cwd=cwd, check=False)

    def remote_url(self, name: str = "origin") -> str | None:
        result = self.run(["remote", "get-url", name], check=False)
        if result.returncode != 0:
            return None
        return result.stdout.strip()

    def remote_matches_repo(self, repo: str, name: str = "origin") -> bool:
        url = self.remote_url(name)
        if not url:
            return False
        normalized = url.removesuffix(".git").lower()
        repo = repo.lower()
        return normalized.endswith(f"/{repo}") or normalized.endswith(f":{repo}")

    def ensure_remote(self, repo: str, name: str = "origin") -> str:
        url = f"https://github.com/{repo}.git"
        if self.remote_url(name):
            self.run(["remote", "set-url", name, url])
            return "updated"
        self.run(["remote", "add", name, url])
        return "created"

    def prune_worktrees(self) -> subprocess.CompletedProcess[str]:
        return self.run(["worktree", "prune"], check=False)

    def current_branch(self, cwd: Path | None = None) -> str | None:
        result = self.run(["branch", "--show-current"], cwd=cwd, check=False)
        if result.returncode != 0:
            return None
        return result.stdout.strip()

    def create_or_reset_branch(self, branch: str, base: str = "main") -> None:
        self.run(["checkout", "-B", branch, base])

    def checkout(self, branch: str) -> None:
        self.run(["checkout", branch])

    def merge_no_ff(self, branch: str, message: str) -> subprocess.CompletedProcess[str]:
        return self.run(
            [
                "-c",
                "user.name=MORE AGENTS",
                "-c",
                "user.email=more-agents@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "merge",
                "--no-ff",
                "-m",
                message,
                branch,
            ],
            check=False,
        )

    def abort_merge(self) -> None:
        self.run(["merge", "--abort"], check=False)

    def current_commit(self, cwd: Path | None = None) -> str | None:
        result = self.run(["rev-parse", "HEAD"], cwd=cwd, check=False)
        if result.returncode != 0:
            return None
        return result.stdout.strip()

    def changed_files(self, cwd: Path | None = None) -> list[str]:
        result = self.run(["status", "--short", "--untracked-files=all"], cwd=cwd)
        files: list[str] = []
        for line in result.stdout.splitlines():
            if not line:
                continue
            files.append(line[3:].strip())
        return files

    def has_changes(self, cwd: Path | None = None) -> bool:
        return bool(self.changed_files(cwd=cwd))

    def commit_all(self, message: str, cwd: Path | None = None) -> str | None:
        self.run(["add", "-A"], cwd=cwd)
        if not self.has_changes(cwd=cwd):
            return self.current_commit(cwd=cwd)
        self.run(
            [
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
            cwd=cwd,
        )
        return self.current_commit(cwd=cwd)

    def _create_bootstrap_commit(self, idea: str | None, created_directory: bool) -> None:
        bootstrap_path = self.root / "README.md"
        if bootstrap_path.exists() and not created_directory:
            bootstrap_path = self.root / ".more-agents-bootstrap.md"

        title = self.root.name or "Generated Repository"
        body = f"# {title}\n\n"
        body += "Created by MORE AGENTS so worker git worktrees can be created.\n"
        if idea:
            body += f"\nInitial project idea:\n\n{idea}\n"
        bootstrap_path.write_text(body, encoding="utf-8")
        self.run(["add", bootstrap_path.name])
        self.run(
            [
                "-c",
                "user.name=MORE AGENTS",
                "-c",
                "user.email=more-agents@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                "Initialize repository for MORE AGENTS",
            ]
        )
