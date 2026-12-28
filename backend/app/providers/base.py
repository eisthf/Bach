"""데이터 제공자 / 브로커 추상 인터페이스.

mock 과 kiwoom(live) 구현이 동일한 계약을 따르게 한다.
"""
from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from typing import AsyncIterator, Callable, List

from ..models import Bar, OrderResult, Tick


# 지원 봉 간격. 일봉은 기존 정수형 API와의 호환을 위해 1440분으로 표현한다.
VALID_INTERVALS = (3, 5, 10, 30, 60, 1440)
DAY_INTERVAL = 1440


class DataProvider(ABC):
    """시세/봉 데이터 소스."""

    def record_trade(self, code, side, qty, price, **details):
        history = getattr(self, "trade_history", None)
        if history is not None:
            try:
                history.record({"code": code, "side": side, "qty": qty, "price": price, **details})
            except Exception:
                # 차트 표시 기능의 실패를 주문 실패로 오인해 재전송하지 않도록 격리한다.
                import logging
                logging.getLogger(__name__).exception("차트 체결 기록 실패")

    def set_account(self, account: str) -> None:
        """계좌 식별자를 진단 로그에 연결한다."""

    def start(self) -> None:
        """필요한 연결·인증 유지 작업을 시작한다."""

    async def close(self) -> None:
        """연결과 백그라운드 작업을 정리한다."""

    def connection_status(self) -> dict:
        return {"auth": "demo", "rest": "demo", "stream": "demo"}

    @abstractmethod
    def get_bars(self, code: str, interval: int, lookback_extra: int = 60) -> List[Bar]:
        """당일 봉 + 이전 ``lookback_extra``개 봉(SMA 계산용)을 시간순으로 반환.

        interval: 분 단위(3/5/10/30/60), 일봉은 1440.
        """

    @abstractmethod
    async def stream_ticks(self, code: str) -> AsyncIterator[Tick]:
        """해당 종목의 실시간 틱을 비동기로 yield."""

    @abstractmethod
    def last_tick(self, code: str) -> Tick | None:
        """가장 최근 틱(없으면 None). 주문 체결가 산정 등에 사용."""

    # -- 자동매매 엔진 셋업용 X/Z (선택적; 없으면 봉에서 추정) --------------
    def prev_close(self, code: str) -> float | None:
        """전일 종가(X). 제공 못 하면 None → 호출측이 봉으로 추정."""
        return None

    def day_open(self, code: str) -> float | None:
        """당일 시가(Z). 제공 못 하면 None → 호출측이 봉/틱으로 추정."""
        return None

    async def wait_day_open(self, code: str, timeout: float) -> None:
        """당일 시가(Z)가 확보되거나 ``timeout``초가 지날 때까지 대기.

        시가 이벤트를 알릴 수 없는 소스는 단순 대기한다(= 기존 폴링 간격).
        """
        await asyncio.sleep(timeout)

    def open_diagnostics(self, code: str) -> dict:
        """시가 검증 진단(장 시작 직후 수신·탈락 틱 집계). 미지원이면 빈 dict."""
        return {}

    def price_limits(self, code: str) -> dict | None:
        """당일 공식 가격제한 ``{"base", "upper", "lower"}``(기준가·상한가·하한가).

        제공 못 하면 None → 호출측이 전일 종가로 근사한다.
        """
        return None

    def trading_status(self, code: str) -> dict | None:
        """당일 매매 방식 ``{"audit", "warning", "single_price"}``. ``single_price``는 정규장에도 30분마다
        한 번만 체결되는 단일가 매매의 사유(단기과열종목·관리종목·정리매매·거래정지), 연속 매매면 "".

        제공 못 하면 None → 호출측은 연속 매매로 보고 진행한다.
        """
        return None

    def auction_quote(self, code: str) -> dict | None:
        """단일가 매수 판단용 ``{"base", "upper", "price", "expected", "expected_qty"}``.

        expected = 예상체결가(단일가 접수 중에만 의미, 없으면 0). 캐시 없이 조회한다.
        제공 못 하면 None.
        """
        return None

    def auction_expected(self, code: str) -> float | None:
        """장 시작 단일가 예상체결가(실시간 값). 지금 믿을 만한 값이 없으면 None — 호출측이
        ``auction_quote`` 의 ``expected`` 로 대신한다."""
        return None

    def expected_probe(self, code: str) -> dict | None:
        """확인용: 예상체결가를 줄 수 있는 다른 경로(키움 ka10007·ka10095·실시간 0H)의 원문.

        주문 판단에는 쓰지 않는다 — 어느 경로가 장전 예상체결가를 주는지 로그로 가리는 용도. 없으면 None.
        """
        return None

    def integrated_code(self, code: str) -> str:
        """KRX+NXT 통합 시세(프리·애프터마켓 포함) 조회용 종목코드. 없으면 그대로."""
        return code

    def stock_name(self, code: str) -> str | None:
        """종목명. 제공 못 하면 None → 호출측이 코드로 대체."""
        return None

    def current_upper_limits(self, krx_only: bool = False) -> list[dict] | None:
        """당일 상한가 스냅샷. 미지원/조회 실패는 None, 정상 무종목은 빈 목록.

        기본은 KRX+NXT 통합 현재가(시간외 포함), ``krx_only``면 KRX만.
        """
        return None

    def last_price(self, code: str) -> float | None:
        """시간외까지 포함한 마지막 거래 가격. 모르면 None."""
        tick = self.last_tick(code)
        return tick.price if tick else None

    def current_big_candles(self, min_amount_krw: int) -> dict | None:
        """당일 거래대금 ≥ 기준 양봉(현재가 > 시가) 스냅샷.

        ``{"scanned": int, "stocks": [dict]}``. 미지원/조회 실패는 None.
        """
        return None


