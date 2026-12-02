from __future__ import annotations

import asyncio
import fcntl
import json
import logging
from datetime import datetime, timezone
from typing import Any

from .config import (
    AUTOPILOT_INTERVAL_SEC,
    POLLER_INTERVAL_SEC,
    POLLER_LOCK_PATH,
    ROADMAP_SYNC_INTERVAL_SEC,
)
from .db import (
    db_session,
    get_local_month_minutes,
    get_project,
    get_settings,
    get_ticket,
    get_ticket_runs,
    utc_now_iso,
)
from .github_client import GitHubAPIError, GitHubClient
from .notifier import notify_pr_ready, notify_ticket_failed
from .roadmap import sync_project_roadmap

logger = logging.getLogger("dev-factory.sync")

TERMINAL_TICKET_STATUSES = {"pr_ready", "merged", "failed", "cancelled", "review"}


class DispatchError(RuntimeError):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def format_issue_body(ticket: dict[str, Any], branch_name: str) -> str:
    return (
        f"## HomeLab Dev Factory Ticket `T-#{ticket['id']}`\n\n"
        f"- **Project:** `{ticket['project_slug']}`\n"
        f"- **Branch:** `{branch_name}`\n"
        f"- **Verify Scope:** `{ticket['verify_scope']}`\n"
        f"- **Model:** `{ticket['model']}`\n\n"
        f"---\n\n"
        f"### Specification\n\n"
        f"{ticket['spec_md']}\n"
    )


async def dispatch_ticket_internal(
    ticket_id: int,
    gh: GitHubClient | None = None,
    *,
    reason: str = "manual",
) -> dict[str, Any]:
    with db_session() as conn:
        settings = get_settings(conn)
        if settings["kill_switch"]:
            raise DispatchError(423, "Kill switch is active; dispatch blocked")
        ticket = get_ticket(conn, ticket_id)
        if not ticket:
            raise DispatchError(404, "Ticket not found")
        if ticket["status"] in ("queued", "running"):
            raise DispatchError(409, f"Ticket is already {ticket['status']}")
        if ticket["status"] == "merged":
            raise DispatchError(409, "Ticket is already merged")

        active_count = conn.execute(
            "SELECT COUNT(*) AS c FROM tickets WHERE status IN ('queued', 'running')"
        ).fetchone()["c"]
        if active_count >= settings["max_concurrent_runs"]:
            raise DispatchError(
                429,
                f"Max concurrent runs reached ({active_count}/{settings['max_concurrent_runs']})",
            )

        project = get_project(conn, ticket["project_slug"])
        if not project:
            raise DispatchError(404, "Project not found")
        prev_run_ids = {
            r["github_run_id"]
            for r in conn.execute("SELECT github_run_id FROM runs WHERE github_run_id IS NOT NULL").fetchall()
        }

    gh = gh or GitHubClient()
    branch_name = f"agent/t-{ticket_id}"
    issue_title = f"[Agent T-#{ticket_id}] {ticket['title']}"
    issue_body = format_issue_body(ticket, branch_name)
    issue_number = ticket.get("github_issue_number")

    try:
        if issue_number:
            await gh.update_issue(project["repo_full_name"], issue_number, issue_title, issue_body)
        else:
            issue = await gh.create_issue(project["repo_full_name"], issue_title, issue_body)
            issue_number = issue["number"]

        dispatch_ts = datetime.now(timezone.utc)
        await gh.dispatch_workflow(
            repo_full_name=project["repo_full_name"],
            workflow_file=project["workflow_file"],
            ref=project["default_branch"],
            inputs={
                "ticket_id": str(ticket_id),
                "issue_number": str(issue_number),
                "branch_name": branch_name,
                "verify_scope": ticket["verify_scope"],
                "model": ticket["model"],
                "mode": "implement",
            },
        )
        run = await gh.find_dispatched_run(
            repo_full_name=project["repo_full_name"],
            workflow_file=project["workflow_file"],
            branch_name=branch_name,
            dispatched_after=dispatch_ts,
            exclude_run_ids=prev_run_ids,
        )
    except GitHubAPIError as exc:
        raise DispatchError(502, str(exc)) from exc

    run_id = run["id"] if run else None
    run_status = (run.get("status") if run else "queued") or "queued"
    now = utc_now_iso()

    with db_session() as conn:
        conn.execute(
            """
            UPDATE tickets
            SET status = 'queued',
                branch_name = ?,
                github_issue_number = ?,
                github_run_id = ?,
                attempts = attempts + 1,
                last_error = NULL,
                updated_at = ?
            WHERE id = ?
            """,
            (branch_name, issue_number, run_id, now, ticket_id),
        )
        conn.execute(
            """
            INSERT INTO runs (ticket_id, github_run_id, status, started_at, summary)
            VALUES (?, ?, ?, ?, ?)
            """,
            (ticket_id, run_id, run_status, now, f"Dispatched ({reason}) implement mode on {branch_name}"),
        )
        updated = get_ticket(conn, ticket_id)
        runs = get_ticket_runs(conn, ticket_id)

    updated["runs"] = runs
    return updated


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


