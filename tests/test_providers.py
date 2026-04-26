import httpx
import pytest

from more_agents.models import (
    AgentAssignment,
    AgentResult,
    ModelProfile,
    ProviderName,
    TaskKind,
    WorkPackage,
)
from more_agents.providers import (
    OpenAIProvider,
    ProviderError,
    _build_prompt,
    _network_error_message,
)


def _assignment() -> AgentAssignment:
    package = WorkPackage(
        id="task-provider",
        title="Provider task",
        description="Test provider errors",
        kind=TaskKind.BACKEND,
        ownership=["README.md"],
    )
    return AgentAssignment(
        work_package=package,
        profile_name="backend_worker",
        profile=ModelProfile(provider=ProviderName.OPENAI, model="bad-model"),
        branch_name="more-agents/test/task-provider",
        worktree_path="/tmp/task-provider",
    )


def test_provider_prompt_requires_base64_file_operations():
    prompt = _build_prompt(_assignment(), "memory")

    assert "content_base64" in prompt
    assert "Do not put raw multiline source code in content" in prompt
    assert prompt.index('"file_operations"') < prompt.index('"summary"')


def test_agent_result_schema_prioritizes_changes_before_summary():
    properties = list(AgentResult.model_json_schema()["properties"])

    assert properties.index("file_operations") < properties.index("summary")
    assert properties.index("patches") < properties.index("summary")


@pytest.mark.asyncio
async def test_openai_provider_wraps_http_error(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            request=request,
            json={"error": {"message": "bad request"}},
        )

    transport = httpx.MockTransport(handler)
    original_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)

    with pytest.raises(ProviderError, match="OpenAI API error 400"):
        await OpenAIProvider(_assignment().profile).run(_assignment(), "memory")


@pytest.mark.asyncio
async def test_openai_provider_wraps_network_error(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("dns failed", request=request)

    transport = httpx.MockTransport(handler)
    original_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)

    with pytest.raises(ProviderError, match="OpenAI network error"):
        await OpenAIProvider(_assignment().profile).run(_assignment(), "memory")


def test_network_error_message_includes_blank_exception_type():
    message = _network_error_message("Anthropic", httpx.ReadTimeout(""))

    assert "Anthropic network error (ReadTimeout):" in message
    assert "ReadTimeout('')" in message
