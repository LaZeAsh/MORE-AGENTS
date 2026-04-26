import subprocess

from more_agents.config import ConflictConfig
from more_agents.conflict_analysis import analyze_pr, analyze_repository
from more_agents.conflict_report import status_comment, write_checklist
from more_agents.conflict_workspace import ConflictWorkspace, conflict_files, merge_pr_head
from more_agents.models import (
    ConflictChecklistItem,
    ConflictRunState,
    MentionedPullRequest,
    PullRequestRef,
)


def _git(root, *args):
    completed = subprocess.run(
        ["git", *args],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def _commit(root, path, content, message):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(root, "add", path)
    _git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        message,
    )
    return _git(root, "rev-parse", "HEAD")


def test_repository_and_pr_analysis_use_real_files(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# App\n\nDoes useful work.\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname='app'\n", encoding="utf-8")
    pr = _mentioned_pr(changed_files=["src/app.py", "tests/test_app.py"])

    repo_analysis = analyze_repository(repo)
    pr_analysis = analyze_pr(pr)

    assert "Does useful work" in repo_analysis.summary
    assert repo_analysis.detected_ecosystems == ["python"]
    assert "PR #7" in pr_analysis.objective
    assert pr_analysis.risk_areas == ["src", "tests"]


def test_workspace_attempts_real_local_merge_and_detects_conflict(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-b", "main")
    base_sha = _commit(source, "README.md", "base\n", "base")
    _git(source, "checkout", "-B", "feature")
    head_sha = _commit(source, "README.md", "feature\n", "feature")
    _git(source, "checkout", "main")
    base_sha = _commit(source, "README.md", "main\n", "main")

    pr = _mentioned_pr(
        base_sha=base_sha,
        head_sha=head_sha,
        clone_url=str(source),
        changed_files=["README.md"],
    )
    manager = ConflictWorkspace(tmp_path / "state", ConflictConfig(), token="token")

    workspace = manager.prepare(pr)
    result = merge_pr_head(workspace, pr)

    assert result.returncode != 0
    assert conflict_files(workspace) == ["README.md"]


def test_checklist_report_and_status_comment_are_written(tmp_path):
    pr = _mentioned_pr()
    run = ConflictRunState(
        repo=pr.repo,
        pr=pr,
        root=tmp_path,
        checklist=ConflictChecklistItem(
            pr_number=pr.number,
            title=pr.title,
            status="blocked",
            webhook_delivery_id="delivery-1",
            conflict_files=["README.md"],
            blocked_reason="Verification failed.",
        ),
    )

    path = write_checklist(run)
    comment = status_comment(run)

    assert path.exists()
    assert "Verification failed" in path.read_text(encoding="utf-8")
    assert "Status: `blocked`" in comment


def _mentioned_pr(
    *,
    base_sha: str = "base",
    head_sha: str = "head",
    clone_url: str = "https://github.com/owner/repo.git",
    changed_files: list[str] | None = None,
) -> MentionedPullRequest:
    return MentionedPullRequest(
        repo="owner/repo",
        number=7,
        title="Resolve conflicts",
        body="This PR updates the app.",
        base=PullRequestRef(
            owner="owner",
            repo="repo",
            ref="main",
            sha=base_sha,
            clone_url=clone_url,
        ),
        head=PullRequestRef(
            owner="owner",
            repo="repo",
            ref="feature",
            sha=head_sha,
            clone_url=clone_url,
        ),
        changed_files=changed_files or ["README.md"],
        delivery_id="delivery-1",
        mention_body="@more-agents resolve",
    )
