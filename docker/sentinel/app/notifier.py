"""Hub Central de Notificaciones Push vía ntfy (JSON nativo + Markdown + Actions).

Características:
- Formato JSON nativo de ntfy (markdown: true, title, message, priority, tags, click, actions)
- Plantillas limpias, amigables y accionables para Sentinel, Dev Factory, AI Corp y Axiom OS
- Anti-spam y deduplicación por (dedup_key, state) con cooldown configurable (45 min)
- Horario silencioso (23:30 - 07:30 AST): degrada prioridad 3 -> 2; preserva 4 y 5
"""
from __future__ import annotations

from datetime import datetime, time as dt_time
import threading
import time
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .config import settings

QUIET_START = dt_time(23, 30)
QUIET_END = dt_time(7, 30)

_DEDUP_LOCK = threading.Lock()
_DEDUP_CACHE: dict[str, dict[str, Any]] = {}


def clear_dedup_cache() -> None:
    """Limpia el caché de deduplicación (útil para pruebas unitarias)."""
    with _DEDUP_LOCK:
        _DEDUP_CACHE.clear()


def _axiom_url(path: str = "") -> str:
    base = (settings.axiom_public_url or "http://192.168.1.3:8888").rstrip("/")
    if not path:
        return base
    return f"{base}{path if path.startswith('/') else '/' + path}"


def is_quiet_hours(now: datetime | None = None, tz_name: str | None = None) -> bool:
    """Devuelve True si la hora local está entre 23:30 y 07:30."""
    tz = ZoneInfo(tz_name or settings.tz or "America/Santo_Domingo")
    if now is None:
        local_dt = datetime.now(tz)
    elif now.tzinfo is None:
        local_dt = now.replace(tzinfo=tz)
    else:
        local_dt = now.astimezone(tz)
    t = local_dt.time()
    return t >= QUIET_START or t < QUIET_END


def effective_priority(
    priority: int | None,
    *,
    now: datetime | None = None,
    tz_name: str | None = None,
) -> int:
    """Degrada prioridad 3 -> 2 en horario silencioso; preserva 4 y 5."""
    try:
        p = int(priority if priority is not None else 3)
    except (TypeError, ValueError):
        p = 3
    p = max(1, min(5, p))
    if p == 3 and is_quiet_hours(now=now, tz_name=tz_name):
        return 2
    return p


def should_suppress(
    dedup_key: str | None,
    *,
    state: str | None = None,
    cooldown_sec: int | None = None,
    now_ts: float | None = None,
) -> tuple[bool, str]:
    """Evalúa si un evento debe suprimirse por cooldown/deduplicación."""
    if not dedup_key:
        return False, "no_dedup_key"
    cd = settings.ntfy_dedup_cooldown_sec if cooldown_sec is None else max(0, int(cooldown_sec))
    ts = time.time() if now_ts is None else float(now_ts)
    with _DEDUP_LOCK:
        entry = _DEDUP_CACHE.get(dedup_key)
        if not entry:
            return False, "new_key"
        prev_state = entry.get("state")
        if state is not None and prev_state is not None and prev_state != state:
            return False, f"state_transition:{prev_state}->{state}"
        elapsed = ts - float(entry.get("ts", 0.0))
        if elapsed < cd:
            return True, f"cooldown_active({int(cd - elapsed)}s_left)"
        return False, "cooldown_expired"


def record_sent(
    dedup_key: str | None,
    *,
    state: str | None = None,
    now_ts: float | None = None,
) -> None:
    if not dedup_key:
        return
    ts = time.time() if now_ts is None else float(now_ts)
    with _DEDUP_LOCK:
        _DEDUP_CACHE[dedup_key] = {"ts": ts, "state": state}


def _view_action(label: str, url: str) -> dict[str, Any]:
    return {"action": "view", "label": label, "url": url, "clear": True}


def _default_nav_actions() -> list[dict[str, Any]]:
    return [
        _view_action("Abrir Axiom", _axiom_url()),
        _view_action("Ver Telemetría", _axiom_url("/?space=telemetry")),
    ]


