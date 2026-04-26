# Usage Guide

MORE AGENTS is designed as a CLI-first orchestrator for running many coding agents against one
project while keeping their work isolated in git worktrees.

## Setup

Create and activate the local virtual environment:

```bash
uv venv .venv
source .venv/bin/activate
uv sync --extra dev
```

The CLI is installed as:

```bash
more-agents --help
```

You can also run it through `uv` without activating the environment:

```bash
uv run more-agents --help
```

## Dry run

Use dry-run mode first. It routes all model calls to the deterministic mock provider and skips
real GitHub writes.

```bash
uv run more-agents run \
  --idea "Build a project management app with auth, teams, and dashboards" \
  --repo owner/name \
  --max-agents 3 \
  --dry-run
```

If `--root` points at a local directory that does not exist, the CLI creates it, runs `git init`,
and makes an initial bootstrap commit. If `--root` points at an existing non-git directory, the CLI
initializes git there and makes the same bootstrap commit. In non-dry-run mode with `--repo`, the
CLI also creates the GitHub repository when needed, sets `origin`, and pushes `main` before worker
branches and PRs are created.

In a repo with an initial commit, dry-run mode can still create local worktrees and commits with
the mock provider so the worker engine can be tested without model or GitHub calls. In an unborn
repo, dry-run mode validates the orchestration path without applying patches.

This creates:

- `.more-agents/memory/`: parent/global memory markdown files
- `.more-agents/runs/<run-id>/state.json`: persisted run state
- mock PR records in the run state

Check a run:

```bash
uv run more-agents status --run-id <run-id>
```

Run logs are written to:

```text
.more-agents/runs/<run-id>/logs/run.log
.more-agents/runs/<run-id>/logs/<task-id>.json
```

If a run is blocked and you want to start the next iteration from the same saved goal and memory:

```bash
uv run more-agents resume --root /path/to/repo --run-id <run-id>
```

## Configuration

Create `.more-agents.yaml` in the repo root to override defaults:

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
  architect:
    provider: openai
    model: gpt-5.5
  reviewer:
    provider: openai
    model: gpt-5.5
  consolidator:
    provider: openai
    model: gpt-5.5
```

Secrets should come from environment variables:

```bash
export OPENAI_API_KEY=...
export ANTHROPIC_API_KEY=...
export GITHUB_TOKEN=...
```

## Normal workflow

1. Start with `--dry-run` to confirm task decomposition and run-state persistence.
2. Configure Codex CLI plus planner/reviewer/consolidator providers and credentials.
3. Run with a small `--max-agents` value, such as 2 or 3.
4. Inspect `.more-agents/memory/` and `.more-agents/runs/<run-id>/state.json`.
5. Increase concurrency once the worker loop, tests, and merge behavior are stable.

## GitHub App PR merge workflow

Create a GitHub App with these minimum permissions: metadata read, contents read/write, pull
requests read/write, issues read/write, and commit statuses read/write. Subscribe it to
`issue_comment` events and configure the webhook URL as `/webhook`.

Configure credentials:

```bash
export GITHUB_APP_ID=...
export GITHUB_APP_PRIVATE_KEY_PATH=/secure/path/private-key.pem
export GITHUB_WEBHOOK_SECRET=...
```

Start the webhook server:

```bash
uv run more-agents webhook-server --host 0.0.0.0 --port 8080
```

By default the webhook server stores state in `~/.more-agents-state`, avoiding system paths such as
`/var/lib` that may not be writable on macOS. To choose a different writable location, pass `--root`
or set `MORE_AGENTS_STATE_ROOT`.

In a repository where the app is installed, comment on a PR:

```text
@more-agents resolve
```

The app ignores unmentioned PRs. For a mentioned PR it creates an isolated local clone, attempts a
real merge, runs configured `test_commands` or basic checks, asks Codex CLI to resolve conflicts or
repair check failures, pushes verified commits to the PR branch when allowed, merges through the
GitHub API, posts a PR status comment, and writes
`.more-agents/runs/<run-id>/merge-checklist.md`.
When GitHub does not allow writes to the original PR head, the app pushes the verified resolution to
a replacement branch, opens or updates a replacement PR against the same base branch, and merges
that replacement PR instead of stopping at a blocker.

Any text after the command is passed to Codex as user intent. For example,
`@more-agents resolve keep the public API stable` gives the resolver that instruction alongside the
PR body, changed files, compact diff context, and repository memory.

After verification passes, the app records the resolution in
`.more-agents/memory/pr-resolutions/pr-<number>.md`. Those brief markdown notes are included in
future Codex prompts so earlier design decisions guide later conflict resolutions.

Dependency installation is skipped by default so conflict resolution is not blocked by package
manager, registry, or platform-specific build failures. Set `conflicts.install_dependencies: true`
to run locked/frozen install commands before analysis; failed installs are reported as setup
warnings and the resolver continues unless `conflicts.require_dependency_installation: true` is
also set.

For Python repositories, default verification follows the project toolchain. Repositories with
`uv.lock` run `uv run pytest` and `uv run ruff check .`; plain `pyproject.toml` repositories fall
back to `python -m pytest` and `python -m ruff check .`.

No dry-run, mock provider, fake PR payload, or placeholder success marks a conflict workflow
complete.

## Current limitations

The worker engine now runs Codex CLI once in each worker worktree, captures stdout/stderr, runs
configured verification commands when provided, and commits successful changes in each worktree.
Leave `test_commands: []` to prioritize branch creation, GitHub PRs, and consolidation.
When `--repo owner/name` is provided and the local repo has `origin`, successful worker branches are
pushed and pull requests are created or updated through the GitHub API.

Local consolidation merges successful worker branches into an integration branch and then `main`.
The consolidator provider is still used for model-assisted conflict resolution and integration
synthesis.

Live OpenAI and Anthropic adapters request strict JSON for planning, review, and consolidation.
Use `--dry-run` with `MockProvider` first before running Codex against a real repository.
