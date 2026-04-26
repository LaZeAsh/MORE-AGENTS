# Things To Keep In Mind

This project is about coordinating many agents without letting them damage each other's work. The
main engineering challenge is not just calling more models; it is controlling ownership, feedback,
state, and merge behavior.

## Start with fewer agents

Ten agents should be the target ceiling, not the default during development. Build confidence with
2 or 3 agents first, then increase concurrency once worktree creation, patch validation, tests, PR
creation, and consolidation are reliable.

## Ownership boundaries matter

Every work package should include ownership hints such as:

```text
src/auth/**
src/billing/**
tests/auth/**
```

The runner should reject edits outside ownership unless the parent explicitly grants an exception.
This is one of the main controls that prevents merge conflicts from becoming constant.

## Parent memory should stay authoritative

Individual agents can have scratch context, but only parent memory should be treated as durable
truth. Important items to store:

- original goal and success criteria
- architecture decisions
- interface contracts between workers
- failed attempts
- conflict resolutions
- test commands and known blockers
- what has already been merged

## Patch parsing is a critical safety boundary

Live providers should eventually return machine-readable actions, not free-form prose. The runner
should validate:

- patch format
- changed paths
- command allowlist
- whether commands mutate repo state
- test results
- commit message and PR summary

Do not let live model output directly mutate the repository without validation.

## Merging should be recursive and conservative

The parent should merge branches in batches, not all at once. A good strategy is:

1. Group non-overlapping PRs.
2. Merge clean groups into an integration branch.
3. Run tests.
4. Resolve conflicts using current main plus parent memory.
5. Merge the integration branch or PR to main.
6. Update memory.
7. Replan remaining work.

## GitHub can block autonomy

Autonomous merging still depends on repo settings. Branch protection, required checks, missing
permissions, or review rules can block merges. The app should never hide this. It should record the
blocker in memory and leave the PR in the clearest possible state.

## Make dry-runs first-class

Dry-runs should remain a core feature. They make it possible to test:

- task decomposition
- Codex worker routing
- memory writes
- run-state persistence
- PR planning
- consolidation decisions

This keeps the orchestration layer testable without spending tokens or touching GitHub.

## Treat tests as the parent's source of truth

Worker confidence is useful, but the parent should rely on commands run in the actual repo state.
The parent should run tests after each meaningful merge step and store failures in memory so later
agents do not repeat the same mistakes.

## Keep parent provider logic replaceable

Provider adapters should remain thin for planning, review, and consolidation. Avoid spreading
OpenAI or Anthropic request/response shapes through the orchestration code. Coding workers should
stay focused on worktrees and Codex CLI output rather than provider-specific structured edits.
