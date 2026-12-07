from __future__ import annotations

import asyncio
import json
import re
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

from .notifier import (
    notify_ticket_merged,
    notify_sentinel,
    send_telegram_message,
)
from .config import (
    CORP_INTERNAL_TOKEN,
    DEV_FACTORY_DEFAULT_MODEL,
    DEV_FACTORY_WEBHOOK_SECRET,
    SSE_POLL_INTERVAL_SEC,
)
from .db import (
    db_session,
    get_local_month_minutes,
    get_project,
    get_settings,
    get_ticket,
    get_ticket_runs,
    init_db,
    utc_now_iso,
)
from .github_client import GitHubAPIError, GitHubClient
from .roadmap import sync_project_roadmap
from .sync import (
    TERMINAL_TICKET_STATUSES,
    BackgroundPoller,
    DispatchError,
    dispatch_ticket_internal,
    format_issue_body,
    sync_ticket_state,
)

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
    version="1.1.0",
    lifespan=lifespan,
)


def require_corp_token(x_corp_token: str | None = Header(default=None, alias="X-Corp-Token")) -> None:
    if not CORP_INTERNAL_TOKEN:
        raise HTTPException(status_code=500, detail="CORP_INTERNAL_TOKEN not configured")
    if not x_corp_token or not secrets.compare_digest(x_corp_token.strip(), CORP_INTERNAL_TOKEN):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Corp-Token")


def require_webhook_secret(x_dev_factory_secret: str | None = Header(default=None, alias="X-DevFactory-Secret")) -> None:
    expected = DEV_FACTORY_WEBHOOK_SECRET.strip()
    if not expected:
        raise HTTPException(status_code=500, detail="DEV_FACTORY_WEBHOOK_SECRET not configured")
    if not x_dev_factory_secret or not secrets.compare_digest(x_dev_factory_secret.strip(), expected):
        raise HTTPException(status_code=401, detail="Invalid or missing X-DevFactory-Secret")


# ---------- Pydantic Schemas ----------


class ProjectCreate(BaseModel):
    slug: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    repo_full_name: str = Field(..., pattern=r"^[^/\s]+/[^/\s]+$")
    default_branch: str = "main"
    workflow_file: str = "ai-dev-worker.yml"
    default_model: str | None = None
    active: bool = True
    autopilot_mode: Literal["manual", "supervised", "autonomous"] = "supervised"
    roadmap_path: str = Field(default="ROADMAP.md", min_length=1, max_length=255)


class ProjectUpdate(BaseModel):
    enabled: bool | None = None
    active: bool | None = None
    autopilot_mode: Literal["manual", "supervised", "autonomous"] | None = None
    roadmap_path: str | None = Field(default=None, min_length=1, max_length=255)


PROJECT_VERIFY_SCOPES: dict[str, tuple[str, ...]] = {
    "el-patio": ("api", "web", "mobile", "all"),
    "dressme": ("api", "mobile", "all"),
    "homelab": ("nexus", "dev-factory", "sentinel", "compose", "all"),
    "axiom": ("api", "web", "all"),
}

PROJECT_DEFAULT_VERIFY_SCOPE: dict[str, str] = {
    "el-patio": "api",
    "dressme": "api",
    "homelab": "nexus",
    "axiom": "all",
}


def normalize_project_verify_scope(project_slug: str, verify_scope: str) -> str:
    slug = (project_slug or "").strip().lower()
    scope = (verify_scope or "").strip().lower()
    allowed = PROJECT_VERIFY_SCOPES.get(slug)
    if not allowed:
        return scope or "all"
    if scope in allowed:
        return scope
    return PROJECT_DEFAULT_VERIFY_SCOPE.get(slug, allowed[0])


class TicketCreate(BaseModel):
    project_slug: str
    title: str = Field(..., min_length=3, max_length=200)
    spec_md: str = Field(..., min_length=10)
    verify_scope: Literal["api", "web", "mobile", "nexus", "dev-factory", "sentinel", "compose", "all"] = "api"
    model: str | None = None
    max_retries: int = Field(default=3, ge=1, le=5)


class TicketUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=3, max_length=200)
    spec_md: str | None = Field(default=None, min_length=10)
    verify_scope: Literal["api", "web", "mobile", "nexus", "dev-factory", "sentinel", "compose", "all"] | None = None
    status: Literal["cancelled"] | None = None


class FeedbackRequest(BaseModel):
    feedback: str = Field(..., min_length=3, max_length=10000)


class KillSwitchRequest(BaseModel):
    enabled: bool | None = None


RUN_STAGES = ("cloning", "planning", "coding", "testing", "pr_opened", "failed")


class StageReport(BaseModel):
    stage: Literal["cloning", "planning", "coding", "testing", "pr_opened", "failed"]
    message: str | None = Field(default=None, max_length=2000)
    pr_url: str | None = Field(default=None, max_length=500)
    commit_sha: str | None = Field(default=None, max_length=64)
    ts: str | None = Field(default=None, max_length=64)


# ---------- Helpers ----------


def _read_ram_stats() -> dict[str, Any]:
    stats: dict[str, Any] = {}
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
        "version": "1.1.0",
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
                slug, repo_full_name, default_branch, workflow_file, default_model,
                active, autopilot_mode, roadmap_path, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.slug,
                payload.repo_full_name,
                payload.default_branch,
                payload.workflow_file,
                model,
                1 if payload.active else 0,
                payload.autopilot_mode,
                payload.roadmap_path.strip(),
                now,
            ),
        )
        project = get_project(conn, payload.slug)
    return {"project": project}


@app.patch("/api/projects/{slug}", dependencies=[Depends(require_corp_token)])
async def update_project(slug: str, payload: ProjectUpdate) -> dict[str, Any]:
    with db_session() as conn:
        project = get_project(conn, slug)
        if not project:
            raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")

        updates: list[str] = []
        params: list[Any] = []

        active_flag = payload.enabled if payload.enabled is not None else payload.active
        if active_flag is not None:
            updates.append("active = ?")
            params.append(1 if active_flag else 0)

        if payload.autopilot_mode is not None:
            updates.append("autopilot_mode = ?")
            params.append(payload.autopilot_mode)

        if payload.roadmap_path is not None:
            clean_path = payload.roadmap_path.strip()
            if not clean_path:
                raise HTTPException(status_code=422, detail="roadmap_path cannot be empty")
            updates.append("roadmap_path = ?")
            params.append(clean_path)

        if updates:
            params.append(slug)
            conn.execute(f"UPDATE projects SET {', '.join(updates)} WHERE slug = ?", params)

        updated = get_project(conn, slug)
    return {"project": updated}


@app.post("/api/projects/{slug}/sync-roadmap", dependencies=[Depends(require_corp_token)])
async def trigger_sync_roadmap(slug: str) -> dict[str, Any]:
    try:
        return await sync_project_roadmap(slug)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except GitHubAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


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
                source, attempts, max_retries, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'backlog', 'manual', 0, ?, ?, ?)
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


