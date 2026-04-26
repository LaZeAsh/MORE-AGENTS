from typer.testing import CliRunner

from more_agents.cli import app


def test_run_creates_missing_root_repository(tmp_path):
    root = tmp_path / "generated-repo"
    runner = CliRunner()

    result = runner.invoke(
        app,
        [
            "run",
            "--root",
            str(root),
            "--idea",
            "Build a generated app",
            "--repo",
            "owner/generated-repo",
            "--max-agents",
            "1",
            "--dry-run",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Created git repository" in result.output
    assert "completed=True" in result.output
    assert "[more-agents] planned 1 work package(s)" in result.output
    assert "[more-agents] launching 1 agent(s)" in result.output
    assert (root / ".git").exists()
    assert (root / "README.md").exists()
    assert (root / ".more-agents" / "memory" / "goal.md").exists()


def test_run_requires_root_for_live_repo_work():
    runner = CliRunner()

    result = runner.invoke(
        app,
        [
            "run",
            "--idea",
            "Build app",
            "--repo",
            "owner/repo",
            "--max-agents",
            "1",
        ],
    )

    assert result.exit_code != 0
    assert "Pass --root" in result.output
