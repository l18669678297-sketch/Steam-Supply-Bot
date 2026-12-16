"""SQLAlchemy Core 表定义 (PostgreSQL / SQLite 双栈).

金额统一 Numeric(18,4) 存"元", 分(int)只在执行层下发时计算.
时间统一存 BIGINT epoch seconds, 便于按天分区与范围裁剪.
"""
from __future__ import annotations

from sqlalchemy import (
    BigInteger, Boolean, Column, Index, Integer, MetaData, Numeric, String, Table, Text,
    UniqueConstraint,
)

metadata = MetaData()

# ───────────────────────── 标的字典 ─────────────────────────
item = Table(
    "item", metadata,
    Column("item_key", String(255), primary_key=True),
    Column("appid", Integer, nullable=False),
    Column("market_hash_name", String(512), nullable=False),
    Column("nameid", String(64), nullable=True),          # itemordershistogram 用
    Column("category", String(64), nullable=False, default="misc"),
    Column("display_cn", String(512), nullable=True),
    Column("icon_url", String(1024), nullable=True),
    Column("is_active", Boolean, nullable=False, default=True),
    Column("blacklisted", Boolean, nullable=False, default=False),
    Column("blacklist_reason", String(255), nullable=True),
    Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False),
)
Index("ix_item_cat", item.c.category, item.c.is_active)

# ───────────────────────── 行情 tick (按天分区) ─────────────────────────
price_tick = Table(
    "price_tick", metadata,
    Column("item_key", String(255), primary_key=True),
    Column("source", String(32), primary_key=True),       # steam_market / buff / c5 / igxe
    Column("ts", BigInteger, primary_key=True),           # epoch seconds; 分区键
    Column("lowest_price", Numeric(18, 4), nullable=True),
    Column("median_price", Numeric(18, 4), nullable=True),
    Column("volume_24h", Integer, nullable=True),
    Column("sell_orders", Integer, nullable=True),
    Column("buy_orders", Integer, nullable=True),
    Column("spread", Numeric(18, 4), nullable=True),
    Column("fee_rate", Numeric(8, 6), nullable=True),
    Column("sell_qty_5", Integer, nullable=True),         # 卖5档累计量
    Column("buy_qty_5", Integer, nullable=True),          # 买5档累计量
    Column("raw", Text, nullable=True),                   # order graph 摘要 JSON
)
Index("ix_tick_key_ts", price_tick.c.item_key, price_tick.c.source, price_tick.c.ts)

# ───────────────────────── 采集断点 ─────────────────────────
collect_checkpoint = Table(
    "collect_checkpoint", metadata,
    Column("task_key", String(255), primary_key=True),    # e.g. tick:steam_market:730
    Column("item_key", String(255), nullable=True),
    Column("source", String(32), nullable=True),
    Column("cursor", String(255), nullable=True),
    Column("last_ts", BigInteger, nullable=True),
    Column("rows_done", BigInteger, nullable=False, default=0),
    Column("status", String(32), nullable=False, default="idle"),
    Column("error", Text, nullable=True),
    Column("updated_at", BigInteger, nullable=False),
)

collect_run = Table(
    "collect_run", metadata,
    Column("run_id", String(64), primary_key=True),
    Column("task_key", String(255), nullable=False),
    Column("started_at", BigInteger, nullable=False),
    Column("finished_at", BigInteger, nullable=True),
    Column("rows_written", Integer, nullable=False, default=0),
    Column("rows_failed", Integer, nullable=False, default=0),
    Column("status", String(32), nullable=False, default="running"),
    Column("detail", Text, nullable=True),
)

# ───────────────────────── 订单日志 (幂等) ─────────────────────────
order_log = Table(
    "order_log", metadata,
    Column("client_order_id", String(64), primary_key=True),   # 幂等键
    Column("account", String(64), nullable=False),
    Column("side", String(8), nullable=False),                 # BUY / SELL
    Column("venue", String(32), nullable=False),               # steam_market / buff
    Column("item_key", String(255), nullable=False),
    Column("assetid", String(64), nullable=True),
    Column("price_cents", BigInteger, nullable=False),
    Column("qty", Integer, nullable=False, default=1),
    Column("status", String(24), nullable=False, default="PENDING"),
    # PENDING / SUBMITTED / FILLED / PARTIAL / FAILED / CANCELLED / DRY_RUN
    Column("http_status", Integer, nullable=True),
    Column("steam_order_id", String(64), nullable=True),
    Column("error", Text, nullable=True),
    Column("risk_flags", Text, nullable=True),
    Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False),
)
Index("ix_order_acct_ts", order_log.c.account, order_log.c.created_at)
Index("ix_order_status", order_log.c.status)
UniqueConstraint("client_order_id", name="uq_client_order_id")

