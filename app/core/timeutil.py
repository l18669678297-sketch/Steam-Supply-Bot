"""时间工具: 冷却期 / 分区键 / 交易日."""
from __future__ import annotations

import calendar
from datetime import datetime, timedelta, timezone

from app.config import settings

try:
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo(settings.TIMEZONE)
except Exception:  # pragma: no cover
    TZ = timezone(timedelta(hours=8))


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def now() -> datetime:
    return datetime.now(TZ)


def as_tz(dt: datetime | None) -> datetime:
    if dt is None:
        return utcnow()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def epoch(dt: datetime | None = None) -> int:
    return int(as_tz(dt).timestamp()) if dt is not None else int(utcnow().timestamp())


def day_key(dt: datetime | None = None) -> str:
    """分区后缀 YYYYMMDD (按配置时区取日界)."""
    d = as_tz(dt).astimezone(TZ) if dt else now()
    return d.strftime("%Y%m%d")


def day_start(dt: datetime | None = None) -> datetime:
    d = as_tz(dt).astimezone(TZ) if dt else now()
    return d.replace(hour=0, minute=0, second=0, microsecond=0)


def utc_day_start(dt: datetime | None = None) -> datetime:
    d = as_tz(dt).astimezone(timezone.utc)
    return d.replace(hour=0, minute=0, second=0, microsecond=0)


def day_range(start: datetime, end: datetime) -> list[str]:
    """返回覆盖 [start, end] 的日分区后缀列表."""
    out: list[str] = []
    cur = day_start(start)
    stop = day_start(end)
    while cur <= stop:
        out.append(cur.strftime("%Y%m%d"))
        cur += timedelta(days=1)
    return out


def cooldown_until(traded_at: datetime | None = None, hours: int | None = None) -> datetime:
    """市场买入/第三方转入 → 可交易时间 = traded_at + 168h."""
    h = hours if hours is not None else settings.COOLDOWN_HOURS
    return as_tz(traded_at) + timedelta(hours=h)


def is_tradable(hold_until: datetime | int | None, at: datetime | None = None) -> bool:
    """hold_until 支持 datetime 或 epoch int."""
    if hold_until is None:
        return True
    if isinstance(hold_until, (int, float)):
        hold_until = datetime.fromtimestamp(float(hold_until), tz=timezone.utc)
    return as_tz(hold_until) <= (as_tz(at) if at else utcnow())


def hours_left(hold_until: datetime | int | None) -> float:
    if hold_until is None:
        return 0.0
    if isinstance(hold_until, (int, float)):
        hold_until = datetime.fromtimestamp(float(hold_until), tz=timezone.utc)
    delta = as_tz(hold_until) - utcnow()
    return max(0.0, delta.total_seconds() / 3600.0)


def hold_days_for_interest(traded_at: datetime | None = None) -> int:
    """计息持有天数: 168h 冷却 → 按 8 天算 (向上取整天)."""
    base = max(7, int(settings.HOLD_DAYS))
    if traded_at is None:
        return base
    secs = (cooldown_until(traded_at) - as_tz(traded_at)).total_seconds()
    ceil_days = int(-(-secs // 86400))
    return max(base, ceil_days)


def month_bounds(dt: datetime | None = None) -> tuple[datetime, datetime]:
    d = as_tz(dt) if dt else utcnow()
    first = d.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_day = calendar.monthrange(d.year, d.month)[1]
    last = first.replace(day=last_day, hour=23, minute=59, second=59)
    return first, last


def iso(dt: datetime | None) -> str | None:
    return as_tz(dt).isoformat() if dt else None


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return as_tz(datetime.fromisoformat(s.replace("Z", "+00:00")))
    except Exception:
        return None


__all__ = [
    "TZ", "utcnow", "now", "as_tz", "epoch", "day_key", "day_start", "utc_day_start",
    "day_range", "cooldown_until", "is_tradable", "hours_left", "hold_days_for_interest",
    "month_bounds", "iso", "parse_iso",
]
