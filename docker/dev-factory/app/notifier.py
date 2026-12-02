from __future__ import annotations

import html
import logging
from typing import Any

import httpx

from .config import CORP_TELEGRAM_CHAT_ID, TELEGRAM_TOKEN

logger = logging.getLogger("dev-factory.notifier")


def _fmt_duration(sec: float | None) -> str:
    if sec is None or sec < 0:
        return "—"
    total = int(round(sec))
    if total < 60:
        return f"{total}s"
    m, s = divmod(total, 60)
    return f"{m}m {s}s" if s else f"{m}m"


async def send_telegram_message(text_html: str) -> bool:
    if not TELEGRAM_TOKEN or not CORP_TELEGRAM_CHAT_ID:
        logger.debug("Telegram notifier skipped: TELEGRAM_TOKEN or CORP_TELEGRAM_CHAT_ID not set")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": CORP_TELEGRAM_CHAT_ID,
        "text": text_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(url, json=payload)
        if resp.status_code != 200:
            logger.warning("Telegram sendMessage failed (%s): %s", resp.status_code, resp.text[:200])
            return False
        return True
    except Exception as exc:
        logger.warning("Telegram notification error: %s", exc)
        return False


async def notify_pr_ready(
    *,
    project_slug: str,
    ticket_id: int,
    title: str,
    duration_sec: float | None,
    pr_url: str | None,
    pr_number: int | None = None,
) -> bool:
    safe_proj = html.escape(project_slug)
    safe_title = html.escape(title)
    dur = _fmt_duration(duration_sec)
    pr_label = f"PR #{pr_number}" if pr_number else "Ver PR"
    link_line = f"\n🔗 <a href=\"{html.escape(pr_url)}\">{pr_label}</a>" if pr_url else ""
    msg = (
        f"🚀 <b>Dev Factory · PR Listo</b>\n"
        f"• <b>Proyecto:</b> <code>{safe_proj}</code>\n"
        f"• <b>Ticket:</b> <code>T-#{ticket_id}</code> — {safe_title}\n"
        f"• <b>Duración:</b> {dur}{link_line}"
    )
    return await send_telegram_message(msg)


async def notify_ticket_failed(
    *,
    project_slug: str,
    ticket_id: int,
    title: str,
    failed_step: str | None,
    run_url: str | None,
    last_error: str | None = None,
) -> bool:
    safe_proj = html.escape(project_slug)
    safe_title = html.escape(title)
    step_text = html.escape(failed_step or last_error or "Paso desconocido")
    link_line = f"\n🔗 <a href=\"{html.escape(run_url)}\">Ver run en Actions</a>" if run_url else ""
    msg = (
        f"❌ <b>Dev Factory · Run Fallido</b>\n"
        f"• <b>Proyecto:</b> <code>{safe_proj}</code>\n"
        f"• <b>Ticket:</b> <code>T-#{ticket_id}</code> — {safe_title}\n"
        f"• <b>Fallo:</b> {step_text}{link_line}"
    )
    return await send_telegram_message(msg)


async def notify_roadmap_imported(
    *,
    project_slug: str,
    imported_tickets: list[dict[str, Any]],
    autopilot_mode: str,
) -> bool:
    if not imported_tickets:
        return False
    safe_proj = html.escape(project_slug)
    mode_label = {
        "autonomous": "Autónomo (cola automática)",
        "supervised": "Supervisado (backlog)",
        "manual": "Manual (backlog)",
    }.get(autopilot_mode, autopilot_mode)
    lines = [
        f"🗺️ <b>Dev Factory · ROADMAP.md sincronizado</b>",
        f"• <b>Proyecto:</b> <code>{safe_proj}</code> ({html.escape(mode_label)})",
        f"• <b>Nuevas tareas:</b> {len(imported_tickets)}",
    ]
    for t in imported_tickets[:5]:
        lines.append(f"  – <code>T-#{t[id]}</code> [{html.escape(t[verify_scope])}] {html.escape(t[title])}")
    if len(imported_tickets) > 5:
        lines.append(f"  … y {len(imported_tickets) - 5} más")
    return await send_telegram_message("\n".join(lines))
