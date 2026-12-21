"""수동 매매 목록의 자동 손절·익절(평단 대비 % / 가격 라인) 검증."""
import json
from unittest.mock import Mock

import pytest

from app.models import OrderResult, Position, Tick


def tick(price: float) -> Tick:
    return Tick(code="005930", price=price, high=price, low=price, open=10_000.0)


def prepare(mock_hub, stop=None, take_profit=None):
    """평단 10,000원·10주 보유. stop/take_profit = {enabled, mode, pct, price}."""
    hub, manager, clock = mock_hub
    hub.manual_trades.add("005930", "삼성전자")
    hub.broker.position = Mock(return_value=Position(
        code="005930", quantity=10, avg_price=10_000.0, current_price=9_500.0,
    ))
    hub.manual_trades.set_exits("005930", stop, take_profit)
    it = hub.manual_trades.items["005930"]
    clock.open()
    hub.broker.sell = Mock(return_value=OrderResult(
        ok=True, code="005930", side="sell", filled_qty=10, price=9_500.0, order_no="1",
        message="주문 접수"))
    return hub, manager, it


async def run(hub, it, price):
    it.exit_checked_at = 0.0          # 1초 간격 제한을 건너뛴다
    await hub.manual_trades._run_exits(it, tick(price))


async def test_disabled_exits_do_not_query_position(mock_hub):
    hub, _, it = prepare(mock_hub)
    hub.broker.position.reset_mock()
    await run(hub, it, 1.0)
    hub.broker.position.assert_not_called()


async def test_stop_pct_uses_average_price_and_sells_all_once(mock_hub):
    hub, manager, it = prepare(mock_hub, stop={"enabled": True, "mode": "pct", "pct": 5},
                               take_profit={"enabled": True, "mode": "pct", "pct": 10})
    await run(hub, it, 9_501.0)
    assert not hub.broker.sell.called
    await run(hub, it, 9_500.0)                      # 평단 −5% 와 같으면 발동(이하)
    await run(hub, it, 9_400.0)
    hub.broker.sell.assert_called_once_with("005930", 10)
    assert it.exit_triggered
    assert not it.stop.enabled and not it.take_profit.enabled, "주문을 보내면 둘 다 꺼진다"
    assert any("자동 손절: 10주" in text for text in manager.logs())


async def test_stop_line_is_strictly_below(mock_hub):
    hub, _, it = prepare(mock_hub, stop={"enabled": True, "mode": "price", "price": 9_000})
    await run(hub, it, 9_000.0)                      # 라인과 같으면 아직(미만일 때만)
    assert not hub.broker.sell.called
    await run(hub, it, 8_990.0)
    hub.broker.sell.assert_called_once_with("005930", 10)


@pytest.mark.parametrize("rule, below, at", [
    ({"enabled": True, "mode": "pct", "pct": 10}, 10_999.0, 11_000.0),
    ({"enabled": True, "mode": "price", "price": 12_000}, 11_999.0, 12_000.0),
])
async def test_take_profit_at_or_above(mock_hub, rule, below, at):
    hub, manager, it = prepare(mock_hub, take_profit=rule)
    await run(hub, it, below)
    assert not hub.broker.sell.called
    await run(hub, it, at)
    hub.broker.sell.assert_called_once_with("005930", 10)
    assert any("자동 익절: 10주" in text for text in manager.logs())


async def test_pct_line_follows_account_average(mock_hub):
    """비율 방식은 계좌 평단 기준이라 추가 매수로 평단이 바뀌면 발동 가격도 바뀐다."""
    hub, _, it = prepare(mock_hub, stop={"enabled": True, "mode": "pct", "pct": 5})
    hub.broker.position.return_value = Position(code="005930", quantity=20, avg_price=9_000.0)
    await run(hub, it, 9_400.0)                      # 옛 평단 기준이면 발동, 새 평단(8,550)으론 아님
    assert not hub.broker.sell.called
    assert hub.manual_trades.payload("005930")["exits"]["stop"]["level"] == pytest.approx(8_550)


async def test_failed_order_is_retried(mock_hub):
    hub, manager, it = prepare(mock_hub, stop={"enabled": True, "mode": "pct", "pct": 5})
    hub.broker.sell = Mock(return_value=OrderResult(
        ok=False, code="005930", side="sell", filled_qty=0, price=0.0, message="주문 실패"))
    await run(hub, it, 9_500.0)
    assert not it.exit_triggered and it.stop.enabled
    assert any("다음 틱에 재시도" in text for text in manager.logs())
    await run(hub, it, 9_400.0)
    assert hub.broker.sell.call_count == 2


