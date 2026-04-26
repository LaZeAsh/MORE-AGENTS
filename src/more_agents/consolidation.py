from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

from more_agents.config import AppConfig
from more_agents.git_service import GitService
from more_agents.models import (
    AgentAssignment,
    AgentResult,
    CommandResult,
    ModelProfile,
    ProviderName,
    RunState,
    TaskKind,
    WorkPackage,
)
from more_agents.providers import ModelProvider, ProviderError
from more_agents.worker import WorkerRunner


class ConsolidationService:
    def __init__(self, root: Path, config: AppConfig, git: GitService | None = None) -> None:
        self.root = root
        self.config = config
        self.git = git or GitService(root)

    def consolidate(self, run: RunState) -> tuple[RunState, list[str]]:
        return self._consolidate(run, provider=None, memory_summary="")

    async def consolidate_agentic(
        self,
        run: RunState,
        provider: ModelProvider | None,
        memory_summary: str,
    ) -> tuple[RunState, list[str]]:
        return await asyncio.to_thread(
            self._consolidate,
            run,
            provider,
            memory_summary,
        )

    def _consolidate(
        self,
        run: RunState,
        provider: ModelProvider | None,
        memory_summary: str,
    ) -> tuple[RunState, list[str]]:
        messages: list[str] = []
        successful = [
            result
            for result in run.results
            if result.status == "completed" and result.branch_name and result.commit_hash
        ]
        if not successful:
            messages.append("No successful worker branches to consolidate.")
            return run, messages

        original_branch = self.git.current_branch() or "main"
        integration_branch = f"more-agents/{run.run_id}/integration-{run.iteration}"
        self.git.create_or_reset_branch(integration_branch, "main")
        messages.append(f"Created integration branch {integration_branch}.")
        merged_count = 0
        conflict_count = 0

        try:
            for result in successful:
                merge = self.git.merge_no_ff(
                    result.branch_name or "",
                    f"Merge {result.branch_name} into {integration_branch}",
                )
                if merge.returncode != 0:
                    resolved, message = self._resolve_conflict(
                        run,
                        result,
                        merge,
                        provider,
                        memory_summary,
                    )
                    messages.append(message)
                    if resolved:
                        merged_count += 1
                        continue
                    self.git.abort_merge()
                    result.status = "failed"
                    result.errors.append(merge.stderr or merge.stdout or "Merge failed.")
                    messages.append(f"Conflict while merging {result.branch_name}.")
                    conflict_count += 1
                    continue
                messages.append(f"Merged {result.branch_name}.")
                merged_count += 1

            if conflict_count:
                messages.append("Consolidation blocked because one or more branches conflicted.")
                return run, messages
            if merged_count == 0:
                messages.append("Consolidation blocked because no branches merged cleanly.")
                return run, messages

            synthesis_message = self._synthesize_integration(
                run,
                successful,
                provider,
                memory_summary,
            )
            if synthesis_message:
                messages.append(synthesis_message)

            command_results = self._run_verification()
            failed = [item for item in command_results if item.return_code != 0]
            if failed:
                messages.append("Integration verification failed.")
                run.metadata["integration_command_results"] = [
                    item.model_dump(mode="json") for item in command_results
                ]
                return run, messages

            commit_hash = self.git.current_commit()
            if commit_hash:
                run.consolidated_commit_hashes.append(commit_hash)
                run.metadata["consolidated_changed_files"] = self._changed_files_from_main(
                    commit_hash
                )
                messages.append(f"Integration commit {commit_hash}.")

            main_merge = self._merge_integration_to_main(integration_branch)
            if main_merge:
                messages.append(main_merge)
        finally:
            self.git.checkout(original_branch)
        return run, messages

    def _synthesize_integration(
        self,
        run: RunState,
        successful: list[AgentResult],
        provider: ModelProvider | None,
        memory_summary: str,
    ) -> str | None:
        summaries = self._branch_summaries(successful)
        run.metadata["branch_summaries"] = summaries
        if provider is None:
            return "Recorded branch summaries; no consolidator provider configured."
        prompt = self._synthesis_prompt(run, summaries, memory_summary)
        try:
            decision = _run_async_structured(provider, prompt)
        except (ProviderError, ValueError) as exc:
            return f"Consolidator synthesis skipped: {exc}"
        if decision.status != "completed":
            return f"Consolidator synthesis did not complete: {'; '.join(decision.errors)}"

        package = WorkPackage(
            id=f"consolidate-{run.run_id}-{run.iteration}",
            title="Synthesize integrated implementation",
            description=(
                "Rewrite the integration branch to align merged worker output "
                "with the plan."
            ),
            kind=TaskKind.CONSOLIDATION,
            ownership=["**/*"],
            acceptance_criteria=["Integrated output satisfies the implementation plan."],
        )
        assignment = AgentAssignment(
            work_package=package,
            profile_name="consolidator",
            profile=ModelProfile(provider=ProviderName.MOCK, model="consolidator"),
            branch_name=f"more-agents/{run.run_id}/integration-{run.iteration}",
            worktree_path=self.root,
        )
        apply_error = WorkerRunner(self.root, self.config, self.git)._validate_and_apply_result(
            self.root,
            decision,
            assignment,
        )
        if apply_error:
            return f"Consolidator synthesis produced invalid operations: {apply_error}"
        if self.git.has_changes(cwd=self.root):
            commit_hash = self.git.commit_all(
                f"Synthesize integrated implementation for {run.run_id}",
                cwd=self.root,
            )
            run.metadata["consolidation_synthesis"] = {
                "commit_hash": commit_hash,
                "summary": decision.summary,
            }
            return f"Consolidator synthesized integration commit {commit_hash}."
        run.metadata["consolidation_synthesis"] = {"summary": decision.summary}
        return "Consolidator reviewed integration without additional changes."

    def _resolve_conflict(
        self,
        run: RunState,
        result: AgentResult,
        merge: subprocess.CompletedProcess[str],
        provider: ModelProvider | None,
        memory_summary: str,
    ) -> tuple[bool, str]:
        if provider is None:
            return False, "Conflict requires consolidator provider."
        conflict_files = self._conflict_files()
        if not conflict_files:
            return False, "Merge failed but no conflicted files were reported."
        prompt = self._conflict_prompt(run, result, conflict_files, merge, memory_summary)
        try:
            decision = _run_async_structured(provider, prompt)
        except (ProviderError, ValueError) as exc:
            return False, f"Consolidator failed: {exc}"

        package = WorkPackage(
            id=f"consolidate-{result.assignment_id}",
            title="Resolve integration conflict",
            description="Resolve conflicted files in the integration branch.",
            kind=TaskKind.CONSOLIDATION,
            ownership=conflict_files,
            acceptance_criteria=["Conflicts are resolved and integration verification passes."],
        )
        assignment = AgentAssignment(
            work_package=package,
            profile_name="consolidator",
            profile=ModelProfile(provider=ProviderName.MOCK, model="consolidator"),
            branch_name=result.branch_name or "",
            worktree_path=self.root,
        )
        apply_error = WorkerRunner(self.root, self.config, self.git)._validate_and_apply_result(
            self.root,
            decision,
            assignment,
        )
        if apply_error:
            return False, f"Consolidator produced invalid conflict resolution: {apply_error}"
        commit_hash = self.git.commit_all(
            f"Resolve conflicts for {result.branch_name}",
            cwd=self.root,
        )
        if not commit_hash:
            return False, "Consolidator did not produce a conflict-resolution commit."
        run.metadata.setdefault("consolidation_resolutions", []).append(
            {
                "branch": result.branch_name,
                "commit_hash": commit_hash,
                "files": conflict_files,
                "summary": decision.summary,
            }
        )
        return True, f"Consolidator resolved conflict for {result.branch_name}."

    def _conflict_files(self) -> list[str]:
        result = self.git.run(
            ["diff", "--name-only", "--diff-filter=U"],
            check=False,
        )
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def _branch_summaries(self, results: list[AgentResult]) -> list[dict[str, object]]:
        summaries: list[dict[str, object]] = []
        for result in results:
            if not result.branch_name:
                continue
            stat = self.git.run(
                ["diff", "--stat", "main", result.branch_name],
                check=False,
            )
            files = self.git.run(
                ["diff", "--name-only", "main", result.branch_name],
                check=False,
            )
            summaries.append(
                {
                    "assignment_id": result.assignment_id,
                    "branch": result.branch_name,
                    "commit_hash": result.commit_hash,
                    "summary": result.summary,
                    "changed_files": [
                        line.strip() for line in files.stdout.splitlines() if line.strip()
                    ],
                    "diff_stat": stat.stdout.strip(),
                }
            )
        return summaries

    def _synthesis_prompt(
        self,
        run: RunState,
        branch_summaries: list[dict[str, object]],
        memory_summary: str,
    ) -> str:
        task_graph = run.metadata.get("task_graph", {})
        return f"""Synthesize a MORE AGENTS integration branch.

The worker branches have already been merged as far as git allowed. Your job is
to inspect the branch summaries and implementation plan, then optionally emit
complete-file operations that make the integrated tree coherent.

Implementation plan:
{task_graph.get("implementation_plan", "")}

Detailed plan:
{task_graph.get("detailed_plan", "")}

Branch summaries:
{branch_summaries}

Parent memory from `.more-agents/memory`:
{memory_summary}

Return an AgentResult. Use status completed. If no edits are needed, return an
empty file_operations list and explain why in summary. Preserve durable memory
decisions when choosing the integrated result.
"""

    def _conflict_prompt(
        self,
        run: RunState,
        result: AgentResult,
        conflict_files: list[str],
        merge: subprocess.CompletedProcess[str],
        memory_summary: str,
    ) -> str:
        chunks: list[str] = []
        for path in conflict_files:
            target = self.root / path
            if target.exists():
                chunks.append(f"--- {path} ---\n{target.read_text(encoding='utf-8')[:8000]}")
        return f"""Resolve integration merge conflicts for MORE AGENTS.

Run: {run.run_id}
Branch: {result.branch_name}
Worker summary: {result.summary}
Merge stdout:
{merge.stdout}
Merge stderr:
{merge.stderr}

Parent memory from `.more-agents/memory`:
{memory_summary}

Conflicted files:
{chr(10).join(chunks)}

Return an AgentResult with status completed and file_operations containing
complete resolved file contents. Preserve durable memory decisions while resolving
conflicts.
"""

    def _merge_integration_to_main(self, integration_branch: str) -> str | None:
        self.git.checkout("main")
        merge = self.git.merge_no_ff(
            integration_branch,
            f"Merge {integration_branch} into main",
        )
        if merge.returncode != 0:
            self.git.abort_merge()
            return merge.stderr or merge.stdout or "Main merge failed."
        return f"Merged {integration_branch} into main."

    def _changed_files_from_main(self, commit_hash: str) -> list[str]:
        result = self.git.run(["diff", "--name-only", "main", commit_hash], check=False)
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def _run_verification(self) -> list[CommandResult]:
        results: list[CommandResult] = []
        for command in self.config.test_commands:
            completed = subprocess.run(
                command,
                cwd=self.root,
                shell=True,
                text=True,
                capture_output=True,
                check=False,
            )
            results.append(
                CommandResult(
                    command=command,
                    return_code=completed.returncode,
                    stdout=completed.stdout,
                    stderr=completed.stderr,
                )
            )
        return results


def _run_async_structured(provider: ModelProvider, prompt: str) -> AgentResult:
    import asyncio

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(provider.structured(prompt, AgentResult))
    raise ProviderError(f"Cannot run consolidator synchronously inside running loop {loop}.")
