/* Live Event & Automation Inspector frontend */

const MAX_CLIENT_EVENTS = 600;
const STATE_POLL_MS = 3000;
const FALLBACK_POLL_MS = 1500;
const SSE_RETRY_MS = 15000;
const TIMERS_COLLAPSED_LIMIT = 4;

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
    timersExpanded: false,
    events: [],          // oldest -> newest
    latestId: 0,
    rawExpandedIds: new Set(),
    viewMode: 'traces',  // 'traces' | 'timeline'
    category: 'all',
    expandedIds: new Set(),
    expandedTraces: new Set(), // collapsed by default; stores trace_ids that are open
    eventSource: null,
    pollTimer: null,
    sseRetryTimer: null,
    stateTimer: null,
    countdownTimer: null,
    connectionMode: 'connecting',
    liveState: {
        motion_timers: [],
        door_timers: [],
        manual_off_cooldowns: [],
        button_cycles: [],
        preview_lightstrips: [],
        automation_running: false,
    },
};

const CATEGORY_META = {
    device:     { label: 'Device',     icon: 'fa-broadcast-tower', color: 'text-blue-600',   badge: 'bg-blue-50 text-blue-700 border-blue-200' },
    automation: { label: 'Automation', icon: 'fa-cogs',            color: 'text-purple-600', badge: 'bg-purple-50 text-purple-700 border-purple-200' },
    hue:        { label: 'Hue',        icon: 'fa-lightbulb',       color: 'text-amber-600',  badge: 'bg-amber-50 text-amber-800 border-amber-200' },
    lightstrip: { label: 'Lightstrip', icon: 'fa-palette',         color: 'text-pink-600',   badge: 'bg-pink-50 text-pink-700 border-pink-200' },
    security:   { label: 'Security',   icon: 'fa-shield-alt',      color: 'text-red-600',    badge: 'bg-red-50 text-red-700 border-red-200' },
    system:     { label: 'System',     icon: 'fa-server',          color: 'text-gray-600',   badge: 'bg-gray-100 text-gray-700 border-gray-200' },
    plugin:     { label: 'Plugin',     icon: 'fa-puzzle-piece',    color: 'text-indigo-600', badge: 'bg-indigo-50 text-indigo-700 border-indigo-200' },
};

const DEVICE_TYPE_META = {
    motion:     { label: 'Motion',     icon: 'fa-running',       badge: 'bg-teal-50 text-teal-700 border-teal-200' },
    door:       { label: 'Door',       icon: 'fa-door-open',     badge: 'bg-rose-50 text-rose-700 border-rose-200' },
    button:     { label: 'Button',     icon: 'fa-hand-pointer',  badge: 'bg-pink-50 text-pink-700 border-pink-200' },
    remote:     { label: 'Remote',     icon: 'fa-sliders-h',     badge: 'bg-violet-50 text-violet-700 border-violet-200' },
    d12:        { label: 'D12',        icon: 'fa-dice-d20',      badge: 'bg-indigo-50 text-indigo-700 border-indigo-200' },
    lightstrip: { label: 'Lightstrip', icon: 'fa-lightbulb',     badge: 'bg-yellow-50 text-yellow-800 border-yellow-200' },
};

function getBadgeMeta(ev) {
    if (ev.category === 'device' && ev.device_type && DEVICE_TYPE_META[ev.device_type]) {
        return DEVICE_TYPE_META[ev.device_type];
    }
    return CATEGORY_META[ev.category] || CATEGORY_META.system;
}

const OUTCOME_META = {
    executed: { label: 'Executed', dot: 'bg-emerald-500', text: 'text-emerald-700' },
    skipped:  { label: 'Skipped',  dot: 'bg-amber-400',   text: 'text-amber-700' },
    warning:  { label: 'Warning',  dot: 'bg-orange-500',  text: 'text-orange-700' },
    error:    { label: 'Error',    dot: 'bg-red-500',     text: 'text-red-700' },
    info:     { label: 'Info',     dot: 'bg-slate-400',   text: 'text-slate-500' },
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
        return `${hh}:${mm}:${ss}`;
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

    if (mode === 'sse') {
        badge.className = 'inline-flex items-center gap-2 px-2.5 py-1 rounded-full text-xs font-semibold bg-emerald-50 text-emerald-800 border border-emerald-200';
        dot.className = 'w-2 h-2 rounded-full bg-emerald-500 inspector-pulse';
        label.textContent = 'Live (SSE)';
    } else if (mode === 'polling') {
        badge.className = 'inline-flex items-center gap-2 px-2.5 py-1 rounded-full text-xs font-semibold bg-blue-50 text-blue-800 border border-blue-200';
        dot.className = 'w-2 h-2 rounded-full bg-blue-500 inspector-pulse';
        label.textContent = 'Live (Polling)';
    } else {
        badge.className = 'inline-flex items-center gap-2 px-2.5 py-1 rounded-full text-xs font-semibold bg-gray-100 text-gray-700 border border-gray-200';
        dot.className = 'w-2 h-2 rounded-full bg-gray-400';
        label.textContent = 'Connecting...';
    }
}