def _find_failed_step_name(steps: list[dict[str, Any]]) -> str | None:
    for st in steps:
        if st.get("conclusion") in ("failure", "timed_out"):
            num = st.get("number")
            name = st.get("name") or "Paso fallido"
            return f"{num}. {name}" if num else name
    return None


async def sync_ticket_state(ticket_id: int, gh: GitHubClient | None = None) -> dict[str, Any] | None:
    gh = gh or GitHubClient()

    with db_session() as conn:
        ticket = get_ticket(conn, ticket_id)
        if not ticket:
            return None
        project = get_project(conn, ticket["project_slug"])
        if not project:
            return ticket

    prev_status = ticket["status"]
    if prev_status not in ("queued", "running"):
        return ticket

    repo_full_name = project["repo_full_name"]
    run_id = ticket.get("github_run_id")
    branch_name = ticket.get("branch_name") or f"agent/t-{ticket_id}"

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

    new_ticket_status = prev_status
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
            failed_step = _find_failed_step_name(steps)
            if failed_step:
                last_error = f"Paso fallido: {failed_step} (run {run_id}, {run_conclusion})"
            else:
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

    # Fire lightweight Telegram alerts strictly on state transitions
    if prev_status != new_ticket_status:
        if new_ticket_status == "pr_ready":
            await notify_pr_ready(
                project_slug=ticket["project_slug"],
                ticket_id=ticket_id,
                title=ticket["title"],
                duration_sec=duration_sec,
                pr_url=pr_url,
                pr_number=pr_number,
            )
        elif new_ticket_status == "failed":
            failed_step = _find_failed_step_name(steps)
            run_url = f"https://github.com/{repo_full_name}/actions/runs/{run_id}" if run_id else None
            await notify_ticket_failed(
                project_slug=ticket["project_slug"],
                ticket_id=ticket_id,
                title=ticket["title"],
                failed_step=failed_step,
                run_url=run_url,
                last_error=last_error,
            )

    if updated is not None:
        updated["_steps"] = steps
        updated["_run_status"] = run_status
        updated["_run_conclusion"] = run_conclusion
    return updated


