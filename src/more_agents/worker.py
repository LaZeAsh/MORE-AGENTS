from __future__ import annotations

import base64
import subprocess
from collections.abc import Callable
from pathlib import Path

from more_agents.codex import CodexError, CodexRunner
from more_agents.config import AppConfig
from more_agents.git_service import GitService
from more_agents.models import AgentAssignment, AgentResult, CommandResult
from more_agents.patching import (
    PatchValidationError,
    validate_changed_paths,
    validate_file_operations,
    validate_patches,
)
from more_agents.providers import ModelProvider


class WorkerRunner:
    max_context_files = 6
    max_context_file_chars = 1200
    max_context_total_chars = 6000
    max_tree_entries = 120
    context_ignore_dirs = (
        ".git",
        ".more-agents",
        "node_modules",
        ".venv",
        "venv",
        "dist",
        "build",
        "__pycache__",
        ".next",
        ".turbo",
        ".cache",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "target",
        "coverage",
    )
    context_ignore_suffixes = (
        ".lock",
        ".min.js",
        ".min.css",
        ".map",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".woff",
        ".woff2",
        ".ttf",
        ".ico",
        ".svg",
    )
    context_anchor_files = (
        "README.md",
        "pyproject.toml",
        "package.json",
        "tsconfig.json",
        ".more-agents.yaml",
    )
    context_kind_hints: dict[str, tuple[str, ...]] = {
        "frontend": ("app", "components", "src/components", "pages", "styles"),
        "backend": ("src", "lib", "server", "api"),
        "architecture": ("src", "lib", "docs"),
        "testing": ("tests", "src", "lib"),
        "devops": (".github", "scripts", "infra"),
    }

    def __init__(
        self,
        root: Path,
        config: AppConfig,
        git: GitService | None = None,
        trace: Callable[[str], None] | None = None,
    ) -> None:
        self.root = root
        self.config = config
        self.git = git or GitService(root)
        self.trace = trace

    def _trace(self, message: str) -> None:
        if self.trace is not None:
            self.trace(message)

    async def execute(
        self,
        assignment: AgentAssignment,
        provider: ModelProvider | None = None,
        memory_summary: str = "",
        dry_run: bool = False,
        codex_runner: CodexRunner | None = None,
    ) -> AgentResult:
        worktree = assignment.worktree_path
        has_head = self.git.has_commits()
        if has_head:
            self.git.create_worktree(assignment.branch_name, worktree)
            self._trace(
                f"trace worker {assignment.work_package.id}: worktree ready at {worktree}"
            )
        elif dry_run:
            worktree = self.root
            self._trace(
                f"trace worker {assignment.work_package.id}: using root as dry-run worktree"
            )
        else:
            return AgentResult(
                assignment_id=assignment.work_package.id,
                status="failed",
                summary="Cannot execute worker because repository has no HEAD commit.",
                branch_name=assignment.branch_name,
                errors=["A real non-dry-run worker requires at least one commit."],
            )

        if dry_run:
            if provider is None:
                return AgentResult(
                    assignment_id=assignment.work_package.id,
                    status="failed",
                    summary="Dry-run worker requires a mock provider.",
                    branch_name=assignment.branch_name,
                    errors=["No dry-run provider was configured."],
                )
            result = await self._run_provider_once(assignment, provider, worktree, memory_summary)
        else:
            result = await self._run_codex_once(
                assignment,
                worktree,
                memory_summary,
                codex_runner or CodexRunner(self.config.codex),
            )
        self._trace(
            f"trace worker {assignment.work_package.id}: execution result "
            f"status={result.status} "
            f"file_ops={len(result.file_operations)} patches={len(result.patches)} "
            f"commands={len(result.commands)} errors={len(result.errors)}"
        )

        result.branch_name = assignment.branch_name
        result.pr_title = result.pr_title or assignment.work_package.title
        result.pr_body = result.pr_body or result.summary
        if result.status == "failed":
            self._trace(
                f"trace worker {assignment.work_package.id}: stopping after failed execution"
            )
            return result
        if result.status == "needs_retry":
            result.status = "failed"
            result.errors.append("Worker requested retry, but worker retries are disabled.")
            return result
        if dry_run:
            if (
                has_head
                and result.status == "completed"
                and not result.file_operations
                and not result.patches
            ):
                result.status = "failed"
                result.errors.append("Completed provider result contained no file changes.")
                self._trace(
                    f"trace worker {assignment.work_package.id}: completed result had no changes"
                )
                return result

            try:
                validate_file_operations(result.file_operations, assignment.work_package)
                validate_patches(result.patches, assignment.work_package)
            except PatchValidationError as exc:
                result.status = "failed"
                result.errors.append(str(exc))
                return result

            apply_error = self._validate_and_apply_result(worktree, result, assignment)
            if apply_error:
                self._trace(
                    f"trace worker {assignment.work_package.id}: apply failed "
                    f"error={apply_error}"
                )
                result.status = "failed"
                result.errors.append(apply_error)
                return result

        if dry_run and not has_head:
            return result

        if dry_run:
            result.changed_files = self.git.changed_files(cwd=worktree) if has_head else []
            if result.changed_files and has_head:
                message = result.commit_message or f"{assignment.work_package.id}: worker changes"
                result.commit_hash = self.git.commit_all(message, cwd=worktree)
            return result

        command_results = self._run_verification(worktree)
        result.command_results.extend(command_results)
        self._trace(
            f"trace worker {assignment.work_package.id}: verification completed "
            f"return_codes={[item.return_code for item in command_results]}"
        )
        failed_commands = [item for item in command_results if item.return_code != 0]
        if failed_commands:
            error = "One or more verification commands failed."
            self._trace(
                f"trace worker {assignment.work_package.id}: verification failed"
            )
            result.status = "failed"
            result.errors.append(self._verification_error(command_results))
            if error not in result.errors:
                result.errors.append(error)
            return result

        result.changed_files = self.git.changed_files(cwd=worktree) if has_head else []
        self._trace(
            f"trace worker {assignment.work_package.id}: changed files {result.changed_files}"
        )
        if result.changed_files and has_head:
            message = result.commit_message or f"{assignment.work_package.id}: worker changes"
            result.commit_hash = self.git.commit_all(message, cwd=worktree)
            self._trace(
                f"trace worker {assignment.work_package.id}: committed {result.commit_hash}"
            )

        return result

    def _validate_and_apply_result(
        self,
        worktree: Path,
        result: AgentResult,
        assignment: AgentAssignment,
    ) -> str | None:
        try:
            validate_file_operations(result.file_operations, assignment.work_package)
            validate_patches(result.patches, assignment.work_package)
        except PatchValidationError as exc:
            return str(exc)
        if result.file_operations:
            self._trace(
                f"trace worker {assignment.work_package.id}: applying "
                f"{len(result.file_operations)} file operation(s)"
            )
            self._apply_file_operations(worktree, result)
        if result.patches:
            self._trace(
                f"trace worker {assignment.work_package.id}: applying "
                f"{len(result.patches)} patch(es)"
            )
            return self._apply_patches(worktree, result)
        return None

    async def _run_provider_once(
        self,
        assignment: AgentAssignment,
        provider: ModelProvider,
        worktree: Path,
        memory_summary: str,
    ) -> AgentResult:
        context = self._provider_context(worktree, assignment, memory_summary)
        self._trace(
            f"trace worker {assignment.work_package.id}: provider context ready "
            f"chars={len(context)}"
        )
        try:
            return await provider.run(assignment, context)
        except (RuntimeError, subprocess.SubprocessError) as exc:
            return AgentResult(
                assignment_id=assignment.work_package.id,
                status="failed",
                summary="Provider execution failed.",
                branch_name=assignment.branch_name,
                errors=[str(exc)],
            )

    async def _run_codex_once(
        self,
        assignment: AgentAssignment,
        worktree: Path,
        memory_summary: str,
        runner: CodexRunner,
    ) -> AgentResult:
        prompt = self._codex_prompt(worktree, assignment, memory_summary)
        self._trace(
            f"trace worker {assignment.work_package.id}: codex prompt ready "
            f"chars={len(prompt)}"
        )
        try:
            codex_result = await runner.run(worktree, prompt)
        except CodexError as exc:
            return AgentResult(
                assignment_id=assignment.work_package.id,
                status="failed",
                summary="Codex CLI failed to start.",
                branch_name=assignment.branch_name,
                errors=[str(exc)],
            )

        command_result = codex_result.to_command_result()
        summary = _codex_summary(command_result.stdout, command_result.stderr)
        result = AgentResult(
            assignment_id=assignment.work_package.id,
            status="completed",
            summary=summary,
            branch_name=assignment.branch_name,
            command_results=[command_result],
            commit_message=f"{assignment.work_package.id}: {assignment.work_package.title}",
            pr_title=assignment.work_package.title,
            pr_body=summary,
        )
        if command_result.return_code != 0:
            result.status = "failed"
            result.errors.append(
                f"Codex CLI exited with {command_result.return_code}."
            )
            return result

        changed_files = self.git.changed_files(cwd=worktree)
        try:
            validate_changed_paths(changed_files)
        except PatchValidationError as exc:
            result.status = "failed"
            result.errors.append(str(exc))
            return result
        if not changed_files:
            result.status = "failed"
            result.errors.append("Codex completed without changing files.")
            return result
        result.changed_files = changed_files
        return result

    def _apply_file_operations(self, worktree: Path, result: AgentResult) -> None:
        for operation in result.file_operations:
            target = worktree / operation.path
            if operation.action == "delete":
                if target.exists():
                    target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            content = operation.content
            if operation.content_base64 is not None:
                content = base64.b64decode(operation.content_base64, validate=True).decode("utf-8")
            target.write_text(content or "", encoding="utf-8")

    def _apply_patches(self, worktree: Path, result: AgentResult) -> str | None:
        for patch in result.patches:
            diff = _normalize_bare_hunk_headers(patch.diff)
            check = subprocess.run(
                ["git", "apply", "--check", "-"],
                cwd=worktree,
                input=diff,
                text=True,
                capture_output=True,
                check=False,
            )
            if check.returncode != 0:
                if self._write_replacement_file(worktree, patch.path, diff):
                    continue
                return check.stderr.strip() or "git apply --check failed."
            apply = subprocess.run(
                ["git", "apply", "-"],
                cwd=worktree,
                input=diff,
                text=True,
                capture_output=True,
                check=False,
            )
            if apply.returncode != 0:
                if self._write_replacement_file(worktree, patch.path, diff):
                    continue
                return apply.stderr.strip() or "git apply failed."
        return None

    def _write_replacement_file(self, worktree: Path, path: str, diff: str) -> bool:
        replacement = _replacement_content_from_diff(diff)
        if replacement is None:
            return False
        target = worktree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(replacement, encoding="utf-8")
        return True

    def _run_verification(self, worktree: Path) -> list[CommandResult]:
        results: list[CommandResult] = []
        for command in self.config.test_commands:
            completed = subprocess.run(
                command,
                cwd=worktree,
                shell=True,
                text=True,
                capture_output=True,
                check=False,
            )
            return_code = _normalize_verification_exit(command, completed.returncode)
            results.append(
                CommandResult(
                    command=command,
                    return_code=return_code,
                    stdout=completed.stdout,
                    stderr=completed.stderr,
                )
            )
        return results

    def _verification_error(self, results: list[CommandResult]) -> str:
        chunks: list[str] = ["One or more verification commands failed."]
        for result in results:
            if result.return_code == 0:
                continue
            chunks.append(
                "\n".join(
                    [
                        f"Command: {result.command}",
                        f"Exit code: {result.return_code}",
                        f"Stdout:\n{result.stdout[-2000:]}",
                        f"Stderr:\n{result.stderr[-2000:]}",
                    ]
                )
            )
        return "\n\n".join(chunks)

    def _provider_context(
        self,
        worktree: Path,
        assignment: AgentAssignment,
        memory_summary: str,
    ) -> str:
        context = self._repository_context(worktree, assignment)
        if not context:
            return memory_summary
        return f"{memory_summary}\n\nRelevant repository context:\n{context}"

    def _codex_prompt(
        self,
        worktree: Path,
        assignment: AgentAssignment,
        memory_summary: str,
    ) -> str:
        package = assignment.work_package
        context = self._provider_context(worktree, assignment, memory_summary)
        criteria = (
            chr(10).join(f"- {item}" for item in package.acceptance_criteria)
            or "- satisfy the task description"
        )
        return f"""You are a MORE AGENTS coding worker running in this git worktree:
{worktree}

Implement this work package by editing files directly in the repository.

Task: {package.title}
Description: {package.description}
Focus/context patterns: {", ".join(package.ownership) or "repo-wide"}
Acceptance criteria:
{criteria}

Shared parent context and repository context:
{context}

Rules:
- Do not ask for approval or interactive input.
- Make the requested code changes directly in this worktree.
- Memory file paths are listed above. Read those files when you need durable project context, and
  preserve durable decisions where relevant.
- Keep changes focused on this work package.
- Do not edit `.git`, `.more-agents/runs`, or `.more-agents/memory`.
- Run any lightweight checks you need. MORE AGENTS only runs configured verification commands.
- When finished, print a concise summary and mention changed files.
"""

    def _repository_context(self, worktree: Path, assignment: AgentAssignment) -> str:
        if not worktree.exists():
            return ""
        all_files = self._collect_repo_files(worktree)
        if not all_files:
            return ""
        budget = self.max_context_total_chars
        sections: list[str] = []
        tree = self._render_tree(worktree, all_files)
        if tree:
            sections.append(tree)
            budget -= len(tree)
        selected = self._select_anchor_files(worktree, all_files, assignment)
        for path in selected:
            if budget <= 0:
                break
            chunk = self._render_file_chunk(worktree, path, budget)
            if chunk is None:
                continue
            sections.append(chunk)
            budget -= len(chunk)
        return "\n\n".join(sections)

    def _collect_repo_files(self, worktree: Path) -> list[Path]:
        results: list[Path] = []
        for path in worktree.rglob("*"):
            if not path.is_file():
                continue
            if self._should_ignore(worktree, path):
                continue
            results.append(path)
        results.sort(key=lambda item: item.relative_to(worktree).as_posix())
        return results

    def _should_ignore(self, worktree: Path, path: Path) -> bool:
        rel_parts = path.relative_to(worktree).parts
        if any(part in self.context_ignore_dirs for part in rel_parts[:-1]):
            return True
        suffix = path.suffix.lower()
        if suffix in self.context_ignore_suffixes:
            return True
        try:
            if path.stat().st_size > 200_000:
                return True
        except OSError:
            return True
        return False

    def _render_tree(self, worktree: Path, files: list[Path]) -> str:
        if not files:
            return ""
        rels = [path.relative_to(worktree).as_posix() for path in files]
        truncated = False
        if len(rels) > self.max_tree_entries:
            rels = rels[: self.max_tree_entries]
            truncated = True
        body = "\n".join(rels)
        if truncated:
            body += "\n[tree truncated]"
        return f"--- repo file tree ---\n{body}"

    def _select_anchor_files(
        self,
        worktree: Path,
        files: list[Path],
        assignment: AgentAssignment,
    ) -> list[Path]:
        rel_to_path = {path.relative_to(worktree).as_posix(): path for path in files}
        selected: list[Path] = []
        seen: set[Path] = set()

        def add(path: Path | None) -> None:
            if path is None or path in seen:
                return
            if not path.is_file():
                return
            seen.add(path)
            selected.append(path)

        for name in self.context_anchor_files:
            add(rel_to_path.get(name))

        kind_hints = self.context_kind_hints.get(assignment.work_package.kind, ())
        for hint in kind_hints:
            for rel, path in rel_to_path.items():
                if len(selected) >= self.max_context_files:
                    break
                if rel == hint or rel.startswith(f"{hint}/"):
                    add(path)
            if len(selected) >= self.max_context_files:
                break

        if len(selected) < self.max_context_files:
            for path in files:
                if len(selected) >= self.max_context_files:
                    break
                add(path)

        return selected[: self.max_context_files]

    def _render_file_chunk(self, worktree: Path, path: Path, budget: int) -> str | None:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            return None
        rel = path.relative_to(worktree).as_posix()
        header = f"--- {rel} ---\n"
        max_body = max(0, min(self.max_context_file_chars, budget - len(header) - 2))
        if max_body <= 0:
            return None
        if len(text) > max_body:
            text = text[: max(0, max_body - 12)].rstrip() + "\n[truncated]"
        return header + text


