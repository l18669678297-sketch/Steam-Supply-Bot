"""全局配置层.

所有参数走环境变量 / .env, 代码内零明文密钥.
金额一律 Decimal, 只在最后一步落库/下发时转成分(int).
"""
from __future__ import annotations

import json
import os
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
LOG_DIR = BASE_DIR / "logs"
DATA_DIR.mkdir(exist_ok=True)
LOG_DIR.mkdir(exist_ok=True)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ─────────────────────────── 运行模式 ───────────────────────────
    DRY_RUN: bool = True                     # 默认只算不下单
    ENV: Literal["dev", "paper", "prod"] = "dev"
    LOG_LEVEL: str = "INFO"
    LOG_JSON: bool = True
    TIMEZONE: str = "Asia/Shanghai"

    # ─────────────────────────── 数据库 ───────────────────────────
    DB_URL: str = f"sqlite+aiosqlite:///{(DATA_DIR / 'steam.db').as_posix()}"
    DB_ECHO: bool = False
    DB_POOL_SIZE: int = 10
    PARTITION_BY_DAY: bool = True            # price_tick 按天分区

    # ─────────────────────────── Redis ───────────────────────────
    REDIS_URL: str = "redis://127.0.0.1:6379/0"
    REDIS_ENABLED: bool = False              # 未装 Redis 时自动降级为本地内存

    # ─────────────────────────── 采集层 ───────────────────────────
    STEAM_APPID: int = 730
    STEAM_CURRENCY: int = 23                 # CNY
    STEAM_COUNTRY: str = "CN"
    # 出站代理（DNS 污染 / 被墙环境必填）
    # 例: http://127.0.0.1:7890  或  socks5://127.0.0.1:1080
    EGRESS_PROXY: str = ""

    # ── 自动交易 ──
    AUTO_BUY: bool = False              # 自动买入总开关
    AUTO_SELL: bool = False             # 自动上架（默认关，人工确认更稳）

    # ── 通知 ──
    # Server酱：微信推送，免费，https://sct.ftqq.com 拿 SendKey
    NOTIFY_SERVERCHAN_KEY: str = ""
    # Telegram
    NOTIFY_TELEGRAM_TOKEN: str = ""
    NOTIFY_TELEGRAM_CHAT: str = ""
    # 腾讯云短信（要发到手机号就配这一组）
    SMS_SECRET_ID: str = ""
    SMS_SECRET_KEY: str = ""
    SMS_SDK_APP_ID: str = ""
    SMS_SIGN: str = ""
    SMS_TEMPLATE_ID: str = ""
    SMS_PHONE: str = ""                # 多个用逗号分隔
    HTTP_TIMEOUT: float = 15.0
    HTTP_RETRIES: int = 3
    HTTP2: bool = True
    # 单 IP 约 20 次/分, 全局令牌桶压到 18/min 留余量
    GLOBAL_RATE_PER_MIN: int = 18
    RATE_JITTER_MEAN_MS: int = 1500          # 截断正态 mean
    RATE_JITTER_STD_MS: int = 600
    RATE_JITTER_MIN_MS: int = 600
    RATE_JITTER_MAX_MS: int = 4000
    COLLECT_CONCURRENCY: int = 1             # 一号一会话, 默认串行

    # ─────────────────────────── 费率 ───────────────────────────
    STEAM_BASE_FEE: Decimal = Decimal("0.05")
    PUBLISHER_FEE: Decimal = Decimal("0.10")  # CS2 / Dota2
    STEAM_MIN_FEE_CENTS: int = 1             # 最低 1 分
    BUY_FEE: Decimal = Decimal("0.00")       # Steam 市场侧买入无手续费
    PLATFORM_FEE: Decimal = Decimal("0.025")  # 第三方(BUFF ~2.5%)
    SLIPPAGE_BPS: int = 30                   # 0.30%
    RISK_RESERVE_BPS: int = 50               # 0.50%
    # Steam 余额的现金折扣: 第三方现金价 ≈ Steam 价 × (1 - BALANCE_DISCOUNT).
    # 这是 A 线全部利润来源, 必须用真实采集值校准, 不要当常数用.
    BALANCE_DISCOUNT: Decimal = Decimal("0.20")

    # ─────────────────────────── 资金 ───────────────────────────
    CAPITAL_CASH: Decimal = Decimal("5000")   # 现金池(A 线起点)
    CAPITAL_WALLET: Decimal = Decimal("0")    # Steam 余额池(B 线起点)
    DAILY_RATE: Decimal = Decimal("0.0005")   # 资金机会成本, 年化≈18%
    HOLD_DAYS: int = 8                        # 168h 冷却按 8 天计息
    COOLDOWN_HOURS: int = 168
    MIN_ROI: Decimal = Decimal("0.04")
    MIN_ANNUALIZED: Decimal = Decimal("0.80")
    MIN_LIQUIDITY: Decimal = Decimal("500")   # 24h 成交额下限(元), 防死货
    MAX_VOLATILITY: Decimal = Decimal("0.08")  # 日对数收益 std 上限

    # ─────────────────────── 选品约束 ───────────────────────────
    KNAPSACK_UNIT_CENTS: int = 100            # 以 100 分为离散单位
    MAX_SINGLE_ITEM_PCT: Decimal = Decimal("0.15")
    MAX_CATEGORY_PCT: Decimal = Decimal("0.40")
    MAX_POSITIONS: int = 40
    CASH_BUFFER_PCT: Decimal = Decimal("0.20")

    # ─────────────────────── 策略阈值 ───────────────────────────
    PCT_RANK_LOW: Decimal = Decimal("0.15")
    PCT_RANK_HIGH: Decimal = Decimal("0.85")
    Z_LOW: Decimal = Decimal("-1.2")
    Z_HIGH: Decimal = Decimal("1.2")
    IMBALANCE_LOW: Decimal = Decimal("0.55")
    IMBALANCE_HIGH: Decimal = Decimal("0.45")
    EVENT_RELAX: Decimal = Decimal("0.05")   # 事件窗口阈值放宽
    REGIME_WINDOWS: str = "1d,7d,30d,90d"

    # ─────────────────────── 风控 ───────────────────────────
    BROWSER_WARMUP_PAGES: int = 25           # 下单前浏览物品页数
    BROWSER_DWELL_SEC: float = 28.0
    POST_TRADE_DELAY_MIN_SEC: int = 5
    POST_TRADE_DELAY_MAX_SEC: int = 40
    UNDERPRICE_JITTER_MIN: Decimal = Decimal("0.001")
    UNDERPRICE_JITTER_MAX: Decimal = Decimal("0.004")
    DAILY_TURNOVER_PCT: Decimal = Decimal("0.30")   # 日成交 ≤ 余额 30%
    WALLET_RESERVE_PCT: Decimal = Decimal("0.15")   # 余额保留 ≥15%
    BREAKER_FAIL_THRESHOLD: int = 3
    BREAKER_FREEZE_HOURS: int = 24
    DANGER_DROP_PCT_RANK: Decimal = Decimal("0.05")  # 低于 30d 5% 分位视为异常低价
    DANGER_LISTING_SPIKE: Decimal = Decimal("3.0")   # 挂单量突增 3x

    # ─────────────────────── 告警 ───────────────────────────
    WEBHOOK_URL: str = ""
    WEBHOOK_ENABLED: bool = False

    # ─────────────────────── 账号/密钥 ───────────────────────────
    ACCOUNTS_FILE: str = str(BASE_DIR / "accounts.json")
    KEYRING_SERVICE: str = "steam-supply-bot"
    # 明文 cookie 仅在无 keyring 的兜底路径使用, 优先级: keyring > env > 文件
    STEAM_LOGIN_SECURE: str = ""
    STEAM_SESSION_ID: str = ""
    STEAM_BROWSERID: str = ""

    # ─────────────────────── API ───────────────────────────
    API_HOST: str = "127.0.0.1"
    API_PORT: int = 8800

    # ─────────────────────── 派生属性 ───────────────────────
    @property
    def windows(self) -> list[str]:
        return [w.strip() for w in self.REGIME_WINDOWS.split(",") if w.strip()]

    @property
    def window_hours(self) -> dict[str, int]:
        m = {"1h": 1, "6h": 6, "1d": 24, "3d": 72, "7d": 168, "30d": 720, "90d": 2160}
        return {w: m.get(w, 24) for w in self.windows}

    @property
    def steam_sell_fee_rate(self) -> Decimal:
        return self.STEAM_BASE_FEE + self.PUBLISHER_FEE

    @property
    def is_postgres(self) -> bool:
        return self.DB_URL.startswith("postgresql")

    @property
    def is_sqlite(self) -> bool:
        return self.DB_URL.startswith("sqlite")

    # ─────────────────────── 校验 ───────────────────────
    @field_validator("LOG_LEVEL")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()

    @model_validator(mode="after")
    def _sanity(self) -> "Settings":
        if self.PUBLISHER_FEE + self.STEAM_BASE_FEE >= Decimal("0.30"):
            raise ValueError("steam fee total unreasonably high (>30%)")
        if not (Decimal("0") <= self.CASH_BUFFER_PCT < Decimal("1")):
            raise ValueError("CASH_BUFFER_PCT must be in [0,1)")
        if self.HOLD_DAYS < 7:
            # 168h 冷却下限, 不允许低于 7 天
            self.HOLD_DAYS = 7
        return self

    # ─────────────────────── 密钥读取 ───────────────────────
    def load_credentials(self, account: str = "default") -> dict[str, str]:
        """优先级: keyring > 环境变量 > accounts.json(兜底).

        keyring 键名: steam-supply-bot / <account>:steamLoginSecure 等.
        """
        keys = ("steamLoginSecure", "sessionid", "browserid")
        out: dict[str, str] = {}
        try:
            import keyring  # type: ignore

            for k in keys:
                v = keyring.get_password(self.KEYRING_SERVICE, f"{account}:{k}")
                if v:
                    out[k] = v
        except Exception:
            pass

        env_map = {
            "steamLoginSecure": self.STEAM_LOGIN_SECURE,
            "sessionid": self.STEAM_SESSION_ID,
            "browserid": self.STEAM_BROWSERID,
        }
        for k, v in env_map.items():
            out.setdefault(k, v)
            if v and not out.get(k):
                out[k] = v

        if all(out.get(k) for k in keys):
            return out

        path = Path(self.ACCOUNTS_FILE)
        if path.exists():
            try:
                blob = json.loads(path.read_text("utf-8"))
                node = blob.get(account) or blob.get("default") or {}
                for k in keys:
                    if not out.get(k) and node.get(k):
                        out[k] = str(node[k])
            except Exception:
                pass
        return {k: v for k, v in out.items() if v}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings = get_settings()


def reload_settings() -> Settings:
    get_settings.cache_clear()
    global settings
    settings = get_settings()
    return settings


__all__ = ["Settings", "get_settings", "reload_settings", "settings", "BASE_DIR", "DATA_DIR", "LOG_DIR"]
