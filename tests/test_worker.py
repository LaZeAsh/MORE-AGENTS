from pathlib import Path

import pytest

from more_agents.codex import CodexRunResult
from more_agents.config import AppConfig, CodexConfig
from more_agents.git_service import GitService
from more_agents.models import (
    AgentAssignment,
    ModelProfile,
    ProviderName,
    TaskKind,
    WorkPackage,
)
from more_agents.providers import MockProvider
from more_agents.worker import WorkerRunner


def _git(root: Path, *args: str) -> None:
    GitService(root).run(list(args))


def _init_repo(root: Path) -> None:
    _git(root, "init", "-b", "main")
    (root / "README.md").write_text("# Test repo\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "initial",
    )


@pytest.mark.asyncio
async def test_worker_runner_runs_codex_in_worktree_verifies_and_commits(tmp_path):
    _init_repo(tmp_path)
    package = WorkPackage(
        id="task-worker",
        title="Worker task",
        description="Create generated docs with Codex",
        kind=TaskKind.BACKEND,
        ownership=["docs/**"],
    )
    assignment = AgentAssignment(
        work_package=package,
        profile_name="backend_worker",
        profile=ModelProfile(provider=ProviderName.MOCK, model="mock"),
        branch_name="more-agents/test/task-worker",
        worktree_path=tmp_path / ".more-agents" / "worktrees" / "run" / "task-worker",
    )
    config = AppConfig(
        test_commands=[
            "python -c \"from pathlib import Path; "
            "raise SystemExit(0 if Path('docs/generated.md').exists() else 1)\""
        ]
    )
    codex = FakeCodexRunner(write_generated_doc)

    result = await WorkerRunner(tmp_path, config).execute(
        assignment,
        memory_summary="parent memory",
        codex_runner=codex,
    )

    assert result.status == "completed"
    assert result.commit_hash
    assert result.changed_files == ["docs/generated.md"]
    assert [item.return_code for item in result.command_results] == [0, 0]
    assert "parent memory" in codex.prompts[0]
    assert (assignment.worktree_path / "docs" / "generated.md").exists()


@pytest.mark.asyncio
async def test_worker_runner_dry_run_still_uses_mock_provider(tmp_path):
    _init_repo(tmp_path)
    package = WorkPackage(
        id="task-dry-run",
        title="Dry run task",
        description="Create generated docs",
        kind=TaskKind.BACKEND,
        ownership=["docs/**"],
    )
    assignment = AgentAssignment(
        work_package=package,
        profile_name="backend_worker",
        profile=ModelProfile(provider=ProviderName.MOCK, model="mock"),
        branch_name="more-agents/test/task-dry-run",
        worktree_path=tmp_path / ".more-agents" / "worktrees" / "run" / "task-dry-run",
    )

    result = await WorkerRunner(tmp_path, AppConfig(test_commands=[])).execute(
        assignment,
        MockProvider(assignment.profile),
        memory_summary="parent memory",
        dry_run=True,
    )

    assert result.status == "completed"
    assert result.commit_hash
    assert result.changed_files == ["docs/mock-task-dry-run.md"]


@pytest.mark.asyncio
async def test_worker_runner_codex_nonzero_fails_without_retry(tmp_path):
    _init_repo(tmp_path)
    assignment = _assignment(tmp_path, "task-codex-failed")
    codex = FakeCodexRunner(lambda worktree, prompt: CodexRunResult(
        command=["fake-codex"],
        return_code=2,
        stdout="",
        stderr="codex failed",
    ))

    result = await WorkerRunner(
        tmp_path,
        AppConfig(test_commands=["python -c 'raise SystemExit(1)'"]),
    ).execute(assignment, memory_summary="memory", codex_runner=codex)

    assert result.status == "failed"
    assert codex.calls == 1
    assert [item.return_code for item in result.command_results] == [2]
    assert result.errors == ["Codex CLI exited with 2."]


