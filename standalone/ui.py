"""零构建单文件可视化驾驶舱（Zero-Build Single-File Cockpit UI）：无任何外部 CDN 依赖，毫秒级内网直出。"""

from __future__ import annotations

from . import __version__


def render_cockpit_html() -> str:
    return _COCKPIT_TEMPLATE.replace("__ANIME115_VERSION__", __version__)


_COCKPIT_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Anime115 追番驾驶舱 · v__ANIME115_VERSION__</title>
<style>
:root {
  --bg: #090d16;
  --panel: #111827;
  --panel-2: #162033;
  --border: rgba(148, 163, 184, 0.16);
  --text: #e5eefb;
  --muted: #8ea0bd;
  --accent: #38bdf8;
  --accent-2: #818cf8;
  --ok: #10b981;
  --warn: #f59e0b;
  --bad: #f43f5e;
  --radius: 14px;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  background: radial-gradient(circle at 12% 0%, rgba(56,189,248,0.10), transparent 38%),
              radial-gradient(circle at 88% 0%, rgba(129,140,248,0.10), transparent 38%),
              var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
  line-height: 1.5;
  min-height: 100vh;
}
.wrap { max-width: 1440px; margin: 0 auto; padding: 18px 20px 48px; }
.topbar {
  display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between;
  background: rgba(17,24,39,0.85); border: 1px solid var(--border);
  border-radius: var(--radius); padding: 14px 18px; backdrop-filter: blur(12px);
  position: sticky; top: 10px; z-index: 20;
}
.brand { display: flex; align-items: center; gap: 12px; }
.logo {
  width: 38px; height: 38px; border-radius: 10px;
  background: linear-gradient(135deg, var(--accent), var(--accent-2));
  display: grid; place-items: center; font-weight: 800; color: #06101f; font-size: 16px;
}
.brand h1 { font-size: 17px; font-weight: 700; letter-spacing: 0.2px; }
.brand .sub { font-size: 12px; color: var(--muted); display: flex; gap: 8px; align-items: center; }
.pill {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 3px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
  background: rgba(56,189,248,0.13); color: var(--accent); border: 1px solid rgba(56,189,248,0.28);
}
.pill.ok { background: rgba(16,185,129,0.14); color: #34d399; border-color: rgba(16,185,129,0.3); }
.pill.warn { background: rgba(245,158,11,0.15); color: #fbbf24; border-color: rgba(245,158,11,0.32); }
.pill.bad { background: rgba(244,63,94,0.15); color: #fb7185; border-color: rgba(244,63,94,0.32); }
.actions { display: flex; flex-wrap: wrap; gap: 8px; }
button, select, input {
  font: inherit; color: var(--text); background: var(--panel-2);
  border: 1px solid var(--border); border-radius: 9px; padding: 7px 12px; font-size: 13px;
}
button { cursor: pointer; transition: all .15s ease; font-weight: 600; }
button:hover { border-color: rgba(56,189,248,0.55); background: #1c2942; }
button.primary {
  background: linear-gradient(135deg, rgba(56,189,248,0.24), rgba(129,140,248,0.24));
  border-color: rgba(56,189,248,0.5); color: #f0f9ff;
}
button.danger { background: rgba(244,63,94,0.14); border-color: rgba(244,63,94,0.35); color: #fda4af; }
button.sm { padding: 4px 9px; font-size: 12px; border-radius: 7px; }
button:disabled { opacity: 0.5; cursor: not-allowed; }

.kpi-grid {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
  gap: 12px; margin-top: 14px;
}
.card {
  background: var(--panel); border: 1px solid var(--border);
  border-radius: var(--radius); padding: 15px 16px;
}
.kpi-title { font-size: 12px; color: var(--muted); margin-bottom: 6px; display: flex; justify-content: space-between; }
.kpi-val { font-size: 23px; font-weight: 700; }
.kpi-foot { font-size: 12px; color: var(--muted); margin-top: 6px; }
.sources-bar { display: flex; flex-wrap: wrap; gap: 7px; margin-top: 8px; }
.src-dot {
  display: inline-flex; align-items: center; gap: 5px; font-size: 12px;
  padding: 3px 8px; border-radius: 7px; background: var(--panel-2); border: 1px solid var(--border);
}
.dot { width: 8px; height: 8px; border-radius: 50%; background: var(--ok); }
.dot.off { background: var(--bad); box-shadow: 0 0 8px var(--bad); }

.main-grid {
  display: grid; grid-template-columns: 1fr 390px; gap: 16px; margin-top: 16px; align-items: start;
}
@media (max-width: 1120px) { .main-grid { grid-template-columns: 1fr; } }

.section-hd {
  display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between;
  margin-bottom: 12px;
}
.section-hd h2 { font-size: 15px; font-weight: 700; display: flex; align-items: center; gap: 8px; }
.tabs { display: flex; flex-wrap: wrap; gap: 6px; }
.tab {
  padding: 5px 10px; border-radius: 8px; font-size: 12px; cursor: pointer;
  background: var(--panel-2); border: 1px solid var(--border); color: var(--muted);
}
.tab.active { background: rgba(56,189,248,0.18); color: #e0f2fe; border-color: rgba(56,189,248,0.48); font-weight: 600; }

.shows-grid {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(295px, 1fr)); gap: 11px;
}
.show-card {
  background: var(--panel-2); border: 1px solid var(--border); border-radius: 12px;
  padding: 13px; display: flex; flex-direction: column; gap: 8px;
}
.show-top { display: flex; justify-content: space-between; gap: 8px; align-items: flex-start; }
.show-top .mono { white-space: nowrap; flex-shrink: 0; }
.show-title { font-weight: 700; font-size: 14px; line-height: 1.35; min-width: 0; }
.pill { white-space: nowrap; flex-shrink: 0; }
button:disabled { opacity: 0.58; cursor: wait; }
.progress-track { height: 6px; background: rgba(255,255,255,0.07); border-radius: 99px; overflow: hidden; }
.progress-fill { height: 100%; background: linear-gradient(90deg, var(--accent), var(--ok)); border-radius: 99px; }
.miss-row { font-size: 12px; color: #fda4af; min-height: 18px; }
.show-btns { display: flex; flex-wrap: wrap; gap: 6px; margin-top: auto; padding-top: 4px; }

.table-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
th, td { text-align: left; padding: 9px 8px; border-bottom: 1px solid var(--border); vertical-align: middle; }
th { color: var(--muted); font-weight: 600; font-size: 12px; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11.5px; color: var(--muted); }
.trunc { max-width: 310px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

.watch-strip {
  display: flex; flex-direction: column; gap: 8px; margin-bottom: 16px;
}
.watch-item {
  display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px;
  padding: 10px 12px; border-radius: 10px; background: rgba(16,185,129,0.09);
  border: 1px solid rgba(16,185,129,0.28); font-size: 12.5px;
}

.chat-card {
  position: sticky; top: 146px; display: flex; flex-direction: column;
  height: calc(100vh - 320px); min-height: 410px; max-height: calc(100vh - 160px);
}
@media (max-width: 1120px) {
  .chat-card { position: static; height: 500px; max-height: none; }
}
.chat-log {
  flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 10px;
  padding: 10px 4px; margin: 8px 0; border-top: 1px solid var(--border); border-bottom: 1px solid var(--border);
}
.msg { padding: 10px 12px; border-radius: 11px; font-size: 13px; white-space: pre-wrap; word-break: break-word; }
.msg.user { align-self: flex-end; background: rgba(56,189,248,0.18); border: 1px solid rgba(56,189,248,0.35); max-width: 88%; }
.msg.bot { align-self: flex-start; background: var(--panel-2); border: 1px solid var(--border); max-width: 96%; }
.tool-badges { display: flex; flex-wrap: wrap; gap: 5px; margin-bottom: 6px; }
.tool-badge { font-size: 11px; padding: 2px 7px; border-radius: 6px; background: rgba(129,140,248,0.16); color: #c7d2fe; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; }
.chip { font-size: 11.5px; padding: 4px 8px; border-radius: 999px; background: var(--panel-2); border: 1px solid var(--border); cursor: pointer; color: var(--muted); }
.chip:hover { color: var(--text); border-color: var(--accent); }
.chat-input { display: flex; gap: 8px; }
.chat-input input { flex: 1; }
.toast {
  position: fixed; right: 20px; bottom: 20px; padding: 10px 16px; border-radius: 10px;
  background: #1e293b; border: 1px solid var(--accent); color: #f8fafc; font-size: 13px;
  box-shadow: 0 10px 28px rgba(0,0,0,0.45); z-index: 99; display: none;
}
</style>
</head>
<body>
<div class="wrap">
  <header class="topbar">
    <div class="brand">
      <div class="logo">A1</div>
      <div>
        <h1>Anime115 独立追番驾驶舱 <span class="pill" id="verPill">v__ANIME115_VERSION__</span></h1>
        <div class="sub">
          <span id="stateText">加载中...</span>
          <span id="turboBadge" class="pill warn" style="display:none">⚡ 极速整理窗口中</span>
        </div>
      </div>
    </div>
    <div class="actions">
      <button class="primary" onclick="triggerJob('fill_missing')">🎯 一键缺集清零</button>
      <button onclick="triggerJob('heal')">🩺 死种自愈换源</button>
      <button onclick="triggerJob('airing')">📡 放送抢更</button>
      <button onclick="triggerJob('organize')">📦 立即整理</button>
      <button onclick="triggerJob('intro_skip')">⏭️ 片头片尾同步</button>
      <button onclick="triggerJob('subtitles')">💬 补全简中字幕</button>
      <button onclick="promptToken()" title="设置 API Token">🔑</button>
      <button onclick="loadCockpit(true)">🔄 刷新</button>
    </div>
  </header>

  <section class="kpi-grid">
    <div class="card">
      <div class="kpi-title"><span>115 离线配额 & 账号健康</span><span id="cookieBadge" class="pill ok">正常</span></div>
      <div class="kpi-val" id="quotaVal">-- / --</div>
      <div class="kpi-foot" id="quotaFoot">云下载列表任务：-- 条</div>
    </div>
    <div class="card">
      <div class="kpi-title"><span>队列与死种自愈统计</span><span id="backupBadge" class="mono"></span></div>
      <div class="kpi-val" id="queueVal">-- 待整理</div>
      <div class="kpi-foot" id="queueFoot">到期可扫 -- · 已入库 -- · 已自愈死种 --</div>
    </div>
    <div class="card">
      <div class="kpi-title"><span>观影感知 & 跳过片头</span><span class="pill">零配置感知</span></div>
      <div class="kpi-val" id="watchVal">待机监听中</div>
      <div class="kpi-foot" id="watchFoot">已同步 OP/ED 剧集：-- 集</div>
    </div>
    <div class="card">
      <div class="kpi-title"><span>5 大无验证码磁力源状态</span><span>40位Hash去重</span></div>
      <div class="sources-bar" id="sourcesBar"></div>
    </div>
  </section>

  <div class="main-grid">
    <div>
      <div class="card watch-strip" id="watchCard" style="display:none"></div>

      <div class="card" style="margin-bottom: 16px;">
        <div class="section-hd">
          <h2>📅 新番放送周历 & 订阅缺集漏斗 <span class="pill" id="subCountPill">0 部</span></h2>
          <div style="display:flex; gap:8px; flex-wrap:wrap; align-items:center;">
            <input id="showSearch" placeholder="搜番名..." oninput="renderShows()" style="width:150px; padding:5px 10px;" />
            <div class="tabs" id="dayTabs"></div>
          </div>
        </div>
        <div class="shows-grid" id="showsGrid"></div>
      </div>

      <div class="card">
        <div class="section-hd">
          <h2>🛠️ 离线整理队列 & 死种救援台</h2>
          <div class="tabs">
            <span class="tab active" id="qtab-active" onclick="switchQueueTab('active')">待整理队列</span>
            <span class="tab" id="qtab-dead_seed" onclick="switchQueueTab('dead_seed')">已自愈死种</span>
            <span class="tab" id="qtab-runs" onclick="switchQueueTab('runs')">最近运行流水</span>
          </div>
        </div>
        <div class="table-wrap" id="queueTableWrap"></div>
      </div>
    </div>

    <aside class="card chat-card">
      <div class="section-hd" style="margin-bottom:6px;">
        <h2>🤖 观影感知管家 <span class="pill ok">Cursor</span></h2>
        <select id="modelSelect" title="选择 Cursor 模型（默认 Auto 免费极速）" style="padding:4px 8px; font-size:12px;">
          <option value="cursor/auto">cursor/auto (免费极速)</option>
          <option value="cursor/composer-2.5">cursor/composer-2.5</option>
          <option value="cursor/grok-4.7@500k">cursor/grok-4.7@500k</option>
          <option value="cursor/grok-4.6">cursor/grok-4.6</option>
          <option value="cursor/grok-4.5">cursor/grok-4.5</option>
        </select>
      </div>
      <div style="font-size:12px; color:var(--muted);">支持自然语言查缺集、清理 0% 死种换源、强制重配简中字幕、同步片头跳过与设置跨季集数上限。</div>
      <div class="chat-log" id="chatLog">
        <div class="msg bot">你好！我是基于 <b>cursor/auto</b> 驱动的 Anime115 追番管家。你可以直接点下方快捷指令，或告诉我哪部番需要补抓、换源、重配简中字幕或生成片头跳过。</div>
      </div>
      <div class="chips">
        <span class="chip" onclick="quickAsk('扫描有没有0%卡死或报错的死种并自动换源')">🩺 扫描死种并换源</span>
        <span class="chip" onclick="quickAsk('盘点当前订阅有哪些番剧缺集')">📊 盘点订阅缺集</span>
        <span class="chip" onclick="quickAsk('查看当前系统配额、5源健康度与观影预热状态')">📡 系统全面体检</span>
        <span class="chip" onclick="quickAsk('同步媒体库缺失的片头片尾跳过标记')">⏭️ 同步片头跳过</span>
      </div>
      <form class="chat-input" onsubmit="sendChat(event)">
        <input id="chatInput" placeholder="例如：把灵能百分百第1季补齐，或查下我心里危险的东西..." autocomplete="off" />
        <button type="submit" class="primary" id="chatSendBtn">发送</button>
      </form>
    </aside>
  </div>
</div>
<div class="toast" id="toast"></div>

<script>
const DAYS = [
  {id: 'all', label: '全部'},
  {id: 'missing', label: '缺集'},
  {id: 'attention', label: '⚠️ 需关注'},
  {id: 'queued', label: '⏳ 待轮到'},
  {id: '0', label: '周一'},
  {id: '1', label: '周二'},
  {id: '2', label: '周三'},
  {id: '3', label: '周四'},
  {id: '4', label: '周五'},
  {id: '5', label: '周六'},
  {id: '6', label: '周日'}
];
const DAY_NAMES = ['周一','周二','周三','周四','周五','周六','周日'];
let stateData = null;
let activeDay = 'all';
let activeQueueTab = 'active';
let chatHistory = [];

function esc(v) {
  return String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function getToken() { return localStorage.getItem('anime115_token') || ''; }
function promptToken() {
  const cur = getToken();
  const val = prompt('请输入 Anime115 API_TOKEN（未启用鉴权可留空）：', cur);
  if (val !== null) {
    localStorage.setItem('anime115_token', val.trim());
    loadCockpit(true);
  }
}
function toast(msg, ms = 4800) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => { el.style.display = 'none'; }, ms);
}
async function api(path, opts = {}) {
  const headers = Object.assign({'Content-Type': 'application/json'}, opts.headers || {});
  const tk = getToken();
  if (tk) headers['X-API-Key'] = tk;
  const res = await fetch(path, Object.assign({}, opts, {headers}));
  if (res.status === 401) {
    toast('需要 API Token 鉴权，请点击右上角 🔑 填写');
    throw new Error('unauthorized');
  }
  return await res.json();
}

function initDayTabs() {
  const box = document.getElementById('dayTabs');
  const todayIdx = String((new Date().getDay() + 6) % 7);
  const subs = (stateData && stateData.subscriptions) ? stateData.subscriptions : [];
  const counts = {
    all: subs.length,
    missing: subs.filter(r => (r.missing_episodes || []).length > 0).length,
    attention: subs.filter(r => r.hunt_status === 'attention').length,
    queued: subs.filter(r => r.hunt_status === 'queued').length,
  };
  box.innerHTML = DAYS.map(d => {
    const mark = d.id === todayIdx ? '·今' : '';
    const cnt = (d.id in counts && stateData) ? ` <span style="opacity:.75;font-size:11px;">${counts[d.id]}</span>` : '';
    return `<span class="tab ${d.id === activeDay ? 'active' : ''}" onclick="setDay('${d.id}')">${d.label}${mark}${cnt}</span>`;
  }).join('');
}
function setDay(id) {
  activeDay = id;
  initDayTabs();
  renderShows();
}

async function loadCockpit(manual = false) {
  try {
    const data = await api('/api/cockpit');
    stateData = data;
    initDayTabs();
    renderTop(data);
    renderWatch(data);
    renderShows();
    renderQueue();
    if (data.llm_model) {
      const sel = document.getElementById('modelSelect');
      if ([...sel.options].some(o => o.value === data.llm_model)) sel.value = data.llm_model;
    }
    if (manual) toast('已刷新最新追番状态');
  } catch (e) {
    if (e.message !== 'unauthorized') toast('加载驾驶舱失败：' + e.message);
  }
}

function renderTop(d) {
  document.getElementById('stateText').textContent = `${d.state || '空闲'} · ${d.progress || '待命中'}`;
  document.getElementById('turboBadge').style.display = d.turbo_active ? 'inline-flex' : 'none';

  const q = d.offline_quota || {};
  const cBadge = document.getElementById('cookieBadge');
  cBadge.textContent = q.cookie_ok ? '115 在线' : '未配置/受限';
  cBadge.className = 'pill ' + (q.cookie_ok ? 'ok' : 'bad');
  document.getElementById('quotaVal').textContent = (q.quota != null && q.total != null) ? `${q.quota} / ${q.total}` : (q.cookie_ok ? '在线' : '--');
  document.getElementById('quotaFoot').textContent = `115 云下载列表任务：${q.count ?? '--'} 条`;

  const tc = d.task_counts || {};
  document.getElementById('queueVal').textContent = `${d.pending_tasks ?? 0} 待整理`;
  document.getElementById('queueFoot').textContent = `到期 ${d.due_tasks ?? 0} · 已入库 ${tc.moved ?? 0} · 死种自愈 ${tc.dead_seed ?? 0}`;
  document.getElementById('backupBadge').textContent = d.last_backup_day ? `备份 ${d.last_backup_day}` : '';

  const active = d.active_sessions || [];
  document.getElementById('watchVal').textContent = active.length ? `正在播放 ${active.length} 路` : '待机感知中';
  document.getElementById('watchFoot').textContent = `已同步跳过片头：${d.intro_skip_count ?? 0} 集 · 预热事件 ${(d.watch_events || []).length} 条`;

  const sBar = document.getElementById('sourcesBar');
  const srcs = d.sources || {};
  const srcNames = Object.keys(srcs);
  sBar.innerHTML = srcNames.length ? srcNames.map(name => {
    const info = srcs[name] || {};
    const cooling = Number(info.cooling_seconds || 0);
    const ok = cooling <= 0;
    const cd = cooling > 0 ? ` (${cooling}s)` : '';
    return `<span class="src-dot" title="成功 ${info.ok ?? 0} · 连续失败 ${info.errors ?? 0}"><span class="dot ${ok ? '' : 'off'}"></span>${esc(name)}${esc(cd)}</span>`;
  }).join('') : '<span class="mono">待首次检索后显示</span>';
}

function renderWatch(d) {
  const box = document.getElementById('watchCard');
  const active = d.active_sessions || [];
  const events = (d.watch_events || []).slice(0, 3);
  if (!active.length && !events.length) {
    box.style.display = 'none';
    return;
  }
  box.style.display = 'flex';
  let html = '';
  for (const s of active) {
    html += `<div class="watch-item">
      <div>🎬 <b>${esc(s.user)}</b> 正在观看 <b>${esc(s.series_name)} S${String(s.season).padStart(2,'0')}E${String(s.episode).padStart(2,'0')}</b>（进度 ${s.progress_pct}%）</div>
      <span class="pill ok">下一集秒开预热守护中</span>
    </div>`;
  }
  for (const ev of events) {
    html += `<div class="watch-item" style="background:rgba(56,189,248,0.07); border-color:rgba(56,189,248,0.22);">
      <div>⚡ 观影预热 <b>${esc(ev.show)} ${esc(ev.watching)} → ${esc(ev.next_episode)}</b>：${esc((ev.actions || []).join(' + '))}</div>
      <span class="mono">${esc(ev.at)}</span>
    </div>`;
  }
  box.innerHTML = html;
}

function renderShows() {
  if (!stateData) return;
  const kw = (document.getElementById('showSearch').value || '').trim().toLowerCase();
  let rows = (stateData.subscriptions || []).slice();
  if (kw) rows = rows.filter(r => String(r.show || '').toLowerCase().includes(kw));
  if (activeDay === 'missing') {
    rows = rows.filter(r => (r.missing_episodes || []).length > 0);
  } else if (activeDay === 'attention') {
    rows = rows.filter(r => r.hunt_status === 'attention');
  } else if (activeDay === 'queued') {
    rows = rows.filter(r => r.hunt_status === 'queued');
  } else if (activeDay !== 'all') {
    const wd = Number(activeDay);
    rows = rows.filter(r => r.weekday === wd);
  }
  document.getElementById('subCountPill').textContent = `${rows.length} 部`;
  const grid = document.getElementById('showsGrid');
  if (!rows.length) {
    grid.innerHTML = `<div style="color:var(--muted); font-size:13px; padding:12px;">当前筛选条件下暂无番剧。</div>`;
    return;
  }
  grid.innerHTML = rows.map(r => {
    const owned = r.owned_count || 0;
    const aired = r.aired_total || r.target_total || owned || 12;
    const total = r.target_total || aired || 12;
    const pct = Math.min(100, Math.round((owned / Math.max(1, aired)) * 100));
    const wdText = (r.weekday != null && r.weekday >= 0 && r.weekday <= 6) ? DAY_NAMES[r.weekday] : '完结/待定';
    const miss = r.missing_episodes || [];
    const fullMiss = miss.map(e => 'E' + String(e).padStart(2,'0')).join(', ');
    const missText = miss.length
      ? `<span title="完整缺集（共 ${miss.length} 集）：${esc(fullMiss)}">缺集：${miss.slice(0, 8).map(e => 'E' + String(e).padStart(2,'0')).join(', ')}${miss.length > 8 ? ` ... (共${miss.length}集)` : ''}</span>`
      : `<span style="color:#34d399">已播集齐（本地 ${owned} 集 · 外挂字幕 ${r.sub_count || 0}）</span>`;
    let diagBadge = '';
    if (miss.length) {
      const hs = r.hunt_status || 'queued';
      const hn = esc(r.hunt_note || '');
      if (hs === 'active') {
        diagBadge = `<div style="font-size:11px; color:#60a5fa; margin-top:2px;">🔵 ${hn || '队列下载/整理中'}</div>`;
      } else if (hs === 'attention') {
        diagBadge = `<div style="font-size:11px; color:#fb923c; margin-top:2px;">⚠️ ${hn || '已补缺但无源/受阻'}</div>`;
      } else {
        diagBadge = `<div style="font-size:11px; color:#94a3b8; margin-top:2px;">⏳ ${hn || '尚未轮到（未跑过定向补缺）'}</div>`;
      }
    }
    const showArg = JSON.stringify(r.show);
    const progLabel = (r.aired_total && total > r.aired_total)
      ? `已入库 ${owned} / 已播 ${r.aired_total} 集（共 ${total}）`
      : `已入库 ${owned} / ${total || '?'} 集`;
    return `<div class="show-card">
      <div class="show-top">
        <div class="show-title">${esc(r.show)} <span class="pill">S${String(r.season || 1).padStart(2,'0')}</span></div>
        <span class="mono">${esc(wdText)}</span>
      </div>
      <div style="display:flex; justify-content:space-between; font-size:12px; color:var(--muted);">
        <span>${progLabel}</span>
        <span>${r.air_date ? '放送 ' + esc(r.air_date) : ''}</span>
      </div>
      <div class="progress-track"><div class="progress-fill" style="width:${pct}%"></div></div>
      <div class="miss-row">${missText}${diagBadge}</div>
      <div class="show-btns">
        ${miss.length ? `<button class="sm primary" onclick='fillMissingShow(this, ${showArg}, ${r.season || 1})'>🎯 精准补缺</button>` : `<button class="sm" onclick='grabShow(this, ${showArg}, ${r.season || 1}, false)'>🔍 搜番</button>`}
        <button class="sm" onclick='subShow(this, ${showArg})'>💬 重配中字</button>
        <button class="sm" onclick='introShow(this, ${showArg})'>⏭️ 跳过片头</button>
      </div>
    </div>`;
  }).join('');
}

function switchQueueTab(tab) {
  activeQueueTab = tab;
  for (const k of ['active', 'dead_seed', 'runs']) {
    document.getElementById('qtab-' + k).classList.toggle('active', k === tab);
  }
  renderQueue();
}

const JOB_LABELS = {
  daily: '每日搜片', organize: '整理入库', fill_missing: '缺集补抓',
  heal: '死种自愈', subtitles: '字幕补全', intro_skip: '片头跳过',
};
const TRIGGER_LABELS = {
  airing_turbo: '放送抢更', cockpit_missing: '手动补缺', auto_missing: '自动轮转补缺',
  auto_healer: '自动死种自愈', cron: '定时巡检', new_subscribe: '新订阅秒搜',
  cockpit: '驾驶舱手动', assistant_missing: 'AI管家补缺', ui_switch: '手动换源',
  manual: '手动触发', fill_missing: '缺集补抓',
};

function renderQueue() {
  if (!stateData) return;
  const qCnt = (stateData.queue_tasks || []).length;
  const dCnt = (stateData.dead_seed_tasks || []).length;
  const rCnt = (stateData.recent_runs || []).length;
  document.getElementById('qtab-active').textContent = `待整理队列 ${qCnt}`;
  document.getElementById('qtab-dead_seed').textContent = `已自愈死种 ${dCnt}`;
  document.getElementById('qtab-runs').textContent = `最近运行流水 ${rCnt}`;

  const wrap = document.getElementById('queueTableWrap');
  if (activeQueueTab === 'runs') {
    const runs = stateData.recent_runs || [];
    if (!runs.length) { wrap.innerHTML = '<div style="color:var(--muted);padding:10px;">暂无运行记录</div>'; return; }
    wrap.innerHTML = `<table><thead><tr><th>时间</th><th>作业</th><th>触发源</th><th>结果</th><th>提交/入库</th><th>备注</th></tr></thead><tbody>` +
      runs.map(r => `<tr>
        <td class="mono">${esc(r.finished_at)}</td>
        <td><b>${esc(JOB_LABELS[r.job] || r.job)}</b></td>
        <td class="mono">${esc(TRIGGER_LABELS[r.trigger] || r.trigger || '后台调度')}</td>
        <td><span class="pill ${r.ok ? 'ok' : 'bad'}">${r.ok ? '成功' : '异常'}</span></td>
        <td>提交 ${r.submitted || 0} / 入库 ${r.organized || r.moved || 0}</td>
        <td class="trunc" title="${esc(r.error || r.emby || '')}">${esc(r.error || r.emby || '-')}</td>
      </tr>`).join('') + `</tbody></table>`;
    return;
  }

  const list = activeQueueTab === 'dead_seed' ? (stateData.dead_seed_tasks || []) : (stateData.queue_tasks || []);
  if (!list.length) {
    wrap.innerHTML = `<div style="color:var(--muted); font-size:13px; padding:12px;">${activeQueueTab === 'dead_seed' ? '暂无死种拉黑记录。' : '当前待整理队列清爽无积压！'}</div>`;
    return;
  }
  const timeHdr = activeQueueTab === 'dead_seed' ? '拉黑时间' : '冷却';
  const actHdr = activeQueueTab === 'dead_seed' ? '状态' : '救援操作';
  wrap.innerHTML = `<table><thead><tr><th>番剧 / 季集</th><th>种子标题</th><th>原因 / 状态</th><th>${timeHdr}</th><th>${actHdr}</th></tr></thead><tbody>` +
    list.map(t => {
      const epTag = t.episode ? `S${String(t.season||1).padStart(2,'0')}E${String(t.episode).padStart(2,'0')}` : `S${String(t.season||1).padStart(2,'0')}整包`;
      const waitTxt = t.backoff_remaining_s > 0 ? `${Math.ceil(t.backoff_remaining_s / 60)}m` : '随时可扫';
      const healedTime = String(t.healed_at || '').replace('T', ' ').slice(5, 16) || '-';
      const ih = esc(t.infohash);
      return `<tr>
        <td><b>${esc(t.show)}</b> <span class="mono">${esc(epTag)}</span></td>
        <td class="trunc" title="${esc(t.title)}">${esc(t.title)}<div class="mono">${ih.slice(0,12)}…</div></td>
        <td><span class="pill ${t.status === 'dead_seed' ? 'bad' : 'warn'}">${esc(t.reason || t.status)}</span></td>
        <td class="mono">${activeQueueTab === 'dead_seed' ? esc(healedTime) : waitTxt}</td>
        <td style="white-space:nowrap;">
          ${activeQueueTab === 'active' ? `
            <button class="sm primary" onclick="taskAct('${ih}','switch_source')">🔄 换源重抓</button>
            <button class="sm" onclick="taskAct('${ih}','retry_now')">⚡ 立即重试</button>
            <button class="sm danger" onclick="taskAct('${ih}','archive')">🗑️ 归档</button>
          ` : `<span class="mono">已拉黑防重下</span>`}
        </td>
      </tr>`;
    }).join('') + `</tbody></table>`;
}

let _fastPollTimer = null;
function startLiveStatusPoll() {
  stopLiveStatusPoll();
  _fastPollTimer = setInterval(async () => {
    try {
      const st = await api('/status');
      document.getElementById('stateText').textContent = `${st.state || '运行中'} · ${st.progress || ''}`;
    } catch (_) {}
  }, 2000);
}
function stopLiveStatusPoll() {
  if (_fastPollTimer) { clearInterval(_fastPollTimer); _fastPollTimer = null; }
}
async function withBtnLoading(btn, loadingText, fn) {
  const orig = btn ? btn.innerHTML : '';
  if (btn) { btn.disabled = true; btn.textContent = loadingText; }
  startLiveStatusPoll();
  try {
    return await fn();
  } finally {
    stopLiveStatusPoll();
    if (btn) { btn.disabled = false; btn.innerHTML = orig; }
  }
}

async function triggerJob(job) {
  toast(`已派发后台任务：${JOB_LABELS[job] || job}，顶部状态栏将实时更新进度...`);
  startLiveStatusPoll();
  const r = await api(`/run?job=${encodeURIComponent(job)}`, {method: 'POST'});
  toast(r.message || (r.ok ? `任务 ${JOB_LABELS[job] || job} 已启动` : r.error));
  setTimeout(() => { stopLiveStatusPoll(); loadCockpit(false); }, 12000);
}
async function grabShow(btn, show, season, sw) {
  toast(`正在多源检索：${show} S${season}...`);
  await withBtnLoading(btn, '⏳ 搜片中...', async () => {
    const r = await api('/api/show/grab', {method: 'POST', body: JSON.stringify({show, season, switch_source: sw})});
    const subCnt = (r.submitted || []).length;
    toast(r.ok ? `${show} 搜片完成：新提交 ${subCnt} 条离线` : (`搜片失败：${r.error}`), 6000);
    await loadCockpit(false);
  });
}
async function fillMissingShow(btn, show, season) {
  toast(`正在五层精准补缺：${show} S${season}（云端自愈 → 5源中字 → BDRip降级）...`, 8000);
  await withBtnLoading(btn, '⏳ 补缺中...', async () => {
    const r = await api('/api/missing/fill', {method: 'POST', body: JSON.stringify({show, season, allow_raw_fallback: true, max_shows: 1})});
    if (!r.ok) {
      toast(`精准补缺失败：${r.error}`, 6000);
    } else {
      const subCnt = (r.submitted || []).length;
      const healCnt = r.healed_strms || 0;
      const ps = (r.per_show || [])[0] || {};
      const foundCnt = ps.torrents_found || 0;
      const reasons = [...new Set((r.notes || []).map(n => n.reason).filter(Boolean))].slice(0, 2).join(' / ');
      const extra = reasons ? `（${reasons}）` : '';
      toast(`${show} S${season} 补缺完成：云端自愈 ${healCnt} 集 · 5源搜到 ${foundCnt} 条 · 新提交 ${subCnt} 条${extra}`, 7500);
    }
    await loadCockpit(false);
  });
}
async function subShow(btn, show) {
  toast(`正在为 ${show} 检索简中外挂字幕...`);
  await withBtnLoading(btn, '⏳ 配字幕...', async () => {
    const r = await api('/api/show/subtitles', {method: 'POST', body: JSON.stringify({target: show, force: true})});
    toast(r.ok ? `${show} 字幕重配完成：写入 ${r.written || 0} 集` : (`字幕补全失败：${r.error}`), 5500);
    await loadCockpit(false);
  });
}
async function introShow(btn, show) {
  toast(`正在为 ${show} 同步 Emby 片头片尾跳过...`);
  await withBtnLoading(btn, '⏳ 同步中...', async () => {
    const r = await api('/api/show/intro_skip', {method: 'POST', body: JSON.stringify({target: show, force: false})});
    toast(r.ok ? `${show} 片头跳过同步完成：新增 ${r.written || 0} 集` : (`同步失败：${r.error}`), 5500);
    await loadCockpit(false);
  });
}
async function taskAct(infohash, action) {
  toast(`正在对任务 ${infohash.slice(0,8)} 执行 ${action}...`);
  const r = await api(`/api/tasks/${encodeURIComponent(infohash)}/action`, {method: 'POST', body: JSON.stringify({action})});
  toast(r.ok ? `操作成功：${action}` : (`操作失败：${r.error}`));
  loadCockpit(false);
}

function appendMsg(role, text, tools = []) {
  const log = document.getElementById('chatLog');
  const div = document.createElement('div');
  div.className = 'msg ' + (role === 'user' ? 'user' : 'bot');
  let badgeHtml = '';
  if (tools && tools.length) {
    badgeHtml = `<div class="tool-badges">` + tools.map(t => `<span class="tool-badge">⚡ ${esc(t.tool)} ${t.ok === false ? '✗' : '✓'}</span>`).join('') + `</div>`;
  }
  div.innerHTML = badgeHtml + `<div>${esc(text)}</div>`;
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
  return div;
}
function quickAsk(q) {
  document.getElementById('chatInput').value = q;
  sendChat(new Event('submit'));
}
async function sendChat(ev) {
  ev.preventDefault();
  const inp = document.getElementById('chatInput');
  const btn = document.getElementById('chatSendBtn');
  const text = inp.value.trim();
  if (!text) return;
  inp.value = '';
  appendMsg('user', text);
  btn.disabled = true;
  const thinking = appendMsg('bot', '正在调用 Cursor 模型与工具链分析处理...');
  const model = document.getElementById('modelSelect').value;
  try {
    const r = await api('/api/assistant', {
      method: 'POST',
      body: JSON.stringify({message: text, history: chatHistory, model})
    });
    thinking.remove();
    if (r.ok) {
      appendMsg('bot', r.reply, r.tool_traces || []);
      chatHistory.push({role: 'user', content: text}, {role: 'assistant', content: r.reply});
      if (chatHistory.length > 12) chatHistory = chatHistory.slice(-12);
      if ((r.tool_traces || []).length) loadCockpit(false);
    } else {
      appendMsg('bot', '⚠️ ' + (r.error || '请求失败'));
    }
  } catch (e) {
    thinking.remove();
    appendMsg('bot', '⚠️ 请求出错：' + e.message);
  } finally {
    btn.disabled = false;
  }
}

initDayTabs();
loadCockpit(false);
setInterval(() => loadCockpit(false), 20000);
</script>
</body>
</html>
"""