function ingestEvent(ev) {
    if (!ev || typeof ev.id !== 'number') return;
    if (ev.id <= state.latestId && state.events.some(e => e.id === ev.id)) return;
    if (ev.id > state.latestId) state.latestId = ev.id;

    state.events.push(ev);
    if (state.events.length > MAX_CLIENT_EVENTS) {
        state.events.shift();
    }
    renderEvents();
}

// ===== Compact Single-Row Active Timers Strip =====

function renderActiveState() {
    const ls = state.liveState || {};
    const body = document.getElementById('active-state-body');
    const emptyHint = document.getElementById('active-state-empty-hint');
    const enginePill = document.getElementById('automation-engine-pill');

    if (enginePill) {
        if (ls.automation_running) {
            enginePill.className = 'px-2 py-0.5 rounded-full text-[11px] font-semibold bg-emerald-100 text-emerald-800';
            enginePill.textContent = 'Engine Running';
        } else {
            enginePill.className = 'px-2 py-0.5 rounded-full text-[11px] font-semibold bg-amber-100 text-amber-800';
            enginePill.textContent = 'Engine Idle';
        }
    }

    const nowMs = Date.now();
    const cards = [];

    for (const t of (ls.motion_timers || [])) {
        const rem = t.expires_at_ms ? Math.max(0, (t.expires_at_ms - nowMs) / 1000) : t.remaining_seconds;
        if (rem !== null && rem !== undefined && rem <= 0) continue;
        cards.push(`
            <div class="rounded-xl border border-teal-200 bg-teal-50/50 px-3 py-2 min-w-0">
                <div class="flex items-center justify-between gap-2">
                    <span class="text-[11px] font-bold text-teal-700 uppercase tracking-wide flex items-center gap-1">
                        <i class="fas fa-running"></i>Motion
                    </span>
                    <span class="font-mono text-sm font-bold text-teal-800">${formatSeconds(rem)}</span>
                </div>
                <div class="text-xs font-semibold text-gray-900 truncate mt-1">${escapeHtml(t.target_name || t.target_id)}</div>
                <div class="text-[11px] text-gray-500 truncate">${escapeHtml(t.sensor_name || t.sensor_mac)} &rarr; ${escapeHtml(t.after_action)}</div>
            </div>
        `);
    }

    for (const t of (ls.door_timers || [])) {
        const rem = t.expires_at_ms ? Math.max(0, (t.expires_at_ms - nowMs) / 1000) : t.remaining_seconds;
        if (rem !== null && rem !== undefined && rem <= 0) continue;
        cards.push(`
            <div class="rounded-xl border border-red-200 bg-red-50/50 px-3 py-2 min-w-0">
                <div class="flex items-center justify-between gap-2">
                    <span class="text-[11px] font-bold text-red-700 uppercase tracking-wide flex items-center gap-1">
                        <i class="fas fa-door-closed"></i>Door Close
                    </span>
                    <span class="font-mono text-sm font-bold text-red-800">${formatSeconds(rem)}</span>
                </div>
                <div class="text-xs font-semibold text-gray-900 truncate mt-1">${escapeHtml(t.target_name || t.target_id)}</div>
                <div class="text-[11px] text-gray-500 truncate">Action: ${escapeHtml(t.action)}</div>
            </div>
        `);
    }

    for (const c of (ls.manual_off_cooldowns || [])) {
        const rem = c.expires_at_ms ? Math.max(0, (c.expires_at_ms - nowMs) / 1000) : c.remaining_seconds;
        if (rem <= 0) continue;
        cards.push(`
            <div class="rounded-xl border border-amber-200 bg-amber-50/60 px-3 py-2 min-w-0">
                <div class="flex items-center justify-between gap-2">
                    <span class="text-[11px] font-bold text-amber-800 uppercase tracking-wide flex items-center gap-1">
                        <i class="fas fa-hand-paper"></i>Cooldown
                    </span>
                    <span class="font-mono text-sm font-bold text-amber-800">${formatSeconds(rem)}</span>
                </div>
                <div class="text-xs font-semibold text-gray-900 truncate mt-1">${escapeHtml(c.group_name || c.group_id)}</div>
                <div class="text-[11px] text-gray-500 truncate">Motion suppressed</div>
            </div>
        `);
    }

    for (const b of (ls.button_cycles || [])) {
        const rem = b.expires_at_ms ? Math.max(0, (b.expires_at_ms - nowMs) / 1000) : b.remaining_seconds;
        if (rem <= 0) continue;
        cards.push(`
            <div class="rounded-xl border border-indigo-200 bg-indigo-50/50 px-3 py-2 min-w-0">
                <div class="flex items-center justify-between gap-2">
                    <span class="text-[11px] font-bold text-indigo-700 uppercase tracking-wide flex items-center gap-1">
                        <i class="fas fa-sync"></i>Scene Cycle
                    </span>
                    <span class="font-mono text-sm font-bold text-indigo-800">${formatSeconds(rem)}</span>
                </div>
                <div class="text-xs font-semibold text-gray-900 truncate mt-1">Scene #${escapeHtml(b.scene_index)}</div>
                <div class="text-[11px] text-gray-500 truncate">${escapeHtml(b.button_mac)}</div>
            </div>
        `);
    }

    for (const mac of (ls.preview_lightstrips || [])) {
        cards.push(`
            <div class="rounded-xl border border-pink-200 bg-pink-50/50 px-3 py-2 min-w-0">
                <div class="flex items-center justify-between gap-2">
                    <span class="text-[11px] font-bold text-pink-700 uppercase tracking-wide flex items-center gap-1">
                        <i class="fas fa-eye"></i>Preview Lock
                    </span>
                    <span class="text-[11px] font-semibold text-pink-700">Active</span>
                </div>
                <div class="text-xs font-semibold text-gray-900 truncate mt-1">${escapeHtml(mac)}</div>
                <div class="text-[11px] text-gray-500 truncate">Auto scene sync paused</div>
            </div>
        `);
    }

    const expandBtn = document.getElementById('timers-expand-btn');
    const expandLabel = document.getElementById('timers-expand-label');
    const expandIcon = document.getElementById('timers-expand-icon');

    if (cards.length === 0) {
        if (body) body.classList.add('hidden');
        if (emptyHint) emptyHint.classList.remove('hidden');
        if (expandBtn) expandBtn.classList.add('hidden');
    } else {
        if (emptyHint) emptyHint.classList.add('hidden');
        const hasOverflow = cards.length > TIMERS_COLLAPSED_LIMIT;
        const visibleCards = (!hasOverflow || state.timersExpanded)
            ? cards
            : cards.slice(0, TIMERS_COLLAPSED_LIMIT);

        if (expandBtn && expandLabel && expandIcon) {
            if (hasOverflow) {
                expandBtn.classList.remove('hidden');
                expandLabel.textContent = state.timersExpanded
                    ? 'Show less'
                    : `Show all (${cards.length})`;
                expandIcon.className = state.timersExpanded
                    ? 'fas fa-chevron-up text-[10px]'
                    : 'fas fa-chevron-down text-[10px]';
            } else {
                expandBtn.classList.add('hidden');
            }
        }
        if (body) {
            body.classList.remove('hidden');
            body.innerHTML = visibleCards.join('');
        }
    }
}

