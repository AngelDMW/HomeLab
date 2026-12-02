from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import textwrap
from typing import Any

from .config import DEV_FACTORY_DEFAULT_MODEL
from .db import db_session, get_project, get_ticket, utc_now_iso
from .github_client import GitHubClient
from .notifier import notify_roadmap_imported

logger = logging.getLogger("dev-factory.roadmap")

_TASK_RE = re.compile(r"^(\s*)[-*]\s+\[\s\]\s+(.+?)\s*$")
_SCOPE_RE = re.compile(r"^\[(api|web|mobile|nexus|dev-factory|sentinel|compose|all)\]\s*(.+)$", re.IGNORECASE)
_ANY_LIST_RE = re.compile(r"^(\s*)[-*]\s+\[[xX\s]\]\s+")


def compute_roadmap_hash(project_slug: str, title: str) -> str:
    norm = re.sub(r"\s+", " ", title.strip().lower())
    raw = f"{project_slug.strip().lower()}::{norm}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def parse_roadmap_tasks(markdown_text: str) -> list[dict[str, str]]:
    """Parse unchecked Markdown checklist tasks:
      - [ ] [scope] Title
        indented spec lines...
      - [ ] Title without explicit scope (defaults to 'api')
    """
    lines = markdown_text.splitlines()
    tasks: list[dict[str, str]] = []
    i = 0
    n = len(lines)

    while i < n:
        m = _TASK_RE.match(lines[i])
        if not m:
            i += 1
            continue

        base_indent = len(m.group(1).expandtabs(2))
        raw_title = m.group(2).strip()
        scope = "api"
        title = raw_title

        sm = _SCOPE_RE.match(raw_title)
        if sm:
            scope = sm.group(1).lower()
            title = sm.group(2).strip()

        # Collect indented continuation lines underneath this task
        spec_lines: list[str] = []
        j = i + 1
        while j < n:
            nxt = lines[j]
            if not nxt.strip():
                spec_lines.append("")
                j += 1
                continue
            nxt_indent = len(nxt[: len(nxt) - len(nxt.lstrip(" \t"))].expandtabs(2))
            if nxt_indent > base_indent:
                spec_lines.append(nxt)
                j += 1
            else:
                break

        # Trim trailing blank lines from spec_lines
        while spec_lines and not spec_lines[-1].strip():
            spec_lines.pop()

        spec_md = textwrap.dedent("\n".join(spec_lines)).strip() if spec_lines else ""
        if len(spec_md) < 10:
            extra = f"\n\n{spec_md}" if spec_md else ""
            spec_md = f"Tarea importada desde ROADMAP.md:\n\n- {title}{extra}"

        if len(title) >= 3:
            tasks.append(
                {
                    "title": title[:200],
                    "verify_scope": scope,
                    "spec_md": spec_md,
                }
            )
        i = j

    return tasks


async def sync_project_roadmap(
    project_slug: str,
    gh: GitHubClient | None = None,
) -> dict[str, Any]:
    gh = gh or GitHubClient()

    with db_session() as conn:
        project = get_project(conn, project_slug)
        if not project:
            raise KeyError(f"Project '{project_slug}' not found")

    repo_full_name = project["repo_full_name"]
    branch = project.get("default_branch") or "main"
    roadmap_path = (project.get("roadmap_path") or "ROADMAP.md").strip()
    autopilot_mode = project.get("autopilot_mode") or "supervised"
    model = (project.get("default_model") or DEV_FACTORY_DEFAULT_MODEL).strip()

    content = await gh.get_file_content(repo_full_name, roadmap_path, ref=branch)
    now = utc_now_iso()

    if content is None:
        with db_session() as conn:
            conn.execute(
                "UPDATE projects SET last_roadmap_sync = ? WHERE slug = ?",
                (now, project_slug),
            )
        return {
            "ok": True,
            "project_slug": project_slug,
            "roadmap_path": roadmap_path,
            "branch": branch,
            "autopilot_mode": autopilot_mode,
            "found": False,
            "parsed": 0,
            "imported": 0,
            "skipped": 0,
            "tickets": [],
            "last_roadmap_sync": now,
            "detail": f"{roadmap_path} no encontrado en {repo_full_name}@{branch}",
        }

    parsed_tasks = parse_roadmap_tasks(content)
    imported_tickets: list[dict[str, Any]] = []
    skipped = 0

    with db_session() as conn:
        for task in parsed_tasks:
            rhash = compute_roadmap_hash(project_slug, task["title"])
            existing = conn.execute(
                "SELECT id FROM tickets WHERE project_slug = ? AND roadmap_hash = ?",
                (project_slug, rhash),
            ).fetchone()
            if existing:
                skipped += 1
                continue

            try:
                cur = conn.execute(
                    """
                    INSERT INTO tickets (
                        project_slug, title, spec_md, verify_scope, model, status,
                        source, roadmap_hash, attempts, max_retries, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'backlog', 'roadmap', ?, 0, 3, ?, ?)
                    """,
                    (
                        project_slug,
                        task["title"],
                        task["spec_md"],
                        task["verify_scope"],
                        model,
                        rhash,
                        now,
                        now,
                    ),
                )
                created = get_ticket(conn, cur.lastrowid)
                if created:
                    imported_tickets.append(created)
            except sqlite3.IntegrityError:
                skipped += 1

        conn.execute(
            "UPDATE projects SET last_roadmap_sync = ? WHERE slug = ?",
            (now, project_slug),
        )

    if imported_tickets:
        await notify_roadmap_imported(
            project_slug=project_slug,
            imported_tickets=imported_tickets,
            autopilot_mode=autopilot_mode,
        )

    return {
        "ok": True,
        "project_slug": project_slug,
        "roadmap_path": roadmap_path,
        "branch": branch,
        "autopilot_mode": autopilot_mode,
        "queue_ready": autopilot_mode == "autonomous",
        "found": True,
        "parsed": len(parsed_tasks),
        "imported": len(imported_tickets),
        "skipped": skipped,
        "tickets": imported_tickets,
        "last_roadmap_sync": now,
    }
