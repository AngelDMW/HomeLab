/* ============================================================
   HomeLab Nexus · Vista 4: Dev Studio (HomeLab Dev Factory)
   Sin dependencias externas · SSE Live Console · PR Workflow
   ============================================================ */
(() => {
  'use strict';

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));

  const STATUS_META = {
    backlog:   { label: 'Backlog',    group: 'backlog' },
    queued:    { label: 'En cola',    group: 'active' },
    running:   { label: 'Ejecutando', group: 'active' },
    review:    { label: 'Revisión',   group: 'pr_ready' },
    pr_ready:  { label: 'PR Listo',   group: 'pr_ready' },
    merged:    { label: 'Merged',     group: 'done' },
    failed:    { label: 'Fallido',    group: 'done' },
    cancelled: { label: 'Cancelado',  group: 'done' },
  };

  const ds = {
    active: false,
    reachable: true,
    projects: [],
    stats: null,
    tickets: [],
    selectedProject: 'all',
    projectInitialized: false,
    statusFilter: 'all',
    selectedTicketId: null,
    selectedTicket: null,
    loadingDetail: false,

    // Live SSE state
    sse: null,
    sseTicketId: null,
    sseStatus: 'idle',
    sseSteps: [],
    sseRunStatus: null,

    // 2-step confirmation arming
    killArmed: false,
    killArmTimer: null,
    mergeArmedId: null,
    mergeArmTimer: null,
    cancelArmedId: null,
    cancelArmTimer: null,

    // Level B Autopilot & Roadmap UI state
    updatingMode: false,
    syncingRoadmap: false,

    // Visibility-aware polling while Dev Studio tab is active
    pollTimer: null,
  };

  function toast(msg, ms = 3000, tone = '') {
    if (typeof window.nexusToast === 'function') {
      window.nexusToast(msg, ms, tone);
    }
  }

  async function apiDev(path, opts = {}) {
    const res = await fetch(path, {
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
      ...opts,
    });
    const text = await res.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch { data = { detail: text }; }
    if (!res.ok) {
      const err = new Error(data.detail || data.error || `HTTP ${res.status}`);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function fmtRelative(iso) {
    if (!iso) return '—';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '—';
    const diff = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
    if (diff < 60) return `hace ${diff}s`;
    if (diff < 3600) return `hace ${Math.floor(diff / 60)}m`;
    if (diff < 86400) return `hace ${Math.floor(diff / 3600)}h`;
    return `hace ${Math.floor(diff / 86400)}d`;
  }

  function fmtDuration(sec) {
    if (typeof sec !== 'number' || Number.isNaN(sec) || sec < 0) return '—';
    const total = Math.round(sec);
    if (total < 60) return `${total}s`;
    const m = Math.floor(total / 60);
    const s = total % 60;
    return s > 0 ? `${m}m ${s}s` : `${m}m`;
  }

  function fmtStepDuration(startedAt, completedAt) {
    if (!startedAt) return '';
    const s = new Date(startedAt).getTime();
    const e = completedAt ? new Date(completedAt).getTime() : Date.now();
    if (Number.isNaN(s) || Number.isNaN(e) || e < s) return '';
    return fmtDuration((e - s) / 1000);
  }

  function statusInfo(status) {
    return STATUS_META[status] || { label: status || 'Desconocido', group: 'done' };
  }

  function findProject(slug) {
    return ds.projects.find((p) => p.slug === slug) || null;
  }

  function ticketDuration(ticket) {
    const runs = Array.isArray(ticket?.runs) ? ticket.runs : [];
    if (!runs.length) return '—';
    const latest = runs[0];
    if (typeof latest.duration_sec === 'number' && latest.duration_sec >= 0) {
      return fmtDuration(latest.duration_sec);
    }
    if (latest.started_at && (ticket.status === 'running' || ticket.status === 'queued')) {
      const elapsed = (Date.now() - new Date(latest.started_at).getTime()) / 1000;
      if (!Number.isNaN(elapsed) && elapsed >= 0) return `${fmtDuration(elapsed)} · en curso`;
    }
    return '—';
  }

  function parseStoredSteps(ticket) {
    const runs = Array.isArray(ticket?.runs) ? ticket.runs : [];
    for (const r of runs) {
      if (r.steps_json) {
        try {
          const parsed = typeof r.steps_json === 'string' ? JSON.parse(r.steps_json) : r.steps_json;
          if (Array.isArray(parsed) && parsed.length) return parsed;
        } catch { /* ignore */ }
      }
    }
    return [];
  }

  /* ---------------- SSE Lifecycle ---------------- */
  function closeSSE() {
    if (ds.sse) {
      try { ds.sse.close(); } catch { /* ignore */ }
      ds.sse = null;
    }
    ds.sseTicketId = null;
    if (ds.sseStatus === 'live' || ds.sseStatus === 'connecting') {
      ds.sseStatus = 'idle';
    }
  }

  function connectSSE(ticketId) {
    if (!ticketId || !ds.active || document.visibilityState === 'hidden') return;
    if (ds.sse && ds.sseTicketId === ticketId && ds.sse.readyState !== EventSource.CLOSED) {
      return;
    }
    closeSSE();

    ds.sseTicketId = ticketId;
    ds.sseStatus = 'connecting';
    updateSSEConsoleDOM();

    const es = new EventSource(`/api/nexus/dev/tickets/${ticketId}/stream`);
    ds.sse = es;

    es.onopen = () => {
      if (ds.sse !== es) return;
      ds.sseStatus = 'live';
      updateSSEConsoleDOM();
    };

    es.addEventListener('snapshot', (ev) => {
      if (ds.sse !== es) return;
      try {
        const data = JSON.parse(ev.data || '{}');
        ds.sseStatus = 'live';
        ds.sseRunStatus = data.run_status || data.status || null;
        if (ds.selectedTicket && ds.selectedTicket.id === ticketId) {
          const prevStatus = ds.selectedTicket.status;
          if (data.status) ds.selectedTicket.status = data.status;
          if (data.github_run_id) ds.selectedTicket.github_run_id = data.github_run_id;
          if (data.pr_number) ds.selectedTicket.pr_number = data.pr_number;
          if (data.pr_url) ds.selectedTicket.pr_url = data.pr_url;
          if (data.last_error !== undefined) ds.selectedTicket.last_error = data.last_error;
          if (data.updated_at) ds.selectedTicket.updated_at = data.updated_at;
          const idx = ds.tickets.findIndex((t) => t.id === ticketId);
          if (idx >= 0) {
            ds.tickets[idx] = { ...ds.tickets[idx], ...ds.selectedTicket };
            renderTicketList();
          }
          if (prevStatus !== data.status) {
            renderDetailPanel();
            return;
          }
        }
        updateSSEConsoleDOM();
      } catch { /* ignore */ }
    });

    es.addEventListener('step', (ev) => {
      if (ds.sse !== es) return;
      try {
        const data = JSON.parse(ev.data || '{}');
        if (Array.isArray(data.steps)) {
          ds.sseSteps = data.steps;
          ds.sseStatus = 'live';
          updateSSEConsoleDOM();
        }
      } catch { /* ignore */ }
    });

    es.addEventListener('pr_ready', (ev) => {
      if (ds.sse !== es) return;
      let data = {};
      try { data = JSON.parse(ev.data || '{}'); } catch { /* ignore */ }
      ds.sseStatus = 'done';
      closeSSE();
      const prTxt = data.pr_number ? ` · PR #${data.pr_number}` : '';
      toast(`PR listo para T-#${ticketId}${prTxt}`, 4000, 'ok');
      refreshAll({ silent: true, keepDetail: true });
    });

    es.addEventListener('failed', (ev) => {
      if (ds.sse !== es) return;
      let data = {};
      try { data = JSON.parse(ev.data || '{}'); } catch { /* ignore */ }
      ds.sseStatus = 'error';
      closeSSE();
      toast(`Run fallido en T-#${ticketId}${data.last_error ? `: ${data.last_error}` : ''}`, 4500, 'err');
      refreshAll({ silent: true, keepDetail: true });
    });

    es.addEventListener('done', () => {
      if (ds.sse !== es) return;
      ds.sseStatus = 'done';
      closeSSE();
      refreshAll({ silent: true, keepDetail: true });
    });

    es.addEventListener('error', (ev) => {
      if (ds.sse !== es) return;
      if (ev.data) {
        try {
          const data = JSON.parse(ev.data);
          ds.sseStatus = 'error';
          closeSSE();
          toast(data.detail || 'Error en stream SSE de Dev Factory', 3500, 'warn');
          updateSSEConsoleDOM();
        } catch { /* ignore */ }
      } else if (es.readyState === EventSource.CLOSED) {
        ds.sseStatus = 'error';
        closeSSE();
        updateSSEConsoleDOM();
      }
    });
  }

  function renderStepsHTML(steps) {
    if (!steps || !steps.length) {
      return '<div class="muted" style="padding:10px 6px">Esperando pasos del runner de GitHub Actions…</div>';
    }
    return steps.map((st) => {
      const stStatus = st.status || 'queued';
      const concl = st.conclusion || '';
      let ico = '○';
      let icoCls = 'queued';
      let rowCls = '';
      if (stStatus === 'in_progress') {
        ico = '◌';
        icoCls = 'in_progress';
        rowCls = 'st-in_progress';
      } else if (stStatus === 'completed') {
        if (concl === 'success') { ico = '✓'; icoCls = 'success'; }
        else if (concl === 'failure' || concl === 'timed_out') { ico = '✕'; icoCls = 'failure'; rowCls = 'st-failure'; }
        else if (concl === 'skipped') { ico = '–'; icoCls = 'skipped'; }
        else { ico = '•'; icoCls = 'cancelled'; }
      }
      const dur = fmtStepDuration(st.started_at, st.completed_at);
      const stateLabel = stStatus === 'completed' ? (concl || 'completed') : stStatus;
      return `
        <div class="dev-step-row ${rowCls}">
          <span class="dev-step-ico ${icoCls}" aria-hidden="true">${ico}</span>
          <span class="dev-step-name" title="${esc(st.name || '')}">${esc(st.number ? `${st.number}. ` : '')}${esc(st.name || 'Paso')}</span>
          <span class="dev-step-meta">${esc(stateLabel)}${dur ? ` · ${esc(dur)}` : ''}</span>
        </div>`;
    }).join('');
  }

  function updateSSEConsoleDOM() {
    const dot = $('#dev-sse-dot');
    const lbl = $('#dev-sse-status-text');
    const stepsEl = $('#dev-sse-steps');
    if (!stepsEl) return;

    if (dot && lbl) {
      dot.className = 'dev-sse-dot';
      if (ds.sseStatus === 'live') {
        lbl.textContent = `EN VIVO · ${ds.sseRunStatus || 'streaming'}`;
      } else if (ds.sseStatus === 'connecting') {
        lbl.textContent = 'Conectando stream SSE…';
      } else if (ds.sseStatus === 'done') {
        dot.classList.add('done');
        lbl.textContent = 'Stream finalizado';
      } else if (ds.sseStatus === 'error') {
        dot.classList.add('err');
        lbl.textContent = 'Stream interrumpido';
      } else {
        lbl.textContent = 'En espera';
      }
    }

    stepsEl.innerHTML = renderStepsHTML(ds.sseSteps);
    stepsEl.scrollTop = stepsEl.scrollHeight;
  }

  /* ---------------- Data Loading ---------------- */
  async function loadProjects() {
    const data = await apiDev('/api/nexus/dev/projects');
    ds.projects = Array.isArray(data.projects) ? data.projects : [];
    if (!ds.projectInitialized && ds.projects.length) {
      const elPatio = ds.projects.find((p) => p.slug === 'el-patio');
      ds.selectedProject = elPatio ? 'el-patio' : 'all';
      ds.projectInitialized = true;
    }
  }

  async function loadStats() {
    ds.stats = await apiDev('/api/nexus/dev/stats');
  }

  async function loadTickets() {
    const data = await apiDev('/api/nexus/dev/tickets');
    ds.tickets = Array.isArray(data.tickets) ? data.tickets : [];
  }

  async function loadTicketDetail(ticketId, { openStream = true } = {}) {
    if (!ticketId) return;
    ds.loadingDetail = true;
    try {
      const detail = await apiDev(`/api/nexus/dev/tickets/${ticketId}`);
      ds.selectedTicket = detail;
      const idx = ds.tickets.findIndex((t) => t.id === ticketId);
      if (idx >= 0) {
        ds.tickets[idx] = { ...ds.tickets[idx], ...detail };
      }
      if (detail.status === 'queued' || detail.status === 'running') {
        const stored = parseStoredSteps(detail);
        if (stored.length && !ds.sseSteps.length) ds.sseSteps = stored;
      } else {
        closeSSE();
        ds.sseSteps = parseStoredSteps(detail);
      }
    } catch (err) {
      toast(`Error cargando T-#${ticketId}: ${err.message}`, 3200, 'err');
    } finally {
      ds.loadingDetail = false;
      renderDetailPanel();
      if (openStream && ds.selectedTicket && (ds.selectedTicket.status === 'queued' || ds.selectedTicket.status === 'running')) {
        connectSSE(ticketId);
      }
    }
  }

  async function refreshAll({ silent = false, keepDetail = true } = {}) {
    const results = await Promise.allSettled([
      loadProjects(),
      loadStats(),
      loadTickets(),
    ]);
    const anyOk = results.some((r) => r.status === 'fulfilled');
    ds.reachable = anyOk;
    $('#dev-offline-banner')?.classList.toggle('hidden', ds.reachable);

    renderHeader();
    renderTicketList();

    if (keepDetail && ds.selectedTicketId) {
      await loadTicketDetail(ds.selectedTicketId, { openStream: true });
    } else if (!ds.selectedTicketId && window.innerWidth > 1040) {
      const visible = getFilteredTickets();
      if (visible.length) {
        await selectTicket(visible[0].id);
      } else {
        renderDetailPanel();
      }
    }

    if (!silent && !anyOk) {
      toast('Dev Factory (:8007) no disponible', 3000, 'warn');
    }
  }

  /* ---------------- Level B: Autopilot & Roadmap Controls ---------------- */
  const MODE_LABELS = {
    manual: 'Manual',
    supervised: 'Supervisado',
    autonomous: 'Autónomo',
  };

  function renderProjectControls() {
    const bar = $('#dev-project-controls');
    if (!bar) return;
    if (ds.selectedProject === 'all') {
      bar.classList.add('hidden');
      bar.innerHTML = '';
      return;
    }
    const proj = findProject(ds.selectedProject);
    if (!proj) {
      bar.classList.add('hidden');
      bar.innerHTML = '';
      return;
    }

    const mode = proj.autopilot_mode || 'supervised';
    const roadmapPath = proj.roadmap_path || 'ROADMAP.md';
    const lastSync = proj.last_roadmap_sync ? fmtRelative(proj.last_roadmap_sync) : 'nunca';
    const modeBtns = ['manual', 'supervised', 'autonomous'].map((m) => {
      const isAct = mode === m;
      return `<button class="dev-mode-btn mode-${m} ${isAct ? 'active' : ''}" type="button" data-dev-mode="${m}" aria-pressed="${isAct ? 'true' : 'false'}" ${ds.updatingMode ? 'disabled' : ''}>${MODE_LABELS[m]}</button>`;
    }).join('');

    bar.classList.remove('hidden');
    bar.innerHTML = `
      <div class="dev-proj-ctrl-left">
        <span class="dev-ctrl-label">Autopilot · <strong class="mono">${esc(proj.slug)}</strong></span>
        <div class="dev-mode-seg" role="group" aria-label="Modo Autopilot">
          ${modeBtns}
        </div>
      </div>
      <div class="dev-proj-ctrl-right">
        <span class="dev-roadmap-meta" title="Ruta configurada: ${esc(roadmapPath)}">
          <span class="mono">${esc(roadmapPath)}</span> · sync ${esc(lastSync)}
        </span>
        <button id="dev-sync-roadmap-btn" class="btn btn-subtle btn-xs dev-sync-btn" type="button" ${ds.syncingRoadmap ? 'disabled' : ''}>
          ${ds.syncingRoadmap ? 'Sincronizando…' : 'Sincronizar Roadmap'}
        </button>
      </div>
    `;
  }

  async function handleProjectModeChange(mode) {
    if (ds.updatingMode || ds.selectedProject === 'all') return;
    const proj = findProject(ds.selectedProject);
    if (!proj || proj.autopilot_mode === mode) return;

    ds.updatingMode = true;
    renderProjectControls();
    try {
      const res = await apiDev(`/api/nexus/dev/projects/${encodeURIComponent(proj.slug)}`, {
        method: 'PATCH',
        body: JSON.stringify({ autopilot_mode: mode }),
      });
      const updated = res.project || res;
      const idx = ds.projects.findIndex((p) => p.slug === proj.slug);
      if (idx >= 0 && updated) {
        ds.projects[idx] = { ...ds.projects[idx], ...updated };
      }
      toast(`${proj.slug}: modo ${MODE_LABELS[mode] || mode}`, 2800, mode === 'autonomous' ? 'ok' : '');
    } catch (err) {
      toast(`Error cambiando modo: ${err.message}`, 3600, 'err');
    } finally {
      ds.updatingMode = false;
      renderHeader();
    }
  }

  async function handleSyncRoadmap() {
    if (ds.syncingRoadmap || ds.selectedProject === 'all') return;
    const proj = findProject(ds.selectedProject);
    if (!proj) return;

    ds.syncingRoadmap = true;
    renderProjectControls();
    try {
      const res = await apiDev(`/api/nexus/dev/projects/${encodeURIComponent(proj.slug)}/sync-roadmap`, {
        method: 'POST',
      });
      if (res.last_roadmap_sync) {
        proj.last_roadmap_sync = res.last_roadmap_sync;
      }
      if (res.found === false) {
        toast(res.detail || `${proj.roadmap_path || 'ROADMAP.md'} no encontrado en main`, 3800, 'warn');
      } else if (res.imported > 0) {
        toast(`${res.imported} tarea(s) importada(s) desde ${res.roadmap_path || 'ROADMAP.md'}`, 3800, 'ok');
      } else {
        toast(`Roadmap al día (${res.parsed || 0} tareas, 0 nuevas)`, 3000, 'ok');
      }
      await refreshAll({ silent: true, keepDetail: true });
    } catch (err) {
      toast(`Error sincronizando Roadmap: ${err.message}`, 3800, 'err');
    } finally {
      ds.syncingRoadmap = false;
      renderProjectControls();
    }
  }

  /* ---------------- Render Header ---------------- */
  function renderHeader() {
    const stats = ds.stats || {};
    const settings = stats.settings || {};
    const killActive = Boolean(settings.kill_switch);
    const activeRuns = Number(stats.active_runs || 0);
    const maxConc = Number(settings.max_concurrent_runs || 2);

    const headerEl = $('#dev-header');
    const killBtn = $('#dev-kill-btn');
    const killLbl = $('#dev-kill-label');
    const killBanner = $('#dev-kill-banner');

    headerEl?.classList.toggle('kill-active', killActive);
    killBanner?.classList.toggle('hidden', !killActive);
    if (killBtn && killLbl) {
      killBtn.setAttribute('aria-pressed', killActive ? 'true' : 'false');
      killBtn.classList.toggle('active', killActive);
      killBtn.classList.toggle('armed', ds.killArmed);
      if (ds.killArmed) {
        killLbl.textContent = killActive ? 'Confirmar desactivar' : 'Confirmar Kill Switch';
      } else {
        killLbl.textContent = killActive ? 'Kill Switch ACTIVO' : 'Kill Switch';
      }
    }

    const projBar = $('#dev-projects-bar');
    if (projBar) {
      const allBtn = `
        <button class="dev-proj-pill ${ds.selectedProject === 'all' ? 'active' : ''}" data-dev-proj="all" type="button">
          <span>Todos</span>
        </button>`;
      const projBtns = ds.projects.map((p) => {
        const isOn = Boolean(p.active);
        const isSel = ds.selectedProject === p.slug;
        return `
          <button class="dev-proj-pill ${isSel ? 'active' : ''} ${isOn ? '' : 'is-paused'}" data-dev-proj="${esc(p.slug)}" type="button" title="${esc(p.repo_full_name)}">
            <span>${esc(p.slug)}</span>
            <span class="dev-proj-badge ${isOn ? 'on' : 'off'}">${isOn ? 'Activo' : 'Pausado'}</span>
          </button>`;
      }).join('');
      projBar.innerHTML = allBtn + projBtns;
    }

    renderProjectControls();

    const mins = stats.actions_minutes || {};
    const used = typeof mins.used === 'number' ? mins.used : null;
    const budget = typeof mins.budget === 'number' ? mins.budget : (settings.monthly_minutes_budget || 1500);
    const pct = used !== null && budget > 0 ? Math.min(100, Math.round((used / budget) * 100)) : 0;
    const minValEl = $('#dev-minutes-val');
    const minBarEl = $('#dev-minutes-bar');
    const minChip = $('#dev-minutes-chip');
    if (minValEl) {
      minValEl.textContent = used !== null ? `${used} / ${budget} min` : `— / ${budget} min`;
    }
    if (minBarEl) {
      minBarEl.style.width = `${pct}%`;
      minBarEl.className = pct >= 90 ? 'bad' : pct >= 70 ? 'warn' : '';
    }
    if (minChip && mins.source) {
      minChip.title = `Minutos Actions (${stats.month || 'mes'}) · fuente: ${mins.source}`;
    }

    const runsVal = $('#dev-active-runs-val');
    const runsDot = $('#dev-active-runs-dot');
    if (runsVal) runsVal.textContent = `${activeRuns} / ${maxConc}`;
    if (runsDot) runsDot.classList.toggle('live', activeRuns > 0);
  }

  /* ---------------- Filtering & Ticket List ---------------- */
  function getProjectTickets() {
    if (ds.selectedProject === 'all') return ds.tickets;
    return ds.tickets.filter((t) => t.project_slug === ds.selectedProject);
  }

  function getFilteredTickets() {
    const base = getProjectTickets();
    if (ds.statusFilter === 'all') return base;
    return base.filter((t) => statusInfo(t.status).group === ds.statusFilter);
  }

  function updateFilterCounts() {
    const base = getProjectTickets();
    const counts = { all: base.length, active: 0, pr_ready: 0, backlog: 0, done: 0 };
    for (const t of base) {
      const g = statusInfo(t.status).group;
      if (counts[g] !== undefined) counts[g] += 1;
    }
    $$('#dev-filter-pills [data-count]').forEach((el) => {
      const key = el.dataset.count;
      el.textContent = String(counts[key] ?? 0);
    });
    $$('#dev-filter-pills [data-dev-filter]').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.devFilter === ds.statusFilter);
    });
  }

  function renderTicketList() {
    updateFilterCounts();
    const listEl = $('#dev-ticket-list');
    if (!listEl) return;

    const items = getFilteredTickets();
    if (!items.length) {
      listEl.innerHTML = `
        <div class="glass" style="padding:24px 18px;border-radius:var(--radius);text-align:center;color:var(--muted)">
          <div style="font-size:14px;color:var(--text);font-weight:600;margin-bottom:4px">Sin tickets en esta vista</div>
          <div style="font-size:12.5px">Crea un nuevo ticket o cambia el filtro de proyecto/estado.</div>
        </div>`;
      return;
    }

    listEl.innerHTML = items.map((t) => {
      const st = statusInfo(t.status);
      const selected = t.id === ds.selectedTicketId;
      const branch = t.branch_name || `agent/t-${t.id}`;
      return `
        <button class="dev-ticket-card ${selected ? 'selected' : ''}" data-ticket-id="${t.id}" type="button">
          <div class="dev-ticket-top">
            <span class="dev-ticket-id">T-#${t.id}</span>
            <span class="dev-status-badge s-${esc(t.status)}">
              <span class="dev-status-dot"></span>
              <span>${esc(st.label)}</span>
            </span>
          </div>
          <h4 class="dev-ticket-title">${esc(t.title)}</h4>
          <div class="dev-ticket-meta">
            <span class="dev-chip">${esc(t.project_slug)}</span>
            <span class="dev-chip">${esc(t.verify_scope || 'api')}</span>
            ${t.pr_number ? `<span class="dev-chip pr">PR #${t.pr_number}</span>` : ''}
            <span class="mono" style="margin-left:auto">${esc(fmtRelative(t.updated_at || t.created_at))}</span>
          </div>
          <div class="dev-ticket-meta">
            <span class="mono" style="font-size:10.5px;opacity:0.82">${esc(branch)}</span>
            ${t.attempts ? `<span style="margin-left:auto">Intento ${t.attempts}/${t.max_retries || 3}</span>` : ''}
          </div>
        </button>`;
    }).join('');
  }

  /* ---------------- Detail Panel & Actions ---------------- */
  async function selectTicket(ticketId) {
    if (ds.selectedTicketId !== ticketId) {
      closeSSE();
      disarmMerge();
      disarmCancel();
      ds.sseSteps = [];
      ds.sseRunStatus = null;
    }
    ds.selectedTicketId = ticketId;
    $('#dev-workspace')?.classList.toggle('has-selection', Boolean(ticketId));
    renderTicketList();

    const cached = ds.tickets.find((t) => t.id === ticketId);
    if (cached) {
      ds.selectedTicket = cached;
      renderDetailPanel();
    }
    await loadTicketDetail(ticketId, { openStream: true });
  }

  function clearSelectionMobile() {
    closeSSE();
    disarmMerge();
    disarmCancel();
    ds.selectedTicketId = null;
    ds.selectedTicket = null;
    $('#dev-workspace')?.classList.remove('has-selection');
    renderTicketList();
    renderDetailPanel();
  }

  function renderDetailPanel() {
    const panel = $('#dev-detail-panel');
    if (!panel) return;
    const t = ds.selectedTicket;
    if (!t) {
      panel.innerHTML = `
        <div class="dev-detail-empty">
          <div class="dev-detail-empty-ico">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg>
          </div>
          <strong>Selecciona un ticket</strong>
          <span class="muted">Inspecciona la especificación, consola SSE en vivo, feedback de PR o merge squash a main.</span>
        </div>`;
      return;
    }

    const st = statusInfo(t.status);
    const proj = findProject(t.project_slug);
    const repo = proj?.repo_full_name || '';
    const branch = t.branch_name || `agent/t-${t.id}`;
    const issueUrl = repo && t.github_issue_number ? `https://github.com/${repo}/issues/${t.github_issue_number}` : '';
    const prUrl = t.pr_url || (repo && t.pr_number ? `https://github.com/${repo}/pull/${t.pr_number}` : '');
    const runUrl = repo && t.github_run_id ? `https://github.com/${repo}/actions/runs/${t.github_run_id}` : '';
    const killActive = Boolean(ds.stats?.settings?.kill_switch);
    const isRunning = t.status === 'queued' || t.status === 'running';
    const isDispatchable = t.status === 'backlog' || t.status === 'failed' || t.status === 'cancelled';
    const isPrReady = t.status === 'pr_ready';
    const mergeArmed = ds.mergeArmedId === t.id;
    const cancelArmed = ds.cancelArmedId === t.id;

    let actionHTML = '';
    if (isDispatchable) {
      actionHTML = `
        <div class="dev-action-box">
          <div class="dev-action-row">
            <div>
              <strong style="font-size:13px">${t.status === 'backlog' ? 'Listo para despachar' : 'Re-despachar worker'}</strong>
              <div class="muted" style="font-size:12px">Crea/actualiza el Issue y lanza el workflow en GitHub Actions.</div>
            </div>
            <button id="dev-dispatch-btn" class="btn btn-primary btn-sm" type="button" ${killActive ? 'disabled title="Kill Switch activo"' : ''}>
              ▶ Despachar a Actions
            </button>
          </div>
          ${killActive ? '<div class="muted" style="font-size:11.5px;color:#ff9c96">Kill Switch activo: desactívalo en la cabecera para despachar.</div>' : ''}
        </div>`;
    } else if (isRunning) {
      actionHTML = `
        <div class="dev-action-box">
          <div class="dev-action-row">
            <div>
              <strong style="font-size:13px">Worker en ejecución</strong>
              <div class="muted" style="font-size:12px">Sigue el progreso paso a paso en la consola SSE inferior.</div>
            </div>
            <button id="dev-cancel-btn" class="btn btn-danger btn-sm ${cancelArmed ? 'armed' : ''}" type="button">
              ${cancelArmed ? 'Confirmar Cancelación' : '✕ Cancelar Run'}
            </button>
          </div>
        </div>
        <div class="dev-sse-console">
          <div class="dev-sse-head">
            <span class="dev-sse-status">
              <span id="dev-sse-dot" class="dev-sse-dot"></span>
              <span id="dev-sse-status-text">Conectando stream SSE…</span>
            </span>
            ${runUrl ? `<a class="dev-ext-link" href="${esc(runUrl)}" target="_blank" rel="noopener noreferrer">Run #${t.github_run_id} ↗</a>` : '<span class="mono muted">Actions</span>'}
          </div>
          <div id="dev-sse-steps" class="dev-sse-steps">${renderStepsHTML(ds.sseSteps)}</div>
        </div>`;
    } else if (isPrReady) {
      actionHTML = `
        <div class="dev-action-box">
          <form id="dev-feedback-form" class="dev-feedback-form">
            <label style="font-size:12.5px;font-weight:600" for="dev-feedback-input">Pedir Cambios (Feedback sobre <code>${esc(branch)}</code>)</label>
            <textarea id="dev-feedback-input" placeholder="Describe los ajustes que el worker debe aplicar en esta misma rama y PR…" minlength="3" required></textarea>
            <div class="dev-feedback-actions">
              <button id="dev-feedback-btn" class="btn btn-secondary btn-sm" type="submit" ${killActive ? 'disabled title="Kill Switch activo"' : ''}>
                💬 Enviar Feedback y Re-ejecutar
              </button>
              <button id="dev-merge-btn" class="btn ${mergeArmed ? 'btn-danger armed' : 'btn-success'} btn-sm" type="button">
                ${mergeArmed ? 'Confirmar Merge Squash' : '✓ Merge Squash a main'}
              </button>
            </div>
          </form>
        </div>`;
    } else if (t.status === 'merged') {
      actionHTML = `
        <div class="dev-action-box" style="border-color:rgba(48,209,88,0.28);background:rgba(48,209,88,0.06)">
          <div class="dev-action-row">
            <strong style="color:#7ee29a;font-size:13px">✓ Integrado en main vía Merge Squash</strong>
            ${prUrl ? `<a class="dev-ext-link pr-link" href="${esc(prUrl)}" target="_blank" rel="noopener noreferrer">Ver PR #${t.pr_number} ↗</a>` : ''}
          </div>
        </div>`;
    }

    const storedSteps = !isRunning ? parseStoredSteps(t) : [];
    const storedStepsHTML = storedSteps.length ? `
      <details class="dev-spec-box">
        <summary class="mini-label" style="cursor:pointer;user-select:none">Pasos del último run (${storedSteps.length})</summary>
        <div class="dev-sse-console" style="margin-top:6px">
          <div class="dev-sse-steps">${renderStepsHTML(storedSteps)}</div>
        </div>
      </details>` : '';

    const runs = Array.isArray(t.runs) ? t.runs : [];
    const runsHTML = runs.length ? `
      <div class="dev-spec-box">
        <div class="mini-label">Historial de Runs (${runs.length})</div>
        <div class="dev-runs-list">
          ${runs.slice(0, 5).map((r) => {
            const rUrl = repo && r.github_run_id ? `https://github.com/${repo}/actions/runs/${r.github_run_id}` : '';
            const badgeCls = r.conclusion === 'success' ? 'ok' : (r.conclusion === 'failure' ? 'bad' : 'blue');
            return `
              <div class="dev-run-row">
                <span class="mono">${rUrl ? `<a href="${esc(rUrl)}" target="_blank" rel="noopener noreferrer" style="color:var(--blue);text-decoration:none">Run #${r.github_run_id} ↗</a>` : `Run #${r.id}`}</span>
                <span class="muted mono">${esc(fmtDuration(r.duration_sec))}</span>
                <span class="badge ${badgeCls}">${esc(r.conclusion || r.status || '—')}</span>
              </div>`;
          }).join('')}
        </div>
      </div>` : '';

    panel.innerHTML = `
      <button id="dev-mobile-back" class="dev-mobile-back" type="button">← Volver a tickets</button>

      <div class="dev-detail-head">
        <div class="dev-detail-head-top">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <span class="dev-ticket-id" style="font-size:13px">T-#${t.id}</span>
            <span class="dev-status-badge s-${esc(t.status)}">
              <span class="dev-status-dot"></span>
              <span>${esc(st.label)}</span>
            </span>
          </div>
          <span class="muted mono" style="font-size:11.5px">${esc(fmtRelative(t.updated_at || t.created_at))}</span>
        </div>

        <h3 class="dev-detail-title">${esc(t.title)}</h3>

        <div class="dev-detail-links">
          <button id="dev-copy-branch" class="dev-branch-pill" type="button" title="Copiar rama">
            <span>⎇</span>
            <span>${esc(branch)}</span>
          </button>
          ${issueUrl ? `<a class="dev-ext-link" href="${esc(issueUrl)}" target="_blank" rel="noopener noreferrer">Issue #${t.github_issue_number} ↗</a>` : ''}
          ${prUrl ? `<a class="dev-ext-link pr-link" href="${esc(prUrl)}" target="_blank" rel="noopener noreferrer">PR #${t.pr_number} ↗</a>` : ''}
          ${runUrl && !isRunning ? `<a class="dev-ext-link" href="${esc(runUrl)}" target="_blank" rel="noopener noreferrer">Actions ↗</a>` : ''}
        </div>
      </div>

      <div class="dev-meta-grid">
        <div class="dev-meta-box"><span>Proyecto</span><strong class="mono">${esc(t.project_slug)}</strong></div>
        <div class="dev-meta-box"><span>Verify Scope</span><strong class="mono">${esc(t.verify_scope || 'api')}</strong></div>
        <div class="dev-meta-box"><span>Intentos</span><strong class="mono">${t.attempts ?? 0} / ${t.max_retries ?? 3}</strong></div>
        <div class="dev-meta-box"><span>Duración</span><strong class="mono">${esc(ticketDuration(t))}</strong></div>
      </div>

      ${t.last_error ? `<div class="dev-error-box"><strong>Último error:</strong> ${esc(t.last_error)}</div>` : ''}

      ${actionHTML}

      <div class="dev-spec-box">
        <div class="mini-label">Especificación (Markdown) · Modelo: <code class="mono">${esc(t.model || 'default')}</code></div>
        <pre class="dev-spec-pre">${esc(t.spec_md || '')}</pre>
      </div>

      ${storedStepsHTML}
      ${runsHTML}
    `;

    $('#dev-mobile-back')?.addEventListener('click', clearSelectionMobile);

    $('#dev-copy-branch')?.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(branch);
        toast(`Rama ${branch} copiada`, 2200, 'ok');
      } catch {
        toast(branch, 2200);
      }
    });

    $('#dev-dispatch-btn')?.addEventListener('click', () => dispatchTicket(t.id));
    $('#dev-cancel-btn')?.addEventListener('click', () => handleCancelClick(t.id));
    $('#dev-merge-btn')?.addEventListener('click', () => handleMergeClick(t.id));

    $('#dev-feedback-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      const ta = $('#dev-feedback-input');
      const feedback = (ta?.value || '').trim();
      if (feedback.length < 3) {
        toast('Escribe al menos 3 caracteres de feedback', 2500, 'warn');
        return;
      }
      await sendTicketFeedback(t.id, feedback);
    });

    if (isRunning) {
      updateSSEConsoleDOM();
    }
  }

  /* ---------------- Ticket Mutations ---------------- */
  async function dispatchTicket(ticketId) {
    const btn = $('#dev-dispatch-btn');
    if (btn) { btn.disabled = true; btn.textContent = 'Despachando…'; }
    try {
      await apiDev(`/api/nexus/dev/tickets/${ticketId}/dispatch`, { method: 'POST' });
      toast(`T-#${ticketId} despachado a GitHub Actions`, 3200, 'ok');
      ds.sseSteps = [];
      await refreshAll({ silent: true, keepDetail: true });
      if (typeof window.nexusRefreshOverview === 'function') window.nexusRefreshOverview(true);
    } catch (err) {
      toast(`No se pudo despachar: ${err.message}`, 4000, 'err');
      if (btn) { btn.disabled = false; btn.textContent = '▶ Despachar a Actions'; }
    }
  }

  function disarmCancel() {
    clearTimeout(ds.cancelArmTimer);
    ds.cancelArmedId = null;
  }

  async function handleCancelClick(ticketId) {
    if (ds.cancelArmedId !== ticketId) {
      disarmCancel();
      ds.cancelArmedId = ticketId;
      renderDetailPanel();
      ds.cancelArmTimer = setTimeout(() => {
        if (ds.cancelArmedId === ticketId) {
          ds.cancelArmedId = null;
          renderDetailPanel();
        }
      }, 6000);
      return;
    }
    disarmCancel();
    const btn = $('#dev-cancel-btn');
    if (btn) { btn.disabled = true; btn.textContent = 'Cancelando…'; }
    try {
      closeSSE();
      await apiDev(`/api/nexus/dev/tickets/${ticketId}/cancel`, { method: 'POST' });
      toast(`Run cancelado para T-#${ticketId}`, 3000, 'warn');
      await refreshAll({ silent: true, keepDetail: true });
      if (typeof window.nexusRefreshOverview === 'function') window.nexusRefreshOverview(true);
    } catch (err) {
      toast(`Error al cancelar: ${err.message}`, 3800, 'err');
      renderDetailPanel();
    }
  }

  async function sendTicketFeedback(ticketId, feedback) {
    const btn = $('#dev-feedback-btn');
    if (btn) { btn.disabled = true; btn.textContent = 'Enviando feedback…'; }
    try {
      await apiDev(`/api/nexus/dev/tickets/${ticketId}/feedback`, {
        method: 'POST',
        body: JSON.stringify({ feedback }),
      });
      toast(`Feedback enviado · re-ejecutando T-#${ticketId}`, 3500, 'ok');
      ds.sseSteps = [];
      await refreshAll({ silent: true, keepDetail: true });
      if (typeof window.nexusRefreshOverview === 'function') window.nexusRefreshOverview(true);
    } catch (err) {
      toast(`Error enviando feedback: ${err.message}`, 4000, 'err');
      if (btn) { btn.disabled = false; btn.textContent = '💬 Enviar Feedback y Re-ejecutar'; }
    }
  }

  function disarmMerge() {
    clearTimeout(ds.mergeArmTimer);
    ds.mergeArmedId = null;
  }

  async function handleMergeClick(ticketId) {
    if (ds.mergeArmedId !== ticketId) {
      disarmMerge();
      ds.mergeArmedId = ticketId;
      renderDetailPanel();
      ds.mergeArmTimer = setTimeout(() => {
        if (ds.mergeArmedId === ticketId) {
          ds.mergeArmedId = null;
          renderDetailPanel();
        }
      }, 6000);
      return;
    }
    disarmMerge();
    const btn = $('#dev-merge-btn');
    if (btn) { btn.disabled = true; btn.textContent = 'Haciendo Merge…'; }
    try {
      await apiDev(`/api/nexus/dev/tickets/${ticketId}/merge`, { method: 'POST' });
      toast(`Merge Squash completado para T-#${ticketId}`, 3800, 'ok');
      await refreshAll({ silent: true, keepDetail: true });
      if (typeof window.nexusRefreshOverview === 'function') window.nexusRefreshOverview(true);
    } catch (err) {
      toast(`Error en merge: ${err.message}`, 4200, 'err');
      renderDetailPanel();
    }
  }

  /* ---------------- Kill Switch (2-Step Confirmation) ---------------- */
  function disarmKillSwitch() {
    clearTimeout(ds.killArmTimer);
    ds.killArmed = false;
  }

  async function handleKillSwitchClick() {
    if (!ds.killArmed) {
      ds.killArmed = true;
      renderHeader();
      ds.killArmTimer = setTimeout(() => {
        ds.killArmed = false;
        renderHeader();
      }, 6000);
      return;
    }
    disarmKillSwitch();
    const currentlyActive = Boolean(ds.stats?.settings?.kill_switch);
    const nextState = !currentlyActive;
    const btn = $('#dev-kill-btn');
    if (btn) btn.disabled = true;
    try {
      await apiDev('/api/nexus/dev/kill-switch', {
        method: 'POST',
        body: JSON.stringify({ enabled: nextState }),
      });
      toast(
        nextState ? 'Kill Switch ACTIVADO · despachos bloqueados' : 'Kill Switch desactivado · despachos habilitados',
        3500,
        nextState ? 'err' : 'ok',
      );
      await refreshAll({ silent: true, keepDetail: true });
      if (typeof window.nexusRefreshOverview === 'function') window.nexusRefreshOverview(true);
    } catch (err) {
      toast(`Error cambiando Kill Switch: ${err.message}`, 3800, 'err');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  /* ---------------- Modal: + Nuevo Ticket ---------------- */
  async function openNewTicketModal() {
    if (!ds.projects.length) {
      try { await loadProjects(); } catch { /* ignore */ }
    }
    if (!ds.stats) {
      try { await loadStats(); } catch { /* ignore */ }
    }
    const defaultProj = ds.selectedProject !== 'all'
      ? ds.selectedProject
      : (ds.projects.find((p) => p.active)?.slug || ds.projects[0]?.slug || 'el-patio');
    const defaultModel = ds.stats?.settings?.default_model || '';
    const killActive = Boolean(ds.stats?.settings?.kill_switch);

    const projectOptions = (ds.projects.length ? ds.projects : [
      { slug: 'el-patio', repo_full_name: 'AngelDMW/el-patio', active: 1 },
      { slug: 'dressme', repo_full_name: 'AngelDMW/DressMe', active: 0 },
      { slug: 'homelab', repo_full_name: 'AngelDMW/HomeLab', active: 0 },
    ]).map((p) => `
      <option value="${esc(p.slug)}" ${p.slug === defaultProj ? 'selected' : ''}>
        ${esc(p.slug)} (${esc(p.repo_full_name)})${p.active ? '' : ' · Pausado'}
      </option>`).join('');

    const html = `
      <form id="dev-new-ticket-form" class="dev-modal-form">
        <label class="field">
          <span>Proyecto</span>
          <select id="dev-nt-project" required>${projectOptions}</select>
        </label>

        <label class="field">
          <span>Título del ticket</span>
          <input id="dev-nt-title" type="text" minlength="3" maxlength="200" placeholder="Ej: Añadir filtro por rango de fechas en reportes API" required>
        </label>

        <label class="field">
          <span>Especificación (Markdown)</span>
          <textarea id="dev-nt-spec" minlength="10" placeholder="Describe contexto, archivos esperados, criterios de aceptación y pruebas…" required></textarea>
        </label>

        <div class="field">
          <span>Verify Scope</span>
          <div class="dev-scope-pills" id="dev-nt-scopes" role="radiogroup" aria-label="Verify scope"></div>
        </div>

        <label class="field">
          <span>Modelo OpenRouter (opcional)</span>
          <input id="dev-nt-model" type="text" placeholder="${esc(defaultModel || 'Usar modelo por defecto del proyecto')}">
        </label>

        <div id="dev-nt-error" class="form-error" aria-live="polite"></div>

        <div class="modal-actions">
          <button id="dev-nt-backlog-btn" class="btn btn-secondary btn-sm" type="button">Guardar en Backlog</button>
          <button id="dev-nt-dispatch-btn" class="btn btn-primary btn-sm" type="submit" ${killActive ? 'disabled title="Kill Switch activo"' : ''}>
            ⚡ Crear y Despachar ahora
          </button>
        </div>
      </form>`;

    if (typeof window.nexusOpenModal === 'function') {
      window.nexusOpenModal('Nuevo Ticket · Dev Studio', html);
    }

    const PROJECT_SCOPES = {
      'el-patio': ['api', 'web', 'mobile', 'all'],
      'dressme': ['api', 'mobile', 'all'],
      'homelab': ['nexus', 'dev-factory', 'sentinel', 'compose', 'all'],
    };
    const DEFAULT_SCOPES = ['api', 'web', 'mobile', 'all'];

    let selectedScope = '';
    function renderScopePills(projectSlug) {
      const container = $('#dev-nt-scopes');
      if (!container) return;
      const scopes = PROJECT_SCOPES[projectSlug] || DEFAULT_SCOPES;
      if (!scopes.includes(selectedScope)) {
        selectedScope = scopes[0];
      }
      container.innerHTML = scopes
        .map((s) => `<button class="dev-scope-pill ${s === selectedScope ? 'active' : ''}" data-scope="${esc(s)}" type="button">${esc(s)}</button>`)
        .join('');
    }

    renderScopePills($('#dev-nt-project')?.value || defaultProj);

    $('#dev-nt-project')?.addEventListener('change', (e) => {
      renderScopePills(e.target.value);
    });

    $('#dev-nt-scopes')?.addEventListener('click', (e) => {
      const pill = e.target.closest('[data-scope]');
      if (!pill) return;
      selectedScope = pill.dataset.scope;
      $$('#dev-nt-scopes .dev-scope-pill').forEach((b) => b.classList.toggle('active', b === pill));
    });

    async function submitTicket(dispatchNow) {
      const errEl = $('#dev-nt-error');
      if (errEl) errEl.textContent = '';

      const project_slug = $('#dev-nt-project')?.value || '';
      const title = ($('#dev-nt-title')?.value || '').trim();
      const spec_md = ($('#dev-nt-spec')?.value || '').trim();
      const modelRaw = ($('#dev-nt-model')?.value || '').trim();

      if (title.length < 3) {
        if (errEl) errEl.textContent = 'El título debe tener al menos 3 caracteres.';
        return;
      }
      if (spec_md.length < 10) {
        if (errEl) errEl.textContent = 'La especificación debe tener al menos 10 caracteres.';
        return;
      }

      const b1 = $('#dev-nt-backlog-btn');
      const b2 = $('#dev-nt-dispatch-btn');
      if (b1) b1.disabled = true;
      if (b2) b2.disabled = true;

      try {
        const payload = {
          project_slug,
          title,
          spec_md,
          verify_scope: selectedScope,
        };
        if (modelRaw) payload.model = modelRaw;

        const created = await apiDev('/api/nexus/dev/tickets', {
          method: 'POST',
          body: JSON.stringify(payload),
        });
        const newTicket = created.ticket || created;
        const tid = newTicket?.id;

        if (dispatchNow && tid) {
          try {
            await apiDev(`/api/nexus/dev/tickets/${tid}/dispatch`, { method: 'POST' });
            toast(`T-#${tid} creado y despachado a Actions`, 3600, 'ok');
          } catch (dispErr) {
            toast(`T-#${tid} guardado en backlog (despacho falló: ${dispErr.message})`, 4500, 'warn');
          }
        } else {
          toast(`T-#${tid || ''} guardado en backlog`, 3000, 'ok');
        }

        if (typeof window.nexusCloseModal === 'function') window.nexusCloseModal();
        if (ds.selectedProject !== 'all' && ds.selectedProject !== project_slug) {
          ds.selectedProject = project_slug;
        }
        ds.statusFilter = 'all';
        await refreshAll({ silent: true, keepDetail: false });
        if (tid) await selectTicket(tid);
        if (typeof window.nexusRefreshOverview === 'function') window.nexusRefreshOverview(true);
      } catch (err) {
        if (errEl) errEl.textContent = err.message || 'Error creando ticket';
        if (b1) b1.disabled = false;
        if (b2) b2.disabled = Boolean(ds.stats?.settings?.kill_switch);
      }
    }

    $('#dev-nt-backlog-btn')?.addEventListener('click', () => submitTicket(false));
    $('#dev-new-ticket-form')?.addEventListener('submit', (e) => {
      e.preventDefault();
      submitTicket(true);
    });
  }

  /* ---------------- Polling (Visibility-Aware) ---------------- */
  function startDevPolling() {
    stopDevPolling();
    if (!ds.active || document.visibilityState === 'hidden') return;
    ds.pollTimer = setInterval(() => {
      if (ds.active && document.visibilityState === 'visible') {
        refreshAll({ silent: true, keepDetail: false });
      }
    }, 15000);
  }

  function stopDevPolling() {
    clearInterval(ds.pollTimer);
    ds.pollTimer = null;
  }

  document.addEventListener('visibilitychange', () => {
    if (!ds.active) return;
    if (document.visibilityState === 'hidden') {
      stopDevPolling();
      closeSSE();
    } else {
      refreshAll({ silent: true, keepDetail: true });
      startDevPolling();
    }
  });

  /* ---------------- DOM Event Wiring ---------------- */
  $('#dev-projects-bar')?.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-dev-proj]');
    if (!btn) return;
    ds.selectedProject = btn.dataset.devProj;
    renderHeader();
    renderTicketList();
  });

  $('#dev-project-controls')?.addEventListener('click', (e) => {
    const modeBtn = e.target.closest('[data-dev-mode]');
    if (modeBtn) {
      handleProjectModeChange(modeBtn.dataset.devMode);
      return;
    }
    const syncBtn = e.target.closest('#dev-sync-roadmap-btn');
    if (syncBtn) {
      handleSyncRoadmap();
    }
  });

  $('#dev-filter-pills')?.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-dev-filter]');
    if (!btn) return;
    ds.statusFilter = btn.dataset.devFilter;
    renderTicketList();
  });

  $('#dev-ticket-list')?.addEventListener('click', (e) => {
    const card = e.target.closest('[data-ticket-id]');
    if (!card) return;
    selectTicket(Number(card.dataset.ticketId));
  });

  $('#dev-refresh-btn')?.addEventListener('click', () => {
    refreshAll({ silent: false, keepDetail: true });
  });

  $('#dev-retry-btn')?.addEventListener('click', () => {
    refreshAll({ silent: false, keepDetail: true });
  });

  $('#dev-kill-btn')?.addEventListener('click', handleKillSwitchClick);
  $('#dev-new-ticket-btn')?.addEventListener('click', openNewTicketModal);

  /* ---------------- Public Bridge for app.js & Cmd+K ---------------- */
  window.nexusDevStudio = {
    onTabActivated() {
      ds.active = true;
      refreshAll({ silent: true, keepDetail: true });
      startDevPolling();
    },
    onTabDeactivated() {
      ds.active = false;
      stopDevPolling();
      closeSSE();
      disarmKillSwitch();
      disarmMerge();
      disarmCancel();
    },
    refresh() {
      if (ds.active) return refreshAll({ silent: true, keepDetail: true });
      return loadTickets().catch(() => {});
    },
    preloadTickets() {
      return loadTickets().catch(() => {});
    },
    getRecentTickets() {
      return ds.tickets.slice(0, 10);
    },
    openNewTicketModal() {
      if (typeof window.nexusSwitchTab === 'function') window.nexusSwitchTab('dev');
      setTimeout(() => openNewTicketModal(), 60);
    },
    async openTicketById(ticketId) {
      if (typeof window.nexusSwitchTab === 'function') window.nexusSwitchTab('dev');
      if (!ds.tickets.length) {
        await refreshAll({ silent: true, keepDetail: false });
      }
      await selectTicket(Number(ticketId));
    },
    triggerKillSwitch() {
      if (typeof window.nexusSwitchTab === 'function') window.nexusSwitchTab('dev');
      setTimeout(() => {
        if (!ds.killArmed) handleKillSwitchClick();
        $('#dev-kill-btn')?.focus();
      }, 120);
    },
  };
})();
