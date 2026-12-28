"""권리락 보정: 권리락일부터 신주가 들어오기 전까지 손절·익절 평단을 (1+배정)으로 나눠 쓴다."""
from unittest.mock import Mock

import pytest

from app.models import OrderResult, Position, Tick

CODE = "290740"
EX = {"ratio": 1.0, "ex_date": "2026-12-10", "listing_date": "2026-12-30"}


def tick(price: float) -> Tick:
    return Tick(code=CODE, price=price, high=price, low=price, open=price)


def prepare(mock_hub, monkeypatch, today="2026-12-10", stop=None, take_profit=None, qty=94):
    hub, manager, clock = mock_hub
    mt = hub.manual_trades
    monkeypatch.setattr(mt, "_today", lambda: "2026-11-25")   # 권리락 전에 산 날 손절·익절을 저장
    mt.add(CODE, "액트로", origin="bonus")
    hub.broker.position = Mock(return_value=Position(code=CODE, quantity=qty, avg_price=10_590.0))
    mt.set_exits(CODE, stop or {"enabled": True, "mode": "pct", "pct": 15},
                 take_profit or {"enabled": True, "mode": "pct", "pct": 10, "partial": True,
                                 "final_pct": 20})
    monkeypatch.setattr(hub.bonus_trades, "ex_rights", lambda code: dict(EX) if code == CODE else None)
    monkeypatch.setattr(mt, "_today", lambda: today)
    clock.open()
    hub.broker.sell = Mock(return_value=OrderResult(
        ok=True, code=CODE, side="sell", filled_qty=0, price=0.0, order_no="1", message="접수"))
    hub.broker.unfilled_orders = Mock(return_value={})
    return hub, manager, mt.items[CODE]


async def run(hub, it, price):
    it.exit_checked_at = 0.0
    await hub.manual_trades._run_exits(it, tick(price))


async def test_ex_date_open_does_not_trigger_false_stop(mock_hub, monkeypatch):
    """액트로 12-10: 시가 5,180은 평단 10,590 −15%(8,910) 아래지만 보정 평단 5,295 기준으론 −2.2%."""
    hub, manager, it = prepare(mock_hub, monkeypatch)
    await run(hub, it, 5_180.0)
    assert not hub.broker.sell.called
    assert it.ex_adj == {"ex_date": "2026-12-10", "factor": 2.0, "qty": 94}
    p = hub.manual_trades.payload(CODE)
    assert p["exits"]["stop"]["level"] == pytest.approx(5_295 * 0.85)
    assert p["exits"]["take_profit"]["level"] == pytest.approx(5_295 * 1.10)
    assert p["ex_adjust"]["avg"] == pytest.approx(5_295)
    assert any("권리락" in t and "÷2" in t for t in manager.logs())
    await run(hub, it, 4_490.0)                      # 보정 손절선(4,500.75) 아래
    hub.broker.sell.assert_called_once_with(CODE, 94)


async def test_before_ex_date_uses_account_average(mock_hub, monkeypatch):
    hub, _, it = prepare(mock_hub, monkeypatch, today="2026-12-09")
    await run(hub, it, 8_900.0)
    hub.broker.sell.assert_called_once_with(CODE, 94)
    assert it.ex_adj is None


async def test_take_profit_half_then_rest_on_adjusted_average(mock_hub, monkeypatch):
    hub, _, it = prepare(mock_hub, monkeypatch)
    await run(hub, it, 5_800.0)
    assert not hub.broker.sell.called
    await run(hub, it, 5_830.0)                      # 5,295 × 1.1 = 5,824.5
    hub.broker.sell.assert_called_once_with(CODE, 47)
    assert it.tp_stage == 1
    hub.broker.position.return_value = Position(code=CODE, quantity=47, avg_price=10_590.0)
    await run(hub, it, 6_300.0)
    assert it.ex_adj["qty"] == 47, "판 만큼 줄인다"
    assert hub.broker.sell.call_count == 1
    await run(hub, it, 6_360.0)                      # 5,295 × 1.2 = 6,354
    assert hub.broker.sell.call_args.args == (CODE, 47)
    assert hub.broker.sell.call_count == 2


async def test_price_lines_and_trailing_state_divided_once(mock_hub, monkeypatch):
    hub, _, it = prepare(mock_hub, monkeypatch,
                         stop={"enabled": True, "mode": "price", "price": 9_000},
                         take_profit={"enabled": True, "mode": "price", "price": 12_000})
    await run(hub, it, 5_000.0)
    assert it.stop.price == 4_500 and it.take_profit.price == 6_000
    await run(hub, it, 5_000.0)
    assert it.stop.price == 4_500, "한 번만 나눈다"
    assert not hub.broker.sell.called


async def test_trailing_stage_converted(mock_hub, monkeypatch):
    hub, _, it = prepare(mock_hub, monkeypatch,
                         take_profit={"enabled": True, "mode": "pct", "pct": 10, "partial": True})
    it.tp_stage, it.tp_level, it.peak = 1, 11_650.0, 12_000.0
    await run(hub, it, 5_900.0)                      # 고점 6,000 −5% = 5,700 위
    assert it.tp_level == pytest.approx(5_825) and it.peak == pytest.approx(6_000)
    assert not hub.broker.sell.called