@app.patch("/api/tickets/{ticket_id}", dependencies=[Depends(require_corp_token)])
async def update_ticket(ticket_id: int, payload: TicketUpdate) -> dict[str, Any]:
    now = utc_now_iso()
    with db_session() as conn:
        ticket = get_ticket(conn, ticket_id)
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")

        current_status = str(ticket.get("status") or "").strip().lower()
        if current_status not in ("backlog", "failed"):
            raise HTTPException(
                status_code=409,
                detail=f"Ticket #{ticket_id} cannot be modified in status '{current_status}' (only backlog or failed)",
            )

        updates: list[str] = []
        params: list[Any] = []

        if payload.title is not None:
            clean_title = payload.title.strip()
            if len(clean_title) < 3:
                raise HTTPException(status_code=422, detail="title must be at least 3 characters")
            updates.append("title = ?")
            params.append(clean_title)

        if payload.spec_md is not None:
            clean_spec = payload.spec_md.strip()
            if len(clean_spec) < 10:
                raise HTTPException(status_code=422, detail="spec_md must be at least 10 characters")
            updates.append("spec_md = ?")
            params.append(clean_spec)

        if payload.verify_scope is not None:
            norm_scope = normalize_project_verify_scope(
                str(ticket.get("project_slug") or ""),
                payload.verify_scope,
            )
            updates.append("verify_scope = ?")
            params.append(norm_scope)

        if payload.status is not None:
            updates.append("status = ?")
            params.append(payload.status)
            if payload.status == "cancelled":
                updates.append("last_error = ?")
                params.append("Cancelled by operator")

        if not updates:
            raise HTTPException(status_code=422, detail="At least one field must be provided")

        updates.append("updated_at = ?")
        params.append(now)
        params.append(ticket_id)
        set_sql = ", ".join(updates)
        conn.execute(f"UPDATE tickets SET {set_sql} WHERE id = ?", params)
        updated = get_ticket(conn, ticket_id)
    return {"ticket": updated}


