from __future__ import annotations

from collections.abc import Callable

from pydantic import ValidationError

from more_agents.config import AppConfig
from more_agents.models import (
    ProjectGoal,
    SharedFileContract,
    TaskGraph,
    TaskKind,
    WorkPackage,
)
from more_agents.providers import ModelProvider, ProviderError, provider_for


class PlanningValidationError(ValueError):
    pass


COMMON_SHARED_FILES = (
    "README.md",
    "package.json",
    "pyproject.toml",
    "app/page.*",
    "app/layout.*",
)

REPO_WIDE_ACCESS = ["**/*"]


class PlannerService:
    def __init__(
        self,
        config: AppConfig,
        provider_factory: Callable[[], ModelProvider] | None = None,
    ) -> None:
        self.config = config
        self.provider_factory = provider_factory or (
            lambda: provider_for(self.config.providers["planner"])
        )

    async def plan(
        self,
        goal: ProjectGoal,
        dry_run: bool = False,
        memory_summary: str = "",
    ) -> TaskGraph:
        fallback = fallback_task_graph(goal, self.config.max_agents, memory_summary)
        if dry_run:
            return fallback

        try:
            provider = self.provider_factory()
            prompt = _planner_prompt(goal, self.config.max_agents, memory_summary)
            graph = await provider.structured(prompt, TaskGraph)
            validate_task_graph(graph, self.config)
            return graph
        except (ProviderError, PlanningValidationError, ValidationError, AttributeError, KeyError):
            return fallback


def decompose_goal(goal: ProjectGoal, max_agents: int) -> list[WorkPackage]:
    return fallback_task_graph(goal, max_agents).work_packages


def fallback_task_graph(
    goal: ProjectGoal,
    max_agents: int,
    memory_summary: str = "",
) -> TaskGraph:
    idea = goal.idea.lower()
    if any(token in idea for token in ("nextjs", "next.js", "react", "web app", "website")):
        packages = _decompose_web_app(goal, max_agents)
    elif any(token in idea for token in ("cli", "command line", "python app")):
        packages = _decompose_python_cli(goal, max_agents)
    else:
        packages = _decompose_generic_app(goal, max_agents)
    graph = TaskGraph(
        implementation_plan=_fallback_implementation_plan(goal, memory_summary),
        detailed_plan=_fallback_detailed_plan(goal, packages, memory_summary),
        work_packages=packages,
        shared_file_contract=SharedFileContract(),
        notes=["deterministic fallback planner"],
    )
    validate_task_graph(graph, AppConfig(max_agents=max_agents))
    return graph


def _planner_prompt(goal: ProjectGoal, max_agents: int, memory_summary: str = "") -> str:
    memory_section = _memory_section(memory_summary)
    return f"""Create a validated task graph for up to {min(max_agents, 10)} parallel coding agents.

Goal: {goal.idea}
Success criteria:
{chr(10).join(f"- {item}" for item in goal.success_criteria) or "- infer from goal"}
Constraints:
{chr(10).join(f"- {item}" for item in goal.constraints) or "- expect overlapping edits"}

Long-term and short-term memory from `.more-agents/memory`:
{memory_section}

Return a TaskGraph. Requirements:
- implementation_plan explains architecture, stack choices, milestones, and risks
- detailed_plan gives concrete steps and acceptance requirements all agents will receive
- explicitly use relevant memory when choosing architecture, task boundaries, risks, and acceptance
  criteria; do not contradict durable memory unless the current goal requires it
- work_packages must have stable ids, titles, descriptions, kind, ownership,
  dependencies, and acceptance criteria
- ownership is advisory focus/context only; workers may edit any safe repo file
- conflicts are expected and will be handled during parent consolidation
- depends_on values must reference task ids and form an acyclic graph
- use depends_on to decide parallelization: leave independent tasks with no dependencies
- only add dependencies when a task truly needs another task's output first
- use no more than 10 worker slots
"""


def build_shared_file_contract(packages: list[WorkPackage]) -> SharedFileContract:
    return SharedFileContract()


def validate_task_graph(graph: TaskGraph, config: AppConfig) -> None:
    max_slots = min(max(1, config.max_agents), 10)
    if not graph.implementation_plan.strip():
        raise PlanningValidationError("Planner returned no implementation plan.")
    if not graph.detailed_plan.strip():
        raise PlanningValidationError("Planner returned no detailed plan.")
    if not graph.work_packages:
        raise PlanningValidationError("Planner returned no work packages.")
    if len(graph.work_packages) > max_slots:
        raise PlanningValidationError(
            f"Planner returned {len(graph.work_packages)} packages, exceeding {max_slots} slots."
        )

    ids = [package.id for package in graph.work_packages]
    if len(ids) != len(set(ids)):
        raise PlanningValidationError("Planner returned duplicate task ids.")

    package_ids = set(ids)
    for package in graph.work_packages:
        if not package.acceptance_criteria:
            raise PlanningValidationError(f"{package.id} has no acceptance criteria.")
        missing = [item for item in package.depends_on if item not in package_ids]
        if missing:
            raise PlanningValidationError(f"{package.id} depends on unknown task ids: {missing}.")

    _validate_acyclic(graph.work_packages)
    _validate_shared_contract(graph.work_packages, graph.shared_file_contract)


