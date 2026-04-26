import asyncio
import time

import pytest

from more_agents.config import AppConfig
from more_agents.models import (
    AgentAssignment,
    AgentResult,
    ModelProfile,
    ProjectGoal,
    ProviderName,
    RunState,
    TaskKind,
    WorkPackage,
)
from more_agents.orchestrator import Orchestrator
from more_agents.providers import ModelProvider


@pytest.mark.asyncio
async def test_dry_run_completes_with_mock_provider(tmp_path):
    config = AppConfig(max_agents=3)
    state = await Orchestrator(tmp_path, config).run(
        ProjectGoal(idea="Build a multi-agent app", repo="owner/repo"),
        dry_run=True,
    )

    assert state.completed is True
    assert len(state.work_packages) == 3
    assert len(state.results) == 3
    assert all(result.status == "completed" for result in state.results)
    assert (tmp_path / ".more-agents" / "runs" / state.run_id / "state.json").exists()


@pytest.mark.asyncio
async def test_dry_run_with_initial_commit_produces_commit_metadata(tmp_path):
    git = ["git", "-C", str(tmp_path)]
    import subprocess

    subprocess.run([*git, "init", "-b", "main"], check=True, capture_output=True)
    (tmp_path / "README.md").write_text("# Repo\n", encoding="utf-8")
    subprocess.run([*git, "add", "README.md"], check=True, capture_output=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            "initial",
        ],
        check=True,
        capture_output=True,
    )

    config = AppConfig(max_agents=1, test_commands=[])
    state = await Orchestrator(tmp_path, config).run(
        ProjectGoal(idea="Build a multi-agent app", repo="owner/repo"),
        dry_run=True,
    )

    assert state.completed is True
    assert state.results[0].commit_hash
    assert state.results[0].changed_files


class SlowProvider(ModelProvider):
    def __init__(self) -> None:
        super().__init__(ModelProfile(provider=ProviderName.MOCK, model="slow"))

    async def run(self, assignment: AgentAssignment, memory_summary: str) -> AgentResult:
        await asyncio.sleep(0.2)
        return AgentResult(
            assignment_id=assignment.work_package.id,
            status="completed",
            summary=f"completed {assignment.work_package.id}",
        )


class CapturingProvider(ModelProvider):
    contexts: list[str] = []

    def __init__(self) -> None:
        super().__init__(ModelProfile(provider=ProviderName.MOCK, model="capture"))

    async def run(self, assignment: AgentAssignment, memory_summary: str) -> AgentResult:
        self.contexts.append(memory_summary)
        return AgentResult(
            assignment_id=assignment.work_package.id,
            status="completed",
            summary=f"captured {assignment.work_package.id}",
        )


class CountingProvider(ModelProvider):
    active = 0
    max_active = 0

    def __init__(self) -> None:
        super().__init__(ModelProfile(provider=ProviderName.MOCK, model="counting"))

    async def run(self, assignment: AgentAssignment, memory_summary: str) -> AgentResult:
        type(self).active += 1
        type(self).max_active = max(type(self).max_active, type(self).active)
        try:
            await asyncio.sleep(0.05)
            return AgentResult(
                assignment_id=assignment.work_package.id,
                status="completed",
                summary=f"completed {assignment.work_package.id}",
            )
        finally:
            type(self).active -= 1


@pytest.mark.asyncio
async def test_workers_execute_concurrently(tmp_path):
    config = AppConfig(max_agents=3, test_commands=[])
    started = time.perf_counter()
    state = await Orchestrator(
        tmp_path,
        config,
        provider_factory=lambda assignment: SlowProvider(),
    ).run(
        ProjectGoal(idea="Create a Next.js app for hackathon memes", repo="owner/repo"),
        dry_run=True,
    )
    elapsed = time.perf_counter() - started

    assert state.completed is True
    assert len(state.results) == 3
    assert elapsed < 0.5


@pytest.mark.asyncio
async def test_workers_cap_parallel_slots_at_ten(tmp_path):
    CountingProvider.active = 0
    CountingProvider.max_active = 0
    config = AppConfig(max_agents=99, test_commands=[])
    assignments = [
        AgentAssignment(
            work_package=WorkPackage(
                id=f"task-{index}",
                title=f"Task {index}",
                description="Independent task",
                kind=TaskKind.BACKEND,
            ),
            profile_name="backend_worker",
            profile=ModelProfile(provider=ProviderName.MOCK, model="counting"),
            branch_name=f"more-agents/test/task-{index}",
            worktree_path=tmp_path / ".more-agents" / "worktrees" / f"task-{index}",
        )
        for index in range(12)
    ]
    run = RunState(
        goal=ProjectGoal(idea="Build many independent pieces"),
        root=tmp_path,
        max_agents=99,
        dry_run=True,
        assignments=assignments,
    )

    state = await Orchestrator(
        tmp_path,
        config,
        provider_factory=lambda assignment: CountingProvider(),
    )._workers({"run": run})

    assert len(state["run"].results) == 12
    assert CountingProvider.max_active == 10


@pytest.mark.asyncio
async def test_workers_receive_global_plan_context(tmp_path):
    CapturingProvider.contexts = []
    config = AppConfig(max_agents=2, test_commands=[])

    state = await Orchestrator(
        tmp_path,
        config,
        provider_factory=lambda assignment: CapturingProvider(),
    ).run(
        ProjectGoal(idea="Build a project management app with auth and dashboards"),
        dry_run=True,
    )

    assert state.completed is True
    assert state.metadata["planning_memory_chars"] > 0
    assert CapturingProvider.contexts
    context = CapturingProvider.contexts[0]
    assert "Memory files available for reference:" in context
    assert "goal.md" in context
    assert "Memory usage:" not in context
    assert "Implementation plan:" in context
    assert "Detailed plan:" in context
    assert "All work packages:" in context
    assert "may edit any safe repository file" in context

    memory_dir = tmp_path / ".more-agents" / "memory"
    assert "Architecture plan for run" in (memory_dir / "architecture.md").read_text()
    assert "Planning decisions for run" in (memory_dir / "decisions.md").read_text()
    assert "Worker output ledger for run" in (memory_dir / "agent-ledger.md").read_text()


@pytest.mark.asyncio
async def test_goal_review_continues_when_plan_not_integrated(tmp_path):
    config = AppConfig(max_agents=1, max_iterations=2, test_commands=[])
    config.providers["reviewer"] = ModelProfile(provider=ProviderName.MOCK, model="mock")
    orchestrator = Orchestrator(tmp_path, config)
    run = RunState(
        goal=ProjectGoal(idea="Build a project management app"),
        root=tmp_path,
        max_agents=1,
        dry_run=False,
        metadata={
            "task_graph": {
                "implementation_plan": "Build the app",
                "detailed_plan": "Ship auth and dashboards",
            }
        },
        results=[
            AgentResult(
                assignment_id="task-1",
                status="completed",
                summary="worker done",
            )
        ],
    )

    state = await orchestrator._goal_review({"run": run})

    reviewed = state["run"]
    assert reviewed.iteration == 2
    assert reviewed.metadata["goal_review"]["decision"] == "continue"
    assert "no consolidated integration commit" in reviewed.metadata["goal_review"]["reason"]