async def test_sell_exception_releases_order_lock(mock_hub):
    hub, manager, it = prepare(mock_hub, stop={"enabled": True, "mode": "pct", "pct": 5})
    hub.broker.sell = Mock(side_effect=RuntimeError("broker unavailable"))
    await run(hub, it, 9_500.0)
    assert not it.exit_triggered and it.stop.enabled
    assert any("주문 오류" in text for text in manager.logs())


async def test_no_orders_outside_session_or_without_holding(mock_hub):
    hub, _, it = prepare(mock_hub, stop={"enabled": True, "mode": "price", "price": 9_000})
    hub.clock.reset()
    await run(hub, it, 8_000.0)
    hub.clock.open()
    hub.broker.position.return_value = Position(code="005930")
    await run(hub, it, 8_000.0)
    assert not hub.broker.sell.called


@pytest.mark.parametrize("stop, take_profit, message", [
    ({"enabled": True, "mode": "price", "price": 12_000}, {"enabled": True, "mode": "price", "price": 11_000},
     "낮아야"),
    ({"enabled": True, "mode": "price", "price": 0}, None, "라인 가격"),
    ({"enabled": True, "mode": "pct", "pct": 100}, None, "비율"),
    ({"enabled": True, "mode": "line"}, None, "방식"),
    # 평단 10,000: 손절 라인 11,000 ≥ 익절(+5% = 10,500)
    ({"enabled": True, "mode": "price", "price": 11_000}, {"enabled": True, "mode": "pct", "pct": 5}, "낮아야"),
])
async def test_invalid_settings_rejected(mock_hub, stop, take_profit, message):
    hub, _, _ = mock_hub
    hub.manual_trades.add("005930")
    hub.broker.position = Mock(return_value=Position(code="005930", quantity=1, avg_price=10_000.0))
    with pytest.raises(ValueError, match=message):
        hub.manual_trades.set_exits("005930", stop, take_profit)


async def test_persist_round_trip_and_legacy(mock_hub, tmp_path):
    hub, _, _ = mock_hub
    m = hub.manual_trades
    m._path = tmp_path / "x.manual.json"
    m.add("005930", "삼성전자")
    m.set_exits("005930", {"enabled": True, "mode": "price", "price": 9_000},
                {"enabled": True, "mode": "pct", "pct": 12})
    saved = json.loads(m._path.read_text(encoding="utf-8"))["items"]
    # 이전 형식(평단 대비 손절만) 항목도 읽는다.
    saved.append({"code": "000660", "name": "SK하이닉스", "stop_enabled": True, "stop_pct": 3})
    m.items.clear()
    m.restore(saved)
    a, b = m.items["005930"], m.items["000660"]
    assert (a.stop.mode, a.stop.price, a.take_profit.pct) == ("price", 9_000, 12)
    assert (b.stop.enabled, b.stop.mode, b.stop.pct, b.take_profit.enabled) == (True, "pct", 3, False)
    for it in m.items.values():
        it.task.cancel()


async def test_partial_take_profit_then_trailing(mock_hub):
    hub, manager, it = prepare(mock_hub, None, {"enabled": True, "mode": "pct", "pct": 10,
                                                "partial": True, "trail_pct": 5})
    hub.broker.unfilled_orders = Mock(return_value={})
    await run(hub, it, 11_000)                       # 평단 +10% → 절반(5주)
    hub.broker.sell.assert_called_once_with("005930", 5)
    assert (it.tp_stage, it.tp_level, it.take_profit.enabled) == (1, 11_000.0, True)
    hub.broker.position.return_value = Position(code="005930", quantity=5, avg_price=10_000.0)
    await run(hub, it, 12_000)                       # 고점 12,000 → 트레일링 선 11,400
    assert hub.broker.sell.call_count == 1 and it.peak == 12_000
    await run(hub, it, 11_400)                       # 고점 −5% → 남은 전량
    assert hub.broker.sell.call_args.args == ("005930", 5)
    assert (it.tp_stage, it.take_profit.enabled, it.stop.enabled) == (0, False, False)


async def test_partial_take_profit_pullback_to_level(mock_hub):
    hub, manager, it = prepare(mock_hub, None, {"enabled": True, "mode": "pct", "pct": 10,
                                                "partial": True, "trail_pct": 20})
    # 절반 매도가 아직 미체결이면 그 수량은 빼고 판다
    hub.broker.unfilled_orders = Mock(return_value={"005930": [{"side": "sell", "unfilled": 5}]})
    await run(hub, it, 11_000)
    await run(hub, it, 11_500)
    await run(hub, it, 11_000)                       # 트레일링(9,200)보다 익절 기준 11,000이 먼저
    assert hub.broker.sell.call_args.args == ("005930", 5)
    assert it.tp_stage == 0


