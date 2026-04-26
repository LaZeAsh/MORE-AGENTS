import subprocess

import pytest

from more_agents.config import AppConfig, ConflictConfig
from more_agents.conflict_analysis import analyze_pr, analyze_repository, build_pr_diff_context
from more_agents.conflict_app import ConflictWebhookApp
from more_agents.conflict_report import status_comment, write_checklist
from more_agents.conflict_workspace import (
    ConflictWorkspace,
    _default_check_commands,
    _install_commands,
    conflict_files,
    merge_pr_head,
)
from more_agents.models import (
    CommandResult,
    ConflictChecklistItem,
    ConflictRunState,
    MentionedPullRequest,
    PullRequestRef,
    PullRequestState,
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


def test_pr_analysis_includes_trigger_comment_and_diff_context(tmp_path):
    pr = _mentioned_pr(
        mention_body="@more-agents resolve preserve the public API",
        changed_files=["src/app.py"],
    )

    analysis = analyze_pr(pr, diff_context="## Diff stat\n src/app.py | 2 ++")

    assert analysis.trigger_comment == "preserve the public API"
    assert "Triggering comment context" in analysis.objective
    assert "preserve the public API" in analysis.objective
    assert "src/app.py | 2 ++" in analysis.diff_context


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
    diff_context = build_pr_diff_context(workspace, pr)
    result = merge_pr_head(workspace, pr)

    assert "Diff stat" in diff_context
    assert "README.md" in diff_context
    assert result.returncode != 0
    assert conflict_files(workspace) == ["README.md"]


def test_uv_python_projects_use_uv_for_install_and_verification(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname='app'\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")

    assert _install_commands(tmp_path, allow_scripts=False) == ["uv sync --frozen --all-extras"]
    assert _default_check_commands(tmp_path)[:2] == ["uv run pytest", "uv run ruff check ."]


def test_plain_python_projects_keep_python_verification(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname='app'\n", encoding="utf-8")

    assert _default_check_commands(tmp_path)[:2] == [
        "python -m pytest",
        "python -m ruff check .",
    ]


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


def test_codex_prompt_includes_memory_comment_and_diff_context(tmp_path):
    pr = _mentioned_pr(mention_body="@more-agents resolve keep adapters small")
    run = ConflictRunState(
        repo=pr.repo,
        pr=pr,
        root=tmp_path,
        checklist=ConflictChecklistItem(
            pr_number=pr.number,
            title=pr.title,
            conflict_files=["README.md"],
        ),
    )
    run.repository_analysis = analyze_repository(tmp_path)
    run.pr_analysis = analyze_pr(pr, diff_context="## Diff stat\n README.md | 1 +")
    app = ConflictWebhookApp(tmp_path, AppConfig())

    prompt = app._codex_prompt(
        run,
        "Resolve conflicts.",
        memory_summary="Prior resolution: prefer adapter boundaries.",
    )

    assert "Repository memory:" in prompt
    assert "Prior resolution: prefer adapter boundaries." in prompt
    assert "Triggering PR comment:" in prompt
    assert "keep adapters small" in prompt
    assert "PR diff context:" in prompt
    assert "README.md | 1 +" in prompt
    assert "git diff --stat" in prompt


@pytest.mark.asyncio
async def test_publish_merges_replacement_pr_when_head_is_not_writable(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _commit(repo, "README.md", "resolved\n", "resolved")
    pr = _mentioned_pr()
    pr.head_writable = False
    pr.base.ref = "release"
    run = ConflictRunState(
        repo=pr.repo,
        pr=pr,
        root=tmp_path,
        checklist=ConflictChecklistItem(pr_number=pr.number, title=pr.title),
    )
    app = ConflictWebhookApp(tmp_path, AppConfig())
    fake_github = _FakeReplacementGitHub()

    monkeypatch.setattr(
        "more_agents.conflict_app._push_resolution_branch",
        lambda workspace, branch: CommandResult(
            command=f"git push origin HEAD:{branch}",
            return_code=0,
        ),
    )

    await app._publish_and_merge(fake_github, run, repo, pushed_sha="resolved-sha")

    assert fake_github.created_base == "release"
    assert fake_github.merged_numbers == [44]
    assert run.metadata["replacement_pr"]["number"] == 44


class _FakeReplacementGitHub:
    created_base: str | None = None
    merged_numbers: list[int]

    def __init__(self) -> None:
        self.merged_numbers = []

    async def create_or_update_pr(
        self,
        branch: str,
        title: str,
        body: str,
        *,
        base: str = "main",
    ) -> PullRequestState:
        self.created_base = base
        return PullRequestState(
            branch=branch,
            title=title,
            body=body,
            number=44,
            url="https://github.test/pr/44",
        )

    async def merge_pr_number(
        self,
        number: int,
        *,
        sha: str | None = None,
        commit_title: str | None = None,
    ) -> dict:
        self.merged_numbers.append(number)
        return {"merged": True, "sha": sha, "commit_title": commit_title}


def _mentioned_pr(
    *,
    base_sha: str = "base",
    head_sha: str = "head",
    clone_url: str = "https://github.com/owner/repo.git",
    changed_files: list[str] | None = None,
    mention_body: str = "@more-agents resolve",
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
        mention_body=mention_body,
    )