_LOG_SECRET_PATTERNS = (
    (re.compile("sk-" + "or-" + r"[A-Za-z0-9_-]{8,}"), "[REDACTED_KEY]"),
    (re.compile("ghp" + "_" + r"[A-Za-z0-9]{12,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile("github_" + "pat_" + r"[A-Za-z0-9_]{12,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile("AI" + "za" + r"[0-9A-Za-z_-]{20,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"(?i)(authorization\s*:\s*bearer\s+)[^\s,'\"\]]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)((?:api[_-]?key|secret|token|password|passwd|x-corp-token)\s*[=:]\s*['\"]?)[^\s,'\"&;\]]+"), r"\1[REDACTED]"),
)


def _sanitize_ci_log(raw: str) -> str:
    out = raw
    for pat, repl in _LOG_SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _extract_failed_log_excerpt(raw_log: str, failed_step_name: str = "", max_lines: int = 60) -> str:
    clean = _sanitize_ci_log(raw_log or "")
    lines = clean.splitlines()
    if not lines:
        return ""
    # Search from the end for the actual GitHub Actions error / failure marker
    err_idx = -1
    for idx in range(len(lines) - 1, -1, -1):
        low = lines[idx].lower()
        if "##[error]process completed with exit code" in low or "##[error]" in low:
            err_idx = idx
            break
    if err_idx == -1:
        for idx in range(len(lines) - 1, -1, -1):
            low = lines[idx].lower()
            if "error:" in low or "[security-guard]" in low:
                err_idx = idx
                break
    if err_idx >= 0:
        start = max(0, err_idx - (max_lines - 10))
        end = min(len(lines), err_idx + 10)
        snippet = lines[start:end]
    else:
        snippet = lines[-max_lines:]
    return "\n".join(snippet)[-6000:]


@app.get("/api/tickets/{ticket_id}/logs", dependencies=[Depends(require_corp_token)])
async def read_ticket_logs(ticket_id: int) -> dict[str, Any]:
    with db_session() as conn:
        ticket = get_ticket(conn, ticket_id)
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")
        project = get_project(conn, ticket["project_slug"])
        runs = get_ticket_runs(conn, ticket_id)

    repo = (project.get("repo_full_name") or project.get("github_repo") or "") if project else ""
    latest_run = runs[0] if runs else None
    run_id = (latest_run.get("github_run_id") if latest_run else None) or ticket.get("github_run_id")
    steps: list[dict[str, Any]] = []
    if latest_run and latest_run.get("steps_json"):
        try:
            parsed = json.loads(latest_run["steps_json"])
            if isinstance(parsed, list):
                steps = parsed
        except Exception:
            steps = []

    failed_step_obj = next(
        (s for s in steps if str(s.get("conclusion") or "").lower() in ("failure", "timed_out", "cancelled")),
        None,
    )
    failed_step = (
        f"{failed_step_obj.get('number')}. {failed_step_obj.get('name')}"
        if failed_step_obj and failed_step_obj.get("name")
        else None
    )

    job_name = None
    job_id = None
    log_excerpt = ""
    logs_available = False
    gh_error = None

    if repo and run_id:
        gh = GitHubClient()
        try:
            jobs = await gh.get_run_jobs(repo, int(run_id))
            target_job = next(
                (j for j in jobs if str(j.get("conclusion") or "").lower() in ("failure", "timed_out", "cancelled")),
                jobs[0] if jobs else None,
            )
            if target_job:
                job_id = target_job.get("id")
                job_name = target_job.get("name")
                if not steps and isinstance(target_job.get("steps"), list):
                    steps = [
                        {
                            "job": job_name,
                            "number": s.get("number"),
                            "name": s.get("name"),
                            "status": s.get("status"),
                            "conclusion": s.get("conclusion"),
                        }
                        for s in target_job["steps"]
                    ]
                    if not failed_step:
                        fs = next(
                            (s for s in steps if str(s.get("conclusion") or "").lower() in ("failure", "timed_out", "cancelled")),
                            None,
                        )
                        if fs and fs.get("name"):
                            failed_step = f"{fs.get('number')}. {fs.get('name')}"
                if job_id:
                    raw_log = await gh.get_job_logs(repo, int(job_id))
                    if raw_log:
                        step_name_only = failed_step_obj.get("name", "") if failed_step_obj else ""
                        log_excerpt = _extract_failed_log_excerpt(raw_log, failed_step_name=step_name_only, max_lines=60)
                        logs_available = bool(log_excerpt)
        except Exception as exc:
            gh_error = str(exc)

    return {
        "ok": True,
        "ticket_id": ticket_id,
        "project_slug": ticket.get("project_slug"),
        "title": ticket.get("title"),
        "status": ticket.get("status"),
        "repo": repo,
        "run_id": run_id,
        "conclusion": latest_run.get("conclusion") if latest_run else None,
        "failed_step": failed_step,
        "error_summary": ticket.get("last_error"),
        "steps": [
            {
                "number": s.get("number"),
                "name": s.get("name"),
                "status": s.get("status"),
                "conclusion": s.get("conclusion"),
            }
            for s in steps
        ],
        "job_name": job_name,
        "job_id": job_id,
        "logs_available": logs_available,
        "log_excerpt": log_excerpt,
        "github_error": gh_error,
    }


@app.post("/api/tickets/{ticket_id}/dispatch", dependencies=[Depends(require_corp_token)])
async def dispatch_ticket(ticket_id: int) -> dict[str, Any]:
    try:
        return await dispatch_ticket_internal(ticket_id, reason="manual")
    except DispatchError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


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
                format_issue_body(ticket, branch_name),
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

    await notify_ticket_merged(
        project_slug=ticket["project_slug"],
        ticket_id=ticket_id,
        title=ticket["title"],
    )

    return {
        "ticket": updated,
        "merge": merge_res,
        "branch_deleted": branch_deleted,
    }


# ---------- Runs — Live Stage Progress ----------


_run_event_queues: dict[int, asyncio.Queue] = {}
_run_telegram_msg_ids: dict[int, tuple[int, int]] = {}  # run_id -> (chat_id, msg_id)


async def _emit_run_event(run_id: int, event_name: str, data: dict[str, Any]) -> None:
    q = _run_event_queues.get(run_id)
    if q:
        try:
            q.put_nowait((event_name, data))
        except asyncio.QueueFull:
            pass


def _get_run_or_404(run_id: int) -> dict[str, Any]:
    with db_session() as conn:
        run = get_run(conn, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    return run


@app.get("/runs/{run_id}", dependencies=[Depends(require_webhook_secret)])
async def get_run_info(run_id: int) -> dict[str, Any]:
    run = _get_run_or_404(run_id)
    return {"run": run}


@app.post("/runs/{run_id}/stage", dependencies=[Depends(require_webhook_secret)])
async def report_stage(run_id: int, payload: StageReport) -> dict[str, Any]:
    run = _get_run_or_404(run_id)

    stage_event = {
        "stage": payload.stage,
        "message": payload.message,
        "pr_url": payload.pr_url,
        "commit_sha": payload.commit_sha,
        "ts": payload.ts or utc_now_iso(),
    }

    with db_session() as conn:
        history = run.get("stage_history") or []
        if not isinstance(history, list):
            history = []
        history.append(stage_event)

        conn.execute(
            "UPDATE runs SET stage_history = ? WHERE id = ?",
            (json.dumps(history), run_id),
        )
        updated_run = get_run(conn, run_id)

    await _emit_run_event(run_id, "stage", stage_event)

    # Update ticket status based on stage
    if payload.stage == "failed":
        with db_session() as conn:
            conn.execute(
                "UPDATE tickets SET status = 'failed', last_error = ?, updated_at = ? WHERE id = ?",
                (payload.message or "Run failed", utc_now_iso(), updated_run.get("ticket_id") if updated_run else 0),
            )

    # Send/edit Telegram status message
    if TELEGRAM_TOKEN and CORP_TELEGRAM_CHAT_ID:
        await _update_telegram_run_status(run_id, updated_run)

    return {"ok": True, "run": updated_run}


@app.get("/runs/{run_id}/events", dependencies=[Depends(require_webhook_secret)])
async def stream_run_events(run_id: int) -> StreamingResponse:
    _get_run_or_404(run_id)

    q: asyncio.Queue = asyncio.Queue(maxsize=100)
    _run_event_queues[run_id] = q

    async def event_generator():
        try:
            # Initial snapshot
            run = _get_run_or_404(run_id)
            yield f"event: snapshot\ndata: {json.dumps({'run_id': run_id, 'run': run}, ensure_ascii=False)}\n\n"

            while True:
                try:
                    event_name, data = await asyncio.wait_for(q.get(), timeout=30.0)
                    yield f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            _run_event_queues.pop(run_id, None)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def _update_telegram_run_status(run_id: int, run: dict[str, Any] | None) -> bool:
    if not TELEGRAM_TOKEN or not CORP_TELEGRAM_CHAT_ID or not run:
        return False

    history = run.get("stage_history") or []
    if not history:
        return False

    latest = history[-1]
    stage = latest.get("stage", "unknown")
    message = latest.get("message") or ""
    pr_url = latest.get("pr_url")

    emoji_map = {
        "cloning": "📥",
        "planning": "📋",
        "coding": "💻",
        "testing": "🧪",
        "pr_opened": "🔀",
        "failed": "❌",
    }
    emoji = emoji_map.get(stage, "ℹ️")

    ticket_id = run.get("ticket_id")
    ticket_info = ""
    if ticket_id:
        with db_session() as conn:
            ticket = get_ticket(conn, ticket_id)
            if ticket:
                ticket_info = f" T-#{ticket_id} {ticket.get('title', '')[:60]}"

    lines = [
        f"{emoji} <b>Run #{run_id}</b>{ticket_info}",
        f"Stage: <code>{stage}</code>",
    ]
    if message:
        lines.append(f"Msg: {html.escape(message[:300])}")
    if pr_url:
        lines.append(f"🔗 <a href=\"{html.escape(pr_url)}\">PR</a>")

    text = "\n".join(lines)

    chat_id = int(CORP_TELEGRAM_CHAT_ID)
    msg_id = _run_telegram_msg_ids.get(run_id)

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            if msg_id:
                url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/editMessageText"
                payload = {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                }
                resp = await client.post(url, json=payload)
                if resp.status_code != 200:
                    # Try send new if edit fails
                    msg_id = None
                    _run_telegram_msg_ids.pop(run_id, None)
            if msg_id is None:
                url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
                payload = {
                    "chat_id": chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                }
                resp = await client.post(url, json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    new_msg_id = data.get("result", {}).get("message_id")
                    if new_msg_id:
                        _run_telegram_msg_ids[run_id] = (chat_id, new_msg_id)
                return True
    except Exception as exc:
        logger.warning("Telegram run status update failed for run %s: %s", run_id, exc)
    return False


@app.get("/repos/{repo}/context")
async def get_repo_context(repo: str) -> dict[str, Any]:
    """Returns a summarized file tree (depth 2-3) + key rule files for a repo."""
    gh = GitHubClient()
    cache_key = f"repo_context:{repo}"
    cached = _repo_context_cache.get(cache_key)
    if cached and time.time() - cached["ts"] < 300:  # 5 min TTL
        return cached["data"]

    try:
        tree = await gh.get_repo_tree(repo)
    except GitHubAPIError as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail=f"Repository '{repo}' not found")
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    # Filter tree: max depth 3, ignore node_modules, .git, dist
    filtered = []
    for entry in tree:
        path = entry.get("path", "")
        if not path:
            continue
        if any(skip in path for skip in ("node_modules", ".git", "dist", "build", "__pycache__")):
            continue
        depth = path.count("/")
        if depth > 2:  # max depth 2-3
            continue
        filtered.append({"path": path, "type": entry.get("type"), "size": entry.get("size")})

    # Fetch AGENTS.md, DESIGN.md, README.md if present
    rule_files = {}
    for fname in ("AGENTS.md", "DESIGN.md", "README.md"):
        content = await gh.get_file_content(repo, fname)
        if content:
            rule_files[fname] = content[:8000]  # truncate to 8KB

    result = {
        "repo": repo,
        "tree": filtered[:200],  # cap at 200 entries
        "rules": rule_files,
    }

    _repo_context_cache[cache_key] = {"ts": time.time(), "data": result}
    return result


@app.post("/runs/{run_id}/merge", dependencies=[Depends(require_webhook_secret)])
async def merge_run(run_id: int) -> dict[str, Any]:
    run = _get_run_or_404(run_id)
    ticket_id = run.get("ticket_id")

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

    # Check PR status, conflicts, and checks
    try:
        pr = await gh.get_pull_request(project["repo_full_name"], ticket["pr_number"])
    except GitHubAPIError as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail="PR not found")
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    if pr.get("state") != "open":
        raise HTTPException(status_code=409, detail="PR is not open")

    mergeable = pr.get("mergeable")
    if mergeable is False:
        raise HTTPException(status_code=409, detail="PR has conflicts and cannot be merged")

    # Check status checks
    try:
        checks = await gh.get_combined_status(project["repo_full_name"], pr.get("head", {}).get("sha"))
    except GitHubAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    state = checks.get("state")
    if state != "success":
        raise HTTPException(status_code=409, detail=f"Checks not passing (state: {state})")

    # All good — perform squash merge
    try:
        merge_res = await gh.merge_pr_squash(
            project["repo_full_name"],
            ticket["pr_number"],
            commit_title=f"feat(t-{ticket_id}): {ticket['title']} (#{ticket['pr_number']})",
        )
        branch_name = ticket.get("branch_name") or f"agent/t-{ticket_id}"
        await gh.delete_branch(project["repo_full_name"], branch_name)
    except GitHubAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    now = utc_now_iso()
    with db_session() as conn:
        conn.execute(
            "UPDATE tickets SET status = 'merged', updated_at = ? WHERE id = ?",
            (now, ticket_id),
        )
        conn.execute(
            "UPDATE runs SET status = 'completed', conclusion = 'merged', finished_at = ? WHERE id = ?",
            (now, run_id),
        )
        updated_run = get_run(conn, run_id)
        updated_ticket = get_ticket(conn, ticket_id)

    await notify_ticket_merged(
        project_slug=ticket["project_slug"],
        ticket_id=ticket_id,
        title=ticket["title"],
    )

    await _emit_run_event(run_id, "merged", {"run_id": run_id, "ticket_id": ticket_id})

    return {
        "ok": True,
        "run": updated_run,
        "ticket": updated_ticket,
        "merge": merge_res,
    }


# ---------- SSE & Stats ----------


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
        local_minutes = get_local_month_minutes(conn, month_prefix)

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
