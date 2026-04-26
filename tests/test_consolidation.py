from pathlib import Path

from more_agents.config import AppConfig
from more_agents.consolidation import ConsolidationService
from more_agents.git_service import GitService
from more_agents.models import AgentResult, ProjectGoal, RunState


def _commit_file(root: Path, path: str, text: str, message: str) -> str:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    git = GitService(root)
    git.run(["add", path])
    return git.commit_all(message) or ""


def test_consolidation_merges_successful_branch_to_main(tmp_path):
    git = GitService(tmp_path)
    git.ensure_repository("Consolidation test")
    git.create_or_reset_branch("more-agents/run/task-1", "main")
    commit = _commit_file(tmp_path, "docs/a.md", "hello\n", "worker commit")
    git.checkout("main")
    run = RunState(
        run_id="run",
        goal=ProjectGoal(idea="Consolidate"),
        root=tmp_path,
        results=[
            AgentResult(
                assignment_id="task-1",
                status="completed",
                summary="done",
                branch_name="more-agents/run/task-1",
                commit_hash=commit,
            )
        ],
    )

    run, messages = ConsolidationService(tmp_path, AppConfig(test_commands=[])).consolidate(run)

    assert any("Merged more-agents/run/task-1" in message for message in messages)
    assert (tmp_path / "docs" / "a.md").exists()
    assert run.consolidated_commit_hashes
    assert run.metadata["branch_summaries"][0]["changed_files"] == ["docs/a.md"]


def test_consolidation_blocks_on_conflict_without_recording_commit(tmp_path):
    git = GitService(tmp_path)
    git.ensure_repository("Conflict test")
    _commit_file(tmp_path, "README.md", "main\n", "main readme")
    git.create_or_reset_branch("more-agents/run/task-1", "main")
    commit = _commit_file(tmp_path, "README.md", "worker\n", "worker readme")
    git.checkout("main")
    _commit_file(tmp_path, "README.md", "main changed\n", "main changed")
    run = RunState(
        run_id="run",
        goal=ProjectGoal(idea="Conflict"),
        root=tmp_path,
        results=[
            AgentResult(
                assignment_id="task-1",
                status="completed",
                summary="done",
                branch_name="more-agents/run/task-1",
                commit_hash=commit,
            )
        ],
    )

    run, messages = ConsolidationService(tmp_path, AppConfig(test_commands=[])).consolidate(run)

    assert any("Consolidation blocked" in message for message in messages)
    assert not run.consolidated_commit_hashes
    assert run.results[0].status == "failed"
