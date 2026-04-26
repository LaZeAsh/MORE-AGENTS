# MORE AGENTS

MORE AGENTS is a Python/LangGraph scaffold for coordinating up to 10 coding agents across
isolated git worktrees. It takes a project idea, creates work packages, runs Codex CLI in each
worker worktree, stores parent memory in repo markdown files, and prepares branches/PR metadata
for autonomous consolidation.

## Current status

This is the first runnable scaffold. It includes:

- CLI commands: `run`, `status`, and `resume`
- LangGraph orchestration with planning, routing, workers, review, consolidation, and memory nodes
- Provider adapters for planner, reviewer, and consolidator model profiles
- Worker execution through Codex CLI with verification commands and commits
- Codex stdout/stderr capture in per-agent run logs
- Concurrent worker launches bounded by `max_agents`
- GitHub branch push and pull request create/update support
- GitHub App webhook intake for PR comments that mention `@more-agents`
- Isolated per-delivery clones for conflict repair, verification, and cleanup
- Local integration-branch consolidation for successful worker branches
- Per-run and per-agent logs under `.more-agents/runs/<run-id>/logs/`
- Markdown-backed parent memory under `.more-agents/memory`
- Git worktree and GitHub service abstractions
- Tests using the deterministic mock provider

## GitHub App conflict PR consolidator

Install MORE AGENTS as a GitHub App and point its webhook at `/webhook`. When a PR comment starts
with `@more-agents resolve` or `@more-agents merge`, the app processes only that mentioned PR. It
clones the repository into `.more-agents/workspaces/<delivery-id>/repo`, fetches the base and PR
head, attempts a real local merge, runs locked dependency installs and verification commands,
invokes Codex CLI for conflicts or repairable check failures, pushes verified changes when the PR
branch is writable, and merges through the GitHub API once checks pass.

The conflict workflow has no mock completion path. A mentioned PR is only marked complete after a
real webhook, real PR metadata, real local merge, real Codex edits when needed, and real
verification results. Workspaces are removed after merge, block, or failure; durable state remains
under `.more-agents/runs/<run-id>/`.

## Quick start

```bash
uv sync --extra dev
uv run more-agents run --idea "Build a todo app" --repo owner/name --dry-run
uv run more-agents status --run-id <run-id>
```

To target another repository, pass `--root`. If the local root does not exist yet, MORE AGENTS
creates it, initializes git, and makes a bootstrap commit so worker worktrees can be created.
For non-dry-run runs with `--repo`, MORE AGENTS also creates the GitHub repository when needed,
sets `origin`, and pushes `main` before worker PRs are created.

```bash
uv run more-agents run \
  --root /path/to/new-or-existing-repo \
  --idea "Build a todo app" \
  --repo owner/name \
  --dry-run
```

## Configuration

Create `.more-agents.yaml` to override defaults:

```yaml
max_agents: 10
test_commands: []
codex:
  command:
    - codex
    - exec
    - --dangerously-bypass-approvals-and-sandbox
    - "-"
  timeout_seconds: 1800
providers:
  planner:
    provider: openai
    model: gpt-5.5
  reviewer:
    provider: openai
    model: gpt-5.5
  consolidator:
    provider: anthropic
    model: claude-opus-4-7
```

Secrets are read from environment variables:

- `OPENAI_API_KEY`
- `ANTHROPIC_API_KEY`
- `GITHUB_TOKEN`
- `GITHUB_APP_ID`
- `GITHUB_APP_PRIVATE_KEY` or `GITHUB_APP_PRIVATE_KEY_PATH`
- `GITHUB_WEBHOOK_SECRET`

Coding workers use `codex exec --dangerously-bypass-approvals-and-sandbox -` by default, so Codex
runs non-interactively inside each worker worktree.

Verification commands are opt-in. Leave `test_commands: []` while you want branches pushed and
consolidated quickly, then add commands such as `pytest` once the generated project has a stable
test setup.
