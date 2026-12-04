import asyncio, json, time, traceback
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from .config import settings
from .db import init_db, kv_get, kv_set, add_incident, add_repair, recent_repairs, recent_incidents, get_pending_action
from .twin_engine import collect_twin
from .probes import run_all_probes
from .ai_brain import analyze, diagnose, answer_question
from .healer import try_tier1, request_tier2, verify_sig, approve_pending, ignore_pending
from .notifier import notify_event
from .corp_api import router as corp_router
from .node_gateway import router as node_gateway_router
from .twin_engine import send_wol, get_node2_mac

STATE = {'twin': None, 'probes': None, 'anomalies': [], 'last_cycle': None, 'last_audit': None}

_PROBE_HEALTH_STATE = {"status": None, "failed": []}

_NAMED_PROBES = (
    "threadfin", "pihole", "unbound_dnssec", "crowdsec_ips",
    "nextcloud", "immich", "jellyfin", "axiom",
    "node2_portainer", "node2_immich_ml", "node2_ai_corp",
    "node2_dev_factory", "node2_metrics", "node3_portainer", "node4_portainer", "nfs_node2_storage",
)


def _evaluate_probes_health(probes: dict) -> tuple[int, int, list[str], str]:
    failed: list[str] = []
    details: list[str] = []
    total = len(_NAMED_PROBES) + 2  # + containers_logs + disk = 18
    for key in _NAMED_PROBES:
        item = probes.get(key) or {}
        is_ok = item.get("ok") is True or item.get("status") == "ok"
        if not is_ok:
            label = str(item.get("name") or key)
            failed.append(label)
            err = item.get("error") or item.get("status") or "error"
            details.append(f"{label}: {err}")
    clogs = probes.get("containers_logs") or {}
    issues = clogs.get("issues") or []
    if issues:
        comps = [str(i.get("component") or "docker") for i in issues[:3]]
        failed.append(f"Contenedores ({', '.join(comps)})")
        details.append(f"Issues en {', '.join(comps)}")
    disk = probes.get("disk") or {}
    if disk.get("error") or disk.get("ok") is False:
        failed.append("Disco Nodo 1")
        details.append(str(disk.get("error") or "alerta disco"))
    ok_count = max(0, total - len(failed))
    return ok_count, total, failed, " · ".join(details[:3])


def _notify_health_and_disks(probes: dict, twin: dict) -> None:
    ok_count, total_count, failed, detail_str = _evaluate_probes_health(probes)
    prev_status = _PROBE_HEALTH_STATE["status"]
    prev_failed = list(_PROBE_HEALTH_STATE["failed"])
    curr_status = "ok" if not failed else "degraded"

    if prev_status is None:
        _PROBE_HEALTH_STATE["status"] = curr_status
        _PROBE_HEALTH_STATE["failed"] = failed
        notify_event(
            template="startup",
            context={"node": "Nodo 1", "ok_count": ok_count, "total_count": total_count},
            dedup_key="sentinel:startup",
            state="boot",
        )
    elif prev_status != curr_status:
        _PROBE_HEALTH_STATE["status"] = curr_status
        _PROBE_HEALTH_STATE["failed"] = failed
        if curr_status == "degraded":
            notify_event(
                template="probe_alert",
                context={
                    "affected": failed,
                    "ok_count": ok_count,
                    "total_count": total_count,
                    "detail": detail_str or "Anomalía detectada",
                },
                dedup_key="probes:health",
                state="degraded",
            )
        else:
            notify_event(
                template="probe_recovered",
                context={
                    "ok_count": ok_count,
                    "total_count": total_count,
                    "recovered": ", ".join(prev_failed[:4]) or "Sondas L7",
                },
                dedup_key="probes:health",
                state="ok",
            )

    # Alertas de disco Nodo 1 y Nodo 2 (> 85% P3, > 92% P5)
    nodes = twin.get("nodes") or {}
    host_ssd = (nodes.get("host") or {}).get("ssd") or {}
    n1_pct = host_ssd.get("used_pct")
    if n1_pct is not None and float(n1_pct) > 85:
        n1_state = "crit" if float(n1_pct) > 92 else "warn"
        notify_event(
            template="disk_alert",
            context={
                "node_label": "Nodo 1",
                "mount": host_ssd.get("mount") or "/dev/sda1 (/)",
                "used_pct": float(n1_pct),
                "free_gb": host_ssd.get("free_gb", "?"),
            },
            priority=5 if n1_state == "crit" else 3,
            dedup_key="disk:node1",
            state=n1_state,
        )

    n2_st = (nodes.get("node2") or {}).get("storage") or {}
    n2_pct = n2_st.get("used_pct")
    if n2_pct is not None and float(n2_pct) > 85:
        n2_state = "crit" if float(n2_pct) > 92 else "warn"
        notify_event(
            template="disk_alert",
            context={
                "node_label": "Nodo 2",
                "mount": n2_st.get("path") or "/mnt/storage",
                "used_pct": float(n2_pct),
                "free_gb": n2_st.get("free_gb", "?"),
            },
            priority=5 if n2_state == "crit" else 3,
            dedup_key="disk:node2",
            state=n2_state,
        )