async def test_partial_with_one_share_sells_all(mock_hub):
    hub, manager, it = prepare(mock_hub, None, {"enabled": True, "mode": "pct", "pct": 10, "partial": True})
    hub.broker.position.return_value = Position(code="005930", quantity=1, avg_price=10_000.0)
    await run(hub, it, 11_000)
    hub.broker.sell.assert_called_once_with("005930", 1)
    assert it.tp_stage == 0 and not it.take_profit.enabled


async def test_partial_stage_persists(mock_hub, tmp_path):
    hub, manager, it = prepare(mock_hub, None, {"enabled": True, "mode": "pct", "pct": 10, "partial": True})
    hub.broker.unfilled_orders = Mock(return_value={})
    hub.manual_trades._path = tmp_path / "m.json"
    await run(hub, it, 11_000)
    saved = json.loads((tmp_path / "m.json").read_text(encoding="utf-8"))["items"][0]
    assert (saved["tp_stage"], saved["tp_level"], saved["take_profit"]["partial"]) == (1, 11_000.0, True)


FINAL_TP = {"enabled": True, "mode": "pct", "pct": 10, "partial": True, "final_pct": 20}
STOP15 = {"enabled": True, "mode": "pct", "pct": 15}


async def test_partial_then_final_target_sells_rest(mock_hub):
    """무상증자 기본: +10% 절반 → 나머지는 +20%에서 전량(트레일링·되밀림 매도 없음)."""
    hub, manager, it = prepare(mock_hub, STOP15, FINAL_TP)
    hub.broker.unfilled_orders = Mock(return_value={})
    await run(hub, it, 11_000)                       # +10% → 절반
    hub.broker.sell.assert_called_once_with("005930", 5)
    assert it.tp_stage == 1
    hub.broker.position.return_value = Position(code="005930", quantity=5, avg_price=10_000.0)
    for p in (11_950, 11_000, 10_500, 11_900):       # 고점에서 밀려도, 10% 기준가로 돌아와도 안 판다
        await run(hub, it, p)
    assert hub.broker.sell.call_count == 1
    payload = hub.manual_trades.payload("005930")
    assert payload["trailing"]["final_level"] == 12_000.0
    await run(hub, it, 12_000)                       # +20% → 남은 전량
    assert hub.broker.sell.call_args.args == ("005930", 5)
    assert (it.tp_stage, it.take_profit.enabled, it.stop.enabled) == (0, False, False)


async def test_stop_still_applies_after_partial(mock_hub):
    """절반 매도 뒤 +20%에 못 가고 평단 −15% 이하면 나머지 손절."""
    hub, manager, it = prepare(mock_hub, STOP15, FINAL_TP)
    hub.broker.unfilled_orders = Mock(return_value={})
    await run(hub, it, 11_000)
    hub.broker.position.return_value = Position(code="005930", quantity=5, avg_price=10_000.0)
    await run(hub, it, 8_600)
    assert hub.broker.sell.call_count == 1
    await run(hub, it, 8_500)                        # 평단 −15%
    assert hub.broker.sell.call_args.args == ("005930", 5)
    assert not it.stop.enabled and not it.take_profit.enabled


async def test_stop_before_partial_sells_all(mock_hub):
    hub, manager, it = prepare(mock_hub, STOP15, FINAL_TP)
    await run(hub, it, 8_500)
    hub.broker.sell.assert_called_once_with("005930", 10)


async def test_final_pct_must_exceed_first_target(mock_hub):
    hub, manager, it = prepare(mock_hub)
    with pytest.raises(ValueError, match="나머지 익절"):
        hub.manual_trades.set_exits("005930", STOP15, {**FINAL_TP, "final_pct": 10})


# ------------------------------------------------- 절반 익절 뒤: +final% 또는 트레일링(바닥 본전) 함께
REST = {"enabled": True, "mode": "pct", "pct": 10, "partial": True, "final_pct": 20,
        "final_trail": True, "trail_pct": 10, "trail_floor": "avg"}


async def half_sold(mock_hub):
    hub, manager, it = prepare(mock_hub, take_profit=REST)
    hub.broker.unfilled_orders = Mock(return_value={})
    await run(hub, it, 11_000.0)
    hub.broker.sell.assert_called_once_with("005930", 5)
    hub.broker.position.return_value = Position(code="005930", quantity=5, avg_price=10_000.0)
    return hub, manager, it


