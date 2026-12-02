from __future__ import annotations

import asyncio
import fcntl
import json
import logging
from datetime import datetime
from typing import Any

from .config import POLLER_INTERVAL_SEC, POLLER_LOCK_PATH
from .db import db_session, get_project, get_ticket, utc_now_iso
from .github_client import GitHubAPIError, GitHubClient

logger = logging.getLogger("dev-factory.sync")

TERMINAL_TICKET_STATUSES = {"pr_ready", "merged", "failed", "cancelled", "review"}


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


def _extract_steps(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    steps_out: list[dict[str, Any]] = []
    for job in jobs:
        job_name = job.get("name", "job")
        for st in job.get("steps", []):
            steps_out.append(
                {
                    "job": job_name,
                    "number": st.get("number"),
                    "name": st.get("name"),
                    "status": st.get("status"),
                    "conclusion": st.get("conclusion"),
                    "started_at": st.get("started_at"),
                    "completed_at": st.get("completed_at"),
                }
            )
    return steps_out


async def sync_ticket_state(ticket_id: int, gh: GitHubClient | None = None) -> dict[str, Any] | None:
    gh = gh or GitHubClient()

    with db_session() as conn:
        ticket = get_ticket(conn, ticket_id)
        if not ticket:
            return None
        project = get_project(conn, ticket["project_slug"])
        if not project:
            return ticket

    if ticket["status"] not in ("queued", "running"):
        return ticket

    repo_full_name = project["repo_full_name"]
    run_id = ticket.get("github_run_id")
    branch_name = ticket.get("branch_name") or f"agent/t-{ticket_id}"

    # If github_run_id wasn't captured at dispatch time, try to locate it now
    if not run_id:
        created_dt = _parse_iso(ticket.get("updated_at") or ticket.get("created_at"))
        if created_dt:
            found = await gh.find_dispatched_run(
                repo_full_name,
                project["workflow_file"],
                branch_name,
                created_dt,
                retries=1,
                delay_sec=0.1,
            )
            if found:
                run_id = found["id"]
                with db_session() as conn:
                    conn.execute(
                        "UPDATE tickets SET github_run_id = ?, updated_at = ? WHERE id = ?",
                        (run_id, utc_now_iso(), ticket_id),
                    )
                    conn.execute(
                        """
                        UPDATE runs SET github_run_id = ?
                        WHERE id = (SELECT id FROM runs WHERE ticket_id = ? ORDER BY id DESC LIMIT 1)
                          AND github_run_id IS NULL
                        """,
                        (run_id, ticket_id),
                    )

    steps: list[dict[str, Any]] = []
    run_status = "queued"
    run_conclusion: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    duration_sec: float | None = None
    summary: str | None = None

    if run_id:
        try:
            run_data = await gh.get_workflow_run(repo_full_name, run_id)
            run_status = run_data.get("status") or "queued"
            run_conclusion = run_data.get("conclusion")
            started_at = run_data.get("run_started_at") or run_data.get("created_at")
            if run_status == "completed":
                finished_at = run_data.get("updated_at") or utc_now_iso()
                dt_start = _parse_iso(started_at)
                dt_end = _parse_iso(finished_at)
                if dt_start and dt_end:
                    duration_sec = max(0.0, round((dt_end - dt_start).total_seconds(), 2))
            jobs = await gh.get_run_jobs(repo_full_name, run_id)
            steps = _extract_steps(jobs)
            summary = f"Run #{run_id}: {run_status}" + (f" ({run_conclusion})" if run_conclusion else "")
        except GitHubAPIError as exc:
            logger.warning("Failed to fetch GitHub run %s for ticket %s: %s", run_id, ticket_id, exc)
            return ticket

    new_ticket_status = ticket["status"]
    pr_number = ticket.get("pr_number")
    pr_url = ticket.get("pr_url")
    last_error = ticket.get("last_error")

    if run_status in ("in_progress", "waiting", "requested", "pending"):
        new_ticket_status = "running"
    elif run_status == "queued":
        new_ticket_status = "queued"
    elif run_status == "completed":
        if run_conclusion == "success":
            try:
                prs = await gh.list_open_prs_for_branch(repo_full_name, branch_name)
                if prs:
                    pr_number = prs[0].get("number")
                    pr_url = prs[0].get("html_url")
                    new_ticket_status = "pr_ready"
                    last_error = None
                else:
                    new_ticket_status = "review"
                    summary = f"Run #{run_id} succeeded without an open PR on {branch_name}"
            except GitHubAPIError as exc:
                logger.warning("Failed to list PRs for %s:%s: %s", repo_full_name, branch_name, exc)
                new_ticket_status = "review"
        elif run_conclusion == "cancelled":
            new_ticket_status = "cancelled"
            last_error = "GitHub Actions run was cancelled"
        else:
            new_ticket_status = "failed"
            last_error = f"GitHub Actions run {run_id} ended with conclusion={run_conclusion}"

    now = utc_now_iso()
    steps_json = json.dumps(steps)

    with db_session() as conn:
        conn.execute(
            """
            UPDATE tickets
            SET status = ?,
                github_run_id = COALESCE(?, github_run_id),
                pr_number = COALESCE(?, pr_number),
                pr_url = COALESCE(?, pr_url),
                last_error = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (new_ticket_status, run_id, pr_number, pr_url, last_error, now, ticket_id),
        )
        if run_id:
            existing_run = conn.execute(
                "SELECT id FROM runs WHERE ticket_id = ? AND github_run_id = ? ORDER BY id DESC LIMIT 1",
                (ticket_id, run_id),
            ).fetchone()
            if existing_run:
                conn.execute(
                    """
                    UPDATE runs
                    SET status = ?,
                        conclusion = ?,
                        duration_sec = COALESCE(?, duration_sec),
                        steps_json = ?,
                        summary = COALESCE(?, summary),
                        started_at = COALESCE(?, started_at),
                        finished_at = COALESCE(?, finished_at)
                    WHERE id = ?
                    """,
                    (
                        run_status,
                        run_conclusion,
                        duration_sec,
                        steps_json,
                        summary,
                        started_at,
                        finished_at,
                        existing_run["id"],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO runs (
                        ticket_id, github_run_id, status, conclusion, duration_sec,
                        steps_json, summary, started_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ticket_id,
                        run_id,
                        run_status,
                        run_conclusion,
                        duration_sec,
                        steps_json,
                        summary,
                        started_at or now,
                        finished_at,
                    ),
                )

        updated = get_ticket(conn, ticket_id)
        if updated is not None:
            updated["_steps"] = steps
            updated["_run_status"] = run_status
            updated["_run_conclusion"] = run_conclusion
        return updated


class BackgroundPoller:
    """Single-leader background poller across uvicorn workers using fcntl.flock."""

    def __init__(self) -> None:
        self._lock_file = None
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self.is_leader = False

    def start(self) -> None:
        try:
            f = open(POLLER_LOCK_PATH, "w")
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._lock_file = f
            self.is_leader = True
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop())
            logger.info("Background poller leader lock acquired (%s)", POLLER_LOCK_PATH)
        except BlockingIOError:
            self.is_leader = False
            logger.info("Background poller already owned by sibling worker; skipping.")
        except Exception as exc:
            self.is_leader = False
            logger.error("Could not acquire poller lock: %s", exc)

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._lock_file:
            try:
                fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
                self._lock_file.close()
            except Exception:
                pass
            self._lock_file = None

    async def _loop(self) -> None:
        gh = GitHubClient()
        while not self._stop_event.is_set():
            try:
                with db_session() as conn:
                    rows = conn.execute(
                        "SELECT id FROM tickets WHERE status IN ('queued', 'running') ORDER BY id ASC"
                    ).fetchall()
                for row in rows:
                    if self._stop_event.is_set():
                        break
                    try:
                        await sync_ticket_state(row["id"], gh=gh)
                    except Exception as exc:
                        logger.warning("Error syncing ticket %s: %s", row["id"], exc)
            except Exception as exc:
                logger.error("Poller cycle error: %s", exc)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=POLLER_INTERVAL_SEC)
            except asyncio.TimeoutError:
                pass
