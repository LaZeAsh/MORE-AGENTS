# Architecture Design

MORE AGENTS coordinates a parent agent and multiple worker agents. The parent owns the global
goal, memory, task graph, and merge decisions. Workers operate in isolated git worktrees and should
only edit their assigned ownership areas.

## Core flow

1. Intake receives a project idea and optional GitHub repo.
2. Planning turns the idea into work packages with ownership hints and acceptance criteria.
3. Routing maps each work package to a worker branch and worktree.
4. Workers run Codex CLI in separate git worktrees.
5. Each worker edits its worktree directly, the harness validates protected paths, runs configured
   verification commands if any, and commits progress.
6. Parent review inspects results, overlap, test status, and PR state.
7. Consolidation recursively merges work into integration branches and then main.
8. Parent memory is updated with decisions, merge lessons, blockers, and next steps.

## LangGraph shape

The initial graph is intentionally simple:

```text
initialize -> plan -> assign -> workers -> review -> consolidate -> remember
```

The graph should later grow loops around:

- parent review after partial completion
- recursive consolidation when multiple PRs conflict
- continuation planning when the project goal is not complete

## Provider adapters

Planning, review, and consolidation model calls go through provider adapters instead of being
embedded directly in graph nodes.

The shared contract is:

- input: structured prompts for task graphs, goal review, and consolidation
- output: typed Pydantic models for those parent-owned decisions

Adapters planned from v1:

- `MockProvider`: deterministic tests and dry-runs
- `OpenAIProvider`: planning, review, consolidation
- `AnthropicProvider`: planning, review, consolidation

Coding workers do not use these model profiles; they run Codex CLI in their worktrees.

## Memory model

Parent/global memory lives under `.more-agents/memory/` and is separate from individual worker
context.

Files:

- `goal.md`: the durable project goal
- `architecture.md`: durable architecture choices
- `decisions.md`: product and implementation decisions
- `merge-history.md`: conflict resolutions and merge lessons
- `agent-ledger.md`: worker assignments and notable outputs
- `run-status.md`: run summaries and checkpoints

Workers receive summaries from memory but should not write to parent memory directly. The parent
graph writes memory after review and consolidation so the system has one authoritative source.

## Worktree strategy

Each worker gets a dedicated branch and worktree:

```text
.more-agents/worktrees/<run-id>/<task-id>/
more-agents/<run-id>/<task-id>
```

Parent consolidation should happen on integration branches:

```text
more-agents/<run-id>/integration-1
more-agents/<run-id>/integration-2
```

This keeps worker edits isolated and gives the parent a clean place to resolve conflicts.

## Worker execution

The worker runner owns the mutation boundary:

- build a bounded context bundle from owned files
- call Codex CLI once in the worker worktree
- validate changed paths against protected paths
- run configured verification commands when provided
- commit successful changes with deterministic local git identity

Codex writes files directly in the worker worktree. Resolution and integration synthesis still use
structured provider output so consolidation can apply exact conflict-resolution edits.

## Consolidation

Successful worker branches are merged locally into an integration branch named
`more-agents/<run-id>/integration-<iteration>`. If configured verification passes, that integration
branch is merged into `main`. Merge conflicts and verification failures are recorded in run state
and parent memory so later iterations can continue from the known blocker.

## GitHub strategy

The app should use the GitHub API from Python instead of requiring the `gh` CLI. This makes the app
portable and keeps GitHub behavior testable with mocked HTTP responses.

Expected behavior:

- push worker branches with git
- create or update PRs through the GitHub API
- merge PRs when checks pass and branch protection allows it
- record blockers in memory when GitHub prevents an autonomous merge

## GitHub App conflict consolidator

The conflict consolidator is event-driven. GitHub sends `issue_comment.created` webhooks to the
app; the server verifies `X-Hub-Signature-256`, checks that the comment starts with an allowed
mention command such as `@more-agents resolve`, exchanges the GitHub App JWT for an installation
token, and processes only that mentioned PR.

Each delivery gets a disposable workspace:

```text
.more-agents/workspaces/<delivery-id>/repo/
```

The app clones the real repository with an installation token, fetches the base and head SHAs,
creates an integration branch, and attempts a no-ff merge. Dependency installation is skipped by
default and, when enabled, reported as setup context rather than a hard gate unless the deployment
explicitly requires it. Conflicted PRs invoke Codex CLI inside the disposable clone, commit the real
resolution, run verification, and push back to the PR branch when writable. Codex receives the
repository markdown memory, the extra text from the triggering `@more-agents resolve ...` comment,
compact local diff context, and setup warnings before editing. If the PR head cannot be written, the
app pushes a verified replacement resolution branch, opens or updates a replacement PR against the
original base branch, and merges that replacement PR.

Durable state is limited to run JSON, memory files, logs, and `merge-checklist.md`. Each verified
PR resolution also writes `.more-agents/memory/pr-resolutions/pr-<number>.md` with a brief record of
the accepted design pattern, relevant files, resolved SHA, and verification outcome. The app removes
the cloned workspace after merge, block, or failure.
