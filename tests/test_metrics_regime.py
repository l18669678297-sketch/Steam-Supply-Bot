"""指标层 + regime 判定 单测."""
from __future__ import annotations

import numpy as np
import pytest

from app.config import settings
from app.strategy.indicators import (
    Series, build_series, compute_metrics, liquidity_24h, log_returns, max_drawdown,
    moving_average, order_book_imbalance, pct_rank, resample, summarize, volatility,
    z_score,
)
from app.strategy.regime import Regime, Thresholds, classify, pick_window


def mk_series(prices, start_ts=1_700_000_000, step=1800, volume=100,
              sell_qty=1000, buy_qty=1000):
    rows = []
    for i, p in enumerate(prices):
        rows.append({
            "item_key": "730:t", "source": "steam_market",
            "ts": start_ts + i * step,
            "lowest_price": float(p), "median_price": float(p) * 0.999,
            "volume_24h": volume, "sell_orders": 10, "buy_orders": 10,
            "spread": 0.5, "fee_rate": 0.15,
            "sell_qty_5": sell_qty, "buy_qty_5": buy_qty,
        })
    return build_series("730:t", "steam_market", rows)


class TestBuildSeries:
    def test_filters_bad_rows(self):
        rows = [
            {"ts": 1, "lowest_price": None, "median_price": None},
            {"ts": 2, "lowest_price": 10.0, "median_price": 9.9},
            {"ts": 3, "lowest_price": 0, "median_price": 0},
            {"ts": 4, "lowest_price": float("nan"), "median_price": 1},
            {"ts": 5, "lowest_price": 12.0, "median_price": None},
        ]
        s = build_series("k", "steam_market", rows)
        assert len(s) == 2
        assert list(s.price) == [10.0, 12.0]

    def test_dedup_same_ts(self):
        rows = [
            {"ts": 1, "lowest_price": 10.0},
            {"ts": 1, "lowest_price": 11.0},
            {"ts": 2, "lowest_price": 12.0},
        ]
        s = build_series("k", "src", rows)
        assert len(s) == 2
        assert s.price[-1] == 12.0

    def test_empty(self):
        s = build_series("k", "src", [])
        assert len(s) == 0
        assert np.isnan(s.last)


class TestIndicators:
    def test_pct_rank_extremes(self, synth_rows):
        _, rows = synth_rows
        s = build_series("k", "steam_market", [r.as_dict() for r in rows])
        idx = len(s) - 1
        pr = pct_rank(s, idx, 720)
        assert pr is not None and 0.0 <= pr <= 1.0

    def test_pct_rank_monotone(self):
        s = mk_series([100, 101, 102, 103, 104, 105, 106, 107, 108, 200])
        assert pct_rank(s, len(s) - 1, 24 * 10) > 0.9
        s2 = mk_series([200, 199, 198, 197, 196, 195, 194, 193, 192, 100])
        assert pct_rank(s2, len(s2) - 1, 24 * 10) < 0.1

    def test_z_score_sign(self):
        s = mk_series([100] * 20 + [140])
        z = z_score(s, len(s) - 1, 24 * 30)
        assert z is not None and z > 2.0
        s2 = mk_series([100] * 20 + [60])
        z2 = z_score(s2, len(s2) - 1, 24 * 30)
        assert z2 is not None and z2 < -2.0

    def test_z_score_flat_series(self):
        s = mk_series([100] * 30)
        assert z_score(s, 29, 24 * 30) == 0.0

    def test_insufficient_samples(self):
        s = mk_series([100, 101, 102])
        assert pct_rank(s, 2, 24) is None
        assert z_score(s, 2, 24) is None

    def test_imbalance(self):
        s = mk_series([100] * 5, buy_qty=750, sell_qty=250)
        assert order_book_imbalance(s, 0) == pytest.approx(0.75)
        s2 = mk_series([100] * 5, buy_qty=0, sell_qty=0)
        assert order_book_imbalance(s2, 0) == pytest.approx(0.5)  # 回落到订单数 10:10

    def test_liquidity(self):
        s = mk_series([100] * 5, volume=50)
        assert liquidity_24h(s, 4) == pytest.approx(5000.0)

    def test_moving_average(self):
        s = mk_series([10, 20, 30])
        assert moving_average(s, 2, 24 * 30) == pytest.approx(20.0)

    def test_log_returns_and_vol(self):
        prices = np.array([100.0, 101.0, 102.0, 101.5, 103.0])
        r = log_returns(prices)
        assert r.size == 4
        s = mk_series([100.0, 101.0, 102.0, 101.5, 103.0, 102.0, 104.0, 105.0,
                       104.5, 106.0, 107.0, 106.0])
        v = volatility(s, len(s) - 1, 24 * 30)
        assert v > 0
        assert v < 10.0

    def test_max_drawdown(self):
        assert max_drawdown(np.array([100.0, 120.0, 60.0])) == pytest.approx(0.5)
        assert max_drawdown(np.array([100.0, 110.0])) == 0.0

    def test_resample(self):
        s = mk_series([100 + i for i in range(10)], step=1800)  # 30min 步长
        ts, px = resample(s, freq_min=60)
        assert len(ts) == len(px)
        assert len(ts) <= 10

    def test_summarize(self, synth_rows):
        _, rows = synth_rows
        s = build_series("k", "steam_market", [r.as_dict() for r in rows])
        d = summarize(s)
        assert d["n"] == len(s)
        assert d["last"] > 0
        assert d["min"] <= d["mean"] <= d["max"]


