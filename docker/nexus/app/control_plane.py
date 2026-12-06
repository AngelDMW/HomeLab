"""Plano de control interactivo para HomeLab Nexus v2.

Agrega telemetría del clúster (Sentinel AI + HomeLab Corp) con httpx asíncrono,
timeouts cortos (2.5 s) y caché TTL en memoria (5-10 s) para mantener el panel
instantáneo y por debajo de 192 MiB de RAM. Todas las acciones mutables están
restringidas a listas blancas estrictas y ningún token sale jamás del proceso.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from .dev_factory import fetch_dev_factory_tickets, get_dev_factory_overview_summary

SENTINEL_URL = os.environ.get("SENTINEL_URL", "http://192.168.1.3:9090").rstrip("/")
CORP_API_URL = os.environ.get("CORP_API_URL", "http://192.168.1.4:8006").rstrip("/")
DIRECTOR_URL = os.environ.get(
    "CORP_DIRECTOR_URL", "http://192.168.1.4:5678/webhook/director"
).rstrip("/")

READ_TIMEOUT = httpx.Timeout(2.5, connect=2.0)
ACTION_TIMEOUT = httpx.Timeout(30.0, connect=2.5)

OVERVIEW_TTL = 6.0
ACTIVITY_TTL = 8.0
SENTINEL_STATE_TTL = 5.0

DOCKER_SOCK = "/var/run/docker.sock"

# Lista blanca oficial de servicios gestionables en Nodo 1.
NODE1_SERVICES: frozenset[str] = frozenset({
    "jellyfin", "jellyseerr", "seerr-theme", "qbittorrent", "radarr", "sonarr",
    "bazarr", "prowlarr", "flaresolverr", "nextcloud", "pihole", "unbound",
    "crowdsec", "threadfin", "homelab-sentinel", "homelab-nexus",
    "immich-server", "immich-postgres", "immich-redis",
})

ALLOWED_ACTIONS: frozenset[str] = frozenset({
    "sentinel_audit",
    "backup_321",
    "clean_cache",
    "apply_proposal",
    "gitops_prompt",
    "director_prompt",
})

_CACHE: dict[str, tuple[float, Any]] = {}


def _corp_token() -> str:
    return os.environ.get("CORP_INTERNAL_TOKEN", "").strip()


def _sentinel_token() -> str:
    return (
        os.environ.get("SENTINEL_CORP_TOKEN", "").strip()
        or os.environ.get("CORP_ACTION_TOKEN", "").strip()
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _cache_get(key: str) -> Any | None:
    entry = _CACHE.get(key)
    if not entry:
        return None
    expires_at, payload = entry
    if time.monotonic() < expires_at:
        return payload
    _CACHE.pop(key, None)
    return None


def _cache_set(key: str, payload: Any, ttl: float) -> None:
    _CACHE[key] = (time.monotonic() + ttl, payload)


def invalidate_cache() -> None:
    _CACHE.clear()


def _short(text: Any, limit: int = 220) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _format_uptime(seconds: float | None) -> str | None:
    if seconds is None or seconds < 0:
        return None
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return " ".join(parts)


def _host_uptime_seconds() -> float | None:
    """Lee /proc/uptime del kernel compartido de Nodo 1 (solo lectura)."""
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as fh:
            raw = fh.read().strip().split()[0]
        return round(float(raw), 1)
    except Exception:
        return None


def _to_iso_ts(value: Any) -> tuple[float, str]:
    """Normaliza timestamps Unix o ISO-8601 a (epoch_utc, iso_str)."""
    if isinstance(value, (int, float)) and value > 0:
        dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
        return float(value), dt.isoformat(timespec="seconds")
    text = str(value or "").strip()
    if not text:
        return 0.0, ""
    try:
        num = float(text)
        if num > 1_000_000_000:
            dt = datetime.fromtimestamp(num, tz=timezone.utc)
            return num, dt.isoformat(timespec="seconds")
    except ValueError:
        pass
    try:
        normalized = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt.timestamp(), dt.isoformat(timespec="seconds")
    except ValueError:
        return 0.0, text


def _probe_ok(probe: Any) -> bool:
    if not isinstance(probe, dict):
        return False
    status = probe.get("status")
    if status is not None:
        return str(status).lower() == "ok"
    if "ok" in probe:
        return probe.get("ok") is True
    return True


async def _get_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    try:
        resp = await client.get(url, params=params, headers=headers)
        if 200 <= resp.status_code < 400:
            data = resp.json()
            return {"ok": True, "status": resp.status_code, "data": data}
        return {"ok": False, "status": resp.status_code, "error": f"http_{resp.status_code}"}
    except httpx.TimeoutException:
        return {"ok": False, "error": "timeout"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": type(exc).__name__}


async def _post_json(
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout = ACTION_TIMEOUT,
) -> dict[str, Any]:
    req_headers = {"User-Agent": "HomeLab-Nexus/2.0"}
    if headers:
        req_headers.update(headers)
    try:
        async with httpx.AsyncClient(
            timeout=timeout, verify=False, follow_redirects=True, headers=req_headers
        ) as client:
            resp = await client.post(url, json=payload if payload is not None else {})
        body: Any
        try:
            body = resp.json()
        except Exception:
            body = {"raw": _short(resp.text, 800)}
        return {
            "ok": 200 <= resp.status_code < 400,
            "status_code": resp.status_code,
            "data": body,
        }
    except httpx.TimeoutException:
        return {"ok": False, "status_code": 504, "error": "timeout"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status_code": 502, "error": type(exc).__name__}


async def _fetch_sentinel_state(
    client: httpx.AsyncClient, *, force_refresh: bool = False
) -> dict[str, Any]:
    if not force_refresh:
        cached = _cache_get("sentinel_state")
        if cached is not None:
            return cached
    res = await _get_json(client, f"{SENTINEL_URL}/api/state")
    if res.get("ok"):
        _cache_set("sentinel_state", res, SENTINEL_STATE_TTL)
    return res


def _corp_headers() -> dict[str, str]:
    headers = {"User-Agent": "HomeLab-Nexus/2.0"}
    tok = _corp_token()
    if tok:
        headers["X-Corp-Token"] = tok
    return headers


def _sentinel_headers() -> dict[str, str]:
    headers = {"User-Agent": "HomeLab-Nexus/2.0"}
    tok = _sentinel_token()
    if tok:
        headers["X-Corp-Token"] = tok
    return headers


async def get_overview(*, force_refresh: bool = False) -> dict[str, Any]:
    """GET /api/nexus/overview — Pulso unificado del clúster."""
    if not force_refresh:
        cached = _cache_get("overview")
        if cached is not None:
            return {**cached, "cached": True}

    corp_hdrs = _corp_headers()
    async with httpx.AsyncClient(
        timeout=READ_TIMEOUT,
        verify=False,
        follow_redirects=True,
        headers={"User-Agent": "HomeLab-Nexus/2.0"},
    ) as client:
        sentinel_res, backup_res, proposals_res, commits_res, dev_factory_summary = await asyncio.gather(
            _fetch_sentinel_state(client, force_refresh=force_refresh),
            _get_json(client, f"{CORP_API_URL}/api/tools/backup/history", params={"limit": 5}, headers=corp_hdrs),
            _get_json(client, f"{CORP_API_URL}/api/ledger/proposals", params={"limit": 20}, headers=corp_hdrs),
            _get_json(client, f"{CORP_API_URL}/api/tools/repo/history", params={"limit": 5}, headers=corp_hdrs),
            get_dev_factory_overview_summary(force_refresh=force_refresh),
        )

    sentinel_ok = bool(sentinel_res.get("ok"))
    s_data = _as_dict(sentinel_res.get("data")) if sentinel_ok else {}
    twin = _as_dict(s_data.get("twin"))
    nodes_raw = _as_dict(twin.get("nodes"))
    host = _as_dict(nodes_raw.get("host"))
    node2 = _as_dict(nodes_raw.get("node2"))
    node2_metrics = _as_dict(node2.get("metrics"))
    node3 = _as_dict(nodes_raw.get("node3"))
    node4 = _as_dict(nodes_raw.get("node4"))
    docker_containers = _as_list(_as_dict(twin.get("docker")).get("containers"))
    probes = _as_dict(s_data.get("probes"))
    anomalies_raw = _as_list(s_data.get("anomalies"))

    # --- Nodo 1 ---
    uptime_s = _host_uptime_seconds()
    host_ram = _as_dict(host.get("ram"))
    host_ssd = _as_dict(host.get("ssd"))
    containers_running = sum(1 for c in docker_containers if isinstance(c, dict) and c.get("running"))

    node1_summary = {
        "name": host.get("name") or "OptiPlex 5040 (Nodo 1)",
        "ip": host.get("ip") or "192.168.1.3",
        "up": bool(host.get("up", sentinel_ok)),
        "latency_ms": host.get("latency_ms"),
        "cpu_temp_c": host.get("cpu_temp_c"),
        "uptime_seconds": uptime_s,
        "uptime_human": _format_uptime(uptime_s),
        "ram": {
            "used_mb": host_ram.get("used_mb"),
            "total_mb": host_ram.get("total_mb"),
            "available_mb": host_ram.get("available_mb"),
            "used_pct": host_ram.get("used_pct"),
        },
        "ssd": {
            "mount": host_ssd.get("mount") or "/dev/sda1 (/)",
            "used_gb": host_ssd.get("used_gb"),
            "total_gb": host_ssd.get("total_gb"),
            "free_gb": host_ssd.get("free_gb"),
            "used_pct": host_ssd.get("used_pct"),
            "alert_92": bool(host_ssd.get("alert_92")),
            "critical_95": bool(host_ssd.get("critical_95")),
        },
        "containers_running": containers_running,
        "containers_total": len(docker_containers),
    }

    # --- Nodo 2 ---
    n2_probe = _as_dict(probes.get("node2_metrics"))
    n2_ram = _as_dict(node2_metrics.get("ram") or n2_probe.get("ram"))
    n2_storage = _as_dict(node2_metrics.get("storage") or n2_probe.get("storage"))
    node2_summary = {
        "name": node2.get("name") or "homelab-node2 (Nodo 2)",
        "ip": node2.get("ip") or "192.168.1.4",
        "up": bool(node2.get("up")),
        "online": bool(node2_metrics.get("online", n2_probe.get("online", node2.get("up")))),
        "ssh_ok": bool(node2_metrics.get("ssh_ok", n2_probe.get("ssh_ok"))),
        "latency_ms": node2.get("latency_ms"),
        "ram": {
            "used_mb": n2_ram.get("used_mb"),
            "total_mb": n2_ram.get("total_mb"),
            "available_mb": n2_ram.get("available_mb"),
            "used_pct": n2_ram.get("used_pct"),
        },
        "storage": {
            "path": n2_storage.get("path") or "/mnt/storage",
            "used_gb": n2_storage.get("used_gb"),
            "total_gb": n2_storage.get("total_gb"),
            "free_gb": n2_storage.get("free_gb"),
            "used_pct": n2_storage.get("used_pct"),
        },
    }

    # --- Nodo 3 (homelab-node3 · Oracle Cloud ARM64) ---
    node3_ram = _as_dict(node3.get("ram"))
    node3_disk = _as_dict(node3.get("disk"))
    node3_summary = {
        "name": node3.get("name") or "homelab-node3 (Nodo 3)",
        "ip": node3.get("ip") or "100.90.122.124",
        "up": bool(node3.get("up")),
        "online": bool(node3.get("up")),
        "latency_ms": node3.get("latency_ms"),
        "status": node3.get("status") or "unknown",
        "portainer_ok": bool(node3.get("portainer_ok")),
        "ram": {
            "used_mb": node3_ram.get("used_mb"),
            "total_mb": node3_ram.get("total_mb"),
            "available_mb": node3_ram.get("available_mb"),
            "used_pct": node3_ram.get("used_pct"),
        },
        "disk": {
            "path": node3_disk.get("path") or "/",
            "used_gb": node3_disk.get("used_gb"),
            "total_gb": node3_disk.get("total_gb"),
            "free_gb": node3_disk.get("free_gb"),
            "used_pct": node3_disk.get("used_pct"),
        },
    }

    # --- Nodo 4 (homelab-node4 · OCI-Micro) ---
    node4_ram = _as_dict(node4.get("ram"))
    node4_disk = _as_dict(node4.get("disk"))
    node4_summary = {
        "name": node4.get("name") or "homelab-node4 (Nodo 4)",
        "ip": node4.get("ip") or "100.72.143.97",
        "up": bool(node4.get("up")),
        "online": bool(node4.get("up")),
        "latency_ms": node4.get("latency_ms"),
        "status": node4.get("status") or "unknown",
        "portainer_ok": bool(node4.get("portainer_ok")),
        "ram": {
            "used_mb": node4_ram.get("used_mb"),
            "total_mb": node4_ram.get("total_mb"),
            "available_mb": node4_ram.get("available_mb"),
            "used_pct": node4_ram.get("used_pct"),
        },
        "disk": {
            "path": node4_disk.get("path") or "/",
            "used_gb": node4_disk.get("used_gb"),
            "total_gb": node4_disk.get("total_gb"),
            "free_gb": node4_disk.get("free_gb"),
            "used_pct": node4_disk.get("used_pct"),
        },
    }

    # --- NFSv4 (/mnt/node2-storage) ---
    nfs_probe = _as_dict(probes.get("nfs_node2_storage"))
    nfs_summary = {
        "path": nfs_probe.get("path") or "/mnt/node2-storage",
        "mounted": bool(nfs_probe.get("mounted")),
        "accessible": bool(nfs_probe.get("accessible")),
        "mount_type": nfs_probe.get("mount_type") or "nfs4",
        "status": nfs_probe.get("status") or ("ok" if nfs_probe.get("ok") else "unknown"),
        "ok": bool(nfs_probe.get("ok", nfs_probe.get("mounted"))),
    }

    # --- Seguridad y Red ---
    probes_total = len(probes)
    probes_ok = sum(1 for p in probes.values() if _probe_ok(p))
    degraded_probes = [
        {
            "id": key,
            "name": _as_dict(val).get("name") or key,
            "status": _as_dict(val).get("status") or "degraded",
            "error": _as_dict(val).get("error"),
        }
        for key, val in probes.items()
        if not _probe_ok(val)
    ]
    anomalies = [
        {
            "component": _as_dict(a).get("component"),
            "severity": _as_dict(a).get("severity"),
            "summary": _short(_as_dict(a).get("summary"), 180),
        }
        for a in anomalies_raw[:10]
        if isinstance(a, dict)
    ]

    pihole_probe = _as_dict(probes.get("pihole"))
    unbound_probe = _as_dict(probes.get("unbound_dnssec"))
    crowdsec_probe = _as_dict(probes.get("crowdsec_ips"))

    security_summary = {
        "probes": {
            "ok": probes_ok,
            "total": probes_total,
            "degraded": degraded_probes,
            "anomalies_count": len(anomalies_raw),
            "anomalies": anomalies,
        },
        "pihole": {
            "status": pihole_probe.get("status") or "unknown",
            "filtering_active": bool(pihole_probe.get("filtering_active")),
            "resolve_ok": bool(pihole_probe.get("resolve_ok")),
            "resolve_latency_ms": pihole_probe.get("resolve_latency_ms"),
            "blocked_test_ok": bool(_as_dict(pihole_probe.get("blocked_test")).get("ok")),
        },
        "unbound_dnssec": {
            "status": unbound_probe.get("status") or "unknown",
            "dnssec_ok": bool(unbound_probe.get("dnssec_ok")),
            "resolve_ok": bool(unbound_probe.get("resolve_ok")),
        },
        "crowdsec": {
            "status": crowdsec_probe.get("status") or "unknown",
            "engine_active": bool(crowdsec_probe.get("engine_active")),
            "lapi_ok": bool(crowdsec_probe.get("lapi_ok")),
            "bouncer_ok": bool(crowdsec_probe.get("bouncer_ok")),
            "decisions_active": crowdsec_probe.get("decisions", 0),
            "alerts": crowdsec_probe.get("alerts", 0),
            "whitelist_loaded": bool(crowdsec_probe.get("whitelist_loaded")),
        },
    }

    # --- HomeLab Corp ---
    corp_reachable = any(r.get("ok") for r in (backup_res, proposals_res, commits_res))

    backups = _as_list(_as_dict(backup_res.get("data")).get("backups")) if backup_res.get("ok") else []
    verified_backups = [
        b for b in backups
        if isinstance(b, dict) and str(b.get("integrity") or "").lower() == "verified"
    ]
    latest_b = verified_backups[0] if verified_backups else (backups[0] if backups and isinstance(backups[0], dict) else None)
    last_backup = None
    if latest_b:
        bytes_total = latest_b.get("bytes_total")
        size_mb = round(float(bytes_total) / 1_048_576, 1) if isinstance(bytes_total, (int, float)) else None
        last_backup = {
            "name": latest_b.get("name"),
            "bytes_total": bytes_total,
            "size_mb": size_mb,
            "created_at": latest_b.get("created_at") or latest_b.get("ts"),
            "integrity": latest_b.get("integrity"),
        }

    proposals = _as_list(_as_dict(proposals_res.get("data")).get("proposals")) if proposals_res.get("ok") else []
    pending_proposals = [
        {
            "id": p.get("id"),
            "title": _short(p.get("title"), 120),
            "action": p.get("action"),
            "created_at": p.get("created_at"),
        }
        for p in proposals
        if isinstance(p, dict) and str(p.get("status") or "").lower() == "pending"
    ]

    commits_raw = _as_list(_as_dict(commits_res.get("data")).get("changes")) if commits_res.get("ok") else []
    recent_commits = [
        {
            "id": c.get("id"),
            "commit_hash": c.get("commit_hash"),
            "summary": _short(c.get("summary"), 140),
            "status": c.get("status"),
            "requested_by": c.get("requested_by"),
            "rollback": bool(c.get("rollback")),
            "created_at": c.get("created_at"),
        }
        for c in commits_raw[:5]
        if isinstance(c, dict)
    ]

    result = {
        "ok": True,
        "generated_at": _now_iso(),
        "cached": False,
        "nodes": {
            "node1": node1_summary,
            "node2": node2_summary,
            "node3": node3_summary,
            "node4": node4_summary,
            "nfs": nfs_summary,
        },
        "security": security_summary,
        "corp": {
            "reachable": corp_reachable,
            "last_backup": last_backup,
            "pending_proposals_count": len(pending_proposals),
            "pending_proposals": pending_proposals[:10],
            "recent_commits": recent_commits,
        },
        "dev_factory": dev_factory_summary,
        "sources": {
            "sentinel": sentinel_ok,
            "corp_api": corp_reachable,
            "dev_factory": bool(dev_factory_summary.get("reachable")),
        },
    }
    _cache_set("overview", result, OVERVIEW_TTL)
    return result


def validate_node1_service(service: str) -> str:
    clean = (service or "").strip()
    if clean not in NODE1_SERVICES:
        raise ValueError(f"Servicio no permitido en lista blanca NODE1_SERVICES: {clean or '(vacío)'}")
    return clean


def _strip_docker_mux(raw: bytes) -> list[str]:
    """Decodifica stream multiplexado de Docker Engine (cabecera de 8 bytes)."""
    lines: list[str] = []
    idx = 0
    total = len(raw)
    if total >= 8 and raw[0] in (0, 1, 2) and raw[1:4] == b"\x00\x00\x00":
        chunks: list[bytes] = []
        while idx + 8 <= total:
            size = int.from_bytes(raw[idx + 4 : idx + 8], "big")
            idx += 8
            chunks.append(raw[idx : idx + size])
            idx += size
        text = b"".join(chunks).decode("utf-8", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")
    ansi = re.compile(r"\x1b\[[0-9;]*m")
    for line in text.splitlines():
        cleaned = ansi.sub("", line).rstrip()
        if cleaned:
            lines.append(cleaned)
    return lines


async def get_service_logs(service: str, tail: int = 60) -> dict[str, Any]:
    """GET /api/nexus/ops/logs/{service} — Últimas 60 líneas o telemetría Sentinel."""
    svc = validate_node1_service(service)
    tail = max(1, min(int(tail), 60))

    # Si docker.sock ya estuviera montado en modo controlado, leer directo.
    if os.path.exists(DOCKER_SOCK):
        try:
            transport = httpx.AsyncHTTPTransport(uds=DOCKER_SOCK)
            async with httpx.AsyncClient(transport=transport, timeout=READ_TIMEOUT) as client:
                resp = await client.get(
                    f"http://docker/containers/{svc}/logs",
                    params={"stdout": 1, "stderr": 1, "tail": tail, "timestamps": 1},
                )
            if resp.status_code == 200:
                lines = _strip_docker_mux(resp.content)[-tail:]
                return {
                    "ok": True,
                    "service": svc,
                    "source": "docker_socket",
                    "count": len(lines),
                    "lines": lines,
                    "generated_at": _now_iso(),
                }
        except Exception:
            pass

    # Método por defecto sin escalar privilegios: delegar a Sentinel AI.
    inspect_task = None
    if _sentinel_token():
        inspect_task = _post_json(
            f"{SENTINEL_URL}/api/corp/action",
            {"action": "inspect_service", "params": {"service": svc}},
            headers=_sentinel_headers(),
            timeout=httpx.Timeout(6.0, connect=2.0),
        )

    async with httpx.AsyncClient(
        timeout=READ_TIMEOUT,
        verify=False,
        follow_redirects=True,
        headers={"User-Agent": "HomeLab-Nexus/2.0"},
    ) as client:
        if inspect_task is not None:
            sentinel_res, inspect_res = await asyncio.gather(
                _fetch_sentinel_state(client),
                inspect_task,
            )
        else:
            sentinel_res = await _fetch_sentinel_state(client)
            inspect_res = {"ok": False, "error": "sentinel_token_not_configured"}

    s_data = _as_dict(sentinel_res.get("data")) if sentinel_res.get("ok") else {}
    containers = _as_list(_as_dict(_as_dict(s_data.get("twin")).get("docker")).get("containers"))
    container = next(
        (c for c in containers if isinstance(c, dict) and c.get("name") == svc),
        None,
    )

    lines: list[str] = []
    inspect_detail = _as_dict(_as_dict(inspect_res.get("data")).get("detail")) if inspect_res.get("ok") else {}

    if inspect_detail.get("ok"):
        lines.append(
            f"[inspect] {svc} status={inspect_detail.get('status')} "
            f"health={inspect_detail.get('health')} image={inspect_detail.get('image')}"
        )
    elif container:
        lines.append(
            f"[container] {svc} status={container.get('status')} "
            f"health={container.get('health') or 'none'} restarts={container.get('restart_count', 0)} "
            f"started_at={container.get('started_at')}"
        )

    # Extraer incidencias de logs detectadas por Sentinel para este servicio.
    clogs = _as_dict(_as_dict(s_data.get("probes")).get("containers_logs"))
    for bucket in ("issues", "summaries"):
        for entry in _as_list(clogs.get(bucket)):
            if isinstance(entry, dict):
                target = str(entry.get("container") or entry.get("service") or entry.get("name") or "")
                if target == svc or svc in target:
                    msg = entry.get("line") or entry.get("summary") or entry.get("message") or json.dumps(entry, ensure_ascii=False)
                    lines.append(f"[log:{bucket}] {_short(msg, 300)}")
            elif isinstance(entry, str) and svc in entry:
                lines.append(f"[log:{bucket}] {_short(entry, 300)}")

    # Extraer incidentes y reparaciones recientes de Sentinel relacionadas al servicio.
    svc_lower = svc.lower()
    for inc in _as_list(s_data.get("incidents")):
        if not isinstance(inc, dict):
            continue
        comp = str(inc.get("component") or "").lower()
        if comp == svc_lower or svc_lower in comp or comp in svc_lower:
            _, iso = _to_iso_ts(inc.get("ts"))
            lines.append(
                f"{iso} [incident:{inc.get('severity', 'info')}] {_short(inc.get('summary'), 240)}"
            )

    for rep in _as_list(s_data.get("repairs")):
        if not isinstance(rep, dict):
            continue
        comp = str(rep.get("component") or "").lower()
        if comp == svc_lower or svc_lower in comp or comp in svc_lower:
            _, iso = _to_iso_ts(rep.get("ts"))
            lines.append(
                f"{iso} [repair:{rep.get('status', 'unknown')}] {rep.get('action')}: {_short(rep.get('diagnosis') or rep.get('details'), 220)}"
            )

    lines = lines[:tail]
    return {
        "ok": bool(sentinel_res.get("ok") or inspect_res.get("ok")),
        "service": svc,
        "source": "sentinel",
        "inspect": inspect_detail if inspect_detail else None,
        "container": {
            "status": container.get("status"),
            "running": container.get("running"),
            "health": container.get("health"),
            "restarting": container.get("restarting"),
            "restart_count": container.get("restart_count"),
            "started_at": container.get("started_at"),
            "image": container.get("image"),
        } if container else None,
        "count": len(lines),
        "lines": lines,
        "generated_at": _now_iso(),
    }


async def restart_service(service: str) -> dict[str, Any]:
    """POST /api/nexus/ops/restart/{service} — Reinicio seguro vía Sentinel."""
    svc = validate_node1_service(service)
    if not _sentinel_token():
        return {
            "ok": False,
            "service": svc,
            "error": "SENTINEL_CORP_TOKEN no configurado en el entorno de Nexus",
        }
    res = await _post_json(
        f"{SENTINEL_URL}/api/corp/action",
        {"action": "restart_container", "params": {"service": svc}},
        headers=_sentinel_headers(),
        timeout=httpx.Timeout(60.0, connect=2.5),
    )
    invalidate_cache()
    data = _as_dict(res.get("data"))
    return {
        "ok": bool(res.get("ok") and data.get("ok", True)),
        "service": svc,
        "action": "restart_container",
        "status_code": res.get("status_code"),
        "detail": data.get("detail") if "detail" in data else data,
        "ts": data.get("ts") or _now_iso(),
    }


async def execute_action(
    action: str,
    *,
    proposal_id: int | None = None,
    prompt: str | None = None,
    threshold: int | None = None,
) -> dict[str, Any]:
    """POST /api/nexus/ops/action — Acciones reales en 1 clic con lista blanca."""
    act = (action or "").strip()
    if act not in ALLOWED_ACTIONS:
        raise ValueError(f"Acción no permitida: {act or '(vacía)'}")

    if act == "sentinel_audit":
        res = await _post_json(
            f"{SENTINEL_URL}/api/audit",
            {},
            timeout=httpx.Timeout(30.0, connect=2.5),
        )
        invalidate_cache()
        data = res.get("data")
        summary = None
        if isinstance(data, dict):
            summary = data.get("summary") or data.get("diagnosis") or data.get("report")
        return {
            "ok": bool(res.get("ok")),
            "action": act,
            "status_code": res.get("status_code"),
            "summary": _short(summary, 500) if summary else None,
            "detail": data,
            "ts": _now_iso(),
        }

    if act == "backup_321":
        res = await _post_json(
            f"{CORP_API_URL}/api/tools/backup",
            {"dry_run": False, "requested_by": "nexus_ui"},
            headers=_corp_headers(),
            timeout=httpx.Timeout(60.0, connect=2.5),
        )
        invalidate_cache()
        return {
            "ok": bool(res.get("ok")),
            "action": act,
            "status_code": res.get("status_code"),
            "detail": res.get("data") if "data" in res else {"error": res.get("error")},
            "ts": _now_iso(),
        }

    if act == "clean_cache":
        if not _sentinel_token():
            return {
                "ok": False,
                "action": act,
                "error": "SENTINEL_CORP_TOKEN no configurado en el entorno de Nexus",
                "ts": _now_iso(),
            }
        params: dict[str, Any] = {}
        if threshold is not None:
            params["threshold"] = int(threshold)
        res = await _post_json(
            f"{SENTINEL_URL}/api/corp/action",
            {"action": "clean_build_cache", "params": params},
            headers=_sentinel_headers(),
            timeout=httpx.Timeout(60.0, connect=2.5),
        )
        invalidate_cache()
        data = _as_dict(res.get("data"))
        return {
            "ok": bool(res.get("ok") and data.get("ok", True)),
            "action": act,
            "status_code": res.get("status_code"),
            "detail": data.get("detail") if "detail" in data else data,
            "ts": data.get("ts") or _now_iso(),
        }

    if act == "apply_proposal":
        if proposal_id is None or int(proposal_id) <= 0:
            raise ValueError("Se requiere proposal_id entero positivo para apply_proposal")
        pid = int(proposal_id)
        res = await _post_json(
            f"{CORP_API_URL}/api/ledger/proposal/{pid}/apply",
            {"decided_by": "nexus_ui"},
            headers=_corp_headers(),
            timeout=httpx.Timeout(20.0, connect=2.5),
        )
        invalidate_cache()
        return {
            "ok": bool(res.get("ok")),
            "action": act,
            "proposal_id": pid,
            "status_code": res.get("status_code"),
            "detail": res.get("data") if "data" in res else {"error": res.get("error")},
            "ts": _now_iso(),
        }

    if act == "gitops_prompt":
        directive = (prompt or "").strip()
        if not directive:
            raise ValueError("Se requiere 'prompt' no vacío para gitops_prompt")
        res = await _post_json(
            DIRECTOR_URL,
            {
                "mode": "code_change",
                "directive": directive,
                "prompt": directive,
                "notify": False,
                "requested_by": "nexus_ui",
            },
            timeout=httpx.Timeout(45.0, connect=2.5),
        )
        invalidate_cache()
        data = res.get("data")
        commit_hash = None
        if isinstance(data, dict):
            commit_hash = (
                data.get("commit_hash")
                or data.get("commit")
                or _as_dict(data.get("git")).get("commit_hash")
                or _as_dict(data.get("result")).get("commit_hash")
            )
        return {
            "ok": bool(res.get("ok")),
            "action": act,
            "status_code": res.get("status_code"),
            "commit_hash": commit_hash,
            "result": data if data is not None else {"error": res.get("error")},
            "ts": _now_iso(),
        }

    if act == "director_prompt":
        directive = (prompt or "").strip()
        if not directive:
            raise ValueError("Se requiere 'prompt' no vacío para director_prompt")
        res = await _post_json(
            DIRECTOR_URL,
            {
                "mode": "consult",
                "directive": directive,
                "prompt": directive,
                "notify": False,
                "requested_by": "nexus_ui",
            },
            timeout=httpx.Timeout(45.0, connect=2.5),
        )
        invalidate_cache()
        data = res.get("data")
        return {
            "ok": bool(res.get("ok")),
            "action": act,
            "status_code": res.get("status_code"),
            "result": data if data is not None else {"error": res.get("error")},
            "ts": _now_iso(),
        }

    raise ValueError(f"Acción no soportada: {act}")


async def get_activity(limit: int = 40, *, force_refresh: bool = False) -> dict[str, Any]:
    """GET /api/nexus/activity — Línea de tiempo unificada cronológica."""
    limit = max(1, min(int(limit), 100))
    cache_key = f"activity:{limit}"
    if not force_refresh:
        cached = _cache_get(cache_key)
        if cached is not None:
            return {**cached, "cached": True}

    corp_hdrs = _corp_headers()
    async with httpx.AsyncClient(
        timeout=READ_TIMEOUT,
        verify=False,
        follow_redirects=True,
        headers={"User-Agent": "HomeLab-Nexus/2.0"},
    ) as client:
        ledger_res, commits_res, backups_res, sentinel_res, dev_factory_res = await asyncio.gather(
            _get_json(client, f"{CORP_API_URL}/api/ledger/summary", params={"limit": 15}, headers=corp_hdrs),
            _get_json(client, f"{CORP_API_URL}/api/tools/repo/history", params={"limit": 12}, headers=corp_hdrs),
            _get_json(client, f"{CORP_API_URL}/api/tools/backup/history", params={"limit": 10}, headers=corp_hdrs),
            _fetch_sentinel_state(client, force_refresh=force_refresh),
            fetch_dev_factory_tickets(limit=15),
        )

    events: list[tuple[float, dict[str, Any]]] = []

    # 1) Tareas e informes de corp-tools-api
    if ledger_res.get("ok"):
        ldata = _as_dict(ledger_res.get("data"))
        for task in _as_list(ldata.get("tasks")):
            if not isinstance(task, dict):
                continue
            title = _short(task.get("title") or task.get("directive") or task.get("agent"), 140)
            summary = _short(task.get("summary") or task.get("result") or task.get("notes"), 220)
            if not title and not summary:
                continue
            epoch, iso = _to_iso_ts(task.get("updated_at") or task.get("created_at"))
            events.append((epoch, {
                "ts": iso,
                "category": "corp_task",
                "source": task.get("agent") or "HomeLab Corp",
                "title": title or "Tarea Corp",
                "summary": summary or title,
                "status": task.get("status") or "recorded",
                "meta": {"id": task.get("id")},
            }))

        for rep in _as_list(ldata.get("reports")):
            if not isinstance(rep, dict):
                continue
            agent = rep.get("agent") or "HomeLab Corp"
            summary = _short(rep.get("summary") or rep.get("findings") or rep.get("title"), 220)
            if not summary:
                continue
            epoch, iso = _to_iso_ts(rep.get("created_at") or rep.get("ts"))
            events.append((epoch, {
                "ts": iso,
                "category": "corp_report",
                "source": agent,
                "title": f"Informe {agent}",
                "summary": summary,
                "status": rep.get("status") or rep.get("severity") or "ok",
                "meta": {"id": rep.get("id"), "score": rep.get("qa_score")},
            }))

    # 2) Historial de git_changes
    if commits_res.get("ok"):
        for chg in _as_list(_as_dict(commits_res.get("data")).get("changes")):
            if not isinstance(chg, dict):
                continue
            summary = _short(chg.get("summary"), 220)
            commit_hash = chg.get("commit_hash") or ""
            if not summary and not commit_hash:
                continue
            epoch, iso = _to_iso_ts(chg.get("created_at"))
            events.append((epoch, {
                "ts": iso,
                "category": "git_change",
                "source": chg.get("requested_by") or "GitOps",
                "title": f"Commit {str(commit_hash)[:8]}" if commit_hash else "Cambio GitOps",
                "summary": summary or f"Commit {commit_hash}",
                "status": "rollback" if chg.get("rollback") else (chg.get("status") or "applied"),
                "meta": {
                    "commit_hash": commit_hash,
                    "files": _as_list(chg.get("files"))[:10],
                    "rollback": bool(chg.get("rollback")),
                },
            }))

    # 3) Respaldos 3-2-1
    if backups_res.get("ok"):
        for bkp in _as_list(_as_dict(backups_res.get("data")).get("backups")):
            if not isinstance(bkp, dict):
                continue
            name = str(bkp.get("name") or "").strip()
            if not name:
                continue
            bytes_total = bkp.get("bytes_total")
            size_txt = f"{float(bytes_total) / 1_048_576:.1f} MB" if isinstance(bytes_total, (int, float)) else "n/d"
            integrity = bkp.get("integrity") or "unknown"
            epoch, iso = _to_iso_ts(bkp.get("created_at") or bkp.get("ts"))
            events.append((epoch, {
                "ts": iso,
                "category": "backup_321",
                "source": "Agent-Backup",
                "title": f"Respaldo 3-2-1 · {name}",
                "summary": f"Integridad: {integrity} · Tamaño: {size_txt}",
                "status": integrity,
                "meta": {"name": name, "bytes_total": bytes_total},
            }))

    # 4) Reparaciones recientes de Sentinel AI
    if sentinel_res.get("ok"):
        s_data = _as_dict(sentinel_res.get("data"))
        for rep in _as_list(s_data.get("repairs"))[:20]:
            if not isinstance(rep, dict):
                continue
            comp = str(rep.get("component") or "").strip()
            action_name = str(rep.get("action") or "").strip()
            diag = _short(rep.get("diagnosis") or rep.get("details"), 220)
            if not comp and not action_name and not diag:
                continue
            epoch, iso = _to_iso_ts(rep.get("ts"))
            events.append((epoch, {
                "ts": iso,
                "category": "sentinel_repair",
                "source": "Sentinel AI",
                "title": f"{comp}: {action_name}" if comp and action_name else (comp or action_name or "Reparación Sentinel"),
                "summary": diag or f"Acción {action_name} ({rep.get('status', 'unknown')})",
                "status": rep.get("status") or "unknown",
                "meta": {"id": rep.get("id"), "component": comp, "tier": rep.get("tier")},
            }))

    # 5) Tickets y runs recientes de HomeLab Dev Factory
    dev_factory_ok, dev_tickets = dev_factory_res
    if dev_factory_ok:
        for t in dev_tickets:
            tid = t.get("id")
            title = _short(t.get("title"), 140)
            if tid is None and not title:
                continue
            project_slug = str(t.get("project_slug") or "dev-factory").strip()
            status = str(t.get("status") or "unknown").strip()
            pr_number = t.get("pr_number")
            pr_url = t.get("pr_url")
            attempts = t.get("attempts")
            parts = [f"Proyecto: {project_slug}", f"Estado: {status}"]
            if pr_number:
                parts.append(f"PR #{pr_number}")
            if isinstance(attempts, int) and attempts > 0:
                parts.append(f"Intentos: {attempts}")
            if t.get("last_error"):
                parts.append(_short(t.get("last_error"), 90))
            epoch, iso = _to_iso_ts(t.get("updated_at") or t.get("created_at"))
            events.append((epoch, {
                "ts": iso,
                "category": "dev_factory",
                "source": f"Dev Factory · {project_slug}",
                "title": f"T-#{tid} · {title}" if tid is not None else title,
                "summary": " · ".join(parts),
                "status": status,
                "meta": {
                    "ticket_id": tid,
                    "project_slug": project_slug,
                    "pr_number": pr_number,
                    "pr_url": pr_url,
                    "branch_name": t.get("branch_name"),
                    "github_run_id": t.get("github_run_id"),
                    "attempts": attempts,
                },
            }))

    # Orden cronológico descendente real (más reciente primero), sin entradas vacías.
    events.sort(key=lambda pair: pair[0], reverse=True)
    ordered = [item for _, item in events[:limit]]

    corp_ok = any(r.get("ok") for r in (ledger_res, commits_res, backups_res))
    result = {
        "ok": True,
        "generated_at": _now_iso(),
        "cached": False,
        "count": len(ordered),
        "sources": {
            "sentinel": bool(sentinel_res.get("ok")),
            "corp_api": corp_ok,
            "dev_factory": bool(dev_factory_ok),
        },
        "events": ordered,
    }
    _cache_set(cache_key, result, ACTIVITY_TTL)
    return result
