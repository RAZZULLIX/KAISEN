// Copyright (c) 2026 LABORATORI RAZZULLIX SRL <https://laboratorirazzullix.it>
// SPDX-License-Identifier: MIT
// Licensed under the MIT License; see LICENSE.
// KAISEN framework dashboard — old style, new backend
const tabsContainer = document.getElementById('worker-tabs');
const panelsContainer = document.getElementById('worker-panels');
const emptyState = document.getElementById('empty-state');
const workerCountEl = document.getElementById('worker-count');
const lastUpdateEl = document.getElementById('last-update');
const NOTE_COLORS = ['#FF595E', '#FFCA3A', '#8AC926', '#1982C4', '#6A4C93', '#F15BB5', '#00F5D4', '#00BBF9'];

let activeTab = null;
let activeProjectId = null;
let activeSpec = null;
let projectConfigError = '';
let notesData = [];
let showArchivedNotes = false;
let iterationsData = [];
let knownIterationIds = new Set();
let iterationPollTimer = null;
let iterationLimit = 100;
let llmControlState = 'running';
let llmPressTracked = false; // becomes true on the first button press
let liveAutoscrollEnabled = true;
let livePollInterval = null;
let logsPollInterval = null;
let metricSchema = {};
let championGen = null;
let scoreTypes = {};
let activeScoreKey = null;
let activeScoreDirection = 'higher';

function scoreOf(typeSpec, metrics) {
  if (!typeSpec || !metrics) return null;
  try {
    if (typeSpec.compose === 'product') {
      const keys = typeSpec.metrics || [];
      const vals = keys.map(k => metrics[k]).filter(v => v !== undefined && v !== null && v !== '');
      if (vals.length !== keys.length) return null;
      return vals.reduce((a, b) => a * Number(b), 1);
    }
    if (typeSpec.compose === 'single') {
      const v = metrics[typeSpec.metric];
      return (v === undefined || v === null || v === '') ? null : Number(v);
    }
    let total = 0, used = false;
    for (const [k, w] of Object.entries(typeSpec.weights || {})) {
      const v = metrics[k];
      if (v === undefined || v === null || v === '') continue;
      const weight = typeof w === 'object' ? Number(w.weight || 1) : Number(w);
      if (!weight) continue;
      total += weight * Number(v);
      used = true;
    }
    return used ? total : null;
  } catch (e) { return null; }
}
// Presentation only: scores and metrics keep full precision in state/API,
// scoring, sorting and goals.  Integer-valued numbers render as integers;
// non-integers render with at most 3 fractional digits (trailing zeros
// trimmed).  Never scientific notation.
function fmtScore(v) {
  if (v === null || v === undefined || v === '') return '--';
  const n = Number(v);
  if (!Number.isFinite(n)) return '--';
  if (Math.abs(n - Math.round(n)) < 1e-9) return String(Math.round(n));
  const s = n.toFixed(3).replace(/\.?0+$/, '');
  return (s === '-0' || s === '') ? '0' : s;
}
function fmtWhen(ts) {
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
function populateScoreTypes(snap) {
  const s = (snap && snap.scores) || {};
  const types = s.types || {};
  const keys = Object.keys(types);
  if (!keys.length) { scoreTypes = {}; return; }
  const changed = JSON.stringify(scoreTypes) !== JSON.stringify(types);
  scoreTypes = types;
  const sel = document.getElementById('score-type-select');
  if (changed || sel.options.length !== keys.length) {
    sel.innerHTML = '';
    keys.forEach(k => {
      const opt = document.createElement('option');
      opt.value = k;
      opt.textContent = types[k].label || k;
      sel.appendChild(opt);
    });
  }
  if (s.active && types[s.active]) {
    if (sel.value !== s.active && !changed) sel.value = s.active;
    else if (changed) sel.value = s.active;
    activeScoreKey = s.active;
  } else {
    activeScoreKey = sel.value || keys[0];
  }
  const t = types[activeScoreKey] || {};
  activeScoreDirection = t.direction === 'lower' ? 'lower' : 'higher';
}
function changeScoreType() {
  const sel = document.getElementById('score-type-select');
  activeScoreKey = sel.value;
  const t = scoreTypes[activeScoreKey] || {};
  activeScoreDirection = t.direction === 'lower' ? 'lower' : 'higher';
  renderIterations();
  renderBestFromRows();
}

// ------------------------------------------------------------------ //
// helpers
// ------------------------------------------------------------------ //
function escapeHtml(text) {
  const div = document.createElement('div');
  div.textContent = text;
  // innerHTML escapes only & < > — add quotes so the result is safe inside
  // double-quoted attributes (title="...") as well as in text content.
  return div.innerHTML.replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function systemAlert(message) {
  const modal = document.getElementById('system-modal');
  const text = document.getElementById('system-modal-text');
  const btn = document.getElementById('system-modal-ok');
  text.textContent = message;
  btn.style.display = 'inline-flex';
  document.getElementById('system-modal-cancel').style.display = 'none';
  modal.style.display = 'flex';
  btn.onclick = () => { modal.style.display = 'none'; };
}
function systemConfirm(message, onConfirm) {
  const modal = document.getElementById('system-modal');
  const text = document.getElementById('system-modal-text');
  const okBtn = document.getElementById('system-modal-ok');
  const cancelBtn = document.getElementById('system-modal-cancel');
  text.textContent = message;
  okBtn.style.display = 'inline-flex';
  cancelBtn.style.display = 'inline-flex';
  modal.style.display = 'flex';
  cancelBtn.onclick = () => { modal.style.display = 'none'; };
  okBtn.onclick = () => { modal.style.display = 'none'; if (onConfirm) onConfirm(); };
}
function formatBytes(bytes) {
  if (bytes === null || bytes === undefined || isNaN(bytes)) return '--';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (bytes >= 1000 && i < units.length - 1) { bytes /= 1000; i++; }
  return `${bytes.toFixed(2)} ${units[i]}`;
}
function formatTime(sec) {
  if (sec === null || sec === undefined || isNaN(sec)) return '--';
  return `${Number(sec).toFixed(2)}s`;
}
function formatETA(etaStr) {
  if (etaStr === null || etaStr === undefined || etaStr === '--') return '--';
  let seconds;
  if (typeof etaStr === 'number') seconds = etaStr;
  else {
    const match = String(etaStr).match(/([\d.]+)s/);
    if (!match) return etaStr;
    seconds = parseFloat(match[1]);
  }
  if (seconds >= 3600) return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`;
  if (seconds >= 60) return `${Math.floor(seconds / 60)}m ${Math.floor(seconds % 60)}s`;
  return `${Math.floor(seconds)}s`;
}
function formatTimestamp(ts) {
  if (!ts) return '--';
  return new Date(ts * 1000).toLocaleString();
}
async function api(path, opts = {}) {
  const res = await fetch(path, { headers: { 'Content-Type': 'application/json' }, ...opts });
  let data = null;
  try { data = await res.json(); } catch (e) { data = null; }
  if (!res.ok) throw new Error((data && data.error) || `HTTP ${res.status}`);
  return data;
}
function closeModal(id) { document.getElementById(id).style.display = 'none'; }

// ------------------------------------------------------------------ //
// navigation
// ------------------------------------------------------------------ //
let currentView = 'dashboard';
let prevView = 'dashboard';

// ---- unsaved Settings changes -------------------------------------------
let settingsSnapshot = null;      // fingerprint of the form as LOADED
let settingsLeaveTarget = null;   // where a blocked switchView wanted to go

// Every input/select/textarea in the Settings screen as one comparable
// string.  Comparing values (not a "changed" flag) means a field edited and
// then typed back to its loaded value is clean again — no nagging after
// fixing a typo by hand.
function settingsFingerprint() {
  const root = document.getElementById('view-config');
  if (!root) return '';
  const parts = [];
  root.querySelectorAll('input, select, textarea').forEach(el => {
    if (!el.id) return;
    parts.push(`${el.id}=${el.type === 'checkbox' ? (el.checked ? '1' : '0') : el.value}`);
  });
  return parts.join('\u0001');
}

function markSettingsClean() { settingsSnapshot = settingsFingerprint(); }

function settingsDirty() {
  return settingsSnapshot !== null && settingsFingerprint() !== settingsSnapshot;
}

async function unsavedApplyAndLeave() {
  closeModal('unsaved-settings-modal');
  const target = settingsLeaveTarget || prevView || 'dashboard';
  settingsLeaveTarget = null;
  await applyConfig();                 // may reload the form on success
  markSettingsClean();
  switchView(target);
}

function unsavedDiscardAndLeave() {
  closeModal('unsaved-settings-modal');
  const target = settingsLeaveTarget || prevView || 'dashboard';
  settingsLeaveTarget = null;
  markSettingsClean();                 // leave the abandoned edits in the DOM …
  switchView(target);                  // … the next load re-reads the server
}

// Closing or reloading the tab counts as leaving the page too.
window.addEventListener('beforeunload', (e) => {
  if (currentView === 'config' && settingsDirty()) {
    e.preventDefault();
    e.returnValue = '';
  }
});

function switchView(viewName) {
  // Leaving Settings with unsaved changes: ask instead of losing them.
  if (currentView === 'config' && viewName !== 'config' && settingsDirty()) {
    settingsLeaveTarget = viewName;
    const modal = document.getElementById('unsaved-settings-modal');
    if (modal) { modal.style.display = 'flex'; return; }
  }
  // No dependence on `event`: callable from buttons AND programmatically.
  if (viewName !== 'config') prevView = viewName;
  currentView = viewName;
  document.querySelectorAll('.nav-item').forEach(n => n.classList.toggle('active', n.dataset.view === viewName));
  ['dashboard', 'projects', 'notes', 'config', 'debug'].forEach(v => {
    const el = document.getElementById(`view-${v}`);
    if (el) el.style.display = v === viewName ? 'block' : 'none';
  });
  if (viewName === 'projects') { loadProjects(); loadSets(); }
  if (viewName === 'notes') loadNotes();
  if (viewName === 'config') switchSettingsTab(settingsTab || 'general');
  if (viewName === 'dashboard') { startIterationPolling(); loadActive(); }
}

// ------------------------------------------------------------------ //
// settings view — General / Active Project / LLM Servers
// ------------------------------------------------------------------ //
let settingsTab = 'general';
let budgetSid = null;
function openSettingsBar(tab) {
  switchView('config');
  if (tab) switchSettingsTab(tab);
}
function closeSettingsBar() {
  switchView(prevView);
}
function switchSettingsTab(tab) {
  if (tab === 'project' && projectTabHidden()) tab = 'general';
  // Leaving the servers tab mid-edit: the editor row would silently die.
  if (editingServerId && tab !== settingsTab) {
    systemConfirm('Leave the endpoint editor? Unsaved changes will be lost.', () => {
      editingServerId = null;
      switchSettingsTab(tab);
    });
    return;
  }
  settingsTab = tab;
  document.querySelectorAll('#view-config .tab').forEach(t => t.classList.toggle('active', t.dataset.tab === tab));
  ['general', 'project', 'servers', 'toolchains'].forEach(k => {
    const el = document.getElementById(`cfg-${k}`);
    if (el) el.style.display = k === tab ? 'block' : 'none';
  });
  const apply = document.getElementById('settings-apply');
  if (apply) apply.style.display = tab === 'servers' ? 'none' : 'inline-flex';
  if (tab === 'general') loadConfig();
  if (tab === 'project') loadProjectConfig();
  if (tab === 'servers') loadActive();
  if (tab === 'toolchains') loadToolchains();
}

function setProjectTabVisible(visible) {
  const tab = document.querySelector('#view-config .tab[data-tab="project"]');
  if (tab) tab.style.display = visible ? '' : 'none';
}
function projectTabHidden() {
  const tab = document.querySelector('#view-config .tab[data-tab="project"]');
  return !tab || tab.style.display === 'none';
}
function toggleStatusExpand() {
  const expand = document.getElementById('status-expand');
  const pill = document.getElementById('status-pill');
  pill.classList.toggle('expanded', expand.style.display !== 'flex');
  expand.style.display = expand.style.display === 'flex' ? 'none' : 'flex';
  if (expand.style.display === 'flex') updateStatusPill();
}

// ------------------------------------------------------------------ //
// Welcome state: when no engine is running, hide the telemetry panels and
// show a clean picker instead of rows of empty divs.
function showWelcome(show) {
  const w = document.getElementById('welcome');
  if (!w) return;
  w.style.display = show ? 'flex' : 'none';
  const grid = document.getElementById('dash-grid');
  const iter = document.getElementById('iter-dash');
  if (grid) grid.style.display = show ? 'none' : '';
  if (iter) iter.style.display = show ? 'none' : '';
  const kpis = document.getElementById('metrics-card');
  if (kpis) kpis.style.display = show ? 'none' : '';
  const tag = document.getElementById('worker-count');
  if (tag) tag.style.display = show ? 'none' : '';
  const inject = document.getElementById('btn-inject-code');
  if (inject) inject.style.display = show ? 'none' : '';
}
async function fetchState() {
  try {
    const [wRes, sRes] = await Promise.all([api('/api/workers'), api('/api/state')]);
    renderWorkerPool({ workers: Object.keys(wRes.workers || {}).length,
                       queue: wRes.queue });
    if (wRes.no_engine || sRes.no_engine) return; // no engine — loadActive() owns the welcome state
    showWelcome(false);
    renderWorkers(wRes.workers || {}, wRes.schema || {}, wRes.telemetry || {}, sRes.best_metrics || {});
    document.getElementById('kpi-gen').textContent = sRes.generation ?? '--';
    // The chip is a POOL-WIDE knob: feed it the pool's spread, never the
    // selected project's number (an agent's KAI run can leave projects at
    // different counts — that is exactly how the chip used to lie).
    if (sRes.parallel_gens_pool) syncParallelGensPool(sRes.parallel_gens_pool);
  } catch (e) {
    // One failed poll tick is not "engine gone" — never flip the
    // dashboard to the welcome picker over a transient hiccup.
    // loadActive() is the authority on whether a project is active.
    console.error('state poll failed:', e);
  }
}
// worker pool chip: process count +/- (pool-wide) with the live queue depth
let poolWorkerTarget = null;   // last server-confirmed pool size

function renderWorkerPool(pool) {
  const n = document.getElementById('worker-pool-count');
  const q = document.getElementById('worker-queue-count');
  if (pool && pool.workers != null) {
    poolWorkerTarget = Number(pool.workers);
    if (n) n.textContent = poolWorkerTarget;
  }
  if (pool && pool.queue) {
    // A QUEUE is work waiting for a FREE WORKER: generations whose LLM work
    // is already done (their artifacts await a build/verify/score slot).
    // `total` also counted jobs already handed to a worker and running —
    // that is throughput, not a queue.  Producers parked waiting for an LLM
    // slot are likewise not a queue: that is the normal state of a busy pool.
    const sum = (m) => Object.values(m || {}).reduce((n, v) => n + Number(v || 0), 0);
    const waiting = sum(pool.queue.queued);
    const running = sum(pool.queue.running);
    const cap = Number(pool.queue.cap || 0);
    if (q) q.textContent = `q ${waiting}/${cap}`;
    if (q) q.title = `${waiting} finished generation(s) waiting for a free worker · ${running} running · cap ${cap}`;
  }
}

async function adjustWorkerPool(delta) {
  const target = Math.max(1, (poolWorkerTarget ?? 1) + delta);
  try {
    // Resize the SHARED pool globally (any engine can carry the call).
    const r = await api('/api/engine/workers', {
      method: 'POST', body: JSON.stringify({ count: target }) });
    if (r && r.error) throw new Error(r.error);
    poolWorkerTarget = Number(r.workers ?? target);
    renderWorkerPool({ workers: poolWorkerTarget });
    toast(`Worker pool: ${poolWorkerTarget} process(es)`);
  } catch (e) { systemAlert('Worker resize failed: ' + e.message); }
}

async function addWorker() {
  try {
    await api('/api/workers/add', { method: 'POST' });
    toast('Worker added.');
  } catch (e) { systemAlert('Add worker failed: ' + e.message); }
}
// ---- parallel gens (+/-): optimistic UI, coalesced absolute sends ----
let gensValue = null;     // unknown until the first server sync — never fake 1
let gensServer = null;    // last server-confirmed value
let gensSending = false;
let gensProjects = 0;     // how many engines the last pool-wide set touched
let gensSpread = null;    // {min,max} when the pool disagrees (mixed state)

function renderParallelGens() {
  const el = document.getElementById('parallel-gens-count');
  const mixed = gensSpread && gensSpread.max !== gensSpread.min;
  if (el) el.textContent = mixed ? `${gensSpread.min}–${gensSpread.max}` : (gensValue ?? '—');
  const chip = document.getElementById('parallel-gens-chip');
  if (chip) {
    chip.querySelectorAll('button').forEach(b => { b.disabled = gensValue === null; });
    chip.title = mixed
      ? `Parallel generations — pool-wide. Projects disagree right now: ${gensSpread.min} to ${gensSpread.max} (a KAI run or a per-project change). +/- sets them all.`
      : gensProjects
        ? `Parallel generations — pool-wide target for active generations (${gensProjects} active projects). Lowering drains existing generations gracefully, then resumes fair fill.`
        : 'Parallel generations — pool-wide active-generation target';
  }
}

// The pool's own spread, from /api/state. One number everywhere is the
// normal case; a spread is shown as a range instead of picking one project
// and pretending it is pool-wide.
function syncParallelGensPool(pool) {
  const mn = Number(pool && pool.min), mx = Number(pool && pool.max);
  if (!Number.isFinite(mn) || !Number.isFinite(mx)) return;
  gensProjects = Number(pool.engines || gensProjects || 0);
  const spread = { min: mn, max: mx };
  const changed = !gensSpread || gensSpread.min !== mn || gensSpread.max !== mx;
  gensSpread = spread;
  if (mn === mx) {
    if (changed || gensValue === null) { gensValue = gensServer = mn; }
  } else {
    // Keep the stepper anchored on the highest value: +/- applies pool-wide.
    if (changed || gensValue === null) { gensValue = gensServer = mx; }
  }
  if (!gensSending) renderParallelGens();
}

async function pushParallelGens() {
  if (gensSending || gensValue === gensServer) return;
  gensSending = true;
  const target = gensValue;
  try {
    const r = await api('/api/engine/parallel_gens', { method: 'POST', body: JSON.stringify({ parallel_gens: target }) });
    if (!r || !r.ok || r.parallel_gens == null) throw new Error('parallel_gens request rejected');
    const n = Number(r.parallel_gens);
    if (n !== target) { gensValue = n; renderParallelGens(); } // server clamped — reflect truth
    if (r.applied) { gensProjects = Object.keys(r.applied).length; }
    // Every engine took the value (pool-wide set): the spread collapses.
    gensSpread = { min: n, max: n };
    if (gensValue !== gensServer) {
      // Clicks arrived while this round-trip was in flight: send the latest.
      gensSending = false;
      pushParallelGens();
      return;
    }
  } catch (e) {
    // Server didn't take it: snap back to the last confirmed value.
    console.error(e);
    gensValue = gensServer;
    renderParallelGens();
  }
  gensSending = false;
}

function adjustParallelGens(delta) {
  gensValue = Math.max(1, (gensValue ?? gensServer ?? 1) + delta);
  renderParallelGens();
  pushParallelGens();
}
async function killWorkerProcess(id, displayId) {
  const label = displayId ?? id;
  systemConfirm(`Kill the process worker ${label} is currently running? The worker survives and returns to idle.`, async () => {
    try {
      const data = await api(`/api/workers/${id}/kill-process`, { method: 'POST' });
      systemAlert(data.message || (data.ok ? 'Process killed.' : 'Nothing to kill.'));
    } catch (e) { console.error(e); }
  });
}


// ------------------------------------------------------------------ //
// worker telemetry (old style: tabs + per-worker metric cards)
// ------------------------------------------------------------------ //
// worker telemetry — per-project metric cards, live from the harness
// ------------------------------------------------------------------ //

// Format a metric value for a card, honoring the metric schema's unit.
function fmtMetricValue(key, val, schema) {
  if (val === null || val === undefined || val === '') return '--';
  const num = Number(val);
  const spec = schema[key] || {};
  const unit = (spec.unit || '').toLowerCase();
  if (!isNaN(num)) {
    if (unit === 'bytes') return formatBytes(num);
    if (unit === 'b') return formatBytes(num);
    if (num >= 10000) return num.toLocaleString();
    return fmtScore(num);
  }
  return String(val);
}
// fmtMetricValue already renders the unit for byte units (B/KB/MB/GB);
// the card must not append the raw schema unit a second time.
function fmtMetricUnit(spec) {
  const raw = (spec && spec.unit) || '';
  const unit = raw.toLowerCase();
  if (unit === 'bytes' || unit === 'b') return '';
  return raw;
}

function fmtDuration(sec) {
  if (sec === null || sec === undefined) return '--';
  const s = Number(sec);
  if (isNaN(s)) return '--';
  if (s < 60) return s.toFixed(1) + 's';
  const m = Math.floor(s / 60);
  return m + 'm ' + Math.floor(s % 60) + 's';
}

async function renderWorkers(workers, schema, telemetry, bestMetrics) {
  const ids = Object.keys(workers).map(Number).sort((a, b) => a - b);
  // Display labels are always a dense 0..N-1 sequence. Internal worker IDs
  // can have gaps after add/remove, but the dashboard must not show
  // "Worker 4" as the first tab just because earlier IDs were retired.
  const displayIndex = new Map(ids.map((id, i) => [id, i]));
  const runningCount = ids.filter(id => workers[id]?.status === 'running').length;
  workerCountEl.textContent = `${runningCount} ACTIVE`;
  if (lastUpdateEl) lastUpdateEl.textContent = `Sync: ${new Date().toLocaleTimeString()}`;
  if (ids.length === 0) {
    emptyState.style.display = 'flex';
    tabsContainer.innerHTML = '';
    panelsContainer.innerHTML = '';
    return;
  }
  emptyState.style.display = 'none';
  const idSet = new Set(ids.map(String));
  [...tabsContainer.children].forEach(c => { if (!idSet.has(c.dataset.id)) c.remove(); });
  [...panelsContainer.children].forEach(c => { if (!idSet.has(c.dataset.id)) c.remove(); });
  const existingTabs = new Set([...tabsContainer.children].map(c => c.dataset.id));
  ids.forEach(id => {
    if (!existingTabs.has(String(id))) {
      const tab = document.createElement('div');
      tab.className = 'tab';
      tab.dataset.id = id;
      tab.textContent = `Worker ${displayIndex.get(id)}`;
      tab.setAttribute('role', 'button');
      tab.tabIndex = 0;
      tab.onclick = () => switchTab(id);
      tabsContainer.appendChild(tab);
      const panel = document.createElement('div');
      panel.className = 'worker-content';
      panel.dataset.id = id;
      panelsContainer.appendChild(panel);
    }
  });
  // Project metric cards: declared live fields (defaults to ALL metrics).
  let liveFields = (telemetry.live_fields || []).slice();
  if (!liveFields.length) liveFields = Object.keys(schema || {});
  ids.forEach(id => {
    const w = workers[id];
    const stage = (w.current_stage || w.status || 'idle').toLowerCase();
    const isIdle = w.status === 'idle';
    const isRunning = !isIdle;
    const stageDisplay = isIdle ? 'IDLE' : stage.replace(/_/g, ' ').toUpperCase();
    let tabStateClass = 'tab-idle';
    let workerStateClass = 'worker-idle';
    if (isRunning) {
      if (stage.includes('score')) { tabStateClass = 'tab-decompressing'; workerStateClass = 'worker-decompressing'; }
      else if (stage.includes('build')) { tabStateClass = 'tab-compressing-yellow'; workerStateClass = 'worker-compressing'; }
      else { tabStateClass = 'tab-compressing'; workerStateClass = 'worker-compressing'; }
      // Live pressure color: how close is a lower-better metric to the best?
      for (const key of liveFields) {
        const spec = schema[key] || {};
        const live = Number(w.live && w.live[key]);
        const best = Number(bestMetrics[key]);
        if (spec.direction === 'lower' && !isNaN(live) && !isNaN(best) && best > 0) {
          const ratio = (best - live) / best;
          if (ratio <= 0.01) { tabStateClass = 'tab-compressing-red'; }
          else if (ratio <= 0.10) { tabStateClass = 'tab-compressing-yellow'; }
          break;
        }
      }
    }
    const panel = panelsContainer.querySelector(`.worker-content[data-id="${id}"]`);
    if (panel) {
      panel.className = `worker-content ${workerStateClass}`;
      if (activeTab == id) panel.classList.add('active');
      let cards = '';
      cards += `<div class="metric-card"><div class="metric-label">Current Stage</div><div class="metric-val ${isIdle ? 'ok' : 'warn'}">${stageDisplay}</div></div>`;
      // Shared worker pool: WHICH project this worker is serving right now.
      const projLabel = w.project_name || w.project_id || (isIdle ? '—' : 'queued');
      cards += `<div class="metric-card"><div class="metric-label">Project</div><div class="metric-val" title="${escapeHtml(String(projLabel))}">${escapeHtml(String(projLabel))}</div></div>`;
      cards += `<div class="metric-card"><div class="metric-label">Generation</div><div class="metric-val">${w.generation ?? 'N/A'}</div></div>`;
      // One card per project metric (the project's custom cards).
      for (const key of liveFields) {
        const spec = schema[key] || {};
        const dir = spec.direction === 'lower' ? '▼' : '▲';
        const live = w.live && w.live[key];
        const final = w.result_metrics && w.result_metrics[key];
        const val = (live !== undefined && live !== null) ? live : final;
        const label = spec.label || key;
        const metricUnit = fmtMetricUnit(spec);
        cards += `<div class="metric-card"><div class="metric-label">${escapeHtml(label)} ${dir}</div><div class="metric-val">${fmtMetricValue(key, val, schema)}${metricUnit ? ` <span style="font-size:16px;color:var(--muted);">${escapeHtml(metricUnit)}</span>` : ''}</div></div>`;
      }
      if (isRunning) {
        if (w.model && w.model !== '—') {
          cards += `<div class="metric-card"><div class="metric-label">Model Routed</div><div class="metric-val">${escapeHtml(String(w.model))}</div></div>`;
        }
        if (w.current_ram) {
          cards += `<div class="metric-card"><div class="metric-label">Live RAM</div><div class="metric-val">${formatBytes(w.current_ram)}</div></div>`;
        }
        cards += `<div class="metric-card"><div class="metric-label">Elapsed</div><div class="metric-val">${fmtDuration(w.elapsed)}</div></div>`;
      } else if (w.outcome) {
        const ok = w.result_ok;
        cards += `<div class="metric-card"><div class="metric-label">Outcome</div><div class="metric-val ${ok ? 'ok' : 'err'}">${escapeHtml(String(w.outcome).toUpperCase())}</div></div>`;
        const t = w.result_timings || {};
        if (t.build != null || t.score0 != null) {
          const total = (Object.values(t).reduce((a, b) => a + (Number(b) || 0), 0));
          cards += `<div class="metric-card"><div class="metric-label">Pipeline Time</div><div class="metric-val">${fmtDuration(total)}</div></div>`;
        }
      }
      panel.innerHTML = `
        <div class="metrics-grid">
          ${cards}
        </div>
        <div class="action-row">
          <div class="path-display" title="${escapeHtml(w.temp_dir || 'No active directory')}">${escapeHtml(w.temp_dir || 'No active directory')}</div>
          <button class="btn btn-primary" onclick="openFolder('${escapeHtml(w.temp_dir || '')}')"><span>📂</span> Open Folder</button>
          ${isRunning ? `<button class="btn" style="border-color: var(--warning); color: var(--warning);" onclick="killWorkerProcess(${id}, ${displayIndex.get(id)})" title="Kill the running harness/candidate process — the worker survives">☠ Kill Process</button>` : ''}
          <button class="btn btn-danger" onclick="killWorker(${id}, ${displayIndex.get(id)})"><span>⚠</span> Kill Worker</button>
        </div>
      `;
    }
    const tab = tabsContainer.querySelector(`.tab[data-id="${id}"]`);
    if (tab) {
      tab.className = `tab ${tabStateClass}`;
      const disp = displayIndex.get(id);
      tab.textContent = isRunning ? `● Worker ${disp} ●` : `Worker ${disp}`;
      if (activeTab == id) tab.classList.add('active');
    }
  });
  if (activeTab === null && ids.length > 0) switchTab(ids[0]);
}
function switchTab(id) {
  activeTab = id;
  document.querySelectorAll('.tab').forEach(t => t.classList.toggle('active', t.dataset.id == id));
  document.querySelectorAll('.worker-content').forEach(p => p.classList.toggle('active', p.dataset.id == id));
}
async function killWorker(id, displayId) {
  const label = displayId ?? id;
  systemConfirm(`Terminate worker ${label}?`, async () => {
    try {
      const data = await api(`/api/workers/${id}/kill`, { method: 'POST' });
      if (data.ok) systemAlert(data.message);
    } catch (e) { console.error(e); }
  });
}
async function openFolder(path) {
  if (!path) return;
  try {
    const data = await api(`/open_folder/${encodeURIComponent(path)}`);
    if (!data.ok) systemAlert('Failed to open folder: ' + (data.error || ''));
  } catch (e) { console.error(e); }
}

// ------------------------------------------------------------------ //
// status pill — buttons show the LAST PRESSED request; the pill shows the
// system's ACTUAL state.  pause = drain then stop (both buttons light up
// while draining, pill stays green), stop = kill everything now.
// ------------------------------------------------------------------ //
async function handleLlmControl(action) {
  try {
    if (action === 'stop') {
      await api('/api/llm/stop', { method: 'POST' });
      llmControlState = 'stopped';
    } else if (action === 'pause') {
      await api('/api/override/llm_pause', { method: 'POST', body: 'true' });
    } else if (action === 'play') {
      const r = await api('/api/llm/resume', { method: 'POST' });
      if (r && r.error) {
        // start was refused (e.g. missing toolchain) — keep the button state
        // honest and tell the user why instead of pretending it ran.
        updateLlmButtons();
        updateStatusPill();
        systemAlert(r.error);
        return;
      }
      if (r && r.errors) {
        // Fleet resume: some (or all) engines refused — name them.
        updateLlmButtons();
        updateStatusPill();
        systemAlert('Could not resume: ' + Object.entries(r.errors)
          .map(([pid, e]) => `${pid}: ${e}`).join('; '));
        if (!r.ok) return;
      }
      llmControlState = 'running';
    }
    llmPressTracked = true;
    updateLlmButtons();
    updateStatusPill();
  } catch (e) {
    console.error('LLM control failed', e);
    systemAlert('Command transmission failed.');
  }
}
function updateLlmButtons(engineState, generating) {
  const playBtn = document.getElementById('btn-play');
  const pauseBtn = document.getElementById('btn-pause');
  const stopBtn = document.getElementById('btn-stop');
  if (!playBtn || !pauseBtn || !stopBtn) return;
  [playBtn, pauseBtn, stopBtn].forEach(b => { b.className = 'llm-btn'; });
  if (llmControlState === 'running') {
    playBtn.classList.add('active-play');
  } else if (llmControlState === 'pausing') {
    // pause is the active request; play stays lit while the drain runs.
    pauseBtn.classList.add('active-pause');
    if (engineState === 'running' || engineState === 'pausing' || generating) {
      playBtn.classList.add('active-play');
    }
  } else if (llmControlState === 'stopped') {
    stopBtn.classList.add('active-stop');
  }
}
async function updateStatusPill() {
  try {
    const [statusData, activeData] = await Promise.all([
      api('/api/llm/status'), api('/api/active').catch(() => null),
    ]);
    const dot = document.getElementById('status-dot');
    const text = document.getElementById('status-text');
    dot.className = 'status-dot';
    const engines = (activeData && activeData.engines) || [];
    const hasPool = !!(activeData && Array.isArray(activeData.engines));
    // Pool counts from the server (one truth): the pill's mixed-state
    // label and LED are built from these, never from the selected
    // engine's state standing in for the whole fleet.
    const pool = (activeData && activeData.pool) || null;
    renderFleet(engines);
    // Keep the project rows' play/pause/stop cluster honest even when a
    // KAI/curl change moved the pool behind the dashboard's back: the pill
    // already polls the pool every second — mirror it into the rows.
    // /api/active answers {"no_engine": true} when the pool is EMPTY, so
    // the empty case must clear the rows too, not just a changed list.
    if (currentView === 'projects' && activeData) {
      const nextEng = {};
      engines.forEach(e => { if (e && e.project_id != null) nextEng[e.project_id] = e; });
      if (JSON.stringify(nextEng) !== JSON.stringify(projectsEngines)) {
        projectsEngines = nextEng;
        renderProjects();
      }
    }
    if ((statusData && statusData.no_engine) || (hasPool && engines.length === 0)) {
      // Nothing is broken — the dashboard answers, the servers are there,
      // there is just no engine in the pool yet.  "DOWN" scared users out
      // of a healthy, waiting system.
      dot.classList.add('yellow');
      text.textContent = 'SYSTEM READY';
      document.getElementById('detail-project').textContent = 'none';
      document.getElementById('detail-status').textContent = 'NO ENGINE';
      document.getElementById('detail-guardrails').textContent = '--';
      renderLlmRows([]);
      updateLlmButtons('stopped', false);
      return;
    }
    const aggTps = statusData.agg_tps || statusData.tps || 0;
    const es = statusData.engine_state || 'unknown';
    // Before the user presses anything, mirror the real state so a reload
    // while paused/stopped shows the right button lit.
    if (!llmPressTracked) {
      if (pool && pool.n > 1) {
        // The trio drives the whole pool, so mirror the POOL: anything
        // running keeps play lit; only an all-halted pool is stopped; a
        // paused/draining mix lights pause.
        if (pool.running > 0) llmControlState = 'running';
        else if (pool.stopping + pool.stopped === pool.n) llmControlState = 'stopped';
        else llmControlState = 'pausing';
      } else if (es === 'paused' || es === 'pausing') llmControlState = 'pausing';
      else if (es === 'stopped' || es === 'stopping') llmControlState = 'stopped';
      else llmControlState = 'running';
    }
    const servers = statusData.servers || [];
    const activeSrvs = servers.filter(s => s.active);
    const selectedIds = [...new Set(activeSrvs.map(s => s.id))];
    const anyOffline = activeSrvs.some(s => s.banned || s.online === false);
    // "No LLM works" is a SYSTEM-level fact: every selected endpoint is
    // banned/offline (or none is selected at all).  The engines may be
    // alive and the producers parked — nothing can EVER generate.  The pill
    // must say DOWN, not sit there claiming IDLE.
    const noUsable = activeSrvs.length === 0
      || activeSrvs.every(s => s.banned || s.online === false);
    const generating = statusData.status === 'generating' && aggTps > 0;
    if (generating) {
      text.textContent = es === 'pausing'
        ? `PAUSING AFTER THIS @ ${aggTps.toFixed(1)} TPS`
        : `GENERATING @ ${aggTps.toFixed(1)} TPS`;
    } else if (noUsable && es !== 'stopped' && es !== 'paused') {
      text.textContent = activeSrvs.length === 0
        ? 'SYSTEM DOWN — NO LLM SELECTED'
        : 'SYSTEM DOWN — NO WORKING LLM';
    } else if (es === 'pausing') {
      text.textContent = 'PAUSING AFTER THIS';
    } else if (statusData.status === 'paused') {
      text.textContent = 'SYSTEM PAUSED';
    } else if (statusData.status === 'stopped') {
      text.textContent = 'SYSTEM STOPPED';
    } else if (statusData.status === 'generating') {
      // Producers are running but no tokens flow: never call it GENERATING.
      text.textContent = 'ACTIVE';
    } else {
      text.textContent = 'IDLE';
    }
    // Engine pool: the POOL STATE summary belongs to the expanded panel
    // (detail-status), never the pill — the pill talks about the LLMs:
    // how many endpoints are live and what they are streaming.
    let poolParts = null;
    if (hasPool && engines.length > 1) {
      const p = pool || {};
      poolParts = [
        [p.running, 'RUNNING'], [p.pausing, 'DRAINING'], [p.paused, 'PAUSED'],
        [p.stopping, 'STOPPING'], [p.stopped, 'STOPPED'],
      ].filter(x => x[0] > 0).map(x => `${x[0]} ${x[1]}`);
      // `acquired` counts every endpoint slot in use (generations plus
      // auxiliary calls such as LLM repair/lesson). `inflight` only counts
      // generation sessions, so summing it undercounts the pill when an
      // auxiliary call holds a slot.
      const streams = activeSrvs.reduce((n, s) => n + (s.acquired ?? s.inflight ?? 0), 0);
      if (noUsable) {
        text.textContent = activeSrvs.length === 0 ? 'NO LLM SELECTED' : 'NO WORKING LLM';
      } else if (streams > 0) {
        text.textContent = `${streams} ACTIVE STREAM${streams === 1 ? '' : 'S'} @ ${aggTps.toFixed(1)} TPS`;
      } else {
        text.textContent = 'NO ACTIVE STREAMS';
      }
    }
    // The pill LED: single engine — the selected servers decide.
    // Pool — red only on evidence of failure (a dead server, or the
    // WHOLE pool halted); green while anything runs or drains; yellow
    // when everything is merely paused (nothing runs, nothing is broken).
    if (pool && pool.n > 1) {
      if (anyOffline || noUsable || pool.stopping + pool.stopped === pool.n) dot.classList.add('red');
      else if (pool.running + pool.pausing > 0) dot.classList.add('green');
      else dot.classList.add('yellow');
    } else if (statusData.status === 'stopped' || noUsable) {
      dot.classList.add('red');
    } else if (selectedIds.length === 0) {
      dot.classList.add('yellow');
    } else {
      dot.classList.add('green');
    }
    document.getElementById('detail-project').textContent = activeData ? activeData.project_id : 'none';
    const statusEl = document.getElementById('detail-status');
    if (poolParts) {
      statusEl.textContent = poolParts.join(' · ');
      statusEl.style.color = aggTps > 0 ? 'var(--accent)'
        : (pool.stopping + pool.stopped === pool.n) ? 'var(--danger)' : 'var(--warning)';
    } else {
      const esLabel = es === 'pausing' ? 'PAUSING (DRAINING)' : es === 'paused' ? 'PAUSED' : es === 'stopped' ? 'STOPPED' : es === 'running' ? 'RUNNING' : es.toUpperCase();
      statusEl.textContent = esLabel;
      statusEl.style.color = generating ? 'var(--accent)' : statusData.status === 'paused' ? 'var(--warning)' : statusData.status === 'stopped' ? 'var(--danger)' : 'var(--muted)';
    }
    const gr = activeData && activeData.guardrails;
    const grEl = document.getElementById('detail-guardrails');
    grEl.textContent = gr && gr.global_off ? 'OFF' : (gr && !gr.project_enabled ? 'PROJECT OFF' : 'ON');
    grEl.style.color = gr && (gr.global_off || !gr.project_enabled) ? 'var(--danger)' : 'var(--accent)';
    renderLlmRows(statusData.servers || []);
    updateLlmButtons(es, statusData.generating);
  } catch (e) { console.warn('Status poll failed', e); }
}

// ------------------------------------------------------------------ //
// active engines fleet panel — one row per pool engine
// ------------------------------------------------------------------ //
function renderFleet(engines) {
  const c = document.getElementById('fleet-rows');
  if (!c) return;
  let list = Array.isArray(engines) ? engines : [];
  // Belt & braces: while a set is active, only its members may run.
  if (activeSetId) list = list.filter(e => projectInTarget(e.project_id, activeSetId));
  if (!list.length) {
    c.innerHTML = '<div class="empty-state fleet-empty"><span>No engines running — pick a project and press Run.</span></div>';
    return;
  }
  c.innerHTML = '';
  list.forEach(e => {
    if (!e || e.project_id == null) return;
    const id = e.project_id;
    const joining = e.engine_state === 'joining';
    const running = e.engine_state === 'running' || joining;
    const paused = e.engine_state === 'paused' || e.paused === true;
    const stateCls = joining ? 'joining' : running ? 'running' : paused ? 'paused' : 'stopped';
    const gen = e.generation != null ? e.generation : '?';
    const best = fmtScore(e.best_fitness);
    const metricBits = Object.entries(e.best_metrics || {})
      .map(([k, v]) => `${escapeHtml(k)}=${escapeHtml(fmtScore(v))}`)
      .join(' ');
    const name = e.name != null ? e.name : String(id);
    const proj = (projectsData || []).find(p => p.id === id);
    const hashtags = (proj && proj.hashtags) || [];
    const row = document.createElement('div');
    row.className = 'fleet-row' + (id === activeProjectId ? ' selected' : '');
    row.innerHTML = `
      <span class="fleet-dot ${stateCls}"></span>
      <div class="fleet-main">
        <div class="fleet-line fleet-line1">
          <span class="fleet-name"><span class="fleet-name-t">${escapeHtml(name)}</span><span class="fleet-id">${escapeHtml(String(id))}</span></span>
          <span class="fleet-stat">gen <b>${escapeHtml(String(gen))}</b></span>
          ${joining ? '<span class="fleet-joining" title="Joining hashtag group — deduping shared generations (do not disturb)">JOINING</span>' : ''}
          <span class="fleet-stat fleet-pool" title="${escapeHtml(poolTitle(e))}">${poolBadges(e)}</span>
        </div>
        <div class="fleet-line fleet-line2">
          <span class="fleet-stat fleet-best">best <b>${escapeHtml(best)}</b>${metricBits ? ' <span class="fleet-metrics">' + metricBits + '</span>' : ''}</span>
          ${e.engine_error ? `<span class="fleet-error" title="${escapeHtml(e.engine_error)}">${escapeHtml(e.engine_error)}</span>` : ''}
        </div>
        ${hashtags.length ? `<div class="fleet-line fleet-line3">${hashtags.map(h => `<span class="chip tag-chip" title="Shares generations with same-code projects in #${escapeHtml(h)}">#${escapeHtml(h)}</span>`).join('')}</div>` : ''}
      </div>
      <span class="fleet-goal-slot">${goalBadge(e)}</span>
      <span class="fleet-actions">
        <button class="btn btn-sm" onclick="switchProject('${id}')">Select</button>
        <button class="btn btn-sm" onclick="fleetTogglePause('${id}', ${paused ? 'false' : 'true'})">${paused ? 'Resume' : 'Pause'}</button>
        <button class="btn btn-sm" onclick="stopEngine('${id}')">Stop</button>
      </span>`;
    c.appendChild(row);
  });
}

// Compact, tooltip-explained badges for how THIS project uses the shared
// pools: gens (parallel generations, cap, reserved endpoints) and jobs
// (queued/running worker jobs, job cap, reserved workers).
function poolBadges(e) {
  const bits = [];
  const g = e.parallel_gens != null ? e.parallel_gens : '?';
  bits.push(`⟠ ${g}${e.max_parallel ? '/' + e.max_parallel : ''}`);
  if (e.reserve) bits.push('⟠🔒');
  const run = e.jobs_running || 0, q = e.jobs_queued || 0;
  bits.push(`⚙ ${run}${q ? '+' + q : ''}${e.max_workers ? '/' + e.max_workers : ''}`);
  if (e.reserve_workers) bits.push(`⚙🔒${e.reserve_workers}`);
  return bits.map(escapeHtml).join(' ');
}

// The project's success goal, when it declares one: the criterion, and a
// clear marker once it has fired (the project is stopped by it and is not
// resumed on the next start).
function goalBadge(e) {
  const g = e && e.goal;
  if (!g || !g.when) return '';
  const cond = `${g.when.metric} ${g.when.op} ${g.when.value}`;
  const actions = (g.then || []).join(', ') || 'none';
  const tip = g.met === true
    ? `goal MET at gen ${g.met_generation}: ${g.detail || cond} — actions: ${actions}`
    : `goal: ${cond} → ${actions}`;
  return `<span class="fleet-stat fleet-goal${g.met === true ? ' met' : ''}" title="${escapeHtml(tip)}">🎯 ${escapeHtml(cond)}${g.met === true ? ' ✓' : ''}</span>`;
}

function poolTitle(e) {
  const lines = [
    `parallel generations: ${e.parallel_gens ?? '?'}` +
      (e.max_parallel ? ` (max ${e.max_parallel})` : ' (no cap)') +
      (e.reserve ? ', endpoints reserved' : ', shared pool'),
    `worker jobs: ${e.jobs_running || 0} running` +
      (e.jobs_queued ? `, ${e.jobs_queued} queued` : '') +
      (e.max_workers ? ` (max ${e.max_workers})` : ' (no cap)') +
      (e.reserve_workers ? `, ${e.reserve_workers} reserved` : ', shared pool'),
  ];
  return lines.join(' | ');
}

async function fleetTogglePause(id, paused) {
  const wantPause = paused === true || paused === 'true';
  try {
    const r = await api('/api/engine/pause', { method: 'POST', body: JSON.stringify({ project_id: id, paused: wantPause }) });
    if (r && r.error) { systemAlert(r.error); return; }
    toast(wantPause ? 'Engine paused' : 'Engine resumed');
  } catch (e) {
    console.error('Pause toggle failed', e);
    systemAlert('Pause failed: ' + e.message);
  }
}

// Per-LLM rows in the pill: one clickable row per ACTIVE CHAT, numbered
// when a server runs more than one.  Clicking opens that chat's view.
function renderLlmRows(servers) {
  const c = document.getElementById('llm-rows');
  if (!c) return;
  c.innerHTML = '';
  servers.forEach(s => {
    // streaming (backend) already means "bound, generating sessions" —
    // green while the server works, even during prefill with 0 tps.
    // The old `&& s.tps > 0` recheck made the LED flash yellow between
    // token bursts.
    const stateCls = !s.active || !s.enabled ? 'disabled'
      : (s.banned || s.online === false) ? 'banned'
      : s.streaming ? 'streaming'
      : 'busy';
    const el = document.createElement('div');
    el.className = 'llm-row';
    el.setAttribute('role', 'button');
    el.tabIndex = 0;
    el.setAttribute('aria-label', `Open live chat view for ${s.display || s.id}`);
    el.title = `click to see ${s.display} — ${s.id}`;
    el.onclick = () => openServerChat(s.id, s.chat_slot);
    const tpsLabel = s.streaming && !(s.tps > 0) ? 'prefill' : `${(s.tps ?? 0).toFixed(1)} tps`;
    el.innerHTML = `
      <span class="llm-dot ${stateCls}"></span>
      <span class="llm-name">${escapeHtml(s.display)}</span>
      <span class="llm-model">${escapeHtml(s.model || s.type || '')}</span>
      <span class="llm-stats">${s.requests ?? 0} req · ${s.failures ?? 0} fail${s.avg_seconds ? ' · ' + Number(s.avg_seconds).toFixed(0) + 's' : ''} · ${s.acquired ?? s.inflight ?? 0} live · ${tpsLabel}</span>`;
    c.appendChild(el);
  });
}

// ------------------------------------------------------------------ //
// live generations window (source selectable)
// ------------------------------------------------------------------ //
function handleLiveContainerScroll() {
  const container = document.getElementById('live-output-content');
  if (!container) return;
  liveAutoscrollEnabled = container.scrollHeight - container.scrollTop - container.clientHeight <= 5;
}
let liveServer = null;  // which endpoint's chats to focus (scroll target)
let liveSlot = null;    // which chat to scroll to (focus, not filter)
// TAB PER STREAM: an endpoint running several chats stacks several consoles;
// the tab bar above the console shows ONE stream at a time - a session id,
// never a merged view. null = not chosen yet (first stream takes it).
let liveTab = null;
let liveFlash = false;  // one-shot: flash the tab we just switched to
function openServerChat(serverId, slot) {
  liveServer = serverId;
  liveSlot = slot != null ? slot : null;
  openLiveModal();   // fetchLiveOutput resolves the clicked chat to its tab
}
function openLiveModal() {
  const modal = document.getElementById('live-output-modal');
  modal.style.display = 'flex';
  liveAutoscrollEnabled = true;
  clearInterval(livePollInterval);
  livePollInterval = setInterval(fetchLiveOutput, 150);
  fetchLiveOutput();
  const container = document.getElementById('live-output-content');
  container.removeEventListener('scroll', handleLiveContainerScroll);
  container.addEventListener('scroll', handleLiveContainerScroll);
  requestAnimationFrame(() => { container.scrollTop = container.scrollHeight; });
}
function closeLiveModal() {
  document.getElementById('live-output-modal').style.display = 'none';
  clearInterval(livePollInterval);
  livePollInterval = null;
  const container = document.getElementById('live-output-content');
  if (container) container.removeEventListener('scroll', handleLiveContainerScroll);
}

async function fetchLiveOutput() {
  try {
    // Fetch every active chat; the tab bar decides which ONE is shown.
    const data = await api('/api/llm/live');
    const container = document.getElementById('live-output-content');
    if (!container) return;
    // Focus the clicked chat (if any): switch to its tab BEFORE rendering so
    // the flash+scroll target is the visible stream.
    if (liveSlot != null) {
      const s = (data.sessions || []).find(x => x.server_id === liveServer
        && String(x.slot) === String(liveSlot) && x.status === 'generating' && !x.waiting);
      if (s) { liveTab = s.id; liveFlash = true; }
      liveSlot = null;
    }
    renderLiveSessions(container, data);
    if (liveAutoscrollEnabled) container.scrollTop = container.scrollHeight;
    if (liveFlash && liveTab != null) {
      const target = [...container.querySelectorAll('.live-chat-card')]
        .find(card => card.dataset.session === String(liveTab));
      if (target) {
        target.scrollIntoView({ block: 'start', behavior: 'smooth' });
        target.classList.add('flash');
        setTimeout(() => target.classList.remove('flash'), 1600);
        liveFlash = false;
      }
    }
  } catch (e) { console.warn('Live poll failed', e); }
}
function renderLiveSessions(container, data) {
  // ONE PILL PER CHAT: every active chat gets its own console block,
  // numbered after the server name when a server runs more than one.
  //
  // A CHAT IS A STREAM.  A generation the pool has not dispatched yet has
  // produced nothing, so rendering it as a chat with a "waiting for first
  // token" body invented a state a chat cannot be in.  It is reported as a
  // count instead: how many generations are held back by pool capacity.
  const parked = Number(data.waiting_for_slot || 0);
  const sessions = (data.sessions || [])
    .filter(s => s.status === 'generating' && !s.waiting);
  if (!sessions.length) {
    const msg = parked
      ? `${parked} generation(s) not started — the pool is at capacity; nothing is streaming.`
      : (liveServer ? `No active chat on ${escapeHtml(liveServer)}.`
                    : 'No active generation — press play.');
    container.innerHTML = `<div class="console-line status-line" style="color:var(--muted);">${escapeHtml(msg)}</div>`;
    container._liveChats = new Map();
    const bar0 = document.getElementById('live-tabs');
    if (bar0) { bar0._sig = null; bar0.style.display = 'none'; }
    const sub0 = document.getElementById('live-gen-project');
    if (sub0) sub0.textContent = '';
    return;
  }
  const perServer = {};
  sessions.forEach(s => { perServer[s.server_id] = (perServer[s.server_id] || 0) + 1; });
  // The pool may run deeper than the endpoints can serve (hundreds of
  // generations for six slots).  Those are counted, never drawn as chats.
  let banner = container.querySelector('.live-parked-line');
  if (parked > 0) {
    if (!banner) {
      banner = document.createElement('div');
      banner.className = 'console-line status-line live-parked-line';
      banner.style.color = 'var(--muted)';
      container.prepend(banner);
    }
    banner.textContent = `${parked} generation(s) not started — the pool is at `
      + `capacity; ${sessions.length} streaming below.`;
  } else if (banner) {
    banner.remove();
  }
  // Legacy autoscroll contract: DOM nodes REUSED and updated in place —
  // no rebuilds, no phantom scroll events.
  const chats = container._liveChats || (container._liveChats = new Map());
  const seen = new Set();
  for (const s of sessions) {
    seen.add(s.id);
    let el = chats.get(s.id);
    if (!el) {
      const root = document.createElement('div');
      root.className = 'live-chat-card';
      root.dataset.slot = s.slot;
      root.dataset.session = s.id;
      root.innerHTML = `
        <div class="console-line chat-title-line"></div>
        <div class="console-line">&gt; PROMPT:</div>
        <div class="console-block prompt-block"></div>
        <div class="console-line" style="margin-top:10px;">&gt; OUTPUT:</div>
        <div class="console-block output-block"><span class="output-reasoning" style="color:var(--muted);" title="the model's thinking — gray, not the answer"></span><span class="output-answer"></span></div>
        <div class="console-line status-line"></div>`;
      el = {
        root,
        title: root.querySelector('.chat-title-line'),
        prompt: root.querySelector('.prompt-block'),
        output: root.querySelector('.output-block'),
        reasoning: root.querySelector('.output-reasoning'),
        answer: root.querySelector('.output-answer'),
        status: root.querySelector('.status-line'),
        project: '',
      };
      chats.set(s.id, el);
    }
    const chatLabel = liveChatLabel(s, perServer);
    el.project = s.project_id || '';
    const poolWide = (data.engines || []).length > 1;
    el.title.textContent = `> ${chatLabel}`
      + (poolWide && s.project_id ? ` · ${s.project_id}` : '')
      + ` · gen ${s.gen}`;
    el.prompt.textContent = s.prompt || 'Awaiting input...';
    // THINKING IS A TOKEN TOO: a hybrid model streams its plan first, and
    // hiding it made a working chat look dead.  It is shown — gray — and the
    // answer follows it.  `reasoning_len` is where the answer starts.
    const outText = s.text || '';
    const rlen = Math.max(0, Math.min(Number(s.reasoning_len || 0), outText.length));
    if (!outText) {
      el.reasoning.textContent = '';
      el.reasoning.style.display = 'none';
      el.answer.textContent = '… waiting for first token …';
    } else {
      el.reasoning.style.display = rlen ? '' : 'none';
      el.reasoning.textContent = rlen ? outText.slice(0, rlen) : '';
      el.answer.textContent = outText.slice(rlen);
    }
    const noServer = (data.usable_servers === 0 && (data.configured_servers || 0) > 0);
    el.status.textContent = noServer
      ? '[NO USABLE LLM SERVER — offline/banned; probing again automatically]'
      : (s.tps > 0
          ? `[STREAMING ACTIVE] ${s.tps.toFixed(1)} TPS`
          : `[STREAMING — ${s.prefill ? 'PREFILL' : 'measuring rate'}]`);
    el.status.style.color = 'var(--warning)';
    container.appendChild(el.root);
  }
  for (const [id, el] of [...chats.entries()]) {
    if (!seen.has(id)) {
      el.root.remove();
      chats.delete(id);
    }
  }
  renderLiveTabs(container, sessions, perServer);
}

function liveChatLabel(s, perServer) {
  const name = s.display || s.server_id || '';
  return perServer[s.server_id] > 1 ? `${name} ${s.slot}` : name;
}

// One tab per streaming chat (+ ALL) above the console.  The poller runs at
// 150 ms, so the bar is rebuilt ONLY when the set of streams changes - a
// per-tick innerHTML would make the tabs unclickable.
function renderLiveTabs(container, sessions, perServer) {
  const bar = document.getElementById('live-tabs');
  if (!bar) return;
  // Labels must be unique: several projects can hold the same slot number on
  // one shared endpoint, so a repeated "server 1" gets its project appended.
  const label = {};
  const counts = {};
  sessions.forEach(s => {
    const l = liveChatLabel(s, perServer);
    label[s.id] = l;
    counts[l] = (counts[l] || 0) + 1;
  });
  sessions.forEach(s => {
    const l = label[s.id];
    if (counts[l] > 1) label[s.id] = `${l} · ${s.project_id || s.id}`;
  });
  const sig = sessions.map(s => `${s.id}\u0000${label[s.id]}`).join('|');
  if (bar._sig !== sig) {
    bar._sig = sig;
    bar.innerHTML = '';
    const mk = (id, text) => {
      const b = document.createElement('button');
      b.className = 'live-tab';
      b.dataset.tab = String(id);
      b.textContent = text;
      b.onclick = () => setLiveTab(id);
      return b;
    };
    sessions.forEach(s => bar.appendChild(mk(s.id, label[s.id])));
  }
  // The selected chat may have ended between polls: fall back to the first
  // remaining stream (there is no "all" - a tab always shows ONE stream).
  if (!sessions.some(s => String(s.id) === String(liveTab))) liveTab = sessions[0].id;
  // Header subtitle: which project the shown stream is working on.
  const shown = sessions.find(s => String(s.id) === String(liveTab));
  const sub = document.getElementById('live-gen-project');
  if (sub) sub.textContent = shown && shown.project_id ? `NOW WORKING ON: ${shown.project_id}` : '';
  bar.style.display = sessions.length > 1 ? 'flex' : 'none';
  [...bar.querySelectorAll('.live-tab')].forEach(b =>
    b.classList.toggle('active', b.dataset.tab === String(liveTab)));
  const chats = container._liveChats || new Map();
  for (const [id, el] of chats)
    el.root.style.display = String(id) === String(liveTab) ? '' : 'none';
}

function setLiveTab(id) {
  liveTab = id;
  const container = document.getElementById('live-output-content');
  const chats = (container && container._liveChats) || new Map();
  const el = chats.get(id);
  if (container) {
    for (const [sid, c] of chats)
      c.root.style.display = String(sid) === String(liveTab) ? '' : 'none';
    if (liveAutoscrollEnabled) container.scrollTop = container.scrollHeight;
  }
  const bar = document.getElementById('live-tabs');
  if (bar) [...bar.querySelectorAll('.live-tab')].forEach(b =>
    b.classList.toggle('active', b.dataset.tab === String(liveTab)));
  // Subtitle follows the tab immediately (the next poll re-confirms it).
  const sub = document.getElementById('live-gen-project');
  if (sub) sub.textContent = el && el.project
    ? `NOW WORKING ON: ${el.project}` : '';
}


// ------------------------------------------------------------------ //
// iterations + analytics chart
// ------------------------------------------------------------------ //
function updateIterationLimit() {
  const val = document.getElementById('iter-limit').value;
  iterationLimit = val === 'all' ? 'all' : parseInt(val, 10);
  renderIterations();
}
// Sortable headers: click toggles asc/desc; default = newest generation first.
let iterSortKey = 'iteration';
let iterSortDir = 'desc';
const TEXT_COLUMNS = new Set(['outcome', 'prompt_snippet', 'detail']);
function sortIterations(key) {
  if (iterSortKey === key) {
    iterSortDir = iterSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    // First click on a column: ascending (spreadsheet convention); for
    // lower-better fitness this puts the best score on top.
    iterSortKey = key;
    iterSortDir = 'asc';
  }
  renderIterations();
}

function iterSortValue(item, key) {
  const v = item[key];
  if (v === null || v === undefined || v === '') return null;
  if (TEXT_COLUMNS.has(key)) return String(v).toLowerCase();
  return Number(v);
}
// Outcome CHECKLIST (dashboard.html): checked = shown.  Uncheck outcomes to
// remove them from the table — multi-select, not single-choice filtering.
// Outcomes seen in the data but absent from the static list are appended.
const OUTCOME_CHOICES = [
  ["NEW_BEST", "New Best"], ["valid", "Valid"], ["build_fail", "Build Fail"],
  ["verify_fail", "Verify Fail"], ["score_fail", "Score Fail"],
  ["no_metrics", "No Metrics"], ["guardrail_denied", "Guardrail Denied"],
  ["protected_data_modified", "Protected Data Modified"],
  ["duplicate_skip", "Duplicate"], ["no_code", "No Code"],
  ["rejected_dangerous", "Dangerous"], ["cancelled", "Cancelled"],
  ["request_failed", "LLM Request Failed"], ["worker_error", "Worker Error"],
];
function outcomeHiddenSet() {
  const hidden = new Set();
  document.querySelectorAll('#iter-outcome-menu input[type=checkbox]').forEach(cb => {
    if (!cb.checked) hidden.add(cb.value);
  });
  return hidden;
}
function buildOutcomeChecklist() {
  const menu = document.getElementById('iter-outcome-menu');
  if (!menu) return;
  const prev = outcomeHiddenSet();
  const seen = new Map(OUTCOME_CHOICES);
  iterationsData.forEach(it => { if (it.outcome && !seen.has(it.outcome)) seen.set(it.outcome, it.outcome); });
  menu.innerHTML = '';
  const head = document.createElement('div');
  head.className = 'outcome-check-head';
  head.innerHTML = '<a href="#" onclick="setAllOutcomes(true); return false;">all</a>' +
                   '<a href="#" onclick="setAllOutcomes(false); return false;">none</a>';
  menu.appendChild(head);
  for (const [val, label] of seen) {
    const lab = document.createElement('label');
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.value = val;
    cb.checked = !prev.has(val);
    cb.addEventListener('change', () => { updateOutcomeBtn(); filterIterations(); });
    lab.appendChild(cb);
    lab.appendChild(document.createTextNode(' ' + label));
    menu.appendChild(lab);
  }
  updateOutcomeBtn();
}
function setAllOutcomes(on) {
  document.querySelectorAll('#iter-outcome-menu input[type=checkbox]').forEach(cb => { cb.checked = on; });
  updateOutcomeBtn();
  filterIterations();
}
function updateOutcomeBtn() {
  const btn = document.getElementById('iter-outcome-btn');
  if (!btn) return;
  const hidden = [...outcomeHiddenSet()];
  btn.textContent = hidden.length
    ? `${hidden.length} hidden: ${hidden.slice(0, 2).join(', ')}${hidden.length > 2 ? '…' : ''} ▾`
    : 'All Outcomes ▾';
}
function toggleOutcomeMenu(e) {
  e.stopPropagation();
  const menu = document.getElementById('iter-outcome-menu');
  if (menu) menu.style.display = menu.style.display === 'none' ? 'block' : 'none';
}
document.addEventListener('click', e => {
  const wrap = document.getElementById('iter-outcome-check');
  const menu = document.getElementById('iter-outcome-menu');
  if (menu && wrap && !wrap.contains(e.target)) menu.style.display = 'none';
});
// Wired to the search input + outcome checklist: re-render the iteration
// table with the current filter values.  renderIterations reads the inputs
// itself, so this is just the event handler.
function filterIterations() { renderIterations(); }
function toggleArchiveFilter() {
  showArchivedNotes = !showArchivedNotes;
  const btn = document.getElementById('archive-toggle-btn');
  if (btn) btn.textContent = showArchivedNotes ? 'Active' : 'Archived';
  // reload + re-render the notes view with the flipped archive filter
  loadNotes();
}
function renderIterations() {
  const tbody = document.getElementById('iteration-tbody');
  if (!tbody) return;
  const search = (document.getElementById('iter-search')?.value || '').toLowerCase();
  const hiddenOutcomes = outcomeHiddenSet();
  const typeSpec = scoreTypes[activeScoreKey] || {};
  let scored = iterationsData.map(item => ({
    ...item,
    score: scoreOf(typeSpec, item.metrics || {}),
  }));

  let filtered = scored.filter(item => {
    if (hiddenOutcomes.has(item.outcome)) return false;
    if (search && !((item.outcome || '').toLowerCase().includes(search) || (item.detail || '').toLowerCase().includes(search) || (item.prompt_snippet || '').toLowerCase().includes(search))) return false;
    const minT = parseFloat(document.getElementById('iter-min-time')?.value);
    const maxT = parseFloat(document.getElementById('iter-max-time')?.value);
    if (!isNaN(minT) && (Number(item.gen_time) || 0) < minT) return false;
    if (!isNaN(maxT) && (Number(item.gen_time) || 0) > maxT) return false;
    return true;
  });
  // Sort by the clicked header (default: newest generation first).
  filtered.sort((a, b) => {
    const va = iterSortValue(a, iterSortKey);
    const vb = iterSortValue(b, iterSortKey);
    if (va === null && vb === null) return 0;
    if (va === null) return 1;
    if (vb === null) return -1;
    let cmp;
    if (TEXT_COLUMNS.has(iterSortKey)) cmp = va < vb ? -1 : va > vb ? 1 : 0;
    else cmp = va - vb;
    return iterSortDir === 'asc' ? cmp : -cmp;
  });
  const sliced = iterationLimit === 'all' ? filtered : filtered.slice(0, iterationLimit);
  // Header arrow indicators.
  tbody.innerHTML = '';
  if (!sliced.length) {
    const tr = document.createElement('tr');
    tr.innerHTML = '<td colspan="7" style="text-align:center;color:var(--muted);padding:18px;">No iterations recorded yet — press play and generations appear here.</td>';
    tbody.appendChild(tr);
  }
  sliced.forEach(item => {
    const tr = document.createElement('tr');
    const outcomeClass = item.outcome === 'NEW_BEST' ? 'iter-ok' : (item.outcome || '').includes('fail') || (item.outcome || '').includes('error') ? 'iter-err' : 'iter-warn';
    tr.innerHTML = `
      <td class="iter-when">${item.ts ? fmtWhen(item.ts) : '--'}</td>
      <td>${item.iteration}</td>
      <td class="${outcomeClass}">${escapeHtml(item.outcome)}</td>
      <td>${fmtScore(item.score)}</td>
      <td>${item.gen_time ? Number(item.gen_time).toFixed(2) : '--'}</td>
      <td class="iter-prompt" title="${escapeHtml(item.prompt_snippet)}">${escapeHtml(item.prompt_snippet)}</td>
      <td class="iter-detail" title="${escapeHtml(item.detail)}">${escapeHtml(item.detail)}</td>
    `;
    tbody.appendChild(tr);
  });
  document.querySelectorAll('.iteration-table th.sortable').forEach(th => {
    const arrow = th.querySelector('.sort-arrow');
    if (!arrow) return;
    arrow.textContent = th.dataset.sort === iterSortKey ? (iterSortDir === 'asc' ? '▲' : '▼') : '';
  });

  drawScoreChart(scored.filter(i => i.score !== null));
}
// Dashed goal line for the chart: only when the goal's metric is what the
// chart actually plots — the score key itself, or the single metric a
// composite weighs.  A target in different units would be a lie.
function chartTargetValue() {
  const p = (projectsData || []).find(x => x.id === activeProjectId);
  const g = p && p.goal && p.goal.when;
  if (!g || typeof g.value !== 'number') return null;
  const t = scoreTypes[activeScoreKey] || {};
  const wk = Object.keys(t.weights || {});
  const match = g.metric === activeScoreKey || (wk.length === 1 && wk[0] === g.metric);
  return match ? g.value : null;
}
function drawScoreChart(scored) {
  const canvas = document.getElementById('score-chart');
  if (!canvas) return;
  const dpr = window.devicePixelRatio || 1;
  const rect = canvas.parentElement.getBoundingClientRect();
  canvas.width = rect.width * dpr;
  canvas.height = 190 * dpr;
  canvas.style.height = '190px';
  const ctx = canvas.getContext('2d');
  ctx.scale(dpr, dpr);
  const W = rect.width, H = 190;
  ctx.clearRect(0, 0, W, H);
  // Histogram of the LAST 50 VALID entries: one bar per scored generation.
  const pts = scored
    .filter(i => i.outcome === 'valid' || i.outcome === 'NEW_BEST')
    .slice()
    .sort((a, b) => a.iteration - b.iteration)
    .slice(-50)
    .map(i => ({ x: i.iteration, y: i.score }));
  if (pts.length < 1) {
    ctx.fillStyle = '#555';
    ctx.font = '16px monospace';
    ctx.fillText('no valid scored generations yet', 12, H / 2);
    return;
  }
  const pad = 12;
  const x0 = pad, x1 = W - pad, y0 = pad, y1 = H - 34;
  const ys = pts.map(p => p.y).filter(Number.isFinite);
  if (!ys.length) {
    ctx.fillStyle = '#555';
    ctx.font = '16px monospace';
    ctx.fillText('no valid scored generations yet', 12, H / 2);
    return;
  }
  const target = chartTargetValue();
  const targetFinite = (target !== null && Number.isFinite(Number(target))) ? Number(target) : null;
  const bestIdx = pts.reduce((bi, p, i, arr) => (activeScoreDirection === 'lower' ? p.y < arr[bi].y : p.y > arr[bi].y) ? i : bi, 0);
  // Fit the axis to the actual score window, not to zero or 4x the best:
  // near-equal absolute scores differ only in the last digits, which made
  // every histogram bar look flat.  Full precision is used for placement;
  // only the labels are formatted.
  const rawMin = Math.min(...ys);
  const rawMax = Math.max(...ys);
  const rawSpan = rawMax - rawMin;
  const magnitude = Math.max(Math.abs(rawMin), Math.abs(rawMax), 1e-9);
  let span = rawSpan > 0 ? rawSpan : Math.max(magnitude * 0.002, 1e-9);
  let includeTarget = false;
  if (targetFinite !== null) {
    const dist = targetFinite < rawMin ? rawMin - targetFinite : targetFinite - rawMax;
    includeTarget = dist <= span * 4;
  }
  let lo = rawMin, hi = rawMax;
  if (includeTarget) { lo = Math.min(lo, targetFinite); hi = Math.max(hi, targetFinite); span = hi - lo; }
  const padding = Math.max(span * 0.15, magnitude * 1e-6, 1e-9);
  const ymin = lo - padding;
  const ymax = hi + padding;
  const spanY = ymax - ymin;
  const sy = (y) => y1 - ((y - ymin) / spanY) * (y1 - y0);
  ctx.strokeStyle = 'rgba(255,255,255,0.06)';
  ctx.lineWidth = 1;
  for (let g = 0; g <= 4; g++) {
    const gy = y0 + (g / 4) * (y1 - y0);
    ctx.beginPath(); ctx.moveTo(x0, gy); ctx.lineTo(x1, gy); ctx.stroke();
  }
  const n = pts.length;
  const bw = (x1 - x0) / n;
  ctx.save();
  ctx.beginPath(); ctx.rect(x0, y0, x1 - x0, y1 - y0); ctx.clip();
  pts.forEach((p, i) => {
    const w = bw * 0.72;
    const bx = x0 + i * bw + (bw - w) / 2;
    const by = sy(p.y);
    const top = Math.max(y0, Math.min(y1, by));
    const hgt = Math.max(y1 - top, 2);
    const best = i === bestIdx;
    ctx.save();
    if (best) { ctx.shadowColor = 'rgba(0,232,124,0.6)'; ctx.shadowBlur = 12; }
    ctx.fillStyle = best ? '#00ff8c' : '#00e87c';
    ctx.beginPath();
    ctx.roundRect(bx, top, w, hgt, [3, 3, 0, 0]);
    ctx.fill();
    ctx.restore();
  });
  if (includeTarget && targetFinite !== null) {
    const ty = sy(targetFinite);
    ctx.save();
    ctx.shadowColor = 'rgba(0,0,0,0.9)';
    ctx.shadowBlur = 4;
    ctx.setLineDash([6, 4]);
    ctx.strokeStyle = '#e8c14a';
    ctx.lineWidth = 1.4;
    ctx.beginPath(); ctx.moveTo(x0, ty); ctx.lineTo(x1, ty); ctx.stroke();
    ctx.fillStyle = '#e8c14a';
    ctx.font = 'bold 16px monospace';
    const label = `target ${fmtScore(targetFinite)}`;
    const ly = ty > y0 + 16 ? ty - 5 : ty + 16;
    // double pass thickens the dark halo so the label reads over bright bars
    ctx.fillText(label, x0 + 4, ly);
    ctx.fillText(label, x0 + 4, ly);
    ctx.restore();
  }
  ctx.restore();
  ctx.fillStyle = '#888';
  ctx.font = '16px monospace';
  ctx.fillText(`score ${fmtScore(ymin)} – ${fmtScore(ymax)}`, x0 + 4, y0 + 16);
  // gen number under each bar; thin out only if labels would collide
  ctx.font = '16px monospace';
  ctx.textAlign = 'center';
  const labelW = String(pts[n - 1].x).length * 9.6 + 4;
  const step = Math.max(1, Math.ceil(labelW / bw));
  pts.forEach((p, i) => {
    if (i % step === 0) ctx.fillText(String(p.x), x0 + i * bw + bw / 2, y1 + 18);
  });
  ctx.textAlign = 'left';
}
function renderBestFromRows() {
  const typeSpec = scoreTypes[activeScoreKey] || {};
  let best = null;
  iterationsData.forEach(item => {
    const s = scoreOf(typeSpec, item.metrics || {});
    if (s === null) return;
    if (best === null) best = { score: s, item };
    else if (activeScoreDirection === 'lower' ? s < best.score : s > best.score) best = { score: s, item };
  });
  const fitEl = document.getElementById('kpi-fitness');
  if (!best) { fitEl.textContent = '--'; return; }
  fitEl.textContent = fmtScore(best.score);
  document.getElementById('kpi-fitness-delta').textContent = activeScoreKey || '';
  // metric chips: raw values of the best row under this score
  const card = document.getElementById('metrics-card');
  card.querySelectorAll('.metric-chip').forEach(c => c.remove());
  for (const [key, spec] of Object.entries(metricSchema)) {
    const val = best.item.metrics ? best.item.metrics[key] : undefined;
    const chip = document.createElement('div');
    chip.className = 'kpi-pill metric-chip';
    const dir = spec.direction === 'lower' ? '▼' : '▲';
    chip.innerHTML = `<div><div class="kpi-label">${escapeHtml(spec.label || key)} ${dir}</div><div class="kpi-value">${val !== undefined && val !== null && val !== '' ? fmtScore(val) : '--'} <span style="font-size:16px;color:var(--muted);">${escapeHtml(spec.unit || '')}</span></div></div><div class="kpi-delta">w=${spec.weight}</div>`;
    card.appendChild(chip);
  }
}
async function pollIterations() {
  try {
    const data = await api('/api/iterations');
    const all = data.iterations || [];
    const newItems = all.filter(item => !knownIterationIds.has(item.iteration));
    if (newItems.length > 0) {
      newItems.forEach(item => knownIterationIds.add(item.iteration));
      iterationsData = [...iterationsData, ...newItems];
    }
    if (newItems.length) buildOutcomeChecklist();
    renderIterations();
    renderBestFromRows();
  } catch (e) { console.warn('Iteration poll failed', e); }
}
function startIterationPolling() {
  if (iterationPollTimer) return;
  pollIterations();
  iterationPollTimer = setInterval(pollIterations, 2000);
}

// ------------------------------------------------------------------ //
// LLM servers (dashboard mini + servers view)
// ------------------------------------------------------------------ //


async function loadActive() {
  let snap = null;
  try {
    const s = await api('/api/active');
    if (!s.no_engine) snap = s; // no_engine = clean "no engine" signal (200, not an error)
  } catch (e) { /* no engine running — same path as below */ }
  if (snap) {
    activeProjectId = snap.project_id;
    setProjectTabVisible(true);
    metricSchema = snap.metrics_schema || {};
    populateScoreTypes(snap);
    showWelcome(false);
    document.getElementById('dash-project-title').textContent = snap.project_name;
    document.getElementById('dash-breadcrumbs').textContent = `PROJECT · ${snap.project_id.toUpperCase()}`;
    if (settingsTab === 'servers' && currentView === 'config') { renderServers(snap.llm); loadModelStats(); }
    if (iterationsData.length) { renderIterations(); renderBestFromRows(); }
    return;
  }
  metricSchema = {};
  showWelcome(true);
  document.getElementById('dash-project-title').textContent = 'No active project';
  document.getElementById('dash-breadcrumbs').textContent = 'PROJECT';
  setProjectTabVisible(!!settingsProjectId);
  if (settingsTab === 'project' && !settingsProjectId) switchSettingsTab('general');
  // No engine running (fresh install): still show the server registry
  // and the learned scoreboard (both read config.json / its stats file
  // directly), so Settings → LLM Servers works pre-launch.
  if (settingsTab === 'servers' && currentView === 'config') {
    try {
      const c = await api('/api/config');
      renderServers(c.llm || {});
    } catch (e2) { console.warn('servers fallback failed', e2); }
    loadModelStats();
  }
}

// The servers table is schema-driven: SERVER_EDIT_FIELDS is the single
// definition of what an endpoint row can edit — the editor grid, the
// payload and the validation all come from it (no per-field prose twice).
const SERVER_EDIT_FIELDS = [
  { key: 'label',  label: 'Label', type: 'text', placeholder: 'empty = show the id' },
  { key: 'type',   label: 'Type',  type: 'select',
    options: [['llama', 'llama.cpp (/completion)'], ['openai', 'OpenAI-compatible'], ['remote', 'Remote template']] },
  { key: 'url',    label: 'URL (llama/remote) or base URL (openai)', type: 'text' },
  { key: 'model',  label: 'Model', type: 'text' },
  { key: 'api_key', label: 'API key — blank keeps the stored one', type: 'password', placeholder: '••••••' },
  { key: 'max_concurrent', label: 'Max concurrent', type: 'number', min: 1 },
  { key: 'timeout', label: 'Timeout (s)', type: 'number', min: 1 },
  { key: 'tier',   label: 'Tier', type: 'select',
    options: [['tiny', 'tiny'], ['small', 'small'], ['large', 'large']] },
  { key: 'priority', label: 'Priority', type: 'number', min: 0 },
  { key: 'context_window', label: 'Context window (0 = unknown)', type: 'number', min: 0 },
];
let editingServerId = null;
let serversLlmCache = null;

function renderServers(llm, force) {
  serversLlmCache = llm;
  // The status poller re-renders this table every second; rebuilding it while a
  // row editor is open wipes whatever the user is typing (the editor re-renders
  // from the SAVED spec, so edits vanish mid-keystroke). Freeze the table until
  // ✓/✕ closes the editor — both re-render through here.
  if (editingServerId && !force) return;
  const tbody = document.getElementById('servers-tbody');
  tbody.innerHTML = '';
  const servers = llm.servers || [];

  // Say which routing mode is LIVE: the scoreboard only drives picks in
  // adaptive mode, so a chip advertising adaptive while tier/priority
  // order runs would be a lie.
  const chip = document.getElementById('routing-mode-chip');
  if (chip) {
    const mode = String(llm.routing || 'cost').toLowerCase();
    chip.textContent = mode === 'adaptive'
      ? 'Routing: ADAPTIVE — this scoreboard picks the best quality-per-$ model per skill'
      : `Routing: ${mode.toUpperCase()} (tier/priority order) — this scoreboard is advisory; set config llm.routing = "adaptive" to let it pick per skill`;
  }

  if (!servers.length) { tbody.innerHTML = '<tr><td colspan="13" style="text-align:center;color:var(--muted);">No servers.</td></tr>'; return; }
  servers.forEach(s => {
    const active = (llm.active_ids || []).includes(s.id);
    const editing = editingServerId === s.id;
    const tr = document.createElement('tr');
    tr.id = `server-row-${s.id}`;
    const actions = editing
      ? `<button class="btn btn-sm" title="Apply changes" style="border-color:var(--accent);color:var(--accent);" onclick="applyEditServer('${s.id}')">✓</button><button class="btn btn-sm" title="Cancel — discard changes" onclick="cancelEditServer('${s.id}')">✕</button>`
      : `<button class="btn btn-sm" title="Edit all fields of this endpoint" onclick="startEditServer('${s.id}')">✎</button><button class="btn btn-sm" title="Probe the endpoint (health check)" onclick="healthCheck('${s.id}')">⟳</button><button class="btn btn-sm" title="Set usage budget (max tokens / generations / reset)" onclick="openBudgetModal('${s.id}')">$</button><button class="btn btn-sm" title="Remove this endpoint" style="border-color:var(--danger);color:var(--danger);" onclick="removeServer('${s.id}')">✕</button>`;
    tr.innerHTML = `
      <td><input type="checkbox" ${active ? 'checked' : ''} onchange="toggleServerActive('${s.id}', this.checked)"></td>
      <td class="llm-label-cell" style="max-width:150px;overflow:hidden;" data-label="${escapeHtml(s.label || '')}"><b title="${escapeHtml(s.label || s.id)}" style="display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(s.label || s.id)}</b>${s.label && s.label !== s.id ? `<div class="iter-prompt" style="font-size:16px;color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(s.id)}</div>` : ''}</td><td>${escapeHtml(s.type)}</td><td class="iter-prompt" style="max-width:110px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHtml(s.url || s.base_url)}">${escapeHtml(s.url || s.base_url)}</td>
      <td style="max-width:104px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHtml(s.model || '')}">${escapeHtml(s.model || '')}</td><td>${escapeHtml(s.tier || 'small')}</td><td>${escapeHtml(s.priority ?? 1)}</td><td>${s.context_window ? s.context_window : '?'}</td><td>${s.inflight ?? 0}/${s.max_concurrent ?? '—'}</td>
      <td class="${s.banned ? 'iter-err' : s.busy ? 'iter-warn' : s.online === false ? 'iter-err' : 'iter-ok'}" title="${escapeHtml(s.banned ? (s.ban_reason || 'banned') : '')}">${s.banned ? 'BANNED' : s.busy ? 'busy' : s.online === false ? 'offline' : 'ok'}</td>
      <td>${(s.stats ? `${s.stats.requests || 0} req${s.stats.failures ? ' · ' + s.stats.failures + ' fail' : ''}${s.stats.avg_seconds ? ' · ' + Number(s.stats.avg_seconds).toFixed(0) + 's' : ''}` : '—')}</td>
      <td class="llm-budget">${renderBudgetCell(s)}</td>
      <td class="llm-actions">${actions}</td>`;
    tbody.appendChild(tr);
    if (editing) tbody.appendChild(serverEditRow(s));
  });
  markSettingsClean();   // servers tab loaded — same baseline rule
}

function serverEditRow(s) {
  const tr = document.createElement('tr');
  tr.className = 'server-edit-row';
  const vals = {
    label: s.label || '', type: s.type || 'llama',
    url: s.base_url || s.url || '', model: s.model || '',
    api_key: '',   // never prefilled — secrets stay in secrets.json
    max_concurrent: s.max_concurrent ?? 1, timeout: Math.round(s.timeout ?? 1200),
    tier: s.tier || 'small', priority: s.priority ?? 1,
    context_window: s.context_window ?? 0,
  };
  const cells = SERVER_EDIT_FIELDS.map(f => {
    const v = escapeHtml(String(vals[f.key] ?? ''));
    const id = `se-${f.key}`;
    let input;
    if (f.type === 'select') {
      input = `<select id="${id}">${f.options.map(([ov, ol]) =>
        `<option value="${ov}"${ov === vals[f.key] ? ' selected' : ''}>${ol}</option>`).join('')}</select>`;
    } else {
      input = `<input id="${id}" type="${f.type}" value="${v}"${f.min != null ? ` min="${f.min}"` : ''} placeholder="${escapeHtml(f.placeholder || '')}">`;
    }
    return `<label>${escapeHtml(f.label)}${input}</label>`;
  }).join('');
  tr.innerHTML = `<td colspan="13"><div class="server-edit-grid">${cells}
    <div class="server-edit-note">id <b>${escapeHtml(s.id)}</b> is fixed — it keys the stored key, health and budget.</div>
  </div></td>`;
  return tr;
}

function startEditServer(id) {
  editingServerId = id;
  renderServers(serversLlmCache, true);
  const first = document.getElementById('se-label');
  if (first) first.focus();
}

function collectServerEdit() {
  const payload = { id: editingServerId };
  for (const f of SERVER_EDIT_FIELDS) {
    const el = document.getElementById(`se-${f.key}`);
    if (!el) return null;
    let v = el.value;
    if (f.type === 'number') {
      v = Number(v);
      if (!Number.isFinite(v) || (f.min != null && v < f.min)) {
        systemAlert(`${f.label}: need a number ≥ ${f.min}.`); return null;
      }
    } else {
      v = v.trim();
    }
    if (f.key === 'url' && !v) { systemAlert('A URL is required.'); return null; }
    payload[f.key] = v;
  }
  // One URL field serves both shapes; the type decides where it lands.
  if (payload.type === 'openai') { payload.base_url = payload.url; payload.url = ''; }
  else { payload.url = payload.url; payload.base_url = ''; }
  return payload;
}

function applyEditServer(id) {
  const payload = collectServerEdit();
  if (!payload) return;
  systemConfirm(`Apply these changes to endpoint "${id}"? The new settings take effect from the next request.`, async () => {
    try {
      const r = await api('/api/servers/update', { method: 'POST', body: JSON.stringify(payload) });
      editingServerId = null;
      // The engine may clamp a raise to the box's real slot count; say so
      // instead of letting the number silently snap back.
      const ch = (r && r.changes) || [];
      toast(ch.length ? 'Endpoint updated — ' + ch.join('; ') : 'Endpoint updated.');
      loadActive();
    } catch (e) { systemAlert('Update failed: ' + e.message); }
  });
}

function cancelEditServer(id) {
  const close = () => { editingServerId = null; renderServers(serversLlmCache); };
  if (settingsDirty()) {
    systemConfirm(`Discard the changes to endpoint "${id}"?`, close);
  } else {
    close();
  }
}
async function loadModelStats() {
  const tbody = document.getElementById('modelstats-tbody');
  if (!tbody) return;
  try {
    const r = await api('/api/llm/modelstats');
    const rows = (r && r.rows) || [];
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="9" style="text-align:center;color:var(--muted);">No stats yet — models earn them by working.</td></tr>';
      return;
    }
    // Per-skill guidance: group by skill, best one-shot rate first inside
    // a skill, more attempts (more evidence) breaking ties.
    rows.sort((a, b) => {
      const ra = a.skill.localeCompare(b.skill);
      if (ra) return ra;
      const va = a.oneshot_rate == null ? -1 : a.oneshot_rate;
      const vb = b.oneshot_rate == null ? -1 : b.oneshot_rate;
      return (vb - va) || (b.attempts - a.attempts) || a.server_id.localeCompare(b.server_id);
    });
    tbody.innerHTML = rows.map(x => {
      const rate = x.oneshot_rate == null ? '—' : (x.oneshot_rate * 100).toFixed(1) + '%';
      const winRate = x.win_rate == null ? '—' : (x.win_rate * 100).toFixed(1) + '%';
      // "what to stop using": real evidence (>=10 attempts), zero wins.
      const cold = x.attempts >= 10 && x.wins === 0;
      const coldAttr = cold ? ` class="iter-warn" title="No win in ${x.attempts} attempts — allowlist it out of this skill or drop it"` : '';
      return `<tr><td>${escapeHtml(x.skill)}</td><td>${escapeHtml(x.label || x.server_id)}</td><td>${escapeHtml(x.tier)}</td>` +
        `<td>${x.attempts}</td><td>${x.oneshots}</td><td>${x.wins}</td>` +
        `<td>${rate}</td><td${coldAttr}>${winRate}</td>` +
        `<td>$${Number(x.cost_usd || 0).toFixed(4)}</td></tr>`;
    }).join('');
  } catch (e) {
    // Never fail silently: a broken panel must say so (an undefined helper
    // in here once hid behind console.warn and the table just stayed blank).
    console.warn('modelstats failed', e);
    tbody.innerHTML = `<tr><td colspan="9" class="iter-err" style="text-align:center;">Scoreboard failed: ${escapeHtml(String(e && e.message || e))}</td></tr>`;
  }
}
async function toggleServerActive(id, on) {
  try {
    // Active ids live in config.json regardless of engine state — works
    // before any project launches (first run).
    const c = await api('/api/config');
    const ids = ((c.llm || {}).active_ids || []).filter(x => x !== id);
    if (on) ids.push(id);
    await api('/api/servers/active', { method: 'POST', body: JSON.stringify({ ids }) });
    loadActive();
  } catch (e) { systemAlert(e.message); }
}
function openAddServerModal() { document.getElementById('add-server-modal').style.display = 'flex'; }
async function addServer() {
  const tier = document.getElementById('as-tier').value;
  const spec = {
    id: document.getElementById('as-id').value.trim(),
    label: document.getElementById('as-label').value.trim(),
    type: document.getElementById('as-type').value,
    url: document.getElementById('as-url').value.trim(),
    model: document.getElementById('as-model').value.trim(),
    api_key: document.getElementById('as-apikey').value.trim(),
    max_concurrent: parseInt(document.getElementById('as-conc').value || '1'),
    timeout: parseFloat(document.getElementById('as-timeout').value || '1200'),
    tier: ['tiny', 'small', 'large'].includes(tier) ? tier : 'small',
    priority: parseInt(document.getElementById('as-priority').value || '1'),
    context_window: parseInt(document.getElementById('as-context').value || '0'),
    params: {},
  };
  try { spec.params = JSON.parse(document.getElementById('as-params').value || '{}'); } catch (e) {}
  if (spec.type === 'openai') { spec.base_url = spec.url; spec.url = ''; }
  if (!spec.id) return systemAlert('ID required.');
  try {
    await api('/api/servers/add', { method: 'POST', body: JSON.stringify(spec) });
    closeModal('add-server-modal'); loadActive();
  } catch (e) { systemAlert('Add failed: ' + e.message); }
}
async function removeServer(id) {
  try { await api(`/api/servers/remove/${id}`, { method: 'POST' }); loadActive(); }
  catch (e) { systemAlert('Remove failed: ' + e.message); }
}
async function healthCheck(id) {
  try {
    const r = await api(`/api/servers/health/${id}`, { method: 'POST' });
    // The message is already classified per problem ("invalid API key",
    // "unreachable", ...); the kind tag tells the operator WHERE to fix.
    systemAlert(r.ok ? `health OK — ban lifted if there was one: ${r.reply}`
                     : `health FAIL [${r.kind || 'error'}]: ${r.error}`);
  } catch (e) { systemAlert('Health check failed: ' + e.message); }
}

// ---- per-server usage budget -------------------------------------------
function renderBudgetCell(s) {
  const b = s.budget || {};
  if (!b.configured) return '<span class="iter-prompt" style="color:var(--muted);">unlimited</span>';
  const mt = b.max_tokens == null ? '∞' : fmtBudgetNum(b.max_tokens);
  const mg = b.max_generations == null ? '∞' : b.max_generations;
  const cls = b.exhausted ? 'iter-err' : b.tokens_used >= (b.max_tokens || 0) ? 'iter-warn' : 'iter-ok';
  const reset = b.window_reset_in_s == null ? 'never' : humanReset(b.window_reset_in_s);
  return `<span class="${cls}" title="reset in ${reset}">${fmtBudgetNum(b.tokens_used || 0)}/${mt} tok · ${b.generations_used || 0}/${mg} gen${b.exhausted ? ' ⛔' : ''}</span>`;
}
function fmtBudgetNum(n) {
  n = Number(n) || 0;
  if (n >= 1e9) return (n / 1e9).toFixed(n % 1e9 ? 1 : 0) + 'B';
  if (n >= 1e6) return (n / 1e6).toFixed(n % 1e6 ? 1 : 0) + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(n % 1e3 ? 1 : 0) + 'K';
  return String(n);
}
function humanReset(secs) {
  secs = Number(secs) || 0;
  if (secs >= 86400) return (secs / 86400).toFixed(secs % 86400 ? 1 : 0) + 'd';
  if (secs >= 3600) return (secs / 3600).toFixed(secs % 3600 ? 1 : 0) + 'h';
  if (secs >= 60) return (secs / 60).toFixed(secs % 60 ? 1 : 0) + 'm';
  return Math.round(secs) + 's';
}
function openBudgetModal(id) {
  budgetSid = id;
  document.getElementById('budget-sid').textContent = id;
  // seed from live config so the user sees current limits
  api('/api/config').then(c => {
    const s = (c.llm && (c.llm.servers || []).find(x => x.id === id)) || {};
    const b = s.budget || {};
    document.getElementById('budget-max-tokens').value = b.max_tokens || '';
    document.getElementById('budget-max-gens').value = b.max_generations || '';
    // reset may be stored as seconds (from a previous save) — show it as a
    // human duration so the field stays editable ("3h" not "10800").
    document.getElementById('budget-reset').value =
      (b.reset && typeof b.reset === 'number') ? humanReset(b.reset) : (b.reset || '3h');
  }).catch(() => {});
  document.getElementById('budget-modal').style.display = 'flex';
}
function closeBudgetModal() { document.getElementById('budget-modal').style.display = 'none'; }
async function saveBudgetModal() {
  const body = {
    max_tokens: document.getElementById('budget-max-tokens').value.trim(),
    max_generations: document.getElementById('budget-max-gens').value.trim(),
    reset: document.getElementById('budget-reset').value.trim(),
  };
  // blank = clear that limit (server treats ''/0 as unset)
  try {
    await api(`/api/servers/budget/${budgetSid}`, { method: 'POST', body: JSON.stringify(body) });
    closeBudgetModal();
    toast('Budget updated.');
    loadActive();
  } catch (e) { systemAlert('Budget update failed: ' + e.message); }
}

// ------------------------------------------------------------------ //
// projects
// ------------------------------------------------------------------ //
// projects view — one informative row per project, search + language filter
// ------------------------------------------------------------------ //
let projectsData = [];
let projectsEngines = {};
let langFilterValue = null;
let langFilterVisible = false;
let goalFilterOnly = false;        // show only projects whose goal is met
let projectsSortKey = 'engine';    // engine | goal_desc | goal_asc | name
// SETS workspaces (docs/SETS.md): activeSetId null = the default workspace
// (untagged projects + temp).  Membership is by `tags` in each project row.
let setsData = [];
let activeSetId = null;
let workspaceLiveSyncInFlight = false;
let workspaceLiveProjectsSig = '';
let workspaceLiveSetsSig = '';

async function loadProjects() {
  try {
    const [r, active] = await Promise.all([
      api('/api/projects'),
      api('/api/active').catch(() => ({})),
    ]);
    activeProjectId = r.active_id;
    projectsData = r.projects || [];
    workspaceLiveProjectsSig = JSON.stringify(projectsData);
    projectsEngines = {};
    (active.engines || []).forEach(eng => {
      if (eng && eng.project_id != null) projectsEngines[eng.project_id] = eng;
    });
    if (langFilterValue && !projectsData.some(p => p.language === langFilterValue)) {
      langFilterValue = null;    // the filtered language no longer exists
    }
    renderProjects();
    if (activeSetId) renderSetCard();   // keep the set header counts fresh too
    renderSetsBar();   // keep the Default chip's orphan count fresh
  } catch (e) { console.error(e); }
}

// Live workspace membership sync: projects can be added to / removed from
// the active set by KAI, another tab, or the HTTP API while this page stays
// open.  Poll the small projects/sets payloads and re-render only when the
// actual project rows, tags, or set membership changed — never on every
// engine tick, and never while hidden.
async function syncActiveWorkspaceLive() {
  if (document.hidden || workspaceLiveSyncInFlight) return;
  workspaceLiveSyncInFlight = true;
  try {
    const [pr, sr, active] = await Promise.all([
      api('/api/projects'),
      api('/api/sets'),
      api('/api/active').catch(() => ({})),
    ]);
    const nextProjects = pr.projects || [];
    const nextSets = sr.sets || [];
    const nextActiveSet = (sr.active && nextSets.some(s => s.id === sr.active)) ? sr.active : null;
    const projectsSig = JSON.stringify(nextProjects);
    const setsSig = JSON.stringify(nextSets);
    const projectsChanged = projectsSig !== workspaceLiveProjectsSig;
    const setsChanged = setsSig !== workspaceLiveSetsSig || nextActiveSet !== activeSetId;
    if (projectsChanged) {
      projectsData = nextProjects;
      workspaceLiveProjectsSig = projectsSig;
      if (langFilterValue && !projectsData.some(p => p.language === langFilterValue)) {
        langFilterValue = null;
      }
    }
    if (setsChanged) {
      setsData = nextSets;
      workspaceLiveSetsSig = setsSig;
      activeSetId = nextActiveSet;
    }
    const nextEng = {};
    (active.engines || []).forEach(eng => {
      if (eng && eng.project_id != null) nextEng[eng.project_id] = eng;
    });
    const enginesChanged = JSON.stringify(nextEng) !== JSON.stringify(projectsEngines);
    if (enginesChanged) projectsEngines = nextEng;
    if (projectsChanged || setsChanged) {
      if (setsChanged) { renderSetsBar(); renderWorkspaceView(); }
      renderProjects();
      if (activeSetId) renderSetCard();
    } else if (enginesChanged && currentView === 'projects') {
      renderProjects();
      if (activeSetId) renderSetCard();
    }
  } catch (e) {
    console.warn('workspace live sync failed', e);
  } finally {
    workspaceLiveSyncInFlight = false;
  }
}

function inWorkspace(p) {
  const tags = (p && p.tags) || [];
  if (p.temp) return !activeSetId;      // temp projects live in default only
  return activeSetId === null ? tags.length === 0 : tags.includes(activeSetId);
}

function visibleProjects() {
  const q = (document.getElementById('projects-search')?.value || '').trim().toLowerCase();
  return projectsData.filter(p => {
    if (!inWorkspace(p)) return false;
    if (langFilterValue && (p.language || '') !== langFilterValue) return false;
    if (goalFilterOnly && !(p.goal && p.goal.met === true)) return false;
    if (q && !(p.name + ' ' + p.id).toLowerCase().includes(q)) return false;
    return true;
  });
}

const ENGINE_ORDER = { running: 0, paused: 1, stopping: 2, pausing: 2, stopped: 3 };

// When a project's goal was reached (epoch seconds), or null.  The date is
// the moment the generation that met the goal was evaluated — persisted in
// the project's state, so it survives restarts and re-arming the goal.
function goalTime(p) {
  const g = p && p.goal;
  if (!g || g.met !== true || g.met_at == null) return null;
  const t = Number(g.met_at);
  return Number.isFinite(t) && t > 0 ? t : null;
}

function sortProjects(list) {
  if (projectsSortKey === 'goal_desc' || projectsSortKey === 'goal_asc') {
    const dir = projectsSortKey === 'goal_desc' ? -1 : 1;
    return [...list].sort((a, b) => {
      const ta = goalTime(a);
      const tb = goalTime(b);
      if (ta === null && tb === null) return a.name.localeCompare(b.name);
      if (ta === null) return 1;        // never reached: always last
      if (tb === null) return -1;
      if (ta !== tb) return (ta - tb) * dir;
      return a.name.localeCompare(b.name);
    });
  }
  if (projectsSortKey === 'name') {
    return [...list].sort((a, b) => a.name.localeCompare(b.name));
  }
  return [...list].sort((a, b) => {
    const ea = projectsEngines[a.id];
    const eb = projectsEngines[b.id];
    const ra = ea ? (ENGINE_ORDER[ea.engine_state] ?? 4) : 4;
    const rb = eb ? (ENGINE_ORDER[eb.engine_state] ?? 4) : 4;
    if (ra !== rb) return ra - rb;
    if ((a.id === activeProjectId) !== (b.id === activeProjectId)) return a.id === activeProjectId ? -1 : 1;
    return a.name.localeCompare(b.name);
  });
}

// The date the goal was reached, in the projects list (sortable column).
function goalWhen(p) {
  const t = goalTime(p);
  if (t === null) return '<span class="muted">—</span>';
  const d = new Date(t * 1000);
  const g = p.goal;
  const day = d.toLocaleDateString(undefined, { day: '2-digit', month: 'short' });
  const time = d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
  const gen = g.met_generation != null ? `gen ${g.met_generation}` : '';
  const tip = `GOAL reached ${d.toLocaleString()}${gen ? ` — ${gen}` : ''}${g.detail ? ` — ${g.detail}` : ''}`;
  return `<span class="goal-when" title="${escapeHtml(tip)}">${escapeHtml(day)} <span class="goal-time">${escapeHtml(time)}</span>`
    + (gen ? ` <span class="goal-gen">${escapeHtml(gen)}</span>` : '') + '</span>';
}

function toggleGoalFilter() {
  goalFilterOnly = !goalFilterOnly;
  renderProjects();
}

function engineCell(eng, p) {
  if (!eng) return '<span class="eng-off">not started</span>';
  const gen = eng.generation != null ? eng.generation : '?';
  const sub = [];
  // parallel generations are POOL-WIDE at runtime (the dashboard chip); the
  // per-project value is its startup sizing —
  // redundant and would suggest a control that no longer exists here.
  if (eng.autofix && (eng.autofix.max_tries != null || eng.autofix.repair_max != null)) {
    sub.push(`fix ${eng.autofix.max_tries ?? 0}/${eng.autofix.repair_max ?? 0}`);
  }
  const subHtml = sub.length ? `<span class="eng-sub">${sub.join(' · ')}</span>` : '';
  const st = eng.engine_state;
  if (st === 'running') return `<span class="eng-run">● running gen ${escapeHtml(String(gen))}</span>${subHtml}`;
  if (st === 'paused' || st === 'pausing' || eng.paused === true) return `<span class="eng-paused">⏸ paused gen ${escapeHtml(String(gen))}</span>${subHtml}`;
  if (st === 'stopping') return `<span class="eng-stop">◼ stopping</span>${subHtml}`;
  if (eng.engine_error) return `<span class="eng-err" title="${escapeHtml(eng.engine_error)}">✖ error</span>`;
  return `<span class="eng-off">■ stopped</span>${subHtml}`;
}

function bestCell(p) {
  const eng = projectsEngines[p.id];
  const metrics = (eng && eng.best_metrics) || {};
  const entries = Object.entries(metrics);
  if (!entries.length) {
    const f = eng && eng.best_fitness;
    return f != null ? `<span class="best-val">${escapeHtml(fmtScore(f))}</span>` : '<span class="muted">—</span>';
  }
  const schema = p.metrics || {};
  return entries.map(([k, v]) => {
    const unit = (schema[k] && schema[k].unit) || '';
    const n = typeof v === 'number' ? fmtScore(v) : escapeHtml(String(v));
    return `<span class="best-val" title="${escapeHtml(k)}">${n}${unit ? ' ' + escapeHtml(unit) : ''}</span>`;
  }).join('<span class="best-sep"> · </span>');
}

// A project that reached its success goal is DONE — the engine stopped it and
// it is not resumed on the next start.  Yellow, not green: green marks the
// selected project, yellow marks a finished one.
function goalChip(p) {
  const g = p && p.goal;
  if (!g || g.met !== true) return '';
  const cond = g.when ? `${g.when.metric} ${g.when.op} ${g.when.value}` : 'goal';
  const tip = `GOAL reached${g.met_generation != null ? ` at gen ${g.met_generation}` : ''}: ${g.detail || cond}`;
  return ` <span class="chip chip-goal" title="${escapeHtml(tip)}">GOAL!</span>`;
}

// "Startup" fields in the project settings are the SPEC; this shows what is
// actually running when the two differ, so a KAI or GUI change can never
// make the panel look like it disagrees with the dashboard.
function showLiveSizing(elId, live, specVal, what) {
  const el = document.getElementById(elId);
  if (!el) return;
  const n = Number(live), s = Number(specVal);
  const differs = Number.isFinite(n) && n > 0 && (!Number.isFinite(s) || s !== n);
  el.textContent = differs ? `now: ${n}` : '';
  el.title = differs ? `${what}: ${n}` : '';
}

// The row's left cluster REPLACES the old state LED and is the status
// pill's LLM-control trio, scaled to the row: ▶ play, ⏸ pause, ⏹ stop —
// same icons, same lit-language (play glows while the engine runs, pause
// glows while it drains, stop glows when it is stopped).  ⏹ is
// IDEMPOTENT: pressing it when nothing runs is a harmless no-op.
const ROW_ICONS = {
  play:  '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true"><path d="M8 5v14l11-7z" fill="currentColor"/></svg>',
  pause: '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true"><path d="M6 19h4V5H6v14zm8-14v14h4V5h-4z" fill="currentColor"/></svg>',
  stop:  '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true"><path d="M6 6h12v12H6z" fill="currentColor"/></svg>',
};
function rowControls(p) {
  const eng = projectsEngines[p.id];
  const st = eng && eng.engine_state;
  const paused = st === 'paused' || (eng && eng.paused === true);
  // Lit-language copied from updateLlmButtons(): running -> play; paused /
  // pausing -> pause (play stays lit while a pause drains); stopped or no
  // engine at all -> stop.  So ⏹ glows on a CLOSED row and on an opened-
  // but-stopped one, exactly like the pill on SYSTEM READY.
  const playLit = st === 'running' || st === 'pausing';
  const pauseLit = paused || st === 'pausing';
  const stopLit = !eng || st === 'stopped' || st === 'stopping';
  const playTitle = paused ? 'Resume engine'
    : playLit ? 'Engine is running'
    : 'Start engine (adds it to the current runs)';
  const pauseTitle = st === 'pausing' ? 'Pausing — click to cancel'
    : paused ? 'Engine is paused'
    : 'Pause engine';
  const play = `<button class="row-ctl${playLit ? ' active-play' : ''}" title="${playTitle}" onclick="rowPlay('${p.id}')">${ROW_ICONS.play}</button>`;
  const pause = `<button class="row-ctl${pauseLit ? ' active-pause' : ''}" title="${pauseTitle}" onclick="rowPause('${p.id}')">${ROW_ICONS.pause}</button>`;
  const stop = `<button class="row-ctl${stopLit ? ' active-stop' : ''}" title="Stop engine" onclick="rowStop('${p.id}')">${ROW_ICONS.stop}</button>`;
  return play + pause + stop;
}

async function rowPlay(id) {
  const eng = projectsEngines[id];
  try {
    const st = eng && eng.engine_state;
    if (eng && (st === 'paused' || st === 'pausing' || eng.paused === true)) {
      await api('/api/engine/pause', { method: 'POST', body: JSON.stringify({ project_id: id, paused: false }) });
    } else {     // not in the pool (or dead with an error): boot/reboot it
                 // into the current runs, no open
      await api('/api/engine/start', { method: 'POST', body: JSON.stringify({ project_id: id }) });
    }
  } catch (e) { systemAlert('Start failed: ' + e.message); }
  loadProjects();
}
async function rowPause(id) {
  try { await api('/api/engine/pause', { method: 'POST', body: JSON.stringify({ project_id: id, paused: true }) }); }
  catch (e) { systemAlert('Pause failed: ' + e.message); }
  loadProjects();
}
function rowStop(id) {
  const eng = projectsEngines[id];
  const busy = eng && (eng.engine_state === 'running' || eng.engine_state === 'paused'
                       || eng.engine_state === 'pausing' || eng.paused === true);
  if (!busy) { idempotentStop(id); return; }   // nothing to kill — no confirm
  stopEngine(id);                              // existing confirm flow
}
async function idempotentStop(id) {
  try { await api('/api/engine/stop', { method: 'POST', body: JSON.stringify({ project_id: id }) }); } catch (e) {}
  loadProjects();
}

function renderProjects() {
  const tbody = document.getElementById('projects-tbody');
  if (!tbody) return;
  renderWorkspaceView();
  const sortSel = document.getElementById('projects-sort');
  if (sortSel && sortSel.value) projectsSortKey = sortSel.value;
  if (activeSetId) { renderSetMembers(); return; }   // set workspace renders its own table
  const empty = document.getElementById('projects-empty');
  const count = document.getElementById('projects-count');
  const list = sortProjects(visibleProjects());
  const langs = {};
  projectsData.forEach(p => { const l = p.language || '?'; langs[l] = (langs[l] || 0) + 1; });
  const langLabel = document.getElementById('lang-filter-label');
  if (langLabel) langLabel.textContent = langFilterValue ? langFilterValue : 'All languages';
  const langBtn = document.getElementById('lang-filter-btn');
  if (langBtn) langBtn.classList.toggle('active', !!langFilterValue);
  // GOAL filter: toggle to the completed projects, with the count on the chip.
  const goalBtn = document.getElementById('goal-filter-btn');
  const goalCnt = document.getElementById('goal-filter-count');
  if (goalCnt) goalCnt.textContent = projectsData.filter(p => p.goal && p.goal.met === true).length;
  if (goalBtn) goalBtn.classList.toggle('active', goalFilterOnly);
  if (count) count.textContent = `${list.length} of ${projectsData.length} projects`;
  tbody.innerHTML = '';
  empty.style.display = list.length ? 'none' : '';
  list.forEach(p => tbody.appendChild(projectRow(p, false)));
}

// One table row for a project.  inSet=true adds the Remove action used by the
// set member table.  Row click opens the project; the row actions stay quiet
// until hover (Edit + kebab) so each row reads as one line.
function projectRow(p, inSet) {
  const eng = projectsEngines[p.id];
  const tr = document.createElement('tr');
  tr.className = p.id === activeProjectId ? 'row-active' : '';
  tr.title = `Open ${p.name}`;
  tr.addEventListener('click', () => switchProject(p.id));
  const vr = eng && eng.valid_rate ? eng.valid_rate.valid_rate : null;
  const v = Number.isFinite(Number(vr)) ? Number(vr) : null;
  const validHtml = v == null
    ? '<span class="muted">—</span>'
    : `<div class="valid-bar"><div class="valid-fill ${v <= 0.33 ? 'low' : v <= 0.66 ? 'mid' : 'high'}" style="width:${Math.round(v * 100)}%"></div></div><div class="valid-pct">${Math.round(v * 100)}%</div>`;
  tr.innerHTML = `
    <td class="col-state" onclick="event.stopPropagation()">${rowControls(p)}</td>
    <td class="col-project">
      <div class="proj-name">${escapeHtml(p.name)}${goalChip(p)}</div>
      <div class="proj-sub"><span class="proj-id">${escapeHtml(p.id)}</span>${(p.hashtags || []).map(h => `<span class="chip tag-chip" title="Shares generations with same-code projects in #${escapeHtml(h)}">#${escapeHtml(h)}</span>`).join('')}</div>
      ${p.description ? `<div class="proj-desc">${escapeHtml(p.description)}</div>` : ''}
    </td>
    <td class="col-lang"><span class="lang-chip" title="${escapeHtml(p.language || '')}">${escapeHtml(p.language || '?')}</span></td>
    <td class="col-engine">${engineCell(eng, p)}</td>
    <td class="col-best">${bestCell(p)}</td>
    <td class="col-valid">${validHtml}</td>
    <td class="col-goal">${goalWhen(p)}</td>
    <td class="col-actions" onclick="event.stopPropagation()">
      <button class="btn-icon" title="Edit spec" aria-label="Edit spec" onclick="editProjectSpec('${p.id}')">✎</button>
      <button class="btn-icon row-kebab" title="More actions" aria-haspopup="menu" aria-expanded="false" data-id="${p.id}" data-name="${escapeHtml(p.name)}" data-in-set="${inSet ? 1 : ''}" onclick="toggleRowMenu(event, this)">⋮</button>
    </td>`;
  return tr;
}

// ---- row action menu (kebab overflow) --------------------------------------
// One floating menu at a time, anchored to the kebab that opened it. Destructive
// actions never sit on the row itself: Export / Remove / Delete live here,
// Delete last and red (destructive-action ladder).
let rowMenuEl = null;
let rowMenuBtn = null;

function closeRowMenu() {
  if (rowMenuEl) { rowMenuEl.remove(); rowMenuEl = null; }
  if (rowMenuBtn) { rowMenuBtn.setAttribute('aria-expanded', 'false'); rowMenuBtn = null; }
}

function toggleRowMenu(event, btn) {
  event.stopPropagation();
  const reopened = rowMenuEl && rowMenuEl.dataset.for === btn.dataset.id;
  closeRowMenu();
  if (reopened) return;
  const pid = btn.dataset.id;
  const name = btn.dataset.name;
  const menu = document.createElement('div');
  menu.className = 'row-menu';
  menu.dataset.for = pid;
  const item = (label, fn, danger) => {
    const b = document.createElement('button');
    b.textContent = label;
    if (danger) b.className = 'danger';
    b.addEventListener('click', () => { closeRowMenu(); fn(); });
    menu.appendChild(b);
  };
  item('Manage sets…', () => openProjectSetsModal(pid));
  item('Export (.kaisen.zip)', () => exportProject(pid));
  if (btn.dataset.inSet) item('Remove from this set', () => removeSetMember(pid));
  item('Delete project', () => openDeleteProjectModal(pid, name), true);
  document.body.appendChild(menu);
  const r = btn.getBoundingClientRect();
  menu.style.left = `${Math.max(8, Math.min(r.right - menu.offsetWidth, window.innerWidth - menu.offsetWidth - 8))}px`;
  menu.style.top = `${r.bottom + menu.offsetHeight + 8 > window.innerHeight ? r.top - menu.offsetHeight - 4 : r.bottom + 4}px`;
  rowMenuEl = menu;
  rowMenuBtn = btn;
  btn.setAttribute('aria-expanded', 'true');
}
// ------------------------------------------------------------------ //
// SETS — named project workspaces (docs/SETS.md §6)
// ------------------------------------------------------------------ //
function setMemberProjects() {
  if (!activeSetId) return [];
  return projectsData.filter(p => !p.temp && (p.tags || []).includes(activeSetId));
}

function activeSetRow() {
  return setsData.find(s => s.id === activeSetId) || null;
}

// The server-side workspace rule: target null ⇒ only untagged (orphan)
// projects may run; otherwise only the set's tagged members.
function projectInTarget(pid, targetId) {
  const p = projectsData.find(x => x.id === pid);
  if (!p) return false;               // unknown engine → treat as outside
  const tags = p.tags || [];
  return targetId === null ? (!p.temp && tags.length === 0) : tags.includes(targetId);
}

function engineBusy(p) {
  const e = projectsEngines[p.id];
  return !!(e && (e.engine_state === 'running' || e.engine_state === 'paused' || e.paused === true));
}

// Engines that would be stopped if the workspace moved to targetId.
function enginesOutsideWorkspace(targetId) {
  const out = [];
  for (const [pid, eng] of Object.entries(projectsEngines)) {
    if (!eng || projectInTarget(pid, targetId)) continue;
    if (eng.engine_state === 'running' || eng.engine_state === 'paused' || eng.paused === true) out.push({ pid, eng });
  }
  return out;
}

function renderWorkspaceView() {
  const def = document.getElementById('default-workspace');
  const sw = document.getElementById('set-workspace');
  if (def) def.style.display = activeSetId ? 'none' : '';
  if (sw) sw.style.display = activeSetId ? '' : 'none';
}

function renderSetsBar() {
  const host = document.getElementById('sets-chips');
  if (!host) return;
  host.innerHTML = '';
  host.appendChild(setChipEl(null, 'Default'));
  setsData.forEach(s => host.appendChild(setChipEl(s.id, s.name)));
}

function setChipEl(id, name) {
  const el = document.createElement('button');
  el.className = 'set-chip' + (activeSetId === id ? ' active' : '');
  const members = id === null
    ? projectsData.filter(p => !p.temp && !(p.tags || []).length).length
    : Number((setsData.find(s => s.id === id) || {}).members || 0);
  el.textContent = name;
  el.title = `${name} — ${members} project${members === 1 ? '' : 's'}`;
  el.onclick = () => enterWorkspace(id);
  return el;
}

// Enter a workspace (null = default).  First confirm any running engines the
// switch would stop — only then call the API.
function enterWorkspace(targetId) {
  if (targetId === activeSetId) return;
  const outside = enginesOutsideWorkspace(targetId);
  const go = () => doEnterWorkspace(targetId);
  if (!outside.length) { go(); return; }
  const lines = outside.map(({ pid, eng }) => {
    const p = projectsData.find(x => x.id === pid);
    const st = (eng.engine_state === 'paused' || eng.paused === true) ? 'paused' : 'running';
    const gen = eng.generation != null ? ` gen ${eng.generation}` : '';
    return `• ${p ? p.name : pid} — ${st}${gen}`;
  }).join('\n');
  const cur = activeSetRow();
  const targetName = setsData.find(s => s.id === targetId)?.name || targetId;
  const head = targetId === null
    ? `Exiting "${cur ? cur.name : 'set'}"? The set will stop.`
    : (cur
        ? `Switching from "${cur.name}" to "${targetName}"?`
        : `Entering "${targetName}"?`);
  systemConfirm(`${head}\nThese engines will be stopped (in-flight generations lost):\n${lines}`, go);
}

async function doEnterWorkspace(targetId) {
  try {
    const r = await api('/api/sets/active', { method: 'POST', body: JSON.stringify({ id: targetId }) });
    activeSetId = (r.active === undefined) ? targetId : r.active;
    if (r.stopped && r.stopped.length) toast(`Stopped ${r.stopped.length} engine${r.stopped.length === 1 ? '' : 's'}.`);
    await Promise.all([loadSets(), loadProjects()]);
  } catch (e) {
    systemAlert('Workspace switch failed: ' + e.message);
    loadSets();   // resync chips/state (e.g. the set was deleted out-of-band)
  }
}

async function loadSets() {
  try {
    const r = await api('/api/sets');
    setsData = r.sets || [];
    workspaceLiveSetsSig = JSON.stringify(setsData);
    // The server persists the active workspace — adopt it (restore after a
    // reload, and return to default when the active set was deleted).
    activeSetId = (r.active && setsData.some(s => s.id === r.active)) ? r.active : null;
    renderSetsBar();
    renderWorkspaceView();
    if (activeSetId) { renderProjects(); renderSetCard(); }
  } catch (e) { console.error('loadSets', e); }
}

function renderSetMembers() {
  const tbody = document.getElementById('set-members-tbody');
  const empty = document.getElementById('set-members-empty');
  const count = document.getElementById('set-members-count');
  if (!tbody) return;
  const list = sortProjects(setMemberProjects());
  if (count) count.textContent = `${list.length} project${list.length === 1 ? '' : 's'}`;
  tbody.innerHTML = '';
  empty.style.display = list.length ? 'none' : '';
  list.forEach(p => tbody.appendChild(projectRow(p, true)));
}

function renderSetCard() {
  const s = activeSetRow();
  const disp = document.getElementById('set-name-display');
  const btn = document.getElementById('set-rename-btn');
  const input = document.getElementById('set-name-input');
  const desc = document.getElementById('set-description');
  const counts = document.getElementById('set-counts');
  if (!s || !activeSetId) return;
  if (disp && input.style.display === 'none') disp.textContent = s.name;
  if (btn) btn.style.display = input.style.display === 'none' ? '' : 'none';
  if (desc && document.activeElement !== desc) desc.value = s.description || '';
  const members = setMemberProjects();
  const running = members.filter(engineBusy).length;
  if (counts) counts.textContent = `${members.length} project${members.length === 1 ? '' : 's'} · ${running} running`;
}

// ---- inline rename (save on Enter/blur, cancel on Escape) ---------------
let setRenameCancelled = false;
function toggleSetRename() {
  const s = activeSetRow();
  const input = document.getElementById('set-name-input');
  const btn = document.getElementById('set-rename-btn');
  const disp = document.getElementById('set-name-display');
  if (!s || !input || !btn || !disp) return;
  if (input.style.display === 'none') {
    setRenameCancelled = false;
    input.value = s.name;
    input.style.display = '';
    btn.style.display = 'none';
    disp.style.display = 'none';
    input.focus();
    input.select();
  } else {
    commitSetRename();
  }
}
function setRenameKeydown(e) {
  const input = document.getElementById('set-name-input');
  if (e.key === 'Enter') { e.preventDefault(); input.blur(); }        // blur commits
  else if (e.key === 'Escape') { setRenameCancelled = true; input.blur(); }
}
function commitSetRename() {
  const input = document.getElementById('set-name-input');
  if (!input || input.style.display === 'none' || !activeSetId) return;
  const sid = activeSetId;
  const s = setsData.find(x => x.id === sid);
  const name = input.value.trim();
  input.style.display = 'none';
  renderSetCard();                     // restore display state from saved data
  if (setRenameCancelled || !s) return;
  if (!name || name === s.name) return;
  api(`/api/sets/${sid}`, { method: 'PATCH', body: JSON.stringify({ name }) })
    .then(() => loadSets())
    .catch(e => systemAlert('Rename failed: ' + e.message));
}

// ---- description (save on blur) ------------------------------------------
function saveSetDescription() {
  const s = activeSetRow();
  const desc = document.getElementById('set-description');
  if (!s || !desc || !activeSetId) return;
  const sid = activeSetId;
  const val = desc.value.trim();
  if (val === (s.description || '').trim()) return;
  api(`/api/sets/${sid}`, { method: 'PATCH', body: JSON.stringify({ description: val }) })
    .then(() => loadSets())
    .catch(e => systemAlert('Save failed: ' + e.message));
}

// ---- set start / stop / exit / delete -------------------------------------
async function startSet() {
  if (!activeSetId) return;
  const sid = activeSetId;
  try {
    const r = await api(`/api/sets/${sid}/start`, { method: 'POST' });
    const n = (r.started || []).length, k = (r.skipped_goal_met || []).length;
    toast(n ? `Started ${n} engine${n === 1 ? '' : 's'}${k ? `, skipped ${k} goal-met` : ''}.`
            : k ? `Nothing to start — all ${k} member${k === 1 ? '' : 's'} already met their goal.`
               : 'No projects in this set to start.');
  } catch (e) { systemAlert('Start set failed: ' + e.message); }
  loadProjects(); loadSets();
}

function stopSet() {
  if (!activeSetId) return;
  const s = activeSetRow();
  const running = setMemberProjects().filter(engineBusy);
  if (!running.length) { toast('No running engines in this set.'); return; }
  systemConfirm(`Stop "${s.name}"? Its ${running.length} running engine${running.length === 1 ? '' : 's'} will be killed (in-flight generations lost).`, () => doStopSet(s.id));
}

async function doStopSet(sid) {
  try {
    const r = await api(`/api/sets/${sid}/stop`, { method: 'POST' });
    toast(r.stopped && r.stopped.length ? `Stopped ${r.stopped.length} engine${r.stopped.length === 1 ? '' : 's'}.` : 'No engines to stop.');
  } catch (e) { systemAlert('Stop set failed: ' + e.message); }
  loadProjects(); loadSets();
}

function exitSet() { enterWorkspace(null); }

function deleteSet() {
  const s = activeSetRow();
  if (!s) return;
  const sid = s.id;
  const n = setMemberProjects().length;
  systemConfirm(`Delete set "${s.name}"? Projects are NOT deleted — the tag is stripped from its ${n} member${n === 1 ? '' : 's'}.`, async () => {
    try {
      await api(`/api/sets/${sid}`, { method: 'DELETE' });
      toast('Set deleted.');
    } catch (e) {
      toast('Delete set failed: ' + e.message);   // 409 "set is running — stop it first"
    }
    loadSets(); loadProjects();
  });
}

// ---- members ---------------------------------------------------------------
function removeSetMember(pid) {
  const s = activeSetRow();
  if (!s || !activeSetId) return;
  const sid = activeSetId;
  const p = projectsData.find(x => x.id === pid);
  const busy = engineBusy(p);
  const msg = `Remove "${p ? p.name : pid}" from "${s.name}"?` + (busy ? ' Its engine is running and will be stopped.' : '');
  if (!busy) { doRemoveMember(sid, pid); return; }
  systemConfirm(msg, () => doRemoveMember(sid, pid));
}

async function doRemoveMember(sid, pid) {
  try {
    await api(`/api/sets/${sid}/members/${pid}`, { method: 'DELETE' });
  } catch (e) { systemAlert('Remove failed: ' + e.message); return; }
  loadProjects(); loadSets();
}

// ---- export / import (.kaisen.zip bundles) ---------------------------------
// One portable file for a project OR a set; the server detects the kind on
// import and NEVER overwrites (colliding ids are renamed -2, -3, …).
function downloadBundle(url) {
  const a = document.createElement('a');
  a.href = url; a.download = '';
  document.body.appendChild(a); a.click(); a.remove();
}

// The row / set-page Export buttons open the options modal (default = full
// export: best data + baseline incl. its measured score when it exists).
// Server options: include_best=1|0, include_baseline=1|0,
// baseline_measured=auto|yes|no (see DashboardServer._parse_export_options).
let exportTarget = null;

function openExportModal(kind, id) {
  const list = kind === 'set' ? setsData : projectsData;
  const t = list.find(x => x.id === id);
  if (!t && kind !== 'set') return;
  exportTarget = { kind: kind, id: id };
  document.getElementById('ex-target-name').textContent = (t ? t.name : id);
  document.getElementById('ex-target-desc').textContent = kind === 'set'
    ? 'Pack this set with ALL of its projects into one portable .kaisen.zip. Runtime runs/ never travels; choose what else is included — the same options apply to every member.'
    : 'Pack the pipeline definition, harness and prompts into a portable .kaisen.zip. Runtime runs/ never travels; choose what else is included.';
  document.getElementById('ex-best').checked = true;                 // defaults: full export
  document.getElementById('ex-baseline').checked = true;
  document.getElementById('ex-baseline-measured').checked = true;
  exBaselineToggled(document.getElementById('ex-baseline'));
  document.getElementById('export-modal').style.display = 'flex';
}

function exportProject(pid) { openExportModal('project', pid); }

function exportSet() { if (activeSetId) openExportModal('set', activeSetId); }

function exBaselineToggled(inc) {
  document.getElementById('ex-baseline-measured').disabled = !inc.checked;
}

function confirmExport() {
  const t = exportTarget;
  if (!t) return;
  const best = document.getElementById('ex-best').checked ? '1' : '0';
  const inc = document.getElementById('ex-baseline').checked ? '1' : '0';
  // UI maps "measured score" to auto (travel when it exists); 'yes' is a
  // strict API-only mode — the modal never promises a measurement that may be absent.
  const meas = (inc === '1' && document.getElementById('ex-baseline-measured').checked) ? 'auto' : 'no';
  const base = t.kind === 'set'
    ? '/api/sets/' + encodeURIComponent(t.id) + '/export'
    : '/api/projects/' + encodeURIComponent(t.id) + '/export';
  closeModal('export-modal');
  downloadBundle(base + '?include_best=' + best + '&include_baseline=' + inc + '&baseline_measured=' + meas);
}

function pickImportFile() {
  document.getElementById('import-file').click();
}

async function importBundleFile(input) {
  const f = input.files && input.files[0];
  input.value = '';                       // re-picking the same file must fire again
  if (!f) return;
  try {
    const res = await fetch('/api/import', {
      method: 'POST', headers: { 'Content-Type': 'application/zip' }, body: f });
    const data = await res.json().catch(() => null);
    if (!res.ok || !data || !data.ok) throw new Error((data && data.error) || ('HTTP ' + res.status));
    const mapping = data.projects || {};
    const n = Object.keys(mapping).length;
    let msg = data.set
      ? `Imported set "${data.name}" — ${n} project${n === 1 ? '' : 's'}`
      : `Imported project ${Object.values(mapping)[0]}`;
    const renamed = Object.entries(mapping).filter(([o, nw]) => o !== nw).map(([o, nw]) => `${o} → ${nw}`);
    if (renamed.length) msg += ` (renamed: ${renamed.join(', ')})`;
    toast(msg);
    await Promise.all([loadSets(), loadProjects()]);
  } catch (e) { systemAlert('Import failed: ' + e.message); }
}

// ---- per-project set membership (works from any workspace) -----------------
let projectSetsPid = null;
function openProjectSetsModal(pid) {
  const p = projectsData.find(x => x.id === pid);
  if (!p) return;
  projectSetsPid = pid;
  document.getElementById('ps-name').textContent = p.name || pid;
  const host = document.getElementById('ps-list');
  host.innerHTML = '';
  if (!setsData.length) {
    host.innerHTML = '<div class="muted">No sets exist yet — create one with “+ New set” first.</div>';
  } else {
    setsData.forEach(s => {
      const label = document.createElement('label');
      label.className = 'member-pick';
      const checked = (p.tags || []).includes(s.id);
      label.innerHTML = `<input type="checkbox" value="${escapeHtml(s.id)}" ${checked ? 'checked' : ''}>
        <span class="mp-name">${escapeHtml(s.name)}</span>
        <span class="mp-id">${escapeHtml(s.id)}</span>`;
      host.appendChild(label);
    });
  }
  document.getElementById('project-sets-modal').style.display = 'flex';
}
async function saveProjectSets() {
  if (!projectSetsPid) return;
  const ids = [...document.querySelectorAll('#ps-list input[type=checkbox]:checked')].map(x => x.value);
  try {
    const r = await api(`/api/projects/${encodeURIComponent(projectSetsPid)}/sets`, {
      method: 'PUT', body: JSON.stringify({ set_ids: ids }),
    });
    closeModal('project-sets-modal');
    const bits = [];
    if (r.added && r.added.length) bits.push(`added to ${r.added.length} set(s)`);
    if (r.removed && r.removed.length) bits.push(`removed from ${r.removed.length}`);
    if (r.started && r.started.length) bits.push(`started ${r.started.length}`);
    if (r.stopped && r.stopped.length) bits.push(`stopped ${r.stopped.length}`);
    toast('Set membership updated' + (bits.length ? ` — ${bits.join(', ')}` : '') + '.');
    await Promise.all([loadSets(), loadProjects()]);
  } catch (e) { systemAlert('Set update failed: ' + e.message); }
}

// ---- add-existing-project modal --------------------------------------------
function openAddMembersModal() {
  if (!activeSetId) return;
  document.getElementById('add-members-modal').style.display = 'flex';
  document.getElementById('am-search').value = '';
  renderAddMembersList();
}

function setNameOf(tag) {
  const s = setsData.find(x => x.id === tag);
  return s ? s.name : tag;
}

function renderAddMembersList() {
  const host = document.getElementById('am-list');
  if (!host) return;
  const q = (document.getElementById('am-search').value || '').trim().toLowerCase();
  const sid = activeSetId;
  const list = projectsData
    .filter(p => !p.temp)      // temp projects are never taggable
    .filter(p => !q || (p.name + ' ' + p.id).toLowerCase().includes(q));
  host.innerHTML = '';
  if (!list.length) { host.innerHTML = '<div class="lang-item muted">No projects match.</div>'; return; }
  list.forEach(p => {
    const inSet = (p.tags || []).includes(sid);
    const row = document.createElement('label');
    row.className = 'member-pick' + (inSet ? ' disabled' : '');
    const tags = (p.tags || []).map(t => `<span class="chip tag-chip" title="${escapeHtml(setNameOf(t))}">${escapeHtml(t)}</span>`).join('');
    row.innerHTML = `
      <input type="checkbox" value="${p.id}" ${inSet ? 'checked disabled' : ''}>
      <span class="mp-name" title="${escapeHtml(p.name)}">${escapeHtml(p.name)}</span>
      <span class="mp-id">${escapeHtml(p.id)}</span>
      <span class="mp-tags">${tags}</span>`;
    host.appendChild(row);
  });
}

async function addSetMembers() {
  if (!activeSetId) return;
  const sid = activeSetId;
  const boxes = [...document.querySelectorAll('#am-list input[type=checkbox]:checked:not(:disabled)')];
  if (!boxes.length) { toast('Select at least one project.'); return; }
  try {
    const r = await api(`/api/sets/${sid}/members`, { method: 'POST', body: JSON.stringify({ project_ids: boxes.map(b => b.value) }) });
    closeModal('add-members-modal');
    toast(`Added ${r.added.length} project${r.added.length === 1 ? '' : 's'}.`);
  } catch (e) {
    // 400 when some ids are unknown — the server still tagged the known ones.
    closeModal('add-members-modal');
    toast('Add failed: ' + e.message);
  }
  loadProjects(); loadSets();
}

// ---- new-set modal ------------------------------------------------------------
function openNewSetModal() {
  document.getElementById('new-set-modal').style.display = 'flex';
  const name = document.getElementById('ns-name');
  name.value = '';
  document.getElementById('ns-description').value = '';
  name.focus();
}

async function createSet() {
  const name = document.getElementById('ns-name').value.trim();
  const description = document.getElementById('ns-description').value.trim();
  if (!name) { toast('Set name is required.'); return; }
  let sid;
  try {
    const r = await api('/api/sets', { method: 'POST', body: JSON.stringify({ name, description }) });
    sid = r.set.id;
    closeModal('new-set-modal');
    toast(`Set "${name}" created.`);
  } catch (e) { systemAlert('Create set failed: ' + e.message); return; }
  doEnterWorkspace(sid);      // normal enter flow — confirms if engines would stop
}

// ---- language filter (combobox with its own search) --------------------
function toggleLangFilter(event) {
  if (event) event.stopPropagation();
  const pop = document.getElementById('lang-filter-pop');
  langFilterVisible = !langFilterVisible;
  pop.style.display = langFilterVisible ? '' : 'none';
  const btn = document.getElementById('lang-filter-btn');
  btn.setAttribute('aria-expanded', String(langFilterVisible));
  if (langFilterVisible) {
    const search = document.getElementById('lang-filter-search');
    search.value = '';
    filterLangList('');
    search.focus();
  }
}
function filterLangList(q) {
  q = (q || '').trim().toLowerCase();
  const langs = {};
  projectsData.forEach(p => { const l = p.language || '?'; langs[l] = (langs[l] || 0) + 1; });
  const list = document.getElementById('lang-filter-list');
  const items = Object.entries(langs)
    .filter(([l]) => !q || l.toLowerCase().includes(q))
    .sort((a, b) => a[0].localeCompare(b[0]));
  list.innerHTML = '';
  const all = document.createElement('div');
  all.className = 'lang-item' + (langFilterValue === null ? ' selected' : '');
  all.textContent = `All languages (${projectsData.length})`;
  all.onclick = () => setLangFilter(null);
  list.appendChild(all);
  items.forEach(([l, n]) => {
    const el = document.createElement('div');
    el.className = 'lang-item' + (langFilterValue === l ? ' selected' : '');
    el.textContent = `${l} (${n})`;
    el.onclick = () => setLangFilter(l);
    list.appendChild(el);
  });
  if (!items.length && q) list.innerHTML = '<div class="lang-item muted">No language matches</div>';
}
function setLangFilter(l) {
  langFilterValue = l;
  langFilterVisible = false;
  document.getElementById('lang-filter-pop').style.display = 'none';
  document.getElementById('lang-filter-btn').setAttribute('aria-expanded', 'false');
  renderProjects();
}
document.addEventListener('click', (e) => {
  if (langFilterVisible && !document.getElementById('lang-filter').contains(e.target)) {
    langFilterVisible = false;
    document.getElementById('lang-filter-pop').style.display = 'none';
    document.getElementById('lang-filter-btn').setAttribute('aria-expanded', 'false');
  }
});

async function switchProject(id) {
  try {
    const r = await api('/api/engine/switch', { method: 'POST', body: JSON.stringify({ project_id: id }) });
    if (r.ok) {
      activeProjectId = id;
      activeSpec = null;
      settingsProjectId = null;
      setProjectTabLabel();
      knownIterationIds.clear();
      iterationsData = [];
      const om = document.getElementById('iter-outcome-menu');
      if (om) om.innerHTML = '';
      switchView('dashboard');
    } else systemAlert('Switch failed: ' + r.error);
  } catch (e) { systemAlert('Switch failed: ' + e.message); }
}
// Every stop confirms — generations can be slow and costly (docs/SETS.md §6).
function stopEngine(id) {
  const p = projectsData.find(x => x.id === id);
  systemConfirm(`Stop the engine of "${p ? p.name : id}"? This kills in-flight generations.`, () => doStopEngine(id));
}
async function doStopEngine(id) {
  try {
    await api('/api/engine/stop', { method: 'POST', body: JSON.stringify({ project_id: id }) });
    toast('Engine stopped');
    loadProjects();
  } catch (e) {
    console.error('Stop engine failed', e);
    systemAlert('Stop engine failed: ' + e.message);
  }
}

// ---- project deletion (type-the-name confirmation) ----
let deleteProjectId = null;
function openDeleteProjectModal(id, name) {
  deleteProjectId = id;
  document.getElementById('dp-target-name').textContent = `Delete "${name}"?`;
  const input = document.getElementById('dp-confirm-input');
  input.value = '';
  input.dataset.expected = name;
  document.getElementById('dp-confirm-btn').disabled = true;
  document.getElementById('delete-project-modal').style.display = 'flex';
  input.focus();
}
function dpInputChanged(el) {
  document.getElementById('dp-confirm-btn').disabled = el.value.trim() !== el.dataset.expected;
}
async function confirmDeleteProject() {
  if (!deleteProjectId) return;
  try {
    await api(`/api/projects/${deleteProjectId}`, { method: 'DELETE' });
    closeModal('delete-project-modal');
    toast('Project deleted.');
    loadProjects();
  } catch (e) {
    closeModal('delete-project-modal');
    systemAlert('Delete failed: ' + e.message);
  }
}
function openNewProjectModal() {
  document.getElementById('new-project-modal').style.display = 'flex';
}

function openCreateProjectModal() {
  document.getElementById('create-project-modal').style.display = 'flex';
  if (!npCards.length) {
    npCards = [{ key: '', label: '', unit: 'ms', direction: 'lower', weight: 1, live: true }];
  }
  renderCardDesigner('np');
}
function openSuggestProjectModal() {
  document.getElementById('suggest-project-modal').style.display = 'flex';
  document.getElementById('sp-goal').value = '';
  document.getElementById('sp-code').value = '';
  document.getElementById('sp-status').style.display = 'none';
  document.getElementById('sp-view-live').style.display = 'none';
  spProgramFile = null;
  spDataFile = null;
  ['sp-program-chip', 'sp-data-chip'].forEach(id => {
    const el = document.getElementById(id);
    el.style.display = 'none';
  });
  ['sp-file-program', 'sp-file-data'].forEach(id => { document.getElementById(id).value = ''; });
  loadSuggestServers();
}
async function loadSuggestServers() {
  const sel = document.getElementById('sp-server');
  sel.innerHTML = '';
  try {
    const c = await api('/api/config');
    const servers = (c.llm && c.llm.servers) || [];
    const activeIds = new Set(c.llm && c.llm.active_ids || []);
    const enabled = servers.filter(s => s.enabled);
    if (!enabled.length) {
      const opt = document.createElement('option');
      opt.textContent = 'No enabled AI servers — add one in Settings';
      opt.value = '';
      sel.appendChild(opt);
      return;
    }
    enabled.forEach(s => {
      const opt = document.createElement('option');
      opt.value = s.id;
      opt.textContent = `${s.label || s.id}${s.model ? ` — ${s.model}` : ''}`;
      if (activeIds.has(s.id)) opt.selected = true;
      sel.appendChild(opt);
    });
    if (!sel.selectedIndex && sel.options.length) sel.options[0].selected = true;
  } catch (e) { console.error('loadSuggestServers', e); }
}
function attachFile(inputId, storeVar, chipId) {
  const input = document.getElementById(inputId);
  const file = input.files && input.files[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    if (storeVar === 'spProgramFile') {
      const content = String(reader.result || '');
      spProgramFile = { name: file.name, content };
      document.getElementById('sp-code').value = content;
      const chip = document.getElementById(chipId);
      chip.textContent = `✓ ${file.name} (${content.split('\n').length} lines, ${content.length} chars)`;
      chip.style.display = 'inline-flex';
    } else {
      // Data files may be ANY format — carry them as base64, never as text.
      const b64 = String(reader.result || '').split(',')[1] || '';
      spDataFile = { name: file.name, content_b64: b64, size: file.size };
      const chip = document.getElementById(chipId);
      chip.textContent = `✓ ${file.name} (${formatBytes(file.size)})`;
      chip.style.display = 'inline-flex';
    }
  };
  if (storeVar === 'spProgramFile') reader.readAsText(file);
  else reader.readAsDataURL(file);
}
async function createProject() {
  const cardSpec = cardsToSpec(collectDesignerCards('np'));
  const spec = {
    name: document.getElementById('np-name').value.trim(),
    description: document.getElementById('np-desc').value.trim(),
    language: document.getElementById('np-lang').value.trim() || 'c',
    artifact_name: document.getElementById('np-artifact').value.trim() || 'program',
    data: { baseline_source: document.getElementById('np-baseline').value.trim() || null },
    prompts: { goal: document.getElementById('np-goal').value.trim() },
    metrics: cardSpec.metrics,
    telemetry: cardSpec.telemetry,
  };
  const id = document.getElementById('np-id').value.trim().toLowerCase();
  if (!id) return systemAlert('ID required.');
  if (!Object.keys(cardSpec.metrics).length) return systemAlert('Add at least one metric card.');
  try {
    const r = await api('/api/projects', { method: 'POST', body: JSON.stringify({ id, spec }) });
    if (r.ok) {
      closeModal('create-project-modal');
      loadProjects();
      obAfterProjectCreated(id, spec.name || id);
      // Manual setup promises pipeline steps + metric cards "field by
      // field" — continue straight into the spec editor (outside the
      // onboarding wizard, which drives its own next step).
      if (!obOpen) editProjectSpec(id);
    }
    else systemAlert('Create failed: ' + r.error);
  } catch (e) { systemAlert('Create failed: ' + e.message); }
}

// ------------------------------------------------------------------ //
// metric cards designer — the creation step that makes each project's
// dashboard cards custom. One card per metric: key, label, unit,
// direction, weight + "live" (shown live in the worker telemetry cards).
// ------------------------------------------------------------------ //
let npCards = [];
let srCards = [];

function designerState(prefix) { return prefix === 'np' ? npCards : srCards; }

function designerCardHtml(prefix, i, c) {
  return `
  <div class="metric-editor" data-i="${i}">
    <div class="step-title">Card ${i + 1} <button class="btn btn-sm" style="border-color:var(--danger);color:var(--danger);" onclick="removeDesignerCard('${prefix}', ${i})">✕</button></div>
    <div class="form-row"><label>metric key (printed by score harness)</label><input data-c="key" value="${escapeHtml(c.key || '')}" placeholder="time_ms"></div>
    <div class="form-row"><label>card label</label><input data-c="label" value="${escapeHtml(c.label || '')}" placeholder="Time per round"></div>
    <div class="form-row"><label>unit</label><input data-c="unit" value="${escapeHtml(c.unit || '')}" placeholder="ms / bytes / %"></div>
    <div class="form-row"><label>direction</label><select data-c="direction">
      <option value="lower" ${c.direction === 'lower' ? 'selected' : ''}>lower-better ▼</option>
      <option value="higher" ${c.direction === 'higher' ? 'selected' : ''}>higher-better ▲</option></select></div>
    <div class="form-row"><label>weight</label><input data-c="weight" type="number" step="0.1" value="${c.weight ?? 1}"></div>
    <div class="form-row"><label>live card in worker telemetry</label><input data-c="live" type="checkbox" ${c.live !== false ? 'checked' : ''}></div>
  </div>`;
}

function renderCardDesigner(prefix) {
  const cards = designerState(prefix);
  const c = document.getElementById(prefix + '-cards');
  if (!c) return;
  c.innerHTML = cards.length
    ? cards.map((card, i) => designerCardHtml(prefix, i, card)).join('')
    : '<div class="empty-state"><span>No metric cards yet — add one (each card = one scored number of the project).</span></div>';
}

function addDesignerCard(prefix) {
  const state = designerState(prefix);
  // Persist in-progress DOM edits before re-rendering.
  const collected = collectDesignerCards(prefix);
  if (collected.length) state.splice(0, state.length, ...collected);
  state.push({ key: '', label: '', unit: '', direction: 'lower', weight: 1, live: true });
  renderCardDesigner(prefix);
}

function removeDesignerCard(prefix, i) {
  const state = designerState(prefix);
  const collected = collectDesignerCards(prefix);
  if (collected.length) state.splice(0, state.length, ...collected);
  state.splice(i, 1);
  renderCardDesigner(prefix);
}

function collectDesignerCards(prefix) {
  const c = document.getElementById(prefix + '-cards');
  const cards = [];
  c.querySelectorAll('.metric-editor').forEach(el => {
    const card = {};
    el.querySelectorAll('[data-c]').forEach(inp => {
      const k = inp.dataset.c;
      if (k === 'weight') card.weight = parseFloat(inp.value || '1');
      else if (k === 'live') card.live = inp.checked;
      else card[k] = inp.value.trim();
    });
    cards.push(card);
  });
  return cards;
}

function cardsToSpec(cards) {
  const metrics = {};
  const live = [];
  for (const c of cards) {
    if (!c.key) continue;
    metrics[c.key] = { label: c.label || c.key, unit: c.unit || '', direction: c.direction || 'lower', weight: c.weight != null ? c.weight : 1 };
    if (c.live !== false) live.push(c.key);
  }
  return {
    metrics,
    telemetry: { enabled: true, progress_token: 'KAISEN_PROGRESS', live_fields: live },
  };
}
let suggestPollTimer = null;
let suggestStartTime = 0;
function showSuggestProgress() {
  document.getElementById('suggest-progress-modal').style.display = 'flex';
}
function closeSuggestProgress() {
  document.getElementById('suggest-progress-modal').style.display = 'none';
}
let suggestStepsCache = [];
async function pollSuggestStatus() {
  let st = null;
  try { st = await api('/api/suggest/status'); } catch (e) { return; }
  const stage = document.getElementById('sgp-stage');
  const meta = document.getElementById('sgp-meta');
  const body = document.getElementById('suggest-progress-body');
  const elapsed = st.elapsed != null ? `${st.elapsed}s` : '';
  const liveTokens = st.tokens ? ` · ${st.tokens.length} tok streaming` : '';
  stage.textContent = (st.raw_label || (st.stage || 'working')) + ' · ' + elapsed + liveTokens;
  suggestStepsCache = st.steps || [];
  const stepsEl = document.getElementById('suggest-steps');
  if (stepsEl) {
    stepsEl.innerHTML = suggestStepsCache.map((s, i) => {
      const ss = s.state || 'pending';
      const cls = ss === 'running' ? 'sstep running' : ss === 'done' ? 'sstep done' : ss === 'failed' ? 'sstep failed' : 'sstep';
      return `<div class="${cls}" data-i="${i}" role="button" tabindex="0" onclick="showSuggestStep(${i})">
        <span class="sstep-dot"></span>
        <span class="sstep-label">${escapeHtml(s.label || s.id)}</span>
        ${s.attempt ? `<span class="sstep-attempt">try ${s.attempt}</span>` : ''}
      </div>`;
    }).join('') || '<div class="sstep"><span class="sstep-dot"></span><span class="sstep-label muted">preparing…</span></div>';
  }
  body.scrollTop = body.scrollHeight;
  const servers = (st.server_ids || []).join(', ') || 'auto';
  meta.textContent = st.running ? `round ${st.round || 1}/${st.max_rounds || 8} · ${servers} · ${elapsed}` : `${st.stage} · ${elapsed}`;
  const statusEl = document.getElementById('sp-status');
  if (st.running) {
    statusEl.style.display = 'block';
    statusEl.textContent = `🤖 AI working — ${st.stage ? st.stage.replace(/_/g, ' ') : 'step by step'} · ${elapsed}`;
    document.getElementById('sp-view-live').style.display = 'inline-flex';
  }
}
function showSuggestStep(i) {
  const s = suggestStepsCache[i];
  if (!s) return;
  const raw = document.getElementById('sgp-raw');
  raw.style.display = 'block';
  raw.textContent = s.output || s.error || '(no output yet)';
  raw.scrollTop = raw.scrollHeight;
}
function spGoalLanguage() {
  // Auto-fill the language select from the goal's words (only when the
  // user hasn't picked one explicitly).
  const sel = document.getElementById('sp-lang');
  const goal = (document.getElementById('sp-goal').value || '').toLowerCase();
  if (!sel || sel.value || !goal) return;
  const phrases = [
    ['cuda', 'cuda'], ['c++', 'cpp'], ['c++17', 'cpp'], ['c++20', 'cpp'],
    ['typescript', 'typescript'], ['javascript', 'javascript'], ['java', 'java'],
    ['python', 'python'], ['golang', 'go'], [' go ', 'go'], ['rust', 'rust'],
    ['c#', 'csharp'], ['csharp', 'csharp'], ['kotlin', 'kotlin'], ['swift', 'swift'],
    ['php', 'php'], ['ruby', 'ruby'], ['zig', 'zig'], ['scala', 'scala'],
    ['dart', 'dart'], ['haskell', 'haskell'], ['lua', 'lua'], ['perl', 'perl'],
    ['shell script', 'shell'], ['bash', 'shell'], [' in c ', 'c'], ['c program', 'c'],
  ];
  for (const [phrase, lang] of phrases) {
    if (goal.includes(phrase)) {
      sel.value = lang;
      return;
    }
  }
}


async function suggestProject() {
  const goal = document.getElementById('sp-goal').value.trim();
  const code = document.getElementById('sp-code').value.trim();
  if (!goal) return systemAlert('Describe the goal in words — no program needed, the AI writes it from scratch.');
  const sel = document.getElementById('sp-server');
  const serverId = sel && sel.value;
  if (!serverId) return systemAlert('No AI server selected — add one in Settings.');
  const btn = document.querySelector('#suggest-project-modal .btn-primary');
  btn.disabled = true;
  btn.textContent = 'Suggesting…';
  showSuggestProgress();
  suggestStartTime = Date.now();
  suggestPollTimer = setInterval(pollSuggestStatus, 600);
  try {
    const body = { goal, code, server_ids: [serverId] };
    if (spDataFile) body.data_file = spDataFile;
    const langEl = document.getElementById('sp-lang');
    if (langEl && langEl.value) body.language = langEl.value;
    if (spProgramFile) body.code_file = spProgramFile.name;
    const r = await api('/api/projects/suggest', { method: 'POST', body: JSON.stringify(body) });
    clearInterval(suggestPollTimer);
    suggestPollTimer = null;
    await pollSuggestStatus();
    document.getElementById('sp-status').style.display = 'none';
    document.getElementById('sp-view-live').style.display = 'none';
    if (r.ok) {
      document.getElementById('sr-spec').value = JSON.stringify(r.suggested_spec, null, 2);
      document.getElementById('sr-id').value = (goal.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 40)) || 'project';
      seedDesignerFromSpec('sr', r.suggested_spec);
      const notes = r.validation || {};
      const notesEl = document.getElementById('sr-notes');
      notesEl.innerHTML = `<span class="sr-notes-ok">✓ validated in ${notes.rounds || 1} round${(notes.rounds || 1) > 1 ? 's' : ''} (guardrails + lint + smoke run)</span>`;
      if (notes.notes && notes.notes.length) {
        notesEl.innerHTML += `<div class="sr-notes-detail">${escapeHtml(notes.notes.join(' · '))}</div>`;
      }
      closeModal('suggest-project-modal');
      closeSuggestProgress();
      document.getElementById('suggest-result-modal').style.display = 'flex';
    } else systemAlert('Suggest failed: ' + (r.error || 'unknown error'));
  } catch (e) {
    clearInterval(suggestPollTimer);
    suggestPollTimer = null;
    await pollSuggestStatus();
    document.getElementById('sp-status').style.display = 'none';
    document.getElementById('sp-view-live').style.display = 'none';
    systemAlert('Suggest failed: ' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = 'Suggest Pipeline';
  }
}
function seedDesignerFromSpec(prefix, spec) {
  const metrics = spec.metrics || {};
  const live = new Set(((spec.telemetry || {}).live_fields) || []);
  const cards = Object.entries(metrics).map(([key, m]) => ({
    key,
    label: m.label || '',
    unit: m.unit || '',
    direction: m.direction || 'lower',
    weight: m.weight != null ? m.weight : 1,
    live: !live.size || live.has(key),
  }));
  if (prefix === 'np') npCards = cards;
  else srCards = cards;
  renderCardDesigner(prefix);
}

async function createProjectFromSpec() {
  let spec;
  try { spec = JSON.parse(document.getElementById('sr-spec').value); }
  catch (e) { return systemAlert('Invalid JSON: ' + e.message); }
  // The metric cards designer edits the suggested metrics — overlay them.
  const cardSpec = cardsToSpec(collectDesignerCards('sr'));
  spec.metrics = cardSpec.metrics;
  spec.telemetry = cardSpec.telemetry;
  if (pipeSuggestProjectId) {
    // Apply mode: overwrite the existing project's pipeline with the
    // reviewed suggestion (harness files ride inside the spec).
    try {
      const r = await api(`/api/projects/${pipeSuggestProjectId}/spec`, { method: 'PUT', body: JSON.stringify({ spec }) });
      if (r.ok) {
        closeModal('suggest-result-modal');
        toast('Pipeline applied — the canvas now shows the AI-designed nodes.');
        pipeSuggestProjectId = null;
        document.getElementById('sr-create-btn').textContent = 'Create Project';
        document.getElementById('sr-id-row').style.display = '';
        activeSpec = r.spec;
        renderProjectConfig();
      } else systemAlert('Apply failed: ' + (r.error || 'unknown error'));
    } catch (e) { systemAlert('Apply failed: ' + e.message); }
    return;
  }
  const id = document.getElementById('sr-id').value.trim().toLowerCase();
  if (!id) return systemAlert('ID required.');
  if (!Object.keys(cardSpec.metrics).length) return systemAlert('Add at least one metric card.');
  try {
    const r = await api('/api/projects', { method: 'POST', body: JSON.stringify({ id, spec }) });
    if (r.ok) { closeModal('suggest-result-modal'); loadProjects(); obAfterProjectCreated(id, spec.name || id); }
    else systemAlert('Create failed: ' + r.error);
  } catch (e) { systemAlert('Create failed: ' + e.message); }
}
let settingsProjectId = null;  // project whose spec the settings tab shows (override)
function setProjectTabLabel() {
  const tab = document.querySelector('#view-config .tab[data-tab="project"]');
  if (tab) tab.textContent = settingsProjectId ? `Project · ${settingsProjectId}` : 'Active Project';
}
async function editProjectSpec(id) {
  try {
    const r = await api(`/api/projects/${id}/spec`);
    activeSpec = r.spec;
    settingsProjectId = id;
    setProjectTabVisible(true);
    setProjectTabLabel();
    openSettingsBar('project');
  } catch (e) { systemAlert('Load spec failed: ' + e.message); }
}


// ------------------------------------------------------------------ //
// onboarding — first-run guided setup (connect model → project → launch)
// ------------------------------------------------------------------ //
let obKind = null;          // 'local' | 'api'
let obServer = null;        // {id, label} after a successful connect
let obProject = null;       // {id, name} after project creation
let obOpen = false;
let obExistingServers = [];
let obTesting = false;

function showOnboarding() {
  obOpen = true;
  document.getElementById('onboarding-modal').style.display = 'flex';
  obGoStep(1);
  refreshObExisting();
}
function closeOnboarding() {
  obOpen = false;
  document.getElementById('onboarding-modal').style.display = 'none';
}
async function refreshObExisting() {
  const el = document.getElementById('ob-existing');
  try {
    const c = await api('/api/config');
    const enabled = ((c.llm || {}).servers || []).filter(s => s.enabled !== false);
    obExistingServers = enabled;
    if (!enabled.length) { el.style.display = 'none'; el.innerHTML = ''; return; }
    el.style.display = 'flex';
    el.innerHTML = `
      <span class="ob-existing-label">✓ ${enabled.length} endpoint${enabled.length > 1 ? 's' : ''} already configured — you can skip this step</span>
      <button class="btn btn-sm btn-primary" onclick="obGoStep(2)">Use existing →</button>`;
  } catch (e) { el.style.display = 'none'; }
}
function obGoStep(n) {
  document.querySelectorAll('.ob-step-body').forEach(b => b.style.display = 'none');
  const body = document.querySelector(`.ob-step-body[data-body="${n}"]`);
  if (body) body.style.display = 'block';
  document.querySelectorAll('.ob-step').forEach(s => {
    const sn = parseInt(s.dataset.step, 10);
    s.classList.toggle('active', sn === n);
    s.classList.toggle('done', sn < n);
  });
  if (n === 3) renderObSummary();
}
function obPickKind(kind) {
  obKind = kind;
  document.querySelectorAll('.ob-kind').forEach(k => k.classList.remove('selected'));
  document.getElementById(kind === 'local' ? 'ob-kind-local' : 'ob-kind-api').classList.add('selected');
  const isLocal = kind === 'local';
  document.getElementById('ob-server-form').style.display = 'block';
  document.getElementById('ob-url-label').textContent = isLocal ? 'Endpoint URL (…/completion)' : 'Base URL';
  const urlEl = document.getElementById('ob-url');
  urlEl.value = isLocal ? 'http://127.0.0.1:8502/completion' : '';
  urlEl.placeholder = isLocal ? 'http://127.0.0.1:8502/completion' : 'https://api.openai.com/v1';
  document.getElementById('ob-model-row').style.display = isLocal ? 'none' : 'flex';
  document.getElementById('ob-key-row').style.display = isLocal ? 'none' : 'flex';
  document.getElementById('ob-test').style.display = 'none';
  document.getElementById('ob-test').innerHTML = '';
    document.getElementById('ob-label').value = '';
    document.getElementById('ob-model').value = '';
    document.getElementById('ob-key').value = '';
    document.getElementById('ob-params').value = '';
  const idEl = document.getElementById('ob-id');
  idEl.dataset.touched = '';
  obAutoId();
  document.getElementById('ob-label').focus();
}
function obAutoId() {
  const idEl = document.getElementById('ob-id');
  if (!idEl || idEl.dataset.touched) return;
  const label = (document.getElementById('ob-label').value || '').trim();
  const model = (document.getElementById('ob-model').value || '').trim();
  const base = label || model || (obKind === 'local' ? 'local-model' : 'api-model');
  let id = base.toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 40) || 'my-model';
  const taken = new Set(obExistingServers.map(s => s.id));
  const orig = id;
  let n = 2;
  while (taken.has(id)) id = orig + '-' + (n++);
  idEl.value = id;
}
async function obAddServer() {
  if (obTesting) return;
  const isLocal = obKind === 'local';
  const spec = {
    id: document.getElementById('ob-id').value.trim().toLowerCase(),
    label: document.getElementById('ob-label').value.trim(),
    type: isLocal ? 'llama' : 'openai',
    url: '',
    base_url: '',
    model: '',
    api_key: '',
    timeout: 1200,
    params: {},
  };
  try { spec.params = JSON.parse(document.getElementById('ob-params').value || '{}'); } catch (e) {}
  if (!spec.id) return systemAlert('ID required.');
  if (isLocal) {
    spec.url = document.getElementById('ob-url').value.trim();
    if (!spec.url) return systemAlert('Endpoint URL required.');
  } else {
    spec.base_url = document.getElementById('ob-url').value.trim();
    spec.model = document.getElementById('ob-model').value.trim();
    spec.api_key = document.getElementById('ob-key').value.trim();
    if (!spec.base_url) return systemAlert('Base URL required.');
    if (!spec.model) return systemAlert('Model name required.');
  }
  const testEl = document.getElementById('ob-test');
  const btn = document.getElementById('ob-test-btn');
  obTesting = true;
  btn.disabled = true;
  btn.textContent = 'Testing…';
  testEl.style.display = 'block';
  testEl.className = 'ob-test working';
  testEl.innerHTML = '<span class="ob-spin"></span>Saving & probing the endpoint…';
  try {
    await api('/api/servers/add', { method: 'POST', body: JSON.stringify(spec) });
    const r = await api(`/api/servers/health/${encodeURIComponent(spec.id)}`, { method: 'POST' });
    if (r.ok) {
      obServer = { id: spec.id, label: spec.label || spec.id };
      testEl.className = 'ob-test ok';
      testEl.innerHTML = `✓ Connected — model replied: “${escapeHtml(r.reply || 'ok')}”`;
      toast('Model connected.');
      setTimeout(() => obGoStep(2), 900);
    } else {
      obServer = { id: spec.id, label: spec.label || spec.id };
      testEl.className = 'ob-test bad';
      testEl.innerHTML = `✕ Saved, but the endpoint didn't answer: ${escapeHtml(r.error || 'unknown error')}<div class="ob-test-actions"><button class="btn btn-sm" onclick="obRetest()">Retest</button><button class="btn btn-sm btn-primary" onclick="obGoStep(2)">Continue anyway</button></div>`;
    }
  } catch (e) {
    testEl.className = 'ob-test bad';
    testEl.innerHTML = `✕ ${escapeHtml(e.message)}<div class="ob-test-actions"><button class="btn btn-sm" onclick="obAddServer()">Retry</button></div>`;
  } finally {
    obTesting = false;
    btn.disabled = false;
    btn.textContent = 'Test & Add';
  }
}
async function obRetest() {
  if (!obServer || obTesting) return;
  obTesting = true;
  const testEl = document.getElementById('ob-test');
  testEl.className = 'ob-test working';
  testEl.innerHTML = '<span class="ob-spin"></span>Probing again…';
  try {
    const r = await api(`/api/servers/health/${encodeURIComponent(obServer.id)}`, { method: 'POST' });
    if (r.ok) {
      testEl.className = 'ob-test ok';
      testEl.innerHTML = `✓ Connected — model replied: “${escapeHtml(r.reply || 'ok')}”`;
      setTimeout(() => obGoStep(2), 700);
    } else {
      testEl.className = 'ob-test bad';
      testEl.innerHTML = `✕ Still unreachable: ${escapeHtml(r.error || 'unknown error')}<div class="ob-test-actions"><button class="btn btn-sm" onclick="obRetest()">Retest</button><button class="btn btn-sm btn-primary" onclick="obGoStep(2)">Continue anyway</button></div>`;
    }
  } catch (e) {
    testEl.className = 'ob-test bad';
    testEl.innerHTML = `✕ ${escapeHtml(e.message)}<div class="ob-test-actions"><button class="btn btn-sm" onclick="obRetest()">Retest</button></div>`;
  } finally {
    obTesting = false;
  }
}
async function obDemoProject(btn) {
  if (!btn) return;
  btn.disabled = true;
  btn.style.opacity = 0.6;
  try {
    const r = await api('/api/onboarding/demo', { method: 'POST' });
    if (r.ok) {
      obProject = r.project || { id: 'demo-prime', name: 'Prime Counter — demo' };
      toast('Demo project created.');
      obGoStep(3);
    } else systemAlert('Demo create failed: ' + (r.error || 'unknown error'));
  } catch (e) { systemAlert('Demo create failed: ' + e.message); }
  btn.disabled = false;
  btn.style.opacity = 1;
}
function obAfterProjectCreated(id, name) {
  if (!obOpen) return;
  obProject = { id, name };
  obGoStep(3);
}
function renderObSummary() {
  const rows = [];
  if (obServer) {
    rows.push(`<div class="ob-sum-row">✓ Model — ${escapeHtml(obServer.label)}${obServer.id !== obServer.label ? ` <span class="muted">(${escapeHtml(obServer.id)})</span>` : ''}</div>`);
  } else {
    rows.push('<div class="ob-sum-row muted">No model connected — add one anytime in Settings → LLM Servers.</div>');
  }
  if (obProject) {
    rows.push(`<div class="ob-sum-row">✓ Project — ${escapeHtml(obProject.name)}</div>`);
  } else {
    rows.push('<div class="ob-sum-row muted">No project — create one anytime from the Projects view.</div>');
  }
  document.getElementById('ob-summary').innerHTML = rows.join('');
  document.getElementById('ob-launch-btn').style.display = obProject ? 'inline-flex' : 'none';
}
async function obLaunch() {
  if (!obProject) return obFinish();
  try {
    await api('/api/engine/switch', { method: 'POST', body: JSON.stringify({ project_id: obProject.id }) });
    try { await api('/api/engine/pause', { method: 'POST', body: JSON.stringify({ paused: false }) }); } catch (e) {}
  } catch (e) {
    systemAlert('Launch failed: ' + e.message);
    return;
  }
  await obComplete();
  closeOnboarding();
  activeProjectId = obProject.id;
  activeSpec = null;
  switchView('dashboard');
  toast('Engine started — watch the live generations.');
}
async function obFinish() {
  await obComplete();
  closeOnboarding();
  switchView('projects');
  loadProjects();
}
async function obComplete() {
  try { await api('/api/onboarding/complete', { method: 'POST' }); }
  catch (e) { console.warn('onboarding complete failed', e); }
}
async function maybeShowOnboarding() {
  try {
    const [cfg, pl] = await Promise.all([api('/api/config'), api('/api/projects')]);
    if (cfg.onboarding && cfg.onboarding.done) return;
    if (pl.projects && pl.projects.length) return;
    showOnboarding();
  } catch (e) { /* first paint must never be blocked by setup checks */ }
}

// ------------------------------------------------------------------ //
// config
// ------------------------------------------------------------------ //
async function loadConfig() {
  try {
    const c = await api('/api/config');
    document.getElementById('cfg-host').value = c.server.host;
    document.getElementById('cfg-port').value = c.server.port;
    document.getElementById('cfg-wcount').value = c.workers.default_count;
    // "Default count" is the STARTUP default; the pool you are running right
    // now may be a different size (remembered across restarts).  Show both
    // so the panel can never look like it disagrees with the dashboard.
    showLiveSizing('cfg-wcount-now', poolWorkerTarget, c.workers.default_count,
                   'worker pool right now');
    document.getElementById('cfg-wmax').value = c.workers.max_count;
    // The form now matches the server: this is the clean baseline
    // the unsaved-changes guard compares against.
    markSettingsClean();
    document.getElementById('cfg-llm-timeout').value = c.llm.read_timeout;
    document.getElementById('cfg-llm-nodata').value = (c.llm.nodata_timeout !== undefined ? c.llm.nodata_timeout : 120);
    document.getElementById('cfg-llm-firsttoken').value = (c.llm.first_token_timeout !== undefined ? c.llm.first_token_timeout : 0);
    document.getElementById('cfg-llm-connect').value = c.llm.connect_timeout;
    document.getElementById('cfg-llm-retries').value = c.llm.max_retries;
    const f = c.factory || {};
    document.getElementById('cfg-factory-build').value = (f.build_timeout !== undefined && f.build_timeout !== null ? f.build_timeout : '');
    document.getElementById('cfg-factory-case').value = (f.case_timeout !== undefined && f.case_timeout !== null ? f.case_timeout : '');
    document.getElementById('cfg-autofix').checked = !!(c.autofix && c.autofix.build_enabled);
    document.getElementById('cfg-tg-token').value = c.telegram.token || '';
    // The env var wins over anything saved, so when it IS set offer the
    // one-click way to make it durable — and never print its value anywhere.
    const tgEnvBtn = document.getElementById('cfg-tg-loadenv-btn');
    if (tgEnvBtn) tgEnvBtn.style.display = (c.telegram.token_source === 'env') ? '' : 'none';
    document.getElementById('cfg-tg-chat').value = c.telegram.chat_id || '';
    const s = c.safety;
    document.getElementById('cfg-safety').innerHTML = `
      <div class="safety-row ${s.global_off ? 'bad' : 'ok'}">
        ${s.global_off ? '⚠ GLOBAL SAFETY OFF — guardrails disabled (config.json + KAISEN_SAFETY_OFF=1).' : 'Guardrails ACTIVE.'}
        <span style="font-size:16px;opacity:0.8;">${s.hard_deny_rules} hard rules · launchers: ${(s.allowed_launchers || []).join(', ')}</span>
      </div>
      <div style="font-size:16px;color:var(--muted);">Global off cannot be toggled from the GUI: edit config.json and set KAISEN_SAFETY_OFF=1.</div>`;
    markSettingsClean();   // baseline for the unsaved-changes guard: taken after
                           // EVERY field is filled, or a pristine panel reads dirty
  } catch (e) { console.error(e); markSettingsClean(); }
}
async function loadProjectConfig() {
  if (activeSpec) { renderProjectConfig(); return; }
  try {
    let pid = settingsProjectId;
    if (!pid) {
      const snap = await api('/api/active');
      pid = snap.project_id;
    }
    const r = await api(`/api/projects/${pid}/spec`);
    activeSpec = r.spec;
    renderProjectConfig();
  } catch (e) {
    setProjectTabVisible(!!settingsProjectId);
    if (settingsTab === 'project' && !settingsProjectId) switchSettingsTab('general');
  }
}
// ---- auto-fix build errors (compiler suggestions) ----
async function autofixDefaultChanged(enabled) {
  try {
    await api('/api/autofix', { method: 'POST', body: JSON.stringify({ enabled }) });
    openAutofixApplyModal(enabled);
  } catch (e) { systemAlert('Autofix default failed: ' + e.message); }
}
async function openAutofixApplyModal(prefillDefault) {
  try {
    const d = await api('/api/autofix');
    const def = prefillDefault !== undefined ? prefillDefault : d.default;
    const list = document.getElementById('autofix-project-list');
    const pids = Object.keys(d.projects || {});
    if (!pids.length) {
      list.innerHTML = '<div style="color:var(--muted);">No projects yet.</div>';
    } else {
      list.innerHTML = pids.map(pid => {
        const cur = d.projects[pid];
        const checked = prefillDefault !== undefined ? def : (cur !== false);
        const custom = (typeof cur === 'string') ? cur : '';
        return `
          <div style="display:flex;align-items:center;gap:10px;border:1px solid var(--border2);border-radius:8px;padding:8px 10px;">
            <input type="checkbox" id="af-${pid}" ${checked ? 'checked' : ''} style="flex:0 0 auto;">
            <span style="font-family:monospace;font-size:16px;flex:0 0 140px;">${escapeHtml(pid)}</span>
            <input id="afc-${pid}" placeholder="custom fixer path (optional)" value="${escapeHtml(custom)}" style="flex:1;">
          </div>`;
      }).join('');
    }
    document.getElementById('autofix-modal').style.display = 'flex';
  } catch (e) { systemAlert('Autofix load failed: ' + e.message); }
}
async function applyAutofixProjects() {
  const payload = {};
  document.querySelectorAll('#autofix-project-list > div').forEach(row => {
    const cb = row.querySelector('input[type="checkbox"]');
    const custom = row.querySelector('input:not([type="checkbox"])');
    if (!cb || !cb.id || !custom) return;
    const pid = cb.id.replace('af-', '');
    payload[pid] = custom.value.trim() || cb.checked;
  });
  try {
    await api('/api/autofix/apply', { method: 'POST', body: JSON.stringify({ projects: payload }) });
    closeModal('autofix-modal');
    systemAlert('Autofix settings applied.');
  } catch (e) { systemAlert('Apply failed: ' + e.message); }
}

async function saveConfig() {  const body = {
    server: { host: document.getElementById('cfg-host').value, port: parseInt(document.getElementById('cfg-port').value || '8910') },
    workers: {
      default_count: parseInt(document.getElementById('cfg-wcount').value || '4'),
      max_count: parseInt(document.getElementById('cfg-wmax').value || '32'),
    },
    llm: {
      read_timeout: parseFloat(document.getElementById('cfg-llm-timeout').value || '1200'),
      nodata_timeout: parseFloat(document.getElementById('cfg-llm-nodata').value || '120'),
      first_token_timeout: parseFloat(document.getElementById('cfg-llm-firsttoken').value || '0'),
      connect_timeout: parseFloat(document.getElementById('cfg-llm-connect').value || '15'),
      max_retries: parseInt(document.getElementById('cfg-llm-retries').value || '3'),
    },
    telegram: {
      token: document.getElementById('cfg-tg-token').value,
      chat_id: document.getElementById('cfg-tg-chat').value,
      enabled: !!(document.getElementById('cfg-tg-token').value && document.getElementById('cfg-tg-chat').value),
    },
    factory: {
      build_timeout: (document.getElementById('cfg-factory-build').value === '' ? null : parseFloat(document.getElementById('cfg-factory-build').value)),
      case_timeout: (document.getElementById('cfg-factory-case').value === '' ? null : parseFloat(document.getElementById('cfg-factory-case').value)),
    },
  };
  try {
    await api('/api/config', { method: 'PUT', body: JSON.stringify(body) });
    systemAlert('Config saved.');
  } catch (e) { systemAlert('Save failed: ' + e.message); }
}

// One Apply Changes button, two targets: on the General tab it saves the
// framework config; on the Active Project tab it saves the project spec.
// Telegram token check — ON DEMAND (button), never per keystroke: users type
// a long token, and hammering getMe on every character is both noisy and
// rate-limited by Telegram.  An empty or masked field checks the STORED
// token, which the browser never sees.
async function checkTelegramToken() {
  const btn = document.getElementById('cfg-tg-check-btn');
  const out = document.getElementById('cfg-tg-check-result');
  const field = document.getElementById('cfg-tg-token');
  const typed = (field.value || '').trim();
  const token = (typed === '********') ? '' : typed;
  btn.disabled = true;
  out.textContent = 'checking…';
  out.className = 'check-result';
  try {
    const r = await api('/api/telegram/check', { method: 'POST', body: JSON.stringify({ token }) });
    if (r && r.ok) {
      // Verification only — saving is Apply Changes.  If you leave Settings
      // with a changed field, the unsaved-changes modal reminds you.
      out.textContent = `✔ works${r.username ? ' — @' + r.username : ''}${r.name ? ' (' + r.name + ')' : ''} — press Apply Changes to save`;
      out.classList.add('ok');
    } else {
      out.textContent = `✖ ${(r && r.error) || 'not accepted'}`;
      out.classList.add('err');
    }
  } catch (e) {
    out.textContent = '✖ ' + e.message;
    out.classList.add('err');
  }
  btn.disabled = false;
}

// LOAD FROM ENV — copy KAISEN_TG_TOKEN into secrets.json so an env-provided
// token becomes durable (survives the env var going away).  The value is
// never sent to the browser: the field keeps showing the mask.
async function loadTelegramFromEnv() {
  const out = document.getElementById('cfg-tg-check-result');
  try {
    const r = await api('/api/telegram/load_env', { method: 'POST', body: '{}' });
    if (r && r.ok) {
      out.textContent = '✔ env token stored in secrets.json';
      out.className = 'check-result ok';
      loadConfig();
    } else {
      out.textContent = `✖ ${(r && r.error) || 'no env token'}`;
      out.className = 'check-result err';
    }
  } catch (e) {
    out.textContent = '✖ ' + e.message;
    out.className = 'check-result err';
  }
}

async function applyConfig() {
  const projectTabActive = document.getElementById('cfg-project').style.display !== 'none';
  if (projectTabActive) await saveProjectConfig();
  else await saveConfig();
}
async function saveProjectConfig() {
  if (!activeSpec) return systemAlert('No active project — activate one first.');
  if (!collectProjectConfig()) {
    return systemAlert(projectConfigError || 'Project spec is invalid.');
  }
  try {
    const r = await api(`/api/projects/${activeSpec.id}/spec`, {
      method: 'PUT',
      body: JSON.stringify({ spec: activeSpec }),
    });
    if (r.ok) {
      if (r.spec) activeSpec = r.spec;
      renderProjectConfig();
      loadProjects();
      systemAlert('Project spec saved.');
    } else systemAlert('Spec save failed: ' + (r.error || 'unknown error'));
  } catch (e) { systemAlert('Spec save failed: ' + e.message); }
}

// ---- project spec editor ----
function renderProjectConfig() {
  if (!activeSpec) return;
  const s = activeSpec;
  document.getElementById('pj-id').value = s.id;
  document.getElementById('pj-name').value = s.name || '';
  document.getElementById('pj-desc').value = s.description || '';
  document.getElementById('pj-hashtags').value = (s.hashtags || []).map(t => '#' + t).join(', ');
  document.getElementById('pj-lang').value = s.language || 'c';
  document.getElementById('pj-artifact').value = s.artifact_name || 'program';
  document.getElementById('pj-hysteresis').value = (s.select && s.select.hysteresis) || 1.0001;
  document.getElementById('pj-guardrails').checked = !(s.guardrails && s.guardrails.enabled === false);
  document.getElementById('pj-goal').value = (s.prompts && s.prompts.goal) || '';
  document.getElementById('pj-user-instructions').value = (s.prompts && s.prompts.user_instructions) || '';
  document.getElementById('pj-variant-mode').value = (s.prompts && s.prompts.variant_mode) || 'random';
  document.getElementById('pj-variant-n').value = (s.prompts && s.prompts.variant_n) || 1;
  document.getElementById('pj-pinned').value = ((s.prompts && s.prompts.pinned_blocks) || []).join(', ');
  document.getElementById('pj-baseline').value = (s.data && s.data.baseline_source) || '';
  document.getElementById('pj-deepwork').checked = !!(s.skills && s.skills.deepwork && s.skills.deepwork.enabled);
  document.getElementById('pj-lessons').checked = !!(s.skills && s.skills.lessons && s.skills.lessons.enabled);
  const af = s.skills && s.skills.autofix_build;
  document.getElementById('pj-autofix').checked = af !== false;
  document.getElementById('pj-autofix-custom').value = (typeof af === 'string') ? af : '';
  const eng = s.engine || {};
  document.getElementById('pj-workers').value = eng.workers || '';
  document.getElementById('pj-max-workers').value = eng.max_workers || '';
  document.getElementById('pj-reserve-workers').value = eng.reserve_workers || '';
  document.getElementById('pj-max-parallel').value = eng.max_parallel || '';
  document.getElementById('pj-reserve').checked = !!eng.reserve;
  document.getElementById('pj-parallel-gens').value = eng.parallel_gens || '';
  // "Startup" fields are the SPEC.  Show what is actually running beside
  // them when it differs — otherwise the panel looks like it disagrees with
  // the dashboard after a KAI/GUI change (spec 2 while 6 stream).
  const liveRow = projectsEngines[s.id] || null;
  showLiveSizing('pj-parallel-gens-now', liveRow && liveRow.parallel_gens, eng.parallel_gens,
                 'this project right now');
  showLiveSizing('pj-workers-now', liveRow && liveRow.workers, eng.workers,
                 'the shared pool right now');
  renderPipeCanvas(s);
  renderMetricsEditor(s);
  renderGoalEditor(s);
  markSettingsClean();   // project form loaded — baseline for the guard
}

// ------------------------------------------------------------------ //
// pipeline canvas — node-editor-style connected nodes
// ------------------------------------------------------------------ //
const LANGS = [
  ['c', 'C'], ['cpp', 'C++'], ['cuda', 'CUDA'], ['python', 'Python'],
  ['java', 'Java'], ['javascript', 'JavaScript'], ['typescript', 'TypeScript'],
  ['csharp', 'C#'], ['go', 'Go'], ['rust', 'Rust'], ['kotlin', 'Kotlin'],
  ['swift', 'Swift'], ['php', 'PHP'], ['ruby', 'Ruby'], ['r', 'R'],
  ['zig', 'Zig'], ['scala', 'Scala'], ['dart', 'Dart'], ['haskell', 'Haskell'],
  ['lua', 'Lua'], ['perl', 'Perl'], ['shell', 'Shell'],
];
function fillLangSelect(sel, withAuto) {
  if (!sel) return;
  sel.innerHTML = '';
  if (withAuto) {
    const o = document.createElement('option');
    o.value = '';
    o.textContent = 'auto (from file name)';
    sel.appendChild(o);
  }
  LANGS.forEach(([v, l]) => {
    const o = document.createElement('option');
    o.value = v;
    o.textContent = l;
    sel.appendChild(o);
  });
}

let pipeNodes = [];
let pipeCollapsed = {};
const PIPE_BADGES = {
  build: ['⛏ BUILD', 'badge-build'],
  verify: ['✓ VERIFY', 'badge-verify'],
  score: ['⚡ SCORE', 'badge-score'],
};

function pipeFromSpec(s) {
  const nodes = [];
  const st = (s.steps || {});
  if (st.build && Object.keys(st.build).length) nodes.push({ stage: 'build', step: st.build });
  (st.verify || []).forEach(x => nodes.push({ stage: 'verify', step: x }));
  (st.score || []).forEach(x => nodes.push({ stage: 'score', step: x }));
  return nodes;
}
function pipeStepMode(step) {
  // The mode is what the USER chose, not what's typed: a freshly
  // created inline step has empty code and must still render the
  // script editor (mode-by-existence, not mode-by-content).
  if (step.inline) return step.inline.lang === 'shell' ? 'inline-shell' : 'inline-python';
  return 'file';
}
function pipeNodeHtml(node, i) {
  const collapsed = pipeCollapsed[i] ? ' collapsed' : '';
  const isBuild = node.stage === 'build';
  const [badge, badgeCls] = PIPE_BADGES[node.stage];
  const mode = pipeStepMode(node.step);
  const mk = Object.keys(activeSpec.metrics || {});
  const parseRows = node.stage === 'score' ? mk.map(key => {
    const rule = (node.step.parse || []).find(r => r.pattern && r.pattern.includes('?P<' + key + '>'));
    return `<div class="parse-row"><span class="metric-key">${escapeHtml(key)}</span><input data-f="parse" data-key="${escapeHtml(key)}" placeholder="e.g. time_ms=(?P&lt;time_ms&gt;[\\d.]+)" value="${escapeHtml(rule ? rule.pattern : '')}"></div>`;
  }).join('') : '';
  const move = isBuild ? '' : `<button class="btn btn-sm" title="Move up" onclick="pipeMove(${i}, -1)">↑</button><button class="btn btn-sm" title="Move down" onclick="pipeMove(${i}, 1)">↓</button>`;
  const rm = isBuild ? '' : `<button class="btn btn-sm" title="Remove node" style="border-color:var(--danger);color:var(--danger);" onclick="pipeRemove(${i})">✕</button>`;
  const modeLabel = mode.startsWith('inline') ? ('inline ' + (mode === 'inline-shell' ? 'shell' : 'python')) : (node.step.program || '—');
  return `
  <div class="pnode${collapsed}" data-i="${i}" data-stage="${node.stage}">
    <div class="pnode-head" role="button" tabindex="0" onclick="pipeToggle(${i})">
      <span class="pnode-badge ${badgeCls}">${badge}</span>
      <span class="pnode-title">${escapeHtml(modeLabel)}</span>
      <span class="pnode-actions" onclick="event.stopPropagation()">${move}${rm}</span>
      <span class="pnode-caret">▾</span>
    </div>
    <div class="pnode-body">
      <div class="pnode-mode">
        <button class="btn btn-sm ${mode === 'inline-python' ? 'pnode-mode-active' : ''}" onclick="pipeSetMode(${i}, 'inline-python')">python script</button>
        <button class="btn btn-sm ${mode === 'inline-shell' ? 'pnode-mode-active' : ''}" onclick="pipeSetMode(${i}, 'inline-shell')">shell script</button>
        <button class="btn btn-sm ${mode === 'file' ? 'pnode-mode-active' : ''}" onclick="pipeSetMode(${i}, 'file')">harness file</button>
      </div>
      <textarea class="pnode-code" data-f="code" spellcheck="false" placeholder="${mode === 'inline-shell' ? '#! bash script — argv: $1 = {candidate}, $2 = {artifact}' : '#! python3 script — argv: {candidate} {artifact} {project_dir} {workdir}'}" style="display:${mode.startsWith('inline') ? 'block' : 'none'};">${mode.startsWith('inline') ? escapeHtml(node.step.inline ? node.step.inline.code : '') : ''}</textarea>
      <div class="form-row" style="display:${mode === 'file' ? 'flex' : 'none'};"><label>program path</label><input data-f="program" placeholder="harness/${node.stage}.py" value="${escapeHtml(node.step.program || '')}"></div>
      <div class="form-row"><label>args (comma list)</label><input data-f="args" placeholder="{candidate}, {artifact}" value="${escapeHtml((node.step.args || []).join(', '))}"></div>
      <div class="form-row"><label>timeout (s)</label><input data-f="timeout" type="number" class="pnode-num" value="${node.step.timeout || 60}"></div>
      <div class="form-row"><label>memory MB (optional)</label><input data-f="memory_limit_mb" type="number" class="pnode-num" value="${node.step.memory_limit_mb || ''}"></div>
      ${node.stage === 'score' ? `<div class="form-row" style="align-items:flex-start;"><label>parse rules<br><span style="font-size:16px;color:var(--muted);text-transform:none;letter-spacing:0;">one regex per metric — named group = key</span></label><div style="flex:1;display:flex;flex-direction:column;gap:6px;">${parseRows || '<span class="muted" style="font-size:16px;">no metrics declared yet — add one in the Metrics panel</span>'}</div></div>` : ''}
    </div>
  </div>`;
}
function pipeStageIndex(i) {
  let k = 0;
  for (let j = 0; j < i; j++) if (pipeNodes[j].stage === pipeNodes[i].stage) k++;
  return k;
}
function pipeRemove(i) {
  const node = pipeNodes[i];
  if (!node || node.stage === 'build') return;
  activeSpec.steps[node.stage].splice(pipeStageIndex(i), 1);
  renderPipeCanvas(activeSpec);
}
function pipeMove(i, d) {
  const j = i + d;
  if (j < 0 || j >= pipeNodes.length) return;
  const a = pipeNodes[i], b = pipeNodes[j];
  if (a.stage === 'build' || b.stage === 'build' || a.stage !== b.stage) return;
  const arr = activeSpec.steps[a.stage];
  const ki = pipeStageIndex(i), kj = pipeStageIndex(j);
  const t = arr[ki];
  arr[ki] = arr[kj];
  arr[kj] = t;
  renderPipeCanvas(activeSpec);
}
function addPipeNode(stage) {
  pipeCollapsed = {};
  const step = stage === 'verify'
    ? { inline: { lang: 'python', code: '#!/usr/bin/env python3\nimport subprocess, sys\n\nartifact = sys.argv[1]\n# run the artifact, prove correctness, exit non-zero on failure\nprint("OK")' }, args: ['{artifact}'], timeout: 60 }
    : { inline: { lang: 'python', code: '#!/usr/bin/env python3\nimport subprocess, sys, time\n\nartifact = sys.argv[1]\n# measure the goal metric, print key=value lines + KAISEN_PROGRESS updates\nprint("time_ms=1.0")' }, args: ['{artifact}'], timeout: 60, parse: [] };
  activeSpec.steps = activeSpec.steps || { build: {}, verify: [], score: [] };
  activeSpec.steps[stage] = activeSpec.steps[stage] || [];
  activeSpec.steps[stage].push(step);
  renderPipeCanvas(activeSpec);
}
function pipeConnector() {
  return '<div class="pnode-connector"><div class="pline"></div><div class="parrow">▼</div></div>';
}
function renderPipeCanvas(s) {
  pipeNodes = pipeFromSpec(s);
  const c = document.getElementById('pj-canvas');
  if (!c) return;
  if (!pipeNodes.length) {
    c.innerHTML = '<div class="empty-state"><span>No pipeline nodes yet — click "✨ AI build my pipeline" or add nodes below.</span></div>';
    return;
  }
  c.innerHTML = pipeNodes.map((n, i) => pipeNodeHtml(n, i) + (i < pipeNodes.length - 1 ? pipeConnector() : '')).join('');
  c.querySelectorAll('[data-f]').forEach(el => {
    el.addEventListener('input', () => pipeCollectNode(el.closest('.pnode')));
  });
}
function pipeCollectNode(nodeEl) {
  if (!nodeEl) return;
  const i = parseInt(nodeEl.dataset.i, 10);
  const node = pipeNodes[i];
  if (!node) return;
  // Mutate the step IN PLACE: pipeFromSpec shares these objects with
  // activeSpec.steps, so replacing node.step here would detach the edits
  // — the next re-render rebuilds pipeNodes from activeSpec and silently
  // discards everything typed since the last Apply.
  const step = node.step;
  const mode = pipeStepMode(step);
  nodeEl.querySelectorAll('[data-f]').forEach(inp => {
    // Hidden inputs (the inactive mode's textarea / program path) still
    // hold values — collecting them pollutes the step with both `inline`
    // and `program` at once. Only visible fields belong to the step.
    if (!inp.offsetParent) return;
    const f = inp.dataset.f;
    if (f === 'code') {
      // In inline mode the code may be empty mid-edit — keep the step
      // inline so the editor stays visible (mode-by-existence above).
      if (mode.startsWith('inline')) {
        step.inline = { lang: mode === 'inline-shell' ? 'shell' : 'python', code: inp.value };
      } else if (inp.value.trim()) {
        step.inline = { lang: 'python', code: inp.value };
      }
    } else if (f === 'program') {
      if (inp.value.trim()) step.program = inp.value.trim();
    } else if (f === 'args') {
      step.args = inp.value.split(',').map(x => x.trim()).filter(Boolean);
    } else if (f === 'timeout') {
      step.timeout = parseFloat(inp.value || '60');
    } else if (f === 'memory_limit_mb') {
      if (inp.value) step.memory_limit_mb = parseFloat(inp.value);
      else delete step.memory_limit_mb;
    } else if (f === 'parse') {
      step.parse = step.parse || [];
      const key = inp.dataset.key;
      const pat = inp.value.trim();
      // Idempotent per key: every keystroke fires an input event, so
      // replace (not append) — otherwise each keystroke leaves a partial
      // regex rule behind and the spec fills with garbage patterns.
      step.parse = step.parse.filter(r => !(r.pattern && r.pattern.includes('?P<' + key + '>')));
      if (pat) step.parse.push({ type: 'regex', pattern: pat });
    }
  });
}
function pipeSetMode(i, m) {
  const el = document.querySelector('.pnode[data-i="' + i + '"]');
  if (el) pipeCollectNode(el);
  const node = pipeNodes[i];
  if (m === 'file') {
    delete node.step.inline;
  } else {
    node.step.inline = { lang: m === 'inline-shell' ? 'shell' : 'python', code: node.step.inline ? node.step.inline.code : '' };
    delete node.step.program;
  }
  renderPipeCanvas(activeSpec);
}
function pipeToggle(i) {
  const el = document.querySelector('.pnode[data-i="' + i + '"]');
  if (el) pipeCollectNode(el);
  pipeCollapsed[i] = !pipeCollapsed[i];
  renderPipeCanvas(activeSpec);
}


// ------------------------------------------------------------------ //
// pipeline test + AI-built pipeline (apply to this project)
// ------------------------------------------------------------------ //
let pipeSuggestProjectId = null;
async function smokeTestPipeline() {
  if (!activeSpec) return systemAlert('No active project.');
  if (!collectProjectConfig()) return systemAlert(projectConfigError || 'Project spec is invalid.');
  try {
    await api(`/api/projects/${activeSpec.id}/spec`, { method: 'PUT', body: JSON.stringify({ spec: activeSpec }) });
  } catch (e) { systemAlert('Save failed: ' + e.message); return; }
  document.getElementById('smoke-meta').textContent = 'running…';
  document.getElementById('smoke-content').innerHTML = '<div class="console-line" style="color:var(--warning);">Running build → verify → score on the baseline (temp copy)…</div>';
  document.getElementById('smoke-modal').style.display = 'flex';
  let r;
  try { r = await api(`/api/projects/${activeSpec.id}/smoke`, { method: 'POST' }); }
  catch (e) { r = { ok: false, error: e.message }; }
  const el = document.getElementById('smoke-content');
  if (r.ok) {
    document.getElementById('smoke-meta').textContent = '✓ PASSED';
    el.innerHTML = `<div class="console-line" style="color:var(--accent);">✓ pipeline passed — metrics: ${escapeHtml(JSON.stringify(r.metrics || {}))}</div>`;
  } else {
    document.getElementById('smoke-meta').textContent = '✕ FAILED at ' + (r.stage || '?');
    const parts = [];
    if (r.reason) parts.push(`<div class="console-line" style="color:var(--danger);">${escapeHtml(r.reason)}</div>`);
    if (r.stderr_tail) parts.push(`<div class="console-block">${escapeHtml(r.stderr_tail)}</div>`);
    if (r.stdout_tail) parts.push(`<div class="console-block">${escapeHtml(r.stdout_tail)}</div>`);
    el.innerHTML = parts.join('') || `<div class="console-line" style="color:var(--danger);">${escapeHtml(r.error || 'unknown error')}</div>`;
  }
}
function closeSmokeModal() { document.getElementById('smoke-modal').style.display = 'none'; }
async function aiSuggestPipeline() {
  if (!activeSpec) return systemAlert('No active project.');
  if (!collectProjectConfig()) return systemAlert(projectConfigError || 'Project spec is invalid.');
  try {
    await api(`/api/projects/${activeSpec.id}/spec`, { method: 'PUT', body: JSON.stringify({ spec: activeSpec }) });
  } catch (e) { systemAlert('Save failed: ' + e.message); return; }
  showSuggestProgress();
  suggestStartTime = Date.now();
  suggestPollTimer = setInterval(pollSuggestStatus, 600);
  let r;
  try {
    r = await api(`/api/projects/${activeSpec.id}/pipeline-suggest`, { method: 'POST' });
  } catch (e) { r = { ok: false, error: e.message }; }
  clearInterval(suggestPollTimer);
  suggestPollTimer = null;
  await pollSuggestStatus();
  closeSuggestProgress();
  if (r.ok) {
    pipeSuggestProjectId = activeSpec.id;
    document.getElementById('sr-spec').value = JSON.stringify(r.suggested_spec, null, 2);
    document.getElementById('sr-id-row').style.display = 'none';
    document.getElementById('sr-create-btn').textContent = '✓ Apply to my project';
    const notes = r.validation || {};
    document.getElementById('sr-notes').innerHTML = `<span class="sr-notes-ok">✓ validated in ${notes.rounds || 1} round${(notes.rounds || 1) > 1 ? 's' : ''} (guardrails + lint + smoke run) — review the JSON, then apply. The canvas updates to the new nodes.</span>`;
    seedDesignerFromSpec('sr', r.suggested_spec);
    document.getElementById('suggest-result-modal').style.display = 'flex';
    toast('AI pipeline ready — review the nodes.');
  } else {
    systemAlert('AI suggest failed: ' + (r.error || 'unknown error'));
  }
}

// ------------------------------------------------------------------ //
// live config — theme presets
// ------------------------------------------------------------------ //
const ACCENT_PRESETS = ['#00e87c', '#00bbf9', '#ff6b35', '#f15bb5', '#8ac926', '#6a4c93', '#ffca3a', '#e8e8e8'];
// ------------------------------------------------------------------ //
// UI prefs — theme application
// ------------------------------------------------------------------ //
function applyCssVars(vars) {
  Object.entries(vars || {}).forEach(([k, v]) => document.documentElement.style.setProperty(k, v));
}
async function loadPrefs() {
  try {
    const r = await api('/api/prefs');
    applyCssVars(r.css_vars);
    const density = r.prefs && r.prefs.theme && r.prefs.theme.density;
    document.body.classList.remove('density-compact', 'density-spacious');
    if (density === 'compact') document.body.classList.add('density-compact');
    if (density === 'spacious') document.body.classList.add('density-spacious');
    const sel = document.getElementById('pref-density');
    if (sel) sel.value = density || 'comfortable';
    const presets = document.getElementById('accent-presets');
    if (presets) {
      const cur = (r.prefs.theme && r.prefs.theme.accent) || '#00e87c';
      presets.innerHTML = ACCENT_PRESETS.map(c => `<button class="accent-dot ${c === cur ? 'active' : ''}" style="background:${c};" title="${c}" onclick="setPref('theme.accent', '${c}')"></button>`).join('');
    }
  } catch (e) { console.warn('prefs load failed', e); }
}
async function setPref(path, value) {
  try {
    const r = await api('/api/prefs', { method: 'PUT', body: JSON.stringify({ path, value }) });
    if (r.ok) { applyCssVars(r.css_vars); toast('Preference applied (snapshot taken).'); loadPrefs(); }
    else systemAlert(r.error || 'Pref rejected.');
  } catch (e) { systemAlert('Pref failed: ' + e.message); }
}
async function resetPrefs() {
  try {
    const r = await api('/api/prefs/reset', { method: 'POST' });
    if (r.ok) { applyCssVars(r.css_vars); toast('Back to the KAISEN standard.'); loadPrefs(); }
  } catch (e) { systemAlert('Reset failed: ' + e.message); }
}

// ------------------------------------------------------------------ //
// snapshots UI
// ------------------------------------------------------------------ //
async function takeSnapshot() {
  try {
    const r = await api('/api/snapshots', { method: 'POST', body: JSON.stringify({ project_id: activeProjectId || undefined, reason: 'manual' }) });
    if (r.ok) { toast('Snapshot taken.'); loadSnapshots(); }
  } catch (e) { systemAlert('Snapshot failed: ' + e.message); }
}
async function loadSnapshots() {
  const el = document.getElementById('snapshots-list');
  if (!el) return;
  try {
    const r = await api('/api/snapshots' + (activeProjectId ? `?project_id=${activeProjectId}` : ''));
    const snaps = (r.snapshots || []).slice(0, 12);
    el.innerHTML = snaps.length ? snaps.map(s => `
      <div class="snap-row">
        <span class="snap-time">${escapeHtml(new Date(s.created * 1000).toLocaleString())}</span>
        <span class="snap-reason" title="${escapeHtml(s.reason || s.kind)}">${escapeHtml(s.reason || s.kind)}</span>
        <button class="btn btn-sm" onclick="restoreSnapshot('${s.id}')">Restore</button>
      </div>`).join('') : '<div class="muted" style="font-size:16px;">No snapshots yet — they are taken automatically before agent/config changes.</div>';
  } catch (e) { el.innerHTML = '<div class="muted" style="font-size:16px;">Snapshot list unavailable.</div>'; }
}
async function restoreSnapshot(id) {
  try {
    const r = await api('/api/snapshots/restore', { method: 'POST', body: JSON.stringify({ id, project_id: activeProjectId || undefined }) });
    if (r.ok) { toast('Snapshot restored.'); loadSnapshots(); activeSpec = null; loadProjects(); }
    else systemAlert('Restore failed: ' + (r.error || 'unknown'));
  } catch (e) { systemAlert('Restore failed: ' + e.message); }
}
async function loadToolchains() {
  const el = document.getElementById('toolchains-list');
  if (!el) return;
  try {
    const r = await api('/api/toolchains');
    const rows = r.rows || [];
    el.innerHTML = rows.map(x => `
      <div class="snap-row">
        <span class="snap-reason" style="min-width:120px;" title="${escapeHtml(x.id)}">${escapeHtml(x.id)} <span class="muted">(${escapeHtml(x.kind)})</span></span>
        ${x.installed
          ? `<span class="snap-time ok-badge">OK — ${escapeHtml(x.binary)}</span>`
          : `<span class="snap-time miss-badge">MISSING</span><span class="muted" style="font-size:16px;flex:1;">${escapeHtml(x.hint || 'no package available')}</span>`}
      </div>`).join('');
  } catch (e) { el.innerHTML = '<div class="muted" style="font-size:16px;">Toolchain status unavailable.</div>'; }
}

// ------------------------------------------------------------------ //
// project agent console
// ------------------------------------------------------------------ //
let agentPollTimer = null;
let agentSeenTurns = 0;

function openAgentModal() {
  if (!activeSpec) return systemAlert('Open a project first (Settings → Active Project).');
  document.getElementById('agent-modal').style.display = 'flex';
  const m = document.getElementById('agent-mission');
  m.value = '';
  document.getElementById('agent-transcript').innerHTML = '<div class="console-line muted">The agent reads the project, runs the pipeline, and edits the spec with validation. Every change is snapshotted.</div>';
  agentSeenTurns = 0;
}
function closeAgentModal() {
  document.getElementById('agent-modal').style.display = 'none';
  clearInterval(agentPollTimer);
  agentPollTimer = null;
}
async function startAgent() {
  if (!activeSpec) return;
  const mission = document.getElementById('agent-mission').value.trim();
  try {
    const r = await api(`/api/projects/${activeSpec.id}/agent/start`, { method: 'POST', body: JSON.stringify({ mission }) });
    if (!r.ok) return systemAlert(r.error || 'Agent start failed.');
    agentSeenTurns = 0;
    clearInterval(agentPollTimer);
    agentPollTimer = setInterval(pollAgent, 1000);
    pollAgent();
  } catch (e) { systemAlert('Agent start failed: ' + e.message); }
}
async function pollAgent() {
  let st;
  try { st = await api('/api/agent/status'); } catch (e) { return; }
  const meta = document.getElementById('agent-meta');
  const el = document.getElementById('agent-transcript');
  meta.textContent = st.running ? `working… ${st.elapsed}s · ${(st.tokens || '').length} tok` : `done · ${st.elapsed}s`;
  const turns = st.turns || [];
  if (turns.length > agentSeenTurns) {
    const fresh = turns.slice(agentSeenTurns);
    const rows = fresh.map(t => {
      const argsS = JSON.stringify(t.args || {}).slice(0, 160);
      return `<div class="console-line"><span class="agent-tool">${escapeHtml(t.tool)}</span> ${escapeHtml(argsS)}</div>`;
    }).join('');
    el.innerHTML += rows;
    el.scrollTop = el.scrollHeight;
    agentSeenTurns = turns.length;
  }
  if (!st.running && st.summary) {
    el.innerHTML += `<div class="console-line" style="color:var(--accent);margin-top:8px;">✓ ${escapeHtml(st.summary)}</div>`;
    clearInterval(agentPollTimer);
    agentPollTimer = null;
    activeSpec = null;
    loadProjects();
    toast('Agent finished — spec reloaded.');
  }
}
async function cancelAgent() {
  try { await api('/api/agent/cancel', { method: 'POST' }); toast('Agent stopping…'); } catch (e) {}
}


function renderMetricsEditor(s) {
  const c = document.getElementById('pj-metrics');
  c.innerHTML = '';
  const tele = s.telemetry || {};
  const liveFields = tele.live_fields || [];
  for (const [key, spec] of Object.entries(s.metrics || {})) {
    const div = document.createElement('div');
    div.className = 'metric-editor';
    const isLive = !liveFields.length || liveFields.includes(key);
    div.innerHTML = `
      <div class="step-title">${escapeHtml(key)} <button class="btn btn-sm" style="border-color:var(--danger);color:var(--danger);" onclick="removeMetric('${key}')">✕</button></div>
      <div class="form-row"><label>label</label><input data-k="label" value="${escapeHtml(spec.label || key)}"></div>
      <div class="form-row"><label>unit</label><input data-k="unit" value="${escapeHtml(spec.unit || '')}"></div>
      <div class="form-row"><label>direction</label><select data-k="direction">
        <option value="higher" ${spec.direction === 'higher' ? 'selected' : ''}>higher-better</option>
        <option value="lower" ${spec.direction === 'lower' ? 'selected' : ''}>lower-better</option></select></div>
      <div class="form-row"><label>weight</label><input data-k="weight" type="number" step="0.1" value="${spec.weight != null ? spec.weight : 1}"></div>
      <div class="form-row"><label>live card in worker telemetry</label><input data-k="live" type="checkbox" ${isLive ? 'checked' : ''}></div>`;
    div.dataset.key = key;
    c.appendChild(div);
  }
}
function addMetricRow() {
  const s = activeSpec;
  s.metrics = s.metrics || {};
  let n = 1; while (s.metrics['metric' + n]) n++;
  s.metrics['metric' + n] = { label: 'Metric ' + n, unit: '', direction: 'higher', weight: 1.0 };
  renderMetricsEditor(s);
}
function removeMetric(key) {
  delete activeSpec.metrics[key];
  renderMetricsEditor(activeSpec);
}
function syncGoalFields() {
  const metric = (document.getElementById('pj-goal-metric') || {}).value || '';
  const off = !metric;
  ['pj-goal-op', 'pj-goal-value', 'pj-goal-stop', 'pj-goal-ping', 'pj-goal-telegram'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.disabled = off;
  });
}
function renderGoalEditor(s) {
  const sel = document.getElementById('pj-goal-metric');
  if (!sel) return;
  sel.innerHTML = '';
  const addOpt = (val, label) => {
    const o = document.createElement('option');
    o.value = val; o.textContent = label;
    sel.appendChild(o);
  };
  addOpt('', 'No success goal');
  Object.keys(s.metrics || {}).forEach(k => addOpt(k, k));
  ['fitness', 'generation'].forEach(k => addOpt(k, k));
  const when = s.goal && s.goal.when;
  const cur = (when && when.metric) ? String(when.metric) : '';
  if (cur && ![...sel.options].some(o => o.value === cur)) addOpt(cur, cur);
  sel.value = cur;
  const op = document.getElementById('pj-goal-op');
  if (op) op.value = (when && when.op) ? when.op : '<=';
  const val = document.getElementById('pj-goal-value');
  if (val) val.value = (when && when.value != null) ? when.value : '';
  const then = (s.goal && Array.isArray(s.goal.then) && s.goal.then.length)
    ? s.goal.then : ['stop', 'ping'];
  ['stop', 'ping', 'telegram'].forEach(a => {
    const el = document.getElementById('pj-goal-' + a);
    if (el) el.checked = then.includes(a);
  });
  syncGoalFields();
}
function collectProjectConfig() {
  const s = activeSpec;
  projectConfigError = '';
  s.name = document.getElementById('pj-name').value;
  s.description = document.getElementById('pj-desc').value;
  s.hashtags = (document.getElementById('pj-hashtags').value || '')
    .split(',').map(x => x.trim()).filter(Boolean);
  s.language = document.getElementById('pj-lang').value;
  s.artifact_name = document.getElementById('pj-artifact').value;
  s.select = s.select || {}; s.select.hysteresis = parseFloat(document.getElementById('pj-hysteresis').value || '1.0001');
  s.guardrails = s.guardrails || {}; s.guardrails.enabled = document.getElementById('pj-guardrails').checked;
  s.prompts = s.prompts || {};
  s.prompts.goal = document.getElementById('pj-goal').value;
  s.prompts.user_instructions = document.getElementById('pj-user-instructions').value;
  s.prompts.variant_mode = document.getElementById('pj-variant-mode').value;
  s.prompts.variant_n = parseInt(document.getElementById('pj-variant-n').value || '1');
  s.prompts.pinned_blocks = document.getElementById('pj-pinned').value.split(',').map(x => x.trim()).filter(Boolean);
  s.data = s.data || {}; s.data.baseline_source = document.getElementById('pj-baseline').value || null;
  s.skills = s.skills || {};
  s.skills.deepwork = s.skills.deepwork || {}; s.skills.deepwork.enabled = document.getElementById('pj-deepwork').checked;
  s.skills.lessons = s.skills.lessons || {}; s.skills.lessons.enabled = document.getElementById('pj-lessons').checked;
  const afCustom = document.getElementById('pj-autofix-custom').value.trim();
  s.skills.autofix_build = afCustom || document.getElementById('pj-autofix').checked;
  s.engine = s.engine || {};
  const wv = parseInt(document.getElementById('pj-workers').value || '');
  const mv = parseInt(document.getElementById('pj-parallel-gens').value || '');
  const num = (id) => { const v = parseInt(document.getElementById(id).value || ''); return v > 0 ? v : null; };
  s.engine.workers = wv > 0 ? wv : null;
  s.engine.parallel_gens = mv > 0 ? mv : null;
  // OPTIONAL sharing knobs — blank means "share the whole pool"
  s.engine.max_workers = num('pj-max-workers');
  s.engine.reserve_workers = num('pj-reserve-workers');
  s.engine.max_parallel = num('pj-max-parallel');
  s.engine.reserve = document.getElementById('pj-reserve').checked;
  const steps = { build: {}, verify: [], score: [] };
  pipeNodes.forEach(n => {
    if (n.stage === 'build') steps.build = n.step;
    else steps[n.stage].push(n.step);
  });
  s.steps = steps;
  const metrics = {};
  const liveFields = [];
  document.querySelectorAll('#pj-metrics .metric-editor').forEach(el => {
    const key = el.dataset.key;
    const spec = { label: key, unit: '', direction: 'higher', weight: 1 };
    el.querySelectorAll('[data-k]').forEach(inp => {
      const k = inp.dataset.k;
      if (k === 'weight') spec.weight = parseFloat(inp.value || '1');
      else if (k === 'live') { if (inp.checked) liveFields.push(key); }
      else spec[k] = inp.value;
    });
    metrics[key] = spec;
  });
  s.metrics = metrics;
  s.telemetry = { enabled: true, progress_token: 'KAISEN_PROGRESS', live_fields: liveFields };
  // Success goal: optional condition on the champion.  Keep optional
  // telegram message/attach when telegram stays enabled.
  const gmEl = document.getElementById('pj-goal-metric');
  if (gmEl) {
    const metric = gmEl.value || '';
    if (!metric) {
      s.goal = { when: null, then: [] };
    } else {
      const op = (document.getElementById('pj-goal-op') || {}).value || '<=';
      const raw = ((document.getElementById('pj-goal-value') || {}).value || '').trim();
      const value = Number(raw);
      if (raw === '' || !Number.isFinite(value)) {
        projectConfigError = 'Success goal target value must be a number.';
        return false;
      }
      let actions = ['stop', 'ping', 'telegram'].filter(a => {
        const el = document.getElementById('pj-goal-' + a);
        return el && el.checked;
      });
      if (!actions.length) actions = ['ping'];
      const prev = s.goal || {};
      const g = { when: { metric, op, value }, then: actions };
      if (actions.includes('telegram')) {
        if (prev.message) g.message = prev.message;
        if (prev.attach) g.attach = prev.attach;
      }
      s.goal = g;
    }
  }
  return true;
}

// ------------------------------------------------------------------ //
// notes — legacy operational notes: color filters, drag reorder,
// master-detail pane, inline editing, timestamped comments
// ------------------------------------------------------------------ //
let activeNoteId = null;
const activeColorFilters = new Set();
let colorFilterOrder = ['', ...NOTE_COLORS];
let dragSrcEl = null;
let colorDragSrcEl = null;

async function loadNotes() {
  try {
    const data = await api('/api/notes');
    notesData = data.notes || [];
    if (data.color_order && data.color_order.length > 0) {
      colorFilterOrder = data.color_order;
    } else {
      colorFilterOrder = ['', ...NOTE_COLORS];
    }
    renderColorFilters();
    filterNotes('');
  } catch (e) { console.error('Failed to load notes', e); }
}
function renderColorFilters() {
  const container = document.getElementById('color-filters-container');
  if (!container) return;
  container.innerHTML = '';
  const counts = {};
  colorFilterOrder.forEach(c => counts[c] = 0);
  notesData.forEach(note => {
    const matchesArchive = showArchivedNotes ? note.archived : !note.archived;
    if (matchesArchive) {
      const c = note.color || '';
      counts[c] = (counts[c] || 0) + 1;
    }
  });
  colorFilterOrder.forEach(color => {
    const chip = document.createElement('div');
    const count = counts[color] || 0;
    const hasCount = count > 0;
    chip.className = `color-filter-chip ${activeColorFilters.has(color) ? 'selected' : ''} ${color === '' ? 'no-color' : ''}`;
    chip.dataset.color = color;
    chip.draggable = true;
    chip.setAttribute('role', 'button');
    chip.tabIndex = 0;
    chip.setAttribute('aria-label', `Filter notes: ${color || 'no color'} (${count})`);
    chip.title = `Filter: ${color || 'no color'} — drag to reorder filters`;
    if (hasCount) {
      chip.style.width = 'auto';
      chip.style.height = 'auto';
      chip.style.padding = '6px 12px';
      chip.style.borderRadius = '999px';
      chip.style.display = 'inline-flex';
      chip.style.alignItems = 'center';
      chip.style.justifyContent = 'center';
      chip.style.gap = '0';
      chip.style.fontSize = '12px';
      chip.style.border = color === '' ? '1px solid var(--border2)' : 'none';
      chip.style.backgroundColor = color !== '' ? color : 'transparent';
      if (color !== '') chip.style.boxShadow = `0 2px 6px ${color}55`;
      const countSpan = document.createElement('span');
      countSpan.className = 'color-filter-count';
      countSpan.textContent = count;
      chip.appendChild(countSpan);
    } else {
      chip.style.width = '24px';
      chip.style.height = '24px';
      chip.style.padding = '0';
      chip.style.borderRadius = '50%';
      chip.style.justifyContent = 'center';

      if (color !== '') {
        chip.style.backgroundColor = color;
        chip.style.opacity = '0.4';
        chip.style.border = 'none';
      } else {
        chip.style.backgroundColor = 'transparent';
        chip.style.border = '1px dashed var(--border2)';
        chip.textContent = '';
      }
    }
    chip.addEventListener('click', (e) => {
      e.stopPropagation();
      if (activeColorFilters.has(color)) activeColorFilters.delete(color);
      else activeColorFilters.add(color);
      renderColorFilters();
      filterNotes(document.getElementById('notes-search').value);
    });
    chip.addEventListener('dragstart', (e) => {
      colorDragSrcEl = chip;
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', color);
      setTimeout(() => chip.classList.add('dragging'), 0);
    });
    chip.addEventListener('dragover', (e) => {
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
      if (chip !== colorDragSrcEl) chip.classList.add('drag-over');
    });
    chip.addEventListener('dragleave', () => chip.classList.remove('drag-over'));
    chip.addEventListener('drop', (e) => {
      e.stopPropagation();
      if (colorDragSrcEl && chip !== colorDragSrcEl) {
        const draggedColor = colorDragSrcEl.dataset.color;
        const targetColor = chip.dataset.color;
        const dragIdx = colorFilterOrder.indexOf(draggedColor);
        const targetIdx = colorFilterOrder.indexOf(targetColor);
        if (dragIdx > -1 && targetIdx > -1) {
          colorFilterOrder.splice(dragIdx, 1);
          colorFilterOrder.splice(targetIdx, 0, draggedColor);
          api('/api/notes/colors', { method: 'POST', body: JSON.stringify({ color_order: colorFilterOrder }) }).catch(console.error);
          renderColorFilters();
          filterNotes(document.getElementById('notes-search').value);
        }
      }
      chip.classList.remove('drag-over');
    });
    chip.addEventListener('dragend', () => {
      colorDragSrcEl = null;
      document.querySelectorAll('.color-filter-chip').forEach(c => {
        c.classList.remove('dragging', 'drag-over');
      });
    });
    container.appendChild(chip);
  });
}
function filterNotes(query) {
  const container = document.getElementById('notes-list');
  container.innerHTML = '';
  let filtered = notesData.filter(n => {
    const matchesSearch = (n.title || '').toLowerCase().includes(query.toLowerCase()) || (n.text || '').toLowerCase().includes(query.toLowerCase());
    const matchesArchive = showArchivedNotes ? n.archived : !n.archived;
    return matchesSearch && matchesArchive;
  });
  if (activeColorFilters.size > 0) {
    filtered = filtered.filter(n => activeColorFilters.has(n.color || ''));
  }
  const originalIndices = {};
  notesData.forEach((n, idx) => originalIndices[n.id] = idx);
  filtered.sort((a, b) => {
    const colorA = a.color || '';
    const colorB = b.color || '';
    const idxA = colorFilterOrder.indexOf(colorA);
    const idxB = colorFilterOrder.indexOf(colorB);
    if (idxA === -1 && idxB === -1) return originalIndices[a.id] - originalIndices[b.id];
    if (idxA === -1) return 1;
    if (idxB === -1) return -1;
    if (idxA !== idxB) return idxA - idxB;
    return originalIndices[a.id] - originalIndices[b.id];
  });
  if (filtered.length === 0) {
    container.innerHTML = `<div class="empty-state"><div class="pulse"></div><span>${showArchivedNotes ? 'No archived notes.' : 'No operational notes recorded.'}</span></div>`;
    const cnt0 = document.getElementById('notes-count');
    if (cnt0) cnt0.textContent = `0 of ${notesData.length} notes`;
    return;
  }
  const cnt = document.getElementById('notes-count');
  if (cnt) cnt.textContent = `${filtered.length} of ${notesData.length} notes`;
  filtered.forEach(note => {
    const el = document.createElement('div');
    el.className = `note-item ${note.archived ? 'note-archived' : ''}`;
    el.dataset.id = note.id;
    el.draggable = true;
    el.setAttribute('role', 'button');
    el.tabIndex = 0;
    el.setAttribute('aria-label', `Open note: ${note.title || 'Untitled'}`);
    if (note.color) {
      el.style.backgroundColor = note.color + '33';
      el.style.borderColor = note.color + '66';
    }
    const commentCount = note.comments?.length || 0;
    el.innerHTML = `
      <div class="note-item-header">
        <span class="note-item-title">${escapeHtml(note.title || 'Untitled')}</span>
        <div style="display:flex; align-items:center; gap:8px;">
          ${commentCount > 0 ? `<span class="note-comment-bubble">💬 ${commentCount}</span>` : ''}
          <span class="note-item-time">${formatTimestamp(note.updated_at)}</span>
        </div>
      </div>
      <div class="note-item-preview">${escapeHtml(note.text || '')}</div>
    `;
    el.addEventListener('click', (e) => { if (dragSrcEl) return; openNoteDetail(note.id); });
    el.addEventListener('dragstart', handleDragStart);
    el.addEventListener('dragover', handleDragOver);
    el.addEventListener('dragenter', handleDragEnter);
    el.addEventListener('dragleave', handleDragLeave);
    el.addEventListener('drop', handleDrop);
    el.addEventListener('dragend', handleDragEnd);
    container.appendChild(el);
  });
}
function handleDragStart(e) {
  dragSrcEl = this;
  e.dataTransfer.effectAllowed = 'move';
  e.dataTransfer.setData('text/plain', this.dataset.id);
  this.classList.add('dragging');
  setTimeout(() => this.style.opacity = '0.5', 0);
}
function handleDragOver(e) {
  if (e.preventDefault) e.preventDefault();
  e.dataTransfer.dropEffect = 'move';
  return false;
}
function handleDragEnter(e) { if (this !== dragSrcEl) { this.classList.add('drag-over'); } }
function handleDragLeave(e) { this.classList.remove('drag-over'); }
function handleDrop(e) {
  if (e.stopPropagation) e.stopPropagation();
  if (dragSrcEl !== this) {
    const draggedId = dragSrcEl.dataset.id;
    const targetId = this.dataset.id;
    const draggedIdx = notesData.findIndex(n => n.id === draggedId);
    const targetIdx = notesData.findIndex(n => n.id === targetId);
    if (draggedIdx > -1 && targetIdx > -1) {
      const [moved] = notesData.splice(draggedIdx, 1);
      notesData.splice(targetIdx, 0, moved);
      api('/api/notes/reorder', { method: 'POST', body: JSON.stringify({ order: notesData.map(n => n.id) }) }).catch(console.error);
      filterNotes(document.getElementById('notes-search').value);
    }
  }
  return false;
}
function handleDragEnd(e) {
  dragSrcEl = null;
  document.querySelectorAll('.note-item').forEach(item => { item.classList.remove('dragging', 'drag-over'); item.style.opacity = ''; });
}
function openNoteDetail(id) {
  activeNoteId = id;
  const note = notesData.find(n => n.id === id);
  if (!note) return;
  document.getElementById('notes-list').style.display = 'none';
  document.getElementById('note-detail').style.display = 'flex';
  document.querySelector('#view-notes .view-toolbar').style.display = 'none';
  document.getElementById('note-detail-title-display').textContent = note.title || 'Untitled';
  document.getElementById('note-detail-title-editor').value = note.title || '';
  document.getElementById('note-detail-display').textContent = note.text || '';
  document.getElementById('note-detail-editor').value = note.text || '';
  document.getElementById('note-detail-last-edited').textContent = `Last edited: ${formatTimestamp(note.updated_at)}`;
  renderColorPicker(note.color);
  renderComments(note.comments || []);
  document.getElementById('note-detail-display').style.display = 'block';
  document.getElementById('note-detail-editor').style.display = 'none';
  document.getElementById('note-detail-title-display').style.display = 'block';
  document.getElementById('note-detail-title-editor').style.display = 'none';
  document.getElementById('note-edit-btn').style.display = 'inline-flex';
  document.getElementById('note-save-btn').style.display = 'none';
  document.getElementById('note-cancel-edit-btn').style.display = 'none';
  document.getElementById('note-color-picker').style.display = 'flex';
  document.getElementById('note-archive-btn').textContent = note.archived ? 'Restore' : 'Archive';
}
function closeNoteDetail() {
  activeNoteId = null;
  document.getElementById('notes-list').style.display = 'flex';
  document.getElementById('note-detail').style.display = 'none';
  document.querySelector('#view-notes .view-toolbar').style.display = '';
  filterNotes(document.getElementById('notes-search').value);
}
function renderColorPicker(activeColor) {
  const picker = document.getElementById('note-color-picker');
  picker.innerHTML = '';
  const defBtn = document.createElement('button');
  defBtn.className = `color-btn default ${!activeColor ? 'active' : ''}`;
  defBtn.setAttribute('aria-label', 'No color');
  defBtn.title = 'No color';
  defBtn.onclick = () => changeNoteColor('');
  picker.appendChild(defBtn);
  NOTE_COLORS.forEach(color => {
    const btn = document.createElement('button');
    btn.className = `color-btn ${color === activeColor ? 'active' : ''}`;
    btn.style.backgroundColor = color;
    btn.setAttribute('aria-label', `Color ${color}`);
    btn.title = color;
    btn.onclick = () => changeNoteColor(color);
    picker.appendChild(btn);
  });
}
async function changeNoteColor(color) {
  if (!activeNoteId) return;
  const note = notesData.find(n => n.id === activeNoteId);
  if (!note) return;
  note.color = color;
  renderColorPicker(color);
  try { await api(`/api/notes/${activeNoteId}`, { method: 'PUT', body: JSON.stringify({ color }) }); }
  catch (e) { console.error('Failed to update color', e); }
}
function renderComments(comments) {
  const container = document.getElementById('note-comments-list');
  container.innerHTML = '';
  if (!comments || comments.length === 0) {
    container.innerHTML = '<div class="note-comment-empty">No comments yet.</div>';
    return;
  }
  comments.forEach(comment => {
    const div = document.createElement('div');
    div.className = 'note-comment';
    div.innerHTML = `
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:4px;">
        <span class="note-comment-time">${formatTimestamp(comment.timestamp)}</span>
        <button class="btn btn-sm btn-danger" style="padding:2px 6px; font-size:16px;" title="Delete Comment">✕</button>
      </div>
      <div class="note-comment-text">${escapeHtml(comment.text)}</div>
    `;
    const deleteBtn = div.querySelector('.btn-danger');
    deleteBtn.onclick = (e) => {
      e.stopPropagation();
      systemConfirm('Purge this comment record?', () => deleteComment(activeNoteId, comment.text, comment.timestamp));
    };
    container.appendChild(div);
  });
  container.scrollTop = container.scrollHeight;
}
async function addComment() {
  if (!activeNoteId) return;
  const input = document.getElementById('note-comment-input');
  const text = input.value.trim();
  if (!text) return;
  try {
    const updatedNote = await api(`/api/notes/${activeNoteId}/comment`, {
      method: 'POST',
      body: JSON.stringify({ text })
    });
    const note = notesData.find(n => n.id === activeNoteId);
    if (note) {
      note.comments = updatedNote.comments || [];
      note.updated_at = updatedNote.updated_at;
      renderComments(note.comments);
    }
    input.value = '';
  } catch (e) { console.error('Failed to add comment', e); }
}
async function deleteComment(noteId, text, timestamp) {
  if (!noteId) return;
  try {
    const data = await api(`/api/notes/${noteId}/comment/delete`, {
      method: 'POST',
      body: JSON.stringify({ text, timestamp })
    });
    if (data.ok) {
      const note = notesData.find(n => n.id === noteId);
      if (note) {
        note.comments = note.comments.filter(c => !(c.text === text && c.timestamp === timestamp));
        renderComments(note.comments);
      }
    } else {
      systemAlert('Deletion failed: ' + (data.error || 'Unknown error'));
    }
  } catch (e) { console.error('Comment deletion transmission failed', e); }
}
function toggleEditNote() {
  document.getElementById('note-detail-display').style.display = 'none';
  document.getElementById('note-detail-editor').style.display = 'block';
  document.getElementById('note-detail-title-display').style.display = 'none';
  document.getElementById('note-detail-title-editor').style.display = 'block';
  document.getElementById('note-edit-btn').style.display = 'none';
  document.getElementById('note-save-btn').style.display = 'inline-flex';
  document.getElementById('note-cancel-edit-btn').style.display = 'inline-flex';
  document.getElementById('note-color-picker').style.display = 'none';
  document.getElementById('note-detail-editor').focus();
}
function cancelEditNote() {
  const note = notesData.find(n => n.id === activeNoteId);
  document.getElementById('note-detail-editor').value = note ? note.text || '' : '';
  document.getElementById('note-detail-title-editor').value = note ? note.title || '' : '';
  document.getElementById('note-detail-display').style.display = 'block';
  document.getElementById('note-detail-editor').style.display = 'none';
  document.getElementById('note-detail-title-display').style.display = 'block';
  document.getElementById('note-detail-title-editor').style.display = 'none';
  document.getElementById('note-edit-btn').style.display = 'inline-flex';
  document.getElementById('note-save-btn').style.display = 'none';
  document.getElementById('note-cancel-edit-btn').style.display = 'none';
  document.getElementById('note-color-picker').style.display = 'flex';
}
async function saveNoteDetail() {
  if (!activeNoteId) return;
  const newTitle = document.getElementById('note-detail-title-editor').value;
  const newText = document.getElementById('note-detail-editor').value;
  const note = notesData.find(n => n.id === activeNoteId);
  if (!note) return;
  const similarityData = await api('/api/notes/check-similarity', {
    method: 'POST',
    body: JSON.stringify({ text: newText, exclude_id: activeNoteId })
  });
  if (similarityData.similar_notes && similarityData.similar_notes.length > 0) {
    const similarTitles = similarityData.similar_notes.map(n => n.title || 'Untitled').join(', ');
    const confirmed = await new Promise(resolve => {
      systemConfirm(`Warning: This note is highly similar to existing note(s): ${similarTitles}. Save anyway?`, resolve);
    });
    if (!confirmed) return;
  }
  note.title = newTitle;
  note.text = newText;
  document.getElementById('note-detail-title-display').textContent = newTitle || 'Untitled';
  document.getElementById('note-detail-display').textContent = newText;
  try {
    await api(`/api/notes/${activeNoteId}`, { method: 'PUT', body: JSON.stringify({ title: newTitle, text: newText }) });
    cancelEditNote();
  } catch (e) { console.error('Failed to save note', e); }
}
async function deleteNote() {
  if (!activeNoteId) return;
  systemConfirm('Permanently delete this operational note?', async () => {
    try {
      await api(`/api/notes/${activeNoteId}`, { method: 'DELETE' });
      notesData = notesData.filter(n => n.id !== activeNoteId);
      closeNoteDetail();
    } catch (e) { console.error('Failed to delete note', e); }
  });
}
async function toggleArchiveNote() {
  if (!activeNoteId) return;
  const note = notesData.find(n => n.id === activeNoteId);
  if (!note) return;
  const newArchiveStatus = !note.archived;
  try {
    await api(`/api/notes/${activeNoteId}/archive`, {
      method: 'POST',
      body: JSON.stringify({ archived: newArchiveStatus })
    });
    note.archived = newArchiveStatus;
    note.updated_at = Date.now() / 1000;
    document.getElementById('note-archive-btn').textContent = newArchiveStatus ? 'Restore' : 'Archive';
    filterNotes(document.getElementById('notes-search').value);
  } catch (e) { console.error('Failed to archive note', e); }
}
function openNoteModal() {
  document.getElementById('modal-title').textContent = 'New Note';
  document.getElementById('modal-note-title').value = '';
  document.getElementById('modal-textarea').value = '';
  renderModalColorPicker('');
  document.getElementById('note-modal').style.display = 'flex';
}
function closeNoteModal() { document.getElementById('note-modal').style.display = 'none'; }
function renderModalColorPicker(activeColor) {
  const picker = document.getElementById('modal-color-picker');
  picker.innerHTML = '';
  const defBtn = document.createElement('button');
  defBtn.className = `color-btn default ${!activeColor ? 'active' : ''}`;
  defBtn.setAttribute('aria-label', 'No color');
  defBtn.title = 'No color';
  defBtn.onclick = () => {
    picker.querySelectorAll('.color-btn').forEach(b => b.classList.remove('active'));
    defBtn.classList.add('active');
    document.getElementById('modal-note-color').value = '';
  };
  picker.appendChild(defBtn);
  NOTE_COLORS.forEach(color => {
    const btn = document.createElement('button');
    btn.className = `color-btn ${color === activeColor ? 'active' : ''}`;
    btn.style.backgroundColor = color;
    btn.setAttribute('aria-label', `Color ${color}`);
    btn.title = color;
    btn.onclick = () => {
      picker.querySelectorAll('.color-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      document.getElementById('modal-note-color').value = color;
    };
    picker.appendChild(btn);
  });
}
async function saveNoteFromModal() {
  const title = document.getElementById('modal-note-title').value.trim();
  const text = document.getElementById('modal-textarea').value.trim();
  const color = document.getElementById('modal-note-color').value;
  const similarityData = await api('/api/notes/check-similarity', {
    method: 'POST',
    body: JSON.stringify({ text })
  });
  if (similarityData.similar_notes && similarityData.similar_notes.length > 0) {
    const similarTitles = similarityData.similar_notes.map(n => n.title || 'Untitled').join(', ');
    const confirmed = await new Promise(resolve => {
      systemConfirm(`Warning: This note is highly similar to existing note(s): ${similarTitles}. Create anyway?`, resolve);
    });
    if (!confirmed) return;
  }
  try {
    await api('/api/notes', { method: 'POST', body: JSON.stringify({ title, text, color }) });
    closeNoteModal();
    loadNotes();
  } catch (e) { console.error('Failed to create note', e); }
}

// ------------------------------------------------------------------ //
// custom code / misc
// ------------------------------------------------------------------ //
function openCustomCodeModal() {
  document.getElementById('custom-code-modal').style.display = 'flex';
  document.getElementById('custom-code-input').value = '';
  document.getElementById('custom-code-input').focus();
}
function closeCustomCodeModal() { document.getElementById('custom-code-modal').style.display = 'none'; }
async function submitCustomCode() {
  const code = document.getElementById('custom-code-input').value.trim();
  if (!code) return systemAlert('Code payload cannot be empty.');
  const btn = document.querySelector('#custom-code-modal .btn-primary');
  const origText = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Transmitting...';
  try {
    const body = { code };
    const langEl = document.getElementById('cc-lang');
    if (langEl && langEl.value) body.language = langEl.value;
    const data = await api('/api/queue/custom_code', { method: 'POST', body: JSON.stringify(body) });
    if (data.ok) { systemAlert(`Code queued successfully. Generation: ${data.generation}`); closeCustomCodeModal(); }
    else systemAlert(`Queue failed: ${data.error}`);
  } catch (e) { systemAlert('Network error during transmission.'); }
  finally { btn.disabled = false; btn.textContent = origText; }
}

// ------------------------------------------------------------------ //
// global interaction: Esc closes, overlay click closes, keyboard acts
// ------------------------------------------------------------------ //
function topOpenModal() {
  return [...document.querySelectorAll('.modal-overlay')]
    .reverse().find(m => m.style.display === 'flex');
}
function dismissModal(m) {
  if (!m) return;
  m.style.display = 'none';
  if (m.id === 'live-output-modal') closeLiveModal();
  if (m.id === 'logs-modal') closeLogsModal();
  if (m.id === 'onboarding-modal') closeOnboarding();
}
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    closeRowMenu();
    const m = topOpenModal();
    if (m) { dismissModal(m); return; }
    if (currentView === 'config') { closeSettingsBar(); return; }
    const expand = document.getElementById('status-expand');
    if (expand && expand.style.display === 'flex') toggleStatusExpand();
  }
});
document.addEventListener('click', (e) => {
  closeRowMenu();
  if (e.target && e.target.classList && e.target.classList.contains('modal-overlay')) {
    dismissModal(e.target);
  }
});
// Enter/Space activates any keyboard-focusable role=button (nav, tabs,
// LLM rows, color filters, worker tabs).
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Enter' && e.key !== ' ') return;
  const el = e.target;
  if (!el || !el.getAttribute) return;
  const role = el.getAttribute('role');
  if (role === 'button' || role === 'tab' || el.classList.contains('tab') || el.classList.contains('llm-row') || el.classList.contains('color-btn') || el.classList.contains('color-filter-chip') || el.classList.contains('note-item')) {
    e.preventDefault();
    el.click();
  }
});
// ------------------------------------------------------------------ //
// toast — lightweight non-blocking feedback
// ------------------------------------------------------------------ //
function toast(message) {
  let t = document.getElementById('toast-host');
  if (!t) {
    t = document.createElement('div');
    t.id = 'toast-host';
    t.setAttribute('aria-live', 'polite');
    document.body.appendChild(t);
  }
  const el = document.createElement('div');
  el.className = 'toast';
  el.textContent = message;
  t.appendChild(el);
  setTimeout(() => el.remove(), 2600);
}

// ------------------------------------------------------------------ //
// logs (status pill)
// ------------------------------------------------------------------ //
function openLogsModal() {
  document.getElementById('logs-modal').style.display = 'flex';
  if (logsPollInterval) clearInterval(logsPollInterval);
  logsPollInterval = setInterval(fetchLogsModal, 1000);
  fetchLogsModal();
}
function closeLogsModal() {
  document.getElementById('logs-modal').style.display = 'none';
  if (logsPollInterval) clearInterval(logsPollInterval);
}
async function fetchLogsModal() {
  try {
    const data = await api('/api/debug/logs');
    const container = document.getElementById('logs-modal-content');
    const logs = data.logs || [];
    if (!logs.length) container.innerHTML = '<div class="console-line" style="color:var(--muted);">[SYSTEM] No logs captured yet.</div>';
    else container.innerHTML = logs.map(l => `<div class="console-line">${escapeHtml(l)}</div>`).join('');
  } catch (e) { console.warn('Logs poll failed', e); }
}

// ------------------------------------------------------------------ //
// init
// ------------------------------------------------------------------ //

document.getElementById('btn-logs').onclick = (e) => { e.stopPropagation(); openLogsModal(); };
document.getElementById('sp-file-program').addEventListener('change', () => attachFile('sp-file-program', 'spProgramFile', 'sp-program-chip'));
document.getElementById('sp-file-data').addEventListener('change', () => attachFile('sp-file-data', 'spDataFile', 'sp-data-chip'));
fillLangSelect(document.getElementById('pj-lang'));
fillLangSelect(document.getElementById('np-lang'));
fillLangSelect(document.getElementById('sp-lang'), true);
fillLangSelect(document.getElementById('cc-lang'));

loadPrefs();

setInterval(fetchState, 1000);
fetchState();   // fill the chip with the REAL value right away, not after 1s
setInterval(updateStatusPill, 1000);
setInterval(loadActive, 3000);
setInterval(syncActiveWorkspaceLive, 2000);
window.addEventListener('focus', syncActiveWorkspaceLive);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) syncActiveWorkspaceLive();
});

loadProjects();
loadSets();      // restore the persisted workspace (docs/SETS.md)
loadActive();
startIterationPolling();
updateStatusPill();
maybeShowOnboarding();
