"""过程态实时视图的前端资产（自包含 CSS/JS，零外部依赖）。

页面本身是**无数据静态壳**：不包含 report_id、项目名、计数或任何运行态内容。
浏览器先从 URL 片段读取一次性 token，`POST /auth/bootstrap` 换取 HttpOnly
Cookie，再请求 `/api/live`。片段不会进入 HTTP 请求行或 Referer。
"""

from __future__ import annotations

_LIVE_CSS = r"""
:root {
    --live-bg: #070b14;
    --live-panel: #0f172a;
    --live-panel-2: #111c31;
    --live-border: #1e293b;
    --live-border-strong: #334155;
    --live-text: #e2e8f0;
    --live-muted: #94a3b8;
    --live-faint: #64748b;
    --live-accent: #38bdf8;
    --live-green: #10b981;
    --live-amber: #f59e0b;
    --live-red: #ef4444;
    --live-purple: #a78bfa;
    --live-blue: #3b82f6;
    --live-radius: 10px;
}
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; }
body {
    background: var(--live-bg);
    color: var(--live-text);
    font: 14px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, "PingFang SC", "Microsoft YaHei", sans-serif;
    min-height: 100vh;
}
a { color: var(--live-accent); }
.live-watermark {
    position: sticky;
    top: 0;
    z-index: 30;
    padding: 7px 16px;
    text-align: center;
    font-size: 12px;
    font-weight: 700;
    letter-spacing: 0.08em;
    color: #fbbf24;
    background: rgba(120, 53, 15, 0.38);
    border-bottom: 1px dashed rgba(245, 158, 11, 0.55);
    backdrop-filter: blur(6px);
}
.live-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    padding: 16px 22px;
    border-bottom: 1px solid var(--live-border);
    background: rgba(15, 23, 42, 0.72);
}
.live-brand { font-size: 18px; font-weight: 800; letter-spacing: -0.01em; }
.live-brand .live-sub { color: var(--live-muted); font-size: 12px; font-weight: 600; margin-left: 8px; letter-spacing: 0.04em; }
.live-header-right { display: flex; align-items: center; gap: 14px; color: var(--live-muted); font-size: 12px; }
.live-conn { display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; border-radius: 999px; border: 1px solid var(--live-border-strong); }
.live-conn::before { content: ""; width: 7px; height: 7px; border-radius: 50%; background: var(--live-faint); }
.live-conn[data-state="live"]::before { background: var(--live-green); box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.16); }
.live-conn[data-state="retry"]::before { background: var(--live-amber); }
.live-conn[data-state="auth"]::before, .live-conn[data-state="degraded"]::before { background: var(--live-red); }
.live-sampled { font-variant-numeric: tabular-nums; }
main { padding: 18px 22px 48px; max-width: 1500px; margin: 0 auto; }
.live-panel {
    background: var(--live-panel);
    border: 1px solid var(--live-border);
    border-radius: var(--live-radius);
    padding: 16px 18px;
    margin-bottom: 16px;
}
.live-panel h2 { margin: 0 0 12px; font-size: 13px; font-weight: 700; letter-spacing: 0.06em; color: var(--live-muted); text-transform: uppercase; }
.live-panel h3 { margin: 0 0 8px; font-size: 13px; font-weight: 700; color: var(--live-text); }
.live-state { text-align: center; padding: 48px 18px; }
.live-state .live-state-title { font-size: 20px; font-weight: 800; margin-bottom: 8px; }
.live-state .live-state-text { color: var(--live-muted); max-width: 640px; margin: 0 auto; }
.live-state .live-state-code { display: inline-block; margin-top: 12px; padding: 4px 10px; border-radius: 6px; background: #1e293b; color: #cbd5e1; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
.live-state.live-auth .live-state-title { color: var(--live-amber); }
.live-state.live-degraded .live-state-title { color: var(--live-red); }
.live-grid { display: grid; grid-template-columns: repeat(12, minmax(0, 1fr)); gap: 16px; align-items: start; }
.live-col-12, .live-col-8, .live-col-6, .live-col-4 { min-width: 0; }
.live-col-12 { grid-column: span 12; }
.live-col-8 { grid-column: span 8; }
.live-col-6 { grid-column: span 6; }
.live-col-4 { grid-column: span 4; }
@media (max-width: 1100px) {
    .live-col-8, .live-col-6, .live-col-4 { grid-column: span 12; }
}
.live-run-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; flex-wrap: wrap; }
.live-status-badge {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 5px 12px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 800;
    letter-spacing: 0.04em;
    border: 1px solid var(--live-border-strong);
    color: var(--live-text);
    background: #1e293b;
}
.live-status-badge[data-kind="running"] { color: #6ee7b7; border-color: rgba(16, 185, 129, 0.5); background: rgba(16, 185, 129, 0.12); }
.live-status-badge[data-kind="warn"] { color: #fcd34d; border-color: rgba(245, 158, 11, 0.55); background: rgba(245, 158, 11, 0.12); }
.live-status-badge[data-kind="terminal"] { color: #bfdbfe; border-color: rgba(59, 130, 246, 0.5); background: rgba(59, 130, 246, 0.12); }
.live-status-badge[data-kind="failed"] { color: #fca5a5; border-color: rgba(239, 68, 68, 0.55); background: rgba(239, 68, 68, 0.12); }
.live-run-meta { color: var(--live-muted); font-size: 12px; margin-top: 6px; }
.live-kv { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-top: 14px; }
.live-kv .live-kv-item { background: var(--live-panel-2); border: 1px solid var(--live-border); border-radius: 8px; padding: 10px 12px; min-width: 0; }
.live-kv .live-kv-label { color: var(--live-faint); font-size: 11px; font-weight: 700; letter-spacing: 0.05em; text-transform: uppercase; }
.live-kv .live-kv-value { margin-top: 4px; font-size: 13px; font-weight: 650; word-break: break-all; }
.live-kv .live-kv-value.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
.live-blockers { border-color: rgba(245, 158, 11, 0.5); background: rgba(120, 53, 15, 0.16); }
.live-blockers h2 { color: #fcd34d; }
.live-blockers ul { margin: 0; padding-left: 18px; }
.live-blockers li { margin: 4px 0; color: #fde68a; word-break: break-word; }
.live-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 12px; }
.live-kpi { background: var(--live-panel-2); border: 1px solid var(--live-border); border-radius: 8px; padding: 10px 12px; }
.live-kpi .live-kpi-label { color: var(--live-faint); font-size: 11px; font-weight: 700; letter-spacing: 0.05em; text-transform: uppercase; }
.live-kpi .live-kpi-value { margin-top: 3px; font-size: 22px; font-weight: 800; font-variant-numeric: tabular-nums; }
.live-kpi .live-kpi-sub { color: var(--live-muted); font-size: 11px; margin-top: 2px; }
.live-bar { height: 8px; border-radius: 999px; background: #1e293b; overflow: hidden; display: flex; }
.live-bar > span { display: block; height: 100%; }
.live-stack { margin-top: 10px; }
.live-legend { display: flex; flex-wrap: wrap; gap: 8px 14px; margin-top: 8px; color: var(--live-muted); font-size: 11px; }
.live-legend .dot { display: inline-block; width: 8px; height: 8px; border-radius: 2px; margin-right: 4px; vertical-align: 1px; }
.live-table { width: 100%; border-collapse: collapse; font-size: 12px; }
.live-table.fixed { table-layout: fixed; }
.live-table.fixed td { overflow-wrap: anywhere; }
.live-table.fixed td.unit { white-space: normal; max-width: none; }
.live-table-wrap { max-height: 460px; overflow: auto; border: 1px solid var(--live-border); border-radius: 8px; }
.live-table-wrap .live-table thead th { position: sticky; top: 0; background: var(--live-panel); z-index: 1; }
.live-table caption { text-align: left; color: var(--live-faint); font-size: 11px; font-weight: 700; letter-spacing: 0.05em; text-transform: uppercase; padding-bottom: 6px; }
.live-table th { text-align: left; color: var(--live-muted); font-weight: 700; font-size: 11px; letter-spacing: 0.04em; padding: 7px 8px; border-bottom: 1px solid var(--live-border); white-space: nowrap; }
.live-table td { padding: 7px 8px; border-bottom: 1px solid rgba(30, 41, 59, 0.65); vertical-align: top; }
.live-table tr:last-child td { border-bottom: none; }
.live-table td.num { text-align: right; font-variant-numeric: tabular-nums; }
.live-table td.unit { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; max-width: 520px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.live-pill { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; border: 1px solid var(--live-border-strong); }
.st-pending { color: #cbd5e1; background: #1e293b; }
.st-covered { color: #6ee7b7; background: rgba(16, 185, 129, 0.14); border-color: rgba(16, 185, 129, 0.45); }
.st-blocked { color: #fca5a5; background: rgba(239, 68, 68, 0.14); border-color: rgba(239, 68, 68, 0.45); }
.st-unverified { color: #fcd34d; background: rgba(245, 158, 11, 0.14); border-color: rgba(245, 158, 11, 0.45); }
.st-partial { color: #fbbf24; background: rgba(245, 158, 11, 0.1); border-color: rgba(245, 158, 11, 0.35); }
.st-stale { color: #c4b5fd; background: rgba(167, 139, 250, 0.12); border-color: rgba(167, 139, 250, 0.4); }
.st-corrupted { color: #fecaca; background: rgba(239, 68, 68, 0.2); border-color: rgba(239, 68, 68, 0.6); }
.st-not_applicable, .st-removed, .st-superseded { color: #94a3b8; background: #172033; }
.st-unknown { color: #cbd5e1; background: #1e293b; }
.live-toolbar { display: flex; flex-wrap: wrap; align-items: flex-end; gap: 10px; margin: 10px 0 12px; }
.live-field { display: flex; flex-direction: column; gap: 4px; min-width: 120px; }
.live-field label { color: var(--live-faint); font-size: 11px; font-weight: 700; letter-spacing: 0.04em; text-transform: uppercase; }
.live-field select, .live-field input {
    background: #0b1220;
    color: var(--live-text);
    border: 1px solid var(--live-border-strong);
    border-radius: 7px;
    padding: 6px 9px;
    font: inherit;
    font-size: 12px;
    min-width: 120px;
}
.live-field input { min-width: 180px; }
.live-btn {
    background: #1e293b;
    color: var(--live-text);
    border: 1px solid var(--live-border-strong);
    border-radius: 7px;
    padding: 7px 12px;
    font: inherit;
    font-size: 12px;
    font-weight: 650;
    cursor: pointer;
}
.live-btn:hover:not(:disabled) { border-color: var(--live-accent); color: #fff; }
.live-btn:focus-visible, .live-field select:focus-visible, .live-field input:focus-visible { outline: 2px solid var(--live-accent); outline-offset: 1px; }
.live-btn:disabled { opacity: 0.45; cursor: not-allowed; }
.live-page-info { color: var(--live-muted); font-size: 12px; margin-left: auto; align-self: center; font-variant-numeric: tabular-nums; }
.live-bars { display: flex; flex-direction: column; gap: 12px; }
.live-bar-row { display: grid; grid-template-columns: 120px minmax(0, 1fr) auto; gap: 10px; align-items: center; }
.live-bar-label { color: var(--live-muted); font-size: 12px; font-weight: 650; }
.live-bar-track { display: block; height: 10px; border-radius: 999px; background: #1e293b; overflow: hidden; }
.live-bar-fill { display: block; height: 100%; background: var(--live-accent); }
.live-bar-fill.warn { background: var(--live-amber); }
.live-bar-fill.over { background: var(--live-red); }
.live-bar-value { color: var(--live-muted); font-size: 11px; font-variant-numeric: tabular-nums; text-align: right; min-width: 150px; }
.live-chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
.live-chip { border: 1px solid var(--live-border-strong); background: #172033; border-radius: 999px; padding: 3px 9px; font-size: 11px; color: var(--live-muted); }
.live-chip strong { color: var(--live-text); }
.live-empty-inline { color: var(--live-faint); font-size: 12px; padding: 10px 0; }
.live-sev { display: flex; flex-direction: column; gap: 6px; }
.live-sev-row { display: grid; grid-template-columns: 74px minmax(0, 1fr) 40px; gap: 8px; align-items: center; font-size: 11px; color: var(--live-muted); }
.live-sev-track { display: block; height: 7px; border-radius: 999px; background: #1e293b; overflow: hidden; }
.live-sev-fill { display: block; height: 100%; background: var(--live-purple); }
.live-sev-fill.critical { background: #ef4444; }
.live-sev-fill.high { background: #f97316; }
.live-sev-fill.medium { background: #f59e0b; }
.live-sev-fill.low { background: #38bdf8; }
.live-sev-fill.info { background: #64748b; }
.live-unattested { color: #fcd34d; font-weight: 800; letter-spacing: 0.04em; }
.live-mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
@media (prefers-reduced-motion: reduce) { * { transition: none !important; animation: none !important; } }
"""

