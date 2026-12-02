from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .config import (
    CORP_INTERNAL_TOKEN,
    DEV_FACTORY_DEFAULT_MODEL,
    SSE_POLL_INTERVAL_SEC,
)
from .db import (
    db_session,
    get_project,
    get_settings,
    get_ticket,
    get_ticket_runs,
    init_db,
    utc_now_iso,
)
from .github_client import GitHubAPIError, GitHubClient
from .sync import TERMINAL_TICKET_STATUSES, BackgroundPoller, sync_ticket_state

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("dev-factory.api")

poller = BackgroundPoller()


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    poller.start()
    try:
        yield
    finally:
        await poller.stop()


app = FastAPI(
    title="HomeLab Dev Factory API",
    version="1.0.0",
    lifespan=lifespan,
)


def require_corp_token(x_corp_token: str | None = Header(default=None, alias="X-Corp-Token")) -> None:
    if not CORP_INTERNAL_TOKEN:
        raise HTTPException(status_code=500, detail="CORP_INTERNAL_TOKEN not configured")
    if not x_corp_token or not secrets.compare_digest(x_corp_token.strip(), CORP_INTERNAL_TOKEN):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Corp-Token")


# ---------- Pydantic Schemas ----------


class ProjectCreate(BaseModel):
    slug: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    repo_full_name: str = Field(..., pattern=r"^[^/\s]+/[^/\s]+$")
    default_branch: str = "main"
    workflow_file: str = "ai-dev-worker.yml"
    default_model: str | None = None
    active: bool = True


class TicketCreate(BaseModel):
    project_slug: str
    title: str = Field(..., min_length=3, max_length=200)
    spec_md: str = Field(..., min_length=10)
    verify_scope: Literal["api", "web", "mobile", "all"] = "api"
    model: str | None = None
    max_retries: int = Field(default=3, ge=1, le=5)


class FeedbackRequest(BaseModel):
    feedback: str = Field(..., min_length=3, max_length=10000)


class KillSwitchRequest(BaseModel):
    enabled: bool | None = None


# ---------- Helpers ----------


def _format_issue_body(ticket: dict[str, Any], branch_name: str) -> str:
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


def _read_ram_stats() -> dict[str, Any]:
    stats: dict[str, Any] = {}
    # Container cgroup v2 or v1 memory usage
    for path in (
        Path("/sys/fs/cgroup/memory.current"),
        Path("/sys/fs/cgroup/memory/memory.usage_in_bytes"),
    ):
        if path.exists():
            try:
                val = int(path.read_text().strip())
                stats["container_memory_mib"] = round(val / (1024 * 1024), 2)
                break
            except Exception:
                pass

    # Host /proc/meminfo
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        try:
            info: dict[str, int] = {}
            for line in meminfo.read_text().splitlines():
                parts = line.split(":")
                if len(parts) == 2:
                    key = parts[0].strip()
                    val_kb = int(parts[1].strip().split()[0])
                    info[key] = val_kb
            total_kb = info.get("MemTotal", 0)
            avail_kb = info.get("MemAvailable", 0)
            if total_kb:
                used_kb = max(0, total_kb - avail_kb)
                stats["host_memory_total_mib"] = round(total_kb / 1024, 1)
                stats["host_memory_used_mib"] = round(used_kb / 1024, 1)
                stats["host_memory_available_mib"] = round(avail_kb / 1024, 1)
        except Exception:
            pass
    return stats


# ---------- Public Health Endpoint ----------


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "ok": True,
        "service": "dev-factory-api",
        "ledger": "dev_ledger.sqlite3",
    }


# ---------- Projects ----------


@app.get("/api/projects", dependencies=[Depends(require_corp_token)])
async def list_projects() -> dict[str, Any]:
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM projects ORDER BY id ASC").fetchall()
    return {"projects": [dict(r) for r in rows]}