// ===== Filtering =====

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

// ===== Rendering (Clean, Flat, Zero Nested Boxes) =====

function renderColorSwatches(ev) {
    if (!ev.details || !Array.isArray(ev.details.colors) || ev.details.colors.length === 0) return '';
    const dots = ev.details.colors
        .map(hex => `<span class="color-swatch-dot" style="background:${escapeHtml(hex)}" title="${escapeHtml(hex)}"></span>`)
        .join('');
    return `<span class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-gray-50 border border-gray-200">${dots}</span>`;
}

function renderMetricPills(ev) {
    const pills = [];
    if (ev.protocol) {
        const cls = ev.protocol === 'v2'
            ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
            : 'bg-gray-100 text-gray-600 border-gray-200';
        pills.push(`<span class="px-1.5 py-0.5 rounded text-[11px] font-semibold border ${cls}">${escapeHtml(ev.protocol.toUpperCase())}</span>`);
    }
    const m = ev.metrics || {};
    if (m.battery_mv !== undefined && m.battery_mv !== null) {
        pills.push(`<span class="px-1.5 py-0.5 rounded text-[11px] font-medium bg-lime-50 text-lime-700 border border-lime-200"><i class="fas fa-battery-three-quarters mr-1"></i>${escapeHtml(m.battery_mv)} mV</span>`);
    }
    if (m.light_level !== undefined && m.light_level !== null) {
        pills.push(`<span class="px-1.5 py-0.5 rounded text-[11px] font-medium bg-yellow-50 text-yellow-700 border border-yellow-200"><i class="fas fa-sun mr-1"></i>${escapeHtml(m.light_level)}</span>`);
    }
    return pills.join('');
}

function renderEventDetailsDrawer(ev) {
    const showRaw = state.rawExpandedIds.has(ev.id);
    const m = ev.metrics || {};

    const metaPairs = [
        ['Category', `${ev.category} / ${ev.event_type}`],
        ['Outcome', ev.outcome],
        ['Device', ev.device_name ? `${ev.device_name}${ev.device_mac ? ' (' + ev.device_mac + ')' : ''}` : ev.device_mac],
        ['Target', ev.target_name ? `${ev.target_name} (${ev.target_type || 'room'})` : ev.target_id],
        ['Gateway', ev.gateway],
        ['Protocol', ev.protocol ? ev.protocol.toUpperCase() : null],
        ['Battery', m.battery_mv !== undefined && m.battery_mv !== null ? `${m.battery_mv} mV` : null],
        ['Light Level', m.light_level !== undefined && m.light_level !== null ? String(m.light_level) : null],
        ['Latency', m.latency_ms !== undefined && m.latency_ms !== null ? `${m.latency_ms} ms` : null],
        ['Trace ID', ev.trace_id],
    ].filter(([, v]) => v);

    return `
        <div class="mt-2 pt-2.5 border-t border-gray-100 text-xs">
            <div class="flex items-center justify-between gap-2 mb-2">
                <span class="text-[11px] font-semibold uppercase tracking-wider text-gray-400">Details</span>
                <button onclick="event.stopPropagation(); toggleEventRaw(${ev.id})"
                        class="px-2 py-0.5 rounded text-[11px] font-medium border transition-colors inline-flex items-center gap-1 ${showRaw ? 'bg-slate-800 text-white border-slate-800' : 'bg-white text-gray-600 border-gray-300 hover:bg-gray-50'}">
                    <i class="fas fa-code"></i>${showRaw ? 'Formatted' : 'Raw JSON'}
                </button>
            </div>
            ${ev.reason ? `<p class="text-amber-800 bg-amber-50 rounded-md px-2.5 py-1.5 mb-2">${escapeHtml(ev.reason)}</p>` : ''}
            ${showRaw
                ? `<pre class="inspector-json-pre text-[11px] bg-slate-900 text-slate-100 rounded-lg p-3">${escapeHtml(JSON.stringify(ev, null, 2))}</pre>`
                : `<div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-x-4 gap-y-1.5 text-gray-600">
                        ${metaPairs.map(([k, v]) => `
                            <div class="truncate" title="${escapeHtml(v)}">
                                <span class="text-gray-400">${escapeHtml(k)}:</span>
                                <span class="font-mono text-gray-800 ml-1">${escapeHtml(v)}</span>
                            </div>
                        `).join('')}
                   </div>`
            }
        </div>
    `;
}

