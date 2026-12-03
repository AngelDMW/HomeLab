"""Gateway autenticado de Nodo 2 para Axiom OS (Zero-Trust).

Expone endpoints estructurados de lectura (contenedores, logs saneados,
almacenamiento incluyendo /mnt/storage/homelab-offload) y reinicio seguro
(bloqueando corp-tools-api para evitar auto-corte), protegidos por X-Corp-Token.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import struct
import time
from typing import Any

import httpx
from fastapi import APIRouter, Header, HTTPException, Query

router = APIRouter()

DOCKER_SOCK = "/var/run/docker.sock"
CORP_TOKEN = os.getenv("CORP_INTERNAL_TOKEN", "")
OFFLOAD_PATH = "/mnt/storage/homelab-offload"

CONTAINER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
BLOCKED_RESTART_CONTAINERS = frozenset({"corp-tools-api"})
ALLOWED_CONTAINER_ACTIONS = frozenset({"restart", "start", "stop"})

SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile("sk-" + "or-" + r"[A-Za-z0-9_-]{8,}"), "[REDACTED_KEY]"),
    (re.compile("ghp" + "_" + r"[A-Za-z0-9]{12,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile("github_" + "pat_" + r"[A-Za-z0-9_]{12,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile("AI" + "za" + r"[0-9A-Za-z_-]{20,}"), "[REDACTED_API_KEY]"),
    (re.compile("-----BEG" + "IN [A-Z ]*PRI" + "VATE KEY-----" + r"[\s\S]*?" + "-----END [A-Z ]*PRI" + "VATE KEY-----"), "[REDACTED_KEY_BLOCK]"),
    (re.compile(r"(?i)(authorization\s*:\s*bearer\s+)[^\s,'\"\]]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)((?:api[_-]?key|secret|token|password|passwd|x-corp-token)\s*[=:]\s*['\"]?)[^\s,'\"&;\]]+"), r"\1[REDACTED]"),
]

_CONTAINERS_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_STORAGE_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
CONTAINERS_CACHE_TTL = 15.0
STORAGE_CACHE_TTL = 60.0


def _require_node_token(x_corp_token: str = Header(default="")) -> None:
    expected = os.getenv("CORP_INTERNAL_TOKEN", "") or CORP_TOKEN
    if not expected or not x_corp_token or not secrets.compare_digest(x_corp_token, expected):
        raise HTTPException(status_code=401, detail="X-Corp-Token inválido")


def _validate_container_name(name: str) -> str:
    clean = (name or "").strip()
    if not CONTAINER_NAME_RE.match(clean):
        raise HTTPException(status_code=400, detail="Nombre de contenedor inválido")
    return clean


def _sanitize_log_text(text: str) -> str:
    out = text
    for pattern, repl in SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _demux_docker_logs(raw: bytes) -> str:
    if not raw:
        return ""
    # Docker non-TTY multiplexed stream frames start with stream type 1/2/3 + 3 zero bytes + 4-byte BE length
    if len(raw) >= 8 and raw[0] in (1, 2, 3) and raw[1:4] == b"\x00\x00\x00":
        chunks: list[bytes] = []
        idx = 0
        total = len(raw)
        valid = True
        while idx + 8 <= total:
            stype = raw[idx]
            if stype not in (0, 1, 2, 3) or raw[idx + 1:idx + 4] != b"\x00\x00\x00":
                valid = False
                break
            size = struct.unpack(">I", raw[idx + 4:idx + 8])[0]
            start = idx + 8
            end = start + size
            if end > total:
                chunks.append(raw[start:total])
                break
            chunks.append(raw[start:end])
            idx = end
        if valid and chunks:
            return b"".join(chunks).decode("utf-8", errors="replace")
    return raw.decode("utf-8", errors="replace")


def _docker_client(timeout: float = 5.0) -> httpx.AsyncClient:
    transport = httpx.AsyncHTTPTransport(uds=DOCKER_SOCK)
    return httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=timeout)


def _compute_stats(stats: dict[str, Any]) -> tuple[float | None, float | None, float | None]:
    mem_stats = stats.get("memory_stats") or {}
    mem_usage = mem_stats.get("usage")
    mem_limit = mem_stats.get("limit")
    mem_cache = ((mem_stats.get("stats") or {}).get("cache")) or ((mem_stats.get("stats") or {}).get("inactive_file")) or 0
    mem_mb = None
    mem_limit_mb = None
    if isinstance(mem_usage, (int, float)):
        effective = max(0.0, float(mem_usage) - float(mem_cache or 0))
        mem_mb = round(effective / (1024 * 1024), 2)
    if isinstance(mem_limit, (int, float)) and mem_limit > 0:
        mem_limit_mb = round(float(mem_limit) / (1024 * 1024), 2)

    cpu_pct = None
    cpu_stats = stats.get("cpu_stats") or {}
    precpu_stats = stats.get("precpu_stats") or {}
    cpu_total = ((cpu_stats.get("cpu_usage") or {}).get("total_usage"))
    precpu_total = ((precpu_stats.get("cpu_usage") or {}).get("total_usage"))
    sys_cpu = cpu_stats.get("system_cpu_usage")
    presys_cpu = precpu_stats.get("system_cpu_usage")
    if all(isinstance(v, (int, float)) for v in (cpu_total, precpu_total, sys_cpu, presys_cpu)):
        cpu_delta = float(cpu_total) - float(precpu_total)
        sys_delta = float(sys_cpu) - float(presys_cpu)
        online_cpus = cpu_stats.get("online_cpus") or len((cpu_stats.get("cpu_usage") or {}).get("percpu_usage") or []) or 1
        if sys_delta > 0 and cpu_delta >= 0:
            cpu_pct = round((cpu_delta / sys_delta) * float(online_cpus) * 100.0, 2)
    return mem_mb, mem_limit_mb, cpu_pct


def _extract_health(status_text: str) -> str:
    low = (status_text or "").lower()
    if "(healthy)" in low:
        return "healthy"
    if "(unhealthy)" in low:
        return "unhealthy"
    if "(health: starting)" in low or "(starting)" in low:
        return "starting"
    return "none"


async def _fetch_one_container_stats(client: httpx.AsyncClient, cid: str) -> tuple[float | None, float | None, float | None]:
    try:
        r = await client.get(f"/containers/{cid}/stats", params={"stream": "0"}, timeout=4.0)
        if r.status_code == 200:
            return _compute_stats(r.json())
    except Exception:
        pass
    return None, None, None


async def _list_containers_async() -> list[dict[str, Any]]:
    async with _docker_client(timeout=6.0) as client:
        r = await client.get("/containers/json", params={"all": "1"})
        if r.status_code != 200:
            raise RuntimeError(f"Docker API HTTP {r.status_code}")
        raw_list = r.json() if isinstance(r.json(), list) else []

        running_ids = [c.get("Id") for c in raw_list if c.get("State") == "running" and c.get("Id")]
        stats_results = await asyncio.gather(
            *(_fetch_one_container_stats(client, cid) for cid in running_ids),
            return_exceptions=True,
        )
        stats_map: dict[str, tuple[float | None, float | None, float | None]] = {}
        for cid, res in zip(running_ids, stats_results):
            if isinstance(res, tuple):
                stats_map[cid] = res

    items: list[dict[str, Any]] = []
    for c in raw_list:
        names = c.get("Names") or []
        cname = str(names[0]).lstrip("/") if names else str(c.get("Id") or "")[:12]
        cid = str(c.get("Id") or "")
        mem_mb, mem_limit_mb, cpu_pct = stats_map.get(cid, (None, None, None))
        items.append({
            "name": cname,
            "status": str(c.get("State") or "unknown"),
            "health": _extract_health(str(c.get("Status") or "")),
            "mem_mb": mem_mb,
            "mem_limit_mb": mem_limit_mb,
            "cpu_pct": cpu_pct,
        })
    items.sort(key=lambda x: x["name"])
    return items


def _disk_entry(label: str, mount: str, real_path: str) -> dict[str, Any] | None:
    if not os.path.isdir(real_path):
        return None
    try:
        u = shutil.disk_usage(real_path)
        used = u.total - u.free
        used_pct = round((used / u.total) * 100, 1) if u.total else 0.0
        return {
            "label": label,
            "mount": mount,
            "total_gb": round(u.total / (1024**3), 2),
            "used_gb": round(used / (1024**3), 2),
            "free_gb": round(u.free / (1024**3), 2),
            "used_pct": used_pct,
        }
    except Exception:
        return None


def _dir_size_bytes(path: str, max_depth: int = 3) -> int:
    total = 0

    def _walk(p: str, depth: int) -> None:
        nonlocal total
        if depth > max_depth:
            return
        try:
            with os.scandir(p) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                        elif entry.is_dir(follow_symlinks=False):
                            _walk(entry.path, depth + 1)
                    except OSError:
                        continue
        except OSError:
            return

    _walk(path, 0)
    return total


def _collect_storage_sync() -> dict[str, Any]:
    disks: list[dict[str, Any]] = []
    root_disk = _disk_entry("Nodo 2 SSD (/)", "/", "/")
    if root_disk:
        disks.append(root_disk)
    offload_disk = _disk_entry("Nodo 2 HDD (/mnt/storage/homelab-offload)", OFFLOAD_PATH, OFFLOAD_PATH)
    if offload_disk:
        disks.append(offload_disk)

    subfolders: list[dict[str, Any]] = []
    if os.path.isdir(OFFLOAD_PATH):
        try:
            for entry in sorted(os.scandir(OFFLOAD_PATH), key=lambda e: e.name):
                if entry.is_dir(follow_symlinks=False):
                    sz = _dir_size_bytes(entry.path, max_depth=3)
                    subfolders.append({
                        "name": entry.name,
                        "gb": round(sz / (1024**3), 3),
                    })
        except OSError:
            pass

    return {
        "ok": True,
        "node": "node2",
        "disks": disks,
        "offload": {
            "path": OFFLOAD_PATH,
            "available": os.path.isdir(OFFLOAD_PATH),
            "subfolders": subfolders,
        },
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


@router.get("/api/node/containers")
async def node2_list_containers(
    refresh: bool = Query(default=False),
    x_corp_token: str = Header(default=""),
) -> dict[str, Any]:
    _require_node_token(x_corp_token)
    now = time.monotonic()
    if not refresh and _CONTAINERS_CACHE["data"] is not None and (now - _CONTAINERS_CACHE["ts"]) < CONTAINERS_CACHE_TTL:
        return {
            "ok": True,
            "node": "node2",
            "containers": _CONTAINERS_CACHE["data"],
            "count": len(_CONTAINERS_CACHE["data"]),
            "cached": True,
        }
    try:
        items = await _list_containers_async()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    _CONTAINERS_CACHE["ts"] = time.monotonic()
    _CONTAINERS_CACHE["data"] = items
    return {
        "ok": True,
        "node": "node2",
        "containers": items,
        "count": len(items),
        "cached": False,
    }


@router.get("/api/node/containers/{name}/logs")
async def node2_container_logs(
    name: str,
    tail: int = Query(default=40, ge=1, le=100),
    x_corp_token: str = Header(default=""),
) -> dict[str, Any]:
    _require_node_token(x_corp_token)
    cname = _validate_container_name(name)
    tail_clamped = max(1, min(int(tail), 100))

    async with _docker_client(timeout=6.0) as client:
        r = await client.get(
            f"/containers/{cname}/logs",
            params={"stdout": "1", "stderr": "1", "tail": str(tail_clamped)},
        )
        if r.status_code == 404:
            raise HTTPException(status_code=404, detail=f"Contenedor no encontrado: {cname}")
        if r.status_code != 200:
            raise HTTPException(status_code=502, detail=f"Error Docker logs HTTP {r.status_code}")
        raw_text = _demux_docker_logs(r.content)

    clean_text = _sanitize_log_text(raw_text)
    lines = clean_text.splitlines()[-tail_clamped:]
    return {
        "ok": True,
        "node": "node2",
        "container": cname,
        "tail": tail_clamped,
        "lines": lines,
        "text": "\n".join(lines),
    }


@router.post("/api/node/containers/{name}/{action}")
async def node2_container_action(
    name: str,
    action: str,
    x_corp_token: str = Header(default=""),
) -> dict[str, Any]:
    _require_node_token(x_corp_token)
    cname = _validate_container_name(name)
    act = (action or "").strip().lower()
    if act not in ALLOWED_CONTAINER_ACTIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Acción inválida: {action}. Usa restart, start o stop.",
        )
    if cname in BLOCKED_RESTART_CONTAINERS:
        raise HTTPException(
            status_code=403,
            detail=f"Acción {act} bloqueada por seguridad anti auto-corte para {cname}",
        )

    async with _docker_client(timeout=20.0) as client:
        inspect_r = await client.get(f"/containers/{cname}/json")
        if inspect_r.status_code == 404:
            raise HTTPException(status_code=404, detail=f"Contenedor no encontrado: {cname}")
        if inspect_r.status_code != 200:
            raise HTTPException(status_code=502, detail=f"Error Docker inspect HTTP {inspect_r.status_code}")

        if act == "restart":
            act_r = await client.post(f"/containers/{cname}/restart", params={"t": "12"})
            ok_codes = (200, 204)
        elif act == "start":
            act_r = await client.post(f"/containers/{cname}/start")
            ok_codes = (200, 204, 304)
        else:
            act_r = await client.post(f"/containers/{cname}/stop", params={"t": "12"})
            ok_codes = (200, 204, 304)

        if act_r.status_code not in ok_codes:
            raise HTTPException(status_code=502, detail=f"Error Docker {act} HTTP {act_r.status_code}")

        after_r = await client.get(f"/containers/{cname}/json")
        state = (after_r.json().get("State") or {}) if after_r.status_code == 200 else {}
        health = ((state.get("Health") or {}).get("Status")) or "none"

    _CONTAINERS_CACHE["ts"] = 0.0
    return {
        "ok": True,
        "node": "node2",
        "container": cname,
        "action": act,
        "status": str(state.get("Status") or "unknown"),
        "running": bool(state.get("Running", act != "stop")),
        "health": str(health),
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


@router.post("/api/node/docker/prune")
async def node2_docker_prune(
    x_corp_token: str = Header(default=""),
) -> dict[str, Any]:
    _require_node_token(x_corp_token)

    async with _docker_client(timeout=30.0) as client:
        img_r = await client.post(
            "/images/prune",
            params={"filters": json.dumps({"dangling": ["true"]})},
        )
        if img_r.status_code != 200:
            raise HTTPException(status_code=502, detail=f"Error Docker images/prune HTTP {img_r.status_code}")
        img_data = img_r.json() or {}
        img_reclaimed = int(img_data.get("SpaceReclaimed") or 0)
        deleted_list = img_data.get("ImagesDeleted") or []
        images_deleted = len(deleted_list) if isinstance(deleted_list, list) else 0

        build_reclaimed = 0
        try:
            bld_r = await client.post("/build/prune")
            if bld_r.status_code == 200:
                build_reclaimed = int((bld_r.json() or {}).get("SpaceReclaimed") or 0)
        except Exception:
            build_reclaimed = 0

    total_bytes = max(0, img_reclaimed + build_reclaimed)
    _STORAGE_CACHE["ts"] = 0.0
    return {
        "ok": True,
        "node": "node2",
        "reclaimed_bytes": total_bytes,
        "reclaimed_mb": round(total_bytes / (1024 * 1024), 2),
        "images_deleted": images_deleted,
        "build_cache_reclaimed_mb": round(max(0, build_reclaimed) / (1024 * 1024), 2),
        "volumes_touched": False,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


@router.get("/api/node/storage")
async def node2_storage(
    refresh: bool = Query(default=False),
    x_corp_token: str = Header(default=""),
) -> dict[str, Any]:
    _require_node_token(x_corp_token)
    now = time.monotonic()
    if not refresh and _STORAGE_CACHE["data"] is not None and (now - _STORAGE_CACHE["ts"]) < STORAGE_CACHE_TTL:
        return {**_STORAGE_CACHE["data"], "cached": True}
    data = await asyncio.to_thread(_collect_storage_sync)
    _STORAGE_CACHE["ts"] = time.monotonic()
    _STORAGE_CACHE["data"] = data
    return {**data, "cached": False}
