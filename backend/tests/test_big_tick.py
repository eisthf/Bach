"""큰 체결 틱 관찰기(big_tick) — 묶음 합산·기준 배율·자기 체결 표시·단일가 제외·kiwoom 부호 파싱."""
from __future__ import annotations

import json
from datetime import datetime

from app.big_tick import BigTickObserver, MIN_SAMPLES
from app.models import Tick
from app.providers.kiwoom import _trade_side

WALL = datetime(2026, 12, 14, 10, 0, 0)


def _tick(price=10_000, volume=10, side=1):
    return Tick(code="000001", price=price, high=price, low=price, open=price,
                volume=volume, side=side, amount=5e9)


def _obs(tmp_path, live=False):
    return BigTickObserver("t", live=live, directory=tmp_path, enabled=True,
                           ratio=10, min_amount=1_000_000)


def _warm(obs, t0=0.0, n=MIN_SAMPLES + 5):
    """2초 간격 작은 체결(10주×1만원=10만원)로 기준 표본을 채운다."""
    for i in range(n):
        obs.observe("000001", _tick(side=1 if i % 2 else -1), lambda: {"list": "zone"},
                    now=t0 + i * 2, wall=WALL)
    return t0 + n * 2


def _records(tmp_path):
    out = []
    for p in tmp_path.glob("*.jsonl"):
        out += [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()]
    return out


def test_burst_within_one_second_is_summed_and_recorded(tmp_path):
    obs = _obs(tmp_path)
    t = _warm(obs)
    # 1초 안의 매수 체결 3개(합 300주×1만원=300만원, 기준 10만원의 30배)
    for dt, vol in ((0.0, 100), (0.3, 100), (0.6, 100)):
        obs.observe("000001", _tick(volume=vol), lambda: {"list": "zone", "in_zone": True},
                    now=t + dt, wall=WALL)
    obs.flush(now=t + 20)
    recs = _records(tmp_path)
    assert len(recs) == 1
    r = recs[0]
    assert r["side"] == "buy" and r["qty"] == 300 and r["ticks"] == 3
    assert r["amount"] == 3_000_000 and r["ratio"] == 30.0
    assert r["list"] == "zone" and r["in_zone"] is True and r["own_qty"] == 0


def test_small_burst_or_few_samples_not_recorded(tmp_path):
    obs = _obs(tmp_path)
    # 표본 부족: 바로 큰 체결
    obs.observe("000001", _tick(volume=1000), lambda: {}, now=0, wall=WALL)
    obs.flush(now=100)
    assert _records(tmp_path) == []
    t = _warm(obs, t0=200)
    obs.observe("000001", _tick(volume=50), lambda: {}, now=t, wall=WALL)  # 5배 — 기준 미달
    obs.flush(now=t + 20)
    assert _records(tmp_path) == []


def test_own_fill_is_marked_even_if_notice_comes_late(tmp_path):
    obs = _obs(tmp_path)
    t = _warm(obs)
    obs.observe("000001", _tick(volume=500), lambda: {}, now=t, wall=WALL)
    obs.flush(now=t + 2)          # 아직 기록 대기(FLUSH_DELAY)
    assert _records(tmp_path) == []
    obs.note_fill({"code": "000001", "side": "buy", "qty": 400, "price": 10_000}, now=t + 2)
    obs.flush(now=t + 20)
    r = _records(tmp_path)[0]
    assert r["own_qty"] == 400 and r["own_amount"] == 4_000_000


def test_live_skips_auction_times(tmp_path):
    obs = _obs(tmp_path, live=True)
    auction = datetime(2026, 12, 14, 15, 25, 0)
    for i in range(MIN_SAMPLES + 5):
        obs.observe("000001", _tick(), lambda: {}, now=i * 2, wall=auction)
    obs.observe("000001", _tick(volume=5000), lambda: {}, now=200, wall=auction)
    obs.flush(now=300)
    assert _records(tmp_path) == []


def test_kiwoom_trade_side_sign():
    assert _trade_side("+120") == 1
    assert _trade_side("-35") == -1
    assert _trade_side("120") == 0
    assert _trade_side(None) == 0


async def test_candle_and_manual_loops_feed_observer(mock_hub):
    hub, _, clock = mock_hub
    seen = []
    hub.big_ticks.observe = lambda code, tick, ctx, **kw: seen.append(ctx())
    clock.open()
    tick = _tick()
    from app.manual_trade import ManualItem
    it = ManualItem(code="000001", name="테스트", origin="added")
    # 수동 매매 루프와 같은 호출 형태로 맥락이 만들어지는지
    hub.manual_trades.items[it.code] = it

    async def one_tick(code):
        yield tick

    hub.data.stream_ticks = one_tick
    await hub.manual_trades._tick_loop(it)
    assert seen and seen[0]["list"] == "manual" and seen[0]["origin"] == "added"