function renderSingleRow(ev) {
    const cat = getBadgeMeta(ev);
    const out = OUTCOME_META[ev.outcome] || OUTCOME_META.info;
    const isExpanded = state.expandedIds.has(ev.id);

    return `
        <div class="px-4 py-2.5 hover:bg-gray-50/80 transition-colors cursor-pointer" onclick="toggleEventExpand(${ev.id})">
            <div class="flex items-start justify-between gap-3">
                <div class="flex items-start gap-2 min-w-0 flex-1">
                    <span class="w-2 h-2 rounded-full shrink-0 mt-1.5 ${out.dot}" title="${escapeHtml(out.label)}"></span>
                    <span class="font-mono text-xs text-gray-400 shrink-0 w-[58px] mt-0.5">${escapeHtml(formatTime(ev.ts))}</span>
                    <span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium border shrink-0 ${cat.badge}">
                        <i class="fas ${cat.icon} text-[10px]"></i>${escapeHtml(cat.label)}
                    </span>
                    <div class="min-w-0 flex-1">
                        <div class="text-sm text-gray-900 truncate">${escapeHtml(ev.summary)}</div>
                        ${ev.reason && !isExpanded ? `<div class="mt-0.5 text-xs text-amber-700 truncate"><i class="fas fa-info-circle mr-1"></i>${escapeHtml(ev.reason)}</div>` : ''}
                    </div>
                </div>
                <div class="flex items-center gap-1.5 shrink-0 text-xs mt-0.5">
                    ${renderMetricPills(ev)}
                    ${renderColorSwatches(ev)}
                    <i class="fas fa-chevron-${isExpanded ? 'up' : 'down'} text-gray-400 text-[11px] ml-1"></i>
                </div>
            </div>
            ${isExpanded ? `<div class="pl-[74px]">${renderEventDetailsDrawer(ev)}</div>` : ''}
        </div>
    `;
}

function renderTraceRow(groupEvents) {
    const root = groupEvents[0];
    const traceId = root.trace_id;
    const isOpen = state.expandedTraces.has(traceId);

    // Determine overall trace outcome + primary result summary for the 1-line collapsed preview
    let topOutcome = root.outcome;
    let resultStep = null;
    for (const ev of groupEvents) {
        if (ev.outcome === 'error') topOutcome = 'error';
        else if (ev.outcome === 'warning' && topOutcome !== 'error') topOutcome = 'warning';
        else if (ev.outcome === 'skipped' && topOutcome === 'info') topOutcome = 'skipped';
        else if (ev.outcome === 'executed' && topOutcome === 'info') topOutcome = 'executed';
    }
    for (let i = 1; i < groupEvents.length; i++) {
        const ev = groupEvents[i];
        if (ev.outcome === 'error' || ev.outcome === 'skipped' || ev.category === 'hue' || ev.category === 'automation') {
            resultStep = ev;
            if (ev.outcome === 'error' || ev.outcome === 'skipped' || ev.category === 'hue') break;
        }
    }
    if (!resultStep && groupEvents.length > 1) resultStep = groupEvents[1];

    const outMeta = OUTCOME_META[topOutcome] || OUTCOME_META.info;
    const rootCat = getBadgeMeta(root);
    const lastElapsed = groupEvents[groupEvents.length - 1].elapsed_ms;
    const swatches = groupEvents.map(renderColorSwatches).join('');

    return `
        <div class="${isOpen ? 'bg-gray-50/50' : ''}">
            <!-- Collapsed / Header 1-line summary -->
            <div class="px-4 py-2.5 hover:bg-gray-50 transition-colors cursor-pointer" onclick="toggleTraceExpand('${escapeHtml(traceId)}')">
                <div class="flex items-center justify-between gap-3 flex-wrap">
                    <div class="flex items-center gap-2 min-w-0 flex-1">
                        <span class="w-2 h-2 rounded-full shrink-0 ${outMeta.dot}" title="${escapeHtml(outMeta.label)}"></span>
                        <span class="font-mono text-xs text-gray-400 shrink-0 w-[58px]">${escapeHtml(formatTime(root.ts))}</span>
                        <span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium border shrink-0 ${rootCat.badge}">
                            <i class="fas ${rootCat.icon} text-[10px]"></i>${escapeHtml(rootCat.label)}
                        </span>
                        <div class="min-w-0 truncate text-sm">
                            <span class="font-medium text-gray-900">${escapeHtml(root.summary)}</span>
                            ${resultStep ? `<span class="text-gray-400 mx-1.5">&rarr;</span><span class="${topOutcome === 'skipped' ? 'text-amber-700' : 'text-gray-600'}">${escapeHtml(resultStep.summary)}</span>` : ''}
                        </div>
                    </div>
                    <div class="flex items-center gap-1.5 shrink-0 text-xs">
                        ${renderMetricPills(root)}
                        ${swatches}
                        ${lastElapsed !== null && lastElapsed !== undefined ? `<span class="font-mono text-[11px] text-gray-500 ml-1">${escapeHtml(lastElapsed)}ms</span>` : ''}
                        <span class="text-[11px] text-gray-400">(${groupEvents.length})</span>
                        <i class="fas fa-chevron-${isOpen ? 'up' : 'down'} text-gray-400 text-[11px] ml-0.5"></i>
                    </div>
                </div>
            </div>

            <!-- Flat, borderless expanded step list -->
            ${isOpen ? `
                <div class="px-4 pb-3 pt-0.5 pl-[34px]">
                    <div class="trace-steps-list space-y-1">
                        ${groupEvents.map((ev, idx) => {
                            const c = getBadgeMeta(ev);
                            const o = OUTCOME_META[ev.outcome] || OUTCOME_META.info;
                            const stepExpanded = state.expandedIds.has(ev.id);
                            const offsetLabel = idx === 0 ? '0 ms' : `+${ev.elapsed_ms ?? 0} ms`;
                            return `
                                <div class="trace-step-row rounded-lg px-2.5 py-1.5 hover:bg-white transition-colors cursor-pointer" onclick="event.stopPropagation(); toggleEventExpand(${ev.id})">
                                    <div class="flex items-start justify-between gap-2">
                                        <div class="flex items-start gap-2 min-w-0 flex-1">
                                            <span class="font-mono text-[11px] text-gray-400 w-[50px] shrink-0 mt-0.5">${escapeHtml(offsetLabel)}</span>
                                            <span class="w-1.5 h-1.5 rounded-full shrink-0 mt-1.5 ${o.dot}"></span>
                                            <span class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium border shrink-0 ${c.badge}">
                                                <i class="fas ${c.icon} text-[9px]"></i>${escapeHtml(c.label)}
                                            </span>
                                            <div class="min-w-0 flex-1">
                                                <div class="text-xs text-gray-800 truncate">${escapeHtml(ev.summary)}</div>
                                                ${ev.reason && !stepExpanded ? `<div class="mt-0.5 text-[11px] text-amber-700"><i class="fas fa-info-circle mr-1"></i>${escapeHtml(ev.reason)}</div>` : ''}
                                            </div>
                                        </div>
                                        <div class="flex items-center gap-1.5 shrink-0 mt-0.5">
                                            ${idx === 0 ? renderMetricPills(ev) : ''}
                                            ${renderColorSwatches(ev)}
                                            <i class="fas fa-chevron-${stepExpanded ? 'up' : 'down'} text-gray-300 text-[10px]"></i>
                                        </div>
                                    </div>
                                    ${stepExpanded ? renderEventDetailsDrawer(ev) : ''}
                                </div>
                            `;
                        }).join('')}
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
        container.innerHTML = newestFirst.map(renderSingleRow).join('');
        return;
    }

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
        if (item.type === 'single') return renderSingleRow(item.event);
        if (item.events.length === 1) return renderSingleRow(item.events[0]);
        return renderTraceRow(item.events);
    }).join('');
}

