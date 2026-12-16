"""多通道通知：站内 / Server酱(微信) / Telegram / 短信 / 通用 webhook.

用户要的核心场景是"该卖的时候喊我一声"。卖不卖由人决定，
系统只负责把「哪件、买入价、现在市价、该挂多少」算清楚推过去。

短信走腾讯云 SMS（国内最常用）。不需要短信时用 Server酱 就行 ——
微信收到，免费，不用申请短信签名。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import random
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import settings
from app.core.logging import get_logger

log = get_logger("risk.notify2")


# ══════════════════════════════════════════════════════════
# 通道：站内
# ══════════════════════════════════════════════════════════
@dataclass
class InboxChannel:
    """站内通知（控制台顶部横幅 + 通知列表）."""

    name: str = "inbox"
    enabled: bool = True

    async def send(self, title: str, body: str, **kw: Any) -> dict:
        from app.web.notify_bus import push

        push(title, body, kind=kw.get("kind", "info"), data=kw.get("data"))
        return {"ok": True, "channel": self.name}


# ══════════════════════════════════════════════════════════
# 通道：Server酱（微信推送，免费）
# ══════════════════════════════════════════════════════════
@dataclass
class ServerChanChannel:
    sendkey: str = ""
    name: str = "serverchan"
    enabled: bool = False

    @classmethod
    def from_settings(cls) -> "ServerChanChannel":
        k = getattr(settings, "NOTIFY_SERVERCHAN_KEY", "") or ""
        return cls(sendkey=k, enabled=bool(k))

    async def send(self, title: str, body: str, **kw: Any) -> dict:
        url = f"https://sctapi.ftqq.com/{self.sendkey}.send"
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.post(url, data={"title": title[:32], "desp": body})
            j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            ok = r.status_code == 200 and j.get("code") in (0, None)
            return {"ok": ok, "channel": self.name,
                    "detail": str(j)[:120] if not ok else ""}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "channel": self.name, "detail": f"{type(e).__name__}: {e}"}


# ══════════════════════════════════════════════════════════
# 通道：Telegram
# ══════════════════════════════════════════════════════════
@dataclass
class TelegramChannel:
    token: str = ""
    chat_id: str = ""
    proxy: str = ""
    name: str = "telegram"
    enabled: bool = False

    @classmethod
    def from_settings(cls) -> "TelegramChannel":
        t = getattr(settings, "NOTIFY_TELEGRAM_TOKEN", "") or ""
        ci = getattr(settings, "NOTIFY_TELEGRAM_CHAT", "") or ""
        return cls(token=t, chat_id=ci,
                   proxy=getattr(settings, "EGRESS_PROXY", "") or "",
                   enabled=bool(t and ci))

    async def send(self, title: str, body: str, **kw: Any) -> dict:
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        text = f"*{title}*\n\n{body}"
        try:
            async with httpx.AsyncClient(timeout=12,
                                        proxy=self.proxy or None) as c:
                r = await c.post(url, json={
                    "chat_id": self.chat_id, "text": text,
                    "parse_mode": "Markdown", "disable_web_page_preview": True,
                })
            j = r.json()
            ok = bool(j.get("ok"))
            return {"ok": ok, "channel": self.name,
                    "detail": "" if ok else str(j.get("description"))[:120]}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "channel": self.name, "detail": f"{type(e).__name__}: {e}"}


# ══════════════════════════════════════════════════════════
# 通道：腾讯云短信
# ══════════════════════════════════════════════════════════
@dataclass
class SmsChannel:
    """腾讯云 SMS（TC3-HMAC-SHA256 签名）.

    需要的配置：
        SMS_SECRET_ID / SMS_SECRET_KEY
        SMS_SDK_APP_ID / SMS_SIGN / SMS_TEMPLATE_ID
        SMS_PHONE（可多个，逗号分隔）
    模板约定：{1}=标题 {2}=内容（如果模板只有一个变量，就只发标题）
    """

    secret_id: str = ""
    secret_key: str = ""
    sdk_app_id: str = ""
    sign: str = ""
    template_id: str = ""
    phones: list[str] = field(default_factory=list)
    region: str = "ap-guangzhou"
    name: str = "sms"
    enabled: bool = False

    @classmethod
    def from_settings(cls) -> "SmsChannel":
        sid = getattr(settings, "SMS_SECRET_ID", "") or ""
        skey = getattr(settings, "SMS_SECRET_KEY", "") or ""
        app = getattr(settings, "SMS_SDK_APP_ID", "") or ""
        sign = getattr(settings, "SMS_SIGN", "") or ""
        tpl = getattr(settings, "SMS_TEMPLATE_ID", "") or ""
        raw = getattr(settings, "SMS_PHONE", "") or ""
        phones = [p.strip() for p in raw.split(",") if p.strip()]
        ok = all([sid, skey, app, sign, tpl, phones])
        return cls(secret_id=sid, secret_key=skey, sdk_app_id=app,
                   sign=sign, template_id=tpl, phones=phones, enabled=ok)

    def _sign_headers(self, payload: str, timestamp: int) -> dict[str, str]:
        """腾讯云 TC3-HMAC-SHA256."""
        host = "sms.tencentcloudapi.com"
        service = "sms"
        action = "SendSms"
        version = "2021-01-11"
        date = time.strftime("%Y-%m-%d", time.gmtime(timestamp))

        canonical = "\n".join([
            "POST", "/", "",
            f"content-type:application/json; charset=utf-8\nhost:{host}\n",
            "content-type;host",
            hashlib.sha256(payload.encode()).hexdigest(),
        ])
        scope = f"{date}/{service}/tc3_request"
        to_sign = "\n".join([
            "TC3-HMAC-SHA256", str(timestamp),
            scope,
            hashlib.sha256(canonical.encode()).hexdigest(),
        ])

        def _hmac(key: bytes, msg: str) -> bytes:
            return hmac.new(key, msg.encode(), hashlib.sha256).digest()

        k = _hmac(("TC3" + self.secret_key).encode(), date)
        k = _hmac(k, service)
        k = _hmac(k, "tc3_request")
        sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()

        return {
            "Authorization": (f"TC3-HMAC-SHA256 Credential={self.secret_id}/{scope}, "
                              f"SignedHeaders=content-type;host, Signature={sig}"),
            "Content-Type": "application/json; charset=utf-8",
            "Host": host,
            "X-TC-Action": action,
            "X-TC-Version": version,
            "X-TC-Timestamp": str(timestamp),
            "X-TC-Region": self.region,
        }

    async def send(self, title: str, body: str, **kw: Any) -> dict:
        if not self.enabled:
            return {"ok": False, "channel": self.name, "detail": "未配置"}

        # 短信有长度限制，正文压到 60 字内
        short = body.replace("\n", " ").strip()
        if len(short) > 60:
            short = short[:57] + "..."

        payload = json.dumps({
            "PhoneNumberSet": self.phones,
            "SmsSdkAppId": self.sdk_app_id,
            "SignName": self.sign,
            "TemplateId": self.template_id,
            "TemplateParamSet": [title[:20], short],
        }, ensure_ascii=False)

        ts = int(time.time())
        headers = self._sign_headers(payload, ts)
        try:
            async with httpx.AsyncClient(timeout=12) as c:
                r = await c.post("https://sms.tencentcloudapi.com", headers=headers,
                                 content=payload.encode())
            j = r.json().get("Response", {})
            statuses = j.get("SendStatusSet") or []
            ok = all(s.get("Code") == "Ok" for s in statuses) if statuses else False
            detail = "" if ok else str(j.get("Error") or statuses)[:140]
            return {"ok": ok, "channel": self.name, "detail": detail,
                    "count": len(statuses)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "channel": self.name, "detail": f"{type(e).__name__}: {e}"}


# ══════════════════════════════════════════════════════════
# 通道：通用 webhook（已有，保留向后兼容）
# ══════════════════════════════════════════════════════════
@dataclass
class WebhookChannel:
    url: str = ""
    name: str = "webhook"
    enabled: bool = False

    @classmethod
    def from_settings(cls) -> "WebhookChannel":
        u = getattr(settings, "WEBHOOK_URL", "") or ""
        return cls(url=u, enabled=bool(getattr(settings, "WEBHOOK_ENABLED", False)) and bool(u))

    async def send(self, title: str, body: str, **kw: Any) -> dict:
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.post(self.url, json={
                    "title": title, "text": body, "kind": kw.get("kind"),
                    "ts": int(time.time()), "data": kw.get("data"),
                })
            return {"ok": r.status_code < 400, "channel": self.name}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "channel": self.name, "detail": f"{type(e).__name__}"}


# ══════════════════════════════════════════════════════════
# 分发
# ══════════════════════════════════════════════════════════
class Dispatcher:
    def __init__(self) -> None:
        self.channels: list[Any] = []

    def reload(self) -> "Dispatcher":
        self.channels = [
            InboxChannel(),
            ServerChanChannel.from_settings(),
            TelegramChannel.from_settings(),
            SmsChannel.from_settings(),
            WebhookChannel.from_settings(),
        ]
        return self

    def status(self) -> list[dict]:
        out = []
        for ch in self.channels:
            out.append({"channel": ch.name, "enabled": bool(ch.enabled)})
        return out

    async def send(self, title: str, body: str, **kw: Any) -> list[dict]:
        """并发发给所有启用的通道，返回每个通道的结果."""
        active = [c for c in self.channels if c.enabled]
        if not active:
            log.warning("no notify channel enabled", title=title[:40])
            return []
        results = await asyncio.gather(
            *[c.send(title, body, **kw) for c in active],
            return_exceptions=True)
        out = []
        for ch, r in zip(active, results):
            if isinstance(r, Exception):
                out.append({"ok": False, "channel": ch.name,
                            "detail": f"{type(r).__name__}: {r}"})
            else:
                out.append(r)
        for r in out:
            if not r.get("ok"):
                log.warning("notify failed", channel=r.get("channel"),
                            detail=r.get("detail"))
        return out


_dispatcher: Dispatcher | None = None


def get_dispatcher() -> Dispatcher:
    global _dispatcher
    if _dispatcher is None:
        _dispatcher = Dispatcher().reload()
    return _dispatcher


async def notify(title: str, body: str, **kw: Any) -> list[dict]:
    return await get_dispatcher().send(title, body, **kw)


__all__ = ["notify", "get_dispatcher", "Dispatcher"]
