/* Steam Supply Bot 桥接 —— popup 逻辑
 *
 * 核心：chrome.cookies.getAll() 能拿到**包括 httpOnly 在内的**所有 cookie，
 * 这就是绕开 v20 加密 / CDP 限制 / Akamai 反爬的正路 —— 因为 cookie
 * 是浏览器自己交给我们的，不需要解密。
 */
'use strict';

const API_BASES = ['http://127.0.0.1:8800', 'http://localhost:8800'];
const NEED = ['steamLoginSecure', 'sessionid', 'browserid'];

const $ = (id) => document.getElementById(id);

function setRow(id, text, cls) {
  const n = $(id);
  n.textContent = text;
  n.className = cls || '';
}

function msg(kind, html) {
  const k = kind === 'ok' ? 'ok' : kind === 'bad' ? 'bad' : 'warn';
  $('msg').innerHTML = html ? `<div class="box ${k}">${html}</div>` : '';
}

async function findService() {
  for (const base of API_BASES) {
    try {
      const r = await fetch(base + '/api/health', { signal: AbortSignal.timeout(2500) });
      if (r.ok) {
        const d = await r.json();
        return { base, health: d };
      }
    } catch (e) { /* 试下一个 */ }
  }
  return null;
}

/** 读 steam 域的所有 cookie，挑出我们要的 3 个 */
async function readSteamCookies() {
  const domains = [
    { domain: 'steamcommunity.com' },
    { domain: 'store.steampowered.com' },
  ];
  const got = {};
  const all = [];
  for (const q of domains) {
    let list = [];
    try {
      list = await chrome.cookies.getAll(q);
    } catch (e) {
      continue;
    }
    for (const c of list) {
      all.push(c);
      if (!NEED.includes(c.name)) continue;
      const dom = String(c.domain || '').replace(/^\./, '');
      // steamcommunity 优先
      const better = dom === 'steamcommunity.com';
      if (got[c.name] && !better) continue;
      if (!got[c.name] || better) got[c.name] = c.value;
    }
  }
  return { got, total: all.length };
}

async function refresh() {
  msg('warn', '');
  $('bind').disabled = true;

  // 0) 本地信息：不依赖网络，一打开就能显示
  try {
    if (window.__steamRead) {
      const sid = await window.__steamRead.steamIdFromCookie();
      $('dSid').textContent = sid || '拿不到（两个域都没有 steamLoginSecure）';
      const rep = await window.__steamRead.cookieReport();
      const sc = rep['steamcommunity.com'] || {};
      const st = rep['store.steampowered.com'] || {};
      const scAge = sc.cookieAge ? sc.cookieAge.text : '';
      const stAge = st.cookieAge ? st.cookieAge.text : '';
      setRow('steamlogin',
        (sc.hasLoginSecure ? '社区✓' : '社区✗') + (scAge ? `(${scAge})` : '')
        + ' / ' + (st.hasLoginSecure ? '商店✓' : '商店✗') + (stAge ? `(${stAge})` : ''),
        sc.hasLoginSecure && !(sc.cookieAge && sc.cookieAge.expired) ? 'ok' : 'warn');
      // 把两域详情塞进提示区，方便判断
      $('dataMsg') && ($('dataMsg').dataset.report =
        `社区: ${sc.total || 0} cookie${sc.hasLoginSecure ? '(已登录)' : '(无登录态)'}`
        + ` | 商店: ${st.total || 0} cookie${st.hasLoginSecure ? '(已登录)' : '(无登录态)'}`);
    } else {
      $('dSid').textContent = '扩展脚本未加载（请重新加载扩展）';
    }
  } catch (e) { /* 忽略 */ }

  // 1) 本地服务
  const svc = await findService();
  if (!svc) {
    setRow('conn', '未连接', 'badge b-bad');
    setRow('svc', '未启动', 'bad');
    setRow('ck1', '—'); setRow('ck2', '—'); setRow('ck3', '—');
    msg('bad', '本地服务没在跑。先双击 <code>启动.cmd</code>，再点「重新读取」。');
    return;
  }
  setRow('conn', '已连接', 'badge b-ok');
  setRow('svc', `127.0.0.1:${svc.base.split(':').pop()}`, 'ok');

  // 2) 读 cookie
  const { got, total } = await readSteamCookies();
  if (got.steamLoginSecure) {
    setRow('ck1', `${got.steamLoginSecure.length} 字符`, 'ok');
  } else {
    setRow('ck1', '缺失', 'bad');
  }
  setRow('ck2', got.sessionid ? '存在' : '缺失', got.sessionid ? 'ok' : 'warn');
  setRow('ck3', got.browserid ? '存在' : '缺失', got.browserid ? 'ok' : 'warn');

  const missing = NEED.filter((k) => !got[k]);
  if (missing.length) {
    $('bind').disabled = true;
    let hint = '';
    if (!got.steamLoginSecure) {
      hint = '先在浏览器里登录 <a href="https://store.steampowered.com/login/" target="_blank" '
           + 'style="color:#58a6ff">Steam</a>，然后回来点「重新读取」。';
    } else if (!got.sessionid) {
      hint = 'sessionid 是会话 cookie，浏览器重开就没了。'
           + '打开一次 Steam 市场页再试（可以点右下角「绑定」由服务端自动补）。';
    }
    msg('warn', `缺少 <code>${missing.join(', ')}</code>。<br>${hint}`);
    return;
  }

  // 3) 有完整 cookie → 可以绑
  $('bind').disabled = false;
  msg('ok', `读到 ${total} 个 steam cookie，3 个关键项齐全，可以绑定。`);
}

async function bind() {
  $('bind').disabled = true;
  msg('warn', '正在绑定…');

  const svc = await findService();
  if (!svc) { msg('bad', '本地服务已断开'); return; }

  const { got } = await readSteamCookies();
  const missing = NEED.filter((k) => !got[k]);
  if (missing.length) { msg('bad', '缺少 ' + missing.join(', ')); return; }

  // cookie 过期了就别提交了 —— 后端验证会报"页面是登录页"，反而更迷惑
  const rep0 = await window.__steamRead.cookieReport();
  const sc0 = rep0['steamcommunity.com'] || {};
  if (sc0.cookieAge && sc0.cookieAge.expired) {
    msg('bad', `社区 cookie 已过期（${esc(sc0.cookieAge.text)}）。<br>`
      + '请先在浏览器打开 <a href="https://steamcommunity.com/" target="_blank" '
      + 'style="color:#58a6ff">steamcommunity.com</a> 确认右上角是你的头像，'
      + '再点「重新读取」，然后绑定。');
    return;
  }

  const account = ($('account').value || 'acc1').trim();
  try {
    const r = await fetch(svc.base + '/api/console/accounts/bind', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Venue-Write': '1' },
      body: JSON.stringify({
        account,
        steam_login_secure: got.steamLoginSecure,
        sessionid: got.sessionid,
        browserid: got.browserid,
        skip_verify: !!(document.getElementById('skipVerify')
                        && document.getElementById('skipVerify').checked),
      }),
    });
    const task = await r.json();
    if (!r.ok) { msg('bad', (task.detail || ('HTTP ' + r.status))); return; }

    // 轮询任务
    msg('warn', '已提交，正在向 Steam 验证…');
    for (let i = 0; i < 40; i++) {
      await new Promise((res) => setTimeout(res, 800));
      const tr = await fetch(`${svc.base}/api/console/tasks/${task.id}`);
      const t = await tr.json();
      if (t.status === 'running' || t.status === 'pending') continue;
      if (t.status === 'done') {
        const x = t.result || {};
        if (x.verified === false) {
          // 网络不通：cookie 已存进凭据管理器，但没能向 Steam 验证
          msg('warn',
            `⚠ 账号 <b>${x.account}</b> 已保存，但没法验证<br>`
            + `<span style="color:#8b949e">${(x.reason || '').slice(0, 90)}</span><br><br>`
            + `cookie 是浏览器给的真值，已经写进 Windows 凭据管理器。<br>`
            + `等你开了加速器 / 代理，再到控制台点「校验全部」确认即可。`);
          return;
        }
        let html = `✓ 账号 <b>${x.account}</b> 绑定成功`;
        if (x.wallet != null) html += `<br>钱包余额 ${x.wallet.toFixed(2)} · ${x.currency_label || ''}`;
        if (x.currency_mismatch) {
          html += `<br><span style="color:#d29922">⚠ 币种 ${x.currency} 与配置的 `
                + `${x.expected_currency} 不一致，去控制台「设置」改一下</span>`;
        }
        if (x.sessionid_recovered) html += '<br>sessionid 已从市场页自动补回';
        msg('ok', html);
      } else {
        msg('bad', '失败：' + (t.error || t.status));
      }
      return;
    }
    msg('warn', '验证超时，去控制台看任务日志。');
  } catch (e) {
    msg('bad', '请求失败：' + e.message);
  }
}

