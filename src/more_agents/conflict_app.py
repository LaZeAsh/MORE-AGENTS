from __future__ import annotations

import json
from pathlib import Path

from more_agents.codex import CodexRunner
from more_agents.config import AppConfig
from more_agents.conflict_analysis import analyze_pr, analyze_repository
from more_agents.conflict_report import status_comment, write_checklist
from more_agents.conflict_workspace import (
    ConflictWorkspace,
    commit_all,
    conflict_files,
    current_sha,
    has_changes,
    merge_pr_head,
    push_head,
    remove_dependency_artifacts,
)
from more_agents.github import GitHubService
from more_agents.github_app import GitHubAppAuthenticator, mention_command
from more_agents.memory import MarkdownMemory
from more_agents.models import (
    CommandResult,
    ConflictChecklistItem,
    ConflictRunState,
    MemoryEntry,
    MentionedPullRequest,
    ProjectGoal,
)


class ConflictWebhookApp:
    def __init__(self, root: Path, config: AppConfig) -> None:
        self.root = root
        self.config = config
        self.auth = GitHubAppAuthenticator(config.github_app)

    async def handle(
        self,
        *,
        event: str,
        delivery_id: str,
        payload: dict,
    ) -> ConflictRunState | None:
        if event != "issue_comment" or payload.get("action") != "created":
            return None
        issue = payload.get("issue") or {}
        if not issue.get("pull_request"):
            return None
        comment = payload.get("comment") or {}
        command = mention_command(
            comment.get("body") or "",
            self.config.github_app.mention_name,
            self.config.github_app.allowed_commands,
        )
        if command is None:
            return None
        installation_id = int((payload.get("installation") or {})["id"])
        token = (await self.auth.installation_token(installation_id)).token
        repo = (payload.get("repository") or {})["full_name"]
        github = GitHubService(repo, token=token)
        pr = await github.mentioned_pull_request(
            int(issue["number"]),
            comment_id=comment.get("id"),
            comment_body=comment.get("body") or "",
            comment_author=(comment.get("user") or {}).get("login"),
            installation_id=installation_id,
            delivery_id=delivery_id,
        )
        run = self._new_run(repo, pr)
        await self._upsert_comment(github, run)
        await self._post_status(github, run, "pending", "Mention received.")
        await self._process_run(run, github, token)
        return run

    async def _process_run(
        self,
        run: ConflictRunState,
        github: GitHubService,
        token: str,
    ) -> None:
        workspace_manager = ConflictWorkspace(self.root, self.config.conflicts, token=token)
        workspace: Path | None = None
        try:
            run.phase = "analyzing"
            run.checklist.status = "analyzing"
            self._persist(run)
            workspace = workspace_manager.prepare(run.pr)
            run.workspace_path = workspace
            install_results = workspace_manager.install_dependencies(workspace)
            _raise_if_failed(install_results, "Dependency installation failed.")
            run.repository_analysis = analyze_repository(workspace)
            run.pr_analysis = analyze_pr(run.pr)
            self._write_memory(run)
            write_checklist(run)
            await self._upsert_comment(github, run)
            await self._post_status(github, run, "pending", "Repository and PR analyzed.")

            run.phase = "resolving"
            run.checklist.status = "resolving"
            merge_result = merge_pr_head(workspace, run.pr)
            conflicts = conflict_files(workspace)
            run.checklist.conflict_files = conflicts
            if merge_result.returncode != 0 and conflicts:
                await self._resolve_conflicts(
                    run,
                    workspace,
                    merge_result.stdout,
                    merge_result.stderr,
                )
            elif merge_result.returncode != 0:
                raise RuntimeError(
                    merge_result.stderr or merge_result.stdout or "Local merge failed."
                )
            await self._upsert_comment(github, run)

            checks = workspace_manager.check_commands(workspace, self.config.test_commands)
            if _failed(checks):
                await self._repair_after_verification(run, workspace, checks)
                checks = workspace_manager.check_commands(workspace, self.config.test_commands)
            _raise_if_failed(checks, "Verification failed after repair attempts.")
            run.checklist.verification = checks

            remove_dependency_artifacts(workspace)
            if has_changes(workspace):
                commit_all(workspace, f"Resolve PR #{run.pr.number} with MORE AGENTS")
            await self._publish_and_merge(github, run, workspace)
            run.phase = "merged"
            run.completed = True
            run.checklist.status = "merged"
            run.checklist.merged_sha = current_sha(workspace)
            run.checklist.resolution_summary = "PR verified and merged by MORE AGENTS."
            await self._post_status(github, run, "success", "Verified and merged.")
        except Exception as exc:
            run.phase = "blocked"
            run.completed = True
            run.checklist.status = "blocked"
            run.checklist.blocked_reason = str(exc)
            await self._post_status(github, run, "failure", "Blocked.")
        finally:
            if workspace is not None:
                warning = workspace_manager.cleanup(workspace)
                if warning:
                    run.metadata["cleanup_warning"] = warning
            write_checklist(run)
            self._persist(run)
            await self._upsert_comment(github, run)

    async def _resolve_conflicts(
        self,
        run: ConflictRunState,
        workspace: Path,
        merge_stdout: str,
        merge_stderr: str,
    ) -> None:
        prompt = self._codex_prompt(
            run,
            "Resolve the merge conflicts in this PR integration branch.",
            merge_stdout=merge_stdout,
            merge_stderr=merge_stderr,
        )
        result = await CodexRunner(self.config.codex).run(workspace, prompt)
        run.metadata.setdefault("codex_results", []).append(result.to_command_result().model_dump())
        remaining = conflict_files(workspace)
        if result.return_code != 0 or remaining:
            raise RuntimeError(
                "Codex did not resolve all conflicts. "
                f"Remaining files: {', '.join(remaining) or 'unknown'}"
            )
        remove_dependency_artifacts(workspace)
        commit_all(workspace, f"Resolve merge conflicts for PR #{run.pr.number}")
        run.checklist.resolution_summary = "Codex resolved merge conflicts."

    async def _repair_after_verification(
        self,
        run: ConflictRunState,
        workspace: Path,
        checks: list[CommandResult],
    ) -> None:
        for attempt in range(1, self.config.conflicts.repair_attempts + 1):
            prompt = self._codex_prompt(
                run,
                f"Repair verification failures after local merge. Attempt {attempt}.",
                verification=checks,
            )
            result = await CodexRunner(self.config.codex).run(workspace, prompt)
            run.metadata.setdefault("codex_results", []).append(
                result.to_command_result().model_dump()
            )
            if result.return_code != 0:
                continue
            remove_dependency_artifacts(workspace)
            if has_changes(workspace):
                commit_all(workspace, f"Repair verification for PR #{run.pr.number}")
            return

    async def _publish_and_merge(
        self,
        github: GitHubService,
        run: ConflictRunState,
        workspace: Path,
    ) -> None:
        if has_changes(workspace) or run.checklist.conflict_files:
            if run.pr.head_writable:
                push = push_head(workspace, run.pr)
                _raise_if_failed([push], "Failed to push resolution to PR branch.")
            else:
                branch = f"more-agents/pr-{run.pr.number}-resolution"
                push = _push_resolution_branch(workspace, branch)
                _raise_if_failed([push], "Failed to push replacement resolution branch.")
                replacement = await github.create_or_update_pr(
                    branch,
                    f"MORE AGENTS resolution for PR #{run.pr.number}",
                    status_comment(run),
                )
                raise RuntimeError(
                    "PR head is not writable. Opened replacement resolution PR: "
                    f"{replacement.url or branch}"
                )
        await github.merge_pr_number(
            run.pr.number,
            sha=run.pr.head.sha if not run.checklist.conflict_files else None,
            commit_title=f"Merge PR #{run.pr.number}: {run.pr.title}",
        )

    async def _post_status(
        self,
        github: GitHubService,
        run: ConflictRunState,
        state: str,
        description: str,
    ) -> None:
        try:
            await github.create_status(run.pr.head.sha, state, description)
        except Exception as exc:
            run.metadata.setdefault("status_update_warnings", []).append(str(exc))

    async def _upsert_comment(self, github: GitHubService, run: ConflictRunState) -> None:
        body = status_comment(run)
        if run.status_comment_id:
            await github.update_comment(run.status_comment_id, body)
            return
        run.status_comment_id = await github.create_comment(run.pr.number, body)

    def _new_run(self, repo: str, pr: MentionedPullRequest) -> ConflictRunState:
        checklist = ConflictChecklistItem(
            pr_number=pr.number,
            title=pr.title,
            webhook_delivery_id=pr.delivery_id,
        )
        return ConflictRunState(repo=repo, pr=pr, root=self.root, checklist=checklist)

    def _persist(self, run: ConflictRunState) -> None:
        run_dir = run.root / ".more-agents" / "runs" / run.run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "state.json").write_text(
            json.dumps(run.model_dump(mode="json"), indent=2),
            encoding="utf-8",
        )

    def _write_memory(self, run: ConflictRunState) -> None:
        memory = MarkdownMemory(self.root)
        memory.initialize(ProjectGoal(idea=f"Merge mentioned PRs for {run.repo}", repo=run.repo))
        if run.repository_analysis:
            memory.append(
                MemoryEntry(
                    category="architecture",
                    text=(
                        f"Repository analysis for PR #{run.pr.number}.\n\n"
                        + run.repository_analysis.summary
                    ),
                )
            )
        if run.pr_analysis:
            memory.append(
                MemoryEntry(
                    category="merge_history",
                    text=f"PR analysis for #{run.pr.number}.\n\n{run.pr_analysis.objective}",
                )
            )

    def _codex_prompt(
        self,
        run: ConflictRunState,
        task: str,
        *,
        merge_stdout: str = "",
        merge_stderr: str = "",
        verification: list[CommandResult] | None = None,
    ) -> str:
        verification_text = "\n\n".join(
            f"Command: {item.command}\nExit: {item.return_code}\n"
            f"Stdout:\n{item.stdout[-3000:]}\nStderr:\n{item.stderr[-3000:]}"
            for item in verification or []
        )
        return f"""You are MORE AGENTS resolving a GitHub PR in an isolated local clone.

Task:
{task}

Repository objective:
{run.repository_analysis.summary if run.repository_analysis else ""}

PR objective:
{run.pr_analysis.objective if run.pr_analysis else run.pr.title}

Conflict files:
{chr(10).join(run.checklist.conflict_files)}

Merge stdout:
{merge_stdout}

Merge stderr:
{merge_stderr}

Verification failures:
{verification_text}

Rules:
- Edit files directly in this clone.
- Resolve in favor of the repository objective and the PR objective together.
- Run lightweight checks if useful, but the harness will run configured verification.
- Do not edit .git or .more-agents runtime state.
- Do not invent success; leave the tree in a genuinely mergeable, compiling state.
"""


def _failed(results: list[CommandResult]) -> bool:
    return any(item.return_code != 0 for item in results)


def _raise_if_failed(results: list[CommandResult], message: str) -> None:
    failed = [item for item in results if item.return_code != 0]
    if not failed:
        return
    details = "\n\n".join(
        f"Command: {item.command}\nExit: {item.return_code}\n"
        f"Stdout:\n{item.stdout[-2000:]}\nStderr:\n{item.stderr[-2000:]}"
        for item in failed
    )
    raise RuntimeError(f"{message}\n{details}")


def _push_resolution_branch(workspace: Path, branch: str) -> CommandResult:
    import subprocess

    completed = subprocess.run(
        f"git push origin HEAD:{branch}",
        cwd=workspace,
        shell=True,
        text=True,
        capture_output=True,
        check=False,
    )
    return CommandResult(
        command=f"git push origin HEAD:{branch}",
        return_code=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )
