/* Live Event & Automation Inspector frontend */

const MAX_CLIENT_EVENTS = 600;
const STATE_POLL_MS = 3000;
const FALLBACK_POLL_MS = 1500;
const SSE_RETRY_MS = 15000;

function getOrCreateClientId() {
    try {
        let cid = sessionStorage.getItem('huemix_inspector_client_id');
        if (!cid) {
            cid = (window.crypto && crypto.randomUUID)
                ? crypto.randomUUID().replace(/-/g, '').slice(0, 16)
                : Math.random().toString(36).slice(2) + Date.now().toString(36);
            sessionStorage.setItem('huemix_inspector_client_id', cid);
        }
        return cid;
    } catch {
        return Math.random().toString(36).slice(2) + Date.now().toString(36);
    }
}

const state = {
    clientId: getOrCreateClientId(),
    disconnectSent: false,
    events: [],          // oldest -> newest
    pausedQueue: [],
    latestId: 0,
    paused: false,
    showRaw: false,
    viewMode: 'traces',  // 'traces' | 'timeline'
    category: 'all',
    expandedIds: new Set(),
    expandedTraces: new Set(),
    eventSource: null,
    pollTimer: null,
    sseRetryTimer: null,
    stateTimer: null,
    countdownTimer: null,
    connectionMode: 'connecting', // 'sse' | 'polling' | 'paused' | 'connecting'
    liveState: {
        motion_timers: [],
        door_timers: [],
        manual_off_cooldowns: [],
        button_cycles: [],
        preview_lightstrips: [],
        automation_running: false,
    },
    stats: null,
};

const CATEGORY_META = {
    device:     { label: 'Device',     icon: 'fa-broadcast-tower', badge: 'bg-blue-100 text-blue-800 border-blue-200' },
    automation: { label: 'Automation', icon: 'fa-cogs',            badge: 'bg-purple-100 text-purple-800 border-purple-200' },
    hue:        { label: 'Hue',        icon: 'fa-lightbulb',       badge: 'bg-amber-100 text-amber-800 border-amber-200' },
    lightstrip: { label: 'Lightstrip', icon: 'fa-palette',         badge: 'bg-pink-100 text-pink-800 border-pink-200' },
    security:   { label: 'Security',   icon: 'fa-shield-alt',      badge: 'bg-red-100 text-red-800 border-red-200' },
    system:     { label: 'System',     icon: 'fa-server',          badge: 'bg-gray-100 text-gray-700 border-gray-200' },
    plugin:     { label: 'Plugin',     icon: 'fa-puzzle-piece',    badge: 'bg-indigo-100 text-indigo-800 border-indigo-200' },
};

const OUTCOME_META = {
    executed: { label: 'Executed', badge: 'bg-emerald-100 text-emerald-800', border: 'border-l-emerald-500' },
    skipped:  { label: 'Skipped',  badge: 'bg-amber-100 text-amber-800',     border: 'border-l-amber-400' },
    warning:  { label: 'Warning',  badge: 'bg-orange-100 text-orange-800',   border: 'border-l-orange-500' },
    error:    { label: 'Error',    badge: 'bg-red-100 text-red-800',         border: 'border-l-red-500' },
    info:     { label: 'Info',     badge: 'bg-slate-100 text-slate-700',     border: 'border-l-slate-300' },
};

function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function formatTime(isoStr) {
    if (!isoStr) return '';
    try {
        const d = new Date(isoStr);
        const hh = String(d.getHours()).padStart(2, '0');
        const mm = String(d.getMinutes()).padStart(2, '0');
        const ss = String(d.getSeconds()).padStart(2, '0');
        const ms = String(d.getMilliseconds()).padStart(3, '0');
        return `${hh}:${mm}:${ss}.${ms}`;
    } catch {
        return isoStr;
    }
}

function formatSeconds(sec) {
    if (sec === null || sec === undefined) return '--';
    const s = Math.max(0, Math.ceil(sec));
    if (s >= 60) {
        const m = Math.floor(s / 60);
        const r = s % 60;
        return `${m}m ${String(r).padStart(2, '0')}s`;
    }
    return `${s}s`;
}

function updateConnectionBadge(mode) {
    state.connectionMode = mode;
    const badge = document.getElementById('connection-badge');
    const dot = document.getElementById('connection-dot');
    const label = document.getElementById('connection-label');
    if (!badge || !dot || !label) return;

    if (state.paused) {
        badge.className = 'inline-flex items-center gap-2 px-3 py-1 rounded-full text-xs font-semibold bg-amber-50 text-amber-800 border border-amber-200';
        dot.className = 'w-2 h-2 rounded-full bg-amber-500';
        label.textContent = 'Paused';
        return;
    }

    if (mode === 'sse') {
        badge.className = 'inline-flex items-center gap-2 px-3 py-1 rounded-full text-xs font-semibold bg-emerald-50 text-emerald-800 border border-emerald-200';
        dot.className = 'w-2 h-2 rounded-full bg-emerald-500 inspector-pulse';
        label.textContent = 'Live (SSE)';
    } else if (mode === 'polling') {
        badge.className = 'inline-flex items-center gap-2 px-3 py-1 rounded-full text-xs font-semibold bg-blue-50 text-blue-800 border border-blue-200';
        dot.className = 'w-2 h-2 rounded-full bg-blue-500 inspector-pulse';
        label.textContent = 'Live (Polling)';
    } else {
        badge.className = 'inline-flex items-center gap-2 px-3 py-1 rounded-full text-xs font-semibold bg-gray-100 text-gray-700 border border-gray-200';
        dot.className = 'w-2 h-2 rounded-full bg-gray-400';
        label.textContent = 'Connecting...';
    }
}

function ingestEvent(ev) {
    if (!ev || typeof ev.id !== 'number') return;
    if (ev.id <= state.latestId && state.events.some(e => e.id === ev.id)) return;
    if (ev.id > state.latestId) state.latestId = ev.id;

    if (state.paused) {
        state.pausedQueue.push(ev);
        if (state.pausedQueue.length > MAX_CLIENT_EVENTS) {
            state.pausedQueue.shift();
        }
        updatePausedBanner();
        return;
    }

    state.events.push(ev);
    if (state.events.length > MAX_CLIENT_EVENTS) {
        state.events.shift();
    }
    updateStatsFromLocal();
    renderEvents();
}

function updatePausedBanner() {
    const banner = document.getElementById('paused-banner');
    const countEl = document.getElementById('paused-queued-count');
    if (!banner || !countEl) return;
    if (state.paused) {
        banner.classList.remove('hidden');
        countEl.textContent = String(state.pausedQueue.length);
    } else {
        banner.classList.add('hidden');
    }
}

function updateStatsFromLocal() {
    let executed = 0;
    let skipped = 0;
    let issues = 0;
    for (const ev of state.events) {
        if (ev.outcome === 'executed') executed++;
        else if (ev.outcome === 'skipped') skipped++;
        else if (ev.outcome === 'warning' || ev.outcome === 'error') issues++;
    }
    const bufferedEl = document.getElementById('stat-buffered');
    const totalEl = document.getElementById('stat-total');
    const execEl = document.getElementById('stat-executed');
    const skipEl = document.getElementById('stat-skipped');
    const issueEl = document.getElementById('stat-issues');

    if (bufferedEl) bufferedEl.textContent = String(state.events.length);
    if (totalEl && state.stats) totalEl.textContent = `${state.stats.total_emitted} total`;
    if (execEl) execEl.textContent = String(executed);
    if (skipEl) skipEl.textContent = String(skipped);
    if (issueEl) issueEl.textContent = String(issues);
}

function renderActiveState() {
    const ls = state.liveState || {};
    const body = document.getElementById('active-state-body');
    const emptyHint = document.getElementById('active-state-empty-hint');
    const enginePill = document.getElementById('automation-engine-pill');
    const timersStat = document.getElementById('stat-timers');

    if (enginePill) {
        if (ls.automation_running) {
            enginePill.className = 'px-2 py-0.5 rounded-full text-xs font-semibold bg-emerald-100 text-emerald-800';
            enginePill.textContent = 'Engine Running';
        } else {
            enginePill.className = 'px-2 py-0.5 rounded-full text-xs font-semibold bg-amber-100 text-amber-800';
            enginePill.textContent = 'Engine Idle';
        }
    }

    const nowMs = Date.now();
    const cards = [];

    for (const t of (ls.motion_timers || [])) {
        const rem = t.expires_at_ms ? Math.max(0, (t.expires_at_ms - nowMs) / 1000) : t.remaining_seconds;
        cards.push(`
            <div class="rounded-xl border border-teal-200 bg-teal-50/50 p-3 flex items-center justify-between gap-3">
                <div class="min-w-0">
                    <div class="text-xs font-bold text-teal-800 uppercase tracking-wide flex items-center gap-1.5">
                        <i class="fas fa-running"></i> Motion Timer
                    </div>
                    <div class="text-sm font-semibold text-gray-900 truncate mt-0.5">${escapeHtml(t.target_name || t.target_id)}</div>
                    <div class="text-xs text-gray-600 truncate">${escapeHtml(t.sensor_name || t.sensor_mac)} → ${escapeHtml(t.after_action)}</div>
                </div>
                <div class="text-right shrink-0">
                    <div class="text-lg font-mono font-bold text-teal-700">${formatSeconds(rem)}</div>
                    <div class="text-[11px] text-gray-500">remaining</div>
                </div>
            </div>
        `);
    }

    for (const t of (ls.door_timers || [])) {
        const rem = t.expires_at_ms ? Math.max(0, (t.expires_at_ms - nowMs) / 1000) : t.remaining_seconds;
        cards.push(`
            <div class="rounded-xl border border-red-200 bg-red-50/50 p-3 flex items-center justify-between gap-3">
                <div class="min-w-0">
                    <div class="text-xs font-bold text-red-800 uppercase tracking-wide flex items-center gap-1.5">
                        <i class="fas fa-door-closed"></i> Door Close Timer
                    </div>
                    <div class="text-sm font-semibold text-gray-900 truncate mt-0.5">${escapeHtml(t.target_name || t.target_id)}</div>
                    <div class="text-xs text-gray-600 truncate">${escapeHtml(t.sensor_mac)} → ${escapeHtml(t.action)}</div>
                </div>
                <div class="text-right shrink-0">
                    <div class="text-lg font-mono font-bold text-red-700">${formatSeconds(rem)}</div>
                    <div class="text-[11px] text-gray-500">remaining</div>
                </div>
            </div>
        `);
    }

    for (const c of (ls.manual_off_cooldowns || [])) {
        const rem = c.expires_at_ms ? Math.max(0, (c.expires_at_ms - nowMs) / 1000) : c.remaining_seconds;
        if (rem <= 0) continue;
        cards.push(`
            <div class="rounded-xl border border-amber-200 bg-amber-50/60 p-3 flex items-center justify-between gap-3">
                <div class="min-w-0">
                    <div class="text-xs font-bold text-amber-800 uppercase tracking-wide flex items-center gap-1.5">
                        <i class="fas fa-hand-paper"></i> Manual-Off Cooldown
                    </div>
                    <div class="text-sm font-semibold text-gray-900 truncate mt-0.5">${escapeHtml(c.group_name || c.group_id)}</div>
                    <div class="text-xs text-gray-600">Suppressing motion triggers</div>
                </div>
                <div class="text-right shrink-0">
                    <div class="text-lg font-mono font-bold text-amber-700">${formatSeconds(rem)}</div>
                    <div class="text-[11px] text-gray-500">left</div>
                </div>
            </div>
        `);
    }

    for (const b of (ls.button_cycles || [])) {
        const rem = b.expires_at_ms ? Math.max(0, (b.expires_at_ms - nowMs) / 1000) : b.remaining_seconds;
        if (rem <= 0) continue;
        cards.push(`
            <div class="rounded-xl border border-indigo-200 bg-indigo-50/50 p-3 flex items-center justify-between gap-3">
                <div class="min-w-0">
                    <div class="text-xs font-bold text-indigo-800 uppercase tracking-wide flex items-center gap-1.5">
                        <i class="fas fa-sync"></i> Scene Cycle Window
                    </div>
                    <div class="text-sm font-semibold text-gray-900 truncate mt-0.5">${escapeHtml(b.button_mac)}</div>
                    <div class="text-xs text-gray-600">Scene index #${escapeHtml(b.scene_index)}</div>
                </div>
                <div class="text-right shrink-0">
                    <div class="text-lg font-mono font-bold text-indigo-700">${formatSeconds(rem)}</div>
                    <div class="text-[11px] text-gray-500">left</div>
                </div>
            </div>
        `);
    }

    for (const mac of (ls.preview_lightstrips || [])) {
        cards.push(`
            <div class="rounded-xl border border-pink-200 bg-pink-50/50 p-3 flex items-center justify-between gap-3">
                <div class="min-w-0">
                    <div class="text-xs font-bold text-pink-800 uppercase tracking-wide flex items-center gap-1.5">
                        <i class="fas fa-eye"></i> Preview Mode Lock
                    </div>
                    <div class="text-sm font-semibold text-gray-900 truncate mt-0.5">${escapeHtml(mac)}</div>
                    <div class="text-xs text-gray-600">Auto scene sync paused</div>
                </div>
                <span class="px-2 py-1 rounded-full text-xs font-semibold bg-pink-100 text-pink-800">Locked</span>
            </div>
        `);
    }

    if (timersStat) timersStat.textContent = String(cards.length);

    if (cards.length === 0) {
        if (body) body.classList.add('hidden');
        if (emptyHint) emptyHint.classList.remove('hidden');
    } else {
        if (emptyHint) emptyHint.classList.add('hidden');
        if (body) {
            body.classList.remove('hidden');
            body.innerHTML = cards.join('');
        }
    }
}

function matchesFilters(ev) {
    if (state.category !== 'all' && ev.category !== state.category) return false;
    const outcomeSel = document.getElementById('outcome-filter')?.value || 'all';
    if (outcomeSel !== 'all') {
        if (outcomeSel === 'issues') {
            if (ev.outcome !== 'warning' && ev.outcome !== 'error') return false;
        } else if (ev.outcome !== outcomeSel) {
            return false;
        }
    }
    const q = (document.getElementById('search-input')?.value || '').trim().toLowerCase();
    if (q) {
        const hay = [
            ev.summary,
            ev.device_name,
            ev.device_mac,
            ev.target_name,
            ev.reason,
            ev.event_type,
            ev.trace_id,
            ev.gateway,
        ].filter(Boolean).join(' ').toLowerCase();
        if (!hay.includes(q)) return false;
    }
    return true;
}

function renderMetricPills(ev) {
    const pills = [];
    if (ev.protocol) {
        const cls = ev.protocol === 'v2'
            ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
            : 'bg-gray-100 text-gray-600 border-gray-200';
        pills.push(`<span class="px-1.5 py-0.5 rounded text-[11px] font-semibold border ${cls}">${escapeHtml(ev.protocol.toUpperCase())}</span>`);
    }
    if (ev.gateway) {
        pills.push(`<span class="px-1.5 py-0.5 rounded text-[11px] bg-gray-100 text-gray-600"><i class="fas fa-server mr-1"></i>${escapeHtml(ev.gateway)}</span>`);
    }
    const m = ev.metrics || {};
    if (m.rssi !== undefined && m.rssi !== null) {
        pills.push(`<span class="px-1.5 py-0.5 rounded text-[11px] bg-cyan-50 text-cyan-700">${escapeHtml(m.rssi)} dBm</span>`);
    }
    if (m.battery_mv !== undefined && m.battery_mv !== null) {
        pills.push(`<span class="px-1.5 py-0.5 rounded text-[11px] bg-lime-50 text-lime-700">${escapeHtml(m.battery_mv)} mV</span>`);
    }
    if (m.light_level !== undefined && m.light_level !== null) {
        pills.push(`<span class="px-1.5 py-0.5 rounded text-[11px] bg-yellow-50 text-yellow-700"><i class="fas fa-sun mr-1"></i>${escapeHtml(m.light_level)}</span>`);
    }
    if (m.latency_ms !== undefined && m.latency_ms !== null) {
        pills.push(`<span class="px-1.5 py-0.5 rounded text-[11px] bg-amber-50 text-amber-800 font-mono">${escapeHtml(m.latency_ms)} ms</span>`);
    }
    if (ev.details && Array.isArray(ev.details.colors) && ev.details.colors.length > 0) {
        const dots = ev.details.colors.map(hex => `<span class="color-swatch-dot" style="background:${escapeHtml(hex)}" title="${escapeHtml(hex)}"></span>`).join('');
        pills.push(`<span class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-gray-50 border border-gray-200">${dots}</span>`);
    }
    return pills.join('');
}

function renderEventDetailsDrawer(ev) {
    const rows = [];
    if (ev.reason) {
        rows.push(`<div class="text-xs text-amber-900 bg-amber-50 border border-amber-200 rounded-lg px-3 py-2 mb-2"><strong>Reason:</strong> ${escapeHtml(ev.reason)}</div>`);
    }
    const metaPairs = [
        ['Event Type', ev.event_type],
        ['Trace ID', ev.trace_id],
        ['Device', ev.device_name ? `${ev.device_name} (${ev.device_mac || ''})` : ev.device_mac],
        ['Target', ev.target_name ? `${ev.target_name} (${ev.target_type || 'room'})` : ev.target_id],
        ['Gateway', ev.gateway],
        ['Protocol', ev.protocol],
    ].filter(([, v]) => v);

    if (metaPairs.length) {
        rows.push(`
            <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2 text-xs mb-2">
                ${metaPairs.map(([k, v]) => `
                    <div class="bg-gray-50 rounded-lg px-2.5 py-1.5 border border-gray-100">
                        <span class="text-gray-500 font-medium">${escapeHtml(k)}:</span>
                        <span class="text-gray-800 font-mono ml-1 break-all">${escapeHtml(v)}</span>
                    </div>
                `).join('')}
            </div>
        `);
    }

    if (state.showRaw || (ev.details && Object.keys(ev.details).length > 0)) {
        const rawObj = state.showRaw ? ev : ev.details;
        rows.push(`
            <pre class="inspector-json-pre text-[11px] bg-slate-900 text-slate-100 rounded-lg p-3">${escapeHtml(JSON.stringify(rawObj, null, 2))}</pre>
        `);
    }
    return rows.join('');
}

function renderSingleEventRow(ev, isChild = false) {
    const cat = CATEGORY_META[ev.category] || CATEGORY_META.system;
    const out = OUTCOME_META[ev.outcome] || OUTCOME_META.info;
    const isExpanded = state.expandedIds.has(ev.id);

    const timeLabel = isChild && ev.elapsed_ms !== null && ev.elapsed_ms !== undefined
        ? `+${ev.elapsed_ms} ms`
        : formatTime(ev.ts);

    const wrapperClass = isChild
        ? 'trace-child-item py-1.5'
        : `bg-white rounded-xl shadow-sm border border-gray-200 border-l-4 ${out.border} overflow-hidden`;

    const innerClass = isChild
        ? `bg-gray-50 hover:bg-gray-100/80 rounded-lg border border-gray-200 border-l-4 ${out.border} px-3 py-2 cursor-pointer transition-colors`
        : 'px-4 py-3 hover:bg-gray-50 cursor-pointer transition-colors';

    return `
        <div class="${wrapperClass}">
            <div class="${innerClass}" onclick="toggleEventExpand(${ev.id})">
                <div class="flex items-start justify-between gap-3 flex-wrap">
                    <div class="flex items-center gap-2 flex-wrap min-w-0">
                        <span class="font-mono text-xs text-gray-500 shrink-0">${escapeHtml(timeLabel)}</span>
                        <span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-semibold border ${cat.badge}">
                            <i class="fas ${cat.icon}"></i>${escapeHtml(cat.label)}
                        </span>
                        <span class="px-2 py-0.5 rounded-full text-[11px] font-semibold ${out.badge}">${escapeHtml(out.label)}</span>
                        <span class="text-sm font-medium text-gray-900 break-words">${escapeHtml(ev.summary)}</span>
                    </div>
                    <div class="flex items-center gap-1.5 flex-wrap shrink-0">
                        ${renderMetricPills(ev)}
                        <i class="fas fa-chevron-${isExpanded ? 'up' : 'down'} text-gray-400 text-xs ml-1"></i>
                    </div>
                </div>
                ${ev.reason && !isExpanded ? `<div class="mt-1 text-xs text-amber-700"><i class="fas fa-info-circle mr-1"></i>${escapeHtml(ev.reason)}</div>` : ''}
            </div>
            ${isExpanded ? `<div class="px-4 py-3 bg-white border-t border-gray-100">${renderEventDetailsDrawer(ev)}</div>` : ''}
        </div>
    `;
}

function renderTraceGroup(groupEvents) {
    const root = groupEvents[0];
    const children = groupEvents.slice(1);
    const traceId = root.trace_id;
    const isOpen = !state.expandedTraces.has(`collapsed:${traceId}`);

    // Compute overall outcome for the trace border
    let topOutcome = root.outcome;
    for (const ev of groupEvents) {
        if (ev.outcome === 'error') { topOutcome = 'error'; break; }
        if (ev.outcome === 'warning' && topOutcome !== 'error') topOutcome = 'warning';
        else if (ev.outcome === 'skipped' && topOutcome === 'info') topOutcome = 'skipped';
        else if (ev.outcome === 'executed' && topOutcome === 'info') topOutcome = 'executed';
    }
    const outMeta = OUTCOME_META[topOutcome] || OUTCOME_META.info;
    const catMeta = CATEGORY_META[root.category] || CATEGORY_META.system;
    const lastElapsed = groupEvents[groupEvents.length - 1].elapsed_ms;
    const totalMsBadge = lastElapsed !== null && lastElapsed !== undefined
        ? `<span class="font-mono text-[11px] px-1.5 py-0.5 rounded bg-gray-100 text-gray-600">${escapeHtml(lastElapsed)} ms total</span>`
        : '';

    return `
        <div class="bg-white rounded-2xl shadow-sm border border-gray-200 border-l-4 ${outMeta.border} overflow-hidden">
            <div class="px-4 py-3 hover:bg-gray-50 cursor-pointer transition-colors" onclick="toggleTraceExpand('${escapeHtml(traceId)}')">
                <div class="flex items-start justify-between gap-3 flex-wrap">
                    <div class="flex items-center gap-2 flex-wrap min-w-0">
                        <span class="font-mono text-xs text-gray-500 shrink-0">${escapeHtml(formatTime(root.ts))}</span>
                        <span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-semibold border ${catMeta.badge}">
                            <i class="fas ${catMeta.icon}"></i>${escapeHtml(catMeta.label)}
                        </span>
                        <span class="px-2 py-0.5 rounded-full text-[11px] font-semibold ${outMeta.badge}">${escapeHtml(outMeta.label)}</span>
                        <span class="text-sm font-semibold text-gray-900 break-words">${escapeHtml(root.summary)}</span>
                        <span class="text-xs text-gray-500">(${groupEvents.length} steps)</span>
                    </div>
                    <div class="flex items-center gap-1.5 flex-wrap shrink-0">
                        ${renderMetricPills(root)}
                        ${totalMsBadge}
                        <i class="fas fa-chevron-${isOpen ? 'up' : 'down'} text-gray-400 text-xs ml-1"></i>
                    </div>
                </div>
            </div>
            ${isOpen ? `
                <div class="px-4 pb-3 pt-1 bg-white border-t border-gray-100">
                    <div class="trace-connector">
                        ${children.map(ev => renderSingleEventRow(ev, true)).join('')}
                    </div>
                </div>
            ` : ''}
        </div>
    `;
}

function renderEvents() {
    const container = document.getElementById('events-container');
    const emptyState = document.getElementById('empty-state');
    if (!container || !emptyState) return;

    const filtered = state.events.filter(matchesFilters);
    if (filtered.length === 0) {
        container.innerHTML = '';
        emptyState.classList.remove('hidden');
        return;
    }
    emptyState.classList.add('hidden');

    if (state.viewMode === 'timeline') {
        const newestFirst = [...filtered].reverse();
        container.innerHTML = newestFirst.map(ev => renderSingleEventRow(ev, false)).join('');
        return;
    }

    // Grouped Traces view (preserve newest-first ordering by latest event in each trace)
    const traceMap = new Map();
    const items = [];
    for (const ev of filtered) {
        if (ev.trace_id) {
            if (!traceMap.has(ev.trace_id)) {
                const entry = { type: 'trace', trace_id: ev.trace_id, events: [], lastId: ev.id };
                traceMap.set(ev.trace_id, entry);
                items.push(entry);
            }
            const entry = traceMap.get(ev.trace_id);
            entry.events.push(ev);
            entry.lastId = ev.id;
        } else {
            items.push({ type: 'single', event: ev, lastId: ev.id });
        }
    }

    items.sort((a, b) => b.lastId - a.lastId);
    container.innerHTML = items.map(item => {
        if (item.type === 'single') return renderSingleEventRow(item.event, false);
        if (item.events.length === 1) return renderSingleEventRow(item.events[0], false);
        return renderTraceGroup(item.events);
    }).join('');
}

// ===== User Controls =====

function toggleEventExpand(id) {
    if (state.expandedIds.has(id)) state.expandedIds.delete(id);
    else state.expandedIds.add(id);
    renderEvents();
}

function toggleTraceExpand(traceId) {
    const key = `collapsed:${traceId}`;
    if (state.expandedTraces.has(key)) state.expandedTraces.delete(key);
    else state.expandedTraces.add(key);
    renderEvents();
}

function setCategoryFilter(cat) {
    state.category = cat;
    document.querySelectorAll('#category-chips .inspector-chip').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.cat === cat);
    });
    renderEvents();
}

function setViewMode(mode) {
    state.viewMode = mode;
    const tracesBtn = document.getElementById('view-traces-btn');
    const timelineBtn = document.getElementById('view-timeline-btn');
    if (tracesBtn && timelineBtn) {
        if (mode === 'traces') {
            tracesBtn.className = 'px-3.5 py-2 text-xs font-semibold inline-flex items-center transition-colors bg-teal-600 text-white';
            timelineBtn.className = 'px-3.5 py-2 text-xs font-semibold inline-flex items-center transition-colors text-gray-700 hover:bg-gray-100';
        } else {
            timelineBtn.className = 'px-3.5 py-2 text-xs font-semibold inline-flex items-center transition-colors bg-teal-600 text-white';
            tracesBtn.className = 'px-3.5 py-2 text-xs font-semibold inline-flex items-center transition-colors text-gray-700 hover:bg-gray-100';
        }
    }
    renderEvents();
}

function togglePause() {
    state.paused = !state.paused;
    const btn = document.getElementById('pause-btn');
    const icon = document.getElementById('pause-icon');
    const label = document.getElementById('pause-label');

    if (state.paused) {
        if (btn) btn.className = 'px-3.5 py-2 bg-amber-500 text-white rounded-lg hover:bg-amber-600 transition-colors inline-flex items-center text-sm font-medium shadow-sm';
        if (icon) icon.className = 'fas fa-play mr-2';
        if (label) label.textContent = 'Resume';
    } else {
        if (btn) btn.className = 'px-3.5 py-2 bg-teal-600 text-white rounded-lg hover:bg-teal-700 transition-colors inline-flex items-center text-sm font-medium shadow-sm';
        if (icon) icon.className = 'fas fa-pause mr-2';
        if (label) label.textContent = 'Pause';
        if (state.pausedQueue.length > 0) {
            for (const ev of state.pausedQueue) {
                state.events.push(ev);
            }
            if (state.events.length > MAX_CLIENT_EVENTS) {
                state.events = state.events.slice(-MAX_CLIENT_EVENTS);
            }
            state.pausedQueue = [];
            updateStatsFromLocal();
            renderEvents();
        }
    }
    updatePausedBanner();
    updateConnectionBadge(state.connectionMode);
}

function toggleRawDetails() {
    state.showRaw = !state.showRaw;
    const btn = document.getElementById('raw-toggle-btn');
    if (btn) {
        btn.className = state.showRaw
            ? 'px-3.5 py-2 bg-slate-800 text-white border border-slate-800 rounded-lg hover:bg-slate-900 transition-colors inline-flex items-center text-sm font-medium'
            : 'px-3.5 py-2 bg-white text-gray-700 border border-gray-300 rounded-lg hover:bg-gray-50 transition-colors inline-flex items-center text-sm font-medium';
    }
    renderEvents();
}

async function clearEvents() {
    try {
        await fetch('/inspector/api/clear', { method: 'POST' });
        state.events = [];
        state.pausedQueue = [];
        state.expandedIds.clear();
        state.expandedTraces.clear();
        updatePausedBanner();
        updateStatsFromLocal();
        renderEvents();
    } catch (err) {
        console.error('Failed to clear events:', err);
    }
}

function exportSnapshot() {
    window.location.href = '/inspector/api/export';
}

// ===== Networking (SSE + Polling Fallback) =====

async function fetchInitialEvents() {
    try {
        const res = await fetch('/inspector/api/events?limit=250');
        const data = await res.json();
        if (data.success) {
            state.events = data.events || [];
            state.latestId = data.latest_id || 0;
            state.stats = data.stats || null;
            updateStatsFromLocal();
            renderEvents();
        }
    } catch (err) {
        console.error('Failed to fetch initial inspector events:', err);
    }
}

async function fetchLiveState() {
    try {
        const res = await fetch('/inspector/api/state');
        const data = await res.json();
        if (data.success) {
            state.liveState = data.state || state.liveState;
            if (data.stats) state.stats = data.stats;
            updateStatsFromLocal();
            renderActiveState();
        }
    } catch (err) {
        console.error('Failed to fetch inspector state:', err);
    }
}

function startPollingFallback() {
    if (state.pollTimer) return;
    updateConnectionBadge('polling');
    state.pollTimer = setInterval(async () => {
        try {
            const res = await fetch(`/inspector/api/events?after_id=${state.latestId}&limit=200`);
            const data = await res.json();
            if (data.success) {
                if (data.stats) state.stats = data.stats;
                for (const ev of (data.events || [])) {
                    ingestEvent(ev);
                }
            }
        } catch (err) {
            console.error('Inspector polling error:', err);
        }
    }, FALLBACK_POLL_MS);

    // Periodically try upgrading back to SSE
    if (!state.sseRetryTimer && typeof EventSource !== 'undefined') {
        state.sseRetryTimer = setInterval(() => {
            if (!state.eventSource) {
                connectSSE();
            }
        }, SSE_RETRY_MS);
    }
}

function connectSSE() {
    if (typeof EventSource === 'undefined') {
        startPollingFallback();
        return;
    }
    if (state.eventSource) {
        state.eventSource.close();
        state.eventSource = null;
    }

    const params = new URLSearchParams({
        after_id: String(state.latestId),
        client_id: state.clientId,
    });
    const es = new EventSource(`/inspector/api/stream?${params.toString()}`);
    state.eventSource = es;
    state.disconnectSent = false;

    es.onopen = () => {
        if (state.pollTimer) {
            clearInterval(state.pollTimer);
            state.pollTimer = null;
        }
        if (state.sseRetryTimer) {
            clearInterval(state.sseRetryTimer);
            state.sseRetryTimer = null;
        }
        updateConnectionBadge('sse');
    };

    es.addEventListener('inspector', (e) => {
        try {
            const ev = JSON.parse(e.data);
            ingestEvent(ev);
        } catch (err) {
            console.error('Invalid SSE inspector payload:', err);
        }
    });

    es.onerror = () => {
        // Fall back smoothly to polling if SSE closes or hits client cap (429)
        es.close();
        state.eventSource = null;
        startPollingFallback();
    };
}

function disconnectSSEImmediately() {
    if (state.disconnectSent) return;
    state.disconnectSent = true;

    if (state.eventSource) {
        state.eventSource.close();
        state.eventSource = null;
    }
    if (state.pollTimer) clearInterval(state.pollTimer);
    if (state.sseRetryTimer) clearInterval(state.sseRetryTimer);
    if (state.stateTimer) clearInterval(state.stateTimer);
    if (state.countdownTimer) clearInterval(state.countdownTimer);

    const url = `/inspector/api/stream/disconnect?client_id=${encodeURIComponent(state.clientId)}`;
    if (navigator.sendBeacon) {
        navigator.sendBeacon(url);
    } else {
        fetch(url, { method: 'POST', keepalive: true }).catch(() => {});
    }
}

document.addEventListener('DOMContentLoaded', async () => {
    await Promise.all([fetchInitialEvents(), fetchLiveState()]);
    connectSSE();
    state.stateTimer = setInterval(fetchLiveState, STATE_POLL_MS);
    state.countdownTimer = setInterval(renderActiveState, 1000);
});

window.addEventListener('pagehide', disconnectSSEImmediately);
window.addEventListener('beforeunload', disconnectSSEImmediately);
