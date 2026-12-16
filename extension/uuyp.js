/* 悠悠有品（UUYP）登录态读取
 *
 * 为什么单独一个文件：悠悠的鉴权 token 可能在
 *   - cookie（httpOnly 的也能读，扩展有这个权限）
 *   - localStorage（需要 content script 注入页面）
 * 这里先读 cookie，同时给一个"在页面里执行"的兜底。
 */
'use strict';

const UUYP_DOMAINS = [
  { domain: 'uuyp.com' },
  { domain: 'youpin898.com' },
];

/** 读两个域下的全部 cookie，按名字归类 */
async function readUuypCookies() {
  const out = {};
  const all = [];
  for (const q of UUYP_DOMAINS) {
    try {
      const list = await chrome.cookies.getAll(q);
      for (const c of list) {
        all.push(c);
        const dom = String(c.domain || '').replace(/^\./, '');
        if (!out[dom]) out[dom] = {};
        out[dom][c.name] = c.value;
      }
    } catch (e) { /* 下一个域 */ }
  }
  return { byDomain: out, total: all.length };
}

/** 从 cookie 集合里猜哪个是 token */
function guessToken(byDomain) {
  const cand = [];
  const WANT = ['token', 'access_token', 'accesstoken', 'authorization',
                'uk', 'userkey', 'user_key', 'sessionid', 'session',
                'uid', 'userid', 'ticket'];
  for (const dom of Object.keys(byDomain)) {
    for (const [k, v] of Object.entries(byDomain[dom])) {
      if (WANT.includes(k.toLowerCase())) {
        cand.push({ key: k, domain: dom, len: String(v).length, value: v });
      }
    }
  }
  return cand;
}

/** 拼成 Cookie 请求头（给后端用） */
function buildCookieHeader(byDomain) {
  // 优先 uuyp.com 域的
  for (const dom of Object.keys(byDomain)) {
    if (dom.includes('uuyp.com')) {
      return Object.entries(byDomain[dom])
        .map(([k, v]) => `${k}=${v}`).join('; ');
    }
  }
  const first = Object.keys(byDomain)[0];
  if (!first) return '';
  return Object.entries(byDomain[first]).map(([k, v]) => `${k}=${v}`).join('; ');
}

window.__uuyp = { readUuypCookies, guessToken, buildCookieHeader };