function dmsg(kind, html) {
  const k = kind === 'ok' ? 'ok' : kind === 'bad' ? 'bad' : 'warn';
  $('dataMsg').innerHTML = html ? `<div class="box ${k}">${html}</div>` : '';
}

async function readSteamData() {
  const btn = $('readData');
  btn.disabled = true;
  dmsg('warn', '正在通过浏览器读取 Steam 数据…');

  const svc = await findService();
  if (!svc) { dmsg('bad', '本地服务没在跑，先双击 启动.cmd'); btn.disabled = false; return; }
  const account = ($('account').value || 'acc1').trim();

  let out;
  try {
    out = await window.__steamRead.readAndPush(svc.base, account,
      (step) => dmsg('warn', step));
  } catch (e) {
    if (e && e.cooling) {
      dmsg('warn', `⏳ ${esc(e.message)}`);
    } else {
      dmsg('bad', '读取失败：' + esc(e.message || e));
    }
    btn.disabled = false;
    return;
  }

  // ---- 结果行 ----
  const w = out.wallet || {};
  $('dWallet').textContent = w.wallet != null
    ? `${w.wallet.toFixed(2)}  (币种 ${w.currency}${w.from === 'store-account' ? ', 来自商店页' : ''})`
    : '—';
  $('dSid').textContent = w.steamid
    || (out.saved && out.saved.latest && out.saved.latest.steamid) || '—';

  const inv = out.inventory || {};
  $('dInv').textContent = inv.count != null ? `${inv.count} 件` : '—';
  $('dTrade').textContent = inv.count != null
    ? `${inv.tradable || 0} / ${inv.marketable || 0}` : '—';

  // ---- 登录态诊断 ----
  const lines = [];
  const cs = out.cookies || {};
  const sc = cs['steamcommunity.com'] || {};
  const st = cs['store.steampowered.com'] || {};
  lines.push(`<span class="dim" style="font-size:10.5px">`
    + `社区域: ${sc.total || 0} 个 cookie`
    + `${sc.hasLoginSecure ? ' / 已登录 ✓' : ' / <b style="color:#f85149">无登录态 ✗</b>'}<br>`
    + `商店域: ${st.total || 0} 个 cookie`
    + `${st.hasLoginSecure ? ' / 已登录 ✓' : ' / 无登录态'}</span>`);

  // ---- 余额 ----
  if (out.walletError) {
    lines.push(`<b style="color:#f85149">余额失败</b>：${esc(out.walletError)}`);
    const d = out.diag;
    if (d && d.status) {
      lines.push(`<span class="dim">市场页 HTTP ${d.status} · ${d.len} 字符 · `
        + `标题「${esc(d.title || '空')}」</span>`);
    }
  } else {
    lines.push(`✓ 余额 ${(w.wallet || 0).toFixed(2)}`
      + `${w.from === 'store-account' ? '（从商店账户页读到）' : ''}`);
  }

  // ---- 库存 ----
  if (out.invError) {
    lines.push(`<b style="color:#f85149">库存失败</b>：${esc(out.invError)}`);
  } else {
    const epName = inv.endpoint === 'json' ? '旧接口' : '新接口';
    lines.push(`✓ 库存 ${inv.count} 件（可交易 ${inv.tradable}，${epName}）`);
  }
  if (out.tries && out.tries.length) {
    lines.push('<span class="dim" style="font-size:10.5px">请求记录:</span>');
    for (const t of out.tries) {
      lines.push(`<span class="dim" style="font-size:10px">· `
        + `${t.kind || ''} 第${t.attempt || 1}次 → `
        + `${t.status ? 'HTTP ' + t.status : ''}`
        + `${t.success != null ? ' success=' + t.success : ''}`
        + `${t.len ? ' ' + t.len + '字符' : ''}`
        + `${t.note ? ' ' + esc(t.note) : ''}`
        + `${t.error ? ' ' + esc(t.error) : ''}</span>`);
    }
  }

  const anyOk = !out.walletError || !out.invError;
  dmsg(anyOk ? 'ok' : 'bad', lines.join('<br>'));

  btn.disabled = false;
}

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function umsg(kind, html) {
  const k = kind === 'ok' ? 'ok' : kind === 'bad' ? 'bad' : 'warn';
  $('uuypMsg').innerHTML = html ? `<div class="box ${k}">${html}</div>` : '';
}

