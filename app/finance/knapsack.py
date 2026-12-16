"""资金约束下收益最大化: 有界 0/1 背包 + 追加约束.

原型 DP 的两个工程问题这里都修掉了:
1. 原型的 `pick[j] = pick[j-w] + [item]` 每次拷贝列表 → O(cap²) 内存且极慢;
   这里用 parent-pointer 回溯, O(cap) 内存.
2. 原型是纯 0/1 (每标的只能拿 1 件); 实际要能买 N 件,
   用二进制拆分转成有界背包, 仍是 0/1 DP 内核.

追加约束顺序:
  a) 预留 CASH_BUFFER_PCT 现金 → cap = capital × (1-buffer)
  b) 单品 ≤ MAX_SINGLE_ITEM_PCT → 限制该标的 max_qty
  c) 单品类 ≤ MAX_CATEGORY_PCT → 品类超限后修剪 ROI 最差的, 释放资金重跑
  d) 持仓数 ≤ MAX_POSITIONS → 按净利/资金比排序截断
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Sequence

from app.config import Settings, settings as _default
from app.core.logging import get_logger
from app.core.money import D, ZERO, cents, from_cents, to_dec, yuan
from app.finance.pricing import TradePlan, annualize

log = get_logger("finance.knapsack")


@dataclass
class Candidate:
    plan: TradePlan
    unit_cost: Decimal          # 单件买入成本 (元)
    unit_profit: Decimal        # 单件净利 (元)
    max_qty: int = 1

    @property
    def item_key(self) -> str:
        return self.plan.item_key

    @property
    def category(self) -> str:
        return self.plan.category

    @property
    def roi(self) -> Decimal:
        return self.plan.roi

    @property
    def ratio(self) -> float:
        """净利 / 资金, 用于排序."""
        c = float(self.unit_cost) or 1.0
        return float(self.unit_profit) / c

    def with_qty(self, qty: int) -> "Candidate":
        return Candidate(plan=self.plan, unit_cost=self.unit_cost,
                         unit_profit=self.unit_profit, max_qty=max(1, qty))


@dataclass
class Pick:
    item_key: str
    category: str
    qty: int
    unit_cost: Decimal
    unit_profit: Decimal
    plan: TradePlan

    @property
    def cost(self) -> Decimal:
        return yuan(self.unit_cost * self.qty)

    @property
    def profit(self) -> Decimal:
        return yuan(self.unit_profit * self.qty)

    def as_dict(self) -> dict:
        return {
            "item_key": self.item_key, "category": self.category, "qty": self.qty,
            "unit_cost": float(self.unit_cost), "unit_profit": float(self.unit_profit),
            "cost": float(self.cost), "profit": float(self.profit),
            "roi": float(self.plan.roi), "annualized": float(self.plan.annualized),
            "route": self.plan.route.value,
            "p_buy": float(self.plan.p_buy), "p_sell": float(self.plan.p_sell),
            "breakeven": float(self.plan.breakeven),
            "min_sell_for_roi": float(self.plan.min_sell_for_roi),
        }


@dataclass
class SelectionResult:
    capital: Decimal
    budget: Decimal                 # 扣除现金缓冲后的可投金额
    picks: list[Pick] = field(default_factory=list)
    total_cost: Decimal = ZERO
    total_profit: Decimal = ZERO
    leftover: Decimal = ZERO        # 未投出的资金 (含缓冲)
    notes: list[str] = field(default_factory=list)
    iterations: int = 0

    @property
    def roi(self) -> Decimal:
        return (self.total_profit / self.total_cost).quantize(D("0.00000001")) \
            if self.total_cost > ZERO else ZERO

    @property
    def annualized(self) -> Decimal:
        return annualize(self.roi, _default.HOLD_DAYS)

    @property
    def n_positions(self) -> int:
        return sum(p.qty for p in self.picks)

    def by_category(self) -> dict[str, Decimal]:
        out: dict[str, Decimal] = {}
        for p in self.picks:
            out[p.category] = out.get(p.category, ZERO) + p.cost
        return out

    def as_dict(self) -> dict:
        return {
            "capital": float(self.capital), "budget": float(self.budget),
            "total_cost": float(self.total_cost), "total_profit": float(self.total_profit),
            "roi": float(self.roi), "annualized": float(self.annualized),
            "leftover": float(self.leftover), "n_positions": self.n_positions,
            "picks": [p.as_dict() for p in self.picks],
            "by_category": {k: float(v) for k, v in self.by_category().items()},
            "notes": self.notes, "iterations": self.iterations,
        }


# ══════════════════════════════════════════════════════════
# 核心 DP
# ══════════════════════════════════════════════════════════
def _binary_groups(max_qty: int) -> list[int]:
    """14 → [1,2,4,7]; 把"最多 n 件"拆成 O(log n) 个 0/1 物品."""
    groups: list[int] = []
    k = 1
    remain = max_qty
    while remain > 0:
        take = min(k, remain)
        groups.append(take)
        remain -= take
        k *= 2
    return groups


def bounded_knapsack(
    items: Sequence[tuple[int, int, int, int]],  # (cost_cents, profit_cents, max_qty, idx)
    capacity: int,
    unit_cents: int,
) -> tuple[int, list[tuple[int, int]]]:
    """有界背包. 返回 (最大总净利分, [(item_idx, qty)])."""
    cap = capacity // unit_cents
    if cap <= 0 or not items:
        return 0, []

    # 二进制拆分
    expanded: list[tuple[int, int, int, int]] = []  # (w, v, qty, idx)
    for cost_c, profit_c, max_q, idx in items:
        w = max(1, cost_c // unit_cents)
        v = max(0, profit_c)
        if v <= 0 or w <= 0:
            continue
        for g in _binary_groups(max_q):
            expanded.append((w * g, v * g, g, idx))
    if not expanded:
        return 0, []

    dp = [0] * (cap + 1)
    # parent[j] = (prev_cap, expanded_idx)
    parent: list[tuple[int, int] | None] = [None] * (cap + 1)
    for ei, (w, v, _g, _idx) in enumerate(expanded):
        if w > cap:
            continue
        for j in range(cap, w - 1, -1):
            cand = dp[j - w] + v
            if cand > dp[j]:
                dp[j] = cand
                parent[j] = (j - w, ei)

    best_j = max(range(cap + 1), key=lambda j: dp[j])
    # 回溯
    picked: dict[int, int] = {}
    j = best_j
    guard = 0
    while j > 0 and parent[j] is not None and guard < cap + 5:
        prev, ei = parent[j]  # type: ignore[misc]
        w, v, g, idx = expanded[ei]
        picked[idx] = picked.get(idx, 0) + g
        j = prev
        guard += 1
    return dp[best_j], sorted(picked.items())


def exact_knapsack(candidates: Sequence[Candidate], capital: Decimal,
                   unit_cents: int | None = None) -> tuple[list[str], Decimal]:
    """复刻原型语义 (每标的至多 1 件, 无追加约束), 用于对照/单测."""
    unit = unit_cents or _default.KNAPSACK_UNIT_CENTS
    cap = int(cents(capital)) // unit
    if cap <= 0:
        return [], ZERO
    items = []
    for i, c in enumerate(candidates):
        w = max(1, int(cents(c.unit_cost)) // unit)
        v = int(cents(c.unit_profit))
        items.append((w * unit, v, 1, i))
    best_v, picked = bounded_knapsack(items, cap * unit, unit)
    keys = [candidates[i].item_key for i, q in picked for _ in range(q)]
    return keys, from_cents(best_v)


# ══════════════════════════════════════════════════════════
# 完整约束选择
# ══════════════════════════════════════════════════════════
def build_candidates(plans: Sequence[TradePlan], capital: Decimal,
                     cfg: Settings | None = None,
                     notes: list[str] | None = None) -> list[Candidate]:
    """把达标的 TradePlan 转成背包候选.

    单品 ≤ MAX_SINGLE_ITEM_PCT 资金 → max_qty = floor(capital×pct / unit_cost).
    单价超过该上限的标的会被排除, 原因写入 notes —— 本金小的时候这很常见,
    是资金约束的真实结果, 不是 bug.
    """
    c = cfg or _default
    out: list[Candidate] = []
    too_expensive: list[str] = []
    for p in plans:
        if not p.passes:
            continue
        unit_cost = yuan(p.p_buy)
        if unit_cost <= ZERO:
            continue
        per_cap = yuan(capital * to_dec(c.MAX_SINGLE_ITEM_PCT))
        max_q = int((per_cap / unit_cost).to_integral_value(rounding="ROUND_FLOOR"))
        if max_q <= 0:
            too_expensive.append(f"{p.item_key}@{float(unit_cost):.0f}")
            continue
        unit_profit = yuan(p.net_per_unit)
        out.append(Candidate(plan=p, unit_cost=unit_cost, unit_profit=unit_profit,
                             max_qty=min(max_q, 200)))
    out.sort(key=lambda x: x.ratio, reverse=True)
    if notes is not None:
        if too_expensive:
            notes.append(
                f"{len(too_expensive)} 个达标标的因单品 {float(to_dec(c.MAX_SINGLE_ITEM_PCT)):.0%} "
                f"资金上限被排除 (单价 > {float(yuan(capital * to_dec(c.MAX_SINGLE_ITEM_PCT))):.2f}): "
                + ", ".join(too_expensive[:6])
                + (" …" if len(too_expensive) > 6 else "")
            )
        if not out:
            notes.append(
                f"无可用候选: 达标 {sum(1 for p in plans if p.passes)} 笔, "
                f"本金 {float(capital):.0f} 下单品上限 "
                f"{float(yuan(capital * to_dec(c.MAX_SINGLE_ITEM_PCT))):.2f} — "
                f"提高 --capital 或放宽 MAX_SINGLE_ITEM_PCT"
            )
    return out


def select(
    candidates: Sequence[Candidate],
    capital: Decimal,
    cfg: Settings | None = None,
    max_passes: int = 4,
) -> SelectionResult:
    """资金约束下收益最大化, 含全部追加约束."""
    c = cfg or _default
    capital = yuan(capital)
    buffer = to_dec(c.CASH_BUFFER_PCT)
    budget = yuan(capital * (D(1) - buffer))
    res = SelectionResult(capital=capital, budget=budget)

    if not candidates or budget <= ZERO:
        res.leftover = capital
        if not candidates:
            res.notes.append("no candidates passed MIN_ROI / MIN_ANNUALIZED / liquidity gates")
        else:
            res.notes.append("zero budget after cash buffer")
        return res

    unit = int(c.KNAPSACK_UNIT_CENTS)
    cat_cap = yuan(capital * to_dec(c.MAX_CATEGORY_PCT))
    by_cat: dict[str, list[int]] = {}
    for i, cand in enumerate(candidates):
        by_cat.setdefault(cand.category, []).append(i)

    # ── 阶段 1: 全局有界背包 ──
    active = list(range(len(candidates)))
    for it in range(max_passes):
        res.iterations = it + 1
        items = []
        for i in active:
            cand = candidates[i]
            # 防御: 即使调用方给了大 max_qty, 单品 15% 上限在这里再夹一次
            per_cap = yuan(capital * to_dec(c.MAX_SINGLE_ITEM_PCT))
            hard_cap = int((per_cap / cand.unit_cost).to_integral_value(
                rounding="ROUND_FLOOR")) if cand.unit_cost > ZERO else 0
            q_max = min(cand.max_qty, max(0, hard_cap))
            if q_max <= 0:
                continue
            items.append((int(cents(cand.unit_cost)), int(cents(cand.unit_profit)),
                          q_max, i))
        best_v, picked = bounded_knapsack(items, int(cents(budget)), unit)
        qty_map = dict(picked)

        # ── 阶段 2: 品类上限修剪 ──
        spent: dict[str, Decimal] = {}
        for i, q in qty_map.items():
            cand = candidates[i]
            spent[cand.category] = spent.get(cand.category, ZERO) + cand.unit_cost * q

        over = {k: v for k, v in spent.items() if v > cat_cap}
        if not over:
            res.picks = _to_picks(candidates, qty_map)
            break

        # 超限的品类: 砍掉该品类内 ratio 最差的, 削减到上限内
        for cat, total in over.items():
            idxs = sorted(by_cat[cat], key=lambda i: candidates[i].ratio)
            keep_budget = cat_cap
            spent_now = ZERO
            kept: dict[int, int] = {}
            # 优先保留 ratio 高的
            for i in sorted(idxs, key=lambda i: candidates[i].ratio, reverse=True):
                q = qty_map.get(i, 0)
                if q <= 0:
                    continue
                cost = candidates[i].unit_cost
                can = int((((keep_budget - spent_now) / cost).to_integral_value(
                    rounding="ROUND_FLOOR"))) if cost > 0 else 0
                take = max(0, min(q, can))
                if take:
                    kept[i] = take
                    spent_now += cost * take
            for i in idxs:
                if i in qty_map and i not in kept:
                    qty_map[i] = 0
                elif i in kept:
                    qty_map[i] = kept[i]
        qty_map = {i: q for i, q in qty_map.items() if q > 0}
        res.notes.append(
            f"iteration {it + 1}: trimmed categories over "
            f"{float(cat_cap):.2f}: {sorted(over)}"
        )
        res.picks = _to_picks(candidates, qty_map)
        # 释放的资金已在下一轮重新参与 DP
        if it == max_passes - 1:
            res.notes.append("max passes reached; result may be suboptimal")

    # ── 阶段 3: 持仓数上限 ──
    max_pos = int(c.MAX_POSITIONS)
    if res.n_positions > max_pos:
        flat: list[Pick] = []
        for p in res.picks:
            for _ in range(p.qty):
                flat.append(Pick(p.item_key, p.category, 1, p.unit_cost,
                                 p.unit_profit, p.plan))
        flat.sort(key=lambda x: (float(x.unit_profit / x.unit_cost)
                                 if x.unit_cost > 0 else 0.0), reverse=True)
        flat = flat[:max_pos]
        merged: dict[str, Pick] = {}
        for p in flat:
            if p.item_key in merged:
                m = merged[p.item_key]
                merged[p.item_key] = Pick(m.item_key, m.category, m.qty + 1,
                                          m.unit_cost, m.unit_profit, m.plan)
            else:
                merged[p.item_key] = p
        res.picks = list(merged.values())
        res.notes.append(f"capped positions to {max_pos}")

    # ── 汇总 ──
    res.total_cost = yuan(sum((p.cost for p in res.picks), ZERO))
    res.total_profit = yuan(sum((p.profit for p in res.picks), ZERO))
    res.leftover = yuan(capital - res.total_cost)
    if res.total_cost > budget + Decimal("0.01"):
        res.notes.append(
            f"WARN: cost {float(res.total_cost):.2f} exceeds budget {float(budget):.2f}"
        )
    return res


def _to_picks(candidates: Sequence[Candidate], qty_map: dict[int, int]) -> list[Pick]:
    out: list[Pick] = []
    for i, q in sorted(qty_map.items()):
        if q <= 0:
            continue
        cand = candidates[i]
        out.append(Pick(item_key=cand.item_key, category=cand.category, qty=int(q),
                        unit_cost=cand.unit_cost, unit_profit=cand.unit_profit,
                        plan=cand.plan))
    out.sort(key=lambda p: -float(p.profit))
    return out


def concentration_check(res: SelectionResult, cfg: Settings | None = None) -> list[str]:
    """事后校验集中度, 返回违规说明."""
    c = cfg or _default
    warns: list[str] = []
    cap = res.capital
    if cap <= ZERO:
        return ["zero capital"]
    for p in res.picks:
        pct = p.cost / cap
        if pct > to_dec(c.MAX_SINGLE_ITEM_PCT) + Decimal("0.005"):
            warns.append(f"{p.item_key}: {float(pct):.1%} > single limit")
    for cat, v in res.by_category().items():
        pct = v / cap
        if pct > to_dec(c.MAX_CATEGORY_PCT) + Decimal("0.005"):
            warns.append(f"category {cat}: {float(pct):.1%} > category limit")
    if res.n_positions > int(c.MAX_POSITIONS):
        warns.append(f"positions {res.n_positions} > {c.MAX_POSITIONS}")
    if res.leftover / cap < to_dec(c.CASH_BUFFER_PCT) - Decimal("0.005"):
        warns.append(f"cash buffer {float(res.leftover / cap):.1%} < required")
    return warns


__all__ = [
    "Candidate", "Pick", "SelectionResult", "select", "exact_knapsack",
    "bounded_knapsack", "build_candidates", "concentration_check", "_binary_groups",
]
