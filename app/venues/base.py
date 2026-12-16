"""第三方平台适配器基类 + 签名框架."""
from __future__ import annotations

import hashlib
import hmac
import random
import string
import time
import urllib.parse
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

import httpx

from app.core.logging import get_logger
from app.core.money import to_dec

log = get_logger("venues.base")

SignAlgo = Literal["md5", "sha1", "sha256", "hmac_sha256", "none"]


class VenueError(Exception):
    """平台返回的业务错误."""

    def __init__(self, msg: str, code: str | int | None = None, raw: Any = None):
        super().__init__(msg)
        self.code = code
        self.raw = raw


@dataclass
class CredField:
    """一个凭证字段的元信息（前端表单直接照这个渲染）."""
    key: str
    label: str
    placeholder: str = ""
    secret: bool = True          # True → 前端用 password 输入 + 存 keyring 后只回显掩码
    required: bool = True
    hint: str = ""


@dataclass
class SignSpec:
    """签名规则（可配置，不用改代码就能适配不同平台的文档）.

    template 里可用的占位符:
        {app_key} {app_secret} {timestamp} {nonce} {method} {path}
        {body}   (query 或 form 的 k=v 按 key 升序拼接)
    """
    algo: SignAlgo = "md5"
    template: str = "{app_secret}{app_key}{timestamp}{nonce}"
    upper: bool = False
    # 签名放在哪: query / header / body
    position: Literal["query", "header", "body"] = "query"
    param_name: str = "sign"
    # 通用参数的字段名（各家不同，可改）
    key_param: str = "app_key"
    ts_param: str = "timestamp"
    nonce_param: str = "nonce"
    ts_unit: Literal["s", "ms"] = "s"

    def build(self, app_key: str, app_secret: str, method: str, path: str,
              payload: dict[str, Any] | None = None) -> tuple[str, dict[str, str]]:
        """返回 (签名值, 需要一起发出去的通用参数)."""
        ts = str(int(time.time() * (1000 if self.ts_unit == "ms" else 1)))
        nonce = "".join(random.choices(string.ascii_lowercase + string.digits, k=16))
        body = ""
        if payload:
            body = "&".join(f"{k}={payload[k]}" for k in sorted(payload))
        raw = (self.template
               .replace("{app_secret}", app_secret)
               .replace("{app_key}", app_key)
               .replace("{timestamp}", ts)
               .replace("{nonce}", nonce)
               .replace("{method}", method.upper())
               .replace("{path}", path)
               .replace("{body}", body))
        if self.algo == "hmac_sha256":
            sig = hmac.new(app_secret.encode(), raw.encode(), hashlib.sha256).hexdigest()
        elif self.algo == "sha256":
            sig = hashlib.sha256(raw.encode()).hexdigest()
        elif self.algo == "sha1":
            sig = hashlib.sha1(raw.encode()).hexdigest()
        elif self.algo == "md5":
            sig = hashlib.md5(raw.encode()).hexdigest()
        else:
            sig = ""
        if self.upper:
            sig = sig.upper()
        common = {self.key_param: app_key, self.ts_param: ts, self.nonce_param: nonce}
        return sig, common


@dataclass
class Cred:
    """一个平台的凭证（app_key 可见性低但不是秘密，app_secret 必须藏）."""
    venue: str
    values: dict[str, str] = field(default_factory=dict)

    @property
    def app_key(self) -> str:
        return self.values.get("app_key", "")

    @property
    def app_secret(self) -> str:
        return self.values.get("app_secret", "")

    def get(self, k: str, default: str = "") -> str:
        return self.values.get(k, default)

    def as_dict(self) -> dict:
        return dict(self.values)

    def __bool__(self) -> bool:
        return bool(self.app_key)


@dataclass
class VenueResult:
    """连通性测试结果."""
    ok: bool
    venue: str
    stage: str = ""              # dns / tls / http / auth / sign / permission / ok
    message: str = ""
    http_status: int | None = None
    latency_ms: int = 0
    detail: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok, "venue": self.venue, "stage": self.stage,
            "message": self.message, "http_status": self.http_status,
            "latency_ms": self.latency_ms, "detail": self.detail,
        }


