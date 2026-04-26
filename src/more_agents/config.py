from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from more_agents.models import ModelProfile, ProviderName


class CodexConfig(BaseModel):
    command: list[str] = Field(
        default_factory=lambda: [
            "codex",
            "exec",
            "--dangerously-bypass-approvals-and-sandbox",
            "-",
        ]
    )
    timeout_seconds: int = 1800


class GitHubAppConfig(BaseModel):
    app_id_env: str = "GITHUB_APP_ID"
    private_key_env: str = "GITHUB_APP_PRIVATE_KEY"
    private_key_path_env: str = "GITHUB_APP_PRIVATE_KEY_PATH"
    webhook_secret_env: str = "GITHUB_WEBHOOK_SECRET"
    mention_name: str = "@more-agents"
    allowed_commands: list[str] = Field(default_factory=lambda: ["resolve", "merge"])


class ConflictConfig(BaseModel):
    workspace_root: str = ".more-agents/workspaces"
    install_dependencies: bool = False
    require_dependency_installation: bool = False
    install_timeout_seconds: int = 900
    verification_timeout_seconds: int = 1200
    cleanup_workspaces: bool = True
    allow_javascript_lifecycle_scripts: bool = False
    repair_attempts: int = 2
    basic_check_commands: list[str] = Field(default_factory=list)


class AppConfig(BaseModel):
    max_agents: int = 10
    max_iterations: int = 1
    test_commands: list[str] = Field(default_factory=list)
    codex: CodexConfig = Field(default_factory=CodexConfig)
    github_app: GitHubAppConfig = Field(default_factory=GitHubAppConfig)
    conflicts: ConflictConfig = Field(default_factory=ConflictConfig)
    providers: dict[str, ModelProfile] = Field(default_factory=dict)
    github_token_env: str = "GITHUB_TOKEN"
    openai_api_key_env: str = "OPENAI_API_KEY"
    anthropic_api_key_env: str = "ANTHROPIC_API_KEY"

    def model_post_init(self, __context: object) -> None:
        self.providers = DEFAULT_PROFILES | self.providers


DEFAULT_PROFILES = {
    "planner": ModelProfile(provider=ProviderName.ANTHROPIC, model="claude-opus-4-7"),
    "reviewer": ModelProfile(provider=ProviderName.ANTHROPIC, model="claude-opus-4-7"),
    "consolidator": ModelProfile(provider=ProviderName.ANTHROPIC, model="claude-opus-4-7"),
}


def load_config(root: Path) -> AppConfig:
    path = root / ".more-agents.yaml"
    data = {}
    if path.exists():
        data = yaml.safe_load(path.read_text()) or {}
    return AppConfig.model_validate(data)


def load_env_files(*roots: Path) -> list[Path]:
    loaded: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        path = (root / ".env").resolve()
        if path in seen or not path.exists():
            continue
        seen.add(path)
        _load_env_file(path)
        loaded.append(path)
    return loaded


def _load_env_file(path: Path) -> None:
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", maxsplit=1)
        key = key.strip()
        if not key:
            continue
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)
