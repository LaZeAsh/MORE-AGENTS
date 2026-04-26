from __future__ import annotations

from pathlib import Path

from more_agents.models import MemoryEntry, ProjectGoal

MEMORY_FILES = {
    "goal": "goal.md",
    "architecture": "architecture.md",
    "decisions": "decisions.md",
    "merge_history": "merge-history.md",
    "agent_ledger": "agent-ledger.md",
    "run_status": "run-status.md",
}


class MarkdownMemory:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.memory_dir = root / ".more-agents" / "memory"

    def initialize(self, goal: ProjectGoal) -> None:
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        goal_path = self.memory_dir / MEMORY_FILES["goal"]
        if not goal_path.exists():
            goal_path.write_text(f"# Goal\n\n{goal.idea}\n", encoding="utf-8")
        for filename in MEMORY_FILES.values():
            path = self.memory_dir / filename
            if not path.exists():
                title = filename.removesuffix(".md").replace("-", " ").title()
                path.write_text(f"# {title}\n", encoding="utf-8")

    def append(self, entry: MemoryEntry) -> None:
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        filename = MEMORY_FILES.get(entry.category, "decisions.md")
        path = self.memory_dir / filename
        stamp = entry.created_at.isoformat()
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"\n## {stamp}\n\n{entry.text}\n")

    def file_references(self) -> dict[str, Path]:
        return {
            category: self.memory_dir / filename
            for category, filename in MEMORY_FILES.items()
        }

    def reference_text(self) -> str:
        references = self.file_references()
        return "\n".join(
            f"- {category}: {path}" for category, path in references.items()
        )

    def summary(self, max_chars: int = 6000) -> str:
        if not self.memory_dir.exists():
            return ""
        chunks: list[str] = []
        for filename in MEMORY_FILES.values():
            path = self.memory_dir / filename
            if path.exists():
                chunks.append(path.read_text(encoding="utf-8"))
        return "\n\n".join(chunks)[-max_chars:]