// ===== User Controls =====

function toggleEventExpand(id) {
    if (state.expandedIds.has(id)) state.expandedIds.delete(id);
    else state.expandedIds.add(id);
    renderEvents();
}

function toggleTraceExpand(traceId) {
    if (state.expandedTraces.has(traceId)) state.expandedTraces.delete(traceId);
    else state.expandedTraces.add(traceId);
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
            tracesBtn.className = 'px-3 py-1.5 text-xs font-semibold inline-flex items-center transition-colors bg-teal-600 text-white';
            timelineBtn.className = 'px-3 py-1.5 text-xs font-semibold inline-flex items-center transition-colors text-gray-700 hover:bg-gray-100';
        } else {
            timelineBtn.className = 'px-3 py-1.5 text-xs font-semibold inline-flex items-center transition-colors bg-teal-600 text-white';
            tracesBtn.className = 'px-3 py-1.5 text-xs font-semibold inline-flex items-center transition-colors text-gray-700 hover:bg-gray-100';
        }
    }
    renderEvents();
}

function toggleTimersExpand() {
    state.timersExpanded = !state.timersExpanded;
    renderActiveState();
}

function toggleEventRaw(id) {
    if (state.rawExpandedIds.has(id)) state.rawExpandedIds.delete(id);
    else state.rawExpandedIds.add(id);
    renderEvents();
}

// ===== Networking (SSE + Polling Fallback) =====

async function fetchInitialEvents() {
    try {
        const res = await fetch('/inspector/api/events?limit=250');
        const data = await res.json();
        if (data.success) {
            state.events = data.events || [];
            state.latestId = data.latest_id || 0;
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
                for (const ev of (data.events || [])) {
                    ingestEvent(ev);
                }
            }
        } catch (err) {
            console.error('Inspector polling error:', err);
        }
    }, FALLBACK_POLL_MS);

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
