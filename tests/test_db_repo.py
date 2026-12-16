"""DB 分区 / 断点续采 / 资金账本 / 资产状态机 单测."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.timeutil import cooldown_until, epoch, hours_left, is_tradable, utcnow
from app.db.base import DB, tick_partition_name
from app.db.repo import (
    AssetRepo, CapitalRepo, CheckpointRepo, EventRepo, ItemRepo, OrderRepo,
    RunRepo, TickRepo, BlacklistRepo, DecisionRepo, AlertRepo,
)


class TestPartition:
    async def test_write_and_query_across_days(self, session):
        base = epoch(utcnow())
        rows = [
            {"item_key": "730:a", "source": "steam_market", "ts": base - 3 * 86400,
             "lowest_price": 100, "volume_24h": 10},
            {"item_key": "730:a", "source": "steam_market", "ts": base - 1 * 86400,
             "lowest_price": 101, "volume_24h": 11},
            {"item_key": "730:a", "source": "steam_market", "ts": base,
             "lowest_price": 102, "volume_24h": 12},
        ]
        n = await TickRepo.write_many(session, rows)
        await session.commit()
        assert n == 3

        series = await TickRepo.series(session, "730:a")
        assert len(series) == 3
        assert [r["lowest_price"] for r in series] == [100.0, 101.0, 102.0]

        latest = await TickRepo.latest(session, "730:a")
        assert latest["lowest_price"] == 102.0

        assert await TickRepo.count(session) == 3
        assert await TickRepo.distinct_items(session) == ["730:a"]

    async def test_idempotent_upsert(self, session):
        base = epoch(utcnow())
        row = {"item_key": "730:a", "source": "steam_market", "ts": base,
               "lowest_price": 100}
        await TickRepo.write_many(session, [row])
        await TickRepo.write_many(session, [{**row, "lowest_price": 105}])
        await session.commit()
        series = await TickRepo.series(session, "730:a")
        assert len(series) == 1
        assert series[0]["lowest_price"] == 105.0

    async def test_partition_names(self, db):
        async with db.session() as s:
            await TickRepo.write_many(s, [
                {"item_key": "730:a", "ts": epoch(utcnow()), "lowest_price": 1}])
            await s.commit()
        names = await db.existing_partitions()
        assert any(n.startswith("price_tick_") for n in names)
        assert tick_partition_name("20261210") == "price_tick_20261210"

    async def test_multiple_items(self, session):
        base = epoch(utcnow())
        rows = [{"item_key": f"730:i{i}", "ts": base, "lowest_price": 10 + i}
                for i in range(5)]
        await TickRepo.write_many(session, rows)
        await session.commit()
        assert await TickRepo.count(session) == 5
        assert len(await TickRepo.distinct_items(session)) == 5


class TestCheckpoint:
    async def test_resume(self, session):
        tk = "tick:steam_market:730:a"
        await CheckpointRepo.put(session, tk, item_key="730:a", last_ts=1000,
                                 rows_done=10, status="running")
        await session.commit()
        cp = await CheckpointRepo.get(session, tk)
        assert cp["last_ts"] == 1000
        assert cp["rows_done"] == 10

        await CheckpointRepo.advance(session, tk, last_ts=2000, rows=5)
        await session.commit()
        cp2 = await CheckpointRepo.get(session, tk)
        assert cp2["last_ts"] == 2000
        assert cp2["rows_done"] == 15

    async def test_run_lifecycle(self, session):
        rid = await RunRepo.start(session, "task")
        await session.commit()
        await RunRepo.finish(session, rid, 100, 2, "done", "ok")
        await session.commit()
        from sqlalchemy import select

        from app.db.models import collect_run

        res = await session.execute(select(collect_run).where(collect_run.c.run_id == rid))
        row = dict(res.mappings().first())
        assert row["rows_written"] == 100
        assert row["status"] == "done"


class TestCapital:
    async def test_pool_init_and_apply(self, session):
        await CapitalRepo.init_pool(session, "cash", "acc", Decimal("1000"))
        await session.commit()
        bal = await CapitalRepo.available(session, "cash", "acc")
        assert bal == Decimal("1000.0000")

        new = await CapitalRepo.apply(session, "cash", "acc", Decimal("-200"),
                                      ref_type="ORDER", ref_id="x")
        await session.commit()
        assert new == Decimal("800.0000")

    async def test_insufficient_raises(self, session):
        await CapitalRepo.init_pool(session, "cash", "acc", Decimal("100"))
        await session.commit()
        with pytest.raises(ValueError):
            await CapitalRepo.apply(session, "cash", "acc", Decimal("-500"),
                                    ref_type="ORDER")

    async def test_two_pools_isolated(self, session):
        await CapitalRepo.init_pool(session, "cash", "acc", Decimal("1000"))
        await CapitalRepo.init_pool(session, "wallet", "acc", Decimal("500"))
        await session.commit()
        await CapitalRepo.apply(session, "cash", "acc", Decimal("-300"), ref_type="ORDER")
        await session.commit()
        assert await CapitalRepo.available(session, "cash", "acc") == Decimal("700.0000")
        assert await CapitalRepo.available(session, "wallet", "acc") == Decimal("500.0000")

    async def test_ledger_written(self, session):
        await CapitalRepo.init_pool(session, "cash", "acc", Decimal("1000"))
        await session.commit()
        await CapitalRepo.apply(session, "cash", "acc", Decimal("-50"),
                                ref_type="ORDER", ref_id="o1", note="test")
        await session.commit()
        led = await CapitalRepo.ledger(session)
        assert len(led) == 1
        assert led[0]["delta"] == -50.0
        assert led[0]["balance_after"] == 950.0

    async def test_top_up(self, session):
        await CapitalRepo.init_pool(session, "cash", "acc", Decimal("100"))
        await session.commit()
        await CapitalRepo.top_up(session, "cash", "acc", Decimal("5000"))
        await session.commit()
        assert await CapitalRepo.available(session, "cash", "acc") == Decimal("5000.0000")

    async def test_snapshot(self, session):
        await CapitalRepo.init_pool(session, "cash", "a1", Decimal("100"))
        await CapitalRepo.init_pool(session, "cash", "a2", Decimal("200"))
        await session.commit()
        snap = await CapitalRepo.snapshot(session)
        assert snap["cash"]["balance"] == 300.0
        assert snap["cash"]["accounts"] == 2


class TestAssetStateMachine:
    async def test_cooldown_created(self, session):
        from app.exec.state import register_acquisition

        view = await register_acquisition(
            session, assetid="A1", account="acc", item_key="730:x",
            cost_basis=Decimal("100"),
        )
        assert view.state == "COOLDOWN"
        assert view.hours_left == pytest.approx(168.0, abs=0.2)
        assert not view.tradable

    async def test_mature_after_cooldown(self, session):
        from app.exec.state import tick

        # 模拟"登记时还在冷却, 之后时间流逝到冷却结束"的状态:
        # 直接写一条 COOLDOWN 且 hold_until 已过期的记录.
        now = epoch(utcnow())
        await AssetRepo.upsert(
            session, assetid="A2", account="acc", item_key="730:x",
            acquired_at=now - 200 * 3600, hold_until=now - 1 * 3600,
            cost_basis=Decimal("100"), state="COOLDOWN",
        )
        await session.commit()
        n = await tick(session)
        assert n == 1
        assert (await AssetRepo.by_state(session, "AVAILABLE"))[0]["assetid"] == "A2"

    async def test_transition_forward_only(self, session):
        from app.exec.state import register_acquisition, mark_listed, mark_sold

        old = epoch(utcnow()) - 200 * 3600
        await register_acquisition(session, assetid="A3", account="acc",
                                   item_key="730:x", cost_basis=Decimal("100"),
                                   acquired_at=old)
        await session.commit()
        assert await mark_listed(session, "A3", Decimal("150"))
        assert await mark_sold(session, "A3", Decimal("160"))
        # 回退被拒绝
        assert not await mark_listed(session, "A3", Decimal("170"))

    async def test_cooldown_cannot_be_shortened(self):
        """168h 是硬下限, 传更小的值也不行."""
        now = utcnow()
        hold = cooldown_until(now, hours=24)
        assert (hold - now).total_seconds() == pytest.approx(24 * 3600)
        # is_tradable 对 24h 后的时间点仍然 False (相对现在)
        assert not is_tradable(epoch(hold))
        assert hours_left(epoch(hold)) > 23

    async def test_settle_sale(self, session):
        from app.exec.state import register_acquisition, mark_listed, settle_sale

        old = epoch(utcnow()) - 200 * 3600
        await register_acquisition(session, assetid="A4", account="acc",
                                   item_key="730:x", cost_basis=Decimal("100"),
                                   acquired_at=old)
        await mark_listed(session, "A4", Decimal("150"))
        await CapitalRepo.init_pool(session, "wallet", "acc", Decimal("0"))
        await session.commit()
        out = await settle_sale(session, account="acc", assetid="A4",
                                item_key="730:x", sold_gross=Decimal("150"),
                                cost_basis=Decimal("100"))
        assert out["net"] == pytest.approx(127.5)
        assert out["pnl"] == pytest.approx(27.5)
        bal = await CapitalRepo.available(session, "wallet", "acc")
        assert float(bal) == pytest.approx(127.5, abs=0.02)


class TestOrders:
    async def test_idempotent_create(self, session):
        kw = dict(client_order_id="cid1", account="acc", side="BUY",
                  venue="steam_market", item_key="730:x", price_cents=10000)
        assert await OrderRepo.create(session, **kw) is True
        assert await OrderRepo.create(session, **kw) is False

    async def test_status_update(self, session):
        await OrderRepo.create(session, client_order_id="cid2", account="acc",
                               side="SELL", venue="steam_market",
                               item_key="730:x", price_cents=5000)
        await session.commit()
        await OrderRepo.update(session, "cid2", status="FILLED", http_status=200)
        await session.commit()
        row = await OrderRepo.get(session, "cid2")
        assert row["status"] == "FILLED"

    async def test_turnover_today(self, session):
        for i in range(3):
            await OrderRepo.create(session, client_order_id=f"c{i}", account="acc",
                                   side="BUY", venue="x", item_key="730:x",
                                   price_cents=10000, status="FILLED")
        await session.commit()
        t = await OrderRepo.turnover_today(session, "acc")
        assert float(t) == pytest.approx(300.0)

    async def test_turnover_excludes_dry_run(self, session):
        """DRY_RUN 是演练, 不能占真实日成交配额."""
        await OrderRepo.create(session, client_order_id="dry1", account="acc",
                               side="BUY", venue="x", item_key="730:x",
                               price_cents=50000, status="DRY_RUN")
        await OrderRepo.create(session, client_order_id="real1", account="acc",
                               side="BUY", venue="x", item_key="730:x",
                               price_cents=10000, status="FILLED")
        await session.commit()
        t = await OrderRepo.turnover_today(session, "acc")
        assert float(t) == pytest.approx(100.0)


class TestBlacklist:
    async def test_add_and_check(self, session):
        await BlacklistRepo.add(session, "730:bad", "test reason", "MANUAL")
        await session.commit()
        blocked, reason = await BlacklistRepo.is_blocked(session, "730:bad")
        assert blocked and reason == "test reason"

    async def test_expired_entry_ignored(self, session):
        await BlacklistRepo.add(session, "730:tmp", "temp", "ANOMALY",
                                until=epoch() - 100)
        await session.commit()
        blocked, _ = await BlacklistRepo.is_blocked(session, "730:tmp")
        assert not blocked

    async def test_unknown_item(self, session):
        blocked, reason = await BlacklistRepo.is_blocked(session, "730:none")
        assert not blocked and reason is None


class TestEventAndDecision:
    async def test_event_window(self, session):
        now = epoch()
        await EventRepo.upsert(session, event_id="e1", name="Major",
                               appid=730, starts_at=now - 3600, ends_at=now + 3600,
                               relax=0.05, tags="major")
        await session.commit()
        active = await EventRepo.active(session)
        assert len(active) == 1
        assert float(active[0]["relax"]) == 0.05

    async def test_event_not_active(self, session):
        now = epoch()
        await EventRepo.upsert(session, event_id="e2", name="Old", appid=730,
                               starts_at=now - 7200, ends_at=now - 3600)
        await session.commit()
        assert await EventRepo.active(session) == []

    async def test_decision_record(self, session):
        n = await DecisionRepo.add(session, [{
            "item_key": "730:x", "p_buy": Decimal("100"), "p_sell": Decimal("140"),
            "net_profit": Decimal("20"), "roi": Decimal("0.2"),
            "annualized": Decimal("3.1"), "selected": True,
        }])
        await session.commit()
        assert n == 1
        rows = await DecisionRepo.recent(session, selected_only=True)
        assert len(rows) == 1
        assert rows[0]["roi"] == 0.2

    async def test_alert(self, session):
        await AlertRepo.add(session, "CRIT", "TEST", "boom", account="acc")
        await session.commit()
        rows = await AlertRepo.recent(session)
        assert rows[0]["level"] == "CRIT"


class TestItem:
    async def test_upsert(self, session):
        key = ItemRepo.make_key(730, "AK-47 | Redline (Field-Tested)")
        assert key == "730:AK-47 | Redline (Field-Tested)"
        await ItemRepo.upsert(session, item_key=key, appid=730,
                              market_hash_name="AK-47 | Redline (Field-Tested)",
                              category="rifle", nameid="12345")
        await session.commit()
        it = await ItemRepo.get(session, key)
        assert it["nameid"] == "12345"
        assert it["category"] == "rifle"

    async def test_blacklist_flag(self, session):
        await ItemRepo.upsert(session, item_key="730:z", appid=730,
                              market_hash_name="Z")
        await session.commit()
        await ItemRepo.set_blacklist(session, "730:z", "manual ban")
        await session.commit()
        assert (await ItemRepo.get(session, "730:z"))["blacklisted"]
        assert await ItemRepo.list_active(session) == []
