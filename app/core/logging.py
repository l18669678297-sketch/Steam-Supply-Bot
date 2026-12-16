"""结构化 JSON 日志 + 敏感字段脱敏."""
from __future__ import annotations

import json
import logging
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal
from typing import Any, Iterator

from app.config import LOG_DIR, settings

trace_id: ContextVar[str] = ContextVar("trace_id", default="-")
account_ctx: ContextVar[str] = ContextVar("account_ctx", default="-")

_REDACT_KEYS = {
    "steamloginsecure", "sessionid", "browserid", "cookie", "cookies",
    "authorization", "token", "password", "secret", "api_key", "apikey",
}
_SECRET_HINTS = ("login_secure", "session", "token", "secret", "password")


def _redact(obj: Any) -> Any:
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in _REDACT_KEYS or any(h in kl for h in _SECRET_HINTS):
                out[k] = "***"
            else:
                out[k] = _redact(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [_redact(v) for v in obj]
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(record.created))
                  + f".{int(record.msecs):03d}",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "trace": trace_id.get(),
        }
        act = account_ctx.get()
        if act and act != "-":
            payload["account"] = act
        extra = getattr(record, "extra_fields", None)
        if isinstance(extra, dict):
            payload.update(_redact(extra))
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ts = time.strftime("%H:%M:%S", time.localtime(record.created))
        extra = getattr(record, "extra_fields", None)
        tail = f" | {json.dumps(_redact(extra), ensure_ascii=False, default=str)}" if extra else ""
        line = f"{ts} {record.levelname[:5]:<5} {record.name:<26} {record.getMessage()}{tail}"
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        return line


_configured = False


def setup_logging(level: str | None = None) -> None:
    global _configured
    if _configured:
        return
    lvl = (level or settings.LOG_LEVEL).upper()
    root = logging.getLogger()
    root.setLevel(lvl)
    for h in list(root.handlers):
        root.removeHandler(h)

    fmt: logging.Formatter = JsonFormatter() if settings.LOG_JSON else TextFormatter()

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)

    try:
        fh = logging.FileHandler(LOG_DIR / "bot.jsonl", encoding="utf-8")
        fh.setFormatter(JsonFormatter())
        root.addHandler(fh)
    except Exception:
        pass

    for noisy in ("httpx", "httpcore", "asyncio", "sqlalchemy.engine"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    _configured = True


class Logger(logging.LoggerAdapter):
    """logger.info("x", item_key=..., price=...) → 字段进 JSON."""

    def process(self, msg, kwargs):  # type: ignore[override]
        extra = kwargs.pop("extra", None) or {}
        fields = kwargs.pop("fields", None)
        merged: dict[str, Any] = {}
        if isinstance(extra, dict):
            merged.update(extra)
        if isinstance(fields, dict):
            merged.update(fields)
        # 剩余 kwargs 视为结构化字段
        for k in list(kwargs.keys()):
            if k not in ("exc_info", "stack_info", "stacklevel", "extra"):
                merged[k] = kwargs.pop(k)
        kwargs["extra"] = {"extra_fields": merged}
        return msg, kwargs


def get_logger(name: str) -> Logger:
    setup_logging()
    return Logger(logging.getLogger(name), {})


@contextmanager
def log_ctx(trace: str | None = None, account: str | None = None) -> Iterator[None]:
    t = trace_id.set(trace) if trace else None
    a = account_ctx.set(account) if account else None
    try:
        yield
    finally:
        if t is not None:
            trace_id.reset(t)
        if a is not None:
            account_ctx.reset(a)


__all__ = ["get_logger", "setup_logging", "log_ctx", "Logger", "trace_id", "account_ctx"]
