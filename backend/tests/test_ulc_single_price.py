"""단일가 매매 종목(단기과열종목·관리종목 등 — 정규장에도 30분마다 한 번 체결)은 [상한가 매매]에서 SKIP.

2026-12-15 한국전자인증(041460): 단기과열로 30분 단일가 매매 중 09:30 2차 IOC 지정가가 거부됐다.
"""
import asyncio

import pytest

from app.models import OrderResult, TradeState
from app.providers.kiwoom_api import single_price_reason
from app.strategy.ulc import Phase, UlcEngine
from conftest import plain_config
from test_hub_start_auto import FakeData, _arm
from test_ulc_auction_first_leg import _monitor, _stub

SHORT_HEAT = {"audit": "단기과열", "warning": "3", "single_price": "단기과열종목"}


@pytest.mark.parametrize("info, want", [
    ({"auditInfo": "정상", "orderWarning": "0"}, ""),
    ({"auditInfo": "투자경고", "orderWarning": "5"}, ""),      # 투자경고·투자주의는 연속 매매
    ({"auditInfo": "투자주의", "orderWarning": "0"}, ""),
    ({"auditInfo": "단기과열", "orderWarning": "0"}, "단기과열종목"),
    ({"auditInfo": "정상", "orderWarning": "3"}, "단기과열종목"),
    ({"auditInfo": "관리종목", "orderWarning": "0"}, "관리종목"),
    ({"auditInfo": "정상", "orderWarning": "2"}, "정리매매"),
    ({"auditInfo": "거래정지", "orderWarning": "0"}, "거래정지"),
])
def test_single_price_reason(info, want):
    assert single_price_reason(info) == want


def test_engine_skips_single_price_stock():
    logs = []
    eng = UlcEngine(code="041460", config=plain_config(), x=6_150.0, z=6_000.0, log=logs.append,
                    single_price="단기과열종목")
    eng.setup()
    assert eng.phase == Phase.SKIPPED and not eng.legs
    assert any("단일가 매매 종목(단기과열종목)" in m for m in logs)


class StatusData(FakeData):
    def __init__(self, status, **kw):
        super().__init__(bars=[], **kw)
        self.status = status
        self.status_calls = 0

    def trading_status(self, code):
        self.status_calls += 1
        if isinstance(self.status, Exception):
            raise self.status
        return self.status


async def _open(hub, clock, data):
    hub.data = data
    stock = _arm(hub, clock, "041460")
    await hub.apply_market_open()
    await asyncio.gather(*(s.setup_task for s in hub.stocks.values() if s.setup_task))
    return stock


async def test_start_auto_skips_single_price_stock(mock_hub):
    hub, mgr, clock = mock_hub
    stock = await _open(hub, clock, StatusData(SHORT_HEAT, x=6_150.0, z=6_150.0))
    assert stock.engine is not None and stock.engine.phase == Phase.SKIPPED
    logs = mgr.logs()
    assert any("단일가 매매(단기과열종목)" in t for t in logs), "감리구분을 로그에 남긴다"
    assert any("SKIP: 단일가 매매 종목" in t for t in logs)


@pytest.mark.parametrize("status", [{"audit": "정상", "warning": "0", "single_price": ""}, None,
                                    RuntimeError("ka10100 실패")])
async def test_continuous_or_unknown_status_trades_normally(mock_hub, status):
    hub, mgr, clock = mock_hub
    stock = await _open(hub, clock, StatusData(status, x=6_150.0, z=6_150.0))
    assert stock.engine is not None and stock.engine.phase != Phase.SKIPPED
    if isinstance(status, Exception):
        assert any("감리구분) 조회 실패" in t for t in mgr.logs())


async def test_auction_first_leg_not_sent_for_single_price_stock(mock_hub):
    hub, mgr, clock = mock_hub
    stock = _monitor(hub)
    orders, _ = _stub(hub, expected=10_200.0)
    hub.data.trading_status = lambda code: SHORT_HEAT
    await hub._auction_order(stock)
    assert orders == [] and stock.auction["status"] == "skipped"
    assert any("단일가 매매 종목(단기과열종목)" in t for t in mgr.logs())