async def test_rest_trailing_line_follows_peak(mock_hub):
    hub, manager, it = await half_sold(mock_hub)
    await run(hub, it, 11_500.0)                     # 고점 11,500 → 매도선 10,350
    await run(hub, it, 10_400.0)
    assert hub.broker.sell.call_count == 1, "+10% 아래로 내려와도 매도선 위면 버틴다"
    assert hub.manual_trades.payload("005930")["trailing"]["line"] == pytest.approx(10_350)
    await run(hub, it, 10_350.0)
    assert hub.broker.sell.call_args.args == ("005930", 5)
    assert any("트레일링 익절" in t for t in manager.logs())


async def test_rest_peak_is_saved_and_survives_restart(mock_hub):
    """부분 익절 뒤 오른 고점은 몇 초 간격으로 저장돼 재시작해도 매도선이 낮아지지 않는다."""
    hub, manager, it = await half_sold(mock_hub)
    mt = hub.manual_trades
    saved = []
    real_persist = mt.persist
    mt.persist = lambda: (real_persist(), saved.append(it.peak))[0]
    it.peak_saved_at = 0.0
    await run(hub, it, 11_500.0)
    assert saved[-1] == 11_500, "새 고점은 저장된다"
    await run(hub, it, 12_000.0 - 1)                 # 저장 간격(5초) 안의 새 고점은 아직 쓰지 않는다
    assert saved[-1] == 11_500 and it.peak == 11_999
    it.peak_saved_at -= mt.PEAK_SAVE_SEC
    await run(hub, it, 11_900.0)                     # 고점이 아닌 틱이라도 밀린 고점을 쓴다
    assert saved[-1] == 11_999
    await run(hub, it, 11_950.0)
    assert len(saved) == 2, "고점이 그대로면 다시 쓰지 않는다"

    # 재시작: 저장된 항목으로 복원하면 고점·매도선이 그대로다
    entry = next(e for e in json.loads(mt._path.read_text(encoding="utf-8"))["items"] if e["code"] == "005930")
    assert entry["peak"] == 11_999
    await mt._stop_loop(it)
    del mt.items["005930"]
    mt.restore([entry])
    again = mt.items["005930"]
    assert (again.tp_stage, again.peak, again.peak_saved) == (1, 11_999, 11_999)
    assert mt.payload("005930")["trailing"]["line"] == pytest.approx(11_999 * 0.9)
    await mt._stop_loop(again)


async def test_close_saves_peak_inside_save_interval(mock_hub):
    hub, manager, it = await half_sold(mock_hub)
    mt = hub.manual_trades
    it.peak_saved_at = 0.0
    await run(hub, it, 11_500.0)
    await run(hub, it, 11_800.0)                     # 간격 안이라 아직 안 씀
    assert it.peak_saved == 11_500
    await mt.close()
    assert it.peak_saved == 11_800
    entry = json.loads(mt._path.read_text(encoding="utf-8"))["items"][0]
    assert entry["peak"] == 11_800


async def test_rest_floor_is_breakeven(mock_hub):
    hub, manager, it = await half_sold(mock_hub)
    await run(hub, it, 10_050.0)                     # 고점 11,000 × 0.9 = 9,900 < 본전 10,000
    assert hub.broker.sell.call_count == 1
    await run(hub, it, 10_000.0)
    assert hub.broker.sell.call_count == 2
    assert any("본전 매도" in t for t in manager.logs())


async def test_rest_final_level_sells_before_trailing(mock_hub):
    hub, manager, it = await half_sold(mock_hub)
    await run(hub, it, 12_000.0)
    assert hub.broker.sell.call_args.args == ("005930", 5)
    assert any("나머지 익절" in t for t in manager.logs())


def test_rest_options_parse_round_trip():
    from app.manual_trade import ExitRule
    r = ExitRule.parse(REST, "take_profit", 10)
    assert ExitRule.parse(r.to_dict(), "take_profit", 10) == r
    assert (r.final_trail, r.trail_floor) == (True, "avg")
    with pytest.raises(ValueError):
        ExitRule.parse({**REST, "trail_floor": "x"}, "take_profit", 10)
    # 예전 저장값(새 필드 없음)은 지금과 같게: 트레일링 없음, 바닥 익절 기준가
    old = ExitRule.parse({k: v for k, v in REST.items() if k not in ("final_trail", "trail_floor")},
                         "take_profit", 10)
    assert (old.final_trail, old.trail_floor, old.trails()) == (False, "tp", False)