class VenueAdapter:
    """所有平台的基类.

    子类只需要给 ven / name / base_url / docs / fields / sign 五样东西，
    连通性测试和价格拉取都由基类实现。
    """

    ven: str = "base"
    name: str = "Base"
    base_url: str = ""
    docs: str = ""
    fields: list[CredField] = []
    sign: SignSpec = SignSpec()
    enabled: bool = True
    note: str = ""

    # 测试用端点（一般是"查余额/查账户"，最轻量且必然要鉴权）
    test_path: str = "/openapi/account/balance"
    # 价格端点（拿某件饰品的最低在售价）
    price_path: str = "/openapi/market/goods/sell_order"
    # 一次最多查几件（各平台限流不同，由子类覆盖）
    price_batch: int = 10
    # 平台对 Steam market_hash_name 的映射方式（大部分平台用同名字段）
    name_field: str = "market_hash_name"
    # 价格单位: "yuan" 或 "cent"。必须按平台文档确认，不能猜。
    price_unit: str = "yuan"

    # ───────────────── 元信息 ─────────────────
    def meta(self) -> dict:
        return {
            "venue": self.ven,
            "name": self.name,
            "base_url": self.base_url,
            "docs": self.docs,
            "enabled": self.enabled,
            "note": self.note, "price_unit": self.price_unit,
            "fields": [
                {"key": f.key, "label": f.label, "placeholder": f.placeholder,
                 "secret": f.secret, "required": f.required, "hint": f.hint}
                for f in self.fields
            ],
            "sign": {
                "algo": self.sign.algo, "template": self.sign.template,
                "position": self.sign.position, "param_name": self.sign.param_name,
                "key_param": self.sign.key_param, "ts_param": self.sign.ts_param,
                "nonce_param": self.sign.nonce_param, "ts_unit": self.sign.ts_unit,
                "upper": self.sign.upper,
            },
        }

    def missing_fields(self, cred: Cred) -> list[str]:
        return [f.label for f in self.fields if f.required and not cred.get(f.key)]

    # ───────────────── HTTP ─────────────────
    def _client(self, timeout: float, proxy: str | None = None) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": timeout,
            "follow_redirects": True,
            "headers": {
                "User-Agent": "steam-supply-bot/1.0",
                "Accept": "application/json",
            },
        }
        eff = proxy or settings.EGRESS_PROXY or None
        if eff:
            kwargs["proxy"] = eff
        return httpx.AsyncClient(**kwargs)

    def _signed(self, cred: Cred, method: str, path: str,
                payload: dict[str, Any] | None = None
                ) -> tuple[dict[str, str], dict[str, str], dict[str, Any]]:
        """返回 (query, headers, body)."""
        sig, common = self.sign.build(cred.app_key, cred.app_secret,
                                      method, path, payload)
        query: dict[str, str] = dict(common)
        headers = {"Content-Type": "application/json"}
        body: dict[str, Any] = dict(payload or {})

        if self.sign.position == "query":
            query[self.sign.param_name] = sig
        elif self.sign.position == "header":
            headers[self.sign.param_name] = sig
        else:
            body[self.sign.param_name] = sig

        # 非签中字段的普通凭证（如 uid / token）直接带上
        for f in self.fields:
            if f.key in ("app_key", "app_secret"):
                continue
            v = cred.get(f.key)
            if not v:
                continue
            if f.key.lower().endswith("token") or f.key.lower().endswith("uid"):
                headers[f.key] = v
            else:
                query[f.key] = v
        return query, headers, body

    @staticmethod
    def _interpret(code: Any, msg: str) -> tuple[bool, str, str]:
        """把平台的返回码翻译成 (ok, stage, 人类可读结论)."""
        c = str(code).strip()
        low = (msg or "").lower()
        if c in ("0", "200", "ok", "success", "true"):
            return True, "ok", "鉴权通过"
        if c in ("401", "403", "1001", "1002", "1003") or "sign" in low:
            if "sign" in low or "签名" in (msg or ""):
                return False, "sign", "签名校验失败 —— 检查 SignSpec.template 字段顺序/算法是否与平台文档一致"
            if "expire" in low or "timeout" in low or "过期" in (msg or ""):
                return False, "auth", "时间戳过期 —— 检查 SignSpec.ts_unit 是 s 还是 ms，以及本机时钟"
            return False, "auth", f"鉴权失败 —— app_key/app_secret 不正确或无该接口权限 ({msg})"
        if c in ("429", "1004") or "limit" in low or "频繁" in (msg or ""):
            return False, "permission", f"被限流 —— 降低请求频率后重试 ({msg})"
        if c in ("404",):
            return False, "http", f"端点不存在 —— test_path 可能写错 ({msg})"
        if c in ("500", "502", "503"):
            return False, "http", f"平台服务端错误 ({msg})"
        return False, "auth", f"未识别的返回: code={code} msg={msg}"

    # ───────────────── 连通性 ─────────────────
    async def test_connection(self, cred: Cred, timeout: float = 15.0,
                              proxy: str | None = None) -> VenueResult:
        """分级诊断: dns → tls → http → auth → sign → ok."""
        if not cred:
            return VenueResult(False, self.ven, "cred",
                               "缺少 app_key / app_secret")
        miss = self.missing_fields(cred)
        if miss:
            return VenueResult(False, self.ven, "cred", f"缺少字段: {miss}")

        url = self.base_url.rstrip("/") + self.test_path
        started = time.monotonic()
        try:
            async with self._client(timeout, proxy) as c:
                query, headers, body = self._signed(cred, "GET", self.test_path)
                resp = await c.get(url, params=query, headers=headers)
        except httpx.ConnectError as e:
            low = f"{type(e).__name__}: {e}".lower()
            host = url.split("/")[2] if "//" in url else url
            if "getaddrinfo" in low or "name or service" in low or "nodename" in low:
                stage = "dns"
                hint = f"域名解析失败: {host} —— 检查本机 DNS / 是否能访问外网"
            elif "certificate" in low or "ssl" in low or "tls" in low:
                stage = "tls"
                hint = (f"TLS 握手失败: {host} —— 可能是中间设备拦截、企业代理做 SSL 解密, "
                        f"或本机证书库过旧。详情: {e or 'no detail'}")
            else:
                stage = "tls" if "connect" in low else "http"
                hint = (f"无法连接 {host} —— {type(e).__name__}: "
                        f"{e or '连接被拒绝或中断'}（若走代理请检查 proxy 配置）")
            return VenueResult(False, self.ven, stage, hint,
                               latency_ms=int((time.monotonic() - started) * 1000),
                               detail={"host": host, "exc": type(e).__name__})
        except httpx.TimeoutException:
            return VenueResult(False, self.ven, "http",
                               f"请求超时（{timeout}s）—— 平台不可达或被墙",
                               latency_ms=int((time.monotonic() - started) * 1000))
        except Exception as e:  # noqa: BLE001
            return VenueResult(False, self.ven, "http", f"{type(e).__name__}: {e}",
                               latency_ms=int((time.monotonic() - started) * 1000))

        latency = int((time.monotonic() - started) * 1000)
        if resp.status_code == 404:
            return VenueResult(False, self.ven, "http",
                               f"404 —— test_path 不存在: {self.test_path}",
                               resp.status_code, latency)

        try:
            data = resp.json()
        except Exception:
            snippet = (resp.text or "")[:200].replace("\n", " ")
            return VenueResult(False, self.ven, "http",
                               f"返回非 JSON（http {resp.status_code}）: {snippet}",
                               resp.status_code, latency)

        code = _pick(data, ("code", "errcode", "err_code", "status", "ret"))
        msg = _pick(data, ("msg", "message", "errmsg", "err_msg", "error")) or ""
        ok, stage, text = self._interpret(code if code is not None else resp.status_code,
                                          str(msg))
        return VenueResult(ok, self.ven, stage, text, resp.status_code, latency,
                           detail={"code": code, "msg": str(msg)[:200],
                                   "endpoint": self.test_path})

    # ───────────────── 价格 ─────────────────
    async def fetch_prices(self, cred: Cred, names: list[str],
                           timeout: float = 15.0, proxy: str | None = None
                           ) -> dict[str, Decimal]:
        """拿一批标的的最低在售价.

        返回 {market_hash_name: 最低售价(元)}.
        子类可覆盖（不同平台返回结构差别大）；基类给一个通用实现，
        覆盖不了的平台会返回空字典并记录 warning —— 上层会自动回落到
        Steam 价 × (1 - BALANCE_DISCOUNT) 的近似估算，不会中断流程。
        """
        out: dict[str, Decimal] = {}
        if not cred or not names:
            return out
        async with self._client(timeout, proxy) as c:
            for i in range(0, len(names), self.price_batch):
                chunk = names[i:i + self.price_batch]
                for n in chunk:
                    try:
                        px = await self._fetch_one(c, cred, n)
                    except VenueError as e:
                        log.info("venue price miss", venue=self.ven, item=n[:40],
                                 err=str(e)[:120])
                        continue
                    except Exception as e:  # noqa: BLE001
                        log.warning("venue price failed", venue=self.ven,
                                    item=n[:40], err=str(e)[:120])
                        continue
                    if px and px > 0:
                        out[n] = px
        return out

    async def _fetch_one(self, client: httpx.AsyncClient, cred: Cred,
                         name: str) -> Decimal | None:
        """单件查价，子类按平台结构调整."""
        payload = {self.name_field: name}
        query, headers, body = self._signed(cred, "GET", self.price_path, payload)
        query.update({k: v for k, v in payload.items()})
        resp = await client.get(self.base_url.rstrip("/") + self.price_path,
                                params=query, headers=headers)
        data = resp.json()
        code = _pick(data, ("code", "errcode", "err_code", "status"))
        ok, stage, text = self._interpret(code if code is not None else resp.status_code,
                                          str(_pick(data, ("msg", "message", "errmsg")) or ""))
        if not ok:
            raise VenueError(text, code=code, raw=data)
        px = _deep_lowest_price(data)
        return parse_price_any(px, self.price_unit)

    # ───────────────── 下单（占位）─────────────────
    async def create_buy_order(self, cred: Cred, name: str, price: Decimal,
                               qty: int = 1, **kw) -> dict:
        """真实下单接口.

        各家参数差异很大（有的要 goods_id、有的要 template_id），
        这一层保持未实现，等接具体平台时在子类里补。
        上层 `exec.engine._third_party_buy` 会检测到这里抛 NotImplemented，
        然后按 DRY_RUN 记账 —— 保证整套流程先跑得通。
        """
        raise NotImplementedError(
            f"{self.name} 的下单接口尚未接入。"
            f"请在 app/venues/{self.ven}.py 里实现 create_buy_order()，"
            f"参数参考 {self.docs}"
        )


