from more_agents.git_service import GitService


def test_ensure_repository_creates_missing_directory_with_initial_commit(tmp_path):
    root = tmp_path / "new-repo"
    git = GitService(root)

    status = git.ensure_repository(idea="Build a generated app")

    assert status == "created"
    assert root.exists()
    assert git.is_git_repo()
    assert git.has_commits()
    assert (root / "README.md").exists()


def test_ensure_repository_initializes_existing_non_git_directory(tmp_path):
    root = tmp_path / "existing"
    root.mkdir()

    status = GitService(root).ensure_repository(idea="Build here")

    assert status == "created"
    assert GitService(root).is_git_repo()
    assert GitService(root).has_commits()
    assert (root / "README.md").exists()


def test_ensure_repository_creates_nested_repo_under_parent_repo(tmp_path):
    parent = tmp_path / "parent"
    parent.mkdir()
    parent_git = GitService(parent)
    parent_git.ensure_repository(idea="Parent repo")
    child = parent / "child"

    status = GitService(child).ensure_repository(idea="Child repo")

    assert status == "created"
    assert GitService(child).is_git_repo_root()
    assert GitService(child).has_commits()
    assert GitService(parent).is_git_repo_root()
