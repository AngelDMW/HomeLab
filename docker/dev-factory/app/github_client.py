from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

import httpx

from .config import GITHUB_TOKEN

GITHUB_API_BASE = "https://api.github.com"


class GitHubAPIError(RuntimeError):
    def __init__(self, status_code: int, message: str):
        super().__init__(f"GitHub API error ({status_code}): {message}")
        self.status_code = status_code
        self.message = message


class GitHubClient:
    def __init__(self, token: str | None = None):
        self.token = (token or GITHUB_TOKEN).strip()

    def _headers(self) -> dict[str, str]:
        if not self.token:
            raise GitHubAPIError(500, "GITHUB_TOKEN is not configured")
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "HomeLab-Dev-Factory/1.0",
        }

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        ok_statuses: tuple[int, ...] = (200, 201, 202, 204),
    ) -> Any:
        url = f"{GITHUB_API_BASE}{path}"
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.request(
                method,
                url,
                headers=self._headers(),
                params=params,
                json=json_body,
            )
        if resp.status_code not in ok_statuses:
            try:
                detail = resp.json().get("message", resp.text[:300])
            except Exception:
                detail = resp.text[:300]
            raise GitHubAPIError(resp.status_code, detail)
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    async def create_issue(self, repo_full_name: str, title: str, body: str) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/repos/{repo_full_name}/issues",
            json_body={"title": title, "body": body},
        )

    async def update_issue(self, repo_full_name: str, issue_number: int, title: str, body: str) -> dict[str, Any]:
        return await self._request(
            "PATCH",
            f"/repos/{repo_full_name}/issues/{issue_number}",
            json_body={"title": title, "body": body},
        )

    async def comment_issue(self, repo_full_name: str, issue_number: int, body: str) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/repos/{repo_full_name}/issues/{issue_number}/comments",
            json_body={"body": body},
        )

    async def dispatch_workflow(
        self,
        repo_full_name: str,
        workflow_file: str,
        ref: str,
        inputs: dict[str, str],
    ) -> None:
        await self._request(
            "POST",
            f"/repos/{repo_full_name}/actions/workflows/{workflow_file}/dispatches",
            json_body={"ref": ref, "inputs": inputs},
            ok_statuses=(204,),
        )

    async def find_dispatched_run(
        self,
        repo_full_name: str,
        workflow_file: str,
        branch_name: str,
        dispatched_after: datetime,
        exclude_run_ids: set[int] | None = None,
        retries: int = 6,
        delay_sec: float = 2.0,
    ) -> dict[str, Any] | None:
        excluded = exclude_run_ids or set()
        for _ in range(retries):
            await asyncio.sleep(delay_sec)
            # First try querying runs filtered by branch_name (in case ref == branch_name)
            candidates: list[dict[str, Any]] = []
            try:
                data_branch = await self._request(
                    "GET",
                    f"/repos/{repo_full_name}/actions/runs",
                    params={"event": "workflow_dispatch", "branch": branch_name, "per_page": 5},
                )
                candidates.extend(data_branch.get("workflow_runs", []))
            except GitHubAPIError:
                pass

            # Also query by workflow_file (since workflow_dispatch ref is usually default_branch 'main')
            try:
                data_wf = await self._request(
                    "GET",
                    f"/repos/{repo_full_name}/actions/workflows/{workflow_file}/runs",
                    params={"event": "workflow_dispatch", "per_page": 10},
                )
                candidates.extend(data_wf.get("workflow_runs", []))
            except GitHubAPIError:
                pass

            # Deduplicate and sort newest first
            seen: dict[int, dict[str, Any]] = {}
            for run in candidates:
                rid = run.get("id")
                if rid and rid not in excluded:
                    seen[rid] = run

            for run in sorted(seen.values(), key=lambda r: r.get("created_at", ""), reverse=True):
                created_str = run.get("created_at")
                if not created_str:
                    continue
                created_dt = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
                # Allow 15s clock skew
                if (created_dt - dispatched_after).total_seconds() >= -15:
                    return run
        return None

    async def get_workflow_run(self, repo_full_name: str, run_id: int) -> dict[str, Any]:
        return await self._request("GET", f"/repos/{repo_full_name}/actions/runs/{run_id}")

    async def get_run_jobs(self, repo_full_name: str, run_id: int) -> list[dict[str, Any]]:
        data = await self._request("GET", f"/repos/{repo_full_name}/actions/runs/{run_id}/jobs")
        return data.get("jobs", [])

    async def cancel_workflow_run(self, repo_full_name: str, run_id: int) -> None:
        await self._request(
            "POST",
            f"/repos/{repo_full_name}/actions/runs/{run_id}/cancel",
            ok_statuses=(202, 409),
        )

    async def list_open_prs_for_branch(self, repo_full_name: str, branch_name: str) -> list[dict[str, Any]]:
        owner = repo_full_name.split("/", 1)[0]
        return await self._request(
            "GET",
            f"/repos/{repo_full_name}/pulls",
            params={"head": f"{owner}:{branch_name}", "state": "open", "per_page": 5},
        )

    async def merge_pr_squash(self, repo_full_name: str, pr_number: int, commit_title: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"merge_method": "squash"}
        if commit_title:
            payload["commit_title"] = commit_title
        return await self._request(
            "PUT",
            f"/repos/{repo_full_name}/pulls/{pr_number}/merge",
            json_body=payload,
        )

    async def delete_branch(self, repo_full_name: str, branch_name: str) -> bool:
        try:
            await self._request(
                "DELETE",
                f"/repos/{repo_full_name}/git/refs/heads/{branch_name}",
                ok_statuses=(204, 404, 422),
            )
            return True
        except GitHubAPIError:
            return False

    async def get_actions_billing(self, username: str) -> dict[str, Any] | None:
        try:
            return await self._request("GET", f"/users/{username}/settings/billing/actions")
        except GitHubAPIError:
            return None
