"""FastAPI 看板: 资金池 / 资产状态机 / 决策 / 订单 / 告警."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from decimal import Decimal
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

from app.config import settings
from app.core.logging import get_logger, setup_logging
from app.core.money import to_dec
from app.core.timeutil import epoch, utcnow
from app.db.base import DB
from app.db.repo import (
    AlertRepo, AssetRepo, CapitalRepo, DecisionRepo, OrderRepo, TickRepo,
)

log = get_logger("api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    await DB.init_schema()
    log.info("api up", port=settings.API_PORT, dry_run=settings.DRY_RUN)
    from app.web import autosync  # noqa: E402

    autosync.start()
    try:
        yield
    finally:
        await autosync.stop()
        await DB.close()


app = FastAPI(title="Steam Supply Bot", version="1.0.0", lifespan=lifespan)

from app.api.venues_api import router as venues_router  # noqa: E402
from app.api.console_api import router as console_router  # noqa: E402
from app.web import auto as _auto_tasks  # noqa: E402,F401  自动购买 / 出售提醒
from app.web import paper as _paper_tasks  # noqa: E402,F401  模拟交易

app.include_router(venues_router)
app.include_router(console_router)

STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# 浏览器扩展（chrome-extension://<id>）的 fetch 需要放行。
# 只允许扩展来源，不放开通配 —— 避免网页里的脚本跨站打本地接口。
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^(chrome-extension|moz-extension)://.*$",
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    max_age=600,
)


@app.middleware("http")
async def no_cache_static(request, call_next):
    """静态资源强制 revalidate.

    否则开发时改了 app.js，浏览器还用旧的，看起来像"代码没生效"。
    """
    resp = await call_next(request)
    if request.url.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    return resp


def _j(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, dict):
        return {k: _j(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_j(v) for v in obj]
    return obj


# ══════════════════════════════════════════════════════════
# API
# ══════════════════════════════════════════════════════════
@app.get("/api/health")
async def health() -> dict:
    return {
        "ok": True, "ts": epoch(), "dry_run": settings.DRY_RUN,
        "db": settings.DB_URL.split("://")[0],
        "appid": settings.STEAM_APPID, "currency": settings.STEAM_CURRENCY,
    }


@app.get("/api/summary")
async def summary() -> dict:
    async with DB.session() as s:
        pools = await CapitalRepo.snapshot(s)
        assets = await AssetRepo.summary(s)
        orders = await OrderRepo.recent(s, limit=20)
        alerts = await AlertRepo.recent(s, limit=10)
        ticks = await TickRepo.count(s)
        coverage = await TickRepo.coverage(s)
    return _j({
        "dry_run": settings.DRY_RUN,
        "db": settings.DB_URL.split("://")[0],
        "appid": settings.STEAM_APPID,
        "capital": pools,
        "assets": assets,
        "ticks": ticks,
        "partitions": len(coverage),
        "fees": {
            "steam": float(settings.steam_sell_fee_rate),
            "platform": float(settings.PLATFORM_FEE),
            "balance_discount": float(settings.BALANCE_DISCOUNT),
        },
        "params": {
            "capital_cash": float(settings.CAPITAL_CASH),
            "capital_wallet": float(settings.CAPITAL_WALLET),
            "daily_rate": float(settings.DAILY_RATE),
            "hold_days": settings.HOLD_DAYS,
            "min_roi": float(settings.MIN_ROI),
            "min_annualized": float(settings.MIN_ANNUALIZED),
        },
        "orders": [{k: o[k] for k in
                    ("client_order_id", "account", "side", "item_key", "price_cents",
                     "status", "created_at")} for o in orders],
        "alerts": [{k: a[k] for k in ("alert_id", "ts", "level", "code", "message")}
                   for a in alerts],
    })


@app.get("/api/signals")
async def signals(discount: float | None = None, routes: str = "A,B") -> dict:
    from app.strategy.signals import build_signals

    async with DB.session() as s:
        sigs = await build_signals(
            s, cross_discount=discount if discount is not None else float(settings.BALANCE_DISCOUNT),
            routes=tuple(routes.split(",")),
        )
    return _j({"count": len(sigs), "signals": [x.as_dict() for x in sigs]})


@app.get("/api/select")
async def select_endpoint(
    capital: float = Query(default=None),
    daily_rate: float | None = None,
    discount: float | None = None,
) -> dict:
    from app.finance.knapsack import build_candidates, concentration_check, select
    from app.strategy.signals import build_signals

    cap = to_dec(capital if capital is not None else float(settings.CAPITAL_CASH))
    cfg = settings
    if daily_rate is not None:
        cfg = cfg.model_copy(update={"DAILY_RATE": to_dec(daily_rate)})
    async with DB.session() as s:
        sigs = await build_signals(
            s, cross_discount=discount if discount is not None else float(settings.BALANCE_DISCOUNT),
            cfg=cfg, daily_rate=to_dec(daily_rate) if daily_rate is not None else None,
        )
        plans = [p for x in sigs for p in x.plans]
        sel_notes: list[str] = []
        cands = build_candidates(plans, cap, cfg, sel_notes)
        res = select(cands, cap, cfg)
        res.notes[:0] = sel_notes
        warns = concentration_check(res, cfg)
    out = res.as_dict()
    out["warnings"] = warns
    return _j(out)


@app.get("/api/decisions")
async def decisions(limit: int = 100, selected_only: bool = False) -> dict:
    async with DB.session() as s:
        rows = await DecisionRepo.recent(s, limit=limit, selected_only=selected_only)
    return _j({"count": len(rows), "decisions": rows})


@app.get("/api/orders")
async def orders(limit: int = 100, account: str | None = None) -> dict:
    async with DB.session() as s:
        rows = await OrderRepo.recent(s, limit=limit, account=account)
    return _j({"count": len(rows), "orders": rows})


@app.get("/api/assets")
async def assets(state: str | None = None) -> dict:
    async with DB.session() as s:
        if state:
            rows = await AssetRepo.by_state(s, state.upper(), limit=500)
        else:
            rows = []
            for st in ("COOLDOWN", "AVAILABLE", "LISTED", "SOLD"):
                rows.extend(await AssetRepo.by_state(s, st, limit=200))
        summary = await AssetRepo.summary(s)
    return _j({"summary": summary, "count": len(rows), "assets": rows[:500]})


@app.get("/api/alerts")
async def alerts(limit: int = 100) -> dict:
    async with DB.session() as s:
        rows = await AlertRepo.recent(s, limit=limit)
    return _j({"count": len(rows), "alerts": rows})


@app.get("/api/prices/{item_key:path}")
async def prices(item_key: str, days: int = 7, limit: int = 2000) -> dict:
    from app.strategy.indicators import build_series, summarize

    since = epoch(utcnow()) - days * 86400
    async with DB.session() as s:
        rows = await TickRepo.series(s, item_key, since_ts=since, limit=limit)
    s_ = build_series(item_key, "steam_market", rows)
    return _j({"item_key": item_key, "summary": summarize(s_),
               "points": [{"ts": int(t), "p": round(float(p), 4)}
                          for t, p in zip(s_.ts, s_.price)][-500:]})


@app.get("/api/breaker")
async def breaker() -> dict:
    from app.risk.circuit import CircuitBreaker

    return _j({"accounts": CircuitBreaker.status()})


# ══════════════════════════════════════════════════════════
# 看板页面
# ══════════════════════════════════════════════════════════
DASHBOARD = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Steam Supply Bot</title>
<style>
:root{--bg:#0d1117;--card:#161b22;--line:#30363d;--fg:#e6edf3;--dim:#8b949e;
--ok:#3fb950;--warn:#d29922;--bad:#f85149;--acc:#58a6ff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
header{padding:14px 20px;border-bottom:1px solid var(--line);display:flex;
gap:16px;align-items:center;flex-wrap:wrap}
h1{font-size:15px;margin:0;font-weight:600}
.badge{padding:2px 8px;border-radius:10px;font-size:11px;border:1px solid}
.b-dry{color:var(--warn);border-color:var(--warn)}
.b-live{color:var(--bad);border-color:var(--bad)}
.b-ok{color:var(--ok);border-color:var(--ok)}
main{padding:16px 20px;display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));align-items:start;align-content:start}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:12px 14px;overflow:hidden}
.card h2{font-size:12px;margin:0 0 10px;color:var(--dim);font-weight:600;
text-transform:uppercase;letter-spacing:.06em}
table{width:100%;border-collapse:collapse;font-size:12px}
th{text-align:left;color:var(--dim);font-weight:500;padding:3px 6px;
border-bottom:1px solid var(--line)}
td{padding:3px 6px;border-bottom:1px solid #21262d;white-space:nowrap;
overflow:hidden;text-overflow:ellipsis;max-width:220px}
tr:hover td{background:#1c2129}
.kv{display:grid;grid-template-columns:1fr auto;gap:4px 10px;font-size:12px}
.kv span:nth-child(odd){color:var(--dim)}
.pos{color:var(--ok)}.neg{color:var(--bad)}.dim{color:var(--dim)}
button{background:#21262d;color:var(--fg);border:1px solid var(--line);
border-radius:6px;padding:5px 12px;cursor:pointer;font:inherit;font-size:12px}
button:hover{border-color:var(--acc);color:var(--acc)}
pre{margin:0;font-size:11px;color:var(--dim);max-height:220px;overflow:auto}
.full{grid-column:1/-1}
.vrow{border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin-bottom:10px}
.vhead{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.vname{font-weight:600;min-width:92px}
.vurl{flex:1;font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.vacts{display:flex;gap:6px}
.b-off{color:var(--dim);border-color:var(--line)}
.vmeta{margin-top:6px;font-size:11px;line-height:1.8}
.mk{background:#21262d;padding:1px 6px;border-radius:4px;margin-right:6px;font-size:11px}
.vform{display:grid;gap:8px;margin-top:10px;border-top:1px dashed var(--line);padding-top:10px}
.fld{display:grid;gap:3px}
.fld>span{font-size:12px;color:var(--dim)}
.fld input{background:#0d1117;border:1px solid var(--line);border-radius:6px;
padding:6px 8px;color:var(--fg);font:inherit;font-size:12px;width:100%}
.fld input:focus{border-color:var(--acc);outline:none}
.fld small{font-size:11px;color:#6e7681}
.req{color:var(--bad);margin-left:2px}
.fbtns{display:flex;gap:8px;margin-top:2px}
.vres{margin-top:8px;font-size:12px;min-height:1px}
.vres .tag{display:inline-block;padding:1px 7px;border-radius:9px;margin-right:6px;font-size:11px}
.t-ok{background:#10331c;color:var(--ok);border:1px solid #1f6f33}
.t-bad{background:#3a1114;color:var(--bad);border:1px solid #7d2429}
.t-warn{background:#332b10;color:var(--warn);border:1px solid #7d6216}
.danger:hover{border-color:var(--bad);color:var(--bad)}
</style></head><body>
<header>
  <h1>Steam Supply Bot</h1>
  <span id="mode" class="badge">…</span>
  <span id="db" class="badge b-ok">…</span>
  <button onclick="refresh()">刷新</button>
  <span id="ts" class="dim" style="margin-left:auto"></span>
</header>
<main>
  <div class="card"><h2>资金池</h2><div id="pools" class="kv"></div></div>
  <div class="card"><h2>资产状态机</h2><div id="assets" class="kv"></div></div>
  <div class="card"><h2>参数</h2><div id="params" class="kv"></div></div>
  <div class="card full"><h2>选品清单</h2><div id="picks"><span class="dim">点"跑一次选品"</span></div>
    <div style="margin-top:10px"><button onclick="runSelect()">跑一次选品</button>
    <span id="selmsg" class="dim" style="margin-left:10px"></span></div></div>
  <div class="card full"><h2>平台 API 绑定（A 线货源）</h2>
    <div id="venues"><span class="dim">加载中…</span></div>
    <div style="margin-top:10px" class="dim" style="font-size:11px">
      凭证只写入 Windows 凭据管理器，不回显原文。绑定后
      <code>/api/select</code> 会用真实第三方价替换掉「Steam 价 × 折扣」的近似估算。
    </div>
  </div>
  <div class="card full"><h2>最近订单</h2><div id="orders"></div></div>
  <div class="card full"><h2>告警</h2><div id="alerts"></div></div>
</main>
<script>
const $=id=>document.getElementById(id);
const fmt=n=>(n==null?'-':Number(n).toLocaleString('zh-CN',
  {minimumFractionDigits:2,maximumFractionDigits:2}));
const pct=n=>(n==null?'-':(Number(n)*100).toFixed(2)+'%');
async function j(u){const r=await fetch(u);if(!r.ok)throw new Error(u+' '+r.status);return r.json()}
function kv(el,obj){el.innerHTML=Object.entries(obj).map(([k,v])=>
  `<span>${k}</span><span>${v}</span>`).join('')}
async function refresh(){
  try{
    const d=await j('/api/summary');
    $('mode').textContent=d.dry_run?'DRY_RUN':'LIVE';
    $('mode').className='badge '+(d.dry_run?'b-dry':'b-live');
    $('db').textContent=d.db;
    $('ts').textContent=new Date().toLocaleString('zh-CN');
    kv($('pools'),{cash:fmt(d.capital.cash.balance),cash_locked:fmt(d.capital.cash.locked),
      wallet:fmt(d.capital.wallet.balance),wallet_locked:fmt(d.capital.wallet.locked)});
    kv($('assets'),{COOLDOWN:d.assets.COOLDOWN||0,AVAILABLE:d.assets.AVAILABLE||0,
      LISTED:d.assets.LISTED||0,SOLD:d.assets.SOLD||0,ticks:d.ticks,partitions:d.partitions});
    kv($('params'),{steam_fee:pct(d.fees.steam),platform_fee:pct(d.fees.platform),
      balance_discount:pct(d.fees.balance_discount),daily_rate:d.params.daily_rate,
      hold_days:d.params.hold_days,min_roi:pct(d.params.min_roi),
      min_annualized:pct(d.params.min_annualized),capital_cash:fmt(d.params.capital_cash)});
    $('orders').innerHTML=d.orders.length?'<table><tr><th>id</th><th>side</th>'+
      '<th>item</th><th>price_cents</th><th>status</th></tr>'+d.orders.map(o=>
      `<tr><td>${o.client_order_id.slice(0,10)}</td><td>${o.side}</td>
       <td title="${o.item_key}">${o.item_key.slice(0,40)}</td>
       <td>${o.price_cents}</td><td>${o.status}</td></tr>`).join('')+'</table>'
      :'<span class="dim">无</span>';
    $('alerts').innerHTML=d.alerts.length?'<table><tr><th>ts</th><th>level</th>'+
      '<th>code</th><th>message</th></tr>'+d.alerts.map(a=>
      `<tr><td>${new Date(a.ts*1000).toLocaleTimeString('zh-CN')}</td>
       <td class="${a.level==='CRIT'?'neg':a.level==='WARN'?'':'pos'}">${a.level}</td>
       <td>${a.code}</td><td title="${a.message}">${a.message.slice(0,90)}</td></tr>`).join('')
      +'</table>':'<span class="dim">无</span>';
  }catch(e){$('ts').textContent='ERR '+e.message}
}
async function runSelect(){
  $('selmsg').textContent='计算中…';
  try{
    const r=await j('/api/select');
    $('selmsg').textContent=`cost=${fmt(r.total_cost)} profit=${fmt(r.total_profit)} `+
      `roi=${pct(r.roi)} positions=${r.n_positions} leftover=${fmt(r.leftover)}`;
    $('picks').innerHTML=r.picks.length?'<table><tr><th>item</th><th>qty</th>'+
      '<th>cost</th><th>profit</th><th>roi</th><th>ann</th><th>route</th></tr>'+
      r.picks.map(p=>`<tr><td title="${p.item_key}">${p.item_key.slice(0,42)}</td>
      <td>${p.qty}</td><td>${fmt(p.cost)}</td>
      <td class="${p.profit>0?'pos':'neg'}">${fmt(p.profit)}</td>
      <td class="${p.roi>0?'pos':'neg'}">${pct(p.roi)}</td><td>${pct(p.annualized)}</td>
      <td>${p.route}</td></tr>`).join('')+'</table>'
      :'<span class="dim">无候选达门槛 (扣完 15% 手续费 + 8 天计息后 4% 净利很难过)</span>';
  }catch(e){$('selmsg').textContent='ERR '+e.message}
}
let VENUES = {};
function setRes(venue, kind, msg){
  const el = document.getElementById('vr-'+venue);
  if(!el) return;
  const tag = kind==='ok' ? 't-ok' : (kind==='bad' ? 't-bad' : 't-warn');
  const label = kind==='ok' ? '成功' : (kind==='bad' ? '失败' : '注意');
  el.innerHTML = `<span class="tag ${tag}">${label}</span>${msg}`;
}
async function loadVenues(){
  const box = $('venues');
  try{
    const d = await j('/api/venues');
    VENUES = {};
    (d.venues||[]).forEach(v => VENUES[v.venue] = v);
    box.innerHTML = (d.venues||[]).map(venueRow).join('')
      || '<span class="dim">没有可用平台</span>';
  }catch(e){
    box.innerHTML = '<span class="neg">加载失败: '+e.message+'</span>';
  }
}
function venueRow(v){
  const masked = Object.entries(v.masked||{})
    .map(([k,val]) => `<span class="mk">${k}=${val}</span>`).join('')
    || '<span class="mk">无凭证</span>';
  return `<div class="vrow">
    <div class="vhead">
      <span class="vname">${v.name}</span>
      <span class="badge ${v.bound?'b-ok':'b-off'}">${v.bound?'已绑定':'未绑定'}</span>
      <span class="vurl dim">${v.base_url||'（未设 base_url）'}</span>
      <span class="vacts">
        <button onclick="showBind('${v.venue}')">${v.bound?'改绑':'绑定'}</button>
        <button onclick="testVenue('${v.venue}')">测试</button>
        ${v.bound?`<button class="danger" onclick="unbindVenue('${v.venue}')">解绑</button>`:''}
        <button onclick="signPreview('${v.venue}')">看签名</button>
      </span>
    </div>
    <div class="vmeta dim">${masked}${v.note?' · '+v.note:''}</div>
    <div id="vb-${v.venue}"></div>
    <div class="vres" id="vr-${v.venue}"></div>
  </div>`;
}
function showBind(venue){
  const v = VENUES[venue];
  if(!v) return;
  document.getElementById('vb-'+venue).innerHTML = `
    <form class="vform" onsubmit="submitBind(event,'${venue}')">
      ${(v.fields||[]).map(f=>`
        <label class="fld">
          <span>${f.label}${f.required?'<b class="req">*</b>':''}</span>
          <input name="${f.key}" type="${f.secret?'password':'text'}"
                 placeholder="${(f.placeholder||'').replace(/"/g,'&quot;')}"
                 autocomplete="off" spellcheck="false"
                 ${f.required?'required':''}>
          ${f.hint?`<small>${f.hint}</small>`:''}
        </label>`).join('')}
      <div class="fbtns">
        <button type="submit">保存并测试</button>
        <button type="button" onclick="closeVB('${venue}')">取消</button>
      </div>
    </form>`;
  document.getElementById('vr-'+venue).innerHTML='';
}
function closeVB(venue){
  document.getElementById('vb-'+venue).innerHTML='';
}
async function submitBind(e, venue){
  e.preventDefault();
  const values = {};
  new FormData(e.target).forEach((val,k)=>{
    const s = String(val).trim();
    if(s) values[k] = s;
  });
  if(!Object.keys(values).length){ setRes(venue,'warn','没有填写任何字段'); return; }
  setRes(venue, 'warn', '正在保存并测试连通性…');
  try{
    const r = await fetch('/api/venues/'+venue+'/bind', {
      method:'POST',
      headers:{'Content-Type':'application/json','X-Venue-Write':'1'},
      body: JSON.stringify({values})
    });
    const d = await r.json();
    if(!r.ok){ setRes(venue,'bad', d.detail||('HTTP '+r.status)); return; }
    if(!d.ok){ setRes(venue,'bad', d.message||'保存失败'); return; }
    const t = d.test||{};
    const extra = t.ok
      ? `连通性通过 · ${t.latency_ms||0} ms`
      : `连通性失败 [${t.stage||'?'}] ${t.message||''}`;
    setRes(venue, t.ok?'ok':'warn', `${d.message} · ${extra}`);
    closeVB(venue);
    loadVenues();
  }catch(err){
    setRes(venue,'bad','请求失败: '+err.message);
  }
}
async function testVenue(venue){
  setRes(venue,'warn','测试中…');
  try{
    const r = await fetch('/api/venues/'+venue+'/test', {
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({timeout:15})
    });
    const d = await r.json();
    if(!r.ok){ setRes(venue,'bad', d.detail||('HTTP '+r.status)); return; }
    const bits = [`阶段=${d.stage||'?'}`];
    if(d.http_status) bits.push(`HTTP ${d.http_status}`);
    if(d.latency_ms) bits.push(`${d.latency_ms} ms`);
    if(d.detail && d.detail.code!==undefined) bits.push(`code=${d.detail.code}`);
    setRes(venue, d.ok?'ok':'bad', `[${bits.join(' · ')}] ${d.message||''}`);
  }catch(err){
    setRes(venue,'bad','请求失败: '+err.message);
  }
}
async function unbindVenue(venue){
  if(!confirm('确认解绑 '+(VENUES[venue]?.name||venue)+' ？凭证将从凭据管理器删除'))
    return;
  setRes(venue,'warn','解绑中…');
  try{
    const r = await fetch('/api/venues/'+venue, {
      method:'DELETE', headers:{'X-Venue-Write':'1'}
    });
    const d = await r.json();
    setRes(venue, d.ok?'ok':'bad', d.message||'');
    loadVenues();
  }catch(err){
    setRes(venue,'bad','请求失败: '+err.message);
  }
}
async function signPreview(venue){
  setRes(venue,'warn','生成签名预览…');
  try{
    const d = await j('/api/venues/sign-preview/'+venue);
    const q = Object.entries(d.query||{}).map(([k,v])=>`${k}=${v}`).join('&');
    setRes(venue,'ok',
      `<div class="dim" style="margin-top:4px">
        <div>${d.demo?'（未绑定，用 DEMO 值演示）':''} 算法 ${d.sign_spec.algo}
        ${d.sign_spec.upper?'(大写)':''} · 位置 ${d.sign_spec.position}→${d.sign_spec.param_name}</div>
        <div>模板 <code>${d.sign_spec.template}</code></div>
        <div style="word-break:break-all">${d.url}?${q}</div>
        <div>${d.hint}</div>
      </div>`);
  }catch(err){
    setRes(venue,'bad','请求失败: '+err.message);
  }
}
refresh();setInterval(refresh,15000);
loadVenues().then(()=>{
  const want = new URLSearchParams(location.search).get("bind");
  if(want && VENUES[want]) showBind(want);
});
runSelect();
</script></body></html>"""


@app.get("/", response_class=HTMLResponse)
async def dashboard() -> Any:
    """控制台首页（静态文件，前后端分离，方便改样式）."""
    index = STATIC_DIR / "index.html"
    if not index.exists():
        return HTMLResponse(
            "<h1>缺少 app/api/static/index.html</h1>"
            "<p>前端文件不完整，请从仓库重新拉取。</p>", status_code=500)
    return FileResponse(str(index), media_type="text/html")


def run() -> None:
    import uvicorn

    uvicorn.run("app.api.main:app", host=settings.API_HOST, port=settings.API_PORT,
                log_level=settings.LOG_LEVEL.lower())


if __name__ == "__main__":
    run()
