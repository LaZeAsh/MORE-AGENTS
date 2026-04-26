from pathlib import Path

from typer.testing import CliRunner

from more_agents.cli import _default_webhook_root, _prepare_webhook_root, app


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


def test_webhook_root_defaults_to_user_writable_state_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("MORE_AGENTS_STATE_ROOT", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    root = _prepare_webhook_root(None)

    assert root == tmp_path / ".more-agents-state"
    assert root.exists()


def test_webhook_root_can_be_configured_by_environment(tmp_path, monkeypatch):
    configured = tmp_path / "org-state"
    monkeypatch.setenv("MORE_AGENTS_STATE_ROOT", str(configured))

    assert _default_webhook_root() == configured
