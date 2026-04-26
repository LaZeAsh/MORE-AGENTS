from more_agents.memory import MarkdownMemory
from more_agents.models import CommandResult, MemoryEntry, ProjectGoal


def test_markdown_memory_initializes_and_summarizes(tmp_path):
    memory = MarkdownMemory(tmp_path)
    memory.initialize(ProjectGoal(idea="Ship a big app"))
    memory.append(MemoryEntry(category="decisions", text="Use worktrees."))

    summary = memory.summary()

    assert "Ship a big app" in summary
    assert "Use worktrees." in summary


def test_markdown_memory_exposes_file_references(tmp_path):
    memory = MarkdownMemory(tmp_path)
    memory.initialize(ProjectGoal(idea="Ship a big app"))

    references = memory.reference_text()

    assert "goal:" in references
    assert str(tmp_path / ".more-agents" / "memory" / "goal.md") in references
    assert "architecture:" in references


def test_markdown_memory_writes_pr_resolution_files_into_summary(tmp_path):
    memory = MarkdownMemory(tmp_path)
    memory.initialize(ProjectGoal(idea="Merge mentioned PRs"))

    path = memory.write_pr_resolution(
        pr_number=7,
        title="Resolve conflicts",
        resolved_sha="abc123",
        changed_files=["src/app.py"],
        conflict_files=["src/app.py"],
        verification=[
            CommandResult(command="python -m pytest", return_code=0),
        ],
        design_patterns="Keep service boundaries narrow.",
    )

    assert path == tmp_path / ".more-agents" / "memory" / "pr-resolutions" / "pr-7.md"
    text = path.read_text(encoding="utf-8")
    assert "Design Patterns Accepted" in text
    assert "Keep service boundaries narrow." in text
    assert "python -m pytest" in memory.summary()
