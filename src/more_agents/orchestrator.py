from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, StateGraph

from more_agents.config import AppConfig
from more_agents.consolidation import ConsolidationService
from more_agents.git_service import GitService
from more_agents.github import GitHubService
from more_agents.memory import MarkdownMemory
from more_agents.models import (
    AgentAssignment,
    AgentResult,
    GoalReviewDecision,
    MemoryEntry,
    ModelProfile,
    ProjectGoal,
    ProviderName,
    RunState,
)
from more_agents.planner import (
    PlannerService,
    apply_shared_file_contract,
    profile_for_kind,
)
from more_agents.providers import ModelProvider, provider_for
from more_agents.worker import WorkerRunner


class GraphState(TypedDict):
    run: RunState


def _truncate(text: str, limit: int) -> str:
    if not text or len(text) <= limit:
        return text or ""
    return text[: max(0, limit - 12)].rstrip() + "\n[truncated]"


class Orchestrator:
    def __init__(
        self,
        root: Path,
        config: AppConfig,
        progress: Callable[[str], None] | None = None,
        provider_factory: Callable[[AgentAssignment], ModelProvider] | None = None,
    ) -> None:
        self.root = root
        self.config = config
        self.memory = MarkdownMemory(root)
        self.git = GitService(root)
        self.progress = progress
        self.provider_factory = provider_factory or (
            lambda assignment: provider_for(
                assignment.profile,
                trace=lambda message: self._log(f"{message} task={assignment.work_package.id}"),
            )
        )
        self.current_run_id: str | None = None

    async def run(self, goal: ProjectGoal, dry_run: bool = False) -> RunState:
        state = RunState(
            goal=goal,
            root=self.root,
            max_agents=self.config.max_agents,
            dry_run=dry_run,
        )
        self.current_run_id = state.run_id
        graph = self._build_graph()
        result = await graph.ainvoke({"run": state})
        final_state: RunState = result["run"]
        self._persist(final_state)
        return final_state

    async def resume(self, run_id: str) -> RunState:
        path = self.root / ".more-agents" / "runs" / run_id / "state.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        state = RunState.model_validate(data)
        if state.completed:
            self.current_run_id = state.run_id
            self._log("resume requested for an already completed run")
            return state
        self.current_run_id = state.run_id
        self._log(f"resuming run from phase {state.phase}")
        graph = self._build_graph(entry_point=self._resume_entry_point(state.phase))
        result = await graph.ainvoke({"run": state})
        final_state: RunState = result["run"]
        self._persist(final_state)
        return final_state

    def _build_graph(self, entry_point: str = "initialize"):
        graph = StateGraph(GraphState)
        graph.add_node("initialize", self._initialize)
        graph.add_node("plan", self._plan)
        graph.add_node("assign", self._assign)
        graph.add_node("workers", self._workers)
        graph.add_node("review", self._review)
        graph.add_node("consolidate", self._consolidate)
        graph.add_node("remember", self._remember)
        graph.add_node("goal_review", self._goal_review)
        graph.set_entry_point(entry_point)
        graph.add_edge("initialize", "plan")
        graph.add_edge("plan", "assign")
        graph.add_edge("assign", "workers")
        graph.add_edge("workers", "review")
        graph.add_edge("review", "consolidate")
        graph.add_edge("consolidate", "remember")
        graph.add_edge("remember", "goal_review")
        graph.add_conditional_edges(
            "goal_review",
            self._goal_review_route,
            {"continue": "plan", "end": END},
        )
        return graph.compile()

    async def _initialize(self, state: GraphState) -> GraphState:
        run = state["run"]
        run.phase = "initialize"
        self._log(f"run {run.run_id}: initializing memory")
        self.memory.initialize(run.goal)
        self.memory.append(
            MemoryEntry(
                category="goal",
                text=self._goal_memory_entry(run),
            )
        )
        self._persist(run)
        return state

    async def _plan(self, state: GraphState) -> GraphState:
        run = state["run"]
        run.phase = "plan"
        memory_summary = self.memory.summary()
        if memory_summary:
            self._log(f"planning with memory context chars={len(memory_summary)}")
        graph = await PlannerService(self.config).plan(
            run.goal,
            dry_run=run.dry_run,
            memory_summary=memory_summary,
        )
        run.work_packages = apply_shared_file_contract(
            graph.work_packages,
            graph.shared_file_contract,
        )
        run.metadata["task_graph"] = graph.model_dump(mode="json")
        run.metadata["shared_file_contract"] = graph.shared_file_contract.model_dump(mode="json")
        run.metadata["planning_memory_chars"] = len(memory_summary)
        self._write_plan_memory(run, graph.model_dump(mode="json"))
        self._log(f"planned {len(run.work_packages)} work package(s)")
        for index, package in enumerate(run.work_packages, start=1):
            self._log(
                f"  {index}. {package.title} [{package.kind}] owns "
                f"{', '.join(package.ownership)}"
            )
        self._persist(run)
        return {"run": run}

    async def _assign(self, state: GraphState) -> GraphState:
        run = state["run"]
        run.phase = "assign"
        assignments: list[AgentAssignment] = []
        for package in run.work_packages:
            profile_name = package.profile_name or profile_for_kind(package.kind)
            profile = self.config.providers.get(
                profile_name,
                ModelProfile(provider=ProviderName.MOCK, model="codex-worker"),
            )
            if run.dry_run:
                profile = profile.model_copy(update={"provider": ProviderName.MOCK})
            branch = f"more-agents/{run.run_id}/{package.id}"
            worktree = self.root / ".more-agents" / "worktrees" / run.run_id / package.id
            assignments.append(
                AgentAssignment(
                    work_package=package,
                    profile_name=profile_name,
                    profile=profile,
                    branch_name=branch,
                    worktree_path=worktree,
                )
            )
            self._log(
                f"assigned {package.id} -> "
                f"{'mock provider' if run.dry_run else 'codex cli'} "
                f"as {profile_name}"
            )
        run.assignments = assignments
        self._persist(run)
        return {"run": run}

    async def _workers(self, state: GraphState) -> GraphState:
        run = state["run"]
        run.phase = "workers"
        memory_summary = self._worker_context(run)
        runner = WorkerRunner(self.root, self.config, git=self.git, trace=self._log)
        max_parallel = min(max(1, run.max_agents), 10)
        existing_results = {result.assignment_id: result for result in run.results}
        completed = {
            assignment_id
            for assignment_id, result in existing_results.items()
            if result.status == "completed"
        }
        failed = {
            assignment_id
            for assignment_id, result in existing_results.items()
            if result.status != "completed"
        }
        pending = {
            assignment.work_package.id: assignment
            for assignment in run.assignments
            if assignment.work_package.id not in existing_results
        }
        self._log(f"launching {len(pending)} agent(s) with up to {max_parallel} parallel slot(s)")

        async def execute_assignment(index: int, assignment: AgentAssignment):
            self._log(
                f"agent start {assignment.work_package.id}: "
                f"{assignment.work_package.title}"
            )
            provider = self.provider_factory(assignment) if run.dry_run else None
            result = await runner.execute(
                assignment,
                provider=provider,
                memory_summary=memory_summary,
                dry_run=run.dry_run,
            )
            detail = result.commit_hash or "; ".join(result.errors[:1]) or result.summary
            self._log(f"agent done {assignment.work_package.id}: {result.status} {detail}")
            self._write_agent_log(run, assignment, result)
            return index, result

        while pending:
            blocked_by_failed = [
                task_id
                for task_id, assignment in pending.items()
                if any(dependency in failed for dependency in assignment.work_package.depends_on)
            ]
            for task_id in blocked_by_failed:
                assignment = pending.pop(task_id)
                result = AgentResult(
                    assignment_id=task_id,
                    status="failed",
                    summary="Blocked by failed dependency.",
                    branch_name=assignment.branch_name,
                    errors=["One or more dependencies failed."],
                )
                run.results.append(result)
                failed.add(task_id)
                self._write_agent_log(run, assignment, result)

            ready = [
                (index, assignment)
                for index, assignment in enumerate(run.assignments)
                if assignment.work_package.id in pending
                and all(
                    dependency in completed
                    for dependency in assignment.work_package.depends_on
                )
            ][:max_parallel]
            if not ready:
                for task_id, assignment in list(pending.items()):
                    result = AgentResult(
                        assignment_id=task_id,
                        status="failed",
                        summary="Blocked by unsatisfied dependencies.",
                        branch_name=assignment.branch_name,
                        errors=["No runnable dependency wave could be scheduled."],
                    )
                    run.results.append(result)
                    failed.add(task_id)
                    pending.pop(task_id)
                    self._write_agent_log(run, assignment, result)
                break

            tasks = [
                asyncio.create_task(execute_assignment(index, assignment))
                for index, assignment in ready
            ]
            ordered_results: list[AgentResult] = []
            for task in asyncio.as_completed(tasks):
                _, result = await task
                ordered_results.append(result)
            for result in ordered_results:
                pending.pop(result.assignment_id, None)
                run.results.append(result)
                if result.status == "completed":
                    completed.add(result.assignment_id)
                else:
                    failed.add(result.assignment_id)
        run.completed_task_ids = [
            result.assignment_id for result in run.results if result.status == "completed"
        ]
        run.blocked_task_ids = [
            result.assignment_id for result in run.results if result.status != "completed"
        ]
        self._write_worker_memory(run)
        self._persist(run)
        return {"run": run}

    async def _review(self, state: GraphState) -> GraphState:
        run = state["run"]
        run.phase = "review"
        github = GitHubService(run.goal.repo, dry_run=run.dry_run)
        results_by_id = {result.assignment_id: result for result in run.results}
        existing_pr_branches = {pr.branch for pr in run.pull_requests}
        for assignment in run.assignments:
            result = results_by_id.get(assignment.work_package.id)
            if result is None or assignment.branch_name in existing_pr_branches:
                continue
            if result.status != "completed" or not (result.commit_hash or run.dry_run):
                self._log(f"skipping PR for {assignment.work_package.id}: {result.status}")
                continue
            if not run.dry_run and run.goal.repo:
                if not self.git.remote_matches_repo(run.goal.repo):
                    reason = (
                        f"origin remote does not match --repo {run.goal.repo}; "
                        "branch was not pushed"
                    )
                    run.pull_requests.append(
                        github.blocked_pr_state(
                            assignment.branch_name,
                            result.pr_title or assignment.work_package.title,
                            result.pr_body or result.summary,
                            reason,
                            result.commit_hash,
                        )
                    )
                    self._log(f"push blocked for {assignment.branch_name}: {reason}")
                    continue
                push = self.git.push_branch(assignment.branch_name, cwd=assignment.worktree_path)
                if push.returncode != 0:
                    run.pull_requests.append(
                        github.blocked_pr_state(
                            assignment.branch_name,
                            result.pr_title or assignment.work_package.title,
                            result.pr_body or result.summary,
                            push.stderr or push.stdout or "git push failed",
                            result.commit_hash,
                        )
                    )
                    self._log(f"push failed for {assignment.branch_name}")
                    continue
                self._log(f"pushed {assignment.branch_name}")
            title = result.pr_title or assignment.work_package.title
            body = result.pr_body or result.summary
            pr = await github.create_or_update_pr(assignment.branch_name, title, body)
            pr.commit_hash = result.commit_hash
            run.pull_requests.append(pr)
            self._log(f"recorded PR state for {assignment.branch_name}")
        self._persist(run)
        return {"run": run}

    async def _consolidate(self, state: GraphState) -> GraphState:
        run = state["run"]
        run.phase = "consolidate"
        if not run.dry_run:
            consolidator = provider_for(self.config.providers["consolidator"])
            run, messages = await ConsolidationService(
                self.root,
                self.config,
                self.git,
            ).consolidate_agentic(run, consolidator, self.memory.summary())
            for message in messages:
                self._log(f"consolidation: {message}")
            if messages:
                self.memory.append(MemoryEntry(category="merge_history", text="\n".join(messages)))
                self._write_consolidation_memory(run, messages)
            if run.goal.repo and run.consolidated_commit_hashes:
                if self.git.remote_matches_repo(run.goal.repo):
                    push = self.git.push_branch("main", cwd=self.root)
                    if push.returncode == 0:
                        self._log("consolidation: pushed main to origin")
                    else:
                        reason = push.stderr or push.stdout or "git push main failed"
                        self._log(f"consolidation: main push failed: {reason}")
                else:
                    self._log("consolidation: skipped main push because origin did not match repo")
        github = GitHubService(run.goal.repo, dry_run=run.dry_run)
        merged = []
        for pr in run.pull_requests:
            pr.local_integration_succeeded = bool(run.consolidated_commit_hashes)
            merged.append(await github.merge_pr(pr))
        run.pull_requests = merged
        run.completed = all(result.status == "completed" for result in run.results)
        self._log(f"consolidation status: completed={run.completed}")
        self._persist(run)
        return {"run": run}

    async def _remember(self, state: GraphState) -> GraphState:
        run = state["run"]
        run.phase = "remember"
        summary = [
            f"Run `{run.run_id}` completed={run.completed}.",
            f"Work packages: {len(run.work_packages)}.",
            f"Results: {', '.join(result.status for result in run.results)}.",
        ]
        failures = [result for result in run.results if result.status != "completed"]
        if failures:
            summary.append("Failed worker attempts:")
            summary.extend(
                f"- {result.assignment_id}: {'; '.join(result.errors)}" for result in failures
            )
        self.memory.append(MemoryEntry(category="run_status", text="\n".join(summary)))
        report_path = self._write_final_report(run, summary)
        run.metadata["final_report_path"] = str(report_path)
        self._persist(run)
        self._log("memory and run state persisted")
        return {"run": run}

    async def _goal_review(self, state: GraphState) -> GraphState:
        run = state["run"]
        run.phase = "goal_review"
        decision = await self._review_goal_against_plan(run)
        if decision.decision == "continue" and run.iteration >= self.config.max_iterations:
            decision = GoalReviewDecision(
                decision="blocked",
                reason=f"{decision.reason}\nMax iterations reached.",
                new_success_criteria=decision.new_success_criteria,
            )
        run.metadata["goal_review"] = decision.model_dump(mode="json")
        if decision.decision == "complete":
            run.completed = True
            run.phase = "completed"
        elif decision.decision == "blocked":
            run.completed = False
            run.phase = "blocked"
        else:
            run.completed = False
            run.iteration += 1
            run.work_packages = []
            run.assignments = []
            run.completed_task_ids = []
            run.blocked_task_ids = []
            if decision.new_success_criteria:
                run.goal.success_criteria = decision.new_success_criteria
            run.goal.constraints.append(f"Previous goal review: {decision.reason}")
        self.memory.append(MemoryEntry(category="run_status", text=decision.reason))
        self.memory.append(
            MemoryEntry(
                category="decisions",
                text=(
                    f"Goal review for run `{run.run_id}`: {decision.decision}.\n\n"
                    f"{decision.reason}"
                ),
            )
        )
        self._persist(run)
        self._log(f"goal review: {decision.decision} - {decision.reason}")
        return {"run": run}

    async def _review_goal_against_plan(self, run: RunState) -> GoalReviewDecision:
        fallback = self._fallback_goal_review(run)
        if run.dry_run:
            return fallback
        try:
            reviewer = provider_for(self.config.providers["reviewer"])
            return await reviewer.structured(self._goal_review_prompt(run), GoalReviewDecision)
        except Exception as exc:
            fallback.reason = f"{fallback.reason}\nReviewer unavailable: {exc}"
            return fallback

    def _fallback_goal_review(self, run: RunState) -> GoalReviewDecision:
        failures = [result for result in run.results if result.status != "completed"]
        integration_failed = bool(run.metadata.get("integration_command_results"))
        has_integration = bool(run.consolidated_commit_hashes) or run.dry_run
        if not failures and not integration_failed and has_integration:
            return GoalReviewDecision(
                decision="complete",
                reason="All workers completed and integration reached a consolidated state.",
            )
        if run.iteration < self.config.max_iterations:
            reasons = []
            if failures:
                failed_summary = ", ".join(
                    f"{item.assignment_id}={'; '.join(item.errors)}"
                    for item in failures
                )
                reasons.append(
                    "failed workers: "
                    + failed_summary
                )
            if integration_failed:
                reasons.append("integration verification failed")
            if not has_integration:
                reasons.append("no consolidated integration commit")
            return GoalReviewDecision(
                decision="continue",
                reason="; ".join(reasons) or "Plan requirements are not fully met.",
            )
        return GoalReviewDecision(
            decision="blocked",
            reason="Run is blocked or incomplete and max_iterations was reached.",
        )

    def _goal_review_prompt(self, run: RunState) -> str:
        task_graph = run.metadata.get("task_graph", {})
        memory = _truncate(self.memory.summary(), 2000)
        result_summaries = [
            {
                "assignment_id": result.assignment_id,
                "status": result.status,
                "summary": result.summary,
                "errors": result.errors,
                "changed_files": result.changed_files,
            }
            for result in run.results
        ]
        return f"""Review whether the integrated repository satisfies the MORE AGENTS plan.

Goal: {run.goal.idea}
Iteration: {run.iteration} of {self.config.max_iterations}

Memory from `.more-agents/memory`:
{memory or "No prior memory recorded."}

Implementation plan:
{task_graph.get("implementation_plan", "")}

Detailed plan:
{task_graph.get("detailed_plan", "")}

Worker results:
{result_summaries}

Consolidated commits:
{run.consolidated_commit_hashes}

Consolidation metadata:
{run.metadata.get("branch_summaries", [])}
{run.metadata.get("consolidation_synthesis", {})}
{run.metadata.get("integration_command_results", [])}

Return GoalReviewDecision:
- complete only if the integrated repo appears to satisfy the plan
- continue when concrete missing work can be addressed in another iteration
- blocked when failures or missing prerequisites require user intervention
"""

    def _goal_review_route(self, state: GraphState) -> str:
        run = state["run"]
        decision = run.metadata.get("goal_review", {}).get("decision")
        return "continue" if decision == "continue" else "end"

    def _resume_entry_point(self, phase: str) -> str:
        if phase in {"created", "initialize"}:
            return "initialize"
        if phase in {"plan", "assign"}:
            return phase
        if phase == "workers":
            return "workers"
        if phase == "review":
            return "review"
        if phase == "consolidate":
            return "consolidate"
        if phase in {"remember", "goal_review"}:
            return phase
        return "plan"

    def _worker_context(self, run: RunState) -> str:
        task_graph = run.metadata.get("task_graph", {})
        implementation_plan = _truncate(task_graph.get("implementation_plan", ""), 1200)
        detailed_plan = _truncate(task_graph.get("detailed_plan", ""), 1800)
        packages = [
            f"- {package.id}: {package.title} [{package.kind}]"
            for package in run.work_packages
        ]
        return "\n\n".join(
            [
                "Memory files available for reference:\n" + self.memory.reference_text(),
                (
                    "Read these memory files as needed. Do not edit memory files from worker "
                    "worktrees; the parent orchestrator writes memory."
                ),
                f"Iteration: {run.iteration}",
                "Implementation plan:\n" + implementation_plan,
                "Detailed plan:\n" + detailed_plan,
                "All work packages:\n" + "\n".join(packages),
                (
                    "Conflict-first policy: each worker runs in an isolated worktree and "
                    "may edit any safe repository file. Consolidation resolves overlaps."
                ),
            ]
        )

    def _persist(self, run: RunState) -> None:
        run_dir = self.root / ".more-agents" / "runs" / run.run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        payload = run.model_dump(mode="json")
        (run_dir / "state.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _log(self, message: str) -> None:
        if self.progress is not None:
            self.progress(message)
        if self.current_run_id is not None:
            log_dir = self.root / ".more-agents" / "runs" / self.current_run_id / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            with (log_dir / "run.log").open("a", encoding="utf-8") as handle:
                handle.write(f"{message}\n")

    def _write_agent_log(
        self,
        run: RunState,
        assignment: AgentAssignment,
        result,
    ) -> None:
        log_dir = self.root / ".more-agents" / "runs" / run.run_id / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "task": assignment.work_package.model_dump(mode="json"),
            "profile": assignment.profile.model_dump(mode="json"),
            "branch": assignment.branch_name,
            "worktree": str(assignment.worktree_path),
            "result": result.model_dump(mode="json"),
        }
        (log_dir / f"{assignment.work_package.id}.json").write_text(
            json.dumps(payload, indent=2),
            encoding="utf-8",
        )

    def _goal_memory_entry(self, run: RunState) -> str:
        lines = [
            f"Run `{run.run_id}` goal brief.",
            "",
            f"Goal: {run.goal.idea}",
        ]
        if run.goal.repo:
            lines.append(f"Repository: {run.goal.repo}")
        if run.goal.success_criteria:
            lines.extend(["", "Success criteria:"])
            lines.extend(f"- {item}" for item in run.goal.success_criteria)
        if run.goal.constraints:
            lines.extend(["", "Constraints:"])
            lines.extend(f"- {item}" for item in run.goal.constraints)
        lines.extend(
            [
                "",
                "Memory usage:",
                "- Planning should use durable memory before decomposing work.",
                "- Workers should read memory files when they need project context.",
                "- The parent orchestrator owns all memory writes.",
            ]
        )
        return "\n".join(lines)

    def _write_plan_memory(self, run: RunState, task_graph: dict) -> None:
        packages = [
            f"- {package.id}: {package.title} [{package.kind}] "
            f"depends_on={package.depends_on or []}; acceptance="
            f"{'; '.join(package.acceptance_criteria)}"
            for package in run.work_packages
        ]
        self.memory.append(
            MemoryEntry(
                category="architecture",
                text="\n\n".join(
                    [
                        f"Architecture plan for run `{run.run_id}`.",
                        "Implementation plan:\n"
                        + str(task_graph.get("implementation_plan", "")),
                        "Detailed plan:\n" + str(task_graph.get("detailed_plan", "")),
                    ]
                ),
            )
        )
        self.memory.append(
            MemoryEntry(
                category="decisions",
                text="\n".join(
                    [
                        f"Planning decisions for run `{run.run_id}`.",
                        "Work packages:",
                        *packages,
                        "",
                        "Parallelization:",
                        "Packages without dependencies may run together. Dependencies are "
                        "treated as required sequencing.",
                    ]
                ),
            )
        )

    def _write_worker_memory(self, run: RunState) -> None:
        if not run.results:
            return
        by_id = {assignment.work_package.id: assignment for assignment in run.assignments}
        lines = [f"Worker output ledger for run `{run.run_id}`."]
        for result in run.results:
            assignment = by_id.get(result.assignment_id)
            title = assignment.work_package.title if assignment else result.assignment_id
            lines.extend(
                [
                    "",
                    f"### {result.assignment_id}: {title}",
                    f"Status: {result.status}",
                    f"Summary: {result.summary or 'No summary returned.'}",
                ]
            )
            if result.changed_files:
                lines.append("Changed files:")
                lines.extend(f"- {path}" for path in result.changed_files[:40])
            if result.commit_hash:
                lines.append(f"Commit: {result.commit_hash}")
            if result.errors:
                lines.append("Errors:")
                lines.extend(f"- {error}" for error in result.errors[:5])
            codex_outputs = [
                output
                for output in (item.stdout.strip() for item in result.command_results)
                if output
            ]
            if codex_outputs:
                lines.append("Codex output excerpt:")
                lines.append(_truncate(codex_outputs[0], 1200))
        self.memory.append(MemoryEntry(category="agent_ledger", text="\n".join(lines)))

    def _write_consolidation_memory(self, run: RunState, messages: list[str]) -> None:
        changed_files = run.metadata.get("consolidated_changed_files", [])
        branch_summaries = run.metadata.get("branch_summaries", [])
        self.memory.append(
            MemoryEntry(
                category="architecture",
                text="\n".join(
                    [
                        f"Consolidated architecture state for run `{run.run_id}`.",
                        "Consolidation messages:",
                        *[f"- {message}" for message in messages],
                        "",
                        "Integrated files:",
                        *[f"- {path}" for path in changed_files[:80]],
                    ]
                ),
            )
        )
        self.memory.append(
            MemoryEntry(
                category="decisions",
                text="\n".join(
                    [
                        f"Integration decisions for run `{run.run_id}`.",
                        "Branch summaries:",
                        _truncate(json.dumps(branch_summaries, indent=2), 2500),
                    ]
                ),
            )
        )

    def _write_final_report(self, run: RunState, summary: list[str]) -> Path:
        run_dir = self.root / ".more-agents" / "runs" / run.run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        report = run_dir / "final-report.md"
        lines = [
            f"# MORE AGENTS Run {run.run_id}",
            "",
            *summary,
            "",
            "## Pull Requests",
        ]
        for pr in run.pull_requests:
            lines.append(f"- {pr.url or pr.branch}: merged={pr.merged}")
            if pr.blocked_reason:
                lines.append(f"  blocked: {pr.blocked_reason}")
        lines.extend(["", "## Consolidated Changes"])
        for path in run.metadata.get("consolidated_changed_files", []):
            lines.append(f"- {path}")
        report.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return report
