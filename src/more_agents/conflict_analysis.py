from __future__ import annotations

import subprocess
from pathlib import Path

from more_agents.models import MentionedPullRequest, PullRequestAnalysis, RepositoryAnalysis

ANCHOR_FILES = (
    "README.md",
    "docs/architecture.md",
    "docs/usage.md",
    "pyproject.toml",
    "package.json",
    "go.mod",
    "Cargo.toml",
    ".more-agents.yaml",
)


def analyze_repository(workspace: Path) -> RepositoryAnalysis:
    files: list[str] = []
    snippets: list[str] = []
    for rel in ANCHOR_FILES:
        path = workspace / rel
        if not path.exists() or not path.is_file():
            continue
        files.append(rel)
        snippets.append(f"## {rel}\n{_read_excerpt(path)}")
    ecosystems = _detect_ecosystems(workspace)
    summary = "\n\n".join(snippets).strip()
    if not summary:
        summary = "No standard repository overview files were found; infer intent from PR changes."
    return RepositoryAnalysis(
        summary=summary,
        files_considered=files,
        detected_ecosystems=ecosystems,
    )


def analyze_pr(pr: MentionedPullRequest, diff_context: str = "") -> PullRequestAnalysis:
    body = pr.body.strip() or "No PR description was provided."
    changed = "\n".join(f"- {path}" for path in pr.changed_files)
    risk_areas = sorted({_top_level(path) for path in pr.changed_files if _top_level(path)})
    trigger_comment = trigger_comment_context(pr.mention_body)
    parts = [
        f"PR #{pr.number}: {pr.title}",
        body,
        "Changed files:",
        changed or "- No changed files reported by GitHub.",
    ]
    if trigger_comment:
        parts.extend(["Triggering comment context:", trigger_comment])
    if diff_context.strip():
        parts.extend(["Diff context:", diff_context.strip()])
    objective = "\n\n".join(
        parts
    )
    return PullRequestAnalysis(
        objective=objective,
        risk_areas=risk_areas,
        changed_files=pr.changed_files,
        trigger_comment=trigger_comment,
        diff_context=diff_context.strip(),
    )


def build_pr_diff_context(
    workspace: Path,
    pr: MentionedPullRequest,
    *,
    limit: int = 6000,
) -> str:
    sections: list[str] = []
    for label, args in (
        ("Diff stat", ["git", "diff", "--stat", "--find-renames", pr.base.sha, pr.head.sha]),
        ("Name status", ["git", "diff", "--name-status", pr.base.sha, pr.head.sha]),
    ):
        completed = subprocess.run(
            args,
            cwd=workspace,
            text=True,
            capture_output=True,
            check=False,
        )
        if completed.returncode == 0 and completed.stdout.strip():
            sections.append(f"## {label}\n{completed.stdout.strip()}")
        elif completed.returncode != 0:
            sections.append(f"## {label}\nUnable to read diff context: {completed.stderr.strip()}")
    text = "\n\n".join(sections).strip()
    if not text:
        return "No local diff context was available."
    if len(text) <= limit:
        return text
    return text[: limit - 12].rstrip() + "\n[truncated]"


def trigger_comment_context(body: str) -> str:
    normalized = body.strip()
    if not normalized:
        return ""
    parts = normalized.split(maxsplit=2)
    if len(parts) >= 3 and parts[0].startswith("@"):
        return parts[2].strip()
    return ""


def _detect_ecosystems(workspace: Path) -> list[str]:
    markers = {
        "python": ("pyproject.toml", "requirements.txt", "uv.lock", "poetry.lock"),
        "node": ("package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock"),
        "go": ("go.mod", "go.sum"),
        "rust": ("Cargo.toml", "Cargo.lock"),
    }
    detected: list[str] = []
    for name, paths in markers.items():
        if any((workspace / path).exists() for path in paths):
            detected.append(name)
    return detected


def _read_excerpt(path: Path, limit: int = 4000) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return "[binary or non-UTF8 file omitted]"
    if len(text) <= limit:
        return text
    return text[: limit - 12].rstrip() + "\n[truncated]"


def _top_level(path: str) -> str:
    return path.split("/", maxsplit=1)[0] if path else ""