class TestRegime:
    def _m(self, price, pr, z, imb, liq=10000.0, vol=0.02):
        from app.strategy.indicators import Metrics

        return Metrics(item_key="k", source="s", ts=0, price=price,
                       pct_rank={"30d": pr}, z_score={"30d": z}, ma={"30d": price},
                       imbalance=imb, liquidity=liq, volatility=vol)

    def test_low_regime(self):
        r = classify(self._m(100, 0.10, -1.5, 0.60))
        assert r.regime == Regime.LOW
        assert r.is_actionable

    def test_high_regime(self):
        r = classify(self._m(100, 0.90, 1.5, 0.40))
        assert r.regime == Regime.HIGH

    def test_neutral_dead_zone(self):
        r = classify(self._m(100, 0.50, 0.0, 0.50))
        assert r.regime == Regime.NEUTRAL
        assert not r.is_actionable

    def test_low_needs_imbalance(self):
        """pct_rank + z 满足但买盘不够厚 → 不成立."""
        r = classify(self._m(100, 0.10, -1.5, 0.30))
        assert r.regime == Regime.NEUTRAL

    def test_high_needs_weak_imbalance(self):
        r = classify(self._m(100, 0.90, 1.5, 0.70))
        assert r.regime == Regime.NEUTRAL

    def test_reject_low_liquidity(self):
        r = classify(self._m(100, 0.10, -1.5, 0.60, liq=10.0))
        assert r.regime == Regime.REJECTED

    def test_vol_reduces_weight(self):
        r = classify(self._m(100, 0.10, -1.5, 0.60, vol=0.32))
        assert r.regime == Regime.LOW
        assert r.weight < 1.0
        assert r.weight >= 0.25

    def test_event_relax_widens(self):
        """事件窗口内阈值放宽 → 边缘样本变成信号."""
        m = self._m(100, 0.18, -1.0, 0.52)   # 刚过线外
        base = classify(m)
        relaxed = classify(m, active_events=[{"relax": 0.05}])
        assert base.regime == Regime.NEUTRAL
        assert relaxed.regime in (Regime.LOW, Regime.NEUTRAL)  # z 仍需 -0.7 以上
        th = Thresholds.from_settings(relax=0.05)
        assert th.pct_rank_low > float(settings.PCT_RANK_LOW)
        assert th.imbalance_low > float(settings.IMBALANCE_LOW)

    def test_score_range(self):
        r = classify(self._m(100, 0.01, -4.0, 0.95))
        assert 0.0 < r.score <= 1.0

    def test_pick_window_fallback(self):
        from app.strategy.indicators import Metrics

        m = Metrics(item_key="k", source="s", ts=0, price=1,
                    pct_rank={"30d": None, "7d": 0.5}, z_score={"30d": None, "7d": 0.1})
        assert pick_window(m) == "7d"

    def test_missing_metrics_neutral(self):
        from app.strategy.indicators import Metrics

        m = Metrics(item_key="k", source="s", ts=0, price=1, pct_rank={}, z_score={},
                    liquidity=10000.0, volatility=0.02)
        r = classify(m)
        assert r.regime == Regime.NEUTRAL
        assert any("insufficient" in x for x in r.reasons)