def _normalize_actions(actions: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not actions:
        return []
    out: list[dict[str, Any]] = []
    for a in actions[:3]:
        if not isinstance(a, dict):
            continue
        label = str(a.get("label") or "").strip()
        url = str(a.get("url") or "").strip()
        if not label or not url:
            continue
        act_type = str(a.get("action") or "view").strip().lower()
        item: dict[str, Any] = {
            "action": act_type if act_type in ("view", "http", "broadcast") else "view",
            "label": label[:40],
            "url": url,
        }
        if a.get("method"):
            item["method"] = str(a["method"]).upper()
        item["clear"] = bool(a.get("clear", True))
        out.append(item)
    return out


def _fmt_duration(sec: Any) -> str:
    try:
        val = int(round(float(sec)))
    except (TypeError, ValueError):
        return "—"
    if val < 0:
        return "—"
    if val < 60:
        return f"{val}s"
    m, s = divmod(val, 60)
    return f"{m}m {s}s" if s else f"{m}m"


def build_notification(
    *,
    template: str | None = None,
    context: dict[str, Any] | None = None,
    title: str | None = None,
    message: str | None = None,
    priority: int | None = None,
    tags: list[str] | None = None,
    click: str | None = None,
    actions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Construye un payload de notificación ntfy limpio en Markdown."""
    ctx = dict(context or {})
    tpl = (template or "").strip().lower()

    built_title = title or "HomeLab · Notificación"
    built_msg = message or ""
    built_prio = 3 if priority is None else int(priority)
    built_tags = list(tags or [])
    built_click = click or _axiom_url()
    built_actions = list(actions or [])

    if tpl == "probe_alert":
        affected = ctx.get("affected") or [ctx.get("component") or "Sonda"]
        affected_str = ", ".join(str(x) for x in affected[:5])
        ok_count = ctx.get("ok_count", "?")
        total_count = ctx.get("total_count", 16)
        detail = str(ctx.get("detail") or "Sin respuesta en chequeo L7").strip()[:180]
        built_title = f"Sentinel · Anomalía ({ok_count}/{total_count})"
        built_msg = (
            f"- **Afectado:** `{affected_str}`\n"
            f"- **Estado:** `{ok_count}/{total_count}` sondas operativas\n"
            f"- **Detalle:** {detail}"
        )
        built_prio = 4 if priority is None else int(priority)
        built_tags = built_tags or ["rotating_light", "sentinel"]
        built_actions = built_actions or _default_nav_actions()

    elif tpl == "probe_recovered":
        ok_count = ctx.get("ok_count", 16)
        total_count = ctx.get("total_count", 16)
        recovered = str(ctx.get("recovered") or "Infraestructura").strip()
        built_title = f"Sentinel · Recuperado ({ok_count}/{total_count})"
        built_msg = (
            f"- **Estado:** Todas las sondas en verde (`{ok_count}/{total_count}`)\n"
            f"- **Recuperado:** `{recovered}`"
        )
        built_prio = 3 if priority is None else int(priority)
        built_tags = built_tags or ["white_check_mark", "sentinel"]
        built_actions = built_actions or _default_nav_actions()

    elif tpl == "disk_alert":
        node_label = str(ctx.get("node_label") or "Nodo 1").strip()
        mount = str(ctx.get("mount") or "/").strip()
        used_pct = float(ctx.get("used_pct") or 0)
        free_gb = ctx.get("free_gb", "?")
        is_crit = used_pct >= 92
        built_title = f"Sentinel · Disco {node_label} al {used_pct:.1f}%"
        built_msg = (
            f"- **Nodo:** {node_label} (`{mount}`)\n"
            f"- **Uso:** **{used_pct:.1f}%** ({free_gb} GB libres)\n"
            f"- **Umbral:** {'Crítico (> 92%)' if is_crit else 'Preventivo (> 85%)'}"
        )
        built_prio = (5 if is_crit else 3) if priority is None else int(priority)
        built_tags = built_tags or (["rotating_light", "floppy_disk"] if is_crit else ["warning", "floppy_disk"])
        built_actions = built_actions or _default_nav_actions()

    elif tpl == "startup":
        node = str(ctx.get("node") or "Nodo 1").strip()
        probes_ok = ctx.get("ok_count")
        total = ctx.get("total_count", 16)
        status_line = f"`{probes_ok}/{total}` sondas OK" if probes_ok is not None else "Sondas L7 iniciadas"
        built_title = "Sentinel · Sistema iniciado"
        built_msg = (
            f"- **Nodo:** {node} operativo tras arranque/corte\n"
            f"- **Vigilancia:** {status_line}\n"
            f"- **Horario:** `{datetime.now(ZoneInfo(settings.tz)).strftime('%H:%M AST')}`"
        )
        built_prio = 3 if priority is None else int(priority)
        built_tags = built_tags or ["rocket", "sentinel"]
        built_actions = built_actions or _default_nav_actions()

    elif tpl == "daily_summary":
        ok_count = ctx.get("ok_count", "?")
        total_count = ctx.get("total_count", 16)
        n1_free = ctx.get("node1_free_gb", "—")
        n1_ram = ctx.get("node1_ram_pct", "—")
        n2_free = ctx.get("node2_free_gb", "—")
        n2_ram = ctx.get("node2_ram_pct", "—")
        pending_tickets = ctx.get("pending_tickets", "—")
        built_title = "HomeLab · Resumen matutino"
        built_msg = (
            f"- **Sondas:** `{ok_count}/{total_count}` OK\n"
            f"- **Nodo 1:** SSD `{n1_free} GB` libre · RAM `{n1_ram}%`\n"
            f"- **Nodo 2:** HDD `{n2_free} GB` libre · RAM `{n2_ram}%`\n"
            f"- **Dev Factory:** `{pending_tickets}` tickets pendientes"
        )
        built_prio = 2 if priority is None else int(priority)
        built_tags = built_tags or ["sunrise", "bar_chart"]
        built_actions = built_actions or _default_nav_actions()

    elif tpl == "pr_ready":
        proj = str(ctx.get("project_slug") or "homelab").strip()
        tid = ctx.get("ticket_id", "?")
        t_title = str(ctx.get("title") or "PR listo").strip()
        dur = _fmt_duration(ctx.get("duration_sec"))
        pr_num = ctx.get("pr_number")
        pr_url = str(ctx.get("pr_url") or "").strip()
        built_title = f"Dev Factory · PR #{pr_num} listo" if pr_num else "Dev Factory · PR listo"
        built_msg = (
            f"- **Proyecto:** `{proj}`\n"
            f"- **Ticket:** `T-#{tid}` — {t_title}\n"
            f"- **Duración:** `{dur}`"
        )
        built_prio = 3 if priority is None else int(priority)
        built_tags = built_tags or ["rocket", "git"]
        built_click = pr_url or _axiom_url("/?space=dev")
        if not built_actions:
            if pr_url:
                built_actions.append(_view_action("Ver PR", pr_url))
            built_actions.append(_view_action("Abrir Dev Studio", _axiom_url("/?space=dev")))

    elif tpl == "ci_failed":
        proj = str(ctx.get("project_slug") or "homelab").strip()
        tid = ctx.get("ticket_id", "?")
        t_title = str(ctx.get("title") or "Ticket fallido").strip()
        step = str(ctx.get("failed_step") or ctx.get("last_error") or "Paso desconocido").strip()[:140]
        run_url = str(ctx.get("run_url") or "").strip()
        built_title = f"Dev Factory · Fallo CI (T-#{tid})"
        built_msg = (
            f"- **Proyecto:** `{proj}`\n"
            f"- **Ticket:** `T-#{tid}` — {t_title}\n"
            f"- **Paso fallido:** `{step}`"
        )
        built_prio = 4 if priority is None else int(priority)
        built_tags = built_tags or ["x", "wrench"]
        built_click = _axiom_url("/?space=dev")
        if not built_actions:
            built_actions.append(_view_action("Abrir Dev Studio", _axiom_url("/?space=dev")))
            if run_url:
                built_actions.append(_view_action("Ver Run", run_url))

    elif tpl == "pr_merged":
        proj = str(ctx.get("project_slug") or "homelab").strip()
        tid = ctx.get("ticket_id", "?")
        t_title = str(ctx.get("title") or "PR fusionado").strip()
        built_title = f"Dev Factory · Fusionado (T-#{tid})"
        built_msg = (
            f"- **Proyecto:** `{proj}`\n"
            f"- **Ticket:** `T-#{tid}` — {t_title}\n"
            f"- **Rama:** `main`"
        )
        built_prio = 2 if priority is None else int(priority)
        built_tags = built_tags or ["white_check_mark", "git"]
        built_click = _axiom_url("/?space=dev")
        built_actions = built_actions or [_view_action("Abrir Dev Studio", _axiom_url("/?space=dev"))]

    elif tpl == "backup_failed":
        name = str(ctx.get("name") or "3-2-1").strip()
        err = str(ctx.get("error") or "Error en respaldo").strip()[:160]
        built_title = "Backup · Respaldo fallido"
        built_msg = (
            f"- **Job:** `{name}`\n"
            f"- **Error:** {err}"
        )
        built_prio = 4 if priority is None else int(priority)
        built_tags = built_tags or ["warning", "floppy_disk"]
        built_actions = built_actions or _default_nav_actions()

    elif tpl == "backup_ok":
        name = str(ctx.get("name") or "3-2-1").strip()
        size_mb = ctx.get("size_mb", "—")
        artifacts = ctx.get("artifacts", "—")
        built_title = "Backup · Respaldo verificado"
        built_msg = (
            f"- **Snapshot:** `{name}`\n"
            f"- **Artefactos:** `{artifacts}` · `{size_mb} MB`"
        )
        built_prio = 2 if priority is None else int(priority)
        built_tags = built_tags or ["white_check_mark", "floppy_disk"]
        built_actions = built_actions or [_view_action("Abrir Axiom", _axiom_url())]

    elif tpl == "corp_task_failed":
        task = str(ctx.get("task") or "Tarea AI Corp").strip()
        err = str(ctx.get("error") or "Error de ejecución").strip()[:160]
        built_title = f"HomeLab · Fallo en {task}"
        built_msg = (
            f"- **Tarea:** `{task}`\n"
            f"- **Detalle:** {err}"
        )
        built_prio = 4 if priority is None else int(priority)
        built_tags = built_tags or ["warning", "robot"]
        built_actions = built_actions or _default_nav_actions()

    elif tpl == "corp_task_ok":
        task = str(ctx.get("task") or "Tarea AI Corp").strip()
        summary = str(ctx.get("summary") or "Completada correctamente").strip()[:180]
        built_title = f"HomeLab · {task}"
        built_msg = f"- **Resultado:** {summary}"
        built_prio = 2 if priority is None else int(priority)
        built_tags = built_tags or ["white_check_mark", "robot"]
        built_actions = built_actions or [_view_action("Abrir Axiom", _axiom_url())]

    elif tpl == "axiom_high_impact":
        action_label = str(ctx.get("action_label") or "Acción").strip()
        target = str(ctx.get("target") or "clúster").strip()
        detail = str(ctx.get("detail") or "Ejecutada desde Axiom OS").strip()[:160]
        built_title = f"HomeLab · {action_label}"
        built_msg = (
            f"- **Objetivo:** `{target}`\n"
            f"- **Estado:** {detail}"
        )
        built_prio = 3 if priority is None else int(priority)
        built_tags = built_tags or ["shield", "gear"]
        built_actions = built_actions or _default_nav_actions()

    elif tpl == "test":
        source = str(ctx.get("source") or "Axiom OS").strip()
        ts_str = datetime.now(ZoneInfo(settings.tz)).strftime("%Y-%m-%d %H:%M AST")
        built_title = "HomeLab · Push iPhone activo"
        built_msg = (
            f"- **Origen:** `{source}` → `Sentinel` → `ntfy`\n"
            f"- **Formato:** Markdown + botones iOS activos\n"
            f"- **Hora:** `{ts_str}`"
        )
        built_prio = 3 if priority is None else int(priority)
        built_tags = built_tags or ["iphone", "sparkles"]
        built_actions = built_actions or _default_nav_actions()

    else:
        if not built_actions:
            built_actions = [_view_action("Abrir Axiom", _axiom_url())]

    return {
        "title": built_title[:120],
        "message": built_msg.strip() or built_title,
        "markdown": True,
        "priority": built_prio,
        "tags": built_tags[:6],
        "click": built_click,
        "actions": _normalize_actions(built_actions),
    }


def send_ntfy_payload(
    payload: dict[str, Any],
    *,
    ntfy_url: str | None = None,
    ntfy_topic: str | None = None,
    ntfy_token: str | None = None,
    timeout: float = 10.0,
) -> tuple[bool, str]:
    """Envía un payload JSON nativo hacia ntfy."""
    topic = (ntfy_topic if ntfy_topic is not None else settings.ntfy_topic).strip()
    if not topic:
        return False, "NTFY_TOPIC not configured"
    base_url = (ntfy_url if ntfy_url is not None else settings.ntfy_url).strip().rstrip("/")
    if not base_url:
        return False, "NTFY_URL not configured"

    token = (ntfy_token if ntfy_token is not None else settings.ntfy_token).strip()
    body: dict[str, Any] = {
        "topic": topic,
        "title": payload.get("title", "HomeLab"),
        "message": payload.get("message", ""),
        "markdown": bool(payload.get("markdown", True)),
        "priority": int(payload.get("priority", 3)),
    }
    if payload.get("tags"):
        body["tags"] = list(payload["tags"])
    if payload.get("click"):
        body["click"] = str(payload["click"])
    if payload.get("actions"):
        body["actions"] = list(payload["actions"])

    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(base_url, json=body, headers=headers)
        ok = resp.status_code < 300
        return ok, f"status {resp.status_code}"
    except Exception as exc:
        return False, str(exc)


def notify_event(
    *,
    template: str | None = None,
    context: dict[str, Any] | None = None,
    title: str | None = None,
    message: str | None = None,
    priority: int | None = None,
    tags: list[str] | None = None,
    click: str | None = None,
    actions: list[dict[str, Any]] | None = None,
    dedup_key: str | None = None,
    state: str | None = None,
    cooldown_sec: int | None = None,
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Orquesta plantilla, deduplicación, horario silencioso y envío ntfy."""
    if not force and dedup_key:
        suppressed, reason = should_suppress(
            dedup_key,
            state=state,
            cooldown_sec=cooldown_sec,
            now_ts=now.timestamp() if now else None,
        )
        if suppressed:
            return {
                "ok": True,
                "suppressed": True,
                "detail": reason,
                "priority": None,
            }

    payload = build_notification(
        template=template,
        context=context,
        title=title,
        message=message,
        priority=priority,
        tags=tags,
        click=click,
        actions=actions,
    )
    eff_prio = effective_priority(payload["priority"], now=now)
    payload["priority"] = eff_prio

    ok, detail = send_ntfy_payload(payload)
    if ok and dedup_key:
        record_sent(dedup_key, state=state, now_ts=now.timestamp() if now else None)

    return {
        "ok": ok,
        "suppressed": False,
        "detail": detail,
        "priority": eff_prio,
        "title": payload["title"],
    }


def send_ntfy(
    title: str,
    message: str,
    actions: list[dict[str, Any]] | None = None,
    tags: list[str] | None = None,
    priority: int = 4,
    dedup_key: str | None = None,
    state: str | None = None,
) -> tuple[bool, str]:
    """Wrapper compatible para healer.py usando el formato JSON nativo."""
    norm_actions: list[dict[str, Any]] = []
    for a in (actions or []):
        if isinstance(a, dict) and a.get("label") and a.get("url"):
            norm_actions.append({
                "action": a.get("action") or "http",
                "label": a["label"],
                "url": a["url"],
                "method": a.get("method") or "GET",
                "clear": True,
            })
    res = notify_event(
        title=title,
        message=message,
        priority=priority,
        tags=tags,
        actions=norm_actions or None,
        dedup_key=dedup_key,
        state=state,
    )
    return bool(res.get("ok")), str(res.get("detail") or "")
