import json

import httpx
import pytest

from more_agents.github import GitHubService


@pytest.mark.asyncio
async def test_github_create_pr_uses_existing_open_pr(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.method == "GET":
            return httpx.Response(
                200,
                request=request,
                json=[{"number": 7, "html_url": "https://github.test/pr/7"}],
            )
        return httpx.Response(
            200,
            request=request,
            json={"number": 7, "html_url": "https://github.test/pr/7"},
        )

    transport = httpx.MockTransport(handler)
    original_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)

    pr = await GitHubService("owner/repo").create_or_update_pr("branch", "title", "body")

    assert pr.number == 7
    assert pr.url == "https://github.test/pr/7"
    assert calls == ["GET /repos/owner/repo/pulls", "PATCH /repos/owner/repo/pulls/7"]


@pytest.mark.asyncio
async def test_github_create_pr_uses_requested_base_branch(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    payloads: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, request=request, json=[])
        payloads.append(json.loads(request.content))
        return httpx.Response(
            201,
            request=request,
            json={"number": 8, "html_url": "https://github.test/pr/8"},
        )

    transport = httpx.MockTransport(handler)
    original_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)

    pr = await GitHubService("owner/repo").create_or_update_pr(
        "branch",
        "title",
        "body",
        base="release",
    )

    assert pr.number == 8
    assert payloads == [{"head": "branch", "base": "release", "title": "title", "body": "body"}]


@pytest.mark.asyncio
async def test_github_create_pr_records_network_error(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "token")

    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("dns failed", request=request)

    transport = httpx.MockTransport(handler)
    original_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)

    pr = await GitHubService("owner/repo").create_or_update_pr("branch", "title", "body")

    assert pr.blocked_reason
    assert "GitHub network error" in pr.blocked_reason


@pytest.mark.asyncio
async def test_github_ensure_repo_returns_existing(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        return httpx.Response(200, request=request, json={"full_name": "owner/repo"})

    transport = httpx.MockTransport(handler)
    original_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)

    status = await GitHubService("owner/repo").ensure_repo()

    assert status == "existing"
    assert calls == ["GET /repos/owner/repo"]


@pytest.mark.asyncio
async def test_github_ensure_repo_creates_user_repo(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/repos/owner/repo":
            return httpx.Response(404, request=request, json={"message": "Not Found"})
        if request.url.path == "/user":
            return httpx.Response(200, request=request, json={"login": "owner"})
        return httpx.Response(201, request=request, json={"full_name": "owner/repo"})

    transport = httpx.MockTransport(handler)
    original_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)

    status = await GitHubService("owner/repo").ensure_repo()

    assert status == "created"
    assert calls == ["GET /repos/owner/repo", "GET /user", "POST /user/repos"]


@pytest.mark.asyncio
async def test_github_ensure_repo_creates_org_repo(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/repos/org/repo":
            return httpx.Response(404, request=request, json={"message": "Not Found"})
        if request.url.path == "/user":
            return httpx.Response(200, request=request, json={"login": "owner"})
        return httpx.Response(201, request=request, json={"full_name": "org/repo"})

    transport = httpx.MockTransport(handler)
    original_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)

    status = await GitHubService("org/repo").ensure_repo()

    assert status == "created"
    assert calls == ["GET /repos/org/repo", "GET /user", "POST /orgs/org/repos"]


@pytest.mark.asyncio
async def test_github_ensure_repo_reports_create_permission_error(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "token")

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/owner/repo":
            return httpx.Response(404, request=request, json={"message": "Not Found"})
        if request.url.path == "/user":
            return httpx.Response(200, request=request, json={"login": "owner"})
        return httpx.Response(403, request=request, json={"message": "Forbidden"})

    transport = httpx.MockTransport(handler)
    original_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)

    with pytest.raises(RuntimeError, match="denied repository creation"):
        await GitHubService("owner/repo").ensure_repo()
