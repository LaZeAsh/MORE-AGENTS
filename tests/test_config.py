import os

from more_agents.config import AppConfig, load_env_files


def test_load_env_files_loads_values_without_overriding_existing(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "OPENAI_API_KEY=from-file\n"
        "ANTHROPIC_API_KEY='quoted-value'\n"
        "EXISTING_KEY=from-file\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EXISTING_KEY", "from-env")

    loaded = load_env_files(tmp_path)

    assert loaded == [env_file.resolve()]
    assert os.environ["OPENAI_API_KEY"] == "from-file"
    assert os.environ["ANTHROPIC_API_KEY"] == "quoted-value"
    assert os.environ["EXISTING_KEY"] == "from-env"


def test_codex_default_bypasses_approvals_and_sandbox():
    config = AppConfig()

    assert config.codex.command == [
        "codex",
        "exec",
        "--dangerously-bypass-approvals-and-sandbox",
        "-",
    ]