# ───────────────────────── 账号 / 环境指纹 ─────────────────────────
account = Table(
    "account", metadata,
    Column("account", String(64), primary_key=True),
    Column("proxy_id", String(64), nullable=False),           # 固定住宅/移动 IP
    Column("proxy_url", String(512), nullable=True),
    Column("user_agent", String(512), nullable=False),
    Column("accept_language", String(128), nullable=False),
    Column("timezone", String(64), nullable=False),
    Column("status", String(24), nullable=False, default="ACTIVE"),
    # ACTIVE / FROZEN / BANNED / EXPIRED
    Column("frozen_until", BigInteger, nullable=True),
    Column("fail_streak", Integer, nullable=False, default=0),
    Column("last_active_at", BigInteger, nullable=True),
    Column("last_check_at", BigInteger, nullable=True),
    Column("wallet_balance", Numeric(18, 4), nullable=False, default=0),
    Column("note", String(255), nullable=True),
    Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False),
)

# ───────────────────────── 账号快照（余额 / 库存）─────────────────────────
account_snapshot = Table(
    "account_snapshot", metadata,
    Column("id", String(64), primary_key=True),
    Column("account", String(64), nullable=False),
    Column("ts", BigInteger, nullable=False),
    Column("steamid", String(24), nullable=True),
    Column("wallet", Numeric(18, 4), nullable=True),        # 钱包余额(元)
    Column("currency", Integer, nullable=True),             # 23=CNY
    Column("inv_count", Integer, nullable=False, default=0),  # 库存总件数
    Column("inv_tradable", Integer, nullable=False, default=0),
    Column("inv_marketable", Integer, nullable=False, default=0),
    Column("inv_value", Numeric(18, 4), nullable=True),     # 按 Steam 最低价估算的市值
    Column("source", String(32), nullable=False, default="extension"),
    Column("detail", Text, nullable=True),                  # 分品类统计 / 异常
)
Index("ix_snap_acct_ts", account_snapshot.c.account, account_snapshot.c.ts)

# ───────────────────────── 模拟交易（纸面仓）─────────────────────────
# 不下真钱：买入只记账，冻结虚拟资金；满 HOLD_DAYS 天后用真实市价结算，
# 判定盈利还是亏损。专门用来验证策略，不动钱包。
paper_trade = Table(
    "paper_trade", metadata,
    Column("id", String(64), primary_key=True),
    Column("item_key", String(255), nullable=False),
    Column("name_cn", String(255), nullable=True),
    Column("qty", Integer, nullable=False, default=1),
    Column("buy_price_cents", Integer, nullable=False),   # 单件买入价（含平台费）
    Column("buy_fee_cents", Integer, nullable=False, default=0),
    Column("buy_total_cents", Integer, nullable=False),   # 总成本
    Column("ts_open", BigInteger, nullable=False),
    Column("hold_until", BigInteger, nullable=False),     # 冷静期结束时间
    Column("status", String(16), nullable=False, default="OPEN"),  # OPEN/SETTLED
    # 结算字段
    Column("ts_settle", BigInteger, nullable=True),
    Column("settle_price_cents", Integer, nullable=True),  # 结算时单件市价
    Column("sell_net_cents", Integer, nullable=True),      # 扣手续费后净收入
    Column("pnl_cents", Integer, nullable=True),           # 盈亏（正=赚）
    Column("pnl_pct", Numeric(10, 4), nullable=True),      # 收益率
    Column("verdict", String(16), nullable=True),          # WIN/LOSS/FLAT
    Column("note", Text, nullable=True),
)
Index("ix_paper_status_hold", paper_trade.c.status, paper_trade.c.hold_until)
Index("ix_paper_item", paper_trade.c.item_key)

# ───────────────────────── 资金池 ─────────────────────────
capital_pool = Table(
    "capital_pool", metadata,
    Column("pool", String(16), primary_key=True),      # cash / wallet
    Column("account", String(64), primary_key=True),
    Column("balance", Numeric(18, 4), nullable=False, default=0),
    Column("locked", Numeric(18, 4), nullable=False, default=0),   # 在途/挂单占用
    Column("updated_at", BigInteger, nullable=False),
)

capital_ledger = Table(
    "capital_ledger", metadata,
    Column("entry_id", String(64), primary_key=True),
    Column("ts", BigInteger, nullable=False),
    Column("pool", String(16), nullable=False),
    Column("account", String(64), nullable=False),
    Column("delta", Numeric(18, 4), nullable=False),     # 正=入账, 负=出账
    Column("balance_after", Numeric(18, 4), nullable=False),
    Column("ref_type", String(32), nullable=False),      # ORDER / TRANSFER / FEE / ADJUST
    Column("ref_id", String(64), nullable=True),
    Column("note", String(255), nullable=True),
)
Index("ix_ledger_ts", capital_ledger.c.ts)

