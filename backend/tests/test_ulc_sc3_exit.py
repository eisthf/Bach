"""SC3 익절·손절 — 평단 +2% 익절(ulc_sc3_tp)·전량 익절(ulc_sc3_tp_all)·3차가 −3% 손절(ulc_sc3_sl_last).

2026-09~11 SC3 62건 백테스트: 절반 익절 + 고점 −2% 트레일링보다 익절가 전량 매도가 나았다.
"""
from app.models import Tick
from app.strategy.ulc import Phase, UlcEngine

from conftest import plain_config

X = 10_000
state = {"p": 0}


def make(z, **cfg):
    logs = []
    eng = UlcEngine(code="000001", x=X, z=z, log=logs.append,
                    config=plain_config(ulc_trailing=True, **cfg))
    eng.setup()
    return eng, logs


async def feed(eng, sells, *prices):
    async def buy(amount):
        return state["p"]

    async def sell(qty):
        sells.append((qty, state["p"]))
        return state["p"]

    for p in prices:
        state["p"] = p
        await eng.on_tick(Tick(code="000001", price=p, high=p, low=p, open=eng.z, time=1), buy, sell)


async def test_sc3_take_profit_sells_all_by_default():
    eng, _ = make(10_800)
    assert eng.scenario == 3 and eng.view()["take_profit_half"] is False
    sells = []
    await feed(eng, sells, 10_800, 11_000)                    # 1차 15주 → +1.9%: 아직
    assert sells == []
    await feed(eng, sells, 11_020)                             # SC3 익절 +2%(11,016) 넘김 → 전량
    assert sells == [(15, 11_020)] and eng.phase == Phase.DONE


async def test_sc3_tp_zero_falls_back_to_ulc_tp():
    eng, _ = make(10_800, ulc_sc3_tp=0)
    sells = []
    await feed(eng, sells, 10_800, 11_300)
    assert sells == []
    await feed(eng, sells, 11_400)
    assert sells == [(15, 11_400)]


async def test_sc3_option_off_keeps_half_and_trailing():
    eng, _ = make(10_800, ulc_sc3_tp_all=False)
    sells = []
    await feed(eng, sells, 10_800, 11_400)
    assert sells == [(7, 11_400)] and eng.phase == Phase.TRAILING


async def test_sc2_still_half_and_trailing():
    eng, _ = make(10_600)
    assert eng.scenario == 2 and eng.view()["take_profit_half"] is True
    sells = []
    await feed(eng, sells, 10_600, 11_200)                    # 1차 23주 → +5% 넘김
    assert sells == [(11, 11_200)] and eng.phase == Phase.TRAILING


async def test_sc3_last_leg_stop_and_full_take_profit_lines():
    eng, _ = make(10_800)
    t2, t3 = eng.legs[1].target, eng.legs[2].target
    sells = []
    await feed(eng, sells, 10_800, t2)
    # 3차 전에는 평단 기준(손절선은 꺼져 있고 익절은 SC3 +2%)
    assert eng._stop_line() == eng.avg_cost * 0.95 and eng._tp_line() == eng.avg_cost * 1.02
    await feed(eng, sells, t3)
    assert eng.all_filled and eng.phase == Phase.HOLDING
    assert eng._stop_line() == t3 * 0.97 and eng._tp_line() == eng.avg_cost * 1.02
    view = eng.view()
    assert view["stop"] == t3 * 0.97 and view["take_profit"] == eng.avg_cost * 1.02

    await feed(eng, sells, t3 * 0.98)                          # 평단 −5% 아래지만 3차가 −3% 위 → 보유
    assert sells == []
    held = eng.shares
    await feed(eng, sells, int(eng.avg_cost * 1.02) + 10)      # 3차 뒤 +2% → 전량(SC3 전량 익절)
    assert len(sells) == 1 and sells[0][0] == held and eng.phase == Phase.DONE


async def test_default_sc3_stop_is_last_leg_minus_3pct():
    eng, _ = make(10_800)
    t2, t3 = eng.legs[1].target, eng.legs[2].target
    await feed(eng, [], 10_800, t2, t3)
    assert eng.all_filled and eng._stop_line() == t3 * 0.97   # 평단 −5%(≈ 3차가 −0.1%)가 아니라


async def test_sc2_stop_still_uses_avg():
    eng, _ = make(10_600)
    await feed(eng, [], 10_600, eng.legs[1].target)
    assert eng.all_filled and eng._stop_line() == eng.avg_cost * 0.95


async def test_restore_migrates_old_saved_zero_stop(mock_hub):
    """cfb3c04 판 저장본의 0(그때 기본값)은 새 기본 3%로, 그 뒤 사람이 둔 0은 그대로."""
    hub, _, _ = mock_hub
    stock = hub.add_stock("005930", "")
    if stock.task:
        stock.task.cancel()
    old = {"ulc_sc3_sl_last": 0.0, "ulc_sc3_tp_full": 0.0, "ulc_sc3_tp": 0.02, "max_buy_amount": 700_000}
    hub._restore_config(stock, {"config": old})
    assert stock.config.ulc_sc3_sl_last == 0.03 and stock.config.max_buy_amount == 700_000
    assert "ulc_sc3_tp_full" not in stock.config.model_dump()

    hub._restore_config(stock, {"config": {"ulc_sc3_sl_last": 0.0, "max_buy_amount": 700_000}})
    assert stock.config.ulc_sc3_sl_last == 0.0
