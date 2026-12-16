/* 扩展侧：读取 Steam 余额与库存
 *
 * v1.3.0 依据实机诊断的三处修正：
 *
 * 1. 旧库存接口 /profiles/{sid}/inventory/json/730/2/ 返回 200 但没被识别 ——
 *    它的 success 是 **boolean true**，数据在 rgInventory / rgDescriptions，
 *    不是新接口的 assets / descriptions。两种格式现在都解析。
 *
 * 2. 新库存接口 /inventory/{sid}/730/2 会返回 **HTTP 429**（Steam 限流很严），
 *    所以先打旧接口；遇 429 退避等待再试，不硬刚。
 *
 * 3. 余额：market 页需要 steamcommunity 域登录态。该域没 cookie 时，
 *    回落去 store 账户页取（store 域有登录态）。
 */
'use strict';

const INV_APPID = 730;

/* Steam 库存接口限流很凶（429）。被限后必须停手，
 * 否则每次点击都在刷新限流窗口，永远好不了。
 * 这里用 chrome.storage 记一个锁定截止时间，跨 popup 开关都有效。
 */
const LOCK_KEY = 'invLockUntil';
const INV_CONTEXT = 2;

/** 括号配平抠 JSON（支持嵌套与字符串内的花括号） */
function extractJsonObject(text, marker) {
  if (!text) return null;
  const at = text.indexOf(marker);
  if (at < 0) return null;
  const start = text.indexOf('{', at);
  if (start < 0) return null;
  let depth = 0;
  let inStr = false;
  let esc = false;
  for (let i = start; i < text.length; i++) {
    const ch = text[i];
    if (inStr) {
      if (esc) { esc = false; continue; }
      if (ch === '\\') { esc = true; continue; }
      if (ch === '"') inStr = false;
      continue;
    }
    if (ch === '"') { inStr = true; continue; }
    if (ch === '{') depth++;
    else if (ch === '}') {
      depth--;
      if (depth === 0) {
        const raw = text.slice(start, i + 1);
        try { return JSON.parse(raw); } catch (e) { return null; }
      }
    }
  }
  return null;
}

/** steamid 从 steamLoginSecure 前缀取，两个域都查 */
async function steamIdFromCookie() {
  for (const domain of ['steamcommunity.com', 'store.steampowered.com']) {
    try {
      const list = await chrome.cookies.getAll({ domain });
      const ls = list.find((c) => c.name === 'steamLoginSecure');
      if (ls && ls.value) {
        const m = String(ls.value).match(/^(\d{17})/);
        if (m) return m[1];
      }
    } catch (e) { /* 下一个域 */ }
  }
  return null;
}