def _normalize_verification_exit(command: str, return_code: int) -> int:
    if return_code != 5:
        return return_code
    head = command.strip().split()
    if head and head[0].endswith("pytest"):
        return 0
    return return_code


def _codex_summary(stdout: str, stderr: str) -> str:
    text = stdout.strip() or stderr.strip() or "Codex completed."
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return "Codex completed."
    summary = lines[-1]
    if len(summary) <= 300:
        return summary
    return summary[:287].rstrip() + "\n[truncated]"


def _normalize_bare_hunk_headers(diff: str) -> str:
    lines = diff.splitlines()
    if not any(line.strip() == "@@" for line in lines):
        return diff

    normalized: list[str] = []
    old_start = 1
    new_start = 1
    old_file_is_null = False

    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith("--- "):
            old_file_is_null = line[4:].strip() == "/dev/null"
        if line.strip() != "@@":
            normalized.append(line)
            index += 1
            continue

        hunk_lines: list[str] = []
        lookahead = index + 1
        while lookahead < len(lines) and not lines[lookahead].strip().startswith("@@"):
            hunk_lines.append(lines[lookahead])
            lookahead += 1

        old_count = sum(1 for item in hunk_lines if item.startswith(("-", " ")))
        new_count = sum(1 for item in hunk_lines if item.startswith(("+", " ")))
        old_header_start = 0 if old_file_is_null and old_count == 0 else old_start
        normalized.append(
            f"@@ -{old_header_start},{old_count} +{new_start},{new_count} @@"
        )
        normalized.extend(hunk_lines)
        old_start += max(old_count, 1)
        new_start += max(new_count, 1)
        index = lookahead

    return "\n".join(normalized) + ("\n" if diff.endswith("\n") else "")


def _replacement_content_from_diff(diff: str) -> str | None:
    lines = diff.splitlines()
    if not any(line.startswith(("--- ", "+++ ")) for line in lines):
        return None
    try:
        first_hunk = next(index for index, line in enumerate(lines) if line.startswith("@@"))
    except StopIteration:
        return None

    content: list[str] = []
    for line in lines[first_hunk + 1 :]:
        if line.startswith(("+", " ")):
            content.append(line[1:])
        elif line.startswith("-"):
            continue
        elif line.startswith("\\"):
            continue
        else:
            return None
    return "\n".join(content) + "\n"