class Broker(ABC):
    """주문 실행 + 포지션 관리."""

    @abstractmethod
    def buy(self, code: str, amount_krw: int) -> OrderResult:
        """금액 기준 매수(현재가로 수량 환산)."""

    def buy_limit(self, code: str, qty: int, price: float, ioc: bool = False) -> OrderResult:
        """수량·가격 지정가 매수. 미지원 브로커는 주문하지 않는다.

        ``ioc``: 그 자리에서 지정가 이하로 살 수 있는 만큼만 사고 잔량은 바로 취소한다.
        주문이 접수되면 한 주도 못 사도 ``ok`` 다(체결 수량은 체결 통지로 안다)."""
        return OrderResult(ok=False, code=code, side="buy", filled_qty=0,
                           price=price, message="지정가 주문 미지원")

    def buy_ask3(self, code: str, amount_krw: int, ioc: bool = False) -> OrderResult:
        """매도 3호가 지정가 매수(``ioc``: 잔량 즉시 취소). 미지원 브로커는 주문하지 않는다."""
        return OrderResult(ok=False, code=code, side="buy", filled_qty=0,
                           price=0, message="매도 3호가 주문 미지원")

    def cancel_order(self, code: str, order_no: str) -> OrderResult:
        """주문의 미체결 잔량 전부 취소. 잔량이 없거나(전량 체결) 미지원이면 ok=False."""
        return OrderResult(ok=False, code=code, side="buy", filled_qty=0, price=0,
                           order_no=order_no, message="취소 주문 미지원")

    @abstractmethod
    def sell(self, code: str, qty: int) -> OrderResult:
        """수량 기준 매도."""

    @abstractmethod
    def position(self, code: str):
        """해당 종목 포지션(models.Position) 반환."""

    @abstractmethod
    def all_positions(self) -> list:
        """전체 포지션 목록."""

    def invalidate(self) -> None:
        """포지션 캐시 무효화(다음 조회 시 강제 갱신). 캐시 없으면 no-op."""

    def account_summary(self) -> dict | None:
        """계좌 요약(예수금/주문가능금액/평가금액 등). 제공 못 하면 None."""
        return None

    def unfilled_orders(self) -> dict:
        """종목코드별 미체결 주문 목록 {code: [order, ...]}. 제공 못 하면 {}."""
        return {}

    def order_history(self, day: str) -> list:
        """그날(YYYYMMDD) 계좌 주문의 체결 내역. 주문 단위 dict 리스트(주문순).

        dict: code, side("buy"/"sell"), qty(그 주문의 누적 체결 수량), price(체결 단가),
        order_no, time(주문 시각 "HH:MM:SS"), channel(주문 경로, Bach 주문은 "REST API").
        서버가 꺼져 있던 동안의 체결로 체결 기록을 채우는 데 쓴다. 제공 못 하면 [] —
        조회 실패는 예외로 알린다(빈 거래일과 구분).
        """
        return []
