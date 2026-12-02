"""Puente backend autenticado entre HomeLab Nexus y HomeLab Dev Factory (:8007).

Todas las rutas exigen sesión Nexus válida (`require_auth`), inyectan el secreto
`X-Corp-Token` únicamente del lado servidor (jamás expuesto al navegador) y
degradan con limpieza si el servicio remoto no responde.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, AsyncIterator

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .auth import require_auth

REST_TIMEOUT = httpx.Timeout(5.0, connect=3.0)
ROADMAP_TIMEOUT = httpx.Timeout(15.0, connect=3.0)
OVERVIEW_TIMEOUT = httpx.Timeout(2.0, connect=1.5)
SSE_TIMEOUT = httpx.Timeout(connect=5.0, read=None, write=10.0, pool=5.0)
OVERVIEW_TTL = 6.0

_OVERVIEW_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}

router = APIRouter(
    prefix="/api/nexus/dev",
    dependencies=[Depends(require_auth)],
    tags=["dev-factory"],
)


def _dev_factory_url() -> str:
    return os.environ.get("DEV_FACTORY_URL", "http://192.168.1.4:8007").strip().rstrip("/")


def _corp_headers(*, accept: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {"User-Agent": "HomeLab-Nexus/2.0"}
    token = os.environ.get("CORP_INTERNAL_TOKEN", "").strip()
    if token:
        headers["X-Corp-Token"] = token
    if accept:
        headers["Accept"] = accept
    return headers


def invalidate_dev_factory_cache() -> None:
    _OVERVIEW_CACHE.clear()


def _degraded_overview() -> dict[str, Any]:
    return {
        "reachable": False,
        "active_runs": 0,
        "pr_ready_count": 0,
        "kill_switch": False,
        "minutes_used": None,
    }


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


async def get_dev_factory_overview_summary(*, force_refresh: bool = False) -> dict[str, Any]:
    """Resumen compacto de Dev Factory para GET /api/nexus/overview (timeout 2 s, TTL 6 s)."""
    now = time.monotonic()
    if not force_refresh:
        cached = _OVERVIEW_CACHE.get("summary")
        if cached and now < cached[0]:
            return dict(cached[1])

    url = f"{_dev_factory_url()}/api/stats"
    summary = _degraded_overview()
    try:
        async with httpx.AsyncClient(
            timeout=OVERVIEW_TIMEOUT,
            verify=False,
            follow_redirects=True,
        ) as client:
            resp = await client.get(url, headers=_corp_headers())
        if resp.status_code == 200:
            data = _as_dict(resp.json())
            tickets_by_status = _as_dict(data.get("tickets_by_status"))
            settings = _as_dict(data.get("settings"))
            actions_minutes = _as_dict(data.get("actions_minutes"))
            used_raw = actions_minutes.get("used")
            minutes_used = float(used_raw) if isinstance(used_raw, (int, float)) else None
            summary = {
                "reachable": True,
                "active_runs": int(data.get("active_runs") or 0),
                "pr_ready_count": int(tickets_by_status.get("pr_ready") or 0),
                "kill_switch": bool(settings.get("kill_switch")),
                "minutes_used": minutes_used,
            }
    except Exception:  # noqa: BLE001 - degradación limpia si :8007 no responde
        summary = _degraded_overview()

    _OVERVIEW_CACHE["summary"] = (now + OVERVIEW_TTL, summary)
    return dict(summary)


async def fetch_dev_factory_tickets(limit: int = 15) -> tuple[bool, list[dict[str, Any]]]:
    """Obtiene los tickets recientes de Dev Factory para GET /api/nexus/activity."""
    url = f"{_dev_factory_url()}/api/tickets"
    try:
        async with httpx.AsyncClient(
            timeout=OVERVIEW_TIMEOUT,
            verify=False,
            follow_redirects=True,
        ) as client:
            resp = await client.get(url, headers=_corp_headers())
        if resp.status_code != 200:
            return False, []
        data = _as_dict(resp.json())
        tickets = data.get("tickets")
        if not isinstance(tickets, list):
            return True, []
        valid = [t for t in tickets if isinstance(t, dict)]
        return True, valid[:limit]
    except Exception:  # noqa: BLE001 - degradación limpia
        return False, []


async def _proxy_rest(
    method: str,
    upstream_path: str,
    request: Request,
    *,
    invalidate_on_success: bool = False,
    timeout: httpx.Timeout | None = None,
) -> Response:
    url = f"{_dev_factory_url()}{upstream_path}"
    headers = _corp_headers()
    params = dict(request.query_params) if request.query_params else None

    body_bytes: bytes | None = None
    if method in ("POST", "PUT", "PATCH"):
        raw = await request.body()
        if raw:
            body_bytes = raw
            content_type = request.headers.get("content-type")
            headers["Content-Type"] = content_type or "application/json"

    try:
        async with httpx.AsyncClient(
            timeout=timeout or REST_TIMEOUT,
            verify=False,
            follow_redirects=True,
        ) as client:
            upstream = await client.request(
                method,
                url,
                params=params,
                content=body_bytes,
                headers=headers,
            )
    except httpx.TimeoutException:
        return JSONResponse(
            status_code=503,
            content={
                "ok": False,
                "reachable": False,
                "detail": "Dev Factory no respondió a tiempo",
            },
        )
    except httpx.HTTPError:
        return JSONResponse(
            status_code=503,
            content={
                "ok": False,
                "reachable": False,
                "detail": "Dev Factory no disponible",
            },
        )

    if invalidate_on_success and 200 <= upstream.status_code < 300:
        invalidate_dev_factory_cache()
        try:
            from .control_plane import invalidate_cache as invalidate_cp_cache

            invalidate_cp_cache()
        except Exception:  # noqa: BLE001
            pass

    media_type = upstream.headers.get("content-type", "application/json")
    if "application/json" in media_type:
        try:
            return JSONResponse(status_code=upstream.status_code, content=upstream.json())
        except ValueError:
            pass
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        media_type=media_type,
    )


@router.get("/stats")
async def dev_stats(request: Request) -> Response:
    return await _proxy_rest("GET", "/api/stats", request)


@router.post("/kill-switch")
async def dev_kill_switch(request: Request) -> Response:
    return await _proxy_rest("POST", "/api/kill-switch", request, invalidate_on_success=True)


@router.get("/projects")
async def dev_list_projects(request: Request) -> Response:
    return await _proxy_rest("GET", "/api/projects", request)


@router.post("/projects")
async def dev_create_project(request: Request) -> Response:
    return await _proxy_rest("POST", "/api/projects", request, invalidate_on_success=True)


@router.patch("/projects/{slug}")
async def dev_update_project(slug: str, request: Request) -> Response:
    return await _proxy_rest(
        "PATCH",
        f"/api/projects/{slug}",
        request,
        invalidate_on_success=True,
    )


@router.post("/projects/{slug}/sync-roadmap")
async def dev_sync_roadmap(slug: str, request: Request) -> Response:
    return await _proxy_rest(
        "POST",
        f"/api/projects/{slug}/sync-roadmap",
        request,
        invalidate_on_success=True,
        timeout=ROADMAP_TIMEOUT,
    )


@router.get("/tickets")
async def dev_list_tickets(request: Request) -> Response:
    return await _proxy_rest("GET", "/api/tickets", request)


@router.post("/tickets")
async def dev_create_ticket(request: Request) -> Response:
    return await _proxy_rest("POST", "/api/tickets", request, invalidate_on_success=True)


@router.get("/tickets/{ticket_id}")
async def dev_get_ticket(ticket_id: int, request: Request) -> Response:
    return await _proxy_rest("GET", f"/api/tickets/{ticket_id}", request)


@router.post("/tickets/{ticket_id}/dispatch")
async def dev_dispatch_ticket(ticket_id: int, request: Request) -> Response:
    return await _proxy_rest(
        "POST",
        f"/api/tickets/{ticket_id}/dispatch",
        request,
        invalidate_on_success=True,
    )


@router.post("/tickets/{ticket_id}/feedback")
async def dev_feedback_ticket(ticket_id: int, request: Request) -> Response:
    return await _proxy_rest(
        "POST",
        f"/api/tickets/{ticket_id}/feedback",
        request,
        invalidate_on_success=True,
    )


@router.post("/tickets/{ticket_id}/merge")
async def dev_merge_ticket(ticket_id: int, request: Request) -> Response:
    return await _proxy_rest(
        "POST",
        f"/api/tickets/{ticket_id}/merge",
        request,
        invalidate_on_success=True,
    )


@router.post("/tickets/{ticket_id}/cancel")
async def dev_cancel_ticket(ticket_id: int, request: Request) -> Response:
    return await _proxy_rest(
        "POST",
        f"/api/tickets/{ticket_id}/cancel",
        request,
        invalidate_on_success=True,
    )


@router.get("/tickets/{ticket_id}/stream")
async def dev_stream_ticket(ticket_id: int, request: Request) -> StreamingResponse:
    """Relay SSE en vivo desde Dev Factory sin timeout de lectura y con cierre limpio."""
    url = f"{_dev_factory_url()}/api/tickets/{ticket_id}/stream"
    headers = _corp_headers(accept="text/event-stream")
    headers["Cache-Control"] = "no-cache"

    async def event_stream() -> AsyncIterator[bytes]:
        try:
            async with httpx.AsyncClient(
                timeout=SSE_TIMEOUT,
                verify=False,
                follow_redirects=True,
            ) as client:
                async with client.stream("GET", url, headers=headers) as upstream:
                    if upstream.status_code != 200:
                        payload = json.dumps(
                            {
                                "reachable": True,
                                "status_code": upstream.status_code,
                                "detail": f"Dev Factory devolvió HTTP {upstream.status_code}",
                            }
                        )
                        yield f"event: error\ndata: {payload}\n\n".encode("utf-8")
                        return
                    async for chunk in upstream.aiter_bytes():
                        if await request.is_disconnected():
                            break
                        if chunk:
                            yield chunk
        except asyncio.CancelledError:
            return
        except httpx.HTTPError:
            payload = json.dumps(
                {
                    "reachable": False,
                    "detail": "Dev Factory no disponible",
                }
            )
            yield f"event: error\ndata: {payload}\n\n".encode("utf-8")

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
