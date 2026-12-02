"""Gateway autenticado de Nodo 1 para Axiom OS (Zero-Trust).

Expone endpoints estructurados de lectura (contenedores, logs saneados,
almacenamiento + Nextcloud) y reinicio seguro (con lista negra anti auto-corte),
protegidos por X-Corp-Token.
"""
from __future__ import annotations

import asyncio
import os
import re
import secrets
import shutil
import subprocess
import time
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query

from .config import settings
from .db import add_repair
from .twin_engine import docker_client

router = APIRouter()

CONTAINER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
BLOCKED_RESTART_CONTAINERS = frozenset({"axiom", "homelab-sentinel"})

PHOTO_EXTS = frozenset({
    ".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif",
    ".gif", ".bmp", ".tif", ".tiff", ".dng", ".raw",
    ".cr2", ".nef", ".arw", ".avif",
})
VIDEO_EXTS = frozenset({
    ".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v",
    ".3gp", ".wmv", ".flv", ".mts", ".m2ts", ".ts",
})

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

NEXTCLOUD_FILES_CANDIDATES = (
    "/hostfs/var/lib/docker/volumes/nextcloud_nextcloud_data/_data/data/mrdavid/files",
    "/var/lib/docker/volumes/nextcloud_nextcloud_data/_data/data/mrdavid/files",
)


def _require_node_token(x_corp_token: str = Header(default="")) -> None:
    if not x_corp_token:
        raise HTTPException(status_code=401, detail="X-Corp-Token requerido")
    candidates = [t for t in (settings.corp_internal_token, settings.corp_token) if t]
    if not candidates or not any(secrets.compare_digest(x_corp_token, c) for c in candidates):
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


def _parse_mem_to_mb(raw: str) -> float | None:
    s = (raw or "").strip()
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)$", s)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit in ("b",):
        return round(val / (1024 * 1024), 2)
    if unit in ("kib", "kb", "k"):
        return round(val / 1024.0, 2)
    if unit in ("mib", "mb", "m"):
        return round(val, 2)
    if unit in ("gib", "gb", "g"):
        return round(val * 1024.0, 2)
    return None