async def test_new_shares_or_listing_date_use_account_average(mock_hub, monkeypatch):
    hub, _, it = prepare(mock_hub, monkeypatch)
    await run(hub, it, 5_200.0)
    # 신주 입고: 188주, 계좌 평단이 스스로 5,295로 맞춰진다 — 다시 나누지 않는다.
    hub.broker.position.return_value = Position(code=CODE, quantity=188, avg_price=5_295.0)
    assert hub.manual_trades.basis_avg(it, hub.broker.position()) == pytest.approx(5_295)
    await run(hub, it, 5_400.0)
    assert not hub.broker.sell.called, "평단을 또 나누면 익절이 잘못 발동"
    # 상장일부터는 수량과 무관하게 계좌 평단
    hub.broker.position.return_value = Position(code=CODE, quantity=94, avg_price=5_295.0)
    monkeypatch.setattr(hub.manual_trades, "_today", lambda: "2026-12-30")
    assert hub.manual_trades.basis_avg(it, hub.broker.position()) == pytest.approx(5_295)


async def test_flat_on_ex_date_then_shares_arrive_not_adjusted(mock_hub, monkeypatch):
    """권리락일에 보유가 없으면(액트로처럼 이미 판 경우) 나중에 들어온 신주는 보정하지 않는다."""
    hub, _, it = prepare(mock_hub, monkeypatch, qty=0)
    hub.broker.position.return_value = Position(code=CODE, quantity=0)
    await run(hub, it, 5_200.0)
    assert it.ex_adj["qty"] == 0
    hub.broker.position.return_value = Position(code=CODE, quantity=94, avg_price=5_295.0)
    assert hub.manual_trades.basis_avg(it, hub.broker.position()) == pytest.approx(5_295)


async def test_ex_adj_survives_restart(mock_hub, monkeypatch):
    hub, _, it = prepare(mock_hub, monkeypatch)
    it.ex_adj = {"ex_date": "2026-12-10", "factor": 2.0, "qty": 94}
    mt = hub.manual_trades
    entry = {"code": CODE, "name": "액트로", "stop": it.stop.to_dict(),
             "take_profit": it.take_profit.to_dict(), "ex_adj": it.ex_adj}
    await mt._stop_loop(it)
    mt.items.clear()
    mt.restore([entry])
    assert mt.items[CODE].ex_adj == {"ex_date": "2026-12-10", "factor": 2.0, "qty": 94}
    await mt._stop_loop(mt.items[CODE])


async def test_line_saved_after_ex_date_is_not_divided(mock_hub, monkeypatch):
    """액트로 12-28: 보정된 차트를 보고 그은 4,300원은 그대로 — 2,150원이 되면 손절이 작동하지 않는다."""
    hub, _, it = prepare(mock_hub, monkeypatch, today="2026-12-28", qty=0,
                         stop={"enabled": False, "mode": "price", "price": 8_910})
    mt = hub.manual_trades
    mt.set_exits(CODE, {"enabled": True, "mode": "price", "price": 4_300}, {"enabled": False})
    await run(hub, it, 4_585.0)
    assert it.stop.price == 4_300 and it.ex_adj["qty"] == 0
    monkeypatch.setattr(mt, "_today", lambda: "2026-12-30")    # 신주 상장
    hub.broker.position.return_value = Position(code=CODE, quantity=94, avg_price=5_295.0)
    await run(hub, it, 4_310.0)
    assert not hub.broker.sell.called
    await run(hub, it, 4_290.0)
    hub.broker.sell.assert_called_once_with(CODE, 94)


async def test_unchanged_old_line_resaved_after_ex_date_is_divided_once(mock_hub, monkeypatch):
    """권리락 전 라인(8,910)을 고치지 않고 켜면 4,455로 바꿔 저장하고, 뒤이은 판정이 또 나누지 않는다."""
    hub, _, it = prepare(mock_hub, monkeypatch, today="2026-12-10",
                         stop={"enabled": False, "mode": "price", "price": 8_910})
    hub.manual_trades.set_exits(CODE, {"enabled": True, "mode": "price", "price": 8_910},
                                {"enabled": True, "mode": "price", "price": 6_500})
    assert it.stop.price == 4_455 and it.take_profit.price == 6_500
    await run(hub, it, 5_000.0)
    assert it.stop.price == 4_455 and it.take_profit.price == 6_500
    assert not hub.broker.sell.called


async def test_shares_bought_after_ex_date_use_account_average(mock_hub, monkeypatch):
    """권리락 뒤에 새로 산 수량은 평단이 이미 권리락 후 가격 — 나누면 익절이 곧바로 잘못 나간다."""
    from datetime import datetime, timezone
    hub, _, it = prepare(mock_hub, monkeypatch, today="2026-12-14", qty=100)
    hub.broker.position.return_value = Position(code=CODE, quantity=100, avg_price=5_000.0)
    row = {"code": CODE, "side": "buy", "qty": 100, "price": 5_000.0,
           "time": int(datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc).timestamp())}
    monkeypatch.setattr(hub.trade_history, "for_code", lambda code: [row])
    await run(hub, it, 5_010.0)
    assert not hub.broker.sell.called and it.ex_adj["qty"] == 0
    assert hub.manual_trades.basis_avg(it, hub.broker.position()) == 5_000


async def test_exits_day_survives_restart(mock_hub, monkeypatch):
    hub, _, it = prepare(mock_hub, monkeypatch)
    mt = hub.manual_trades
    mt.persist()
    entry = next(e for e in mt.load_saved() if e["code"] == CODE)
    await mt._stop_loop(it)
    mt.items.clear()
    mt.restore([entry])
    assert mt.items[CODE].exits_day == "2026-11-25"
    await mt._stop_loop(mt.items[CODE])
