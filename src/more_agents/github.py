from __future__ import annotations

import os
from urllib.parse import quote

import httpx

from more_agents.models import MentionedPullRequest, PullRequestRef, PullRequestState


class GitHubService:
    def __init__(
        self,
        repo: str | None,
        token_env: str = "GITHUB_TOKEN",
        token: str | None = None,
        dry_run: bool = False,
    ) -> None:
        self.repo = repo
        self.token = token or os.getenv(token_env)
        self.dry_run = dry_run

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    async def create_or_update_pr(
        self,
        branch: str,
        title: str,
        body: str,
        *,
        base: str = "main",
    ) -> PullRequestState:
        if self.dry_run or not self.repo:
            return PullRequestState(branch=branch, title=title, body=body, url=None)
        if not self.token:
            return PullRequestState(
                branch=branch,
                title=title,
                body=body,
                blocked_reason="GITHUB_TOKEN is required to create pull requests.",
            )
        async with httpx.AsyncClient(timeout=60) as client:
            try:
                existing = await self._find_open_pr(client, branch)
            except httpx.HTTPStatusError as exc:
                return self.blocked_pr_state(branch, title, body, _github_error(exc))
            except httpx.HTTPError as exc:
                return self.blocked_pr_state(branch, title, body, _github_network_error(exc))
            if existing:
                number = existing["number"]
                try:
                    response = await client.patch(
                        f"https://api.github.com/repos/{self.repo}/pulls/{number}",
                        headers=self.headers,
                        json={"title": title, "body": body},
                    )
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    return self.blocked_pr_state(branch, title, body, _github_error(exc))
                except httpx.HTTPError as exc:
                    return self.blocked_pr_state(branch, title, body, _github_network_error(exc))
                data = response.json()
                return PullRequestState(
                    branch=branch,
                    title=title,
                    body=body,
                    number=data.get("number"),
                    url=data.get("html_url"),
                )
            try:
                response = await client.post(
                    f"https://api.github.com/repos/{self.repo}/pulls",
                    headers=self.headers,
                    json={"head": branch, "base": base, "title": title, "body": body},
                )
                if response.status_code == 422:
                    return PullRequestState(
                        branch=branch,
                        title=title,
                        body=body,
                        blocked_reason="Pull request may already exist.",
                    )
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                return self.blocked_pr_state(branch, title, body, _github_error(exc))
            except httpx.HTTPError as exc:
                return self.blocked_pr_state(branch, title, body, _github_network_error(exc))
            data = response.json()
        return PullRequestState(
            branch=branch,
            title=title,
            body=body,
            number=data.get("number"),
            url=data.get("html_url"),
        )

    async def pull_request(self, number: int) -> dict:
        if not self.repo:
            raise RuntimeError("Repository is not configured.")
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.get(
                f"https://api.github.com/repos/{self.repo}/pulls/{number}",
                headers=self.headers,
            )
            response.raise_for_status()
        return response.json()

    async def pull_request_files(self, number: int) -> list[str]:
        if not self.repo:
            raise RuntimeError("Repository is not configured.")
        files: list[str] = []
        page = 1
        async with httpx.AsyncClient(timeout=60) as client:
            while True:
                response = await client.get(
                    f"https://api.github.com/repos/{self.repo}/pulls/{number}/files",
                    headers=self.headers,
                    params={"per_page": 100, "page": page},
                )
                response.raise_for_status()
                payload = response.json()
                files.extend(item["filename"] for item in payload)
                if len(payload) < 100:
                    break
                page += 1
        return files

    async def mentioned_pull_request(
        self,
        number: int,
        *,
        comment_id: int | None = None,
        comment_body: str = "",
        comment_author: str | None = None,
        installation_id: int | None = None,
        delivery_id: str | None = None,
    ) -> MentionedPullRequest:
        data = await self.pull_request(number)
        files = await self.pull_request_files(number)
        repo = data["base"]["repo"]["full_name"]
        return MentionedPullRequest(
            repo=repo,
            number=number,
            title=data.get("title") or "",
            body=data.get("body") or "",
            url=data.get("html_url"),
            base=_ref_from_payload(data["base"]),
            head=_ref_from_payload(data["head"]),
            head_writable=bool(data.get("maintainer_can_modify")),
            mergeable_state=data.get("mergeable_state"),
            changed_files=files,
            mention_comment_id=comment_id,
            mention_body=comment_body,
            mention_author=comment_author,
            installation_id=installation_id,
            delivery_id=delivery_id,
        )

    async def create_comment(self, issue_number: int, body: str) -> int:
        if not self.repo:
            raise RuntimeError("Repository is not configured.")
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(
                f"https://api.github.com/repos/{self.repo}/issues/{issue_number}/comments",
                headers=self.headers,
                json={"body": body},
            )
            response.raise_for_status()
        return int(response.json()["id"])

    async def update_comment(self, comment_id: int, body: str) -> None:
        if not self.repo:
            raise RuntimeError("Repository is not configured.")
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.patch(
                f"https://api.github.com/repos/{self.repo}/issues/comments/{comment_id}",
                headers=self.headers,
                json={"body": body},
            )
            response.raise_for_status()

    async def create_status(
        self,
        sha: str,
        state: str,
        description: str,
        context: str = "more-agents/conflict-pr-consolidator",
        target_url: str | None = None,
    ) -> None:
        if not self.repo:
            raise RuntimeError("Repository is not configured.")
        payload = {
            "state": state,
            "description": description[:140],
            "context": context,
        }
        if target_url:
            payload["target_url"] = target_url
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(
                f"https://api.github.com/repos/{self.repo}/statuses/{sha}",
                headers=self.headers,
                json=payload,
            )
            response.raise_for_status()

    async def create_repo(self, name: str, private: bool = True) -> str | None:
        if self.dry_run:
            return None
        if not self.token:
            raise RuntimeError("GITHUB_TOKEN is required to create repositories.")
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(
                "https://api.github.com/user/repos",
                headers=self.headers,
                json={"name": name, "private": private},
            )
            if response.status_code == 422:
                return None
            response.raise_for_status()
            data = response.json()
        return data.get("clone_url")

    async def ensure_repo(self, private: bool = True) -> str:
        if self.dry_run:
            return "dry-run"
        if not self.repo:
            raise RuntimeError("Repository is not configured.")
        if not self.token:
            raise RuntimeError("GITHUB_TOKEN is required to create repositories.")

        async with httpx.AsyncClient(timeout=60) as client:
            existing = await client.get(
                f"https://api.github.com/repos/{self.repo}",
                headers=self.headers,
            )
            if existing.status_code == 200:
                return "existing"
            if existing.status_code != 404:
                existing.raise_for_status()

            owner, name = self.repo.split("/", maxsplit=1)
            create_url = await self._repo_create_url(client, owner)
            created = await client.post(
                create_url,
                headers=self.headers,
                json={"name": name, "private": private},
            )
            if created.status_code == 422:
                return "existing"
            if created.status_code == 403:
                raise RuntimeError(
                    "GitHub denied repository creation. Create the repo manually or use a "
                    "GITHUB_TOKEN with permission to create repositories."
                )
            created.raise_for_status()
        return "created"

    def blocked_pr_state(
        self,
        branch: str,
        title: str,
        body: str,
        reason: str,
        commit_hash: str | None = None,
    ) -> PullRequestState:
        return PullRequestState(
            branch=branch,
            title=title,
            body=body,
            commit_hash=commit_hash,
            blocked_reason=reason,
        )

    async def merge_pr(self, pr: PullRequestState) -> PullRequestState:
        if self.dry_run:
            pr.merged = True
            return pr
        reason = self._merge_precondition_reason(pr)
        if reason is not None:
            pr.blocked_reason = pr.blocked_reason or reason
            return pr
        async with httpx.AsyncClient(timeout=60) as client:
            try:
                response = await client.put(
                    f"https://api.github.com/repos/{self.repo}/pulls/{pr.number}/merge",
                    headers=self.headers,
                    json={"merge_method": "merge"},
                )
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                pr.blocked_reason = _github_error(exc)
                return pr
            except httpx.HTTPError as exc:
                pr.blocked_reason = _github_network_error(exc)
                return pr
        pr.merged = True
        pr.remote_merge_succeeded = True
        return pr

    async def merge_pr_number(
        self,
        number: int,
        *,
        sha: str | None = None,
        commit_title: str | None = None,
    ) -> dict:
        if not self.repo:
            raise RuntimeError("Repository is not configured.")
        payload: dict[str, str] = {"merge_method": "merge"}
        if sha:
            payload["sha"] = sha
        if commit_title:
            payload["commit_title"] = commit_title
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.put(
                f"https://api.github.com/repos/{self.repo}/pulls/{number}/merge",
                headers=self.headers,
                json=payload,
            )
            response.raise_for_status()
        return response.json()

    def _merge_precondition_reason(self, pr: PullRequestState) -> str | None:
        if not self.repo:
            return "Repository is not configured."
        if not self.token:
            return "GITHUB_TOKEN is required to merge pull requests."
        if not pr.number:
            return "Pull request number is missing."
        return None

    async def _find_open_pr(self, client: httpx.AsyncClient, branch: str) -> dict | None:
        assert self.repo is not None
        owner = self.repo.split("/", maxsplit=1)[0]
        head = quote(f"{owner}:{branch}", safe="")
        response = await client.get(
            f"https://api.github.com/repos/{self.repo}/pulls?state=open&head={head}",
            headers=self.headers,
        )
        response.raise_for_status()
        pulls = response.json()
        return pulls[0] if pulls else None

    async def _repo_create_url(self, client: httpx.AsyncClient, owner: str) -> str:
        user = await client.get("https://api.github.com/user", headers=self.headers)
        user.raise_for_status()
        login = user.json().get("login", "")
        if login.lower() == owner.lower():
            return "https://api.github.com/user/repos"
        return f"https://api.github.com/orgs/{owner}/repos"


def _github_error(exc: httpx.HTTPStatusError) -> str:
    return f"GitHub API error {exc.response.status_code}: {exc.response.text[:1000]}"


def _github_network_error(exc: httpx.HTTPError) -> str:
    return f"GitHub network error: {exc}"


def _ref_from_payload(payload: dict) -> PullRequestRef:
    repo = payload["repo"]
    owner, name = repo["full_name"].split("/", maxsplit=1)
    return PullRequestRef(
        owner=owner,
        repo=name,
        ref=payload["ref"],
        sha=payload["sha"],
        clone_url=repo["clone_url"],
    )
