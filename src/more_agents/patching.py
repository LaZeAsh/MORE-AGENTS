from __future__ import annotations

import base64
import fnmatch
import re
from binascii import Error as Base64Error
from pathlib import PurePosixPath

from more_agents.models import FileOperation, PatchAction, WorkPackage

PROTECTED_PATTERNS = (
    ".git/**",
    ".venv/**",
    ".more-agents/runs/**",
)


class PatchValidationError(ValueError):
    pass


def touched_paths(diff: str) -> set[str]:
    paths: set[str] = set()
    for line in diff.splitlines():
        if not line.startswith(("--- ", "+++ ", "diff --git ")):
            continue
        if line.startswith("diff --git "):
            parts = line.split()
            candidates = parts[2:4]
        else:
            candidates = [line[4:].strip()]
        for candidate in candidates:
            path = _normalize_diff_path(candidate)
            if path is not None:
                paths.add(path)
    return paths


def validate_patch_ownership(patch: PatchAction, package: WorkPackage) -> None:
    paths = touched_paths(patch.diff) or {patch.path}
    for path in paths:
        _validate_safe_path(path)


def validate_patches(patches: list[PatchAction], package: WorkPackage) -> None:
    for patch in patches:
        validate_patch_ownership(patch, package)


def validate_file_operation(operation: FileOperation, package: WorkPackage) -> None:
    _validate_safe_path(operation.path)
    if operation.action == "write":
        if operation.content is None and operation.content_base64 is None:
            raise PatchValidationError(
                f"Write operation for `{operation.path}` needs content or content_base64"
            )
        if operation.content_base64 is not None:
            try:
                base64.b64decode(operation.content_base64, validate=True).decode("utf-8")
            except (Base64Error, UnicodeDecodeError) as exc:
                raise PatchValidationError(
                    f"Write operation for `{operation.path}` has invalid content_base64: {exc}"
                ) from exc


def validate_file_operations(operations: list[FileOperation], package: WorkPackage) -> None:
    for operation in operations:
        validate_file_operation(operation, package)


def validate_changed_paths(paths: list[str]) -> None:
    for path in paths:
        for candidate in _status_path_candidates(path):
            _validate_safe_path(candidate)


def _normalize_diff_path(raw: str) -> str | None:
    raw = raw.split("\t", maxsplit=1)[0].strip()
    if raw == "/dev/null":
        return None
    if raw.startswith(("a/", "b/")):
        raw = raw[2:]
    return raw


def _validate_safe_path(path: str) -> None:
    if path.startswith("/"):
        raise PatchValidationError(f"Absolute paths are not allowed: {path}")
    pure = PurePosixPath(path)
    if ".." in pure.parts:
        raise PatchValidationError(f"Parent-directory traversal is not allowed: {path}")
    if any(fnmatch.fnmatch(path, pattern) for pattern in PROTECTED_PATTERNS):
        raise PatchValidationError(f"Protected path cannot be edited: {path}")
    if re.match(r"^[A-Za-z]:", path):
        raise PatchValidationError(f"Drive-qualified paths are not allowed: {path}")


def _status_path_candidates(path: str) -> list[str]:
    if " -> " not in path:
        return [path]
    return [item.strip() for item in path.split(" -> ") if item.strip()]


def _is_owned(path: str, ownership: list[str]) -> bool:
    if not ownership:
        return True
    return any(_matches_pattern(path, pattern) for pattern in ownership)


def _matches_pattern(path: str, pattern: str) -> bool:
    normalized = pattern.rstrip("/")
    if normalized.endswith("/**"):
        prefix = normalized[:-3]
        return path == prefix or path.startswith(f"{prefix}/")
    return fnmatch.fnmatch(path, normalized)
