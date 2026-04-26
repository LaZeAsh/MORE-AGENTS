from more_agents.git_service import GitService


def test_remote_matches_repo_supports_https_and_ssh(tmp_path):
    git = GitService(tmp_path)
    git.ensure_repository("remote")
    git.run(["remote", "add", "origin", "git@github.com:Owner/Repo.git"])

    assert git.remote_matches_repo("owner/repo")
    assert not git.remote_matches_repo("owner/other")
