/* ============================================================
   HomeLab Nexus · Mission Control Frontend (Pure Modular JS)
   Sin dependencias externas · OLED Control Plane · Cmd+K
   ============================================================ */
(() => {
  'use strict';

  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));

  const NODE1_SERVICES = new Set([
    'jellyfin', 'jellyseerr', 'seerr-theme', 'qbittorrent', 'radarr', 'sonarr',
    'bazarr', 'prowlarr', 'flaresolverr', 'nextcloud', 'pihole', 'unbound',
    'crowdsec', 'threadfin', 'homelab-sentinel', 'homelab-nexus',
    'immich-server', 'immich-postgres', 'immich-redis',
  ]);

  const CATEGORY_OPTIONS = [
    'Nube & Fotos',
    'Multimedia',
    'Red & Seguridad',
    'IA & Control',
    'Infraestructura & SSH',
  ];

  const state = {
    user: null,
    net: localStorage.getItem('nexus-network') || 'lan',
    tab: 'center',
    category: 'Todos',
    activityFilter: 'Todo',
    directorMode: 'director_prompt',
    items: [],
    statuses: {},
    overview: null,
    activity: [],
    activitySources: {},
    drawerService: null,
    drawerItem: null,
    restartArmed: false,
    restartArmTimer: null,
    clipTimer: null,
    clipRemaining: 0,
    overviewTimer: null,
    statusTimer: null,
    cmdkOpen: false,
    cmdkResults: [],
    cmdkIndex: 0,
  };

  /* ---------------- Utilidades ---------------- */
  const esc = (str = '') => String(str)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');

  function toast(msg, ms = 2800, tone = '') {
    const t = $('#toast');
    if (!t) return;
    t.textContent = msg;
    t.className = 'toast show' + (tone ? ` ${tone}` : '');
    clearTimeout(toast._t);
    toast._t = setTimeout(() => t.classList.remove('show'), ms);
  }
  window.nexusToast = toast;

  function fmtDateShort(iso) {
    if (!iso) return '—';
    try {
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return String(iso);
      return d.toLocaleString('es-DO', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' });
    } catch {
      return String(iso);
    }
  }

  function fmtRelative(iso) {
    if (!iso) return '—';
    try {
      const d = new Date(iso);
      const diffSec = Math.round((Date.now() - d.getTime()) / 1000);
      if (Number.isNaN(diffSec)) return String(iso);
      if (diffSec < 60) return 'hace unos s';
      const mins = Math.floor(diffSec / 60);
      if (mins < 60) return `hace ${mins}m`;
      const hrs = Math.floor(mins / 60);
      if (hrs < 24) return `hace ${hrs}h`;
      const days = Math.floor(hrs / 24);
      if (days < 7) return `hace ${days}d`;
      return d.toLocaleDateString('es-DO', { day: '2-digit', month: 'short' });
    } catch {
      return String(iso);
    }
  }

  function fmtClock(iso) {
    if (!iso) return '—';
    try {
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return String(iso).slice(0, 16);
      const now = new Date();
      const sameDay = d.toDateString() === now.toDateString();
      if (sameDay) {
        return d.toLocaleTimeString('es-DO', { hour: '2-digit', minute: '2-digit', hour12: false });
      }
      return d.toLocaleDateString('es-DO', { day: '2-digit', month: 'short' });
    } catch {
      return '—';
    }
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
      ...opts,
    });
    const text = await res.text();
    let data;
    try { data = text ? JSON.parse(text) : {}; } catch { data = { raw: text }; }
    if (!res.ok) {
      const err = new Error(data.detail || data.error || `HTTP ${res.status}`);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  /* ---------------- Portapapeles + Auto-borrado 30 s ---------------- */
  async function copyText(text, { secret = false, label = 'Copiado' } = {}) {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        ta.remove();
      }
      if (secret) {
        startClipboardCountdown(30);
        toast(`${label} · se borrará del portapapeles en 30 s`, 3200, 'ok');
      } else {
        toast(label, 2200, 'ok');
      }
      return true;
    } catch {
      toast('No se pudo copiar al portapapeles', 2800, 'err');
      return false;
    }
  }

  function startClipboardCountdown(seconds = 30) {
    clearInterval(state.clipTimer);
    state.clipRemaining = seconds;
    const sidePill = $('#clip-countdown-side');
    const topPill = $('#clip-pill-top');
    const updateLabels = () => {
      if ($('#clip-timer-text')) $('#clip-timer-text').textContent = `${state.clipRemaining}s`;
      if ($('#clip-timer-top')) $('#clip-timer-top').textContent = `${state.clipRemaining}s`;
    };
    sidePill?.classList.remove('hidden');
    topPill?.classList.remove('hidden');
    updateLabels();

    state.clipTimer = setInterval(async () => {
      state.clipRemaining -= 1;
      if (state.clipRemaining <= 0) {
        clearInterval(state.clipTimer);
        state.clipTimer = null;
        sidePill?.classList.add('hidden');
        topPill?.classList.add('hidden');
        try {
          if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText('');
          }
        } catch { /* silencio si la pestaña no tiene foco */ }
        toast('Portapapeles limpiado por seguridad', 2000);
      } else {
        updateLabels();
      }
    }, 1000);
  }

  /* ---------------- Mapeo de categorías y servicios Nodo 1 ---------------- */
  function mapCategory(raw = '') {
    const s = raw.toLowerCase();
    if (s.includes('nube') || s.includes('foto')) return 'Nube';
    if (s.includes('media') || s.includes('tv')) return 'Media';
    if (s.includes('red') || s.includes('segur')) return 'Red/Seguridad';
    return 'IA/Ops';
  }

  function resolveNode1Service(item) {
    if (!item) return null;
    const hay = `${item.name || ''} ${item.lan_url || ''} ${item.health_url || ''}`.toLowerCase();
    const rules = [
      ['jellyfin', /jellyfin|:8096/],
      ['seerr-theme', /homeflix|seerr|:5055/],
      ['qbittorrent', /qbittorrent|:8081/],
      ['radarr', /radarr|:7878/],
      ['sonarr', /sonarr|:8989/],
      ['bazarr', /bazarr|:6767/],
      ['prowlarr', /prowlarr|:9696/],
      ['flaresolverr', /flaresolverr|:8191/],
      ['nextcloud', /nextcloud|:8080/],
      ['immich-server', /immich|:2283/],
      ['pihole', /pi-hole|pihole|\/admin/],
      ['unbound', /unbound|:5335/],
      ['crowdsec', /crowdsec|:8085/],
      ['threadfin', /threadfin|:34400/],
      ['homelab-sentinel', /sentinel|:9090/],
      ['homelab-nexus', /nexus|:8888/],
    ];
    for (const [svc, rx] of rules) {
      if (rx.test(hay) && NODE1_SERVICES.has(svc)) return svc;
    }
    return null;
  }

  function activeUrl(item) {
    return state.net === 'lan' ? (item.lan_url || '') : (item.vpn_url || '');
  }

  function openService(item) {
    const url = activeUrl(item);
    if (!url) {
      toast(state.net === 'vpn'
        ? `${item.name} solo es accesible en red LAN Casa`
        : `${item.name} no tiene URL configurada`);
      return;
    }
    if (url.startsWith('ssh://')) {
      const cmd = `ssh ${url.replace('ssh://', '')}`;
      copyText(cmd, { label: `Comando copiado: ${cmd}` });
      return;
    }
    window.open(url, '_blank', 'noopener,noreferrer');
  }

  /* ---------------- Auth ---------------- */
  async function checkAuth() {
    try {
      const me = await api('/api/me');
      state.user = me.user;
      showApp();
      await loadAll();
    } catch {
      showLogin();
    }
  }

  function showLogin() {
    stopPolling();
    $('#login-view')?.classList.remove('hidden');
    $('#app-view')?.classList.add('hidden');
  }

  function showApp() {
    $('#login-view')?.classList.add('hidden');
    $('#app-view')?.classList.remove('hidden');
    applyNetworkUI();
  }

  $('#login-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = $('#login-btn');
    const err = $('#login-error');
    err.textContent = '';
    btn.disabled = true;
    btn.textContent = 'Verificando…';
    try {
      const username = $('#login-user').value.trim();
      const password = $('#login-pass').value;
      const data = await api('/api/login', {
        method: 'POST',
        body: JSON.stringify({ username, password }),
      });
      state.user = data.user;
      $('#login-pass').value = '';
      showApp();
      await loadAll();
    } catch (e2) {
      err.textContent = e2.message || 'Credenciales inválidas';
    } finally {
      btn.disabled = false;
      btn.textContent = 'Desbloquear Nexus';
    }
  });

  async function logout() {
    try { await api('/api/logout', { method: 'POST' }); } catch { /* noop */ }
    state.items = [];
    state.statuses = {};
    state.overview = null;
    state.activity = [];
    showLogin();
  }
  $('#logout-btn')?.addEventListener('click', logout);
  $('#logout-btn-side')?.addEventListener('click', logout);

  /* ---------------- Conmutador Red LAN / Tailscale ---------------- */
  function setNetwork(net) {
    state.net = net === 'vpn' ? 'vpn' : 'lan';
    localStorage.setItem('nexus-network', state.net);
    applyNetworkUI();
    renderServices();
    toast(state.net === 'lan' ? 'Red activa: LAN Casa (192.168.1.x)' : 'Red activa: Remoto Tailscale (100.x)', 2200);
  }

  function applyNetworkUI() {
    const toggle = $('#network-toggle');
    if (toggle) toggle.dataset.net = state.net;
    const lbl = $('#net-label-side');
    if (lbl) lbl.textContent = state.net === 'lan' ? 'LAN Casa' : 'Tailscale';
    $$('.net-dot').forEach((d) => {
      d.style.background = state.net === 'lan' ? 'var(--green)' : 'var(--blue)';
    });
  }

  $('#network-toggle')?.addEventListener('click', (e) => {
    const opt = e.target.closest('.net-opt');
    if (opt && opt.dataset.net) {
      setNetwork(opt.dataset.net);
    } else {
      setNetwork(state.net === 'lan' ? 'vpn' : 'lan');
    }
  });

  /* ---------------- Navegación de 4 Vistas ---------------- */
  function switchTab(tabName) {
    if (!['center', 'office', 'dev', 'ops'].includes(tabName)) return;
    const prevTab = state.tab;
    state.tab = tabName;
    $$('.tab-panel').forEach((p) => p.classList.toggle('active', p.id === `tab-${tabName}`));
    $$('[data-tab]').forEach((btn) => btn.classList.toggle('active', btn.dataset.tab === tabName));
    if (prevTab === 'dev' && tabName !== 'dev') {
      window.nexusDevStudio?.onTabDeactivated?.();
    }
    if (tabName === 'dev') {
      window.nexusDevStudio?.onTabActivated?.();
    }
    if (tabName === 'ops') loadActivity(false);
    if (tabName === 'office') {
      loadOverview(false);
      loadActivity(false);
    }
  }
  window.nexusSwitchTab = switchTab;

  $$('[data-tab]').forEach((btn) => {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
  });

  /* ---------------- Skeleton Loaders (Primera Carga) ---------------- */
  function renderInitialSkeletons() {
    if (!state.overview) {
      $$('#pulse-strip .pulse-card').forEach((c) => c.classList.add('is-loading'));
    }
    const grid = $('#services-grid');
    if (grid && !state.items.length) {
      grid.innerHTML = Array.from({ length: 6 }, () => `
        <div class="svc-skeleton" aria-hidden="true">
          <div class="svc-skel-top">
            <div class="skel-box svc-skel-ico"></div>
            <div class="svc-skel-lines">
              <div class="skel-box" style="height:14px;width:62%"></div>
              <div class="skel-box" style="height:11px;width:82%"></div>
            </div>
          </div>
          <div class="svc-skel-foot">
            <div class="skel-box" style="height:11px;width:54px"></div>
            <div style="display:flex;gap:6px">
              <div class="skel-box" style="height:26px;width:26px;border-radius:8px"></div>
              <div class="skel-box" style="height:26px;width:26px;border-radius:8px"></div>
            </div>
          </div>
        </div>`).join('');
    }
    const tl = $('#activity-timeline');
    if (tl && !state.activity.length) {
      tl.innerHTML = Array.from({ length: 4 }, () => `
        <div class="tl-skeleton" aria-hidden="true">
          <div class="skel-box" style="height:13px;width:54px"></div>
          <div style="display:flex;flex-direction:column;gap:7px">
            <div class="skel-box" style="height:14px;width:48%"></div>
            <div class="skel-box" style="height:12px;width:86%"></div>
          </div>
        </div>`).join('');
    }
    ['#recent-commits-list', '#proposals-list', '#backups-list'].forEach((sel) => {
      const el = $(sel);
      if (el && !el.children.length) {
        el.innerHTML = '<div class="skel-box row-skeleton" aria-hidden="true"></div><div class="skel-box row-skeleton" aria-hidden="true"></div>';
      }
    });
  }

  /* ---------------- Carga de Datos & Polling (Visibility-Aware) ---------------- */
  async function loadAll(force = false) {
    renderInitialSkeletons();
    await Promise.allSettled([
      loadItems(),
      loadOverview(force),
      loadActivity(force),
    ]);
    loadStatuses();
    window.nexusDevStudio?.refresh?.();
    startPolling();
  }

  function startPolling() {
    stopPolling();
    if (document.visibilityState === 'hidden') return;
    state.overviewTimer = setInterval(() => {
      if (document.visibilityState === 'visible') loadOverview(false);
    }, 12000);
    state.statusTimer = setInterval(() => {
      if (document.visibilityState === 'visible') loadStatuses();
    }, 25000);
  }

  function stopPolling() {
    clearInterval(state.overviewTimer);
    clearInterval(state.statusTimer);
    state.overviewTimer = null;
    state.statusTimer = null;
  }

  document.addEventListener('visibilitychange', () => {
    if (!state.user) return;
    if (document.visibilityState === 'hidden') {
      stopPolling();
    } else {
      loadOverview(false);
      loadStatuses();
      if (state.tab === 'ops' || state.tab === 'office') loadActivity(false);
      startPolling();
    }
  });

  async function loadItems() {
    try {
      const data = await api('/api/items');
      state.items = data.items || [];
      renderServices();
    } catch (e) {
      if (e.status === 401) showLogin();
    }
  }

  async function loadStatuses() {
    try {
      const data = await api('/api/status-all');
      state.statuses = data.statuses || {};
      renderServices();
    } catch { /* degradación silenciosa */ }
  }

  async function loadOverview(force = false) {
    try {
      const data = await api(`/api/nexus/overview${force ? '?refresh=true' : ''}`);
      state.overview = data;
      renderPulse();
      renderOfficeSide();
    } catch (e) {
      if (e.status === 401) showLogin();
    }
  }

  async function loadActivity(force = false) {
    try {
      const data = await api(`/api/nexus/activity?limit=50${force ? '&refresh=true' : ''}`);
      state.activity = data.events || [];
      state.activitySources = data.sources || {};
      renderTimeline();
      renderBackupsList();
    } catch { /* degradación silenciosa */ }
  }

  $('#refresh-all-btn')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.classList.add('spinning');
    await loadAll(true);
    btn.classList.remove('spinning');
    toast('Telemetría y estados actualizados', 1800);
  });

  /* ---------------- VISTA 1: Banda de Pulso en Vivo ---------------- */
  function renderPulse() {
    const ov = state.overview;
    if (!ov) return;
    $$('#pulse-strip .pulse-card.is-loading').forEach((c) => c.classList.remove('is-loading'));
    const n1 = ov.nodes?.node1 || {};
    const n2 = ov.nodes?.node2 || {};
    const sec = ov.security || {};
    const corp = ov.corp || {};

    // 1) SSD Nodo 1
    const ssd = n1.ssd || {};
    const ssdPct = typeof ssd.used_pct === 'number' ? Math.round(ssd.used_pct) : null;
    const ssdFree = typeof ssd.free_gb === 'number' ? ssd.free_gb.toFixed(1) : '—';
    $('#pulse-ssd-pct').textContent = ssdPct !== null ? `${ssdPct}%` : '—';
    $('#pulse-ssd-val').textContent = `${ssdFree} GB libres`;
    const bar = $('#pulse-ssd-bar');
    if (bar) {
      bar.style.width = `${Math.min(100, Math.max(0, ssdPct || 0))}%`;
      bar.className = ssd.critical_95 || (ssdPct >= 92) ? 'bad' : (ssdPct >= 84 ? 'warn' : '');
    }

    // 2) RAM N1 / N2
    const r1 = n1.ram?.used_pct;
    const r2 = n2.online ? n2.ram?.used_pct : null;
    const r1Txt = typeof r1 === 'number' ? `${Math.round(r1)}%` : '—';
    const r2Txt = n2.online ? (typeof r2 === 'number' ? `${Math.round(r2)}%` : 'ON') : 'OFF';
    $('#pulse-ram-val').textContent = `${r1Txt} / ${r2Txt}`;
    const n1UsedGb = n1.ram?.used_mb ? (n1.ram.used_mb / 1024).toFixed(1) : '—';
    const n1TotGb = n1.ram?.total_mb ? (n1.ram.total_mb / 1024).toFixed(1) : '—';
    $('#pulse-ram-sub').textContent = `N1 ${n1UsedGb}/${n1TotGb}G · N2 ${n2.online ? 'activo' : 'apagado'}`;
    setDot($('#pulse-ram-dot'), (r1 >= 90 || (r2 && r2 >= 90)) ? 'warn' : 'ok');

    // 3) Sentinel 15/15
    const probes = sec.probes || {};
    const pOk = probes.ok ?? 0;
    const pTot = probes.total || 15;
    $('#pulse-sentinel-val').textContent = `${pOk}/${pTot}`;
    const deg = (probes.degraded || []).length;
    $('#pulse-sentinel-sub').textContent = deg > 0
      ? `${deg} degradada${deg > 1 ? 's' : ''}`
      : (ov.sources?.sentinel ? 'Todas las sondas OK' : 'Sentinel sin respuesta');
    setDot($('#pulse-sentinel-dot'), !ov.sources?.sentinel ? 'bad' : (deg > 0 ? 'warn' : 'ok'));

    // 4) Backup 3-2-1
    const bkp = corp.last_backup;
    if (bkp) {
      $('#pulse-backup-val').textContent = fmtRelative(bkp.created_at);
      $('#pulse-backup-sub').textContent = `${bkp.size_mb ?? '—'} MB · ${bkp.integrity || 'ok'}`;
      setDot($('#pulse-backup-dot'), String(bkp.integrity || '').toLowerCase() === 'verified' ? 'ok' : 'warn');
    } else {
      $('#pulse-backup-val').textContent = corp.reachable ? 'Sin registros' : 'Corp offline';
      $('#pulse-backup-sub').textContent = 'Respaldo 3-2-1';
      setDot($('#pulse-backup-dot'), corp.reachable ? 'warn' : 'bad');
    }

    // 5) Propuestas / GitOps
    const pending = corp.pending_proposals_count || 0;
    const lastCommit = (corp.recent_commits || [])[0];
    if (pending > 0) {
      $('#pulse-gitops-val').textContent = `${pending} pendiente${pending > 1 ? 's' : ''}`;
      $('#pulse-gitops-sub').textContent = 'Revisar en Oficina IA';
      setDot($('#pulse-gitops-dot'), 'warn');
    } else {
      $('#pulse-gitops-val').textContent = '0 pendientes';
      $('#pulse-gitops-sub').textContent = lastCommit?.commit_hash
        ? `HEAD ${String(lastCommit.commit_hash).slice(0, 7)}`
        : 'Sistema óptimo';
      setDot($('#pulse-gitops-dot'), 'ok');
    }

    // 6) Dev Factory (Dev Studio)
    const df = ov.dev_factory || {};
    const dfCard = $('#pulse-dev-factory');
    if (dfCard) {
      const dfVal = $('#pulse-dev-val');
      const dfSub = $('#pulse-dev-sub');
      const dfDot = $('#pulse-dev-dot');
      if (!df.reachable) {
        dfCard.classList.remove('pulse-danger');
        if (dfVal) dfVal.textContent = 'Offline';
        if (dfSub) dfSub.textContent = 'Dev Factory :8007';
        setDot(dfDot, 'bad');
      } else if (df.kill_switch) {
        dfCard.classList.add('pulse-danger');
        if (dfVal) dfVal.textContent = 'KILL ACTIVO';
        if (dfSub) dfSub.textContent = `${df.active_runs ?? 0} runs · ${df.pr_ready_count ?? 0} PR`;
        setDot(dfDot, 'bad');
      } else {
        dfCard.classList.remove('pulse-danger');
        const runs = Number(df.active_runs || 0);
        const prs = Number(df.pr_ready_count || 0);
        if (dfVal) dfVal.textContent = `${runs} run${runs === 1 ? '' : 's'} · ${prs} PR`;
        if (dfSub) {
          dfSub.textContent = prs > 0
            ? 'PR listo en Dev Studio'
            : (runs > 0 ? 'Worker en ejecución' : 'Dev Studio operativo');
        }
        setDot(dfDot, prs > 0 ? 'warn' : 'ok');
      }
    }

    // 7) Nodo 4 (homelab-node4 · OCI Micro · Cloud)
    const n4 = ov.nodes?.node4 || {};
    const n4Ram = n4.ram || {};
    const n4Disk = n4.disk || {};
    const n4RamPct = typeof n4Ram.used_pct === 'number' ? Math.round(n4Ram.used_pct) : null;
    const n4DiskPct = typeof n4Disk.used_pct === 'number' ? Math.round(n4Disk.used_pct) : null;
    const n4Val = $('#pulse-node4-val');
    if (n4Val) {
      n4Val.textContent = (n4RamPct !== null || n4DiskPct !== null)
        ? `${n4RamPct ?? '—'}% / ${n4DiskPct ?? '—'}%`
        : (n4.up ? 'ON' : 'OFF');
    }
    const n4Sub = $('#pulse-node4-sub');
    if (n4Sub) {
      n4Sub.textContent = n4.up
        ? `CPU · RAM · Disco${typeof n4.latency_ms === 'number' ? ` · ${n4.latency_ms} ms` : ''}`
        : 'Sin respuesta';
    }
    setDot($('#pulse-node4-dot'), !n4.up ? 'bad' : (n4.status === 'degraded' ? 'warn' : 'ok'));
  }
  window.nexusRefreshOverview = loadOverview;

  function setDot(el, cls) {
    if (!el) return;
    el.className = `pulse-dot ${cls}`;
  }

  // Clics en Banda de Pulso
  $('#pulse-ssd')?.addEventListener('click', () => {
    const n1 = state.overview?.nodes?.node1 || {};
    const n2 = state.overview?.nodes?.node2 || {};
    const nfs = state.overview?.nodes?.nfs || {};
    openModal('Almacenamiento del Clúster', `
      <div class="detail-grid">
        <div class="detail-box"><span>SSD Nodo 1 (/)</span><strong class="mono">${n1.ssd?.used_gb ?? '—'} / ${n1.ssd?.total_gb ?? '—'} GB (${n1.ssd?.used_pct ?? '—'}%)</strong></div>
        <div class="detail-box"><span>Libre Nodo 1</span><strong class="mono">${n1.ssd?.free_gb ?? '—'} GB</strong></div>
        <div class="detail-box"><span>HDD Nodo 2 (/mnt/storage)</span><strong class="mono">${n2.storage?.used_gb ?? '—'} / ${n2.storage?.total_gb ?? '—'} GB</strong></div>
        <div class="detail-box"><span>Montaje NFSv4</span><strong>${nfs.mounted ? 'Montado · OK' : 'No montado'}</strong></div>
      </div>
      <div class="modal-actions">
        <button class="btn btn-secondary btn-sm" id="modal-go-clean" type="button">Ir a Limpiar Caché Docker</button>
        <button class="btn btn-primary btn-sm" id="modal-close-ok" type="button">Cerrar</button>
      </div>
    `);
    $('#modal-go-clean')?.addEventListener('click', () => { closeModal(); switchTab('ops'); });
    $('#modal-close-ok')?.addEventListener('click', closeModal);
  });

  $('#pulse-ram')?.addEventListener('click', () => {
    const n1 = state.overview?.nodes?.node1 || {};
    const n2 = state.overview?.nodes?.node2 || {};
    openModal('Memoria y Cómputo', `
      <div class="detail-grid">
        <div class="detail-box"><span>Nodo 1 RAM</span><strong class="mono">${n1.ram?.used_mb ?? '—'} / ${n1.ram?.total_mb ?? '—'} MB (${n1.ram?.used_pct ?? '—'}%)</strong></div>
        <div class="detail-box"><span>Nodo 1 Contenedores</span><strong class="mono">${n1.containers_running ?? '—'} / ${n1.containers_total ?? '—'} activos</strong></div>
        <div class="detail-box"><span>Nodo 1 Uptime / CPU</span><strong class="mono">${n1.uptime_human || '—'} · ${n1.cpu_temp_c ?? '—'}°C</strong></div>
        <div class="detail-box"><span>Nodo 2 RAM</span><strong class="mono">${n2.online ? `${n2.ram?.used_mb ?? '—'} / ${n2.ram?.total_mb ?? '—'} MB` : 'Apagado'}</strong></div>
      </div>
      <div class="modal-actions">
        <button class="btn btn-primary btn-sm" id="modal-close-ok" type="button">Cerrar</button>
      </div>
    `);
    $('#modal-close-ok')?.addEventListener('click', closeModal);
  });

  $('#pulse-sentinel')?.addEventListener('click', () => {
    const sec = state.overview?.security || {};
    const p = sec.probes || {};
    const degHtml = (p.degraded || []).length
      ? (p.degraded || []).map((d) => `<div class="commit-row"><strong>${esc(d.name)}</strong><span class="badge bad">${esc(d.status)}</span></div>`).join('')
      : '<div class="clean-state">✔ Todas las sondas L7 operando con normalidad.</div>';
    openModal(`Sentinel AI · ${p.ok ?? 0}/${p.total || 15} Sondas`, `
      <div class="detail-grid">
        <div class="detail-box"><span>Pi-hole DNS</span><strong>${sec.pihole?.resolve_ok ? 'Activo' : 'Revisar'} (${sec.pihole?.resolve_latency_ms ?? '—'} ms)</strong></div>
        <div class="detail-box"><span>Unbound DNSSEC</span><strong>${sec.unbound_dnssec?.dnssec_ok ? 'Validado' : 'Revisar'}</strong></div>
        <div class="detail-box"><span>CrowdSec IPS</span><strong>${sec.crowdsec?.bouncer_ok ? 'Bouncer OK' : 'Revisar'} · ${sec.crowdsec?.decisions_active ?? 0} bloqueos</strong></div>
        <div class="detail-box"><span>Anomalías activas</span><strong class="mono">${p.anomalies_count ?? 0}</strong></div>
      </div>
      <div class="mini-list">${degHtml}</div>
      <div class="modal-actions">
        <button class="btn btn-secondary btn-sm" id="modal-run-audit" type="button">Auditar ahora</button>
        <button class="btn btn-primary btn-sm" id="modal-close-ok" type="button">Cerrar</button>
      </div>
    `);
    $('#modal-run-audit')?.addEventListener('click', () => {
      closeModal();
      switchTab('ops');
      runOpsAction('sentinel_audit');
    });
    $('#modal-close-ok')?.addEventListener('click', closeModal);
  });

  $('#pulse-backup')?.addEventListener('click', () => {
    state.activityFilter = 'Backups';
    syncTimelineFilterPills();
    switchTab('ops');
    renderTimeline();
  });

  $('#pulse-gitops')?.addEventListener('click', () => {
    const officeNav = document.querySelector('[data-tab="office"]');
    if (officeNav) officeNav.click();
    else switchTab('office');
  });

  $('#pulse-dev-factory')?.addEventListener('click', () => {
    switchTab('dev');
  });

  $('#pulse-node4')?.addEventListener('click', () => {
    const n4 = state.overview?.nodes?.node4 || {};
    const ram = n4.ram || {};
    const disk = n4.disk || {};
    const ramPct = typeof ram.used_pct === 'number' ? Math.round(ram.used_pct) : '—';
    const diskPct = typeof disk.used_pct === 'number' ? Math.round(disk.used_pct) : '—';
    openModal('Nodo 4 · OCI Micro', `
      <div class="detail-grid">
        <div class="detail-box"><span>Nombre</span><strong class="mono">${esc(n4.name || 'homelab-node4')}</strong></div>
        <div class="detail-box"><span>IP / Estado</span><strong class="mono">${n4.ip || '—'} · ${n4.status || 'unknown'}</strong></div>
        <div class="detail-box"><span>RAM</span><strong class="mono">${ram.used_mb ?? '—'} / ${ram.total_mb ?? '—'} MB (${ramPct}%)</strong></div>
        <div class="detail-box"><span>Disco</span><strong class="mono">${disk.used_gb ?? '—'} / ${disk.total_gb ?? '—'} GB (${diskPct}%)</strong></div>
        <div class="detail-box"><span>Latencia sonda Sentinel</span><strong class="mono">${typeof n4.latency_ms === 'number' ? `${n4.latency_ms} ms` : '—'}</strong></div>
      </div>
    `);
  });

  /* ---------------- VISTA 1: Cuadrícula de Servicios ---------------- */
  $('#category-pills')?.addEventListener('click', (e) => {
    const pill = e.target.closest('.cat-pill');
    if (!pill) return;
    state.category = pill.dataset.cat;
    $$('#category-pills .cat-pill').forEach((p) => p.classList.toggle('active', p === pill));
    renderServices();
  });

  $('#quick-add-service')?.addEventListener('click', () => openVaultItemForm(null));

  function renderServices() {
    const grid = $('#services-grid');
    if (!grid) return;

    const filtered = state.items.filter((it) => {
      if (state.category === 'Todos') return true;
      return mapCategory(it.category) === state.category;
    });

    const onlineCount = filtered.filter((it) => state.statuses[String(it.id)]?.status === 'online').length;
    const summaryEl = $('#services-summary');
    if (summaryEl) {
      summaryEl.textContent = `${filtered.length} servicios · ${onlineCount} online`;
    }

    if (!filtered.length) {
      grid.innerHTML = '<div class="clean-state">No hay servicios en esta categoría.</div>';
      return;
    }

    grid.innerHTML = filtered.map((it) => {
      const st = state.statuses[String(it.id)] || {};
      const stClass = st.status === 'online' ? 'online' : (st.status === 'offline' ? 'offline' : 'unknown');
      const latTxt = st.status === 'online'
        ? (typeof st.latency_ms === 'number' ? `${st.latency_ms} ms` : 'Online')
        : (st.status === 'offline' ? 'Offline' : 'Sin sonda');
      const url = activeUrl(it);
      const displayUrl = url
        ? url.replace(/^https?:\/\//, '')
        : (state.net === 'vpn' ? 'Solo LAN Casa' : 'Sin URL');
      const hasCred = Boolean(it.username || it.has_password);
      const node1Svc = resolveNode1Service(it);

      return `
        <article class="svc-card" data-item-id="${it.id}">
          <div class="svc-main" data-action="open" tabindex="0" role="button" aria-label="Abrir ${esc(it.name)}">
            <div class="svc-icon">${esc(it.icon || '🔗')}</div>
            <div class="svc-info">
              <div class="svc-title-row">
                <span class="svc-name">${esc(it.name)}</span>
                ${it.is_favorite ? '<span class="svc-fav" title="Favorito">★</span>' : ''}
              </div>
              <div class="svc-url mono">${esc(displayUrl)}</div>
            </div>
          </div>
          <div class="svc-foot">
            <span class="svc-status mono">
              <span class="status-dot ${stClass}"></span>
              <span>${esc(latTxt)}</span>
            </span>
            <div class="svc-actions">
              ${hasCred ? `
                <button class="micro-btn has-key" data-action="vault" type="button" title="Copiar credenciales (auto-borrado 30 s)" aria-label="Credenciales de ${esc(it.name)}">
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="7.5" cy="15.5" r="4.5"/><path d="M21 2l-9.6 9.6"/><path d="M15.5 7.5l3 3L22 7l-3-3"/></svg>
                </button>` : ''}
              <button class="micro-btn ${node1Svc ? 'managed' : ''}" data-action="logs" type="button" title="${node1Svc ? 'Logs en vivo y reinicio' : 'Inspeccionar salud'}" aria-label="Logs y salud de ${esc(it.name)}">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>
              </button>
            </div>
          </div>
        </article>`;
    }).join('');
  }

  $('#services-grid')?.addEventListener('click', (e) => {
    const card = e.target.closest('.svc-card');
    if (!card) return;
    const item = state.items.find((x) => String(x.id) === card.dataset.itemId);
    if (!item) return;

    const btn = e.target.closest('[data-action]');
    if (!btn) return;
    const action = btn.dataset.action;
    if (action === 'open') {
      openService(item);
    } else if (action === 'vault') {
      e.stopPropagation();
      openVaultPopover(item, btn);
    } else if (action === 'logs') {
      e.stopPropagation();
      openServiceDrawer(item);
    }
  });

  $('#services-grid')?.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    const main = e.target.closest('.svc-main');
    const card = e.target.closest('.svc-card');
    if (!main || !card) return;
    const item = state.items.find((x) => String(x.id) === card.dataset.itemId);
    if (item) openService(item);
  });

  /* ---------------- Popover Rápido de Bóveda ---------------- */
  function openVaultPopover(item, anchorEl) {
    const pop = $('#vault-popover');
    if (!pop) return;
    $('#pop-title').textContent = `${item.icon || '🔑'} ${item.name}`;
    $('#pop-body').innerHTML = `
      ${item.username ? `
        <div class="pop-row">
          <span class="pop-val mono">${esc(item.username)}</span>
          <button class="btn btn-subtle btn-xs" id="pop-copy-user" type="button">Usuario</button>
        </div>` : ''}
      <div class="pop-row">
        <span class="pop-val mono" id="pop-pass-mask">••••••••••••</span>
        <button class="btn btn-primary btn-xs" id="pop-copy-pass" type="button">Copiar clave</button>
      </div>
      <div class="pop-hint">Auto-borrado del portapapeles en 30 s</div>
      <button class="ghost-btn sm" id="pop-edit-item" type="button">Editar en Bóveda</button>
    `;

    pop.classList.remove('hidden');
    const rect = anchorEl.getBoundingClientRect();
    const popW = 280;
    const left = Math.min(window.innerWidth - popW - 12, Math.max(12, rect.right - popW));
    const top = Math.min(window.innerHeight - 190, rect.bottom + 8);
    pop.style.left = `${left}px`;
    pop.style.top = `${top}px`;

    $('#pop-copy-user')?.addEventListener('click', () => {
      copyText(item.username, { label: `Usuario de ${item.name} copiado` });
    });

    $('#pop-copy-pass')?.addEventListener('click', async (ev) => {
      const btn = ev.currentTarget;
      btn.disabled = true;
      btn.textContent = '…';
      try {
        const res = await api(`/api/items/${item.id}/reveal`, { method: 'POST' });
        await copyText(res.password || '', { secret: true, label: `Clave de ${item.name} copiada` });
        closeVaultPopover();
      } catch (err) {
        toast(`Error al revelar clave: ${err.message}`);
      } finally {
        btn.disabled = false;
        btn.textContent = 'Copiar clave';
      }
    });

    $('#pop-edit-item')?.addEventListener('click', () => {
      closeVaultPopover();
      openVaultItemForm(item);
    });
  }

  function closeVaultPopover() {
    $('#vault-popover')?.classList.add('hidden');
  }

  $('#pop-close')?.addEventListener('click', closeVaultPopover);
  document.addEventListener('click', (e) => {
    const pop = $('#vault-popover');
    if (!pop || pop.classList.contains('hidden')) return;
    if (!pop.contains(e.target) && !e.target.closest('[data-action="vault"]')) {
      closeVaultPopover();
    }
  });

  /* ---------------- Drawer Lateral: Logs en Vivo + Reinicio 2 Pasos ---------------- */
  async function openServiceDrawer(itemOrSvcName) {
    let item = null;
    let svcName = null;
    if (typeof itemOrSvcName === 'string') {
      svcName = itemOrSvcName;
      item = state.items.find((x) => resolveNode1Service(x) === svcName) || null;
    } else {
      item = itemOrSvcName;
      svcName = resolveNode1Service(item);
    }

    state.drawerItem = item;
    state.drawerService = svcName;
    disarmRestart();

    const title = item ? `${item.icon || ''} ${item.name}`.trim() : svcName;
    $('#drawer-title').textContent = title || 'Servicio';
    $('#drawer-kicker').textContent = svcName ? `NODO 1 · CONTENEDOR ${svcName.toUpperCase()}` : 'INSPECCIÓN DE SERVICIO';

    const st = item ? (state.statuses[String(item.id)] || {}) : {};
    const metaBadges = [];
    if (st.status) {
      metaBadges.push(`<span class="badge ${st.status === 'online' ? 'ok' : 'bad'}">${st.status.toUpperCase()}${st.latency_ms ? ` · ${st.latency_ms} ms` : ''}</span>`);
    }
    if (svcName) metaBadges.push(`<span class="badge blue mono">${esc(svcName)}</span>`);
    if (item?.lan_url) metaBadges.push(`<span class="badge mono">${esc(item.lan_url.replace(/^https?:\/\//, ''))}</span>`);
    $('#drawer-meta').innerHTML = metaBadges.join('');

    const restartBtn = $('#drawer-restart-btn');
    const refreshBtn = $('#drawer-refresh-logs');
    if (restartBtn) restartBtn.classList.toggle('hidden', !svcName);
    if (refreshBtn) refreshBtn.classList.toggle('hidden', !svcName);
    $('#drawer-feedback')?.classList.add('hidden');

    $('#drawer-backdrop')?.classList.remove('hidden');

    if (svcName) {
      await fetchDrawerLogs(svcName);
    } else {
      $('#drawer-log-source').textContent = 'Servicio externo / sin contenedor Nodo 1';
      $('#drawer-logs').textContent = [
        `Servicio: ${item?.name || '—'}`,
        `Categoría: ${item?.category || '—'}`,
        `URL LAN: ${item?.lan_url || '—'}`,
        `URL Tailscale: ${item?.vpn_url || 'Solo LAN'}`,
        `Sonda HTTP: ${item?.health_url || '—'}`,
        `Estado actual: ${st.status || 'sin sonda'}`,
        '',
        'Notas:',
        item?.notes || 'Sin notas registradas.',
      ].join('\n');
    }
  }

  async function fetchDrawerLogs(svcName) {
    $('#drawer-log-source').textContent = 'Consultando Sentinel / Docker…';
    $('#drawer-logs').textContent = 'Cargando últimas 60 líneas…';
    try {
      const data = await api(`/api/nexus/ops/logs/${encodeURIComponent(svcName)}?tail=60`);
      const srcLabel = data.source === 'docker_socket' ? 'Docker socket directo' : 'Telemetría Sentinel AI';
      $('#drawer-log-source').textContent = `${srcLabel} · ${data.count ?? 0} líneas · ${fmtClock(data.generated_at)}`;
      const lines = data.lines || [];
      if (data.container) {
        const c = data.container;
        const badge = `<span class="badge ${c.running ? 'ok' : 'bad'}">${esc(c.status || 'unknown')}</span>`;
        if (!$('#drawer-meta').innerHTML.includes(c.status || '')) {
          $('#drawer-meta').insertAdjacentHTML('beforeend', badge);
        }
      }
      $('#drawer-logs').textContent = lines.length
        ? lines.join('\n')
        : 'Sin eventos ni incidencias recientes para este servicio. Contenedor estable.';
    } catch (err) {
      $('#drawer-log-source').textContent = 'Error al consultar logs';
      $('#drawer-logs').textContent = `No se pudieron obtener logs de ${svcName}: ${err.message}`;
    }
  }

  function disarmRestart() {
    state.restartArmed = false;
    clearTimeout(state.restartArmTimer);
    const btn = $('#drawer-restart-btn');
    if (btn) {
      btn.classList.remove('armed');
      btn.disabled = false;
      btn.textContent = 'Reiniciar servicio';
    }
  }

  $('#drawer-refresh-logs')?.addEventListener('click', () => {
    if (state.drawerService) fetchDrawerLogs(state.drawerService);
  });

  $('#drawer-restart-btn')?.addEventListener('click', async () => {
    const svc = state.drawerService;
    if (!svc) return;
    const btn = $('#drawer-restart-btn');
    const fb = $('#drawer-feedback');

    if (!state.restartArmed) {
      state.restartArmed = true;
      btn.classList.add('armed');
      btn.textContent = '¿Confirmar reinicio?';
      clearTimeout(state.restartArmTimer);
      state.restartArmTimer = setTimeout(disarmRestart, 5000);
      return;
    }

    clearTimeout(state.restartArmTimer);
    state.restartArmed = false;
    btn.classList.remove('armed');
    btn.disabled = true;
    btn.textContent = 'Reiniciando…';

    try {
      const res = await api(`/api/nexus/ops/restart/${encodeURIComponent(svc)}`, { method: 'POST' });
      fb.classList.remove('hidden', 'err');
      if (res.ok) {
        fb.textContent = `✔ Reinicio ejecutado para ${svc} (${fmtClock(res.ts)}). Actualizando logs…`;
        toast(`Servicio ${svc} reiniciado`, 2800, 'ok');
        setTimeout(() => {
          fetchDrawerLogs(svc);
          loadStatuses();
          loadOverview(true);
        }, 1800);
      } else {
        fb.classList.add('err');
        fb.textContent = `✖ Error al reiniciar ${svc}: ${res.error || JSON.stringify(res.detail || {})}`;
        toast(`Error al reiniciar ${svc}`, 3000, 'err');
      }
    } catch (err) {
      fb.classList.remove('hidden');
      fb.classList.add('err');
      fb.textContent = `✖ Fallo de red/API: ${err.message}`;
    } finally {
      btn.disabled = false;
      btn.textContent = 'Reiniciar servicio';
    }
  });

  function closeDrawer() {
    disarmRestart();
    $('#drawer-backdrop')?.classList.add('hidden');
  }
  $('#drawer-close')?.addEventListener('click', closeDrawer);
  $('#drawer-backdrop')?.addEventListener('click', (e) => {
    if (e.target.id === 'drawer-backdrop') closeDrawer();
  });

  /* ---------------- VISTA 2: Oficina IA — Consola + Propuestas + Backups ---------------- */
  $('#director-mode-toggle')?.addEventListener('click', (e) => {
    const btn = e.target.closest('.seg-btn');
    if (!btn) return;
    state.directorMode = btn.dataset.mode;
    $$('#director-mode-toggle .seg-btn').forEach((b) => b.classList.toggle('active', b === btn));
    const isGit = state.directorMode === 'gitops_prompt';
    $('#director-mode-hint').textContent = isGit
      ? 'Modo GitOps /dev · propone y aplica cambios con auditoría y commit'
      : 'Modo consulta · sin modificar archivos del repositorio';
    $('#director-prompt-input').placeholder = isGit
      ? 'Ej: Añade comentario de documentación en docker/nexus/README.md…'
      : 'Ej: Resume el estado del SSD de Nodo 1 y las anomalías de las últimas 24 h…';
    $('#director-send-btn').textContent = isGit ? 'Ejecutar GitOps' : 'Enviar al Director';
  });

  $('#director-prompt-input')?.addEventListener('keydown', (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
      e.preventDefault();
      $('#director-console-form')?.requestSubmit();
    }
  });

  $('#director-console-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const input = $('#director-prompt-input');
    const prompt = input.value.trim();
    if (!prompt) return;

    const btn = $('#director-send-btn');
    const out = $('#director-output');
    const isGit = state.directorMode === 'gitops_prompt';

    btn.disabled = true;
    btn.textContent = isGit ? 'Aplicando GitOps…' : 'Consultando…';
    out.classList.remove('hidden', 'ok', 'err');
    out.textContent = 'Esperando respuesta de HomeLab-Director…';

    try {
      const res = await api('/api/nexus/ops/action', {
        method: 'POST',
        body: JSON.stringify({ action: state.directorMode, prompt }),
      });
      out.classList.add(res.ok ? 'ok' : 'err');
      const lines = [];
      if (res.commit_hash) lines.push(`✔ Commit generado: ${res.commit_hash}`);
      const r = res.result;
      if (typeof r === 'string') {
        lines.push(r);
      } else if (r && typeof r === 'object') {
        const msg = r.summary || r.message || r.response || r.output || r.diagnosis || r.error;
        lines.push(msg ? String(msg) : JSON.stringify(r, null, 2).slice(0, 900));
      }
      out.textContent = lines.filter(Boolean).join('\n') || (res.ok ? 'Directiva recibida por el Director.' : 'Sin respuesta válida.');
      if (res.ok) {
        input.value = '';
        toast(res.commit_hash ? `GitOps aplicado · ${String(res.commit_hash).slice(0, 8)}` : 'Directiva enviada al Director');
        setTimeout(() => { loadOverview(true); loadActivity(true); }, 1500);
      }
    } catch (err) {
      out.classList.add('err');
      out.textContent = `✖ Error: ${err.message}`;
    } finally {
      btn.disabled = false;
      btn.textContent = isGit ? 'Ejecutar GitOps' : 'Enviar al Director';
    }
  });

  $('#refresh-office-side')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.classList.add('spinning');
    await Promise.allSettled([loadOverview(true), loadActivity(true)]);
    btn.classList.remove('spinning');
  });

  function renderOfficeSide() {
    const corp = state.overview?.corp || {};

    // Commits recientes
    const commitsEl = $('#recent-commits-list');
    if (commitsEl) {
      const commits = corp.recent_commits || [];
      if (!commits.length) {
        commitsEl.innerHTML = '<div class="row-sub">Sin commits GitOps recientes.</div>';
      } else {
        commitsEl.innerHTML = commits.slice(0, 4).map((c) => `
          <div class="commit-row">
            <span class="commit-hash">${esc(String(c.commit_hash || 'gitops').slice(0, 7))}</span>
            <div class="row-main">
              <div class="row-title">${esc(c.summary || 'Cambio GitOps')}</div>
              <div class="row-sub">${esc(c.requested_by || 'GitOps')} · ${fmtRelative(c.created_at)}</div>
            </div>
            <span class="badge ${c.rollback ? 'warn' : 'ok'}">${c.rollback ? 'rollback' : esc(c.status || 'ok')}</span>
          </div>`).join('');
      }
    }

    // Propuestas de Architect
    const propEl = $('#proposals-list');
    if (propEl) {
      const props = corp.pending_proposals || [];
      if (!props.length) {
        propEl.innerHTML = '<div class="clean-state">✔ Sistema óptimo · Sin propuestas pendientes</div>';
      } else {
        propEl.innerHTML = props.map((p) => `
          <div class="proposal-row">
            <div class="row-main">
              <div class="row-title">${esc(p.title || `Propuesta #${p.id}`)}</div>
              <div class="row-sub mono">#${p.id} · ${esc(p.action || 'mejora')} · ${fmtRelative(p.created_at)}</div>
            </div>
            <button class="btn btn-success btn-xs" data-approve-proposal="${p.id}" type="button">Aprobar ahora</button>
          </div>`).join('');
      }
    }

    renderBackupsList();
  }

  function renderBackupsList() {
    const el = $('#backups-list');
    if (!el) return;
    const bkpEvents = state.activity.filter((ev) => ev.category === 'backup_321').slice(0, 4);
    if (bkpEvents.length) {
      el.innerHTML = bkpEvents.map((b) => `
        <div class="backup-row">
          <div class="row-main">
            <div class="row-title">${esc((b.meta?.name || b.title || '').replace('Respaldo 3-2-1 · ', ''))}</div>
            <div class="row-sub">${esc(b.summary || '')} · ${fmtDateShort(b.ts)}</div>
          </div>
          <span class="badge ${String(b.status).toLowerCase() === 'verified' ? 'ok' : 'warn'}">${esc(b.status || 'ok')}</span>
        </div>`).join('');
      return;
    }
    const last = state.overview?.corp?.last_backup;
    if (last) {
      el.innerHTML = `
        <div class="backup-row">
          <div class="row-main">
            <div class="row-title">${esc(last.name || 'Último respaldo')}</div>
            <div class="row-sub">${last.size_mb ?? '—'} MB · ${fmtDateShort(last.created_at)}</div>
          </div>
          <span class="badge ${String(last.integrity).toLowerCase() === 'verified' ? 'ok' : 'warn'}">${esc(last.integrity || 'ok')}</span>
        </div>`;
    } else {
      el.innerHTML = '<div class="row-sub">Sin historial de respaldos disponible.</div>';
    }
  }

  $('#proposals-list')?.addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-approve-proposal]');
    if (!btn) return;
    const pid = Number(btn.dataset.approveProposal);
    if (!btn.dataset.armed) {
      btn.dataset.armed = '1';
      btn.textContent = '¿Confirmar?';
      setTimeout(() => {
        if (btn.isConnected && btn.dataset.armed) {
          delete btn.dataset.armed;
          btn.textContent = 'Aprobar ahora';
        }
      }, 4500);
      return;
    }
    delete btn.dataset.armed;
    btn.disabled = true;
    btn.textContent = 'Aplicando…';
    try {
      const res = await api('/api/nexus/ops/action', {
        method: 'POST',
        body: JSON.stringify({ action: 'apply_proposal', proposal_id: pid }),
      });
      toast(res.ok ? `Propuesta #${pid} aprobada` : `Error aprobando #${pid}`, 3000);
      await Promise.allSettled([loadOverview(true), loadActivity(true)]);
    } catch (err) {
      toast(`No se pudo aprobar #${pid}: ${err.message}`);
      btn.disabled = false;
      btn.textContent = 'Aprobar ahora';
    }
  });

  /* ---------------- VISTA 3: Operaciones + Timeline Vivo ---------------- */
  async function runOpsAction(actionName, label = actionName) {
    const wrap = $('#ops-console-wrap');
    const out = $('#ops-console-output');
    const lbl = $('#ops-console-label');
    const dot = $('#ops-console-dot');

    wrap?.classList.remove('hidden');
    if (lbl) lbl.textContent = `Ejecutando: ${label}…`;
    if (dot) dot.style.background = 'var(--orange)';
    if (out) out.textContent = `[${new Date().toLocaleTimeString('es-DO')}] Enviando solicitud ${actionName}…`;

    try {
      const res = await api('/api/nexus/ops/action', {
        method: 'POST',
        body: JSON.stringify({ action: actionName }),
      });
      if (lbl) lbl.textContent = `${label} · ${res.ok ? 'Completado' : 'Con incidencias'} (${fmtClock(res.ts)})`;
      if (dot) dot.style.background = res.ok ? 'var(--green)' : 'var(--red)';
      const formatted = res.summary
        ? `${res.summary}\n\n${JSON.stringify(res.detail || {}, null, 2)}`
        : JSON.stringify(res.detail || res, null, 2);
      if (out) out.textContent = formatted.slice(0, 4000);
      toast(res.ok ? `${label} completado` : `${label} devolvió error`, 3000, res.ok ? 'ok' : 'err');
      await Promise.allSettled([loadOverview(true), loadActivity(true)]);
    } catch (err) {
      if (lbl) lbl.textContent = `${label} · Error`;
      if (dot) dot.style.background = 'var(--red)';
      if (out) out.textContent = `Error ejecutando ${actionName}: ${err.message}`;
      toast(`Error: ${err.message}`, 3200, 'err');
    }
  }

  $$('[data-ops-action]').forEach((card) => {
    card.addEventListener('click', () => {
      const action = card.dataset.opsAction;
      const needsConfirm = card.dataset.confirm === 'true';
      const title = card.querySelector('strong')?.textContent || action;
      const cta = card.querySelector('.ops-action-cta');

      if (needsConfirm && !card.dataset.armed) {
        card.dataset.armed = '1';
        card.classList.add('armed');
        const orig = cta.textContent;
        card.dataset.origCta = orig;
        cta.textContent = 'Confirmar';
        setTimeout(() => {
          if (card.dataset.armed) {
            delete card.dataset.armed;
            card.classList.remove('armed');
            cta.textContent = card.dataset.origCta || 'Ejecutar';
          }
        }, 4500);
        return;
      }

      if (card.dataset.armed) {
        delete card.dataset.armed;
        card.classList.remove('armed');
        cta.textContent = card.dataset.origCta || 'Ejecutar';
      }
      runOpsAction(action, title);
    });
  });

  $('#ops-console-clear')?.addEventListener('click', () => {
    $('#ops-console-wrap')?.classList.add('hidden');
  });

  $('#open-vault-manager')?.addEventListener('click', openVaultManager);

  function mapActivityCategory(cat) {
    if (cat === 'git_change') return 'GitOps';
    if (cat === 'backup_321') return 'Backups';
    if (cat === 'sentinel_repair') return 'Sentinel';
    return 'IA Corp';
  }

  function badgeClassForActivity(cat) {
    if (cat === 'git_change') return 'purple';
    if (cat === 'backup_321') return 'ok';
    if (cat === 'sentinel_repair') return 'warn';
    return 'blue';
  }

  function syncTimelineFilterPills() {
    $$('#timeline-filters .cat-pill').forEach((p) => {
      p.classList.toggle('active', p.dataset.act === state.activityFilter);
    });
  }

  $('#timeline-filters')?.addEventListener('click', (e) => {
    const pill = e.target.closest('.cat-pill');
    if (!pill) return;
    state.activityFilter = pill.dataset.act;
    syncTimelineFilterPills();
    renderTimeline();
  });

  $('#refresh-timeline-btn')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.classList.add('spinning');
    await loadActivity(true);
    btn.classList.remove('spinning');
  });

  function renderTimeline() {
    const el = $('#activity-timeline');
    const badge = $('#ops-sources-badge');
    if (badge) {
      const s = state.activitySources || {};
      badge.textContent = `Sentinel: ${s.sentinel ? 'ON' : 'OFF'} · Corp API: ${s.corp_api ? 'ON' : 'OFF'}`;
    }
    if (!el) return;

    const list = state.activity.filter((ev) => {
      if (state.activityFilter === 'Todo') return true;
      return mapActivityCategory(ev.category) === state.activityFilter;
    });

    if (!list.length) {
      el.innerHTML = '<div class="clean-state">Sin eventos registrados para este filtro.</div>';
      return;
    }

    el.innerHTML = list.map((ev) => {
      const group = mapActivityCategory(ev.category);
      const bCls = badgeClassForActivity(ev.category);
      const stLower = String(ev.status || '').toLowerCase();
      const stCls = ['ok', 'verified', 'completed', 'applied', 'success'].includes(stLower)
        ? 'ok'
        : (['failed', 'error', 'crit', 'critical'].includes(stLower) ? 'bad' : 'warn');
      return `
        <div class="tl-item">
          <div class="tl-time" title="${esc(fmtDateShort(ev.ts))}">${esc(fmtClock(ev.ts))}</div>
          <div class="tl-body">
            <div class="tl-top">
              <span class="badge ${bCls}">${esc(group)}</span>
              <span class="tl-title">${esc(ev.title || 'Evento')}</span>
              <span class="tl-source">· ${esc(ev.source || '')}</span>
            </div>
            <div class="tl-summary">${esc(ev.summary || '')}</div>
          </div>
          <span class="badge ${stCls}">${esc(ev.status || 'ok')}</span>
        </div>`;
    }).join('');
  }

  /* ---------------- CRUD Bóveda de Credenciales (Modal Limpio) ---------------- */
  function openVaultManager() {
    const renderList = (q = '') => {
      const needle = q.trim().toLowerCase();
      const rows = state.items.filter((it) => {
        if (!needle) return true;
        return `${it.name} ${it.category} ${it.username} ${it.lan_url}`.toLowerCase().includes(needle);
      });
      const listEl = $('#vault-mgr-list');
      if (!listEl) return;
      listEl.innerHTML = rows.map((it) => `
        <div class="vault-mgr-row">
          <div class="row-main">
            <div class="row-title">${esc(it.icon || '🔗')} ${esc(it.name)}</div>
            <div class="row-sub mono">${esc(it.username || 'sin usuario')} · ${esc(it.category)}</div>
          </div>
          <div class="svc-actions">
            <button class="btn btn-subtle btn-xs" data-vm-copy="${it.id}" type="button">Copiar clave</button>
            <button class="btn btn-subtle btn-xs" data-vm-edit="${it.id}" type="button">Editar</button>
            <button class="btn btn-danger btn-xs" data-vm-del="${it.id}" type="button">Eliminar</button>
          </div>
        </div>`).join('') || '<div class="row-sub">Sin resultados en la bóveda.</div>';
    };

    openModal('Bóveda de Credenciales Cifrada', `
      <div class="vault-mgr-top">
        <input id="vault-mgr-search" class="vault-mgr-search" type="search" placeholder="Filtrar servicios o usuarios…" autocomplete="off">
        <button id="vault-mgr-new" class="btn btn-primary btn-sm" type="button">+ Nuevo acceso</button>
      </div>
      <div id="vault-mgr-list" class="vault-mgr-list"></div>
    `);
    renderList();

    $('#vault-mgr-search')?.addEventListener('input', (e) => renderList(e.target.value));
    $('#vault-mgr-new')?.addEventListener('click', () => openVaultItemForm(null, true));

    $('#vault-mgr-list')?.addEventListener('click', async (e) => {
      const copyBtn = e.target.closest('[data-vm-copy]');
      if (copyBtn) {
        const id = Number(copyBtn.dataset.vmCopy);
        const it = state.items.find((x) => x.id === id);
        try {
          const res = await api(`/api/items/${id}/reveal`, { method: 'POST' });
          await copyText(res.password || '', { secret: true, label: `Clave de ${it?.name || 'servicio'} copiada` });
        } catch (err) {
          toast(`Error: ${err.message}`);
        }
        return;
      }

      const editBtn = e.target.closest('[data-vm-edit]');
      if (editBtn) {
        const it = state.items.find((x) => x.id === Number(editBtn.dataset.vmEdit));
        if (it) openVaultItemForm(it, true);
        return;
      }

      const delBtn = e.target.closest('[data-vm-del]');
      if (delBtn) {
        const id = Number(delBtn.dataset.vmDel);
        if (!delBtn.dataset.armed) {
          delBtn.dataset.armed = '1';
          delBtn.classList.add('armed');
          delBtn.textContent = '¿Seguro?';
          setTimeout(() => {
            if (delBtn.isConnected && delBtn.dataset.armed) {
              delete delBtn.dataset.armed;
              delBtn.classList.remove('armed');
              delBtn.textContent = 'Eliminar';
            }
          }, 4000);
          return;
        }
        try {
          await api(`/api/items/${id}`, { method: 'DELETE' });
          await loadItems();
          renderList($('#vault-mgr-search')?.value || '');
          toast('Acceso eliminado de la bóveda');
        } catch (err) {
          toast(`Error al eliminar: ${err.message}`);
        }
      }
    });
  }

  function openVaultItemForm(item = null, returnToMgr = false) {
    const isEdit = Boolean(item);
    const catOpts = CATEGORY_OPTIONS.map((c) =>
      `<option value="${esc(c)}" ${item?.category === c ? 'selected' : ''}>${esc(c)}</option>`
    ).join('');

    openModal(isEdit ? `Editar · ${item.name}` : 'Nuevo acceso en Bóveda', `
      <form id="vault-item-form" class="vault-form-grid">
        <label class="field">
          <span>Nombre</span>
          <input name="name" required value="${esc(item?.name || '')}" placeholder="Ej. Jellyfin">
        </label>
        <label class="field">
          <span>Categoría</span>
          <select name="category">${catOpts}</select>
        </label>
        <label class="field">
          <span>Icono (emoji)</span>
          <input name="icon" maxlength="8" value="${esc(item?.icon || '🔗')}">
        </label>
        <label class="field">
          <span>Usuario</span>
          <input name="username" value="${esc(item?.username || '')}" placeholder="admin">
        </label>
        <label class="field full">
          <span>Contraseña ${isEdit ? '(dejar vacía para conservar la actual)' : ''}</span>
          <input name="password" type="password" autocomplete="new-password" placeholder="••••••••••••••••">
        </label>
        <label class="field">
          <span>URL LAN Casa</span>
          <input name="lan_url" value="${esc(item?.lan_url || '')}" placeholder="http://192.168.1.3:8096">
        </label>
        <label class="field">
          <span>URL Tailscale</span>
          <input name="vpn_url" value="${esc(item?.vpn_url || '')}" placeholder="http://100.98.35.64:8096">
        </label>
        <label class="field full">
          <span>URL de salud (opcional)</span>
          <input name="health_url" value="${esc(item?.health_url || '')}" placeholder="http://192.168.1.3:8096/health">
        </label>
        <label class="field full">
          <span>Notas</span>
          <textarea name="notes" rows="2">${esc(item?.notes || '')}</textarea>
        </label>
        <label class="field full" style="flex-direction:row;align-items:center;gap:8px;">
          <input name="is_favorite" type="checkbox" style="width:auto" ${item?.is_favorite ? 'checked' : ''}>
          <span>Marcar como favorito</span>
        </label>
        <div class="modal-actions full">
          <button class="btn btn-secondary btn-sm" id="vault-form-cancel" type="button">Cancelar</button>
          <button class="btn btn-primary btn-sm" type="submit">${isEdit ? 'Guardar cambios' : 'Crear acceso'}</button>
        </div>
      </form>
    `);

    $('#vault-form-cancel')?.addEventListener('click', () => {
      if (returnToMgr) openVaultManager();
      else closeModal();
    });

    $('#vault-item-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      const fd = new FormData(e.currentTarget);
      const payload = {
        name: String(fd.get('name') || '').trim(),
        category: String(fd.get('category') || 'IA & Control'),
        icon: String(fd.get('icon') || '🔗').trim() || '🔗',
        username: String(fd.get('username') || '').trim(),
        password: String(fd.get('password') || ''),
        lan_url: String(fd.get('lan_url') || '').trim(),
        vpn_url: String(fd.get('vpn_url') || '').trim(),
        health_url: String(fd.get('health_url') || '').trim(),
        notes: String(fd.get('notes') || '').trim(),
        is_favorite: fd.get('is_favorite') === 'on',
      };
      try {
        if (isEdit) {
          await api(`/api/items/${item.id}`, { method: 'PUT', body: JSON.stringify(payload) });
          toast(`${payload.name} actualizado`);
        } else {
          await api('/api/items', { method: 'POST', body: JSON.stringify(payload) });
          toast(`${payload.name} añadido a la bóveda`);
        }
        await loadItems();
        loadStatuses();
        if (returnToMgr) openVaultManager();
        else closeModal();
      } catch (err) {
        toast(`Error al guardar: ${err.message}`);
      }
    });
  }

  /* ---------------- Modal Genérico ---------------- */
  function openModal(title, html) {
    $('#modal-title').textContent = title;
    $('#modal-body').innerHTML = html;
    $('#modal-backdrop')?.classList.remove('hidden');
  }
  function closeModal() {
    $('#modal-backdrop')?.classList.add('hidden');
  }
  window.nexusOpenModal = openModal;
  window.nexusCloseModal = closeModal;
  $('#modal-close')?.addEventListener('click', closeModal);
  $('#modal-backdrop')?.addEventListener('click', (e) => {
    if (e.target.id === 'modal-backdrop') closeModal();
  });

  /* ---------------- Paleta de Comandos Global Cmd+K (Spotlight) ---------------- */
  function buildCmdkEntries(rawQuery) {
    const q = (rawQuery || '').trim().toLowerCase();
    const entries = [];

    // 1) Intenciones prefijadas: "clave <svc>" / "pass <svc>"
    const keyMatch = q.match(/^(clave|pass|password|contraseña|secreto)\s*(.*)$/);
    if (keyMatch) {
      const target = keyMatch[2].trim();
      state.items
        .filter((it) => !target || it.name.toLowerCase().includes(target) || (it.username || '').toLowerCase().includes(target))
        .slice(0, 8)
        .forEach((it) => {
          entries.push({
            icon: '🔑',
            title: `Copiar clave · ${it.name}`,
            sub: it.username ? `Usuario: ${it.username} · auto-borrado 30 s` : 'Auto-borrado en 30 s',
            tag: 'Bóveda',
            run: async () => {
              try {
                const res = await api(`/api/items/${it.id}/reveal`, { method: 'POST' });
                await copyText(res.password || '', { secret: true, label: `Clave de ${it.name} copiada` });
              } catch (err) {
                toast(`Error: ${err.message}`);
              }
            },
          });
        });
      return entries;
    }

    // 2) Intención prefijada: "logs <svc>"
    const logMatch = q.match(/^(logs?|terminal|salud)\s*(.*)$/);
    if (logMatch) {
      const target = logMatch[2].trim();
      const matchedServices = Array.from(NODE1_SERVICES).filter((s) => !target || s.includes(target));
      matchedServices.slice(0, 8).forEach((svc) => {
        entries.push({
          icon: '⌘',
          title: `Ver logs · ${svc}`,
          sub: 'Abrir drawer de logs en vivo y reinicio',
          tag: 'Logs',
          run: () => openServiceDrawer(svc),
        });
      });
      return entries;
    }

    // 3) Acciones globales + Red + Vistas
    const staticCmds = [
      {
        keys: 'tailscale vpn remoto red cambiar',
        icon: '🌐',
        title: 'Cambiar red a Remoto Tailscale',
        sub: 'Usar URLs 100.x en todas las tarjetas',
        tag: 'Red',
        run: () => setNetwork('vpn'),
      },
      {
        keys: 'lan casa local red cambiar',
        icon: '🏠',
        title: 'Cambiar red a LAN Casa',
        sub: 'Usar URLs 192.168.1.x en todas las tarjetas',
        tag: 'Red',
        run: () => setNetwork('lan'),
      },
      {
        keys: 'auditar sentinel sondas 15 salud',
        icon: '🛡️',
        title: 'Auditar 15 Sondas Sentinel',
        sub: 'Ejecuta verificación L7 inmediata en Operaciones',
        tag: 'Acción',
        run: () => { switchTab('ops'); runOpsAction('sentinel_audit', 'Auditar 15 Sondas Sentinel'); },
      },
      {
        keys: 'backup respaldo 3-2-1 copia',
        icon: '💾',
        title: 'Ejecutar Respaldo 3-2-1 Ahora',
        sub: 'Lanza copia crítica verificada hacia Nodo 2',
        tag: 'Acción',
        run: () => { switchTab('ops'); runOpsAction('backup_321', 'Respaldo 3-2-1'); },
      },
      {
        keys: 'cache limpiar docker ssd espacio',
        icon: '🧹',
        title: 'Limpiar Caché Docker (SSD Nodo 1)',
        sub: 'Libera build cache seguro vía Sentinel',
        tag: 'Acción',
        run: () => { switchTab('ops'); runOpsAction('clean_cache', 'Limpiar Caché Docker'); },
      },
      {
        keys: 'ronda director oficina corp convocar',
        icon: '⚡',
        title: 'Convocar Ronda General del Director',
        sub: 'Abre Oficina IA y dispara ronda de los 8 agentes',
        tag: 'Oficina IA',
        run: () => {
          document.querySelector('[data-tab="office"]')?.click();
          setTimeout(() => $('#office-convene')?.click(), 120);
        },
      },
      {
        keys: 'boveda credenciales claves passwords gestionar',
        icon: '🔐',
        title: 'Gestionar Bóveda de Credenciales',
        sub: 'Crear, editar o eliminar accesos cifrados',
        tag: 'Bóveda',
        run: () => openVaultManager(),
      },
      {
        keys: 'vista centro inicio servicios pulso',
        icon: '⊞',
        title: 'Ir a Vista Centro',
        sub: 'Pulso en vivo y cuadrícula de servicios',
        tag: 'Vista',
        run: () => switchTab('center'),
      },
      {
        keys: 'vista oficina ia director gitops',
        icon: '🏢',
        title: 'Ir a Vista Oficina IA',
        sub: 'Escenario animado, Consola Director y Propuestas',
        tag: 'Vista',
        run: () => document.querySelector('[data-tab="office"]')?.click(),
      },
      {
        keys: 'vista dev studio factory actions tickets pr',
        icon: '🛠️',
        title: 'Ir a Vista Dev Studio',
        sub: 'Tablero de tickets, consola SSE y flujo de PRs',
        tag: 'Dev Studio',
        run: () => switchTab('dev'),
      },
      {
        keys: 'nuevo ticket crear dev studio issue dispatch',
        icon: '➕',
        title: 'Nuevo Ticket · Dev Studio',
        sub: 'Crear ticket Markdown y despachar a GitHub Actions',
        tag: 'Dev Studio',
        run: () => window.nexusDevStudio?.openNewTicketModal?.(),
      },
      {
        keys: 'kill switch parar detener emergencia dev studio',
        icon: '🛑',
        title: 'Kill Switch · Dev Studio',
        sub: 'Bloquear o reanudar despachos de workers (2 pasos)',
        tag: 'Dev Studio',
        run: () => window.nexusDevStudio?.triggerKillSwitch?.(),
      },
      {
        keys: 'vista operaciones timeline actividad',
        icon: '⚡',
        title: 'Ir a Vista Operaciones',
        sub: 'Acciones reales y timeline vivo del clúster',
        tag: 'Vista',
        run: () => switchTab('ops'),
      },
    ];

    // 4) Servicios coincidentes
    const svcMatches = state.items.filter((it) => {
      if (!q) return it.is_favorite;
      return `${it.name} ${it.category} ${it.lan_url} ${it.notes}`.toLowerCase().includes(q);
    });

    svcMatches.slice(0, q ? 8 : 5).forEach((it) => {
      entries.push({
        icon: it.icon || '🔗',
        title: it.name,
        sub: activeUrl(it) || 'Solo LAN Casa',
        tag: state.net === 'lan' ? 'Abrir LAN' : 'Abrir VPN',
        run: () => openService(it),
      });
    });

    // Tickets recientes de Dev Studio (T-#id)
    const devTickets = window.nexusDevStudio?.getRecentTickets?.() || [];
    const ticketMatches = devTickets.filter((t) => {
      if (!q) return false;
      const hay = `t-#${t.id} t-${t.id} #${t.id} ticket ${t.title || ''} ${t.project_slug || ''} ${t.status || ''}`.toLowerCase();
      return hay.includes(q);
    });
    const ticketsToShow = q ? ticketMatches.slice(0, 6) : devTickets.slice(0, 3);
    ticketsToShow.forEach((t) => {
      entries.push({
        icon: '🎫',
        title: `T-#${t.id} · ${t.title || 'Ticket'}`,
        sub: `${t.project_slug || 'dev'} · ${t.status || 'backlog'}${t.pr_number ? ` · PR #${t.pr_number}` : ''}`,
        tag: 'Ticket',
        run: () => window.nexusDevStudio?.openTicketById?.(t.id),
      });
    });

    staticCmds
      .filter((c) => !q || c.keys.includes(q) || c.title.toLowerCase().includes(q))
      .slice(0, q ? 6 : 6)
      .forEach((c) => entries.push(c));

    // Si hay búsqueda de texto que coincide con algún servicio de Nodo 1, ofrecer también "Ver logs" y "Copiar clave"
    if (q && svcMatches.length > 0) {
      const top = svcMatches[0];
      const n1 = resolveNode1Service(top);
      if (n1) {
        entries.push({
          icon: '⌘',
          title: `Logs en vivo · ${top.name}`,
          sub: `Contenedor ${n1}`,
          tag: 'Logs',
          run: () => openServiceDrawer(top),
        });
      }
      if (top.has_password) {
        entries.push({
          icon: '🔑',
          title: `Copiar clave · ${top.name}`,
          sub: 'Auto-borrado del portapapeles en 30 s',
          tag: 'Bóveda',
          run: async () => {
            const res = await api(`/api/items/${top.id}/reveal`, { method: 'POST' });
            await copyText(res.password || '', { secret: true, label: `Clave de ${top.name} copiada` });
          },
        });
      }
    }

    return entries;
  }

  function openCmdk() {
    state.cmdkOpen = true;
    state.cmdkIndex = 0;
    $('#cmdk-backdrop')?.classList.remove('hidden');
    const inp = $('#cmdk-input');
    if (inp) {
      inp.value = '';
      renderCmdk('');
      requestAnimationFrame(() => inp.focus());
    }
  }

  function closeCmdk() {
    state.cmdkOpen = false;
    $('#cmdk-backdrop')?.classList.add('hidden');
  }

  function renderCmdk(query) {
    state.cmdkResults = buildCmdkEntries(query);
    if (state.cmdkIndex >= state.cmdkResults.length) state.cmdkIndex = 0;
    const list = $('#cmdk-list');
    if (!list) return;

    if (!state.cmdkResults.length) {
      list.innerHTML = '<div class="cmdk-empty">Sin coincidencias. Prueba "clave nextcloud", "logs jellyfin", "tailscale" o "backup".</div>';
      return;
    }

    list.innerHTML = state.cmdkResults.map((item, idx) => `
      <button class="cmdk-item ${idx === state.cmdkIndex ? 'selected' : ''}" data-cmdk-idx="${idx}" type="button" role="option" aria-selected="${idx === state.cmdkIndex}">
        <div class="cmdk-item-left">
          <div class="cmdk-ico">${esc(item.icon)}</div>
          <div class="cmdk-text">
            <div class="cmdk-title">${esc(item.title)}</div>
            <div class="cmdk-sub">${esc(item.sub)}</div>
          </div>
        </div>
        <span class="cmdk-tag">${esc(item.tag)}</span>
      </button>`).join('');
  }

  function executeCmdk(index) {
    const entry = state.cmdkResults[index];
    if (!entry) return;
    closeCmdk();
    entry.run();
  }

  $('#spotlight-trigger')?.addEventListener('click', openCmdk);
  $('#bottom-cmdk-btn')?.addEventListener('click', openCmdk);
  $('#cmdk-backdrop')?.addEventListener('click', (e) => {
    if (e.target.id === 'cmdk-backdrop') closeCmdk();
  });
  $('#cmdk-input')?.addEventListener('input', (e) => {
    state.cmdkIndex = 0;
    renderCmdk(e.target.value);
  });
  $('#cmdk-list')?.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-cmdk-idx]');
    if (btn) executeCmdk(Number(btn.dataset.cmdkIdx));
  });

  document.addEventListener('keydown', (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      if (state.cmdkOpen) closeCmdk();
      else openCmdk();
      return;
    }

    if (state.cmdkOpen) {
      if (e.key === 'Escape') {
        e.preventDefault();
        closeCmdk();
      } else if (e.key === 'ArrowDown') {
        e.preventDefault();
        if (state.cmdkResults.length) {
          state.cmdkIndex = (state.cmdkIndex + 1) % state.cmdkResults.length;
          renderCmdk($('#cmdk-input')?.value || '');
          $('#cmdk-list .cmdk-item.selected')?.scrollIntoView({ block: 'nearest' });
        }
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        if (state.cmdkResults.length) {
          state.cmdkIndex = (state.cmdkIndex - 1 + state.cmdkResults.length) % state.cmdkResults.length;
          renderCmdk($('#cmdk-input')?.value || '');
          $('#cmdk-list .cmdk-item.selected')?.scrollIntoView({ block: 'nearest' });
        }
      } else if (e.key === 'Enter') {
        e.preventDefault();
        executeCmdk(state.cmdkIndex);
      }
      return;
    }

    if (e.key === 'Escape') {
      closeVaultPopover();
      closeDrawer();
      closeModal();
    }
  });

  /* ---------------- Service Worker (PWA) ---------------- */
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js').catch(() => {});
  }

  /* ---------------- Arranque ---------------- */
  checkAuth();
})();