def apply_shared_file_contract(
    packages: list[WorkPackage],
    contract: SharedFileContract,
) -> list[WorkPackage]:
    return packages


def _validate_acyclic(packages: list[WorkPackage]) -> None:
    by_id = {package.id: package for package in packages}
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(task_id: str) -> None:
        if task_id in visited:
            return
        if task_id in visiting:
            raise PlanningValidationError("Planner returned cyclic dependencies.")
        visiting.add(task_id)
        for dependency in by_id[task_id].depends_on:
            visit(dependency)
        visiting.remove(task_id)
        visited.add(task_id)

    for package in packages:
        visit(package.id)


def _validate_shared_contract(
    packages: list[WorkPackage],
    contract: SharedFileContract,
) -> None:
    package_ids = {package.id for package in packages}
    reserved_paths: set[str] = set()
    for reservation in contract.reservations:
        if reservation.path in reserved_paths:
            raise PlanningValidationError(f"Duplicate shared-file reservation: {reservation.path}.")
        reserved_paths.add(reservation.path)
        if reservation.owner_task_id not in package_ids:
            raise PlanningValidationError(
                f"Shared file {reservation.path} is assigned to unknown task "
                f"{reservation.owner_task_id}."
            )


def _validate_ownership_non_overlapping(
    packages: list[WorkPackage],
    contract: SharedFileContract,
) -> None:
    reservations = {item.path: item.owner_task_id for item in contract.reservations}
    for index, left in enumerate(packages):
        for right in packages[index + 1 :]:
            for left_pattern in left.ownership:
                for right_pattern in right.ownership:
                    if not _patterns_overlap(left_pattern, right_pattern):
                        continue
                    left_reserved = reservations.get(left_pattern) == left.id
                    right_reserved = reservations.get(right_pattern) == right.id
                    if left_reserved or right_reserved:
                        continue
                    raise PlanningValidationError(
                        f"Ownership overlap between {left.id}:{left_pattern} and "
                        f"{right.id}:{right_pattern}."
                    )


def _patterns_overlap(left: str, right: str) -> bool:
    if left == right:
        return True
    if left.endswith("/**"):
        prefix = left[:-3]
        return right == prefix or right.startswith(f"{prefix}/")
    if right.endswith("/**"):
        prefix = right[:-3]
        return left == prefix or left.startswith(f"{prefix}/")
    left_prefix = left.split("*", maxsplit=1)[0]
    right_prefix = right.split("*", maxsplit=1)[0]
    return bool(left_prefix and right_prefix) and (
        left_prefix.startswith(right_prefix) or right_prefix.startswith(left_prefix)
    )


def _limit(packages: list[WorkPackage], max_agents: int) -> list[WorkPackage]:
    return packages[: min(max(1, max_agents), 10)]


def _with_profiles(packages: list[WorkPackage]) -> list[WorkPackage]:
    return [
        package.model_copy(
            update={"profile_name": package.profile_name or profile_for_kind(package.kind)}
        )
        for package in packages
    ]


def _fallback_implementation_plan(goal: ProjectGoal, memory_summary: str = "") -> str:
    plan = (
        f"Build the requested project: {goal.idea}. Create a coherent, runnable "
        "application with clear architecture, core workflows, user-facing screens or "
        "interfaces, verification, and documentation. Agents work in isolated git "
        "worktrees and may edit overlapping files; final integration is handled by "
        "the parent consolidator."
    )
    memory = _memory_section(memory_summary, max_chars=1200)
    if memory != "No prior memory recorded.":
        plan += "\n\nExisting MORE AGENTS memory was considered while planning."
    return plan


def _fallback_detailed_plan(
    goal: ProjectGoal,
    packages: list[WorkPackage],
    memory_summary: str = "",
) -> str:
    lines = [
        "All agents should use the same product and architecture direction.",
        f"Goal: {goal.idea}",
        "Use relevant `.more-agents/memory` context as project guidance.",
        "Each worker may edit any safe repository file needed for its task.",
        "Expect overlapping edits; prioritize complete, working changes in your worktree.",
        "Acceptance requirements:",
    ]
    for package in packages:
        lines.append(f"- {package.title}: {'; '.join(package.acceptance_criteria)}")
    memory = _memory_section(memory_summary, max_chars=1200)
    if memory != "No prior memory recorded.":
        lines.extend(
            [
                "",
                "Existing MORE AGENTS memory was considered. Workers should read memory files "
                "directly when they need durable project context.",
            ]
        )
    return "\n".join(lines)


