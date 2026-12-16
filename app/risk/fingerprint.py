"""账号环境指纹: 一号一环境, IP 与账号不交叉不跳变.

规则:
- 每个账号固定 proxy_id (住宅/移动 IP, sticky ≥30min), 永不轮换到别的账号
- 固定 UA / Accept-Language / 时区, 一旦分配不再改变
- 同一 proxy_id 只能绑一个账号
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from app.collect.client import UA_POOL
from app.config import BASE_DIR, Settings, settings, settings as _default
from app.core.logging import get_logger

log = get_logger("risk.fingerprint")

LANG_POOL = ["zh-CN,zh;q=0.9,en;q=0.8", "zh-CN,zh;q=0.9", "zh-CN,zh;q=0.9,en-US;q=0.7,en;q=0.6"]
TZ_POOL = ["Asia/Shanghai"]


@dataclass
class AccountEnv:
    account: str
    proxy_id: str
    proxy_url: str | None = None
    user_agent: str = field(default_factory=lambda: random.choice(UA_POOL))
    accept_language: str = "zh-CN,zh;q=0.9,en;q=0.8"
    timezone: str = "Asia/Shanghai"
    cookies: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    note: str = ""

    def as_dict(self) -> dict:
        return {
            "account": self.account, "proxy_id": self.proxy_id,
            "proxy_url": self.proxy_url, "user_agent": self.user_agent,
            "accept_language": self.accept_language, "timezone": self.timezone,
            "enabled": self.enabled, "note": self.note,
        }

    def fingerprint_hash(self) -> str:
        import hashlib

        raw = f"{self.proxy_id}|{self.user_agent}|{self.accept_language}|{self.timezone}"
        return hashlib.sha256(raw.encode()).hexdigest()[:16]


class FingerprintRegistry:
    """账号指纹注册表, 保证环境隔离不交叉."""

    def __init__(self, accounts: Sequence[AccountEnv] | None = None):
        self._accounts: dict[str, AccountEnv] = {}
        self._proxy_owner: dict[str, str] = {}
        for a in accounts or []:
            self.register(a)

    # ── 注册/校验 ──
    def register(self, env: AccountEnv) -> AccountEnv:
        owner = self._proxy_owner.get(env.proxy_id)
        if owner and owner != env.account:
            raise ValueError(
                f"proxy_id {env.proxy_id} already bound to account {owner}; "
                f"环境交叉被禁止"
            )
        self._proxy_owner[env.proxy_id] = env.account
        self._accounts[env.account] = env
        return env

    # ── 读取 ──
    def get(self, account: str) -> AccountEnv | None:
        return self._accounts.get(account)

    def all(self, enabled_only: bool = True) -> list[AccountEnv]:
        vals = list(self._accounts.values())
        if enabled_only:
            vals = [a for a in vals if a.enabled]
        return sorted(vals, key=lambda x: x.account)

    def names(self) -> list[str]:
        return [a.account for a in self.all()]

    def __len__(self) -> int:
        return len(self._accounts)

    # ── 加载 ──
    @classmethod
    def load(cls, path: str | Path | None = None,
             cfg: Settings | None = None) -> "FingerprintRegistry":
        c = cfg or _default
        p = Path(path or c.ACCOUNTS_FILE)
        reg = cls()
        if not p.exists():
            log.info("accounts file missing, using synthetic single account",
                     path=str(p))
            reg.register(_synthetic_env(c, 0))
            return reg
        try:
            blob = json.loads(p.read_text("utf-8"))
        except Exception as e:
            log.warning("accounts file unreadable", path=str(p), err=str(e)[:120])
            reg.register(_synthetic_env(c, 0))
            return reg

        if isinstance(blob, list):
            items = blob
        elif isinstance(blob, dict):
            items = blob.get("accounts") or list(blob.values())
            if isinstance(items, dict):
                items = [{"account": k, **(v or {})} for k, v in items.items()]
        else:
            items = []

        for i, raw in enumerate(items):
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("account") or raw.get("name") or f"acc{i + 1}")
            env = AccountEnv(
                account=name,
                proxy_id=str(raw.get("proxy_id") or f"proxy-{name}"),
                proxy_url=(raw.get("proxy_url") or raw.get("proxy")
                           or settings.EGRESS_PROXY or None),
                user_agent=str(raw.get("user_agent") or random.choice(UA_POOL)),
                accept_language=str(raw.get("accept_language") or LANG_POOL[i % len(LANG_POOL)]),
                timezone=str(raw.get("timezone") or "Asia/Shanghai"),
                cookies={k: str(v) for k, v in (raw.get("cookies") or {}).items() if v},
                enabled=bool(raw.get("enabled", True)),
                note=str(raw.get("note") or ""),
            )
            try:
                reg.register(env)
            except ValueError as e:
                log.warning("account skipped", account=name, err=str(e)[:140])
        if not len(reg):
            reg.register(_synthetic_env(c, 0))
        return reg


def _synthetic_env(cfg: Settings, idx: int) -> AccountEnv:
    """无账号文件时的占位环境 (只用于 DRY_RUN/测试)."""
    rnd = random.Random(f"env-{idx}")
    return AccountEnv(
        account=f"synthetic{idx}",
        proxy_id=f"residential-{idx:03d}",
        proxy_url=None,
        user_agent=UA_POOL[idx % len(UA_POOL)],
        accept_language=LANG_POOL[idx % len(LANG_POOL)],
        timezone="Asia/Shanghai",
        cookies={},
        enabled=True,
        note="synthetic placeholder — 无真实 cookie, 仅 DRY_RUN",
    )


def load_accounts_file() -> dict:
    """读 accounts.json，容错成 {"accounts": [...]} 结构."""
    p = Path(settings.ACCOUNTS_FILE)
    if not p.is_absolute():
        p = BASE_DIR / p
    if p.exists():
        try:
            blob = json.loads(p.read_text("utf-8"))
            if isinstance(blob, list):
                return {"accounts": blob}
            if isinstance(blob, dict):
                return blob
        except Exception:
            pass
    return {"accounts": []}


def save_accounts_file(blob: dict) -> Path:
    p = Path(settings.ACCOUNTS_FILE)
    if not p.is_absolute():
        p = BASE_DIR / p
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(blob, ensure_ascii=False, indent=2), "utf-8")
    return p


def upsert_account_entry(account: str, proxy: str | None = None,
                         note: str = "") -> dict:
    """新增或更新 accounts.json 里的一个账号条目（不含 cookie）."""
    blob = load_accounts_file()
    items = blob.setdefault("accounts", [])
    for a in items:
        if a.get("account") == account:
            if proxy:
                a["proxy_url"] = proxy
                a.setdefault("proxy_id", f"proxy-{account}")
            if note:
                a["note"] = note
            a.setdefault("enabled", True)
            save_accounts_file(blob)
            return a
    entry = {
        "account": account,
        "proxy_id": f"proxy-{account}",
        "proxy_url": proxy or "",
        "user_agent": UA_POOL[len(items) % len(UA_POOL)],
        "accept_language": "zh-CN,zh;q=0.9,en;q=0.8",
        "timezone": "Asia/Shanghai",
        "enabled": True,
        "note": note or "cookie 存于 Windows 凭据管理器",
        "cookies": {},
    }
    items.append(entry)
    save_accounts_file(blob)
    return entry


def save_template(path: str | Path | None = None, n: int = 3) -> Path:
    """生成 accounts.json 模板 (不含真实 cookie)."""
    p = Path(path or (BASE_DIR / "accounts.example.json"))
    blob = {
        "accounts": [
            {
                "account": f"acc{i + 1}",
                "proxy_id": f"residential-cn-{i + 1:03d}",
                "proxy_url": f"http://user:pass@PROXY_HOST_{i + 1}:PORT",
                "user_agent": UA_POOL[i % len(UA_POOL)],
                "accept_language": LANG_POOL[i % len(LANG_POOL)],
                "timezone": "Asia/Shanghai",
                "enabled": True,
                "note": "cookie 走 keyring: keyring set steam-supply-bot acc1:steamLoginSecure",
                "cookies": {},
            }
            for i in range(n)
        ]
    }
    p.write_text(json.dumps(blob, ensure_ascii=False, indent=2), "utf-8")
    return p


__all__ = ["AccountEnv", "FingerprintRegistry", "save_template", "load_accounts_file", "save_accounts_file", "upsert_account_entry", "LANG_POOL", "TZ_POOL"]
