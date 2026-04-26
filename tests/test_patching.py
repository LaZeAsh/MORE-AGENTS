import base64

import pytest

from more_agents.models import FileOperation, PatchAction, TaskKind, WorkPackage
from more_agents.patching import (
    PatchValidationError,
    validate_file_operation,
    validate_patch_ownership,
)


def _package(ownership: list[str]) -> WorkPackage:
    return WorkPackage(
        id="task-test",
        title="Test",
        description="Test package",
        kind=TaskKind.BACKEND,
        ownership=ownership,
    )


def _new_file_patch(path: str) -> PatchAction:
    return PatchAction(
        path=path,
        diff=(
            f"diff --git a/{path} b/{path}\n"
            "new file mode 100644\n"
            "index 0000000..1111111\n"
            "--- /dev/null\n"
            f"+++ b/{path}\n"
            "@@ -0,0 +1 @@\n"
            "+hello\n"
        ),
    )


def test_validate_patch_allows_owned_glob_path():
    validate_patch_ownership(_new_file_patch("src/more_agents/generated.md"), _package(["src/**"]))


def test_validate_patch_allows_path_outside_focus_metadata():
    validate_patch_ownership(_new_file_patch("docs/generated.md"), _package(["src/**"]))


def test_validate_patch_rejects_traversal():
    with pytest.raises(PatchValidationError):
        validate_patch_ownership(_new_file_patch("../outside.md"), _package(["**"]))


def test_validate_patch_rejects_protected_path():
    with pytest.raises(PatchValidationError):
        validate_patch_ownership(_new_file_patch(".more-agents/runs/state.json"), _package(["**"]))


def test_validate_file_operation_allows_base64_content():
    encoded = base64.b64encode(b"# hello\n").decode("ascii")

    validate_file_operation(
        FileOperation(action="write", path="docs/generated.md", content_base64=encoded),
        _package(["docs/**"]),
    )


def test_validate_file_operation_rejects_invalid_base64_content():
    with pytest.raises(PatchValidationError):
        validate_file_operation(
            FileOperation(action="write", path="docs/generated.md", content_base64="not-valid!"),
            _package(["docs/**"]),
        )