# ───────────────────────── 资产状态机 ─────────────────────────
asset = Table(
    "asset", metadata,
    Column("assetid", String(64), primary_key=True),
    Column("account", String(64), nullable=False),
    Column("item_key", String(255), nullable=False),
    Column("state", String(16), nullable=False, default="COOLDOWN"),
    # COOLDOWN → AVAILABLE → LISTED → SOLD ; COOLDOWN → AVAILABLE (冷却结束)
    Column("acquired_at", BigInteger, nullable=False),
    Column("hold_until", BigInteger, nullable=True),      # 冷却到期 (acquired+168h)
    Column("cost_basis", Numeric(18, 4), nullable=False, default=0),
    Column("listed_price", Numeric(18, 4), nullable=True),
    Column("sold_price", Numeric(18, 4), nullable=True),
    Column("sold_at", BigInteger, nullable=True),
    Column("source_venue", String(32), nullable=True),
    Column("order_id", String(64), nullable=True),
    Column("updated_at", BigInteger, nullable=False),
)
Index("ix_asset_state", asset.c.account, asset.c.state)
Index("ix_asset_hold", asset.c.hold_until)

# ───────────────────────── 事件日历 ─────────────────────────
event_calendar = Table(
    "event_calendar", metadata,
    Column("event_id", String(64), primary_key=True),
    Column("name", String(255), nullable=False),
    Column("appid", Integer, nullable=False),
    Column("starts_at", BigInteger, nullable=False),
    Column("ends_at", BigInteger, nullable=False),
    Column("relax", Numeric(6, 4), nullable=False, default=0),  # 阈值放宽幅度
    Column("tags", String(255), nullable=True),                 # major,patch,operation
    Column("note", Text, nullable=True),
)
Index("ix_event_window", event_calendar.c.appid, event_calendar.c.starts_at, event_calendar.c.ends_at)

# ───────────────────────── 黑名单 ─────────────────────────
blacklist = Table(
    "blacklist", metadata,
    Column("item_key", String(255), primary_key=True),
    Column("reason", String(255), nullable=False),
    Column("code", String(32), nullable=False),   # LOW_PRICE_ANOMALY / NO_HISTORY / MANUAL
    Column("until", BigInteger, nullable=True),   # null = 永久
    Column("created_at", BigInteger, nullable=False),
)

# ───────────────────────── 决策快照 ─────────────────────────
decision = Table(
    "decision", metadata,
    Column("decision_id", String(64), primary_key=True),
    Column("ts", BigInteger, nullable=False),
    Column("mode", String(16), nullable=False),      # BACKTEST / LIVE
    Column("route", String(8), nullable=False),       # A / B
    Column("item_key", String(255), nullable=False),
    Column("p_buy", Numeric(18, 4), nullable=False),
    Column("p_sell", Numeric(18, 4), nullable=False),
    Column("net_profit", Numeric(18, 4), nullable=False),
    Column("roi", Numeric(18, 8), nullable=False),
    Column("annualized", Numeric(18, 8), nullable=False),
    Column("regime", String(16), nullable=True),
    Column("pct_rank", Numeric(18, 8), nullable=True),
    Column("z_score", Numeric(18, 8), nullable=True),
    Column("imbalance", Numeric(18, 8), nullable=True),
    Column("qty", Integer, nullable=False, default=1),
    Column("selected", Boolean, nullable=False, default=False),
    Column("reject_reason", String(255), nullable=True),
    Column("detail", Text, nullable=True),
)
Index("ix_decision_ts", decision.c.ts)

# ───────────────────────── 告警 ─────────────────────────
alert = Table(
    "alert", metadata,
    Column("alert_id", String(64), primary_key=True),
    Column("ts", BigInteger, nullable=False),
    Column("level", String(16), nullable=False),      # INFO / WARN / CRIT
    Column("account", String(64), nullable=True),
    Column("code", String(64), nullable=False),
    Column("message", Text, nullable=False),
    Column("detail", Text, nullable=True),
    Column("delivered", Boolean, nullable=False, default=False),
    Column("delivered_at", BigInteger, nullable=True),
)
Index("ix_alert_ts", alert.c.ts)

# 需要分区管理的表
PARTITIONED_TABLES = {"price_tick": "ts"}

ALL_TABLES = [
    item, price_tick, collect_checkpoint, collect_run, order_log, account,
    account_snapshot, paper_trade, capital_pool, capital_ledger, asset,
    event_calendar,
    blacklist, decision, alert,
]

__all__ = [
    "metadata", "item", "price_tick", "collect_checkpoint", "collect_run", "order_log",
    "account", "account_snapshot", "capital_pool", "capital_ledger", "asset",
    "event_calendar", "blacklist",
    "account_snapshot",
    "decision", "alert", "ALL_TABLES", "PARTITIONED_TABLES",
]