@app.post("/api/projects", status_code=201, dependencies=[Depends(require_corp_token)])
async def create_project(payload: ProjectCreate) -> dict[str, Any]:
    now = utc_now_iso()
    with db_session() as conn:
        existing = get_project(conn, payload.slug)
        if existing:
            raise HTTPException(status_code=409, detail=f"Project '{payload.slug}' already exists")
        settings = get_settings(conn)
        model = (payload.default_model or settings["default_model"] or DEV_FACTORY_DEFAULT_MODEL).strip()
        conn.execute(
            """
            INSERT INTO projects (
                slug, repo_full_name, default_branch, workflow_file, default_model, active, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.slug,
                payload.repo_full_name,
                payload.default_branch,
                payload.workflow_file,
                model,
                1 if payload.active else 0,
                now,
            ),
        )
        project = get_project(conn, payload.slug)
    return {"project": project}


# ---------- Tickets ----------


@app.get("/api/tickets", dependencies=[Depends(require_corp_token)])
async def list_tickets(
    project_slug: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> dict[str, Any]:
    clauses: list[str] = []
    params: list[Any] = []
    if project_slug:
        clauses.append("project_slug = ?")
        params.append(project_slug)
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with db_session() as conn:
        rows = conn.execute(f"SELECT * FROM tickets {where} ORDER BY id DESC", params).fetchall()
    return {"tickets": [dict(r) for r in rows]}


@app.post("/api/tickets", status_code=201, dependencies=[Depends(require_corp_token)])
async def create_ticket(payload: TicketCreate) -> dict[str, Any]:
    now = utc_now_iso()
    with db_session() as conn:
        project = get_project(conn, payload.project_slug)
        if not project:
            raise HTTPException(status_code=404, detail=f"Project '{payload.project_slug}' not found")
        if not project["active"]:
            raise HTTPException(status_code=409, detail=f"Project '{payload.project_slug}' is inactive")
        model = (payload.model or project["default_model"] or DEV_FACTORY_DEFAULT_MODEL).strip()
        cur = conn.execute(
            """
            INSERT INTO tickets (
                project_slug, title, spec_md, verify_scope, model, status,
                attempts, max_retries, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'backlog', 0, ?, ?, ?)
            """,
            (
                payload.project_slug,
                payload.title.strip(),
                payload.spec_md.strip(),
                payload.verify_scope,
                model,
                payload.max_retries,
                now,
                now,
            ),
        )
        ticket = get_ticket(conn, cur.lastrowid)
    return {"ticket": ticket}


@app.get("/api/tickets/{ticket_id}", dependencies=[Depends(require_corp_token)])
async def read_ticket(ticket_id: int) -> dict[str, Any]:
    with db_session() as conn:
        ticket = get_ticket(conn, ticket_id)
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")
        runs = get_ticket_runs(conn, ticket_id)
    ticket["runs"] = runs
    return ticket


@app.post("/api/tickets/{ticket_id}/dispatch", dependencies=[Depends(require_corp_token)])
async def dispatch_ticket(ticket_id: int) -> dict[str, Any]:
    with db_session() as conn:
        settings = get_settings(conn)
        if settings["kill_switch"]:
            raise HTTPException(status_code=423, detail="Kill switch is active; dispatch blocked")
        ticket = get_ticket(conn, ticket_id)
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")
        if ticket["status"] in ("queued", "running"):
            raise HTTPException(status_code=409, detail=f"Ticket is already {ticket['status']}")
        if ticket["status"] == "merged":
            raise HTTPException(status_code=409, detail="Ticket is already merged")

        active_count = conn.execute(
            "SELECT COUNT(*) AS c FROM tickets WHERE status IN ('queued', 'running')"
        ).fetchone()["c"]
        if active_count >= settings["max_concurrent_runs"]:
            raise HTTPException(
                status_code=429,
                detail=f"Max concurrent runs reached ({active_count}/{settings['max_concurrent_runs']})",
            )

        project = get_project(conn, ticket["project_slug"])
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        prev_run_ids = {
            r["github_run_id"]
            for r in conn.execute("SELECT github_run_id FROM runs WHERE github_run_id IS NOT NULL").fetchall()
        }

    gh = GitHubClient()
    branch_name = f"agent/t-{ticket_id}"
    issue_title = f"[Agent T-#{ticket_id}] {ticket['title']}"
    issue_body = _format_issue_body(ticket, branch_name)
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
        raise HTTPException(status_code=502, detail=str(exc)) from exc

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
            (ticket_id, run_id, run_status, now, f"Dispatched implement mode on {branch_name}"),
        )
        updated = get_ticket(conn, ticket_id)
        runs = get_ticket_runs(conn, ticket_id)

    updated["runs"] = runs
    return updated


@app.post("/api/tickets/{ticket_id}/feedback", dependencies=[Depends(require_corp_token)])
async def send_feedback(ticket_id: int, payload: FeedbackRequest) -> dict[str, Any]:
    with db_session() as conn:
        settings = get_settings(conn)
        if settings["kill_switch"]:
            raise HTTPException(status_code=423, detail="Kill switch is active; feedback dispatch blocked")
        ticket = get_ticket(conn, ticket_id)
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")
        if ticket["status"] in ("queued", "running"):
            raise HTTPException(status_code=409, detail=f"Ticket is already {ticket['status']}")
        if ticket["status"] == "merged":
            raise HTTPException(status_code=409, detail="Ticket is already merged")

        active_count = conn.execute(
            "SELECT COUNT(*) AS c FROM tickets WHERE status IN ('queued', 'running')"
        ).fetchone()["c"]
        if active_count >= settings["max_concurrent_runs"]:
            raise HTTPException(
                status_code=429,
                detail=f"Max concurrent runs reached ({active_count}/{settings['max_concurrent_runs']})",
            )

        project = get_project(conn, ticket["project_slug"])
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        prev_run_ids = {
            r["github_run_id"]
            for r in conn.execute("SELECT github_run_id FROM runs WHERE github_run_id IS NOT NULL").fetchall()
        }

    gh = GitHubClient()
    branch_name = ticket.get("branch_name") or f"agent/t-{ticket_id}"
    issue_number = ticket.get("github_issue_number")
    pr_number = ticket.get("pr_number")
    comment_body = f"### Human Feedback (Attempt #{ticket['attempts'] + 1})\n\n{payload.feedback.strip()}"

    try:
        if not issue_number:
            issue = await gh.create_issue(
                project["repo_full_name"],
                f"[Agent T-#{ticket_id}] {ticket['title']}",
                _format_issue_body(ticket, branch_name),
            )
            issue_number = issue["number"]

        await gh.comment_issue(project["repo_full_name"], issue_number, comment_body)
        if pr_number and pr_number != issue_number:
            await gh.comment_issue(project["repo_full_name"], pr_number, comment_body)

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
                "mode": "feedback",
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
        raise HTTPException(status_code=502, detail=str(exc)) from exc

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
            (ticket_id, run_id, run_status, now, f"Dispatched feedback mode on {branch_name}"),
        )
        updated = get_ticket(conn, ticket_id)
        runs = get_ticket_runs(conn, ticket_id)

    updated["runs"] = runs
    return updated


@app.post("/api/tickets/{ticket_id}/merge", dependencies=[Depends(require_corp_token)])
async def merge_ticket(ticket_id: int) -> dict[str, Any]:
    with db_session() as conn:
        ticket = get_ticket(conn, ticket_id)
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")
        if not ticket.get("pr_number"):
            raise HTTPException(status_code=409, detail="Ticket has no open PR to merge")
        if ticket["status"] == "merged":
            raise HTTPException(status_code=409, detail="Ticket is already merged")
        project = get_project(conn, ticket["project_slug"])
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")

    gh = GitHubClient()
    branch_name = ticket.get("branch_name") or f"agent/t-{ticket_id}"
    try:
        merge_res = await gh.merge_pr_squash(
            project["repo_full_name"],
            ticket["pr_number"],
            commit_title=f"feat(t-{ticket_id}): {ticket['title']} (#{ticket['pr_number']})",
        )
        branch_deleted = await gh.delete_branch(project["repo_full_name"], branch_name)
    except GitHubAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    now = utc_now_iso()
    with db_session() as conn:
        conn.execute(
            "UPDATE tickets SET status = 'merged', updated_at = ? WHERE id = ?",
            (now, ticket_id),
        )
        updated = get_ticket(conn, ticket_id)

    return {
        "ticket": updated,
        "merge": merge_res,
        "branch_deleted": branch_deleted,
    }


@app.post("/api/tickets/{ticket_id}/cancel", dependencies=[Depends(require_corp_token)])
async def cancel_ticket(ticket_id: int) -> dict[str, Any]:
    with db_session() as conn:
        ticket = get_ticket(conn, ticket_id)
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")
        project = get_project(conn, ticket["project_slug"])
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")

    gh = GitHubClient()
    if ticket.get("github_run_id"):
        try:
            await gh.cancel_workflow_run(project["repo_full_name"], ticket["github_run_id"])
        except GitHubAPIError as exc:
            logger.warning("Cancel run %s returned error (continuing): %s", ticket["github_run_id"], exc)

    now = utc_now_iso()
    with db_session() as conn:
        conn.execute(
            "UPDATE tickets SET status = 'cancelled', last_error = 'Cancelled by operator', updated_at = ? WHERE id = ?",
            (now, ticket_id),
        )
        if ticket.get("github_run_id"):
            conn.execute(
                """
                UPDATE runs SET status = 'completed', conclusion = 'cancelled', finished_at = ?
                WHERE ticket_id = ? AND github_run_id = ?
                """,
                (now, ticket_id, ticket["github_run_id"]),
            )
        updated = get_ticket(conn, ticket_id)
    return {"ticket": updated}


# ---------- SSE Stream ----------


@app.get("/api/tickets/{ticket_id}/stream", dependencies=[Depends(require_corp_token)])
async def stream_ticket(ticket_id: int) -> StreamingResponse:
    with db_session() as conn:
        ticket = get_ticket(conn, ticket_id)
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")

    async def event_generator():
        gh = GitHubClient()
        last_steps_sig: str | None = None

        def fmt(event_name: str, data: dict[str, Any]) -> str:
            return f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

        while True:
            synced = await sync_ticket_state(ticket_id, gh=gh)
            if not synced:
                yield fmt("done", {"ticket_id": ticket_id, "status": "not_found"})
                return

            steps = synced.pop("_steps", [])
            run_status = synced.pop("_run_status", None)
            run_conclusion = synced.pop("_run_conclusion", None)

            snapshot_payload = {
                "ticket_id": synced["id"],
                "status": synced["status"],
                "github_run_id": synced.get("github_run_id"),
                "run_status": run_status,
                "run_conclusion": run_conclusion,
                "pr_number": synced.get("pr_number"),
                "pr_url": synced.get("pr_url"),
                "last_error": synced.get("last_error"),
                "updated_at": synced.get("updated_at"),
            }
            yield fmt("snapshot", snapshot_payload)

            steps_sig = json.dumps(steps, sort_keys=True)
            if steps and steps_sig != last_steps_sig:
                last_steps_sig = steps_sig
                yield fmt("step", {"ticket_id": ticket_id, "github_run_id": synced.get("github_run_id"), "steps": steps})

            status = synced["status"]
            if status == "pr_ready":
                yield fmt(
                    "pr_ready",
                    {
                        "ticket_id": ticket_id,
                        "pr_number": synced.get("pr_number"),
                        "pr_url": synced.get("pr_url"),
                        "branch_name": synced.get("branch_name"),
                    },
                )
                yield fmt("done", {"ticket_id": ticket_id, "status": status})
                return
            if status == "failed":
                yield fmt(
                    "failed",
                    {
                        "ticket_id": ticket_id,
                        "last_error": synced.get("last_error"),
                        "github_run_id": synced.get("github_run_id"),
                    },
                )
                yield fmt("done", {"ticket_id": ticket_id, "status": status})
                return
            if status in TERMINAL_TICKET_STATUSES:
                yield fmt("done", {"ticket_id": ticket_id, "status": status})
                return

            await asyncio.sleep(SSE_POLL_INTERVAL_SEC)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------- Stats & Kill Switch ----------


@app.get("/api/stats", dependencies=[Depends(require_corp_token)])
async def get_stats() -> dict[str, Any]:
    month_prefix = datetime.now(timezone.utc).strftime("%Y-%m")
    with db_session() as conn:
        settings = get_settings(conn)
        counts_rows = conn.execute(
            "SELECT status, COUNT(*) AS c FROM tickets GROUP BY status"
        ).fetchall()
        by_status = {r["status"]: r["c"] for r in counts_rows}
        active_runs = by_status.get("queued", 0) + by_status.get("running", 0)

        sec_row = conn.execute(
            """
            SELECT COALESCE(SUM(duration_sec), 0.0) AS total_sec
            FROM runs
            WHERE started_at LIKE ?
            """,
            (f"{month_prefix}%",),
        ).fetchone()
        local_minutes = round((sec_row["total_sec"] or 0.0) / 60.0, 2)

        first_project = conn.execute("SELECT repo_full_name FROM projects ORDER BY id ASC LIMIT 1").fetchone()
        owner = first_project["repo_full_name"].split("/", 1)[0] if first_project else None

    billing_source = "local_runs_fallback"
    minutes_used = local_minutes
    included_minutes = settings["monthly_minutes_budget"]

    if owner:
        gh = GitHubClient()
        billing = await gh.get_actions_billing(owner)
        if billing and "total_minutes_used" in billing:
            minutes_used = billing["total_minutes_used"]
            included_minutes = billing.get("included_minutes", included_minutes)
            billing_source = "github_billing_api"

    return {
        "month": month_prefix,
        "actions_minutes": {
            "used": minutes_used,
            "budget": settings["monthly_minutes_budget"],
            "included_minutes": included_minutes,
            "source": billing_source,
        },
        "tickets_by_status": by_status,
        "active_runs": active_runs,
        "settings": settings,
        "ram": _read_ram_stats(),
        "poller_leader": poller.is_leader,
        "worker_pid": os.getpid(),
    }


@app.post("/api/kill-switch", dependencies=[Depends(require_corp_token)])
async def toggle_kill_switch(payload: KillSwitchRequest | None = None) -> dict[str, Any]:
    with db_session() as conn:
        settings = get_settings(conn)
        if payload is not None and payload.enabled is not None:
            new_val = 1 if payload.enabled else 0
        else:
            new_val = 0 if settings["kill_switch"] else 1
        conn.execute("UPDATE factory_settings SET kill_switch = ? WHERE id = 1", (new_val,))
        updated = get_settings(conn)
    return {"kill_switch": bool(updated["kill_switch"]), "settings": updated}