_LIVE_JS = r"""
(function () {
    'use strict';

    var $ = function (id) { return document.getElementById(id); };
    var PROMPT = {
        NO_PROJECT_STATE: '该项目尚未初始化 .bugx 运行态。',
        NO_SUPERVISOR_RUN: '未找到 Supervisor 运行态。',
        REPORT_SOURCE_NOT_PROJECT: '当前控制台数据源不是项目运行态（--source eval）。',
        PRIMARY_MISSING: '主快照缺失，已回退到备份快照。',
        PRIMARY_UNREADABLE: '主快照暂时不可读，已回退到备份快照。',
        SIDECAR_REVISION_MISMATCH: '覆盖矩阵与快照 revision 不匹配，等待下一轮持久化。',
        UNVERIFIED: '运行态暂时不可读。'
    };
    var STATUS_LABEL = {
        RUNNING: '运行中',
        CHECKPOINT: '检查点处理中',
        NEXT_ROUND: '进入下一轮',
        STALLED: '停滞',
        BUDGET_EXHAUSTED: '预算封板（可 reset）',
        COMPLETE: '完成',
        INCOMPLETE: '未完成封存',
        FAILED: '失败'
    };
    var ACTIVITY_LABEL = {
        run_started: 'START',
        worker_claimed: 'DISPATCH',
        worker_started: 'DISPATCH',
        checkpoint_submitted: 'CHECKPOINT',
        checkpoint_salvaged_by_host: 'CHECKPOINT',
        checkpoint_rejected: 'CHECKPOINT',
        next_round: 'ROUND',
        budget_round_renewed: 'ROUND',
        budget_exhausted: 'GATE',
        finding_confirmed: 'GATE',
        finding_rejected: 'GATE',
        lifecycle_sealed: 'SEALED',
        run_finished: 'FINISH'
    };
    var STATUS_CLASS = {
        pending: 'st-pending', covered: 'st-covered', blocked: 'st-blocked',
        unverified: 'st-unverified', partial: 'st-partial', stale: 'st-stale',
        corrupted: 'st-corrupted', not_applicable: 'st-not_applicable',
        removed: 'st-removed', superseded: 'st-superseded'
    };
    var STATE_COLOR = {
        covered: '#10b981', pending: '#334155', blocked: '#ef4444',
        unverified: '#f59e0b', partial: '#fbbf24', stale: '#a78bfa',
        corrupted: '#dc2626', not_applicable: '#64748b', removed: '#475569',
        superseded: '#475569'
    };
    var state = {
        since: 0,
        timer: null,
        backoff: 3000,
        busy: false,
        authFailed: false,
        coverage: { offset: 0, limit: 100, status: '', domain: '', module: '', sort: 'status' }
    };

    function esc(value) {
        return String(value === null || value === undefined ? '' : value).replace(/[&<>"']/g, function (ch) {
            return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch];
        });
    }

    function clampPct(ratio) {
        if (ratio === null || ratio === undefined || !isFinite(ratio)) { return 0; }
        return Math.max(0, Math.min(100, Number(ratio) * 100));
    }

    function fmtPct(ratio) {
        if (ratio === null || ratio === undefined || !isFinite(ratio)) { return '—'; }
        return (Number(ratio) * 100).toFixed(1) + '%';
    }

    function fmtNum(value) {
        if (value === null || value === undefined || !isFinite(value)) { return '—'; }
        return Number(value).toLocaleString('zh-CN');
    }

    function fmtDuration(seconds) {
        var value = Math.max(0, Number(seconds) || 0);
        if (value < 60) { return value.toFixed(1) + 's'; }
        if (value < 3600) { return Math.floor(value / 60) + 'm ' + Math.floor(value % 60) + 's'; }
        return Math.floor(value / 3600) + 'h ' + Math.floor((value % 3600) / 60) + 'm';
    }

    function fmtTime(ts) {
        if (!ts || !isFinite(ts)) { return '—'; }
        try {
            return new Date(Number(ts) * 1000).toLocaleString('zh-CN', { hour12: false });
        } catch (err) { return '—'; }
    }

    function setText(id, value) {
        var el = $(id);
        if (el) { el.textContent = value === null || value === undefined ? '—' : String(value); }
    }

    function setHtml(id, value) {
        var el = $(id);
        if (el) { el.innerHTML = value; }
    }

    function setConn(kind, text) {
        var el = $('live-conn');
        if (el) {
            el.dataset.state = kind;
            el.textContent = text;
        }
    }

    function setSampled(ts) {
        setText('live-sampled', ts ? '最近采样: ' + fmtTime(ts) : '最近采样: —');
    }

    function authError() {
        var err = new Error('authentication required');
        err.code = 401;
        return err;
    }

    async function api(path, params) {
        var query = new URLSearchParams();
        Object.keys(params || {}).forEach(function (key) {
            var value = params[key];
            if (value === null || value === undefined || value === '') { return; }
            query.set(key, String(value));
        });
        var url = path + (query.toString() ? '?' + query.toString() : '');
        var response = await fetch(url, {
            credentials: 'same-origin',
            cache: 'no-store',
            headers: { 'Accept': 'application/json' }
        });
        if (response.status === 401 || response.status === 403) {
            throw authError();
        }
        if (!response.ok) {
            var err = new Error('HTTP ' + response.status);
            err.status = response.status;
            throw err;
        }
        return response.json();
    }

    async function bootstrap(token) {
        var response = await fetch('/auth/bootstrap', {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
                'Authorization': 'Bearer ' + token,
                'Accept': 'application/json'
            }
        });
        return response.ok;
    }

    function takeToken() {
        var token = '';
        try {
            var params = new URLSearchParams(window.location.hash.replace(/^#/, ''));
            var found = params.getAll('bugx_token');
            if (found.length === 1) { token = found[0]; }
        } catch (err) { token = ''; }
        if (window.location.hash) {
            try {
                window.history.replaceState(null, '', window.location.pathname + window.location.search);
            } catch (err) { /* ignore */ }
        }
        return token;
    }

    function showOnly(panelId) {
        ['live-auth', 'live-empty', 'live-degraded'].forEach(function (id) {
            var el = $(id);
            if (el) { el.hidden = id !== panelId; }
        });
        var content = $('live-content');
        if (content) { content.hidden = panelId !== ''; }
    }

    function showAuth() {
        state.authFailed = true;
        showOnly('live-auth');
        setConn('auth', '需要认证');
        setSampled(0);
        if (state.timer) { clearTimeout(state.timer); state.timer = null; }
    }

    function showEmpty(data) {
        showOnly('live-empty');
        var reason = data.reason || 'NO_SUPERVISOR_RUN';
        setText('live-empty-text', PROMPT[reason] || '未找到可展示的运行态。');
        setText('live-empty-code', reason);
        setConn('empty', '空态');
        setSampled(data.generated_at);
    }

    function showDegraded(data) {
        showOnly('live-degraded');
        var reason = data.reason || data.degraded || 'UNVERIFIED';
        setText('live-degraded-reason', PROMPT[reason] || PROMPT.UNVERIFIED);
        setText('live-degraded-code', reason);
        setConn('degraded', '降级');
        setSampled(data.generated_at);
    }

    function statusKind(run) {
        if (!run) { return 'idle'; }
        if (run.terminal) { return String(run.status) === 'FAILED' ? 'failed' : 'terminal'; }
        if (run.budget_exhausted || String(run.status) === 'STALLED') { return 'warn'; }
        return 'running';
    }

    function renderRun(run) {
        if (!run) { return; }
        setText('run-status', STATUS_LABEL[run.status] || run.status || 'UNKNOWN');
        var badge = $('run-status-badge');
        if (badge) { badge.dataset.kind = statusKind(run); }
        setText('run-status-code', run.status || 'UNKNOWN');
        setText('run-id', run.run_id || '—');
        setText('run-polling', run.polling_id || '—');
        setText('run-lifecycle', run.lifecycle_id || '—');
        setText('run-life', run.life_id || '—');
        setText('run-round', 'Round ' + fmtNum(run.round_no) + ' / ' + (run.max_rounds ? fmtNum(run.max_rounds) : '—'));
        setText('run-revision', 'revision ' + fmtNum(run.revision));
        setText('run-updated', run.last_update_iso || fmtTime(run.last_update_ts));
        setText('run-lifecycle-state', run.lifecycle_terminal ? ('已封存' + (run.lifecycle_outcome ? ': ' + run.lifecycle_outcome : '')) : ('未封存' + (run.lifecycle_state ? ' / ' + run.lifecycle_state : '')));
        var activity = run.last_activity;
        if (activity) {
            var phase = ACTIVITY_LABEL[activity.type] || activity.type;
            setText('run-activity-phase', phase);
            setText('run-activity-detail', activity.type + (activity.worker_id ? ' · ' + activity.worker_id : '') + ' · ' + fmtTime(activity.at));
        } else {
            setText('run-activity-phase', '—');
            setText('run-activity-detail', '暂无工作事件');
        }
    }

    function renderBlockers(blockers) {
        var panel = $('blockers-panel');
        var list = $('blockers-list');
        var items = Array.isArray(blockers) ? blockers : [];
        if (!panel || !list) { return; }
        if (!items.length) {
            panel.hidden = true;
            list.innerHTML = '';
            return;
        }
        panel.hidden = false;
        list.innerHTML = items.map(function (item) { return '<li>' + esc(item) + '</li>'; }).join('');
    }

    function renderCoverage(coverage) {
        if (!coverage) { return; }
        setText('cov-total', fmtNum(coverage.total));
        setText('cov-covered', fmtNum(coverage.covered));
        setText('cov-terminal', fmtNum(coverage.terminal));
        setText('cov-pending', fmtNum(coverage.pending));
        setText('cov-debt', fmtNum(Math.max(0, Number(coverage.total || 0) - Number(coverage.terminal || 0))));
        setText('cov-complete', coverage.complete ? 'COMPLETE' : 'IN PROGRESS');

        var total = Number(coverage.total || 0);
        var segments = [];
        var byState = coverage.by_state || {};
        Object.keys(byState).forEach(function (name) {
            var count = Number(byState[name] || 0);
            if (count <= 0) { return; }
            var pct = total > 0 ? (count / total) * 100 : 0;
            segments.push('<span style="width:' + pct.toFixed(4) + '%;background:' + (STATE_COLOR[name] || '#475569') + '" title="' + esc(name) + ': ' + esc(count) + '"></span>');
        });
        setHtml('cov-bar', segments.join(''));

        var legend = Object.keys(byState).filter(function (name) { return Number(byState[name]) > 0; }).map(function (name) {
            return '<span><span class="dot" style="background:' + (STATE_COLOR[name] || '#475569') + '"></span>' + esc(name) + ' ' + esc(byState[name]) + '</span>';
        });
        setHtml('cov-legend', legend.join(''));

        var stateRows = Object.keys(byState).filter(function (name) { return Number(byState[name]) > 0; }).map(function (name) {
            return '<tr><td><span class="live-pill ' + (STATUS_CLASS[name] || 'st-unknown') + '">' + esc(name) + '</span></td><td class="num">' + esc(fmtNum(byState[name])) + '</td></tr>';
        });
        setHtml('cov-by-state', stateRows.join('') || '<tr><td colspan="2" class="live-empty-inline">暂无覆盖单元</td></tr>');

        var domains = Array.isArray(coverage.by_domain) ? coverage.by_domain : [];
        setHtml('cov-domain-table', domains.slice(0, 8).map(function (row) {
            return '<tr><td>' + esc(row.key) + '</td><td class="num">' + esc(fmtNum(row.total)) + '</td><td class="num">' + esc(fmtNum(row.covered)) + '</td><td class="num">' + esc(fmtNum(row.pending)) + '</td></tr>';
        }).join('') || '<tr><td colspan="4" class="live-empty-inline">暂无分组</td></tr>');

        var modules = Array.isArray(coverage.by_module) ? coverage.by_module : [];
        setHtml('cov-module-table', modules.slice(0, 8).map(function (row) {
            return '<tr><td class="unit" title="' + esc(row.key) + '">' + esc(row.key) + '</td><td class="num">' + esc(fmtNum(row.total)) + '</td><td class="num">' + esc(fmtNum(row.covered)) + '</td><td class="num">' + esc(fmtNum(row.pending)) + '</td></tr>';
        }).join('') || '<tr><td colspan="4" class="live-empty-inline">暂无分组</td></tr>');

        var select = $('cov-filter-domain');
        if (select) {
            var current = state.coverage.domain;
            var options = ['<option value="">全部域</option>'].concat(domains.map(function (row) {
                return '<option value="' + esc(row.key) + '">' + esc(row.key) + '</option>';
            }));
            select.innerHTML = options.join('');
            select.value = current;
        }
        var statusSelect = $('cov-filter-status');
        if (statusSelect) {
            var currentStatus = state.coverage.status;
            var names = Object.keys(byState).filter(function (name) { return Number(byState[name]) > 0; }).sort();
            statusSelect.innerHTML = '<option value="">全部状态</option>' + names.map(function (name) {
                return '<option value="' + esc(name) + '">' + esc(name) + '</option>';
            }).join('');
            statusSelect.value = currentStatus;
        }
    }

    function renderWorkers(workers) {
        if (!workers) { return; }
        setText('wk-claims', fmtNum(workers.claims_total));
        setText('wk-active', fmtNum(workers.active_leases));
        setText('wk-running', fmtNum(workers.running_workers));
        var byState = workers.by_state || {};
        setHtml('wk-by-state', Object.keys(byState).map(function (name) {
            return '<span class="live-chip">' + esc(name) + ' <strong>' + esc(fmtNum(byState[name])) + '</strong></span>';
        }).join('') || '<span class="live-empty-inline">暂无 claim</span>');

        var timeline = Array.isArray(workers.timeline) ? workers.timeline : [];
        setHtml('wk-timeline', timeline.map(function (row) {
            return '<tr><td class="mono">' + esc(fmtTime(row.at)) + '</td><td class="mono">' + esc(row.worker_id || '—') + '</td><td class="mono unit" title="' + esc(row.checkpoint_id || '') + '">' + esc(row.checkpoint_id || '—') + '</td><td class="num">' + esc(fmtNum(row.coverage_updates_count)) + '</td></tr>';
        }).join('') || '<tr><td colspan="4" class="live-empty-inline">暂无 checkpoint 事件</td></tr>');
    }

    function renderFindings(findings) {
        if (!findings) { return; }
        setText('find-total', fmtNum(findings.total));
        setText('find-confirmed', fmtNum(findings.confirmed));
        setText('find-unconfirmed', fmtNum(findings.unconfirmed));
        setText('find-attestation', findings.attestation_status || '—');
        var badge = $('find-badge');
        if (badge) {
            badge.textContent = findings.countersigned ? '已会签' : '未会签';
            badge.className = findings.countersigned ? 'live-pill st-covered' : 'live-unattested';
        }
        var severities = findings.by_severity || {};
        var maxCount = 1;
        Object.keys(severities).forEach(function (name) { maxCount = Math.max(maxCount, Number(severities[name] || 0)); });
        setHtml('find-severity', Object.keys(severities).map(function (name) {
            var count = Number(severities[name] || 0);
            var pct = (count / maxCount) * 100;
            return '<div class="live-sev-row"><span>' + esc(name) + '</span><span class="live-sev-track"><span class="live-sev-fill ' + esc(name) + '" style="width:' + pct.toFixed(2) + '%"></span></span><span class="num">' + esc(fmtNum(count)) + '</span></div>';
        }).join(''));
    }

    function renderBudget(budget) {
        if (!budget) { return; }
        var rows = [
            ['墙钟', budget.wall, fmtDuration, budget.wall && budget.wall.used_seconds !== undefined ? fmtDuration(budget.wall.used_seconds) : '—'],
            ['本轮墙钟', budget.round_wall, fmtDuration, budget.round_wall && budget.round_wall.used_seconds !== undefined ? fmtDuration(budget.round_wall.used_seconds) : '—'],
            ['Tool Calls', budget.tool_calls, fmtNum, budget.tool_calls && budget.tool_calls.used !== undefined ? fmtNum(budget.tool_calls.used) : '—'],
            ['Cost Units', budget.cost_units, fmtNum, budget.cost_units && budget.cost_units.used !== undefined ? fmtNum(budget.cost_units.used) : '—'],
            ['Rounds', budget.rounds, fmtNum, budget.rounds && budget.rounds.used !== undefined ? fmtNum(budget.rounds.used) : '—']
        ];
        var html = rows.map(function (row) {
            var label = row[0];
            var item = row[1] || {};
            var ratio = item.ratio;
            var pct = clampPct(ratio);
            var maxText = item.max_seconds !== undefined ? fmtDuration(item.max_seconds) : (item.max !== undefined ? fmtNum(item.max) : '—');
            var usedText = row[3];
            var cls = item.over ? 'over' : (ratio !== null && ratio !== undefined && ratio >= 0.8 ? 'warn' : '');
            return '<div class="live-bar-row"><span class="live-bar-label">' + esc(label) + '</span><span class="live-bar-track"><span class="live-bar-fill ' + cls + '" style="width:' + pct.toFixed(2) + '%" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="' + pct.toFixed(1) + '"></span></span><span class="live-bar-value">' + esc(usedText) + ' / ' + esc(maxText) + ' · ' + esc(fmtPct(ratio)) + '</span></div>';
        });
        setHtml('budget-list', html.join(''));
        setText('budget-epoch', 'epoch ' + fmtNum(budget.epoch || 0));
    }

    function renderCampaign(camp) {
        var panel = $('live-campaign-panel');
        if (!panel) { return; }
        if (!camp || !camp.enabled) {
            panel.hidden = true;
            return;
        }
        panel.hidden = false;
        setText('campaign-badge', (camp.campaign_id || '—') + ' · ' + (camp.state || 'UNVERIFIED'));
        setText('cmp-local-alloc', fmtNum(camp.allocated_count || 0));
        var g = camp.global;
        if (!g) {
            setText('cmp-global-covered', 'UNVERIFIED');
            setText('cmp-global-claimed', '—');
            setText('cmp-global-findings', '—');
            setText('cmp-meta', 'device=' + (camp.device_id || '—') + ' · outbox_pending=' + fmtNum(camp.outbox_pending || 0) + ' · dead_letter=' + fmtNum(camp.dead_letter || 0));
            setHtml('cmp-devices-table', '<tr><td colspan="5" class="live-empty-inline">等待协同账本刷新（运行 bugx campaign status）</td></tr>');
            return;
        }
        var sc = g.status_counts || {};
        setText('cmp-global-covered', fmtNum(sc.covered || 0) + ' / ' + fmtNum(g.total_units || 0));
        setText('cmp-global-claimed', fmtNum(sc.claimed || 0));
        setText('cmp-global-findings', fmtNum(g.finding_count || 0));
        setText('cmp-meta', 'device=' + (camp.device_id || '—') + ' · outbox_pending=' + fmtNum(camp.outbox_pending || 0) + ' · dead_letter=' + fmtNum(camp.dead_letter || 0));
        var devs = Array.isArray(g.devices) ? g.devices : [];
        setHtml('cmp-devices-table', devs.map(function (d) {
            return '<tr><td class="live-mono">' + esc(d.device_id) + '</td><td>' + fmtNum(d.covered || 0) + '</td><td>' + fmtNum(d.claimed || 0) + '</td><td>' + fmtNum(d.not_applicable || 0) + '</td><td>' + fmtNum(d.blocked_circuit || 0) + '</td></tr>';
        }).join('') || '<tr><td colspan="5" class="live-empty-inline">暂无设备上报记录</td></tr>');
    }

    function renderLive(data) {
        if (!data) { return; }
        if (data.empty) {
            showEmpty(data);
            return;
        }
        if (data.degraded) {
            showDegraded(data);
            return;
        }
        showOnly('');
        renderRun(data.run);
        renderBlockers(data.blockers);
        renderCoverage(data.coverage);
        renderWorkers(data.workers);
        renderFindings(data.findings);
        renderBudget(data.budget);
        renderCampaign(data.campaign);
        setSampled(data.generated_at);
    }

    function renderCoveragePage(data) {
        if (!data) { return; }
        if (data.empty) { return; }
        var units = Array.isArray(data.units) ? data.units : [];
        setHtml('cov-unit-table', units.map(function (row) {
            return '<tr><td class="unit" title="' + esc(row.unit) + '">' + esc(row.unit) + '</td><td><span class="live-pill ' + (STATUS_CLASS[row.status] || 'st-unknown') + '">' + esc(row.status) + '</span></td><td>' + esc(row.domain) + '</td><td>' + esc(row.module) + '</td></tr>';
        }).join('') || '<tr><td colspan="4" class="live-empty-inline">没有匹配的覆盖单元</td></tr>');
        var start = data.total ? Number(data.offset) + 1 : 0;
        setText('cov-page-info', fmtNum(start) + '–' + fmtNum(Number(data.offset) + units.length) + ' / ' + fmtNum(data.total));
        var prev = $('cov-prev');
        var next = $('cov-next');
        if (prev) { prev.disabled = Number(data.offset) <= 0; }
        if (next) { next.disabled = !data.has_more; }
        if (data.coverage) { renderCoverage(data.coverage); }
    }

    async function refreshCoverage() {
        var params = {
            offset: state.coverage.offset,
            limit: state.coverage.limit,
            sort: state.coverage.sort
        };
        if (state.coverage.status) { params.status = state.coverage.status; }
        if (state.coverage.domain) { params.domain = state.coverage.domain; }
        if (state.coverage.module) { params.module = state.coverage.module; }
        var data = await api('/api/live/coverage', params);
        renderCoveragePage(data);
    }

    function schedule(delay) {
        if (state.timer) { clearTimeout(state.timer); state.timer = null; }
        if (document.hidden) { return; }
        state.timer = setTimeout(poll, delay);
    }

    async function poll() {
        if (state.busy) { return; }
        state.busy = true;
        try {
            var data = await api('/api/live', { since_revision: state.since, timeline: 20 });
            state.authFailed = false;
            if (data.changed === false) {
                setSampled(data.generated_at);
                setConn('live', '实时');
            } else {
                state.since = Number(data.revision || 0);
                renderLive(data);
                if (!data.empty && !data.degraded) {
                    await refreshCoverage();
                    setConn('live', '实时');
                } else {
                    setConn(data.empty ? 'empty' : 'degraded', data.empty ? '空态' : '降级');
                }
            }
            state.backoff = 3000;
        } catch (err) {
            if (err.code === 401) {
                showAuth();
                return;
            }
            setConn('retry', '重试中');
            state.backoff = Math.min(30000, Math.max(3000, state.backoff * 2));
        } finally {
            state.busy = false;
            if (!state.authFailed) { schedule(state.backoff); }
        }
    }

    async function loadAll() {
        var data = await api('/api/live', { since_revision: 0, timeline: 20 });
        state.since = Number(data.revision || 0);
        renderLive(data);
        if (!data.empty && !data.degraded) {
            await refreshCoverage();
            setConn('live', '实时');
        } else {
            setConn(data.empty ? 'empty' : 'degraded', data.empty ? '空态' : '降级');
        }
        state.backoff = 3000;
        schedule(3000);
    }

    function bindControls() {
        var reload = function (resetOffset) {
            if (resetOffset) { state.coverage.offset = 0; }
            refreshCoverage().catch(function (err) {
                if (err.code === 401) { showAuth(); }
            });
        };
        var statusSelect = $('cov-filter-status');
        if (statusSelect) { statusSelect.addEventListener('change', function () { state.coverage.status = statusSelect.value; reload(true); }); }
        var domainSelect = $('cov-filter-domain');
        if (domainSelect) { domainSelect.addEventListener('change', function () { state.coverage.domain = domainSelect.value; reload(true); }); }
        var sortSelect = $('cov-filter-sort');
        if (sortSelect) { sortSelect.addEventListener('change', function () { state.coverage.sort = sortSelect.value; reload(true); }); }
        var moduleInput = $('cov-filter-module');
        var moduleApply = function () { state.coverage.module = moduleInput ? moduleInput.value.trim() : ''; reload(true); };
        if (moduleInput) { moduleInput.addEventListener('keydown', function (event) { if (event.key === 'Enter') { moduleApply(); } }); }
        var moduleBtn = $('cov-filter-apply');
        if (moduleBtn) { moduleBtn.addEventListener('click', moduleApply); }
        var prev = $('cov-prev');
        if (prev) { prev.addEventListener('click', function () { state.coverage.offset = Math.max(0, state.coverage.offset - state.coverage.limit); reload(false); }); }
        var next = $('cov-next');
        if (next) { next.addEventListener('click', function () { state.coverage.offset += state.coverage.limit; reload(false); }); }
        var retry = $('live-auth-retry');
        if (retry) { retry.addEventListener('click', function () { window.location.reload(); }); }
        document.addEventListener('visibilitychange', function () {
            if (!document.hidden) { poll(); } else { schedule(3000); }
        });
    }

    async function init() {
        bindControls();
        var token = takeToken();
        if (token) {
            try { await bootstrap(token); } catch (err) { /* cookie may still be valid */ }
        }
        try {
            await loadAll();
        } catch (err) {
            if (err.code === 401) { showAuth(); return; }
            setConn('retry', '重试中');
            state.backoff = 6000;
            schedule(state.backoff);
        }
    }

    init();
})();
"""

__all__ = ["_LIVE_CSS", "_LIVE_JS"]