def _memory_section(memory_summary: str, max_chars: int = 2500) -> str:
    memory = memory_summary.strip()
    if not memory:
        return "No prior memory recorded."
    if len(memory) <= max_chars:
        return memory
    return memory[-max_chars:].strip()


def _decompose_web_app(goal: ProjectGoal, max_agents: int) -> list[WorkPackage]:
    packages = [
        WorkPackage(
            title="Next.js project skeleton",
            description=(
                f"Create the installable Next.js app skeleton for: {goal.idea}. "
                "Keep the output focused on package metadata, app shell, and documentation."
            ),
            kind=TaskKind.FRONTEND,
            ownership=REPO_WIDE_ACCESS,
            acceptance_criteria=[
                "Project has a package.json",
                "App shell renders the core idea",
                "README explains install and run commands",
            ],
        ),
        WorkPackage(
            title="Meme generation UI",
            description=(
                "Build the interactive meme generation experience: inputs, generation button, "
                "sample hackathon meme outputs, and polished empty/loading states."
            ),
            kind=TaskKind.FRONTEND,
            ownership=REPO_WIDE_ACCESS,
            acceptance_criteria=[
                "User can generate or cycle hackathon meme text",
                "UI is responsive and readable",
            ],
        ),
        WorkPackage(
            title="Styling and app polish",
            description=(
                "Add styling for the Next.js app, including global styles, layout polish, "
                "and visual treatment appropriate for hackathon meme generation."
            ),
            kind=TaskKind.FRONTEND,
            ownership=REPO_WIDE_ACCESS,
            acceptance_criteria=[
                "App has cohesive styling",
                "Layout works on mobile and desktop",
            ],
        ),
        WorkPackage(
            title="Frontend verification",
            description=(
                "Add lightweight verification for the generated Next.js app, such as lint, "
                "typecheck, or smoke-test documentation depending on the created stack."
            ),
            kind=TaskKind.TESTING,
            ownership=REPO_WIDE_ACCESS,
            acceptance_criteria=["Verification commands are documented"],
        ),
    ]
    return _with_profiles(_limit(packages, max_agents))


def _decompose_python_cli(goal: ProjectGoal, max_agents: int) -> list[WorkPackage]:
    packages = [
        WorkPackage(
            title="Python CLI project skeleton",
            description=f"Create an installable Python CLI project for: {goal.idea}",
            kind=TaskKind.BACKEND,
            ownership=REPO_WIDE_ACCESS,
            acceptance_criteria=["Project can be installed", "README explains CLI usage"],
        ),
        WorkPackage(
            title="CLI behavior",
            description="Implement the command behavior and reusable core logic.",
            kind=TaskKind.BACKEND,
            ownership=REPO_WIDE_ACCESS,
            acceptance_criteria=["CLI prints the expected output"],
        ),
        WorkPackage(
            title="CLI tests",
            description="Add tests or smoke-test documentation for the CLI.",
            kind=TaskKind.TESTING,
            ownership=REPO_WIDE_ACCESS,
            acceptance_criteria=["Verification path is documented"],
        ),
    ]
    return _with_profiles(_limit(packages, max_agents))


def _decompose_generic_app(goal: ProjectGoal, max_agents: int) -> list[WorkPackage]:
    packages = [
        WorkPackage(
            title="Scaffold, auth, and project foundation",
            description=f"Design the core architecture for: {goal.idea}",
            kind=TaskKind.ARCHITECTURE,
            ownership=REPO_WIDE_ACCESS,
            acceptance_criteria=[
                "Project can be installed",
                "Auth and app foundation are represented",
                "Core modules are documented",
            ],
        ),
        WorkPackage(
            title="Teams, data model, and core workflows",
            description=f"Implement the primary domain behavior for: {goal.idea}",
            kind=TaskKind.BACKEND,
            ownership=REPO_WIDE_ACCESS,
            acceptance_criteria=[
                "Team/project/task workflows are implemented",
                "Data access patterns are coherent",
            ],
        ),
        WorkPackage(
            title="Dashboards and user experience",
            description="Build dashboards, navigation, interface copy, and visual structure.",
            kind=TaskKind.FRONTEND,
            ownership=REPO_WIDE_ACCESS,
            acceptance_criteria=[
                "Dashboard experience is coherent",
                "Users can understand teams and project status",
            ],
        ),
        WorkPackage(
            title="Verification",
            description="Add or document lightweight verification for the generated project.",
            kind=TaskKind.TESTING,
            ownership=REPO_WIDE_ACCESS,
            acceptance_criteria=["Verification is documented"],
        ),
    ]
    return _with_profiles(_limit(packages, max_agents))


def profile_for_kind(kind: TaskKind) -> str:
    if kind == TaskKind.FRONTEND:
        return "frontend_worker"
    if kind == TaskKind.ARCHITECTURE:
        return "architect"
    if kind == TaskKind.CONSOLIDATION:
        return "consolidator"
    if kind == TaskKind.REVIEW:
        return "reviewer"
    return "backend_worker"