async function readUuypAndBind() {
  const btn = $('btnUuyp');
  btn.disabled = true;
  umsg('warn', '正在读取悠悠 cookie…');
  try {
    const r = await window.__uuyp.readUuypCookies();
    const cand = window.__uuyp.guessToken(r.byDomain);
    const cookieHeader = window.__uuyp.buildCookieHeader(r.byDomain);
    const domains = Object.keys(r.byDomain);

    if (!r.total) {
      $('uuypState').textContent = '没有 cookie';
      $('uuypState').className = 'warn';
      umsg('bad', '没读到悠悠 cookie。<br>请先在浏览器打开 '
        + '<a href="https://www.uuyp.com/" target="_blank" style="color:#58a6ff">uuyp.com</a> '
        + '并登录，然后回来点这个按钮。');
      return;
    }

    // 展示诊断
    const lines = [];
    lines.push(`<b>读到 ${r.total} 个 cookie</b>（域：${domains.join(', ')}）`);
    for (const d of domains) {
      const keys = Object.keys(r.byDomain[d]);
      lines.push(`<span style="font-size:10.5px;color:#8b949e">${d}: `
        + keys.slice(0, 14).join(', ') + (keys.length > 14 ? ' …' : '') + '</span>');
    }
    if (cand.length) {
      lines.push(`<br><b style="color:#3fb950">疑似 token 字段：</b>`);
      for (const c of cand) {
        lines.push(`<span style="font-size:10.5px">· ${c.key} (${c.domain}, ${c.len} 字符)`
          + ` = ${esc(String(c.value).slice(0, 22))}…</span>`);
      }
    } else {
      lines.push('<br><span style="color:#d29922">没找到名字像 token 的 cookie</span>');
    }

    // 推给后端
    const svc = await findService();
    if (!svc) {
      $('uuypState').textContent = `${r.total} 个 cookie`;
      $('uuypState').className = 'ok';
      umsg('warn', lines.join('<br>') + '<br><br>本地服务没开，先启动服务再推。');
      return;
    }
    const body = {
      curl: '',
      authorization: cand.find((c) => /token|authorization/i.test(c.key))
        ? cand.find((c) => /token|authorization/i.test(c.key)).value : '',
      cookie: cookieHeader,
      api_key: '',
    };
    const resp = await fetch(svc.base + '/api/venues/youpin_web/bind', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Venue-Write': '1' },
      body: JSON.stringify({ values: body }),
    });
    if (!resp.ok) {
      const t = await resp.text();
      umsg('bad', lines.join('<br>') + `<br><br>推送失败 HTTP ${resp.status} ${esc(t.slice(0, 120))}`);
      return;
    }
    $('uuypState').textContent = `${r.total} 个 cookie 已推送`;
    $('uuypState').className = 'ok';
    lines.push('<br><b style="color:#3fb950">✓ 已推送到本地服务</b>，去控制台「平台 API」点测试');
    umsg('ok', lines.join('<br>'));
  } catch (e) {
    umsg('bad', '出错：' + esc(e.message || e));
  } finally {
    btn.disabled = false;
  }
}

$('btnUuyp').addEventListener('click', readUuypAndBind);
$('readData').addEventListener('click', readSteamData);

/* 打开面板时自动读一次 —— 省得用户还要点。
 * 60 秒内不重复（避免反复开关面板触发 Steam 限流）。 */
async function autoReadOnce() {
  try {
    const st = await chrome.storage.local.get(['lastAutoRead']);
    const now = Date.now();
    if (st.lastAutoRead && now - st.lastAutoRead < 60000) {
      dmsg('warn', '刚读过（60 秒内不重复），需要刷新请点下面的按钮');
      return;
    }
    const svc = await findService();
    if (!svc) return;                       // 没服务就不打扰，状态行已经提示了
    const { got } = await readSteamCookies();
    if (!got.steamLoginSecure) return;       // 没登录就不读
    await chrome.storage.local.set({ lastAutoRead: now });
    await readSteamData();
  } catch (e) {
    /* 自动读失败不吵闹，用户点按钮会看到详细报错 */
  }
}
$('bind').addEventListener('click', bind);
$('refresh').addEventListener('click', refresh);
document.addEventListener('DOMContentLoaded', async () => {
  await refresh();
  await autoReadOnce();
});
