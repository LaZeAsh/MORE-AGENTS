from __future__ import annotations

import asyncio
import shlex
from dataclasses import dataclass
from pathlib import Path

from more_agents.config import CodexConfig
from more_agents.models import CommandResult


class CodexError(RuntimeError):
    pass


@dataclass
class CodexRunResult:
    command: list[str]
    return_code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    def to_command_result(self) -> CommandResult:
        stderr = self.stderr
        if self.timed_out:
            timeout_message = "Codex CLI timed out."
            stderr = f"{stderr}\n{timeout_message}".strip()
        return CommandResult(
            command=shlex.join(self.command),
            return_code=self.return_code,
            stdout=self.stdout,
            stderr=stderr,
        )


class CodexRunner:
    def __init__(self, config: CodexConfig) -> None:
        self.config = config

    async def run(self, worktree: Path, prompt: str) -> CodexRunResult:
        command = self.config.command
        if not command:
            raise CodexError("Codex command cannot be empty.")
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=worktree,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise CodexError(f"Failed to start Codex CLI `{shlex.join(command)}`: {exc}") from exc

        timed_out = False
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(prompt.encode("utf-8")),
                timeout=self.config.timeout_seconds,
            )
        except TimeoutError:
            timed_out = True
            process.kill()
            stdout, stderr = await process.communicate()

        return CodexRunResult(
            command=command,
            return_code=process.returncode if process.returncode is not None else -1,
            stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"),
            timed_out=timed_out,
        )