# ══════════════════════════════════════════════════════════
# 返回结构容错解析
# ══════════════════════════════════════════════════════════
RETURN_CODE_KEYS = ("code", "errcode", "err_code", "status", "ret", "result")
RETURN_MSG_KEYS = ("msg", "message", "errmsg", "err_msg", "error", "error_msg")


def _pick(data: Any, keys: tuple[str, ...]) -> Any:
    if not isinstance(data, dict):
        return None
    for k in keys:
        if k in data and data[k] is not None:
            return data[k]
    for v in data.values():     # 有些平台把业务数据包在 data 里
        if isinstance(v, dict):
            got = _pick(v, keys)
            if got is not None:
                return got
    return None


PRICE_KEYS = ("lowest_price", "lowestPrice", "min_price", "minPrice", "price",
              "sell_price", "sellPrice", "market_price", "marketPrice")


def _deep_lowest_price(data: Any, depth: int = 0) -> Any:
    """在嵌套结构里找最低价字段（各家命名不一）."""
    if depth > 6:
        return None
    if isinstance(data, dict):
        for k in PRICE_KEYS:
            if k in data and data[k] not in (None, "", 0, "0"):
                return data[k]
        for v in data.values():
            found = _deep_lowest_price(v, depth + 1)
            if found is not None:
                return found
    elif isinstance(data, list):
        for item in data:
            found = _deep_lowest_price(item, depth + 1)
            if found is not None:
                return found
    return None


def parse_price_any(raw: Any, unit: str = "yuan") -> Decimal | None:
    """把平台返回的价格转成 Decimal 元.

    单位必须由平台声明（VenueAdapter.price_unit）—— 单凭数值大小无法
    区分 "12.34 元" 和 "1234 分", 猜错会把整个 A 线的利润算反.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float, Decimal)):
        v = to_dec(raw)
    else:
        s = str(raw).strip()
        if not s:
            return None
        try:
            v = to_dec(s)
        except Exception:
            return None
    if v <= 0:
        return None
    return v / 100 if unit == "cent" else v


def _interpret_ok(code: Any, msg: str) -> tuple[bool, str, str]:
    """模块级包装，方便单测直接调."""
    return VenueAdapter._interpret(code, msg)


__all__ = [
    "SignAlgo", "VenueError", "CredField", "SignSpec", "Cred", "VenueResult",
    "VenueAdapter", "parse_price_any", "_interpret_ok", "RETURN_CODE_KEYS", "RETURN_MSG_KEYS",
]
