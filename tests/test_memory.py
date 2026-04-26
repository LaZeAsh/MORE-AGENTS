from more_agents.memory import MarkdownMemory
from more_agents.models import MemoryEntry, ProjectGoal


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