def _count_pending_tickets() -> str:
    import httpx
    url = f"http://{settings.node2_host}:8007/api/tickets"
    headers = {}
    if settings.corp_internal_token:
        headers["X-Corp-Token"] = settings.corp_internal_token
    try:
        with httpx.Client(timeout=5.0) as client:
            r = client.get(url, headers=headers)
        if r.status_code != 200:
            return "—"
        data = r.json()
        tickets = data.get("tickets") if isinstance(data, dict) else data
        if not isinstance(tickets, list):
            return "—"
        pending = sum(1 for t in tickets if str(t.get("status") or "").lower() in ("backlog", "queued", "running", "pr_ready"))
        return str(pending)
    except Exception:
        return "—"


async def scheduled_daily_summary():
    try:
        probes = STATE.get("probes") or kv_get("last_probes") or {}
        twin = STATE.get("twin") or kv_get("last_twin") or {}
        ok_count, total_count, _, _ = _evaluate_probes_health(probes)
        nodes = twin.get("nodes") or {}
        host = nodes.get("host") or {}
        node2 = nodes.get("node2") or {}
        pending = await asyncio.to_thread(_count_pending_tickets)
        await asyncio.to_thread(
            notify_event,
            template="daily_summary",
            context={
                "ok_count": ok_count,
                "total_count": total_count,
                "node1_free_gb": (host.get("ssd") or {}).get("free_gb", "—"),
                "node1_ram_pct": (host.get("ram") or {}).get("used_pct", "—"),
                "node2_free_gb": (node2.get("storage") or {}).get("free_gb", "—"),
                "node2_ram_pct": (node2.get("ram") or {}).get("used_pct", "—"),
                "pending_tickets": pending,
            },
            priority=2,
            dedup_key="sentinel:daily_summary",
            force=True,
        )
    except Exception:
        traceback.print_exc()

_scheduler = None
_lock = asyncio.Lock()

def _collect_and_analyze():
    try:
        twin = collect_twin()
    except Exception as e:
        twin = {'error': str(e), 'ts': time.time()}
    try:
        probes = run_all_probes()
    except Exception as e:
        probes = {'error': str(e)}
    try:
        anomalies = analyze(probes, twin)
    except Exception as e:
        anomalies = []
    return twin, probes, anomalies

async def process_cycle(manual=False):
    async with _lock:
        # run heavy sync collection/probing in a worker thread so /api/state stays responsive
        twin, probes, anomalies = await asyncio.to_thread(_collect_and_analyze)
        # handle anomalies
        handled = []
        for a in anomalies:
            comp = a.get('component','unknown')
            sev = a.get('severity')
            tier = a.get('tier', 0)
            action = a.get('action')
            params = a.get('params') or {}
            summary = a.get('summary')
            try:
                add_incident(comp, sev, summary, a.get('details'))
            except Exception:
                pass
            # deterministic detector is zero-token; escalate to AI diagnosis when there is an actionable/important anomaly
            diagnosis_text = None; diag_src = 'deterministic'
            if sev in ('critical','warning') or manual:
                try:
                    diagnosis_text, diag_src = await diagnose(a, probes, twin)
                except Exception as e:
                    diagnosis_text = f'Diagnóstico no disponible: {e}'
                    diag_src = 'error'
            a['diagnosis'] = diagnosis_text
            a['diagnosis_source'] = diag_src
            # Tier 1 auto
            if tier == 1 and action:
                res = try_tier1(comp, action, params, diagnosis_text)
                handled.append({**a, 'result': res})
            elif tier == 2 and action:
                # approval required
                res = request_tier2(comp, action, params, diagnosis_text or summary)
                handled.append({**a, 'result': res})
            else:
                # info/warning only (e.g. disk 92%)
                if sev == 'warning' and diagnosis_text:
                    add_repair(comp, 'observation', 0, 'logged', {'summary': summary}, diagnosis_text)
                handled.append({**a, 'result': {'status': 'observed'}})
        STATE['twin'] = twin
        STATE['probes'] = probes
        STATE['anomalies'] = anomalies
        STATE['handled'] = handled
        STATE['last_cycle'] = time.time()
        kv_set('last_state_summary', {'ts': STATE['last_cycle'], 'anomaly_count': len(anomalies)})
        try:
            await asyncio.to_thread(_notify_health_and_disks, probes, twin)
        except Exception:
            traceback.print_exc()
        return {'ts': STATE['last_cycle'], 'twin': twin, 'probes': probes, 'anomalies': anomalies, 'handled': handled}

