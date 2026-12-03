"""Gateway autenticado de Nodo 1 para Axiom OS (Zero-Trust).

Expone endpoints estructurados de lectura (contenedores, logs saneados,
almacenamiento + Nextcloud) y reinicio seguro (con lista negra anti auto-corte),
protegidos por X-Corp-Token.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import os
import re
import secrets
import shutil
import subprocess
import time
from typing import Any

from fastapi import APIRouter, Body, Header, HTTPException, Query

from .config import settings
from .notifier import notify_event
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
_NETWORK_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
CONTAINERS_CACHE_TTL = 15.0
STORAGE_CACHE_TTL = 60.0
NETWORK_CACHE_TTL = 20.0
ALLOWED_CONTAINER_ACTIONS = frozenset({"restart", "start", "stop"})
MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$")
PIHOLE_FTL_DB_CANDIDATES = (
    "/hostfs/var/lib/docker/volumes/pihole_pihole_data/_data/pihole-FTL.db",
    "/var/lib/docker/volumes/pihole_pihole_data/_data/pihole-FTL.db",
)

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


@router.post("/api/node/containers/{name}/{action}")
async def node1_container_action(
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

    def _do_action() -> dict[str, Any]:
        cli = docker_client()
        if not cli:
            raise HTTPException(status_code=503, detail="Docker daemon no disponible en Nodo 1")
        try:
            c = cli.containers.get(cname)
        except Exception as exc:
            raise HTTPException(status_code=404, detail=f"Contenedor no encontrado: {cname}") from exc
        if act == "restart":
            c.restart(timeout=12)
        elif act == "start":
            c.start()
        elif act == "stop":
            c.stop(timeout=12)
        c.reload()
        state = (c.attrs or {}).get("State") or {}
        health = ((state.get("Health") or {}).get("Status")) or "none"
        return {
            "status": str(state.get("Status") or c.status or "unknown"),
            "running": bool(state.get("Running")),
            "health": str(health),
        }

    detail = await asyncio.to_thread(_do_action)
    _CONTAINERS_CACHE["ts"] = 0.0
    try:
        add_repair(cname, f"{act}_container", 1, "ok", {"detail": detail, "source": "axiom-node-gateway"}, None)
    except Exception:
        pass
    return {
        "ok": True,
        "node": "node1",
        "container": cname,
        "action": act,
        **detail,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


@router.post("/api/node/docker/prune")
async def node1_docker_prune(
    x_corp_token: str = Header(default=""),
) -> dict[str, Any]:
    _require_node_token(x_corp_token)

    def _do_prune() -> dict[str, Any]:
        cli = docker_client()
        if not cli:
            raise HTTPException(status_code=503, detail="Docker daemon no disponible en Nodo 1")
        img_res = cli.images.prune(filters={"dangling": True}) or {}
        img_reclaimed = int(img_res.get("SpaceReclaimed") or 0)
        deleted_list = img_res.get("ImagesDeleted") or []
        images_deleted = len(deleted_list) if isinstance(deleted_list, list) else 0

        build_reclaimed = 0
        try:
            build_res = cli.api.prune_builds() or {}
            build_reclaimed = int(build_res.get("SpaceReclaimed") or 0)
        except Exception:
            build_reclaimed = 0

        total_bytes = max(0, img_reclaimed + build_reclaimed)
        return {
            "reclaimed_bytes": total_bytes,
            "reclaimed_mb": round(total_bytes / (1024 * 1024), 2),
            "images_deleted": images_deleted,
            "build_cache_reclaimed_mb": round(max(0, build_reclaimed) / (1024 * 1024), 2),
            "volumes_touched": False,
        }

    detail = await asyncio.to_thread(_do_prune)
    _STORAGE_CACHE["ts"] = 0.0
    try:
        add_repair("docker-host", "docker_prune", 1, "ok", {"detail": detail, "source": "axiom-node-gateway"}, None)
    except Exception:
        pass
    return {
        "ok": True,
        "node": "node1",
        **detail,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


def _is_lan_ip(ip: str, dev: str = "") -> bool:
    if not ip or ":" in ip:
        return False
    if ip.startswith("127.") or ip.startswith("169.254.") or ip.startswith("100."):
        return False
    if dev and (dev.startswith("br-") or dev.startswith("docker") or dev.startswith("veth") or dev.startswith("tailscale") or dev == "lo"):
        return False
    if ip.startswith("172."):
        parts = ip.split(".")
        if len(parts) == 4 and parts[1].isdigit() and 16 <= int(parts[1]) <= 31:
            return False
    return True


def _collect_network_sync() -> dict[str, Any]:
    sources_used: list[str] = []
    lan_by_ip: dict[str, dict[str, Any]] = {}

    # 1. ip neigh (via host network namespace)
    try:
        proc = subprocess.run(
            ["nsenter", "-t", "1", "-m", "-u", "-n", "-i", "--", "ip", "-4", "neigh", "show"],
            capture_output=True,
            text=True,
            timeout=4,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            sources_used.append("ip_neigh")
            for raw_line in proc.stdout.splitlines():
                parts = raw_line.strip().split()
                if len(parts) < 4:
                    continue
                ip = parts[0]
                dev = parts[parts.index("dev") + 1] if "dev" in parts and parts.index("dev") + 1 < len(parts) else ""
                if not _is_lan_ip(ip, dev):
                    continue
                mac = ""
                if "lladdr" in parts and parts.index("lladdr") + 1 < len(parts):
                    cand = parts[parts.index("lladdr") + 1].lower()
                    if MAC_RE.match(cand):
                        mac = cand
                state = parts[-1].upper()
                lan_by_ip[ip] = {
                    "ip": ip,
                    "mac": mac,
                    "hostname": "",
                    "state": state,
                }
    except Exception:
        pass

    # 2. /proc/net/arp (complements MACs or acts as fallback)
    try:
        arp_path = "/proc/net/arp"
        if os.path.isfile(arp_path):
            with open(arp_path, "r", encoding="utf-8", errors="ignore") as fh:
                lines = fh.readlines()[1:]
            if lines:
                sources_used.append("proc_arp")
            for line in lines:
                cols = line.split()
                if len(cols) < 6:
                    continue
                ip, _hw, flags, mac, _mask, dev = cols[:6]
                if not _is_lan_ip(ip, dev):
                    continue
                mac_clean = mac.lower() if MAC_RE.match(mac) and mac != "00:00:00:00:00:00" else ""
                existing = lan_by_ip.get(ip)
                if existing:
                    if not existing["mac"] and mac_clean:
                        existing["mac"] = mac_clean
                else:
                    lan_by_ip[ip] = {
                        "ip": ip,
                        "mac": mac_clean,
                        "hostname": "",
                        "state": "REACHABLE" if flags != "0x0" else "STALE",
                    }
    except Exception:
        pass

    # 3. Pi-hole FTL SQLite (read-only enrichment for hostnames & recent LAN clients)
    pihole_db = next((cand for cand in PIHOLE_FTL_DB_CANDIDATES if os.path.isfile(cand)), None)
    if pihole_db:
        conn = None
        try:
            conn = sqlite3.connect(f"file:{pihole_db}?mode=ro", uri=True, timeout=2.0)
            cur = conn.cursor()
            cutoff = int(time.time()) - 86400
            rows = cur.execute(
                """
                SELECT na.ip, n.hwaddr, na.name, n.macVendor, n.lastQuery
                FROM network n
                JOIN network_addresses na ON na.network_id = n.id
                WHERE na.ip LIKE '192.168.%' AND (n.lastQuery >= ? OR na.lastSeen >= ?)
                ORDER BY n.lastQuery DESC
                LIMIT 100
                """,
                (cutoff, cutoff),
            ).fetchall()
            sources_used.append("pihole_ftl")
            for ip, hwaddr, name, vendor, _last_q in rows:
                ip_s = str(ip or "").strip()
                if not _is_lan_ip(ip_s):
                    continue
                hw_s = str(hwaddr or "").strip().lower()
                mac_s = hw_s if MAC_RE.match(hw_s) and hw_s != "00:00:00:00:00:00" else ""
                host_s = str(name or "").strip()
                if ip_s in lan_by_ip:
                    if not lan_by_ip[ip_s]["hostname"] and host_s:
                        lan_by_ip[ip_s]["hostname"] = host_s
                    if not lan_by_ip[ip_s]["mac"] and mac_s:
                        lan_by_ip[ip_s]["mac"] = mac_s
                else:
                    lan_by_ip[ip_s] = {
                        "ip": ip_s,
                        "mac": mac_s,
                        "hostname": host_s,
                        "state": "ACTIVE_DNS",
                    }
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    # Filter out FAILED entries with no MAC (pure dead ARP probes)
    lan_devices = [
        d for d in lan_by_ip.values()
        if not (d["state"] == "FAILED" and not d["mac"])
    ]
    lan_devices.sort(key=lambda d: tuple(int(x) for x in d["ip"].split(".")) if d["ip"].count(".") == 3 else (999,))

    # 4. Tailscale peers (via host network namespace)
    tailscale_peers: list[dict[str, Any]] = []
    try:
        proc = subprocess.run(
            ["nsenter", "-t", "1", "-m", "-u", "-n", "-i", "--", "tailscale", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=4,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            ts_data = json.loads(proc.stdout)
            sources_used.append("tailscale")
            entries: list[dict[str, Any]] = []
            if isinstance(ts_data.get("Self"), dict):
                entries.append(ts_data["Self"])
            peers_map = ts_data.get("Peer")
            if isinstance(peers_map, dict):
                entries.extend(v for v in peers_map.values() if isinstance(v, dict))
            for peer in entries:
                ips = peer.get("TailscaleIPs") or []
                ipv4 = next((str(x) for x in ips if isinstance(x, str) and "." in x), str(ips[0]) if ips else "")
                dns_name = str(peer.get("DNSName") or "").rstrip(".")
                host = str(peer.get("HostName") or (dns_name.split(".")[0] if dns_name else "")).strip()
                tailscale_peers.append({
                    "name": host or ipv4 or "unknown",
                    "ip": ipv4,
                    "online": bool(peer.get("Online", False)),
                    "os": str(peer.get("OS") or "").strip(),
                })
            tailscale_peers.sort(key=lambda p: (not p["online"], p["name"].lower()))
    except Exception:
        pass

    unique_keys: set[str] = {f"lan:{d['ip']}" for d in lan_devices}
    for peer in tailscale_peers:
        if peer.get("ip"):
            unique_keys.add(f"ts:{peer['ip']}")

    return {
        "ok": True,
        "node": "node1",
        "sources_used": sources_used,
        "lan_devices": lan_devices,
        "tailscale_peers": tailscale_peers,
        "lan_count": len(lan_devices),
        "tailscale_count": len(tailscale_peers),
        "tailscale_online_count": sum(1 for p in tailscale_peers if p.get("online")),
        "total_unique_devices": len(unique_keys),
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


@router.get("/api/node/network")
async def node1_network(
    refresh: bool = Query(default=False),
    x_corp_token: str = Header(default=""),
) -> dict[str, Any]:
    _require_node_token(x_corp_token)
    now = time.monotonic()
    if not refresh and _NETWORK_CACHE["data"] is not None and (now - _NETWORK_CACHE["ts"]) < NETWORK_CACHE_TTL:
        return {**_NETWORK_CACHE["data"], "cached": True}
    data = await asyncio.to_thread(_collect_network_sync)
    _NETWORK_CACHE["ts"] = time.monotonic()
    _NETWORK_CACHE["data"] = data
    return {**data, "cached": False}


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


@router.post("/api/notify")
async def post_notify(
    payload: dict[str, Any] = Body(default={}),
    x_corp_token: str = Header(default=""),
) -> dict[str, Any]:
    _require_node_token(x_corp_token)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Payload JSON inválido")
    result = await asyncio.to_thread(
        notify_event,
        template=payload.get("template"),
        context=payload.get("context") if isinstance(payload.get("context"), dict) else None,
        title=payload.get("title"),
        message=payload.get("message"),
        priority=payload.get("priority"),
        tags=payload.get("tags") if isinstance(payload.get("tags"), list) else None,
        click=payload.get("click"),
        actions=payload.get("actions") if isinstance(payload.get("actions"), list) else None,
        dedup_key=payload.get("dedup_key"),
        state=payload.get("state"),
        cooldown_sec=payload.get("cooldown_sec"),
        force=bool(payload.get("force", False)),
    )
    return result
