from __future__ import annotations

from pathlib import Path

from more_agents.models import ConflictChecklistItem, ConflictRunState


def write_checklist(run: ConflictRunState) -> Path:
    run_dir = run.root / ".more-agents" / "runs" / run.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / "merge-checklist.md"
    item = run.checklist
    lines = [
        f"# Conflict PR Consolidator Run {run.run_id}",
        "",
        f"- Repository: `{run.repo}`",
        f"- Pull request: #{item.pr_number} {item.title}",
        f"- Status: `{item.status}`",
        f"- Webhook delivery: `{item.webhook_delivery_id or 'unknown'}`",
        "",
        "## Checklist",
        "",
        _box(item.status in {"analyzing", "resolving", "verified", "merged"}, "Received mention"),
        _box(item.status in {"resolving", "verified", "merged"}, "Analyzed repository and PR"),
        _box(item.status in {"verified", "merged"}, "Merged locally and resolved conflicts"),
        _box(item.status in {"verified", "merged"}, "Verification passed"),
        _box(item.status == "merged", "Merged through GitHub"),
        "",
        "## Conflict Files",
        "",
        *(f"- `{file}`" for file in item.conflict_files),
        "",
        "## Setup",
        "",
        *_setup_lines(item),
        "",
        "## Verification",
        "",
        *_verification_lines(item),
        "",
        "## Summary",
        "",
        item.resolution_summary or "No resolution summary recorded yet.",
    ]
    if item.blocked_reason:
        lines.extend(["", "## Blocked Reason", "", item.blocked_reason])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    run.checklist_path = path
    return path


def status_comment(run: ConflictRunState) -> str:
    item = run.checklist
    lines = [
        "## MORE AGENTS Conflict PR Consolidator",
        "",
        f"Status: `{item.status}`",
        f"Run: `{run.run_id}`",
        "",
        item.resolution_summary or "The app is processing this mentioned PR.",
    ]
    if item.conflict_files:
        lines.extend(["", "Conflict files:", *[f"- `{path}`" for path in item.conflict_files]])
    if item.setup_warnings:
        lines.extend(["", "Setup warnings:", *[f"- {warning}" for warning in item.setup_warnings]])
    if item.verification:
        failed = [result for result in item.verification if result.return_code != 0]
        state = "passed" if not failed else "failed"
        lines.extend(["", f"Verification: `{state}`"])
    if item.blocked_reason:
        lines.extend(["", "Blocked:", item.blocked_reason])
    return "\n".join(lines)


def _box(done: bool, text: str) -> str:
    return f"- [{'x' if done else ' '}] {text}"


def _setup_lines(item: ConflictChecklistItem) -> list[str]:
    lines: list[str] = []
    if item.dependency_installation:
        for result in item.dependency_installation:
            status = "passed" if result.return_code == 0 else f"failed ({result.return_code})"
            lines.append(f"- `{result.command}`: {status}")
    else:
        lines.append("Dependency installation was skipped.")
    lines.extend(f"- Warning: {warning}" for warning in item.setup_warnings)
    return lines


def _verification_lines(item: ConflictChecklistItem) -> list[str]:
    if not item.verification:
        return ["No verification commands have run yet."]
    lines: list[str] = []
    for result in item.verification:
        status = "passed" if result.return_code == 0 else f"failed ({result.return_code})"
        lines.append(f"- `{result.command}`: {status}")
    return lines