def _collect_docker_stats_map() -> dict[str, dict[str, float | None]]:
    stats_map: dict[str, dict[str, float | None]] = {}
    try:
        proc = subprocess.run(
            [
                "nsenter", "-t", "1", "-m", "-u", "-n", "-i", "--",
                "docker", "stats", "--no-stream",
                "--format", "{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}",
            ],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        if proc.returncode != 0:
            return stats_map
        for line in (proc.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            cname = parts[0].strip()
            cpu_raw = parts[1].strip().rstrip("%")
            try:
                cpu_pct = round(float(cpu_raw), 2)
            except ValueError:
                cpu_pct = None
            mem_parts = parts[2].split("/")
            mem_mb = _parse_mem_to_mb(mem_parts[0]) if len(mem_parts) >= 1 else None
            mem_limit_mb = _parse_mem_to_mb(mem_parts[1]) if len(mem_parts) >= 2 else None
            stats_map[cname] = {
                "cpu_pct": cpu_pct,
                "mem_mb": mem_mb,
                "mem_limit_mb": mem_limit_mb,
            }
    except Exception:
        pass
    return stats_map


def _list_containers_sync() -> list[dict[str, Any]]:
    cli = docker_client()
    if not cli:
        raise RuntimeError("Docker daemon no disponible en Nodo 1")
    containers = cli.containers.list(all=True)
    stats_map = _collect_docker_stats_map()
    items: list[dict[str, Any]] = []
    for c in sorted(containers, key=lambda x: x.name):
        attrs = c.attrs or {}
        state = attrs.get("State") or {}
        health = ((state.get("Health") or {}).get("Status")) or "none"
        st = stats_map.get(c.name) or {}
        mem_limit_mb = st.get("mem_limit_mb")
        if mem_limit_mb is None:
            raw_limit = (attrs.get("HostConfig") or {}).get("Memory") or 0
            if isinstance(raw_limit, (int, float)) and raw_limit > 0:
                mem_limit_mb = round(float(raw_limit) / (1024 * 1024), 2)
        items.append({
            "name": c.name,
            "status": str(state.get("Status") or c.status or "unknown"),
            "health": str(health),
            "mem_mb": st.get("mem_mb"),
            "mem_limit_mb": mem_limit_mb,
            "cpu_pct": st.get("cpu_pct"),
        })
    return items


def _scan_nextcloud_stats() -> dict[str, Any]:
    root = next((p for p in NEXTCLOUD_FILES_CANDIDATES if os.path.isdir(p)), None)
    if not root:
        return {
            "available": False,
            "reason": "Volumen de datos de Nextcloud no accesible desde Sentinel",
            "photos_count": 0,
            "videos_count": 0,
            "other_files_count": 0,
            "total_files": 0,
            "total_gb": 0.0,
            "photos_gb": 0.0,
            "videos_gb": 0.0,
        }

    photos = 0
    videos = 0
    others = 0
    total_bytes = 0
    photos_bytes = 0
    videos_bytes = 0
    folders_bytes: dict[str, int] = {}

    def _walk(path: str, top_folder: str | None) -> None:
        nonlocal photos, videos, others, total_bytes, photos_bytes, videos_bytes
        try:
            with os.scandir(path) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            folder_key = top_folder or entry.name
                            _walk(entry.path, folder_key)
                        elif entry.is_file(follow_symlinks=False):
                            size = entry.stat(follow_symlinks=False).st_size
                            total_bytes += size
                            if top_folder:
                                folders_bytes[top_folder] = folders_bytes.get(top_folder, 0) + size
                            ext = os.path.splitext(entry.name)[1].lower()
                            if ext in PHOTO_EXTS:
                                photos += 1
                                photos_bytes += size
                            elif ext in VIDEO_EXTS:
                                videos += 1
                                videos_bytes += size
                            else:
                                others += 1
                    except OSError:
                        continue
        except OSError:
            return

    started = time.monotonic()
    _walk(root, None)
    elapsed_ms = round((time.monotonic() - started) * 1000, 1)

    top_folders = [
        {"name": name, "gb": round(sz / (1024**3), 2)}
        for name, sz in sorted(folders_bytes.items(), key=lambda kv: kv[1], reverse=True)[:8]
    ]

    return {
        "available": True,
        "path": "/data/mrdavid/files",
        "photos_count": photos,
        "videos_count": videos,
        "other_files_count": others,
        "total_files": photos + videos + others,
        "total_gb": round(total_bytes / (1024**3), 2),
        "photos_gb": round(photos_bytes / (1024**3), 2),
        "videos_gb": round(videos_bytes / (1024**3), 2),
        "top_folders": top_folders,
        "scan_ms": elapsed_ms,
    }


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


def _collect_storage_sync() -> dict[str, Any]:
    hostfs = settings.hostfs if os.path.isdir(settings.hostfs) else "/"
    disks: list[dict[str, Any]] = []
    root_disk = _disk_entry("Nodo 1 SSD (/)", "/", hostfs)
    if root_disk:
        disks.append(root_disk)
    nfs_disk = _disk_entry("NFS Nodo 2 (/mnt/node2-storage)", "/mnt/node2-storage", "/mnt/node2-storage")
    if nfs_disk:
        disks.append(nfs_disk)
    nextcloud = _scan_nextcloud_stats()
    return {
        "ok": True,
        "node": "node1",
        "disks": disks,
        "nextcloud": nextcloud,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


@router.get("/api/node/containers")
async def node1_list_containers(
    refresh: bool = Query(default=False),
    x_corp_token: str = Header(default=""),
) -> dict[str, Any]:
    _require_node_token(x_corp_token)
    now = time.monotonic()
    if not refresh and _CONTAINERS_CACHE["data"] is not None and (now - _CONTAINERS_CACHE["ts"]) < CONTAINERS_CACHE_TTL:
        return {
            "ok": True,
            "node": "node1",
            "containers": _CONTAINERS_CACHE["data"],
            "count": len(_CONTAINERS_CACHE["data"]),
            "cached": True,
        }
    try:
        items = await asyncio.to_thread(_list_containers_sync)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    _CONTAINERS_CACHE["ts"] = time.monotonic()
    _CONTAINERS_CACHE["data"] = items
    return {
        "ok": True,
        "node": "node1",
        "containers": items,
        "count": len(items),
        "cached": False,
    }


@router.get("/api/node/containers/{name}/logs")
async def node1_container_logs(
    name: str,
    tail: int = Query(default=40, ge=1, le=100),
    x_corp_token: str = Header(default=""),
) -> dict[str, Any]:
    _require_node_token(x_corp_token)
    cname = _validate_container_name(name)
    tail_clamped = max(1, min(int(tail), 100))

    def _read_logs() -> str:
        cli = docker_client()
        if not cli:
            raise HTTPException(status_code=503, detail="Docker daemon no disponible en Nodo 1")
        try:
            c = cli.containers.get(cname)
        except Exception as exc:
            raise HTTPException(status_code=404, detail=f"Contenedor no encontrado: {cname}") from exc
        raw = c.logs(tail=tail_clamped, stdout=True, stderr=True)
        return raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)

    raw_text = await asyncio.to_thread(_read_logs)
    clean_text = _sanitize_log_text(raw_text)
    lines = clean_text.splitlines()[-tail_clamped:]
    return {
        "ok": True,
        "node": "node1",
        "container": cname,
        "tail": tail_clamped,
        "lines": lines,
        "text": "\n".join(lines),
    }


@router.post("/api/node/containers/{name}/restart")
async def node1_restart_container(
    name: str,
    x_corp_token: str = Header(default=""),
) -> dict[str, Any]:
    _require_node_token(x_corp_token)
    cname = _validate_container_name(name)
    if cname in BLOCKED_RESTART_CONTAINERS:
        raise HTTPException(
            status_code=403,
            detail=f"Reinicio bloqueado por seguridad anti auto-corte para {cname}",
        )

    def _do_restart() -> dict[str, Any]:
        cli = docker_client()
        if not cli:
            raise HTTPException(status_code=503, detail="Docker daemon no disponible en Nodo 1")
        try:
            c = cli.containers.get(cname)
        except Exception as exc:
            raise HTTPException(status_code=404, detail=f"Contenedor no encontrado: {cname}") from exc
        c.restart(timeout=12)
        c.reload()
        state = (c.attrs or {}).get("State") or {}
        health = ((state.get("Health") or {}).get("Status")) or "none"
        return {
            "status": str(state.get("Status") or c.status or "unknown"),
            "running": bool(state.get("Running")),
            "health": str(health),
        }

    detail = await asyncio.to_thread(_do_restart)
    _CONTAINERS_CACHE["ts"] = 0.0
    try:
        add_repair(cname, "restart_container", 1, "ok", {"detail": detail, "source": "axiom-node-gateway"}, None)
    except Exception:
        pass
    return {
        "ok": True,
        "node": "node1",
        "container": cname,
        **detail,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


@router.get("/api/node/storage")
async def node1_storage(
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
