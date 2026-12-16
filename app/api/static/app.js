/* Steam Supply Bot · Web 控制台
 * 纯原生 JS，无框架、无外部依赖 —— 断网也能用。
 */
'use strict';

// ══════════════════════════════════════════════
// 基础工具
// ══════════════════════════════════════════════
const $ = (id) => document.getElementById(id);
const el = (tag, cls, html) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (html !== undefined) n.innerHTML = html;
  return n;
};
const esc = (s) => String(s ?? '').replace(/[&<>"']/g,
  (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const fmt = (n, d = 2) => (n === null || n === undefined || isNaN(n))
  ? '-' : Number(n).toLocaleString('zh-CN',
    { minimumFractionDigits: d, maximumFractionDigits: d });
const pct = (n, d = 2) => (n === null || n === undefined || isNaN(n))
  ? '-' : (Number(n) * 100).toFixed(d) + '%';
const signed = (n, d = 2) => {
  if (n === null || n === undefined || isNaN(n)) return '-';
  const v = Number(n);
  return (v >= 0 ? '+' : '') + fmt(v, d);
};
const clsOf = (n) => Number(n) > 0 ? 'pos' : (Number(n) < 0 ? 'neg' : 'dim');
const nowTs = () => new Date().toLocaleString('zh-CN', { hour12: false });

async function api(path, opt) {
  let r;
  try { r = await fetch(path, opt); }
  catch (e) {
    if (window.__showErr) window.__showErr('[网络] ' + path + ' → ' + e.message);
    throw e;
  }
  let body = null;
  const txt = await r.text();
  try { body = txt ? JSON.parse(txt) : null; } catch { body = { raw: txt }; }
  if (!r.ok) {
    const msg = (body && (body.detail || body.message)) || `HTTP ${r.status}`;
    const err = new Error(typeof msg === 'string' ? msg : JSON.stringify(msg));
    if (window.__showErr) window.__showErr('[API ' + r.status + '] ' + path + ' → ' + err.message);
    throw err;
  }
  return body;
}
const post = (path, data) => api(path, {
  method: 'POST',
  headers: { 'Content-Type': 'application/json', 'X-Venue-Write': '1' },
  body: JSON.stringify(data || {})
});
const del = (path) => api(path, {
  method: 'DELETE', headers: { 'X-Venue-Write': '1' }
});

// ══════════════════════════════════════════════
// 标签页
// ══════════════════════════════════════════════
const TAB_BOOT = {
  overview: loadOverview,
  account: loadAccounts,
  venues: loadVenues,
  collect: () => {},
  backtest: () => {},
  select: () => {},
  execute: loadGuards,
  // 延迟一个 tick：loadInventory 用了文件末尾的 let/const 声明，
  // 直接同步调用会撞上 TDZ（Cannot access before initialization）
  inventory: () => setTimeout(() => { try { loadInventory(false); } catch (e) { console.error(e); } }, 30),
  paper: () => setTimeout(() => { try { loadPaper(); } catch (e) { console.error(e); } }, 30),
  assets: loadAssets,
  settings: loadConfig,
};
let currentTab = 'overview';

// 每个页签的「主操作」，供 ?autorun=1 使用
// 恢复上一次任务结果 —— 刷新页面 / 换标签回来时不至于白屏
const RESTORE = {
  select: { kind: 'select', render: (t) => renderSelect(t) },
  backtest: { kind: 'backtest', render: (t) => renderBacktest(t) },
};

async function restoreLastResult(tab) {
  const cfg = RESTORE[tab];
  if (!cfg) return;
  try {
    const d = await api('/api/console/tasks?limit=5&kind=' + cfg.kind);
    const t = (d.tasks || []).find((x) => x.status === 'done');
    if (!t) return;
    const full = await api('/api/console/tasks/' + t.id + '?log_tail=1');
    if (full && full.result && Object.keys(full.result).length) {
      cfg.render(full);
    }
  } catch (e) { /* 没有历史就静默 */ }
}

const AUTORUN = {
  select: () => doSelect(),
  backtest: () => doBacktest(),
  collect: () => doCollectSync(),
  account: () => loadAccounts(),
  venues: () => loadVenues(),
  assets: () => loadAssets(),
  settings: () => loadConfig(),
};

function initTabs() {
  $('tabs').addEventListener('click', (e) => {
    const b = e.target.closest('button[data-tab]');
    if (!b) return;
    switchTab(b.dataset.tab);
  });
  const qs = new URLSearchParams(location.search);
  const want = qs.get('tab');
  if (want && TAB_BOOT[want]) switchTab(want);
  else TAB_BOOT.overview();

  // ?autorun=1 自动触发当前页的主操作（截图 / 演示 / 书签直达用）
  if (qs.get('autorun') === '1') {
    const auto = AUTORUN[currentTab];
    if (auto) setTimeout(auto, 600);
  } else {
    setTimeout(() => restoreLastResult(currentTab), 400);
  }
}

function switchTab(name) {
  if (!TAB_BOOT[name]) return;
  currentTab = name;
  document.querySelectorAll('#tabs button').forEach((b) =>
    b.classList.toggle('on', b.dataset.tab === name));
  document.querySelectorAll('section.tab').forEach((s) =>
    s.classList.toggle('on', s.id === 'tab-' + name));
  history.replaceState(null, '', '?tab=' + name);
  try { TAB_BOOT[name](); } catch (e) { console.error(e); }
  setTimeout(() => restoreLastResult(name), 350);
}

// ══════════════════════════════════════════════
// 任务系统（前端侧）
// ══════════════════════════════════════════════
let currentTask = null;
let pollTimer = null;

function showTaskbar(title) {
  $('taskbar').classList.add('show');
  $('tbTitle').textContent = title;
  $('tbProgress').className = 'progress';
  $('tbProgress').firstElementChild.style.width = '0%';
  $('tbPct').textContent = '0%';
  $('tbMsg').textContent = '';
  $('tbLog').innerHTML = '';
  $('tbCancel').disabled = false;
}

function hideTaskbar() {
  $('taskbar').classList.remove('show');
}

function appendLogs(logs, replace) {
  const box = $('tbLog');
  if (replace) box.innerHTML = '';
  const start = replace ? 0 : box.childElementCount;
  logs.slice(start).forEach((l) => {
    const d = el('div', 'logline ' + l.level);
    d.innerHTML = `<span class="t">${l.t.toFixed(1)}s</span>${esc(l.msg)}`;
    box.appendChild(d);
  });
  box.scrollTop = box.scrollHeight;
}

/**
 * 启动一个任务并跟踪到结束。
 * onDone(task) 里拿 task.result。
 */
async function runTask(kind, params, title, onDone) {
  if (currentTask) {
    alert('已有任务在跑，等它结束或先取消');
    return;
  }
  showTaskbar(title);
  let task;
  try {
    task = await post('/api/console/tasks/' + kind, { params: params || {} });
  } catch (e) {
    finishTask({ status: 'failed', error: e.message }, onDone);
    return;
  }
  currentTask = task;
  pollTask(task.id, onDone);
}

function finishTask(task, onDone) {
  const bar = $('tbProgress');
  bar.className = 'progress ' + (task.status === 'done' ? 'done'
    : task.status === 'failed' ? 'failed' : '');
  $('tbPct').textContent = task.status === 'done' ? '100%'
    : (task.status === 'failed' ? '失败' : task.status);
  $('tbTitle').textContent = (task.title || '任务') + ' · ' + task.status;
  if (task.error) {
    const d = el('div', 'logline ERROR', esc(task.error));
    $('tbLog').appendChild(d);
    $('tbLog').scrollTop = $('tbLog').scrollHeight;
  }
  $('tbCancel').disabled = true;
  const t = currentTask;
  currentTask = null;
  if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
  if (onDone) { try { onDone(task); } catch (e) { console.error(e); } }
  refreshBadges();
}

function pollTask(id, onDone) {
  const tick = async () => {
    try {
      const t = await api('/api/console/tasks/' + id + '?log_tail=400');
      $('tbProgress').firstElementChild.style.width = (t.progress * 100) + '%';
      $('tbPct').textContent = Math.round(t.progress * 100) + '%';
      $('tbMsg').textContent = t.message || '';
      appendLogs(t.logs, true);
      if (t.status === 'pending' || t.status === 'running') {
        pollTimer = setTimeout(tick, 700);
      } else {
        finishTask(t, onDone);
      }
    } catch (e) {
      $('tbMsg').textContent = '轮询失败: ' + e.message;
      pollTimer = setTimeout(tick, 2000);
    }
  };
  tick();
}

async function cancelCurrent() {
  if (!currentTask) return;
  $('tbCancel').disabled = true;
  try {
    await post('/api/console/tasks/' + currentTask.id + '/cancel');
    $('tbMsg').textContent = '正在取消…';
  } catch (e) { alert(e.message); }
}

// ══════════════════════════════════════════════
// 顶部徽章
// ══════════════════════════════════════════════
async function refreshBadges() {
  try {
    const s = await api('/api/console/state');
    const m = $('modeBadge');
    m.textContent = s.env.dry_run ? 'DRY_RUN 只算不下单' : 'LIVE 真实下单';
    m.className = 'badge ' + (s.env.dry_run ? 'b-warn' : 'b-live');
    $('dbBadge').textContent = s.env.db;
    $('dbBadge').className = 'badge b-ok';
    $('accBadge').textContent = `账号 ${s.accounts_ready}/${s.accounts.length}`;
    $('accBadge').className = 'badge ' + (s.accounts_ready ? 'b-ok' : '');
    $('venueBadge').textContent = `平台 ${s.venues.bound}/${s.venues.total}`;
    $('venueBadge').className = 'badge ' + (s.venues.bound ? 'b-ok' : '');
    $('clock').textContent = nowTs();
    window.__state = s;
  } catch (e) { /* 服务刚起或已关 */ }
}

async function refreshAll() {
  await refreshBadges();
  try { await TAB_BOOT[currentTab](); } catch (e) { console.error(e); }
}

// ══════════════════════════════════════════════
// 概览
// ══════════════════════════════════════════════
async function loadOverview() {
  const s = await api('/api/console/state');
  const kv = (node, obj) => {
    node.innerHTML = Object.entries(obj)
      .map(([k, v]) => `<span>${esc(k)}</span><span>${v}</span>`).join('');
  };
  kv($('ovEnv'), {
    Python: '3.13+',
    'DRY_RUN': s.env.dry_run ? '<b class="pos">是</b>（只算不下单）' : '<b class="neg">否</b>（真实下单）',
    '数据库': s.env.db,
    AppID: s.env.appid,
    '币种': s.env.currency,
    '凭据服务': s.env.keyring_service,
  });
  kv($('ovDb'), {
    '行情 tick': fmt(s.db.ticks, 0) + ' 条',
    '标的': s.db.items,
    '订单': s.db.orders,
    '日分区': s.db.partitions,
    COOLDOWN: s.db.assets.COOLDOWN || 0,
    AVAILABLE: s.db.assets.AVAILABLE || 0,
    LISTED: s.db.assets.LISTED || 0,
    SOLD: s.db.assets.SOLD || 0,
  });
  kv($('ovFees'), {
    'Steam 手续费': pct(s.fees.steam),
    '平台手续费': pct(s.fees.platform),
    '余额折扣': pct(s.fees.balance_discount),
    '日资金成本': s.fees.daily_rate,
    '持仓天数': s.fees.hold_days,
    'MIN_ROI': pct(s.fees.min_roi),
    'MIN_年化': pct(s.fees.min_annualized),
  });

  const tasks = await api('/api/console/tasks?limit=8');
  const box = $('ovTasks');
  if (!tasks.tasks.length) {
    box.className = 'empty';
    box.textContent = '还没有任务';
  } else {
    box.className = '';
    box.innerHTML = `<table><tr><th>类型</th><th>状态</th><th>耗时</th>
      <th>说明</th><th></th></tr>` + tasks.tasks.map((t) => `
      <tr><td>${esc(t.title)}</td>
      <td class="${t.status === 'done' ? 'pos' : t.status === 'failed' ? 'neg' : 'dim'}">${t.status}</td>
      <td class="num">${t.elapsed}s</td>
      <td title="${esc(t.message)}">${esc((t.message || '').slice(0, 70))}</td>
      <td><button onclick="openTask('${t.id}')">日志</button></td></tr>`).join('')
      + '</table>';
  }
}

async function openTask(id) {
  try {
    const t = await api('/api/console/tasks/' + id + '?log_tail=400');
    showTaskbar(t.title + ' · ' + t.status);
    $('tbProgress').firstElementChild.style.width = (t.progress * 100) + '%';
    $('tbPct').textContent = Math.round(t.progress * 100) + '%';
    $('tbMsg').textContent = t.message || '';
    appendLogs(t.logs, true);
    $('tbCancel').disabled = !(t.status === 'pending' || t.status === 'running');
  } catch (e) { alert(e.message); }
}

async function doInit() {
  $('btnInit').disabled = true;
  runTask('init', { days: 3 }, '初始化数据库', async (t) => {
    $('btnInit').disabled = false;
    if (t.status === 'done') await refreshBadges();
    switchTab('overview');
  });
}

// ══════════════════════════════════════════════
// Steam 账号
// ══════════════════════════════════════════════
async function loadAccounts() {
  const d = await api('/api/console/accounts');
  const box = $('accList');
  if (!d.accounts.length) {
    box.className = 'empty';
    box.textContent = '还没有账号';
    return;
  }
  box.className = '';
  box.innerHTML = `<table><tr><th>账号</th><th>cookie</th><th>状态</th>
    <th>proxy_id</th><th>代理</th><th></th></tr>` + d.accounts.map((a) => `
    <tr>
      <td><b>${esc(a.account)}</b></td>
      <td>${a.cookies_present}/${a.cookies_total}</td>
      <td class="${a.ready ? 'pos' : 'dim'}">${a.ready ? '就绪' : '缺 cookie'}</td>
      <td class="dim">${esc(a.proxy_id)}</td>
      <td class="dim">${a.proxy_url ? esc(a.proxy_url) : '直连'}</td>
      <td>${a.ready ? `<button class="danger" onclick="doUnbind('${esc(a.account)}')">解绑</button>` : ''}</td>
    </tr>`).join('') + '</table>';
}

let SCAN = null;

async function doBrowserScan() {
  const btn = $('btnScan');
  btn.disabled = true;
  $('scanResult').innerHTML = '<div class="dim">扫描中…</div>';
  try {
    const d = await api('/api/console/accounts/browser-scan');
    SCAN = d;
    renderScan(d);
  } catch (e) {
    $('scanResult').innerHTML = `<div class="errbox">扫描失败: ${esc(e.message)}</div>`;
  }
  btn.disabled = false;
}

function renderScan(d) {
  const box = $('scanResult');
  const running = Object.entries(d.running || {})
    .filter(([, n]) => n > 0).map(([k, n]) => `${k}(${n} 进程)`);
  let out = '';

  if (d.found && d.found.length) {
    out += `<div class="okbox">✓ 找到 ${d.found.length} 份可用 cookie</div>`;
    out += `<table><tr><th>来源</th><th>steamLoginSecure</th><th>sessionid</th>
      <th>browserid</th><th></th></tr>`;
    d.found.forEach((f, i) => {
      const L = f.lengths || {};
      out += `<tr>
        <td><b>${esc(f.label)}</b></td>
        <td class="num">${L.steamLoginSecure || 0} 字符</td>
        <td class="num">${L.sessionid || 0}</td>
        <td class="num">${L.browserid || 0}</td>
        <td><button class="primary" onclick="doBrowserImport(${i})">用这份导入</button></td>
      </tr>`;
    });
    out += '</table>';
  } else {
    out += `<div class="warnbox">${esc(d.hint || '没找到可用 cookie')}</div>`;
    if (running.length) {
      out += `<div class="dim" style="font-size:11.5px;margin-top:8px">
        浏览器正在运行时会独占 Cookies 文件，这是浏览器的保护机制，
        不是权限问题。两条路：
        <br>· <b>关掉浏览器后点下面「重新扫描」</b>（Chromium 会保存会话，重开后标签页还在）
        <br>· 或者用右边的手工粘贴表单</div>
        <div class="btnrow" style="margin-top:10px">
          <button onclick="doBrowserScan()">重新扫描</button>
          <button onclick="doBrowserImport(0, 180)">关掉浏览器后自动等待导入</button>
        </div>`;
    }
  }

  if (d.blocked && d.blocked.length) {
    out += `<div class="hr"></div><div class="dim" style="font-size:11px">读到了但用不了的：</div>`;
    d.blocked.forEach((b) => {
      out += `<div class="dim" style="font-size:11px">· ${esc(b.label)} — ${esc(b.warning)}</div>`;
    });
  }
  box.innerHTML = out;
}

function doBrowserImport(idx, waitSeconds) {
  const d = SCAN || {};
  const pick = (d.found && d.found[idx]) ? d.found[idx].label : null;
  const account = ($('accName').value || 'acc1').trim();
  const proxy = ($('accProxy').value || '').trim() || null;
  runTask('account_import_browser', {
    account: account,
    proxy: proxy,
    wait_seconds: waitSeconds || 0,
    write: true,
    pick: pick,
  }, '从浏览器导入 ' + account, async (t) => {
    if (t.status === 'done') {
      const r = t.result || {};
      let msg = `账号 ${r.account} 导入成功\n来源: ${r.source}`;
      if (r.wallet !== null && r.wallet !== undefined) {
        msg += `\n钱包余额 ${fmt(r.wallet)} · 币种 ${r.currency_label}`;
      }
      if (r.currency_mismatch) {
        msg += `\n\n⚠ 钱包币种 ${r.currency} 与 .env 的 STEAM_CURRENCY=`
             + `${r.expected_currency} 不一致，去「设置」改一下`;
      }
      alert(msg);
      await loadAccounts();
      await refreshBadges();
      await doBrowserScan();
    } else if (t.error) {
      $('scanResult').innerHTML = `<div class="errbox">${esc(t.error)}</div>`;
    }
  });
}

async function onHarUpload(e) {
  const f = e.target.files && e.target.files[0];
  if (!f) return;
  const box = $('harMsg');
  box.innerHTML = `<div class="dim">正在解析 ${esc(f.name)}（${Math.round(f.size / 1024)} KB）…</div>`;
  const fd = new FormData();
  fd.append('file', f);
  fd.append('account', ($('accName').value || 'acc1').trim());
  fd.append('proxy', ($('accProxy').value || '').trim());
  fd.append('bind', 'true');
  try {
    const r = await fetch('/api/console/accounts/import-har', { method: 'POST', body: fd });
    const d = await r.json();
    if (!r.ok) {
      box.innerHTML = `<div class="errbox">${esc(d.detail || ('HTTP ' + r.status))}</div>`;
      return;
    }
    if (!d.ok) {
      box.innerHTML = `<div class="warnbox">${esc(d.hint)}<br>
        条目 ${d.stats.entries} / steam ${d.stats.steam_entries} /
        带 Cookie 头 ${d.stats.with_cookie_header}
        ${d.missing.length ? '<br>缺：' + d.missing.join(', ') : ''}</div>`;
      return;
    }
    const f2 = d.found || {};
    box.innerHTML = `<div class="okbox">✓ 从 HAR 解析出 3 个 cookie
      （steamLoginSecure ${f2.steamLoginSecure || 0} 字符），正在绑定…</div>`;
    if (d.task) pollTask(d.task.id, async (t) => {
      if (t.status === 'done') {
        const x = t.result || {};
        let m = `账号 ${x.account} 绑定成功`;
        if (x.wallet != null) m += `\n钱包余额 ${fmt(x.wallet)} · ${x.currency_label}`;
        if (x.currency_mismatch) m += `\n\n⚠ 币种 ${x.currency} 与 STEAM_CURRENCY=${x.expected_currency} 不一致`;
        alert(m);
        await loadAccounts();
        await refreshBadges();
      }
      box.innerHTML = t.status === 'done'
        ? '<div class="okbox">✓ 已绑定</div>'
        : `<div class="errbox">${esc(t.error || t.status)}</div>`;
    });
  } catch (err) {
    box.innerHTML = `<div class="errbox">上传失败: ${esc(err.message)}</div>`;
  }
}

let parseTimer = null;
function onCookiePaste() {
  const txt = $('cookieHeader').value;
  if (parseTimer) clearTimeout(parseTimer);
  if (!txt.trim()) { $('parseMsg').innerHTML = ''; return; }
  parseTimer = setTimeout(async () => {
    try {
      const d = await post('/api/console/accounts/cookie-parse', { text: txt });
      const f = d.found || {};
      if (d.ok) {
        // 解析成功 → 回填到三个框（用户看得见，也能改）
        // 不覆盖三个输入框 —— 让用户看到的是自己粘的原文
        $('ckLogin').value = '';
        $('ckSession').value = '';
        $('ckBrowser').value = '';
        $('parseMsg').innerHTML =
          `<div class="okbox" style="margin:0">✓ 解析出 3 个 cookie`
          + `（steamLoginSecure ${f.steamLoginSecure} 字符）`
          + `，可以直接点「绑定并验证」</div>`;
      } else {
        $('parseMsg').innerHTML =
          `<div class="warnbox" style="margin:0">${esc(d.hint)}`
          + `<br>共解析到 ${d.total_parsed} 个键值对</div>`;
      }
    } catch (e) {
      $('parseMsg').innerHTML =
        `<div class="errbox" style="margin:0">解析失败: ${esc(e.message)}</div>`;
    }
  }, 400);
}

async function doBindAccount() {
  const btn = $('btnBindAcc');
  const header = ($('cookieHeader').value || '').trim();
  const data = {
    account: $('accName').value.trim() || 'acc1',
    proxy: $('accProxy').value.trim() || null,
  };
  if (header) {
    data.cookie_header = header;
  } else {
    data.steam_login_secure = $('ckLogin').value;
    data.sessionid = $('ckSession').value;
    data.browserid = $('ckBrowser').value;
    const miss = ['steam_login_secure', 'sessionid', 'browserid']
      .filter((k) => !String(data[k] || '').trim());
    if (miss.length) {
      alert('要么在上面「① 粘贴整段 Cookie」，要么把下面三个值都填上');
      return;
    }
  }

  btn.disabled = true;
  runTask('account_bind', data, '绑定 Steam 账号 ' + data.account, async (t) => {
    btn.disabled = false;
    if (t.status === 'done') {
      const r = t.result || {};
      let msg = `账号 ${r.account} 绑定成功`;
      if (r.wallet !== null && r.wallet !== undefined) {
        msg += `\n钱包余额 ${fmt(r.wallet)} · 币种 ${r.currency_label}`;
      }
      if (r.currency_mismatch) {
        msg += `\n\n⚠ 钱包币种 ${r.currency} 与 .env 里 STEAM_CURRENCY=${r.expected_currency} 不一致，`;
        msg += `\n去「设置」把 STEAM_CURRENCY 改成 ${r.currency}，否则价格会算错`;
      }
      alert(msg);
      $('cookieHeader').value = '';
      $('parseMsg').innerHTML = '';
      $('ckLogin').value = '';
      $('ckSession').value = '';
      $('ckBrowser').value = '';
      await loadAccounts();
      await refreshBadges();
    }
  });
}

async function doCheckAccounts() {
  const btn = $('btnCheckAcc');
  btn.disabled = true;
  runTask('account_check', {}, '校验账号', async (t) => {
    btn.disabled = false;
    if (t.status !== 'done') return;
    const rows = (t.result.accounts || []);
    if (!rows.length) { alert('没有账号可校验'); return; }
    alert(rows.map((r) => r.ok
      ? `✓ ${r.account} 有效 · 余额 ${fmt(r.wallet)}`
      : `✗ ${r.account} [${r.stage}] ${r.reason}`).join('\n'));
  });
}

async function doUnbind(account) {
  if (!confirm(`确认解绑 ${account}？cookie 将从凭据管理器删除`)) return;
  try {
    const r = await del('/api/console/accounts/' + encodeURIComponent(account));
    alert(r.message);
    await loadAccounts();
    await refreshBadges();
  } catch (e) { alert(e.message); }
}

// ══════════════════════════════════════════════
// 平台 API
// ══════════════════════════════════════════════
let VENUES = {};

async function loadVenues() {
  const box = $('venueList');
  try {
    const d = await api('/api/venues');
    VENUES = {};
    (d.venues || []).forEach((v) => { VENUES[v.venue] = v; });
    box.className = '';
    box.innerHTML = (d.venues || []).map(venueRow).join('')
      || '<span class="empty">没有可用平台</span>';
  } catch (e) {
    box.className = 'errbox';
    box.textContent = '加载失败: ' + e.message;
  }
}

function venueRow(v) {
  const masked = Object.entries(v.masked || {})
    .map(([k, val]) => `<span class="mk">${esc(k)}=${esc(val)}</span>`).join('')
    || '<span class="mk">无凭证</span>';
  return `<div class="vrow">
    <div class="vhead">
      <span class="vname">${esc(v.name)}</span>
      <span class="badge ${v.bound ? 'b-ok' : ''}">${v.bound ? '已绑定' : '未绑定'}</span>
      <span class="vurl">${esc(v.base_url || '（未设 base_url）')}</span>
      <span class="vacts">
        <button onclick="showBind('${v.venue}')">${v.bound ? '改绑' : '绑定'}</button>
        <button onclick="testVenue('${v.venue}')">测试</button>
        ${v.bound ? `<button class="danger" onclick="unbindVenue('${v.venue}')">解绑</button>` : ''}
        <button onclick="signPreview('${v.venue}')">看签名</button>
      </span>
    </div>
    <div class="vmeta">${masked}${v.note ? ' · ' + esc(v.note) : ''}</div>
    <div id="vb-${v.venue}"></div>
    <div class="vres" id="vr-${v.venue}"></div>
  </div>`;
}

function setRes(venue, kind, msg) {
  const node = $('vr-' + venue);
  if (!node) return;
  const tag = kind === 'ok' ? 't-ok' : kind === 'bad' ? 't-bad' : 't-warn';
  const label = kind === 'ok' ? '成功' : kind === 'bad' ? '失败' : '注意';
  node.innerHTML = `<span class="tag ${tag}">${label}</span>${msg}`;
}

function showBind(venue) {
  const v = VENUES[venue];
  if (!v) return;
  const wrap = $('vb-' + venue);
  wrap.innerHTML = `<form class="vform" onsubmit="submitBind(event,'${venue}')"
      style="display:grid;gap:9px;margin-top:11px;border-top:1px dashed var(--line);padding-top:11px">
    ${(v.fields || []).map((f) => `
      <div class="field" style="margin:0">
        <label>${esc(f.label)}${f.required ? '<b>*</b>' : ''}</label>
        <input name="${esc(f.key)}" type="${f.secret ? 'password' : 'text'}"
               placeholder="${esc(f.placeholder || '')}" autocomplete="off" spellcheck="false"
               ${f.required ? 'required' : ''}>
        ${f.hint ? `<small>${esc(f.hint)}</small>` : ''}
      </div>`).join('')}
    <div class="btnrow">
      <button type="submit" class="primary">保存并测试</button>
      <button type="button" onclick="closeVB('${venue}')">取消</button>
    </div>
  </form>`;
  setRes(venue, 'warn', '');
  $('vr-' + venue).innerHTML = '';
}

function closeVB(venue) { $('vb-' + venue).innerHTML = ''; }

async function submitBind(e, venue) {
  e.preventDefault();
  const values = {};
  new FormData(e.target).forEach((val, k) => {
    const s = String(val).trim();
    if (s) values[k] = s;
  });
  if (!Object.keys(values).length) { setRes(venue, 'warn', '没有填任何字段'); return; }
  setRes(venue, 'warn', '正在保存并测试连通性…');
  try {
    const d = await post(`/api/venues/${venue}/bind`, { values });
    if (!d.ok) { setRes(venue, 'bad', esc(d.message || '保存失败')); return; }
    const t = d.test || {};
    const extra = t.ok ? `连通性通过 · ${t.latency_ms || 0} ms`
      : `连通性失败 [${esc(t.stage || '?')}] ${esc(t.message || '')}`;
    setRes(venue, t.ok ? 'ok' : 'warn', `${esc(d.message)} · ${extra}`);
    closeVB(venue);
    loadVenues();
    refreshBadges();
  } catch (err) { setRes(venue, 'bad', '请求失败: ' + esc(err.message)); }
}

async function testVenue(venue) {
  setRes(venue, 'warn', '测试中…');
  try {
    const d = await post(`/api/venues/${venue}/test`, { timeout: 15 });
    const bits = [`阶段=${d.stage || '?'}`];
    if (d.http_status) bits.push(`HTTP ${d.http_status}`);
    if (d.latency_ms) bits.push(`${d.latency_ms} ms`);
    if (d.detail && d.detail.code !== undefined) bits.push(`code=${d.detail.code}`);
    setRes(venue, d.ok ? 'ok' : 'bad',
      `[${esc(bits.join(' · '))}] ${esc(d.message || '')}`);
  } catch (e) { setRes(venue, 'bad', '请求失败: ' + esc(e.message)); }
}

async function unbindVenue(venue) {
  const name = VENUES[venue]?.name || venue;
  if (!confirm(`确认解绑 ${name}？凭证将从凭据管理器删除`)) return;
  try {
    const d = await del('/api/venues/' + venue);
    setRes(venue, d.ok ? 'ok' : 'bad', esc(d.message || ''));
    loadVenues();
    refreshBadges();
  } catch (e) { setRes(venue, 'bad', '请求失败: ' + esc(e.message)); }
}

async function signPreview(venue) {
  setRes(venue, 'warn', '生成签名预览…');
  try {
    const d = await api('/api/venues/sign-preview/' + venue);
    const q = Object.entries(d.query || {}).map(([k, v]) => `${k}=${v}`).join('&');
    setRes(venue, 'ok', `<div style="margin-top:5px;line-height:1.85">
      <div class="dim">${d.demo ? '（未绑定，用 DEMO 值演示）' : ''}
        算法 <b>${esc(d.sign_spec.algo)}</b>${d.sign_spec.upper ? '（大写）' : ''}
        · 位置 ${esc(d.sign_spec.position)}→${esc(d.sign_spec.param_name)}</div>
      <div>模板 <code>${esc(d.sign_spec.template)}</code></div>
      <div style="word-break:break-all" class="dim">${esc(d.url)}?${esc(q)}</div>
      <div class="dim">${esc(d.hint)}</div></div>`);
  } catch (e) { setRes(venue, 'bad', '请求失败: ' + esc(e.message)); }
}

// ══════════════════════════════════════════════
// 采集
// ══════════════════════════════════════════════
function doCollectSteam() {
  const btn = $('btnCS');
  btn.disabled = true;
  runTask('collect_steam', {
    rounds: +$('csRounds').value || 5,
    interval: +$('csInterval').value || 35,
    targets: +$('csTargets').value || 15,
  }, '采集真实行情', (t) => {
    btn.disabled = false;
    refreshBadges();
    if (t.status === 'done') {
      const r = t.result || {};
      alert(`采集完成\n写入 ${r.written} 条，失败 ${r.failed} 条\n总 tick ${fmt(r.ticks_total, 0)}`);
    }
  });
}

function doCollectSync() {
  const btn = $('btnSY');
  btn.disabled = true;
  runTask('collect_sync', {
    days: +$('syDays').value || 75,
    step: +$('syStep').value || 30,
    targets: +$('syTargets').value || 15,
  }, '生成合成行情', (t) => {
    btn.disabled = false;
    refreshBadges();
    if (t.status === 'done') {
      const r = t.result || {};
      alert(`生成完成\n${fmt(r.ticks_total, 0)} 条 tick / ${r.items} 个标的\n\n` +
        (r.note || ''));
    }
  });
}

// ══════════════════════════════════════════════
// 回测
// ══════════════════════════════════════════════
function doBacktest() {
  const btn = $('btnBT');
  const disc = $('btDiscount').value.trim();
  btn.disabled = true;
  $('btResult').innerHTML = '<h2>结果</h2><div class="empty">计算中…</div>';
  runTask('backtest', {
    days: +$('btDays').value || 75,
    step_hours: +$('btStep').value || 6,
    sweep: $('btSweep').checked,
    discount: disc ? +disc : null,
  }, '回测', (t) => {
    btn.disabled = false;
    renderBacktest(t);
  });
}

function renderBacktest(t) {
  const box = $('btResult');
  if (t.status !== 'done') {
    box.innerHTML = `<h2>结果</h2><div class="errbox">${esc(t.error || t.status)}</div>`;
    return;
  }
  const r = t.result || {};
  const s = r.summary || {};
  const all = s.all || {};
  const routes = s.by_route || {};
  const regimes = s.by_regime || {};
  const sweep = r.sweep || [];
  const re = r.regime_effect || {};

  const routeRows = Object.entries(routes).map(([k, v]) => `
    <tr><td>${k} 线</td><td class="num">${v.n}</td>
    <td class="num ${v.win_rate > 0.55 ? 'pos' : 'neg'}">${pct(v.win_rate)}</td>
    <td class="num ${clsOf(v.avg_roi)}">${pct(v.avg_roi)}</td>
    <td class="num">${pct(v.pass_rate)}</td>
    <td class="num ${clsOf(v.total_profit)}">${signed(v.total_profit, 0)}</td></tr>`).join('');

  const regimeRows = Object.entries(regimes).map(([k, v]) => `
    <tr><td>${k}</td><td class="num">${v.n}</td>
    <td class="num ${v.win_rate > 0.55 ? 'pos' : 'neg'}">${pct(v.win_rate)}</td>
    <td class="num ${clsOf(v.avg_roi)}">${pct(v.avg_roi)}</td>
    <td class="num">${pct(v.pass_rate)}</td></tr>`).join('');

  const sweepRows = sweep.map((x) => `
    <tr><td class="num">${pct(x.min_roi, 0)}</td><td class="num">${x.trades}</td>
    <td class="num ${x.win_rate > 0.55 ? 'pos' : 'neg'}">${pct(x.win_rate)}</td>
    <td class="num ${clsOf(x.avg_roi)}">${pct(x.avg_roi)}</td>
    <td class="num ${clsOf(x.total_profit)}">${signed(x.total_profit, 0)}</td></tr>`).join('');

  box.innerHTML = `<h2>回测结果 <span class="hint">${esc(t.params.days)} 天 · 步长 ${esc(t.params.step_hours)}h</span></h2>
    <div class="grid">
      <div class="card"><h2>达标交易（已过门槛）</h2><div class="kv">
        <span>信号数</span><span>${s.signals || 0}</span>
        <span>达标笔数</span><span>${s.trades || 0}</span>
        <span>胜率</span><span class="${s.win_rate > 0.55 ? 'pos' : 'neg'}">${pct(s.win_rate)}</span>
        <span>平均 ROI</span><span class="${clsOf(s.avg_roi)}">${pct(s.avg_roi)}</span>
        <span>中位 ROI</span><span class="${clsOf(s.median_roi)}">${pct(s.median_roi)}</span>
        <span>总利润</span><span class="${clsOf(s.total_profit)}">${signed(s.total_profit, 0)}</span>
        <span>占用资金</span><span>${fmt(s.capital_deployed, 0)}</span>
        <span>组合 ROI</span><span class="${clsOf(s.portfolio_roi)}">${pct(s.portfolio_roi)}</span>
        <span>单笔 Sharpe</span><span>${fmt(s.sharpe_per_trade, 3)}</span>
        <span>最大连亏</span><span>${s.max_consecutive_loss || 0}</span>
      </div></div>
      <div class="card"><h2>全体交易（含未达标）</h2><div class="kv">
        <span>笔数</span><span>${all.n || 0}</span>
        <span>胜率</span><span class="${all.win_rate > 0.5 ? 'pos' : 'neg'}">${pct(all.win_rate)}</span>
        <span>平均 ROI</span><span class="${clsOf(all.avg_roi)}">${pct(all.avg_roi)}</span>
        <span>达标率</span><span>${pct(all.pass_rate)}</span>
        <span>合计盈亏</span><span class="${clsOf(all.sum_profit)}">${signed(all.sum_profit, 0)}</span>
      </div>
      <div class="hr"></div>
      <div style="font-size:11.5px;color:var(--faint);line-height:1.7">
        全体里含大量不达标的机会 —— 它们的合计盈亏通常为负，
        这正说明「门槛」不是摆设。
      </div></div>
    </div>
    ${routeRows ? `<div class="card wide" style="margin-top:14px"><h2>分路线</h2>
      <table><tr><th>路线</th><th>笔数</th><th>胜率</th><th>平均 ROI</th>
      <th>达标率</th><th>合计盈亏</th></tr>${routeRows}</table></div>` : ''}
    ${regimeRows ? `<div class="card wide" style="margin-top:14px"><h2>分 regime</h2>
      <table><tr><th>regime</th><th>笔数</th><th>胜率</th><th>平均 ROI</th>
      <th>达标率</th></tr>${regimeRows}</table></div>` : ''}
    ${sweepRows ? `<div class="card wide" style="margin-top:14px">
      <h2>MIN_ROI 敏感性 <span class="hint">门槛越高单笔越肥，但机会越少</span></h2>
      <table><tr><th>MIN_ROI</th><th>达标笔数</th><th>胜率</th><th>平均 ROI</th>
      <th>总利润</th></tr>${sweepRows}</table></div>` : ''}
    ${re.roi_lift !== undefined ? `<div class="card wide" style="margin-top:14px">
      <h2>regime 过滤的效果</h2><div class="kv">
      <span>ROI 提升</span><span class="${clsOf(re.roi_lift)}">${pct(re.roi_lift)}</span>
      <span>胜率提升</span><span class="${clsOf(re.win_rate_lift)}">${pct(re.win_rate_lift)}</span>
      <span>达标率提升</span><span class="${clsOf(re.pass_rate_lift)}">${pct(re.pass_rate_lift)}</span>
      <span>机会成本</span><span>${esc(re.opportunity_cost || '-')}</span>
      </div></div>` : ''}
    <div class="card wide" style="margin-top:14px"><h2>原始数据</h2>
      <div class="dim" style="font-size:11.5px">已保存到 <code>${esc(r.saved_to || 'data/backtest.json')}</code></div>
    </div>`;
}

// ══════════════════════════════════════════════
// 选品
// ══════════════════════════════════════════════
function doSelect() {
  const btn = $('btnSE');
  btn.disabled = true;
  $('seResult').innerHTML = '<h2>最优清单</h2><div class="empty">计算中…</div>';
  runTask('select', {
    capital: +$('seCapital').value || 30000,
    daily_rate: +$('seRate').value || 0.0005,
    discount: +$('seDiscount').value || 0.2,
    use_venues: $('seUseVenues').checked,
  }, '选品', (t) => {
    btn.disabled = false;
    renderSelect(t);
  });
}

function renderSelect(t) {
  const box = $('seResult');
  if (t.status !== 'done') {
    box.innerHTML = `<h2>最优清单</h2><div class="errbox">${esc(t.error || t.status)}</div>`;
    return;
  }
  const r = t.result || {};
  const picks = r.picks || [];

  const sigBox = $('seSignals');
  const top = r.top_signals || [];
  sigBox.className = '';
  sigBox.innerHTML = top.length ? `<div class="kv">
      <span>可操作信号</span><span>${r.signals_actionable || 0}</span>
      <span>真实第三方价</span><span>${r.real_price_count || 0} 个标的</span>
      <span>候选数</span><span>${(r.picks || []).length}</span>
    </div><div class="hr"></div>
    <table><tr><th>标的</th><th>regime</th><th>ROI</th></tr>
    ${top.slice(0, 8).map((x) => `<tr>
      <td title="${esc(x.item_key)}">${esc(x.item_key.replace(/^\d+:/, '').slice(0, 30))}</td>
      <td class="dim">${esc(x.regime)}</td>
      <td class="num ${clsOf(x.best_roi)}">${pct(x.best_roi)}</td></tr>`).join('')}
    </table>` : '<span class="empty">当前时点没有可操作信号</span>';

  if (!picks.length) {
    box.innerHTML = `<h2>最优清单</h2>
      <div class="warnbox">无候选达门槛 —— 这是正常结果。</div>
      ${(r.notes || []).length ? '<ul style="font-size:12px;color:var(--dim)">'
        + r.notes.map((n) => `<li>${esc(n)}</li>`).join('') + '</ul>' : ''}
      <div class="dim" style="font-size:11.5px;margin-top:8px">
        扣完 ${pct(r.params?.steam_fee)} 手续费 + 8 天计息后，
        MIN_ROI 门槛并不容易过。若提示「因单品上限被排除」，
        说明本金太小 —— 加大本金或放宽 MAX_SINGLE_ITEM_PCT。
      </div>`;
    return;
  }

  box.innerHTML = `<h2>最优清单 <span class="hint">${picks.length} 个标的 ·
    成本 ${fmt(r.total_cost)} · 净利 ${fmt(r.total_profit)} · ROI ${pct(r.roi)}</span></h2>
    <table><tr><th>标的</th><th>路线</th><th class="num">数量</th><th class="num">买入</th>
    <th class="num">卖出</th><th class="num">成本</th><th class="num">净利</th>
    <th class="num">ROI</th><th class="num">年化</th></tr>
    ${picks.map((p) => `<tr>
      <td title="${esc(p.item_key)}">${esc(p.item_key.replace(/^\d+:/, '').slice(0, 34))}</td>
      <td>${esc(p.route)}</td>
      <td class="num">${p.qty}</td>
      <td class="num">${fmt(p.p_buy)}</td>
      <td class="num">${fmt(p.p_sell)}</td>
      <td class="num">${fmt(p.cost)}</td>
      <td class="num ${clsOf(p.profit)}">${signed(p.profit)}</td>
      <td class="num ${clsOf(p.roi)}">${pct(p.roi)}</td>
      <td class="num ${clsOf(p.annualized)}">${pct(p.annualized, 0)}</td>
    </tr>`).join('')}</table>
    <div class="hr"></div>
    <div class="kv" style="max-width:420px">
      <span>本金</span><span>${fmt(r.capital, 0)}</span>
      <span>可用预算（扣 20% 缓冲）</span><span>${fmt(r.budget, 0)}</span>
      <span>实际投入</span><span>${fmt(r.total_cost)}</span>
      <span>剩余现金</span><span>${fmt(r.leftover)}</span>
      <span>持仓数</span><span>${r.n_positions}</span>
      <span>组合 ROI</span><span class="${clsOf(r.roi)}">${pct(r.roi)}</span>
    </div>
    ${(r.warnings || []).length ? '<div class="warnbox" style="margin-top:10px">'
      + r.warnings.map(esc).join('<br>') + '</div>' : ''}
    ${(r.notes || []).length ? '<div class="dim" style="font-size:11.5px;margin-top:8px">'
      + r.notes.map(esc).join('<br>') + '</div>' : ''}`;
}

// ══════════════════════════════════════════════
// 执行
// ══════════════════════════════════════════════
async function loadGuards() {
  const s = window.__state || await api('/api/console/state');
  const kv = (node, obj) => {
    node.innerHTML = Object.entries(obj)
      .map(([k, v]) => `<span>${esc(k)}</span><span>${v}</span>`).join('');
  };
  kv($('exGuards'), {
    '限流': '18 次/分（截断正态间隔）',
    '日成交上限': '余额 30%',
    '余额保留': '≥15%',
    '单品上限': '资金 15%',
    '品类上限': '资金 40%',
    '持仓上限': '40 个',
    '冷却': '168h（不可绕过）',
    '熔断': '连续 3 次失败冻结 24h',
    '挂单价': '最低价 ×(1−0.001~0.004 抖动)',
  });
}

function doExecute() {
  const btn = $('btnEX');
  const live = $('exLiveConfirm').value.trim().toUpperCase() === 'LIVE';
  if (live && !confirm('确认真实下单？\n这会动用真钱，且物品有 168h 冷却。')) return;

  btn.disabled = true;
  $('exResult').innerHTML = '<h2>执行报告</h2><div class="empty">执行中…</div>';
  const tag = $('exTag').value.trim();
  runTask('run', {
    capital: +$('exCapital').value || 30000,
    live: live,
    account: $('exAccount').value.trim() || null,
    sell: $('exSell').checked,
    sync_capital: $('exSyncCap').checked,
    run_tag: tag || null,
  }, live ? '执行 · LIVE 真实下单' : '执行 · DRY_RUN', (t) => {
    btn.disabled = false;
    renderExec(t, live);
    refreshBadges();
  });
}

function renderExec(t, live) {
  const box = $('exResult');
  if (t.status !== 'done') {
    box.innerHTML = `<h2>执行报告</h2><div class="errbox">${esc(t.error || t.status)}</div>`;
    return;
  }
  const r = t.result || {};
  const sel = r.selection || {};
  const orders = r.orders || [];
  const skipped = r.skipped || [];
  const errors = r.errors || [];

  box.innerHTML = `<h2>执行报告
    <span class="hint">${esc(r.mode || '')} · 成交 ${r.buys_ok || 0} 笔 ·
    投入 ${fmt(r.capital_used)}</span></h2>
    <div class="kv" style="max-width:520px">
      <span>尝试下单</span><span>${r.buys_attempted || 0}</span>
      <span>成功</span><span class="pos">${r.buys_ok || 0}</span>
      <span>跳过</span><span class="${r.buys_skipped ? 'neg' : 'dim'}">${r.buys_skipped || 0}</span>
      <span>卖出尝试</span><span>${r.sells_attempted || 0}</span>
      <span>卖出成功</span><span class="pos">${r.sells_ok || 0}</span>
      <span>投入资金</span><span>${fmt(r.capital_used)}</span>
      <span>选品数</span><span>${(sel.picks || []).length}</span>
    </div>
    ${orders.length ? `<div class="hr"></div>
      <h2>订单</h2>
      <table><tr><th>标的</th><th class="num">价格(分)</th><th>状态</th></tr>
      ${orders.map((o) => `<tr>
        <td title="${esc(o.item)}">${esc(String(o.item || '').replace(/^\d+:/, '').slice(0, 34))}</td>
        <td class="num">${o.price_cents}</td>
        <td class="dim">${esc(o.result?.message || '')}</td></tr>`).join('')}</table>` : ''}
    ${skipped.length ? `<div class="hr"></div><h2>被风控拦下</h2>
      <table><tr><th>标的</th><th>原因</th></tr>
      ${skipped.map((x) => `<tr><td>${esc(String(x.item || '').replace(/^\d+:/, '').slice(0, 30))}</td>
        <td class="neg">${esc(x.reason || '')}</td></tr>`).join('')}</table>` : ''}
    ${errors.length ? `<div class="errbox" style="margin-top:10px">
      ${errors.map((e) => esc(`${e.item || e.asset || ''} [${e.code}] ${e.error}`)).join('<br>')}
      </div>` : ''}
    ${(sel.notes || []).length ? `<div class="warnbox" style="margin-top:10px">
      ${sel.notes.map(esc).join('<br>')}</div>` : ''}`;
}

// ══════════════════════════════════════════════
// 库存资金
// ══════════════════════════════════════════════
async function loadAssets() {
  const s = await api('/api/console/state');
  const kv = (node, obj) => {
    node.innerHTML = Object.entries(obj)
      .map(([k, v]) => `<span>${esc(k)}</span><span>${v}</span>`).join('');
  };
  kv($('asPools'), {
    'cash（现金池）': fmt(s.capital.cash),
    'wallet（余额池）': fmt(s.capital.wallet),
  });
  kv($('asStates'), {
    COOLDOWN: s.db.assets.COOLDOWN || 0,
    AVAILABLE: s.db.assets.AVAILABLE || 0,
    LISTED: s.db.assets.LISTED || 0,
    SOLD: s.db.assets.SOLD || 0,
  });
  try {
    const o = await api('/api/orders?limit=12');
    const box = $('asOrders');
    if (!(o.orders || []).length) {
      box.className = 'empty';
      box.textContent = '无';
    } else {
      box.className = '';
      box.innerHTML = `<table><tr><th>side</th><th>标的</th><th class="num">价格</th><th>状态</th></tr>
        ${o.orders.map((x) => `<tr><td>${esc(x.side)}</td>
        <td title="${esc(x.item_key)}">${esc(String(x.item_key).replace(/^\d+:/, '').slice(0, 26))}</td>
        <td class="num">${x.price_cents}</td>
        <td class="dim">${esc(x.status)}</td></tr>`).join('')}</table>`;
    }
  } catch (e) { /* ignore */ }
  loadSnapshot();
}

function fmtAgo(sec) {
  if (sec == null) return '从未';
  if (sec < 60) return sec + ' 秒前';
  if (sec < 3600) return Math.floor(sec / 60) + ' 分钟前';
  return Math.floor(sec / 3600) + ' 小时前';
}

function fmtIn(sec) {
  if (sec == null || sec <= 0) return '即将';
  if (sec < 60) return sec + ' 秒后';
  return Math.ceil(sec / 60) + ' 分钟后';
}

async function renderAutoSync() {
  const el = $('snapAuto');
  if (!el) return;
  try {
    const a = await api('/api/console/autosync');
    const dot = a.reachable ? '<span style="color:#3fb950">●</span>' : '<span style="color:#f85149">●</span>';
    let txt = `${dot} 自动同步 ${a.reachable ? '运行中' : '网络不通'}`;
    if (a.last_ok_ago != null) {
      txt += ` · 上次 ${fmtAgo(a.last_ok_ago)} · 下次 ${fmtIn(a.next_in)}`;
    }
    if (a.last_error) {
      txt += ` · <span class="dim" title="${esc(a.last_error)}">上次失败</span>`;
    }
    el.innerHTML = txt;
  } catch (e) {
    el.textContent = '';
  }
}

async function loadSnapshot() {
  const box = $('snapBox');
  if (!box) return;
  try {
    const d = await api('/api/console/accounts/raw-snapshot?history=10');
    const l = d.latest;
    if (!l) { box.className = 'empty'; box.textContent = '还没有同步过'; return; }
    box.className = '';
    const ts = new Date(l.ts * 1000).toLocaleString('zh-CN', { hour12: false });
    const cats = (l.detail && l.detail.cats) || {};
    const catLine = Object.entries(cats)
      .map(([k, v]) => `${k}=${v}`).join('  ') || '—';
    const invErr = !!(l.detail && l.detail.inv_error);
    const invCell = invErr
      ? '<span class="warn" style="color:#d29922">未读到（网络不通）</span>'
      : `<span>${l.inv_count || 0} 件</span>`;
    const tradeCell = invErr
      ? '<span class="dim">—</span>'
      : `<span>${l.inv_tradable || 0} / ${l.inv_marketable || 0}</span>`;
    box.innerHTML = `<div class="kv" style="max-width:520px">
      <span>同步时间</span><span>${esc(ts)}</span>
      <span>SteamID</span><span>${esc(l.steamid || '—')}</span>
      <span>钱包余额</span><span class="ok">${l.wallet != null ? fmt(l.wallet) : '—'}</span>
      <span>库存件数</span>${invCell}
      <span>可交易 / 可上架</span>${tradeCell}
      ${l.detail && l.detail.account_name
        ? `<span>账号名</span><span>${esc(l.detail.account_name)}</span>` : ''}
      <span>来源</span><span class="dim">${esc(l.source || '—')}</span>
      <span>品类分布</span><span class="dim">${esc(catLine)}</span>
      ${l.detail && l.detail.inv_error
        ? `<span>库存状态</span><span class="dim" style="font-size:11px">${esc(String(l.detail.inv_error).slice(0, 120))}</span>` : ''}
      ${l.detail && l.detail.items && l.detail.items.length
        ? `<span>库存明细</span><span class="dim" style="font-size:11px;line-height:1.7">`
          + l.detail.items.slice(0, 12).map((it) =>
              `${esc(String(it.market_hash_name || '').slice(0, 34))}${it.tradable ? '' : ' (锁定)'}`).join('<br>')
          + (l.detail.items.length > 12 ? `<br>… 共 ${l.detail.items.length} 件` : '')
          + `</span>` : ''}
    </div>`;
  } catch (e) { /* 忽略 */ }
  renderAutoSync();
}

function doSyncInventory() {
  const btn = $('btnSyncInv');
  const acc = (window.__state && window.__state.accounts
    && window.__state.accounts[0] && window.__state.accounts[0].account) || 'acc1';
  btn.disabled = true;
  runTask('inventory_sync', { account: acc, appid: 730 }, '同步余额和库存', (t) => {
    btn.disabled = false;
    loadSnapshot();
    if (t.status === 'done') {
      const r = t.result || {};
      alert(`同步成功\nSteamID: ${r.steamid}\n钱包余额: ${fmt(r.wallet)}\n`
        + `库存: ${r.inv_count} 件（可交易 ${r.inv_tradable}）`);
    } else if (t.error) {
      alert('同步失败：\n' + t.error.split('。')[0]);
    }
  });
}

function doMature() {
  const btn = $('btnMat');
  btn.disabled = true;
  runTask('mature_assets', {}, '推进资产状态机', (t) => {
    btn.disabled = false;
    loadAssets();
    if (t.status === 'done') alert('推进 ' + (t.result.matured || 0) + ' 个资产到 AVAILABLE');
  });
}

// ══════════════════════════════════════════════
// 设置
// ══════════════════════════════════════════════
let CFG_EDITABLE = {};

const CFG_HINTS = {
  DRY_RUN: '关掉就是真实下单，务必先在 DRY_RUN 跑两周',
  CAPITAL_CASH: '现金池初始值（A 线起点）',
  CAPITAL_WALLET: 'Steam 余额池初始值（B 线起点）',
  DAILY_RATE: '资金机会成本，0.0005 ≈ 年化 18%',
  MIN_ROI: '单笔净利门槛，达不到就不下单',
  MIN_ANNUALIZED: '年化门槛，与 MIN_ROI 同时满足才下单',
  MIN_LIQUIDITY: '24h 成交额下限，防死货',
  BALANCE_DISCOUNT: '★ A 线全部利润来源，必须用真实采集数据校准',
  MAX_SINGLE_ITEM_PCT: '单品占资金上限',
  MAX_CATEGORY_PCT: '单品类占资金上限',
  MAX_POSITIONS: '同时持仓数量上限',
  CASH_BUFFER_PCT: '预留现金比例',
  STEAM_CURRENCY: '23=CNY。与账号钱包币种不一致会让价格算错',
  GLOBAL_RATE_PER_MIN: '全局请求速率，单 IP 上限约 20/min',
  WEBHOOK_URL: '告警推送地址',
  WEBHOOK_ENABLED: '开启 webhook 告警',
};

async function loadConfig() {
  const d = await api('/api/console/config');
  CFG_EDITABLE = d.editable || {};
  const box = $('cfgForm');
  box.innerHTML = Object.entries(CFG_EDITABLE).map(([k, type]) => {
    const v = d.config[k];
    const isBool = type === 'bool';
    const input = isBool
      ? `<label style="display:flex;gap:8px;align-items:center">
           <input type="checkbox" data-cfg="${k}" ${v ? 'checked' : ''}
                  style="width:auto"> <span class="dim">${v ? '已启用' : '已关闭'}</span></label>`
      : `<input data-cfg="${k}" type="${type === 'str' ? 'text' : 'number'}"
                step="${type === 'float' ? 'any' : '1'}" value="${esc(v)}">`;
    return `<div class="field">
      <label>${esc(k)}${k === 'BALANCE_DISCOUNT' ? '<b>★</b>' : ''}</label>
      ${input}
      ${CFG_HINTS[k] ? `<small>${esc(CFG_HINTS[k])}</small>` : ''}
    </div>`;
  }).join('');

  const kv = (node, obj) => {
    node.innerHTML = Object.entries(obj)
      .map(([k, v]) => `<span>${esc(k)}</span><span>${v}</span>`).join('');
  };
  kv($('cfgInfo'), {
    '配置文件': `<code>${esc(d.env_file)}</code>`,
    '状态': d.env_exists ? '<span class="pos">存在</span>' : '<span class="neg">缺失</span>',
    '数据库': esc((window.__state?.env || {}).db || '-'),
    '凭据服务': esc((window.__state?.env || {}).keyring_service || '-'),
    '数据目录': esc((window.__state?.env || {}).data_dir || '-'),
  });
}

async function doSaveConfig() {
  const btn = $('btnCfg');
  const values = {};
  document.querySelectorAll('[data-cfg]').forEach((n) => {
    const k = n.dataset.cfg;
    if (n.type === 'checkbox') values[k] = n.checked;
    else if (CFG_EDITABLE[k] === 'float') values[k] = parseFloat(n.value);
    else if (CFG_EDITABLE[k] === 'int') values[k] = parseInt(n.value, 10);
    else values[k] = n.value;
  });
  btn.disabled = true;
  try {
    const d = await post('/api/console/config', { values });
    await refreshBadges();
    await loadConfig();
    alert('已保存并热加载\n\n' + Object.entries(d.applied || {})
      .map(([k, v]) => `${k} = ${v}`).join('\n'));
  } catch (e) { alert('保存失败: ' + e.message); }
  btn.disabled = false;
}

async function doShutdown() {
  if (!confirm('确认关闭服务？关闭后这个页面就断开了。')) return;
  if (!confirm('再确认一次：关掉后需要重新双击 启动.cmd 才能再用。')) return;
  try {
    await post('/api/console/shutdown');
    document.body.innerHTML = `<div style="display:flex;height:100vh;
      align-items:center;justify-content:center;flex-direction:column;gap:14px;
      color:#8b949e;font:14px ui-monospace,monospace">
      <div style="font-size:20px;color:#e6edf3">服务已关闭</div>
      <div>可以关掉这个页面了。下次双击 <code>启动.cmd</code> 重新打开。</div>
    </div>`;
  } catch (e) { alert('关闭请求失败: ' + e.message); }
}

// ══════════════════════════════════════════════
// 启动
// ══════════════════════════════════════════════
(function boot() {
  initTabs();
  refreshBadges();
  setInterval(refreshBadges, 15000);
  // 全局快捷键：Esc 收起任务条
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') hideTaskbar();
  });
})();


// ── 库存页自动刷新（20 秒）──────────────────────────────
const SNAP_POLL_MS = 20000;
let snapPollTimer = null;

function startSnapPoll() {
  if (snapPollTimer) return;
  snapPollTimer = setInterval(() => {
    // 只在这个页签可见时刷新，别在别的页浪费请求
    const pane = document.getElementById('tab-assets');
    const visible = pane && !pane.hidden && pane.offsetParent !== null;
    if (visible && document.visibilityState === 'visible') {
      loadSnapshot();
    }
  }, SNAP_POLL_MS);
}

document.addEventListener('DOMContentLoaded', () => {
  setTimeout(startSnapPoll, 3000);
});


// ══════════════════════════════════════════════════════════
// 我的库存：卡片网格 + 搜索 + 过滤 + 分页（每页 40）
// ══════════════════════════════════════════════════════════
const INV_PAGE_SIZE = 40;
const INV_ICON_BASE = 'https://community.cloudflare.steamstatic.com/economy/image/';

let invAll = [];
let invGamesMeta = [];     // [{appid, name, count, tradable}]
let invCurrentGame = 'all';
let invView = [];
let invPage = 1;
let invLoading = false;

function invIconURL(it) {
  const key = it.icon_url_large || it.icon_url || '';
  if (!key) return '';
  // 走后端反代：浏览器只请求 127.0.0.1，图片由后端用 EGRESS_PROXY 拉取，
  // 避免 Clash 分流把 steamstatic.com 判成直连导致大片空白卡片
  return '/api/console/img?k=' + encodeURIComponent(key) + '&s=256fx256f';
}

function renderGameTabs() {
  const box = $('invGames');
  if (!box) return;
  if (!invGamesMeta.length) { box.innerHTML = ''; return; }

  const total = invAll.length;
  const totalTr = invAll.filter((x) => x.tradable).length;
  const tabs = [{
    appid: 'all', name: '全部', count: total, tradable: totalTr,
  }].concat(invGamesMeta);

  box.innerHTML = tabs.map((g) => {
    const on = String(g.appid) === String(invCurrentGame) ? ' on' : '';
    return `<div class="inv-game${on}" onclick="switchInvGame('${g.appid}')">
      <span class="ico">${g.appid === 'all' ? '★' : String(g.name || '?').slice(0, 1)}</span>
      <span>${esc(g.name)}</span>
      <span class="cnt">${g.count}</span>
    </div>`;
  }).join('');
}

function switchInvGame(appid) {
  invCurrentGame = String(appid);
  invPage = 1;
  renderGameTabs();
  applyInvFilters();
}

function applyInvFilters() {
  const kw = ($('invSearch') && $('invSearch').value || '').trim().toLowerCase();
  const fl = ($('invFilter') && $('invFilter').value) || '';
  invView = invAll.filter((it) => {
    if (invCurrentGame !== 'all' && String(it.appid) !== invCurrentGame) return false;
    if (fl === 'tradable' && !it.tradable) return false;
    if (fl === 'locked' && it.tradable) return false;
    if (fl === 'marketable' && !it.marketable) return false;
    if (!kw) return true;
    const hay = [it.name, it.market_hash_name, it.type,
      (it.tags || []).map((t) => t.name).join(' ')].join(' ').toLowerCase();
    return hay.indexOf(kw) >= 0;
  });
  invPage = 1;
  renderInvPage();
}

function renderInvPage() {
  const grid = $('invGrid');
  if (!grid) return;
  const total = invView.length;
  const pages = Math.max(1, Math.ceil(total / INV_PAGE_SIZE));
  if (invPage > pages) invPage = pages;
  const slice = invView.slice((invPage - 1) * INV_PAGE_SIZE, invPage * INV_PAGE_SIZE);

  if (!total) {
    grid.innerHTML = '<div class="empty" style="grid-column:1/-1">没有符合条件的物品</div>';
  } else {
    grid.innerHTML = slice.map((it) => {
      const ico = invIconURL(it);
      const color = '#' + String(it.name_color || 'b0c3d9').slice(0, 6);
      const tags = (it.tags || []).map((t) => t.name).filter(Boolean);
      const wear = tags.find((t) => /崭新|略有|久经|破损|战痕/.test(t)) || '';
      const set = tags.find((t) => /收藏品|武器箱|印花|音乐|涂鸦/.test(t)) || '';
      return `<div class="inv-item${it.tradable ? '' : ' locked'}" title="${esc(it.market_hash_name || '')}">
        <div class="thumb">${ico
          ? `<img src="${esc(ico)}" alt="${esc(it.name || '')}" loading="lazy"
                  onerror="this.style.display='none';this.parentNode.innerHTML='<span style=color:#484f58>无图</span>'">`
          : '<span style="color:#484f58">无图</span>'}</div>
        <div class="nm" style="color:${color}">${esc(it.name || '')}</div>
        <div class="ty">${esc(it.type || '')}${wear ? ' · ' + esc(wear) : ''}</div>
        <div class="badges">
          <span class="bd ${it.tradable ? 'ok' : 'no'}">${it.tradable ? '可交易' : '锁定'}</span>
          <span class="bd ${it.marketable ? 'ok' : 'no'}">${it.marketable ? '可上架' : '不可上架'}</span>
        </div>
        ${set ? `<div class="ty">${esc(set)}</div>` : ''}
        <div class="mhn">${esc(it.market_hash_name || '')}</div>
        ${invCurrentGame === 'all' && it.game
          ? `<div class="ty" style="font-size:9px;color:#484f58">${esc(it.game)}</div>` : ''}
      </div>`;
    }).join('');
  }

  const pager = $('invPager');
  if (pager) {
    if (pages <= 1) {
      pager.innerHTML = `<span class="pageinfo">共 ${total} 件</span>`;
    } else {
      pager.innerHTML = `
        <button onclick="gotoInvPage(1)" ${invPage === 1 ? 'disabled' : ''}>« 首页</button>
        <button onclick="gotoInvPage(${invPage - 1})" ${invPage === 1 ? 'disabled' : ''}>‹ 上一页</button>
        <span class="pageinfo">第 ${invPage} / ${pages} 页　共 ${total} 件</span>
        <button onclick="gotoInvPage(${invPage + 1})" ${invPage === pages ? 'disabled' : ''}>下一页 ›</button>
        <button onclick="gotoInvPage(${pages})" ${invPage === pages ? 'disabled' : ''}>末页 »</button>
        <input type="number" min="1" max="${pages}" value="${invPage}"
               onchange="gotoInvPage(parseInt(this.value)||1)" title="跳转">`;
    }
  }

  const sum = $('invSummary');
  if (sum) {
    const tr = invAll.filter((x) => x.tradable).length;
    const mk = invAll.filter((x) => x.marketable).length;
    sum.textContent = `共 ${invAll.length} 件 · 可交易 ${tr} · 可上架 ${mk}`;
  }
}

function gotoInvPage(n) {
  const pages = Math.max(1, Math.ceil(invView.length / INV_PAGE_SIZE));
  invPage = Math.min(Math.max(1, n || 1), pages);
  renderInvPage();
  const g = $('invGrid');
  if (g) g.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

async function loadInventory(forceSync) {
  if (invLoading) return;
  invLoading = true;
  const grid = $('invGrid');
  if (grid && !invAll.length) {
    grid.innerHTML = '<div class="empty" style="grid-column:1/-1">正在读取库存…</div>';
  }
  try {
    if (forceSync) {
      const btn = $('btnInvSync');
      if (btn) { btn.disabled = true; btn.textContent = '同步中…'; }
      try {
        await runTask('inventory_sync', { account: 'acc1', appid: 730 }, '同步库存', () => {});
      } finally {
        if (btn) { btn.disabled = false; btn.textContent = '立即同步库存'; }
      }
      await new Promise((r) => setTimeout(r, 800));
    }
    const d = await api('/api/console/accounts/raw-snapshot');
    const l = d.latest || {};
    invAll = (l.detail && l.detail.items) || [];
    // 分游戏元信息
    const invs = (l.detail && l.detail.inventories) || {};
    invGamesMeta = Object.values(invs).map((v) => ({
      appid: String(v.appid),
      name: v.name || ('App ' + v.appid),
      count: v.count || 0,
      tradable: v.tradable || 0,
    })).sort((a, b) => b.count - a.count);
    if (invCurrentGame !== 'all'
        && !invGamesMeta.some((g) => g.appid === invCurrentGame)) {
      invCurrentGame = 'all';
    }
    renderGameTabs();
    if (!invAll.length) {
      grid.innerHTML = '<div class="empty" style="grid-column:1/-1">'
        + '还没有库存数据。点「立即同步库存」，或等自动同步（每 10 分钟）。</div>';
      const s = $('invSummary'); if (s) s.textContent = '';
      const p = $('invPager'); if (p) p.innerHTML = '';
      const g = $('invGames'); if (g) g.innerHTML = '';
      invGamesMeta = [];
      return;
    }
    applyInvFilters();
  } catch (e) {
    if (grid) grid.innerHTML = `<div class="empty" style="grid-column:1/-1">读取失败：${esc(e.message || e)}</div>`;
  } finally {
    invLoading = false;
  }
}

document.addEventListener('DOMContentLoaded', () => {
  const s = $('invSearch');
  if (s) s.addEventListener('input', () => {
    clearTimeout(window.__invT);
    window.__invT = setTimeout(applyInvFilters, 220);
  });
  const f = $('invFilter');
  if (f) f.addEventListener('change', applyInvFilters);
  document.addEventListener('click', (e) => {
    const b = e.target.closest && e.target.closest('[data-tab]');
    if (b && b.dataset.tab === 'inventory') setTimeout(() => loadInventory(false), 80);
  });
  setInterval(() => {
    const pane = document.getElementById('tab-inventory');
    if (pane && pane.classList.contains('on')
        && document.visibilityState === 'visible' && !invLoading) {
      loadInventory(false);
    }
  }, 30000);
});


// ══════════════════════════════════════════════════════════
// 模拟交易
// ══════════════════════════════════════════════════════════
function money(n, digits) {
  if (n == null || isNaN(n)) return '—';
  return Number(n).toFixed(digits == null ? 2 : digits);
}

function signCls(n) { return n > 0 ? 'up' : n < 0 ? 'down' : ''; }
function signStr(n) { return n > 0 ? '+' : ''; }

async function loadPaper() {
  try {
    const d = await api('/api/console/paper/overview');
    renderPaperStats(d);
    renderPaperCurve(d.stats);
    renderPaperOpen(d.open);
    renderPaperSettled(d.settled);
  } catch (e) {
    $('paperStats').innerHTML =
      `<div class="pstat"><div class="k">读取失败</div><div class="v down">`
      + `${esc(e.message || e)}</div></div>`;
  }
}

function renderPaperStats(d) {
  const st = d.stats || {};
  const openN = (d.open || []).length;
  const floatPnl = (d.open || []).reduce((a, x) => a + (x.float_pnl || 0), 0);

  const cards = [
    { k: '虚拟本金', v: money(d.capital), s: `已占用 ${money(d.frozen)} · 可用 ${money(d.available)}` },
    { k: '冷静期中', v: openN + ' 笔', s: `浮动盈亏 ${signStr(floatPnl)}${money(floatPnl)}`, cls: signCls(floatPnl) },
    { k: '已结算', v: (st.count || 0) + ' 笔', s: `胜 ${st.wins || 0} · 负 ${st.losses || 0}` },
    { k: '总盈亏', v: signStr(st.total_pnl) + money(st.total_pnl),
      s: `收益率 ${((st.total_roi || 0) * 100).toFixed(2)}%`,
      cls: signCls(st.total_pnl) },
    { k: '胜率', v: st.win_rate == null ? '—' : (st.win_rate * 100).toFixed(0) + '%',
      s: `均笔 ${((st.avg_pnl_pct || 0) * 100).toFixed(2)}%` },
    { k: '最大回撤', v: ((st.max_drawdown || 0) * 100).toFixed(2) + '%',
      s: '按累计盈亏峰值算', cls: st.max_drawdown < -0.1 ? 'down' : '' },
  ];
  $('paperStats').innerHTML = cards.map((c) => `
    <div class="pstat">
      <div class="k">${esc(c.k)}</div>
      <div class="v ${c.cls || ''}">${esc(String(c.v))}</div>
      <div class="s">${esc(c.s || '')}</div>
    </div>`).join('');
}

function renderPaperCurve(stats) {
  const box = $('paperCurve');
  const hint = $('paperCurveHint');
  const eq = (stats && stats.equity) || [];
  if (!eq.length) {
    box.innerHTML = '<div class="curve-empty">还没有结算记录 —— 等冷静期结束会自动出曲线</div>';
    if (hint) hint.textContent = '';
    return;
  }
  const W = 900, H = 190, PAD = 26;
  const vals = eq.map((e) => e.cum / 100);
  const min = Math.min(0, ...vals), max = Math.max(0, ...vals);
  const span = (max - min) || 1;
  const x = (i) => PAD + (i * (W - PAD * 2)) / Math.max(eq.length - 1, 1);
  const y = (v) => H - PAD - ((v - min) / span) * (H - PAD * 2);

  const pts = vals.map((v, i) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(' ');
  const zeroY = y(0);
  const last = vals[vals.length - 1];
  const color = last >= 0 ? '#3fb950' : '#f85149';
  const area = `${PAD},${zeroY} ${pts} ${x(vals.length - 1).toFixed(1)},${zeroY}`;

  box.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
      <defs>
        <linearGradient id="pg" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="${color}" stop-opacity="0.28"/>
          <stop offset="100%" stop-color="${color}" stop-opacity="0.02"/>
        </linearGradient>
      </defs>
      <line x1="${PAD}" y1="${zeroY}" x2="${W - PAD}" y2="${zeroY}"
            stroke="#30363d" stroke-dasharray="4 4" stroke-width="1"/>
      <polygon points="${area}" fill="url(#pg)"/>
      <polyline points="${pts}" fill="none" stroke="${color}" stroke-width="2"
                stroke-linejoin="round" stroke-linecap="round"/>
      ${vals.map((v, i) => `<circle cx="${x(i).toFixed(1)}" cy="${y(v).toFixed(1)}"
        r="2.6" fill="${v >= 0 ? '#3fb950' : '#f85149'}"/>`).join('')}
      <text x="${PAD}" y="${y(max) - 6}" fill="#8b949e" font-size="10">
        最高 ${money(max)}
      </text>
      <text x="${PAD}" y="${y(min) + 13}" fill="#8b949e" font-size="10">
        最低 ${money(min)}
      </text>
    </svg>`;
  if (hint) {
    hint.textContent = `累计 ${signStr(last)}${money(last)} 元 · ${eq.length} 笔`;
    hint.style.color = last >= 0 ? '#3fb950' : '#f85149';
  }
}

function renderPaperOpen(rows) {
  const box = $('paperOpen');
  const cnt = $('paperOpenCount');
  if (cnt) cnt.textContent = rows && rows.length ? `${rows.length} 笔` : '';
  if (!rows || !rows.length) {
    box.innerHTML = '<div class="empty">还没有持仓 —— 点上面的「模拟买入」开一笔</div>';
    return;
  }
  box.innerHTML = rows.map((r) => {
    const pnl = r.float_pnl;
    const cls = signCls(pnl);
    const pct = r.float_pct != null ? (r.float_pct * 100).toFixed(2) : null;
    const left = r.mature
      ? '<b style="color:#3fb950">已到期，等结算</b>'
      : `还剩 <b>${r.days_left} 天 ${r.hours_left} 小时</b>`;
    const prog = Math.min(100, Math.max(0, (r.progress || 0) * 100));
    return `<div class="pitem${r.mature ? ' mature' : ''}">
      <div>
        <div class="nm">${esc(r.name_cn || r.item_key)}</div>
        <div class="meta">
          ${r.qty} 件 · 买入 <b>${money(r.buy_price_cents / 100)}</b>
          ${r.current_price != null ? ` · 现价 <b>${money(r.current_price)}</b>` : ' · 现价 —'}
          · 成本 <b>${money(r.buy_total_cents / 100)}</b><br>
          ${left}
        </div>
        <div class="pbar${r.mature ? ' done' : ''}"><i style="width:${prog.toFixed(1)}%"></i></div>
      </div>
      <div class="pnl ${cls}">
        ${pnl == null ? '—' : signStr(pnl) + money(pnl)}
        <span class="sub">${pct == null ? '浮动' : signStr(pnl) + pct + '%'}</span>
      </div>
    </div>`;
  }).join('');
}

function renderPaperSettled(rows) {
  const box = $('paperSettled');
  if (!rows || !rows.length) {
    box.innerHTML = '<div class="empty">还没有结算记录</div>';
    return;
  }
  const list = rows.slice().reverse().slice(0, 100);
  box.innerHTML = `<table class="tbl" style="width:100%">
    <thead><tr>
      <th>标的</th><th class="num">数量</th><th class="num">买入</th>
      <th class="num">结算</th><th class="num">盈亏</th><th>判定</th>
    </tr></thead><tbody>
    ${list.map((r) => {
      const pnl = (r.pnl_cents || 0) / 100;
      const pct = r.pnl_pct != null ? (Number(r.pnl_pct) * 100).toFixed(2) : '—';
      const v = r.verdict || '';
      const vc = v === 'WIN' ? 'badge-win' : v === 'LOSS' ? 'badge-loss' : 'badge-flat';
      const vt = v === 'WIN' ? '盈利' : v === 'LOSS' ? '亏损' : '持平';
      return `<tr>
        <td title="${esc(r.item_key)}">${esc((r.name_cn || r.item_key || '').slice(0, 34))}</td>
        <td class="num">${r.qty}</td>
        <td class="num">${money((r.buy_price_cents || 0) / 100)}</td>
        <td class="num">${money((r.settle_price_cents || 0) / 100)}</td>
        <td class="num ${signCls(pnl)}">${signStr(pnl)}${money(pnl)}<br>
          <span class="dim" style="font-size:10px">${pct === '—' ? '' : signStr(pnl) + pct + '%'}</span></td>
        <td class="${vc}">${vt}</td>
      </tr>`;
    }).join('')}
    </tbody></table>`;
}

function doPaperBuy() {
  const btn = $('btnPaperBuy');
  btn.disabled = true;
  runTask('paper_buy', { hold_days: 7 }, '模拟买入', (t) => {
    btn.disabled = false;
    loadPaper();
    if (t.status === 'done') {
      const r = t.result || {};
      alert(`开仓 ${(r.opened || []).length} 笔\n占用 ${money(r.used)} / 本金 ${money(r.capital)}`);
    } else if (t.error) {
      alert('失败：' + t.error.split('\n')[0].slice(0, 160));
    }
  });
}

function doPaperSettle() {
  const btn = $('btnPaperSettle');
  btn.disabled = true;
  runTask('paper_settle', { notify: true }, '结算到期', (t) => {
    btn.disabled = false;
    loadPaper();
    if (t.status === 'done') {
      const n = (t.result && t.result.settled) || 0;
      alert(n ? `结算了 ${n} 笔` : '没有到期的持仓');
    } else if (t.error) {
      alert('失败：' + t.error.split('\n')[0].slice(0, 160));
    }
  });
}

document.addEventListener('DOMContentLoaded', () => {
  document.addEventListener('click', (e) => {
    const b = e.target.closest && e.target.closest('[data-tab]');
    if (b && b.dataset.tab === 'paper') setTimeout(loadPaper, 80);
  });
  setInterval(() => {
    const pane = document.getElementById('tab-paper');
    if (pane && pane.classList.contains('on')
        && document.visibilityState === 'visible') {
      loadPaper();
    }
  }, 30000);
});
