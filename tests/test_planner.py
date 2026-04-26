import pytest

from more_agents.config import AppConfig
from more_agents.models import ModelProfile, ProjectGoal, ProviderName, TaskKind
from more_agents.planner import (
    PlannerService,
    decompose_goal,
    fallback_task_graph,
    profile_for_kind,
)
from more_agents.providers import ModelProvider


def test_decompose_goal_respects_max_agents():
    packages = decompose_goal(ProjectGoal(idea="Build MORE AGENTS"), max_agents=2)

    assert len(packages) == 2
    assert packages[0].title == "Scaffold, auth, and project foundation"
    assert packages[0].ownership == ["**/*"]


def test_decompose_nextjs_goal_uses_frontend_packages():
    packages = decompose_goal(
        ProjectGoal(idea="Create a Next.js app that generates hackathon memes"),
        max_agents=3,
    )

    assert len(packages) == 3
    assert all(package.kind == TaskKind.FRONTEND for package in packages)
    assert packages[0].title == "Next.js project skeleton"
    assert packages[0].ownership == ["**/*"]


def test_fallback_task_graph_includes_shared_plans():
    graph = fallback_task_graph(
        ProjectGoal(idea="Build a project management app with auth and dashboards"),
        max_agents=3,
        memory_summary="Use Postgres and keep audit history.",
    )

    assert "Build the requested project" in graph.implementation_plan
    assert "Existing MORE AGENTS memory was considered" in graph.implementation_plan
    assert "Each worker may edit any safe repository file" in graph.detailed_plan
    assert "Workers should read memory files directly" in graph.detailed_plan
    assert "Use Postgres and keep audit history." not in graph.detailed_plan
    assert len(graph.work_packages) == 3


def test_profile_routing():
    assert profile_for_kind(TaskKind.FRONTEND) == "frontend_worker"
    assert profile_for_kind(TaskKind.ARCHITECTURE) == "architect"
    assert profile_for_kind(TaskKind.BACKEND) == "backend_worker"


@pytest.mark.asyncio
async def test_planner_prompt_includes_memory_context():
    provider = CapturingPlannerProvider()

    await PlannerService(
        AppConfig(max_agents=1),
        provider_factory=lambda: provider,
    ).plan(
        ProjectGoal(idea="Build a CRM"),
        memory_summary="Durable decision: use SQLite for local-first storage.",
    )

    assert "Long-term and short-term memory" in provider.prompt
    assert "Durable decision: use SQLite" in provider.prompt


class CapturingPlannerProvider(ModelProvider):
    prompt = ""

    def __init__(self) -> None:
        super().__init__(ModelProfile(provider=ProviderName.MOCK, model="planner"))

    async def run(self, assignment, memory_summary):
        raise NotImplementedError

    async def structured(self, prompt, response_model):
        self.prompt = prompt
        return fallback_task_graph(ProjectGoal(idea="Build a CRM"), max_agents=1)
