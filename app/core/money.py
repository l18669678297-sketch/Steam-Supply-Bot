"""金额与费率: 全程 Decimal, 只在边界转 int 分."""
from __future__ import annotations

from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP

D = Decimal
CENT = D("0.01")
ZERO = D("0")


def to_dec(x: object) -> Decimal:
    """把 str/float/int/numpy 标量安全转 Decimal.

    float 走 str(float(x)) 而不是 repr(x): numpy 2.x 的 np.float64
    repr 是 'np.float64(1.23)', 直接丢给 Decimal 会 ParseError.
    """
    if isinstance(x, Decimal):
        return x
    if x is None:
        return ZERO
    if isinstance(x, bool):
        return D(int(x))
    if isinstance(x, int):
        return D(x)
    if isinstance(x, float):
        return D(str(float(x)))
    try:
        return D(str(x))
    except Exception:
        try:
            return D(str(float(x)))  # type: ignore[arg-type]
        except Exception:
            return ZERO


def yuan(x: object) -> Decimal:
    """量化到分."""
    return to_dec(x).quantize(CENT, rounding=ROUND_HALF_UP)


def cents(x: object) -> int:
    """元 → 分 (向下取整? 不, 四舍五入到分后再乘 100)."""
    d = yuan(x)
    return int((d * 100).to_integral_value(rounding=ROUND_HALF_UP))


def from_cents(c: int) -> Decimal:
    return (D(int(c)) / 100).quantize(CENT, rounding=ROUND_HALF_UP)


def ceil_cents(x: object) -> int:
    """向上取整到分, 用于"必须覆盖成本"的场景."""
    d = to_dec(x).quantize(CENT, rounding=ROUND_CEILING)
    return int((d * 100).to_integral_value(rounding=ROUND_CEILING))


def steam_seller_net(gross: Decimal, fee_rate: Decimal, min_fee_cents: int = 1) -> Decimal:
    """Steam 市场卖方到手: gross - fee, fee 有最低 1 分."""
    gross = yuan(gross)
    fee = yuan(gross * fee_rate)
    if fee < from_cents(min_fee_cents):
        fee = from_cents(min_fee_cents)
    if fee >= gross:
        return ZERO
    return yuan(gross - fee)


def steam_payout_ratio(fee_rate: Decimal) -> Decimal:
    """卖方综合到手比例 = 1 - fee_rate."""
    return D(1) - to_dec(fee_rate)


def pct(x: Decimal, digits: int = 6) -> Decimal:
    return to_dec(x).quantize(D(10) ** -digits, rounding=ROUND_HALF_UP)


__all__ = [
    "D", "CENT", "ZERO", "to_dec", "yuan", "cents", "from_cents", "ceil_cents",
    "steam_seller_net", "steam_payout_ratio", "pct",
]
