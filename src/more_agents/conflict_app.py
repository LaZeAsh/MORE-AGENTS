from __future__ import annotations

import json
import time
from pathlib import Path

from more_agents.codex import CodexRunner
from more_agents.config import AppConfig
from more_agents.conflict_analysis import analyze_pr, analyze_repository, build_pr_diff_context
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
        existing = self._find_run_by_delivery(delivery_id)
        if existing is not None:
            return existing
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
        lock_path = self._acquire_pr_lock(repo, pr.number, delivery_id)
        if lock_path is None:
            run.completed = True
            run.phase = "blocked"
            run.checklist.status = "blocked"
            run.checklist.blocked_reason = "Another MORE AGENTS run is already processing this PR."
            run.checklist.resolution_summary = run.checklist.blocked_reason
            self._persist(run)
            await self._upsert_comment(github, run)
            return run
        await self._upsert_comment(github, run)
        await self._post_status(github, run, "pending", "Mention received.")
        try:
            await self._process_run(run, github, token)
        finally:
            self._release_pr_lock(lock_path)
        return run

    async def _process_run(
        self,
        run: ConflictRunState,
        github: GitHubService,
        token: str,
    ) -> None:
        workspace_manager = ConflictWorkspace(self.root, self.config.conflicts, token=token)
        memory = MarkdownMemory(self.root)
        memory.initialize(ProjectGoal(idea=f"Merge mentioned PRs for {run.repo}", repo=run.repo))
        workspace: Path | None = None
        try:
            await self._progress(
                github,
                run,
                phase="cloning",
                status="analyzing",
                summary="Cloning the repository into an isolated workspace.",
            )
            workspace = workspace_manager.prepare(run.pr)
            run.workspace_path = workspace
            if self.config.conflicts.install_dependencies:
                await self._progress(
                    github,
                    run,
                    phase="installing",
                    status="analyzing",
                    summary="Installing dependencies with locked package-manager commands.",
                )
                install_results = workspace_manager.install_dependencies(workspace)
                run.checklist.dependency_installation = install_results
                if _failed(install_results):
                    run.checklist.setup_warnings.append(
                        _failure_summary(
                            install_results,
                            "Dependency installation failed; continuing to resolve conflicts.",
                        )
                    )
                    if self.config.conflicts.require_dependency_installation:
                        _raise_if_failed(install_results, "Dependency installation failed.")
            else:
                run.metadata["dependency_installation"] = {"skipped": True}
            await self._progress(
                github,
                run,
                phase="analyzing",
                status="analyzing",
                summary="Analyzing repository structure and the mentioned PR.",
            )
            run.repository_analysis = analyze_repository(workspace)
            run.pr_analysis = analyze_pr(
                run.pr,
                diff_context=build_pr_diff_context(workspace, run.pr),
            )
            self._write_memory(run, memory)
            await self._post_status(github, run, "pending", "Repository and PR analyzed.")

            await self._progress(
                github,
                run,
                phase="merging",
                status="resolving",
                summary="Attempting a real local merge of the PR branch.",
            )
            merge_result = merge_pr_head(workspace, run.pr)
            conflicts = conflict_files(workspace)
            run.checklist.conflict_files = conflicts
            pushed_sha: str | None = None
            if merge_result.returncode != 0 and conflicts:
                pushed_sha = await self._resolve_conflicts(
                    github,
                    run,
                    workspace,
                    memory,
                    merge_result.stdout,
                    merge_result.stderr,
                )
            elif merge_result.returncode != 0:
                raise RuntimeError(
                    merge_result.stderr or merge_result.stdout or "Local merge failed."
                )

            await self._progress(
                github,
                run,
                phase="verifying",
                status="resolving",
                summary="Running verification checks before merge.",
            )
            checks = workspace_manager.check_commands(workspace, self.config.test_commands)
            if _failed(checks):
                repair_sha = await self._repair_after_verification(
                    github,
                    run,
                    workspace,
                    memory,
                    checks,
                )
                pushed_sha = pushed_sha or repair_sha
                checks = workspace_manager.check_commands(workspace, self.config.test_commands)
            _raise_if_failed(checks, "Verification failed after repair attempts.")
            run.checklist.verification = checks

            remove_dependency_artifacts(workspace)
            if has_changes(workspace):
                pushed_sha = commit_all(workspace, f"Resolve PR #{run.pr.number} with MORE AGENTS")
            self._write_resolution_memory(memory, run, workspace)
            await self._progress(
                github,
                run,
                phase="verified",
                status="verified",
                summary="Verification passed; publishing any fixes and merging through GitHub.",
            )
            await self._publish_and_merge(github, run, workspace, pushed_sha=pushed_sha)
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
        github: GitHubService,
        run: ConflictRunState,
        workspace: Path,
        memory: MarkdownMemory,
        merge_stdout: str,
        merge_stderr: str,
    ) -> str | None:
        attempts = max(1, self.config.conflicts.repair_attempts)
        prior_attempts: list[str] = []
        for attempt in range(1, attempts + 1):
            await self._progress(
                github,
                run,
                phase="resolving",
                status="resolving",
                summary=f"Resolving merge conflicts with Codex, attempt {attempt} of {attempts}.",
            )
            prompt = self._codex_prompt(
                run,
                "Resolve the merge conflicts in this PR integration branch.",
                merge_stdout=merge_stdout,
                merge_stderr=merge_stderr,
                memory_summary=memory.summary(),
                previous_attempts=prior_attempts,
            )
            result = await CodexRunner(self.config.codex).run(workspace, prompt)
            command_result = result.to_command_result()
            run.metadata.setdefault("codex_results", []).append(command_result.model_dump())
            remaining = conflict_files(workspace)
            if result.return_code == 0 and not remaining:
                remove_dependency_artifacts(workspace)
                sha = commit_all(workspace, f"Resolve merge conflicts for PR #{run.pr.number}")
                run.checklist.resolution_summary = "Codex resolved merge conflicts."
                return sha
            prior_attempts.append(
                "\n".join(
                    [
                        f"Attempt {attempt} exit code: {result.return_code}",
                        f"Remaining conflict files: {', '.join(remaining) or 'unknown'}",
                        f"Stdout:\n{command_result.stdout[-2000:]}",
                        f"Stderr:\n{command_result.stderr[-2000:]}",
                    ]
                )
            )
        remaining = conflict_files(workspace)
        raise RuntimeError(
            "Codex did not resolve all conflicts after "
            f"{attempts} attempt(s). Remaining files: {', '.join(remaining) or 'unknown'}"
        )

    async def _repair_after_verification(
        self,
        github: GitHubService,
        run: ConflictRunState,
        workspace: Path,
        memory: MarkdownMemory,
        checks: list[CommandResult],
    ) -> str | None:
        for attempt in range(1, self.config.conflicts.repair_attempts + 1):
            await self._progress(
                github,
                run,
                phase="repairing",
                status="resolving",
                summary=(
                    "Repairing verification failures with Codex, "
                    f"attempt {attempt} of {self.config.conflicts.repair_attempts}."
                ),
            )
            prompt = self._codex_prompt(
                run,
                f"Repair verification failures after local merge. Attempt {attempt}.",
                verification=checks,
                memory_summary=memory.summary(),
            )
            result = await CodexRunner(self.config.codex).run(workspace, prompt)
            run.metadata.setdefault("codex_results", []).append(
                result.to_command_result().model_dump()
            )
            if result.return_code != 0:
                continue
            remove_dependency_artifacts(workspace)
            if has_changes(workspace):
                return commit_all(workspace, f"Repair verification for PR #{run.pr.number}")
            return None
        return None

    async def _publish_and_merge(
        self,
        github: GitHubService,
        run: ConflictRunState,
        workspace: Path,
        *,
        pushed_sha: str | None,
    ) -> None:
        should_push = bool(pushed_sha or run.checklist.conflict_files)
        merge_sha = current_sha(workspace) if should_push else run.pr.head.sha
        if should_push:
            if run.pr.head_writable:
                push = push_head(workspace, run.pr)
                _raise_if_failed([push], "Failed to push resolution to PR branch.")
                merge_sha = current_sha(workspace)
            else:
                branch = f"more-agents/pr-{run.pr.number}-resolution"
                push = _push_resolution_branch(workspace, branch)
                _raise_if_failed([push], "Failed to push replacement resolution branch.")
                replacement = await github.create_or_update_pr(
                    branch,
                    f"MORE AGENTS resolution for PR #{run.pr.number}",
                    status_comment(run),
                    base=run.pr.base.ref,
                )
                if replacement.blocked_reason:
                    raise RuntimeError(
                        "PR head is not writable and replacement PR could not be created. "
                        f"{replacement.blocked_reason}"
                    )
                if not replacement.number:
                    raise RuntimeError(
                        "PR head is not writable and GitHub did not return a replacement PR "
                        f"number for {replacement.url or branch}."
                    )
                run.metadata["replacement_pr"] = replacement.model_dump(mode="json")
                await github.merge_pr_number(
                    replacement.number,
                    sha=current_sha(workspace),
                    commit_title=(
                        f"Merge MORE AGENTS resolution for PR #{run.pr.number}: {run.pr.title}"
                    ),
                )
                return
        await github.merge_pr_number(
            run.pr.number,
            sha=merge_sha,
            commit_title=f"Merge PR #{run.pr.number}: {run.pr.title}",
        )

    async def _progress(
        self,
        github: GitHubService,
        run: ConflictRunState,
        *,
        phase: str,
        status: str,
        summary: str,
    ) -> None:
        run.phase = phase
        run.checklist.status = status  # type: ignore[assignment]
        run.checklist.resolution_summary = summary
        write_checklist(run)
        self._persist(run)
        await self._upsert_comment(github, run)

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

    def _find_run_by_delivery(self, delivery_id: str) -> ConflictRunState | None:
        if not delivery_id:
            return None
        runs_dir = self.root / ".more-agents" / "runs"
        if not runs_dir.exists():
            return None
        for path in runs_dir.glob("*/state.json"):
            try:
                run = ConflictRunState.model_validate_json(path.read_text(encoding="utf-8"))
            except ValueError:
                continue
            if run.pr.delivery_id == delivery_id:
                return run
        return None

    def _acquire_pr_lock(self, repo: str, number: int, delivery_id: str) -> Path | None:
        lock_dir = self.root / ".more-agents" / "locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_path = lock_dir / f"{_safe_lock_segment(repo)}-{number}.lock"
        if lock_path.exists() and time.time() - lock_path.stat().st_mtime > 6 * 60 * 60:
            lock_path.unlink(missing_ok=True)
        try:
            with lock_path.open("x", encoding="utf-8") as handle:
                handle.write(delivery_id)
        except FileExistsError:
            return None
        return lock_path

    def _release_pr_lock(self, lock_path: Path) -> None:
        lock_path.unlink(missing_ok=True)

    def _write_memory(self, run: ConflictRunState, memory: MarkdownMemory) -> None:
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

    def _write_resolution_memory(
        self,
        memory: MarkdownMemory,
        run: ConflictRunState,
        workspace: Path,
    ) -> None:
        resolution_path = memory.write_pr_resolution(
            pr_number=run.pr.number,
            title=run.pr.title,
            resolved_sha=current_sha(workspace),
            changed_files=run.pr.changed_files,
            conflict_files=run.checklist.conflict_files,
            verification=run.checklist.verification,
            design_patterns=_resolution_patterns(run),
        )
        relative = resolution_path.relative_to(memory.memory_dir)
        memory.append(
            MemoryEntry(
                category="merge_history",
                text=(
                    f"Resolved PR #{run.pr.number}: {run.pr.title}\n\n"
                    f"Resolution memory: `{relative}`"
                ),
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
        memory_summary: str = "",
        previous_attempts: list[str] | None = None,
    ) -> str:
        verification_text = "\n\n".join(
            f"Command: {item.command}\nExit: {item.return_code}\n"
            f"Stdout:\n{item.stdout[-3000:]}\nStderr:\n{item.stderr[-3000:]}"
            for item in verification or []
        )
        previous_attempts_text = "\n\n".join(previous_attempts or [])
        setup_warnings_text = "\n".join(run.checklist.setup_warnings) or "No setup warnings."
        pr_analysis = run.pr_analysis
        trigger_comment = (
            pr_analysis.trigger_comment
            if pr_analysis and pr_analysis.trigger_comment
            else "No extra instructions were included in the trigger comment."
        )
        diff_context = (
            pr_analysis.diff_context
            if pr_analysis and pr_analysis.diff_context
            else "No local PR diff context was recorded."
        )
        diff_command = f"git diff --stat {run.pr.base.sha} {run.pr.head.sha}"
        return f"""You are MORE AGENTS resolving a GitHub PR in an isolated local clone.

Task:
{task}

Repository objective:
{run.repository_analysis.summary if run.repository_analysis else ""}

PR objective:
{run.pr_analysis.objective if run.pr_analysis else run.pr.title}

Repository memory:
{memory_summary}

Triggering PR comment:
{trigger_comment}

PR diff context:
Base SHA: {run.pr.base.sha}
Head SHA: {run.pr.head.sha}

{diff_context}

Conflict files:
{chr(10).join(run.checklist.conflict_files)}

Setup warnings:
{setup_warnings_text}

Merge stdout:
{merge_stdout}

Merge stderr:
{merge_stderr}

Verification failures:
{verification_text}

Previous resolution attempts:
{previous_attempts_text}

Rules:
- Edit files directly in this clone.
- Resolve in favor of the repository objective and the PR objective together.
- Preserve existing functionality, public APIs, and user-visible behavior unless the PR explicitly
  requires a behavior change.
- Keep changes limited to resolving the conflict or verification failure; do not refactor, rewrite,
  or simplify unrelated working code.
- Use repository memory as design guidance for consistency with earlier resolutions.
- Inspect the PR diff locally before editing.
- Start with `{diff_command}` and narrow into relevant files.
- Run lightweight checks if useful, but the harness will run configured verification.
- Dependency installation may be skipped or unavailable; do not treat that alone as a blocker.
- Do not edit .git or .more-agents runtime state.
- Do not invent success; leave the tree in a genuinely mergeable, compiling state.
"""


def _resolution_patterns(run: ConflictRunState) -> str:
    areas = ", ".join(run.pr_analysis.risk_areas) if run.pr_analysis else ""
    files = run.checklist.conflict_files or run.pr.changed_files
    scope = ", ".join(files[:3]) if files else "the PR branch"
    if len(files) > 3:
        scope += f", and {len(files) - 3} more"
    area_text = f" in {areas}" if areas else ""
    first_line = (
        f"Preserved existing repository conventions{area_text} "
        f"while integrating PR #{run.pr.number}."
    )
    return f"{first_line}\nKept the resolution scoped to {scope} and verified behavior."


def _failed(results: list[CommandResult]) -> bool:
    return any(item.return_code != 0 for item in results)


def _failure_summary(results: list[CommandResult], message: str) -> str:
    failed = [item for item in results if item.return_code != 0]
    if not failed:
        return ""
    first = failed[0]
    return f"{message} First failed command: `{first.command}` exited {first.return_code}."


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


def _safe_lock_segment(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in {"-", "_"} else "-" for ch in value)