/** 每个域的 cookie 概况（诊断用） */
async function cookieReport() {
  const out = {};
  for (const domain of ['steamcommunity.com', 'store.steampowered.com']) {
    try {
      const list = await chrome.cookies.getAll({ domain });
      const ls = list.find((c) => c.name === 'steamLoginSecure');
      out[domain] = {
        total: list.length,
        hasLoginSecure: !!ls,
        hasSessionId: list.some((c) => c.name === 'sessionid'),
        cookieAge: ls ? cookieAge(ls.value) : null,
        names: list.map((c) => c.name).slice(0, 24),
      };
    } catch (e) {
      out[domain] = { error: String((e && e.message) || e) };
    }
  }
  return out;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** 解析 steamLoginSecure 里 JWT 的 exp（秒） */
function jwtExp(v) {
  const raw = String(v || '').replace(/%7C%7C/g, '||');
  const at = raw.indexOf('||');
  if (at < 0) return null;
  const seg = raw.slice(at + 2).split('.');
  if (seg.length < 2) return null;
  try {
    let b = seg[1].replace(/-/g, '+').replace(/_/g, '/');
    b += '='.repeat((4 - (b.length % 4)) % 4);
    const d = JSON.parse(atob(b));
    return typeof d.exp === 'number' ? d.exp : null;
  } catch (e) {
    return null;
  }
}

/** cookie 健康度：'剩 23 小时' / '已过期 2 小时' / '无法解析' */
function cookieAge(v) {
  const exp = jwtExp(v);
  if (!exp) return { exp: null, text: '无法解析', expired: null };
  const left = exp - Math.floor(Date.now() / 1000);
  if (left > 0) {
    const h = Math.floor(left / 3600);
    return {
      exp, expired: false,
      text: h >= 1 ? `剩 ${h} 小时` : `剩 ${Math.floor(left / 60)} 分钟`,
    };
  }
  const h = Math.floor(-left / 3600);
  return {
    exp, expired: true,
    text: h >= 1 ? `★ 已过期 ${h} 小时` : '★ 已过期',
  };
}

/** 社区市场页读余额（需 steamcommunity 域登录态） */
async function fetchWalletFromMarket() {
  const url = 'https://steamcommunity.com/market/?l=schinese';
  const diag = { url, status: 0, len: 0, title: '', hasWallet: false };

  let r;
  try {
    r = await fetch(url, { credentials: 'include', redirect: 'follow' });
  } catch (e) {
    diag.error = String((e && e.message) || e);
    const err = new Error('请求市场页失败：' + diag.error);
    err.diag = diag;
    throw err;
  }

  diag.status = r.status;
  const html = await r.text();
  diag.len = html.length;
  const tm = html.match(/<title[^>]*>([^<]{0,80})<\/title>/i);
  diag.title = tm ? tm[1].trim() : '';

  const wallet = extractJsonObject(html, 'g_rgWalletInfo');
  diag.hasWallet = !!wallet;

  if (!wallet) {
    const err = new Error(
      `市场页没有 g_rgWalletInfo（HTTP ${r.status}, ${diag.len} 字符, `
      + `标题「${diag.title || '空'}」）—— steamcommunity.com 域未登录；`
      + 'Steam 允许匿名浏览市场，但余额只在登录后注入');
    err.diag = diag;
    throw err;
  }

  let sid = null;
  const s1 = html.match(/"steamid"\s*:\s*"(\d{17})"/)
          || html.match(/g_steamID\s*=\s*["'](\d{17})["']/);
  if (s1) sid = s1[1];

  return {
    wallet: parseInt(wallet.wallet_balance || '0', 10) / 100,
    currency: parseInt(wallet.wallet_currency || '0', 10),
    steamid: sid,
    diag,
  };
}

/** 回落：store 账户页读余额（store 域有登录态） */
async function fetchWalletFromStore() {
  const url = 'https://store.steampowered.com/account/?l=schinese';
  const diag = { url, status: 0, len: 0, sample: '' };
  const r = await fetch(url, { credentials: 'include', redirect: 'follow' });
  diag.status = r.status;
  const html = await r.text();
  diag.len = html.length;

  const patterns = [
    /钱包余额[^\d¥￥]{0,40}[¥￥]\s*([\d,]+(?:\.\d{1,2})?)/,
    /[¥￥]\s*([\d,]+\.\d{2})/,
    /"wallet_balance"\s*:\s*"?([\d.]+)"?/,
  ];
  for (const re of patterns) {
    const m = html.match(re);
    if (m) {
      diag.sample = m[0].slice(0, 60);
      return {
        wallet: parseFloat(String(m[1]).replace(/,/g, '')),
        currency: 23, diag, from: 'store-account',
      };
    }
  }
  diag.sample = html.replace(/\s+/g, ' ').slice(0, 200);
  return { wallet: null, currency: null, diag, from: 'store-account' };
}

/** 统一余额：先市场页，失败回落 store 账户页 */
async function fetchWallet() {
  try {
    const w = await fetchWalletFromMarket();
    return { ...w, from: 'market' };
  } catch (e) {
    let second = null;
    try {
      second = await fetchWalletFromStore();
    } catch (e2) {
      const err = new Error(e.message + '；store 账户页也失败：'
        + String((e2 && e2.message) || e2));
      err.diag = e.diag;
      throw err;
    }
    if (second.wallet != null) return second;
    const err = new Error(e.message
      + `；store 账户页也没找到余额（HTTP ${second.diag.status}, `
      + `${second.diag.len} 字符）`);
    err.diag = e.diag;
    err.storeDiag = second.diag;
    throw err;
  }
}

/** 归一化两种接口格式 */
function normalizeInventory(j, kind) {
  const items = [];
  let tradable = 0;
  let marketable = 0;

  if (kind === 'json') {
    const inv = j.rgInventory || {};
    const desc = j.rgDescriptions || {};
    for (const assetid of Object.keys(inv)) {
      const a = inv[assetid] || {};
      const key = `${a.classid}_${a.instanceid || '0'}`;
      const de = desc[key] || {};
      const t = de.tradable === 1 || de.tradable === '1' || de.tradable === true;
      const m = de.marketable === 1 || de.marketable === '1' || de.marketable === true;
      if (t) tradable++;
      if (m) marketable++;
      items.push({
        assetid, classid: a.classid,
        market_hash_name: de.market_hash_name || de.name || '',
        name: de.name || '', type: de.type || '',
        tradable: t, marketable: m,
        icon: de.icon_url || '', amount: '1',
      });
    }
    return { count: items.length, tradable, marketable, items };
  }

  const assets = j.assets || [];
  const descs = j.descriptions || [];
  const byClass = {};
  for (const de of descs) byClass[de.classid] = de;
  for (const a of assets) {
    const de = byClass[a.classid] || {};
    const t = de.tradable === 1 || de.tradable === '1';
    const m = de.marketable === 1 || de.marketable === '1';
    if (t) tradable++;
    if (m) marketable++;
    items.push({
      assetid: a.assetid, classid: a.classid,
      market_hash_name: de.market_hash_name || de.name || '',
      name: de.name || '', type: de.type || '',
      tradable: t, marketable: m,
      icon: de.icon_url || '', amount: a.amount || '1',
    });
  }
  return {
    count: j.total_inventory_count || items.length,
    tradable, marketable, items,
  };
}

/** 读库存：旧接口优先（新接口限流严重），429 退避 */
async function fetchInventory(steamid, onStep) {
  if (!steamid) throw new Error('拿不到 steamid（cookie 里没有 steamLoginSecure）');
  const step = onStep || (() => {});

  // 冷却锁：还在限流窗口里就直接拒绝，不浪费请求
  try {
    const st = await chrome.storage.local.get([LOCK_KEY]);
    const until = st[LOCK_KEY] || 0;
    if (until > Date.now()) {
      const left = Math.ceil((until - Date.now()) / 1000);
      const err = new Error(
        `Steam 限流冷却中，还需等 ${left} 秒（${Math.ceil(left / 60)} 分钟）。`
        + ' 这段时间请别再点 —— 每点一次都在重置限流窗口。'
        + ' 想更快解决：在加速器里换个节点。');
      err.cooling = left;
      throw err;
    }
  } catch (e) {
    if (e.cooling) throw e;
    /* storage 失败就算了，继续 */
  }

  const endpoints = [
    {
      kind: 'json',
      url: `https://steamcommunity.com/profiles/${steamid}/inventory/json/`
        + `${INV_APPID}/${INV_CONTEXT}/?l=schinese`,
    },
    {
      kind: 'v2',
      url: `https://steamcommunity.com/inventory/${steamid}/${INV_APPID}/${INV_CONTEXT}`
        + `?l=schinese&count=2000`,
    },
  ];

  const tries = [];
  for (const ep of endpoints) {
    for (let attempt = 1; attempt <= 2; attempt++) {
      try {
        const r = await fetch(ep.url, { credentials: 'include' });
        const txt = await r.text();
        let j = null;
        try { j = JSON.parse(txt); } catch (e) { /* 非 JSON */ }

        const okShape = j && (
          j.success === 1 || j.success === true
          || Array.isArray(j.assets)
          || (j.rgInventory && typeof j.rgInventory === 'object'));

        tries.push({
          url: ep.url.slice(0, 84), kind: ep.kind, attempt,
          status: r.status, len: txt.length,
          success: j ? j.success : null,
          note: j ? (j.Error || j.error || null)
                  : txt.replace(/\s+/g, ' ').slice(0, 60),
        });

        if (r.status === 429) {
          // 优先信 Steam 给的 Retry-After，没有就用递增退避
          let waitMs = 0;
          try {
            const ra = r.headers.get('Retry-After');
            if (ra) {
              const n = parseInt(ra, 10);
              if (!isNaN(n) && n > 0) waitMs = n * 1000;
              else {
                const t = Date.parse(ra);
                if (!isNaN(t)) waitMs = Math.max(0, t - Date.now());
              }
            }
          } catch (e) { /* 忽略 */ }
          if (!waitMs) waitMs = 90000 * attempt;   // 90s / 180s

          try {
            await chrome.storage.local.set({ [LOCK_KEY]: Date.now() + waitMs });
          } catch (e) { /* 忽略 */ }

          const mins = Math.ceil(waitMs / 60000);
          step(`被 Steam 限流（429）。已锁定 ${mins} 分钟，期间请勿重复点击。`);
          await sleep(Math.min(waitMs, 20000));    // 本次最多等 20s 就返回
          const err = new Error(
            `Steam 限流（429）。冷却 ${mins} 分钟，`
            + '这期间点按钮也不会成功，反而会重置限流窗口。'
            + '建议：等完再点，或换个加速器节点。');
          err.cooling = Math.ceil(waitMs / 1000);
          err.tries = tries;
          throw err;
        }

        if (okShape) {
          const inv = normalizeInventory(j, ep.kind);
          if (inv.count > 0 || j.success === 1 || j.success === true) {
            return { ...inv, tries, endpoint: ep.kind };
          }
        }
        break;
      } catch (e) {
        tries.push({
          url: ep.url.slice(0, 84), kind: ep.kind, attempt,
          error: String((e && e.message) || e),
        });
        break;
      }
    }
  }

  const err = new Error('库存接口没拿到数据（见尝试记录）');
  err.tries = tries;
  throw err;
}

/** 完整流程：余额 + 库存 → 推本地服务。任一失败不阻断另一个。 */
async function readAndPush(apiBase, account, onStep) {
  const step = onStep || (() => {});
  const out = {
    wallet: null, inventory: null, walletError: null,
    invError: null, diag: null, tries: null, cookies: null,
  };

  step('检查登录态…');
  out.cookies = await cookieReport();
  out.communityLoggedIn = !!(out.cookies['steamcommunity.com']
    && out.cookies['steamcommunity.com'].hasLoginSecure);

  step('读取 SteamID…');
  let sid = await steamIdFromCookie();

  step('读取钱包余额…');
  try {
    const w = await fetchWallet();
    out.wallet = {
      wallet: w.wallet, currency: w.currency,
      steamid: w.steamid || sid, from: w.from,
    };
    out.diag = w.diag;
    if (w.steamid) sid = w.steamid;
  } catch (e) {
    out.walletError = e.message;
    out.diag = e.diag || null;
  }

  step(`读取库存（steamid ${sid || '未知'}）…`);
  try {
    out.inventory = await fetchInventory(sid, step);
    out.tries = out.inventory.tries;
  } catch (e) {
    out.invError = e.message;
    out.tries = e.tries || null;
  }

  // 两项都没读到就别推空快照 —— 否则会用 inv=0 / wallet=null
  // 覆盖掉后端已经读到的真实数据
  if (!out.wallet && !out.inventory) {
    out.skipped = true;
    return out;
  }

  step('推送到本地服务…');
  const inv = out.inventory || { count: 0, tradable: 0, marketable: 0, items: [] };
  const body = {
    account, steamid: sid,
    wallet: out.wallet ? out.wallet.wallet : null,
    currency: out.wallet ? out.wallet.currency : null,
    inv_count: out.inventory ? inv.count : null,
    inv_tradable: out.inventory ? inv.tradable : null,
    inv_marketable: out.inventory ? inv.marketable : null,
    inv_value: null,
    items: out.inventory ? inv.items : [],
    source: 'extension',
  };
  const r = await fetch(apiBase + '/api/console/accounts/raw-snapshot', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Venue-Write': '1' },
    body: JSON.stringify(body),
  });
  if (!r.ok) {
    const t = await r.text();
    throw new Error('本地服务拒收: HTTP ' + r.status + ' ' + t.slice(0, 120));
  }
  out.saved = await r.json();
  return out;
}

window.__steamRead = {
  fetchWallet, fetchWalletFromMarket, fetchWalletFromStore,
  fetchInventory, readAndPush, steamIdFromCookie,
  cookieReport, extractJsonObject, jwtExp, cookieAge,
};
