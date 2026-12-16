"""背包选品 + 追加约束 单测."""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.config import settings
from app.finance.knapsack import (
    Candidate, Pick, SelectionResult, _binary_groups, bounded_knapsack, build_candidates,
    concentration_check, exact_knapsack, select,
)
from app.finance.pricing import Quote, Route, evaluate


def mk_plan(item="730:t", category="rifle", p_buy="100", p_sell="140",
            route=Route.A) -> "object":
    q = Quote(item_key=item, category=category, route=route,
              p_buy=Decimal(p_buy), p_sell=Decimal(p_sell),
              buy_venue="third_party", sell_venue="steam_market",
              liquidity=50000.0, volatility=0.02)
    plan = evaluate(q)
    plan.passes = True     # 测试里跳过门槛, 专注背包
    return plan


def mk_cand(item="730:t", category="rifle", p_buy="100", p_sell="140",
            max_qty=5) -> Candidate:
    plan = mk_plan(item, category, p_buy, p_sell)
    return Candidate(plan=plan, unit_cost=Decimal(p_buy),
                     unit_profit=Decimal(plan.net_profit), max_qty=max_qty)


class TestBinaryGroups:
    def test_exact_powers(self):
        assert _binary_groups(1) == [1]
        assert _binary_groups(2) == [1, 1]
        assert _binary_groups(3) == [1, 2]
        assert _binary_groups(4) == [1, 2, 1]
        assert _binary_groups(7) == [1, 2, 4]

    def test_covers_range(self):
        """拆分后的组合必须能表示 0..n 所有整数."""
        for n in (1, 3, 5, 8, 13, 40, 100):
            groups = _binary_groups(n)
            assert sum(groups) == n
            reachable = {0}
            for g in groups:
                reachable |= {r + g for r in reachable}
            assert reachable == set(range(n + 1))


class TestBoundedKnapsack:
    def test_picks_best_ratio_first(self):
        # 单价 100 赚 10 (10%), 单价 50 赚 8 (16%) → 后者优先
        items = [
            (10000, 1000, 10, 0),   # 100元成本, 10元利润
            (5000, 800, 10, 1),     # 50元成本, 8元利润
        ]
        best, picked = bounded_knapsack(items, 50000, 100)   # 500元
        # 500/50 = 10 件 × 8 = 80 > 500/100=5件×10=50
        assert best == 8000
        assert dict(picked)[1] == 10

    def test_respects_max_qty(self):
        items = [(10000, 1000, 1, 0)]
        best, picked = bounded_knapsack(items, 100000, 100)
        assert dict(picked)[0] == 1
        assert best == 1000

    def test_respects_capacity(self):
        items = [(10000, 1000, 100, 0)]
        best, picked = bounded_knapsack(items, 25000, 100)
        assert dict(picked)[0] == 2      # 250 元只能买 2 件
        assert best == 2000

    def test_zero_capacity(self):
        assert bounded_knapsack([(100, 10, 1, 0)], 0, 100) == (0, [])

    def test_zero_profit_skipped(self):
        assert bounded_knapsack([(10000, 0, 5, 0)], 100000, 100) == (0, [])


class TestExactKnapsack:
    def test_one_each(self):
        cands = [mk_cand("a", p_buy="100", p_sell="140"),
                 mk_cand("b", p_buy="300", p_sell="500")]
        keys, profit = exact_knapsack(cands, Decimal("1000"))
        # 每标的至多 1 件 (原型语义)
        assert len(keys) == len(set(keys))
        assert profit > 0

    def test_zero_capital(self):
        keys, profit = exact_knapsack([mk_cand()], Decimal("0"))
        assert keys == []
        assert profit == 0


class TestSelection:
    def test_basic_selection(self):
        cands = [mk_cand(f"730:i{i}", p_buy=str(100 + i * 10), p_sell=str(140 + i * 14),
                         max_qty=10) for i in range(5)]
        res = select(cands, Decimal("10000"))
        assert res.total_cost > 0
        assert res.total_profit > 0
        assert res.roi > 0
        assert res.leftover >= res.capital * Decimal("0.19")

    def test_cash_buffer_respected(self):
        cands = [mk_cand(f"730:i{i}", p_buy="100", p_sell="140", max_qty=100)
                 for i in range(3)]
        res = select(cands, Decimal("10000"))
        assert res.budget == Decimal("8000.00")
        assert res.total_cost <= res.budget + Decimal("1")

    def test_single_item_cap(self):
        cands = [mk_cand("730:one", p_buy="100", p_sell="140", max_qty=100)]
        res = select(cands, Decimal("10000"))
        # 单品 ≤15% = 1500 → 最多 15 件
        assert sum(p.qty for p in res.picks) <= 15

    def test_category_cap(self):
        # 同品类 6 个标的, 每个最多 15 件 → 品类 ≤40% = 4000
        cands = [mk_cand(f"730:c{i}", category="rifle", p_buy="100", p_sell="140",
                         max_qty=50) for i in range(6)]
        res = select(cands, Decimal("10000"))
        cat_total = sum(float(v) for v in res.by_category().values())
        assert cat_total <= 4000 + 1

    def test_max_positions(self):
        cands = [mk_cand(f"730:p{i}", p_buy="10", p_sell="14", max_qty=100)
                 for i in range(60)]
        res = select(cands, Decimal("100000"))
        assert res.n_positions <= settings.MAX_POSITIONS

    def test_empty_candidates(self):
        res = select([], Decimal("5000"))
        assert res.picks == []
        assert res.total_cost == 0
        assert res.notes

    def test_no_candidates_after_gate(self):
        plan = mk_plan(p_buy="1000", p_sell="1400")
        plan.passes = False
        cands = build_candidates([plan], Decimal("5000"))
        assert cands == []

    def test_too_expensive_excluded_with_note(self):
        """单价 > 单品上限 → 排除, 并写 note."""
        plan = mk_plan(p_buy="2000", p_sell="2800")
        notes: list[str] = []
        cands = build_candidates([plan], Decimal("5000"), notes=notes)
        assert cands == []
        assert any("上限" in n for n in notes)

    def test_concentration_check_clean(self):
        cands = [mk_cand(f"730:i{i}", p_buy="100", p_sell="140", max_qty=10)
                 for i in range(8)]
        res = select(cands, Decimal("20000"))
        warns = concentration_check(res)
        assert not [w for w in warns if "limit" in w]

    def test_annualized(self):
        cands = [mk_cand(p_buy="100", p_sell="140", max_qty=5)]
        res = select(cands, Decimal("10000"))
        assert res.annualized > 0

    def test_deterministic(self):
        cands = [mk_cand(f"730:i{i}", p_buy=str(100 + i), p_sell=str(145 + i), max_qty=8)
                 for i in range(6)]
        a = select(cands, Decimal("20000"))
        b = select(cands, Decimal("20000"))
        assert [p.item_key for p in a.picks] == [p.item_key for p in b.picks]
        assert a.total_cost == b.total_cost