async def scheduled_cycle():
    try:
        await process_cycle(manual=False)
    except Exception:
        traceback.print_exc()

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    global _scheduler
    # run initial cycle in background shortly after start
    async def _initial():
        await asyncio.sleep(2)
        await process_cycle(manual=False)
    asyncio.create_task(_initial())
    _scheduler = AsyncIOScheduler(timezone=settings.tz)
    _scheduler.add_job(scheduled_cycle, 'interval', seconds=30, id='cycle30', max_instances=1, coalesce=True)
    _scheduler.add_job(scheduled_daily_summary, 'cron', hour=8, minute=0, id='daily_summary_0800', max_instances=1, coalesce=True)
    _scheduler.start()
    yield
    try:
        if _scheduler:
            _scheduler.shutdown(wait=False)
    except Exception:
        pass

app = FastAPI(title='HomeLab Sentinel AI', lifespan=lifespan)
app.include_router(corp_router)
app.include_router(node_gateway_router)
app.mount('/static', StaticFiles(directory='app/static'), name='static')
templates = Jinja2Templates(directory='app/templates')

@app.get('/', response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse('index.html', {'request': request})

@app.get('/api/state')
async def api_state():
    return JSONResponse({
        'twin': STATE.get('twin') or kv_get('last_twin'),
        'probes': STATE.get('probes') or kv_get('last_probes'),
        'anomalies': STATE.get('anomalies', []),
        'handled': STATE.get('handled', []),
        'last_cycle': STATE.get('last_cycle'),
        'repairs': recent_repairs(50),
        'incidents': recent_incidents(50),
        'config': {
            'llm_provider': settings.llm_provider or None,
            'llm_configured': bool(settings.api_key),
            'ntfy_configured': bool(settings.ntfy_topic),
            'public_url': settings.public_url,
        }
    })

@app.get('/api/twin')
async def api_twin():
    return JSONResponse(STATE.get('twin') or kv_get('last_twin') or {})


@app.post('/api/audit')
async def api_audit():
    result = await process_cycle(manual=True)
    STATE['last_audit'] = result
    return JSONResponse({'ok': True, 'audit': result})

@app.get('/api/audit/last')
async def api_audit_last():
    return JSONResponse({'audit': STATE.get('last_audit')})

@app.post('/api/ask')
async def api_ask(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    q = body.get('question') or body.get('q') or ''
    twin = STATE.get('twin') or kv_get('last_twin') or {}
    probes = STATE.get('probes') or kv_get('last_probes') or {}
    ans = await answer_question(q, twin, probes)
    return JSONResponse({'ok': True, 'question': q, 'answer': ans})

@app.get('/api/actions/approve')
async def api_approve(id: str = Query(...), sig: str = Query(...)):
    if not verify_sig(id, 'approve', sig):
        raise HTTPException(status_code=403, detail='invalid signature')
    ok, detail = approve_pending(id)
    return HTMLResponse(f"<html><body style='font-family:sans-serif;background:#0b0b0d;color:#eee;padding:2rem'><h2>{'✅ Acción aprobada y ejecutada' if ok else '⚠️ Acción aprobada con error'}</h2><p>{detail}</p><p>ID: {id}</p></body></html>")

@app.get('/api/actions/ignore')
async def api_ignore(id: str = Query(...), sig: str = Query(...)):
    if not verify_sig(id, 'ignore', sig):
        raise HTTPException(status_code=403, detail='invalid signature')
    ok, detail = ignore_pending(id)
    return HTMLResponse(f"<html><body style='font-family:sans-serif;background:#0b0b0d;color:#eee;padding:2rem'><h2>🚫 Acción ignorada</h2><p>{detail}</p><p>ID: {id}</p></body></html>")



@app.post('/api/node2/wol')
async def api_node2_wol():
    mac = get_node2_mac()
    ok, detail = send_wol(mac)
    if ok:
        add_repair('homelab-node2', 'wake_node2', 2, 'manual_wol', {'detail': detail, 'mac': mac}, 'Wake-on-LAN manual solicitado desde Mission Control')
    return JSONResponse({'ok': ok, 'detail': detail, 'mac': mac})


@app.get('/health')
async def health():
    return {'ok': True, 'ts': time.time(), 'last_cycle': STATE.get('last_cycle')}
