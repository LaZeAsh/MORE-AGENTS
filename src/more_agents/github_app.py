from __future__ import annotations

import hmac
import os
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import httpx
import jwt

from more_agents.config import GitHubAppConfig


class GitHubAppError(RuntimeError):
    pass


@dataclass(frozen=True)
class InstallationToken:
    token: str
    expires_at: str


def verify_webhook_signature(secret: str, body: bytes, signature: str | None) -> bool:
    if not signature or not signature.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def mention_command(body: str, mention_name: str, allowed_commands: list[str]) -> str | None:
    normalized = body.strip().lower()
    mention = mention_name.lower()
    if not normalized.startswith(mention):
        return None
    parts = normalized.split()
    if len(parts) < 2:
        return None
    command = parts[1].strip()
    return command if command in {item.lower() for item in allowed_commands} else None


class GitHubAppAuthenticator:
    def __init__(self, config: GitHubAppConfig) -> None:
        self.config = config

    def app_id(self) -> str:
        value = os.getenv(self.config.app_id_env)
        if not value:
            raise GitHubAppError(f"{self.config.app_id_env} is required.")
        return value

    def webhook_secret(self) -> str:
        value = os.getenv(self.config.webhook_secret_env)
        if not value:
            raise GitHubAppError(f"{self.config.webhook_secret_env} is required.")
        return value

    def private_key(self) -> str:
        inline = os.getenv(self.config.private_key_env)
        if inline:
            return inline.replace("\\n", "\n")
        path = os.getenv(self.config.private_key_path_env)
        if path:
            return Path(path).read_text(encoding="utf-8")
        raise GitHubAppError(
            f"{self.config.private_key_env} or {self.config.private_key_path_env} is required."
        )

    def app_jwt(self) -> str:
        now = int(time.time())
        payload = {
            "iat": now - 60,
            "exp": now + 9 * 60,
            "iss": self.app_id(),
        }
        return jwt.encode(payload, self.private_key(), algorithm="RS256")

    async def installation_token(self, installation_id: int) -> InstallationToken:
        headers = {
            "Authorization": f"Bearer {self.app_jwt()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(
                f"https://api.github.com/app/installations/{installation_id}/access_tokens",
                headers=headers,
            )
            response.raise_for_status()
        data = response.json()
        return InstallationToken(
            token=data["token"],
            expires_at=data.get("expires_at", ""),
        )
