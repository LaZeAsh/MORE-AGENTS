from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field


class TaskKind(StrEnum):
    ARCHITECTURE = "architecture"
    FRONTEND = "frontend"
    BACKEND = "backend"
    TESTING = "testing"
    REVIEW = "review"
    CONSOLIDATION = "consolidation"


class ProviderName(StrEnum):
    MOCK = "mock"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"


class ProjectGoal(BaseModel):
    idea: str
    repo: str | None = None
    success_criteria: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)


class WorkPackage(BaseModel):
    id: str = Field(default_factory=lambda: f"task-{uuid4().hex[:8]}")
    title: str
    description: str
    kind: TaskKind
    ownership: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    profile_name: str | None = None
    shared_file_exclusions: list[str] = Field(default_factory=list)


class SharedFileReservation(BaseModel):
    path: str
    owner_task_id: str
    reason: str = ""


class SharedFileContract(BaseModel):
    reservations: list[SharedFileReservation] = Field(default_factory=list)


class TaskGraph(BaseModel):
    implementation_plan: str = ""
    detailed_plan: str = ""
    work_packages: list[WorkPackage] = Field(default_factory=list)
    shared_file_contract: SharedFileContract = Field(default_factory=SharedFileContract)
    notes: list[str] = Field(default_factory=list)


class GoalReviewDecision(BaseModel):
    decision: Literal["complete", "continue", "blocked"]
    reason: str
    new_success_criteria: list[str] = Field(default_factory=list)


class ModelProfile(BaseModel):
    provider: ProviderName
    model: str
    temperature: float = 0.2
    max_tokens: int = 12000


class AgentAssignment(BaseModel):
    work_package: WorkPackage
    profile_name: str
    profile: ModelProfile
    branch_name: str
    worktree_path: Path


class PatchAction(BaseModel):
    path: str
    diff: str


class FileOperation(BaseModel):
    action: Literal["write", "delete"]
    path: str
    content: str | None = None
    content_base64: str | None = None


class CommandAction(BaseModel):
    command: str
    purpose: str
    mutates_repo: bool = False


class CommandResult(BaseModel):
    command: str
    return_code: int
    stdout: str = ""
    stderr: str = ""


class AgentResult(BaseModel):
    assignment_id: str
    status: Literal["completed", "needs_retry", "failed"]
    file_operations: list[FileOperation] = Field(default_factory=list)
    patches: list[PatchAction] = Field(default_factory=list)
    summary: str = ""
    commands: list[CommandAction] = Field(default_factory=list)
    command_results: list[CommandResult] = Field(default_factory=list)
    commit_message: str | None = None
    branch_name: str | None = None
    commit_hash: str | None = None
    changed_files: list[str] = Field(default_factory=list)
    pr_title: str | None = None
    pr_body: str | None = None
    errors: list[str] = Field(default_factory=list)


class PullRequestState(BaseModel):
    branch: str
    title: str
    body: str
    number: int | None = None
    url: str | None = None
    commit_hash: str | None = None
    merged: bool = False
    local_integration_succeeded: bool = False
    remote_merge_succeeded: bool = False
    blocked_reason: str | None = None


class PullRequestRef(BaseModel):
    owner: str
    repo: str
    ref: str
    sha: str
    clone_url: str


class MentionedPullRequest(BaseModel):
    repo: str
    number: int
    title: str
    body: str = ""
    url: str | None = None
    base: PullRequestRef
    head: PullRequestRef
    head_writable: bool = False
    mergeable_state: str | None = None
    changed_files: list[str] = Field(default_factory=list)
    mention_comment_id: int | None = None
    mention_author: str | None = None
    mention_body: str = ""
    installation_id: int | None = None
    delivery_id: str | None = None


class RepositoryAnalysis(BaseModel):
    summary: str
    files_considered: list[str] = Field(default_factory=list)
    detected_ecosystems: list[str] = Field(default_factory=list)


class PullRequestAnalysis(BaseModel):
    objective: str
    risk_areas: list[str] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    trigger_comment: str = ""
    diff_context: str = ""


class ConflictChecklistItem(BaseModel):
    pr_number: int
    title: str
    status: Literal[
        "received",
        "analyzing",
        "resolving",
        "verified",
        "merged",
        "blocked",
    ] = "received"
    webhook_delivery_id: str | None = None
    conflict_files: list[str] = Field(default_factory=list)
    dependency_installation: list[CommandResult] = Field(default_factory=list)
    setup_warnings: list[str] = Field(default_factory=list)
    verification: list[CommandResult] = Field(default_factory=list)
    resolution_summary: str = ""
    blocked_reason: str | None = None
    merged_sha: str | None = None


class ConflictRunState(BaseModel):
    run_id: str = Field(default_factory=lambda: uuid4().hex[:12])
    repo: str
    pr: MentionedPullRequest
    root: Path
    phase: str = "received"
    repository_analysis: RepositoryAnalysis | None = None
    pr_analysis: PullRequestAnalysis | None = None
    checklist: ConflictChecklistItem
    completed: bool = False
    workspace_path: Path | None = None
    checklist_path: Path | None = None
    status_comment_id: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class MemoryEntry(BaseModel):
    category: str
    text: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class RunState(BaseModel):
    run_id: str = Field(default_factory=lambda: uuid4().hex[:12])
    goal: ProjectGoal
    root: Path
    max_agents: int = 10
    dry_run: bool = False
    phase: str = "created"
    iteration: int = 1
    completed_task_ids: list[str] = Field(default_factory=list)
    blocked_task_ids: list[str] = Field(default_factory=list)
    consolidated_commit_hashes: list[str] = Field(default_factory=list)
    work_packages: list[WorkPackage] = Field(default_factory=list)
    assignments: list[AgentAssignment] = Field(default_factory=list)
    results: list[AgentResult] = Field(default_factory=list)
    pull_requests: list[PullRequestState] = Field(default_factory=list)
    completed: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)