@pytest.mark.asyncio
async def test_worker_runner_missing_codex_command_fails(tmp_path):
    _init_repo(tmp_path)
    assignment = _assignment(tmp_path, "task-missing-codex")
    config = AppConfig(
        codex=CodexConfig(command=["definitely-not-more-agents-codex"], timeout_seconds=1),
        test_commands=[],
    )

    result = await WorkerRunner(tmp_path, config).execute(assignment, memory_summary="memory")

    assert result.status == "failed"
    assert "Failed to start Codex CLI" in result.errors[0]


@pytest.mark.asyncio
async def test_worker_runner_no_changes_fails_without_retry(tmp_path):
    _init_repo(tmp_path)
    assignment = _assignment(tmp_path, "task-no-changes")
    codex = FakeCodexRunner(lambda worktree, prompt: CodexRunResult(
        command=["fake-codex"],
        return_code=0,
        stdout="nothing to do",
        stderr="",
    ))

    result = await WorkerRunner(tmp_path, AppConfig(test_commands=[])).execute(
        assignment,
        memory_summary="memory",
        codex_runner=codex,
    )

    assert result.status == "failed"
    assert codex.calls == 1
    assert result.errors == ["Codex completed without changing files."]


@pytest.mark.asyncio
async def test_worker_runner_verification_failure_does_not_retry(tmp_path):
    _init_repo(tmp_path)
    assignment = _assignment(tmp_path, "task-verification-failed")
    codex = FakeCodexRunner(write_generated_doc)
    command = (
        "python -c \"from pathlib import Path; "
        "raise SystemExit(0 if Path('docs/generated.md').read_text() == 'fixed\\\\n' else 1)\""
    )

    result = await WorkerRunner(
        tmp_path,
        AppConfig(test_commands=[command]),
    ).execute(
        assignment,
        memory_summary="memory",
        codex_runner=codex,
    )

    assert result.status == "failed"
    assert codex.calls == 1
    assert [item.return_code for item in result.command_results] == [0, 1]
    assert "One or more verification commands failed." in result.errors[-1]


@pytest.mark.asyncio
async def test_worker_runner_rejects_protected_changed_paths(tmp_path):
    _init_repo(tmp_path)
    assignment = _assignment(tmp_path, "task-protected-path")
    codex = FakeCodexRunner(write_protected_run_file)

    result = await WorkerRunner(tmp_path, AppConfig(test_commands=[])).execute(
        assignment,
        memory_summary="memory",
        codex_runner=codex,
    )

    assert result.status == "failed"
    assert "Protected path cannot be edited" in result.errors[0]


def _assignment(tmp_path: Path, task_id: str) -> AgentAssignment:
    package = WorkPackage(
        id=task_id,
        title="Codex task",
        description="Write generated docs",
        kind=TaskKind.BACKEND,
        ownership=["docs/**"],
        acceptance_criteria=["Generated docs exist"],
    )
    return AgentAssignment(
        work_package=package,
        profile_name="backend_worker",
        profile=ModelProfile(provider=ProviderName.MOCK, model="mock"),
        branch_name=f"more-agents/test/{task_id}",
        worktree_path=tmp_path / ".more-agents" / "worktrees" / "run" / task_id,
    )


class FakeCodexRunner:
    def __init__(self, action) -> None:
        self.action = action
        self.calls = 0
        self.prompts: list[str] = []

    async def run(self, worktree: Path, prompt: str) -> CodexRunResult:
        self.calls += 1
        self.prompts.append(prompt)
        result = self.action(worktree, prompt)
        if isinstance(result, Exception):
            raise result
        return result


def write_generated_doc(worktree: Path, prompt: str) -> CodexRunResult:
    target = worktree / "docs" / "generated.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# Generated\n", encoding="utf-8")
    return CodexRunResult(
        command=["fake-codex"],
        return_code=0,
        stdout="Wrote docs/generated.md\n",
        stderr="",
    )


def write_protected_run_file(worktree: Path, prompt: str) -> CodexRunResult:
    target = worktree / ".more-agents" / "runs" / "bad.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("bad\n", encoding="utf-8")
    return CodexRunResult(
        command=["fake-codex"],
        return_code=0,
        stdout="Wrote protected file\n",
        stderr="",
    )