class BackgroundPoller:
    """Single-leader background orchestrator across uvicorn workers using fcntl.flock.

    Runs three lightweight loops when elected leader:
      1. Active runs poller (every POLLER_INTERVAL_SEC, default 10s)
      2. Autonomous queue dispatcher (every AUTOPILOT_INTERVAL_SEC, default 60s)
      3. ROADMAP.md auto-sync (every ROADMAP_SYNC_INTERVAL_SEC, default 900s / 15m)
    """

    def __init__(self) -> None:
        self._lock_file = None
        self._tasks: list[asyncio.Task[None]] = []
        self._stop_event = asyncio.Event()
        self.is_leader = False

    def start(self) -> None:
        try:
            f = open(POLLER_LOCK_PATH, "w")
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._lock_file = f
            self.is_leader = True
            self._stop_event.clear()
            self._tasks = [
                asyncio.create_task(self._loop(), name="dev-factory-run-poller"),
                asyncio.create_task(self._autopilot_loop(), name="dev-factory-autopilot"),
                asyncio.create_task(self._roadmap_loop(), name="dev-factory-roadmap"),
            ]
            logger.info("Background poller leader lock acquired (%s); 3 loops started", POLLER_LOCK_PATH)
        except BlockingIOError:
            self.is_leader = False
            logger.info("Background poller already owned by sibling worker; skipping.")
        except Exception as exc:
            self.is_leader = False
            logger.error("Could not acquire poller lock: %s", exc)

    async def stop(self) -> None:
        self._stop_event.set()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._tasks = []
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

    async def _autopilot_loop(self) -> None:
        gh = GitHubClient()
        # Small startup delay to avoid contending with initial healthcheck
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=15)
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            try:
                candidate_id: int | None = None
                with db_session() as conn:
                    settings = get_settings(conn)
                    if not settings["kill_switch"]:
                        active_runs = conn.execute(
                            "SELECT COUNT(*) AS c FROM tickets WHERE status IN ('queued', 'running')"
                        ).fetchone()["c"]
                        used_minutes = get_local_month_minutes(conn)
                        budget = settings["monthly_minutes_budget"]
                        if active_runs < settings["max_concurrent_runs"] and used_minutes < budget:
                            row = conn.execute(
                                """
                                SELECT t.id
                                FROM tickets t
                                JOIN projects p ON p.slug = t.project_slug
                                WHERE t.status = 'backlog'
                                  AND p.active = 1
                                  AND p.autopilot_mode = 'autonomous'
                                ORDER BY t.id ASC
                                LIMIT 1
                                """
                            ).fetchone()
                            if row:
                                candidate_id = row["id"]

                if candidate_id is not None:
                    logger.info("Autopilot dispatching backlog ticket T-#%s", candidate_id)
                    try:
                        await dispatch_ticket_internal(candidate_id, gh=gh, reason="autopilot")
                    except DispatchError as exc:
                        logger.warning("Autopilot dispatch skipped for T-#%s (%s): %s", candidate_id, exc.status_code, exc.detail)
                    except Exception as exc:
                        logger.warning("Autopilot dispatch error for T-#%s: %s", candidate_id, exc)
            except Exception as exc:
                logger.error("Autopilot cycle error: %s", exc)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=AUTOPILOT_INTERVAL_SEC)
            except asyncio.TimeoutError:
                pass

    async def _roadmap_loop(self) -> None:
        gh = GitHubClient()
        # Delay initial automatic roadmap sync by 60s after boot
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=60)
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            try:
                with db_session() as conn:
                    rows = conn.execute(
                        """
                        SELECT slug FROM projects
                        WHERE active = 1 AND autopilot_mode IN ('supervised', 'autonomous')
                        ORDER BY id ASC
                        """
                    ).fetchall()
                for row in rows:
                    if self._stop_event.is_set():
                        break
                    try:
                        res = await sync_project_roadmap(row["slug"], gh=gh)
                        if res.get("imported", 0) > 0:
                            logger.info(
                                "Roadmap auto-sync imported %s tasks for %s",
                                res["imported"],
                                row["slug"],
                            )
                    except Exception as exc:
                        logger.warning("Roadmap auto-sync error for %s: %s", row["slug"], exc)
            except Exception as exc:
                logger.error("Roadmap loop error: %s", exc)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=ROADMAP_SYNC_INTERVAL_SEC)
            except asyncio.TimeoutError:
                pass
