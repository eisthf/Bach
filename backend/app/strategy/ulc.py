"""상한가 따라잡기(upper_limit_chase) 전략 엔진.

`/home/rblue/work/kiwoom/doc/상한가 전략 시각화.md`의 흐름을 구현.
AUTO_TRADING 상태의 종목에 대해 틱마다 ``on_tick``이 호출된다. 기본값은
틱마다 조건을 평가하고, ``use_3min_bar_timing``을 켜면 완성된 3분봉의 종가로
한 번만 평가한다.

흐름 요약:
  X = 전일 마지막 거래 가격(시간외 포함, 상한가), Z = 당일 시가
  상한가 도달 청산은 X가 아니라 실제 상한가(limit_up, 공식 기준가 기준)로 판단
  - 진입필터: 단일가 매매 종목(단기과열·관리종목 등) → SKIP, Z >= X*(1+w) → SKIP, X < 1000 → SKIP,
    하락시가 & !allow_lower_open → SKIP
  - 시나리오: SC1 [X,X*(1+p)) / SC2 [X*(1+p),X*(1+p1)) / SC3 [X*(1+p1),∞)
  - 분할매수: SC1/2 = 2분할, SC3 = 3분할. 2차 이후는 목표가 IOC 지정가 — 목표가보다
    비싸게 사지 않고, 실제로 다 체결돼야 그 차수가 끝난다(못 사면 다시 내려올 때 재주문).
    1차 매도 3호가도 IOC — 못 사면 그때 매도 3호가로 최대 3번, 그래도 못 사면 SKIP
  - 청산: 평단*(1+tp) 익절(1차 매수 직후부터), 평단*(1-sl) 손절(분할 완료
    후 활성), 트레일링(옵션)
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Awaitable, Callable, List, Optional

from ..market_clock import chart_epoch
from ..models import AutoConfig, Tick
from ..pricing import buy_trigger


class Phase(str, Enum):
    INIT = "INIT"            # 진입 판단 전
    SKIPPED = "SKIPPED"      # 진입필터 탈락
    ACCUMULATING = "ACCUMULATING"  # 분할매수 진행 중
    HOLDING = "HOLDING"      # 매수 완료, 청산 대기
    TRAILING = "TRAILING"    # 반익절 후 트레일링
    DONE = "DONE"            # 청산 완료


# 매매를 되짚을 때 필요한 청산 설정. 종목마다 다를 수 있어 자동매매 시작 로그와 주문 태그에 남긴다.
EXIT_KEYS = ("ulc_tp", "ulc_sl", "ulc_manual_on_stop", "ulc_stop_requires_below_prev_close",
             "ulc_trailing", "ulc_t", "ulc_g", "ulc_sc3_sl_last",
             "ulc_sc3_tp", "ulc_sc3_tp_all")


def exit_settings(config) -> dict:
    return {key: getattr(config, key) for key in EXIT_KEYS}


def describe_exit(s: dict) -> str:
    """청산 설정 한 줄: "손절 −3%(전일 종가 이하일 때만) · 익절 +5% · 트레일링 −2%·보장 +15%"."""
    def pct(v):
        return f"{v * 100:g}%"
    stop = f"손절 −{pct(s['ulc_sl'])}"
    if s.get("ulc_stop_requires_below_prev_close"):
        stop += "(전일 종가 이하일 때만)"
    if s.get("ulc_manual_on_stop"):
        stop += "(자동매도 없이 수동 인계)"
    if s.get("ulc_sc3_sl_last"):
        stop += f"(SC3는 3차가 −{pct(s['ulc_sc3_sl_last'])})"
    tp = f"익절 +{pct(s['ulc_tp'])}"
    if s.get("ulc_sc3_tp"):
        tp += f"(SC3 +{pct(s['ulc_sc3_tp'])})"
    parts = [stop, tp]
    if s.get("ulc_trailing"):
        trail = f"트레일링 −{pct(s['ulc_t'])}·보장 +{pct(s['ulc_g'])}"
        if s.get("ulc_sc3_tp_all"):
            trail += "(SC3는 전량 익절)"
        parts.append(trail)
    else:
        parts.append("트레일링 끔")
    return " · ".join(parts)


# 2차 이후 IOC 지정가 주문의 결과를 기다리는 시간. IOC 잔량은 거래소가 곧바로 취소하고
# 체결 통지(00)는 '체결'만 오므로, 이 시간이 지나도 다 못 샀으면 그만큼은 못 산 것으로 본다.
# 재주문 간격이기도 하다 — 09:00 직후 다른 종목의 1차 주문과 REST 게이트를 다투지 않게 넉넉히.
IOC_SETTLE_SEC = 5.0
# 1차 매도 3호가 IOC 를 한 주도 못 사고 재주문하는 최대 횟수(첫 주문 포함). 넘기면 그날 SKIP.
FIRST_IOC_TRIES = 3


@dataclass
class BuyLeg:
    target: float            # 매수 목표가
    amount: int              # 배정 금액(원)
    filled: bool = False     # 이 차수가 끝났다(더 사지 않는다)
    # 2차 이후는 목표가 IOC 지정가로 산다(2026-11-06 한진칼우: 2차 조건 X 이하 틱에 낸
    # 시장가가 0.5초 새 되튄 65,000에 체결돼 평단을 못 낮추고 손절만 켰다).
    # 체결은 주문번호로 이 차수에 모은다.
    bought: int = 0          # 이 차수로 체결된 수량
    spent: float = 0.0       # 그 체결 금액
    order_no: str = ""       # 결과를 기다리는 IOC 주문번호(빈 문자열이면 없음)
    ordered: int = 0         # 그 주문 수량
    sent_at: float = 0.0     # 그 주문 시각(UlcEngine.clock)
    tries: int = 0           # 낸 주문 수


@dataclass
class UlcEngine:
    """종목 1개의 ULC 매매 상태기.

    Broker 의존성을 직접 갖지 않고, 콜백(buy_fn/sell_fn)으로 주문을 위임한다.
    이렇게 하면 mock/live 양쪽에서 동일 엔진을 재사용할 수 있다.
    buy_fn(amount_krw) -> 체결가(없으면 0), sell_fn(qty) -> 체결가

    ⚠️ 두 콜백은 **awaitable** 이다. 실거래 주문은 블로킹 HTTP(+rate-limit
    대기)라, 호출측이 이를 스레드로 넘겨 이벤트 루프를 막지 않게 하기 위함이다.
    엔진의 판단 로직 자체는 루프 위에서 동기적으로 돌아 상태 경쟁이 없다.
    """
    code: str
    config: AutoConfig
    # 전일 '마지막 거래 가격'. 정규장 상한가 종목이면 상한가 종가와 같고, 시간외
    # (KRX·NXT)에서 상한가에 도달한 종목이면 시간외 마지막 가격이다(공식 기준가와
    # 다를 수 있다). 갭·시나리오·2차가·전일 종가 하회 손절의 기준.
    x: float
    z: float                 # 당일 시가
    log: Callable[[str], None]
    # 계좌 실보유 조회(awaitable) → (수량, 평단) 또는 None(조회 불가/미지원).
    # 주문 콜백이 돌려주는 체결가는 시장가 주문의 '직전 틱 가격'이라 실체결가가
    # 아니다. 이 콜백으로 평단·수량을 계좌 기준에 맞춰 보정한다.
    position_fn: Optional[Callable[[], Awaitable[Optional[tuple]]]] = None
    # 당일 실제 상한가(공식 기준가 × 1.3, 호가 단위 절사). '상한가 도달' 청산 기준.
    # 0이면 모름 → X*1.295로 근사한다(시간외 상한가 종목에서는 발동하지 않을 수 있다).
    limit_up: float = 0.0
    # 단일가 매매 사유(단기과열종목·관리종목 등 — 정규장에도 30분마다 한 번 체결). 있으면 진입하지 않는다:
    # 분할 매수·손절이 IOC·즉시 체결을 전제로 해 단일가에서는 거부되거나 30분 늦게 체결된다.
    single_price: str = ""

    phase: Phase = Phase.INIT
    scenario: int = 0
    legs: List[BuyLeg] = field(default_factory=list)
    avg_cost: float = 0.0
    shares: int = 0
    # 평단이 계좌로 확인됐는가. 매수 때마다 False 로 돌아가고, 계좌가 체결을
    # 반영해 수량이 일치하는 순간 True 가 된다(그 전까지 매 틱 재시도).
    _avg_synced: bool = False
    # 00(주문체결) 이벤트로 확인된 실체결 누적. 계좌 폴링(kt00018)보다 빠르고,
    # 이 엔진이 낸 주문만 반영하므로 기존 보유분이 섞이지 않는다.
    fill_qty: int = 0
    fill_avg: float = 0.0
    # 계좌 보정으로 줄였지만 아직 체결 확인이 안 된 수량. 지정가 분할 매수가
    # 미체결인 채 계좌를 보면 '부분체결'로 보고 수량을 줄이는데, 그 주문이
    # 나중에 체결되면 실체결(00)로 이만큼까지 되돌린다. 안 그러면 그 물량은
    # 엔진 밖에 남아 손절·익절에서 빠진다(2026-10-01 008970: 3차 218주 방치).
    _unconfirmed: int = 0
    trail_max: float = 0.0
    # 손절선 도달 시 자동매도를 생략하고 Hub에 수동 인계를 요청한 사유.
    # 빈 문자열이면 기존처럼 매도 후 종료한 것이다.
    manual_handoff_reason: str = ""
    # 전일 종가 조건 때문에 손절을 미룬 적이 있는가(로그를 한 번만 남기기 위함).
    _stop_deferred: bool = False
    # 3분봉 모드의 현재 봉. 다음 3분 구간의 첫 틱이 들어와야 직전 봉 종가가
    # 확정되므로, 마지막 틱을 보관했다가 그때 전략에 전달한다.
    _bar_bucket: Optional[int] = None
    _bar_close: Optional[Tick] = None
    decision_tick_received_ns: int = 0  # 3분봉 모드에서는 판단에 사용한 직전 봉 틱
    # 지금 내는 주문의 사유("1차"·"익절 절반"·"손절" 등). buy_fn/sell_fn 을 부르기 직전에 적어 두면
    # 호출측(Hub)이 주문번호에 붙여 체결 기록에 남긴다. 콜백 시그니처는 바꾸지 않는다.
    order_reason: str = ""
    # 지금 내는 매수의 IOC 지정가(2차 이후). 0이면 1차(시장가·매도 3호가). 호출측이 보고
    # 주문 방식을 고르고, 받은 주문번호를 last_order_no 에 적어 둔다. 주문번호를 적지 않는
    # 호출측(백테스트·테스트)은 예전처럼 즉시 체결로 본다.
    order_limit: float = 0.0
    last_order_no: str = ""
    clock: Callable[[], float] = field(default=time.monotonic)
    # 주문 응답 전에 온 매수 체결(체결 통지가 REST 응답보다 먼저 올 수 있다). 주문번호를
    # 받은 뒤 다시 처리한다.
    _awaiting_order: bool = False
    _early_fills: list = field(default_factory=list)
    # 장 시작 단일가에 낸 1차 주문번호(adopt_auction). 1차를 끝낸 뒤 늦게 온 체결도 1차로 센다.
    auction_order_no: str = ""
    # 익절·손절선의 시점별 기록(차트 계단선). 값이 바뀔 때마다 {t(차트 epoch), tp, stop, stop_active,
    # guarantee} 를 남긴다 — 평단이 바뀌면 익절선도 바뀌어, 지금 값 하나로 그리면 지난 봉을 지금
    # 기준과 비교하는 것처럼 보인다(2026-11-23 18064K: 1차만 보유 때 익절 111,090, 2차 뒤 107,415).
    exit_marks: list = field(default_factory=list)
    wall: Callable[[], int] = field(default=chart_epoch)

    # ------------------------------------------------------------------
    def _emit(self, msg: str) -> None:
        self.log(f"[{self.code}] {msg}")

    def setup(self) -> None:
        """진입필터 + 시나리오 분류 + 분할매수 계획 수립."""
        c = self.config
        x, z = self.x, self.z

        if self.single_price:
            self.phase = Phase.SKIPPED
            self._emit(f"SKIP: 단일가 매매 종목({self.single_price}) — 30분마다 한 번 체결")
            return
        if x < 1_000:
            self.phase = Phase.SKIPPED
            self._emit(f"SKIP: 저가주 X={x:,.0f} < 1,000")
            return
        if z >= x * (1 + c.ulc_w):
            self.phase = Phase.SKIPPED
            self._emit(f"SKIP: 갭 과도 Z={z:,.0f} >= X*(1+w)={x*(1+c.ulc_w):,.0f}")
            return
        if z < x and not c.ulc_allow_lower_open:
            self.phase = Phase.SKIPPED
            self._emit(f"SKIP: 하락 시가 Z={z:,.0f} < X={x:,.0f}")
            return

        # 시나리오 분류
        if z < x * (1 + c.ulc_p):
            self.scenario = 1
        elif z < x * (1 + c.ulc_p1):
            self.scenario = 2
        else:
            self.scenario = 3

        amt = c.max_buy_amount
        if self.scenario in (1, 2):
            half = amt // 2
            if self.scenario == 1:
                y = buy_trigger(x, Decimal(1) - Decimal(str(c.ulc_q)))
            else:  # SC2
                y = buy_trigger(x, Decimal(1))
            self.legs = [BuyLeg(target=z, amount=half), BuyLeg(target=y, amount=amt - half)]
        else:  # SC3
            third = amt // 3
            self.legs = [
                BuyLeg(target=z, amount=third),
                BuyLeg(target=buy_trigger(z, Decimal('0.95')), amount=third),
                BuyLeg(target=buy_trigger(z, Decimal('0.9025')), amount=amt - 2 * third),
            ]

        if c.ulc_first_buy_only:
            self.legs = self.legs[:1]

        self.phase = Phase.ACCUMULATING
        targets = ", ".join(
            f"{i}차 ≤ {leg.target:,.0f}" for i, leg in enumerate(self.legs[1:], 2))
        self._emit(
            f"SC{self.scenario} 진입. 1차: 첫 판단 시 "
            f"{'매도 3호가 지정가' if c.ulc_first_buy_ask3 else '시장가'} "
            f"(당일 시가 {z:,.0f}); "
            f"추가 매수(목표가 IOC 지정가): {targets or '없음'}")

    # ------------------------------------------------------------------
    @property
    def all_filled(self) -> bool:
        return all(leg.filled for leg in self.legs)

    @property
    def order_sent(self) -> bool:
        """매수 주문을 낸 적이 있는가(그 뒤로는 분할 계획을 다시 세우지 않는다)."""
        return any(leg.filled or leg.tries for leg in self.legs)

    def _leg_of(self, order_no: str) -> Optional[BuyLeg]:
        if not order_no:
            return None
        if order_no == self.auction_order_no and self.legs:
            return self.legs[0]
        return next((leg for leg in self.legs if leg.order_no == order_no), None)

    def adopt_auction(self, order_no: str, amount: int, ordered: int, bought: int, spent: float) -> None:
        """장 시작 단일가에 낸 1차(예상체결가로 수량, 상한가 지정가)를 이 엔진의 1차로 삼는다.

        ``setup()`` 뒤에 부른다. 1차 금액은 예상가 시나리오로 이미 정해 썼으니, 남은 금액을 실제 시가
        시나리오의 2차 이후에 고르게 나눈다. 실제 시가로는 진입하지 않을 조건(갭 초과 등)이어도 이미 산
        물량은 1차로 들고 손절·익절로 관리한다(추가 매수 없음). 아직 체결 통지가 덜 왔으면 1차를 주문
        대기로 두고 ``IOC_SETTLE_SEC`` 뒤 정리한다 — 한 주도 못 샀으면 개장 뒤 1차 방식으로 이어 산다.
        """
        self.auction_order_no = order_no
        if self.phase != Phase.ACCUMULATING or not self.legs:
            if bought <= 0:
                return  # 진입 안 함이고 산 것도 없다 — 늦은 체결은 Hub 안전망이 수동 매매로 넘긴다
            self._emit(f"실제 시가로는 진입하지 않는 조건이지만 시가 단일가 1차 {bought}주를 이미 샀다 "
                       f"— 추가 매수 없이 손절·익절로 관리")
            self.legs = [BuyLeg(target=self.z, amount=amount)]
            self.phase = Phase.ACCUMULATING
        rest = self.legs[1:]
        left = max(0, self.config.max_buy_amount - amount)
        for i, leg in enumerate(rest):
            leg.amount = left // len(rest) if i < len(rest) - 1 else left - (left // len(rest)) * (len(rest) - 1)
        leg = self.legs[0]
        leg.amount, leg.ordered, leg.tries = amount, ordered, 1
        leg.bought, leg.spent = bought, spent
        if bought >= ordered:
            leg.filled = True
        else:
            leg.order_no, leg.sent_at = order_no, self.clock()
        if bought > 0:
            self.shares = bought
            self.fill_qty, self.fill_avg = bought, spent / bought
            self.avg_cost = self.fill_avg
            self._avg_synced = True
        plan = ", ".join(f"{i}차 {lg.amount:,}원 ≤ {lg.target:,.0f}" for i, lg in enumerate(rest, 2))
        self._emit(f"1차 = 시가 단일가 {bought}/{ordered}주"
                   + (f" (평균 {spent / bought:,.0f})" if bought else " (체결 확인 대기)")
                   + (f"; 남은 금액: {plan}" if plan else ""))
        if self.all_filled:
            self.phase = Phase.HOLDING
        self._note_exits()

    def _exit_levels(self) -> dict:
        c = self.config
        held = self.shares > 0 and self.avg_cost > 0
        return {
            "tp": self._tp_line() if held and self.phase != Phase.TRAILING else None,
            "stop": self._stop_line() if held else None,
            "stop_active": held and self.all_filled,
            "guarantee": self.avg_cost * (1 + c.ulc_g) if held and self.phase == Phase.TRAILING else None,
        }

    def _note_exits(self) -> None:
        """익절·손절 기준이 바뀌었으면 그 시각과 함께 남긴다(차트 계단선)."""
        lv = self._exit_levels()
        last = self.exit_marks[-1] if self.exit_marks else None
        if last is None and not any(lv.values()):
            return
        if last is not None and all(last.get(k) == v for k, v in lv.items()):
            return
        now = self.wall()
        if last is not None and last["t"] == now:
            self.exit_marks.pop()  # 같은 초 안의 중간값(체결 통지 전 추정 평단 등)은 덮는다
        self.exit_marks.append({"t": now, **lv})
        del self.exit_marks[:-200]

    def _leg_no(self, leg: BuyLeg) -> int:
        return self.legs.index(leg) + 1

    def _settle_ioc(self) -> None:
        """결과를 기다린 IOC 주문을 정리한다. 다 못 샀으면 남은 금액으로 다시 내려올 때 재주문."""
        now = self.clock()
        for leg in self.legs:
            if not leg.order_no or now - leg.sent_at < IOC_SETTLE_SEC:
                continue
            leg.order_no = ""
            left = leg.amount - leg.spent
            no = self._leg_no(leg)
            if no == 1:
                # 1차는 산 만큼으로 진행한다. 한 주도 못 샀으면 그때 매도 3호가로 재주문.
                if leg.bought:
                    leg.filled = True
                    self._emit(f"1차 일부만 체결 {leg.bought}주 — 산 만큼으로 진행")
                elif leg.tries >= FIRST_IOC_TRIES:
                    self.phase = Phase.SKIPPED
                    self._emit(f"SKIP: 1차 매도 3호가 IOC {leg.tries}번 모두 미체결")
                else:
                    self._emit(f"1차 미체결({leg.tries}/{FIRST_IOC_TRIES}) — "
                               f"그때 매도 3호가로 재주문")
            elif left < leg.target:
                leg.filled = True
                self._emit(f"{no}차 매수 끝 {leg.bought}주 (남은 금액 {left:,.0f}원 < 1주)")
            elif leg.bought:
                self._emit(f"{no}차 일부만 체결 {leg.bought}주 — 남은 {left:,.0f}원은 "
                           f"{leg.target:,.0f} 이하로 다시 오면 재주문")
            else:
                self._emit(f"{no}차 미체결({leg.target:,.0f} 이하 매도 물량 없음) — "
                           f"다시 {leg.target:,.0f} 이하로 오면 재주문")

    async def _buy_tracked(self, i: int, leg: BuyLeg,
                           buy_fn: Callable[[int], Awaitable[float]]) -> None:
        """IOC 매수 — 1차는 매도 3호가, 2차 이후는 목표가. 체결은 on_fill 이 주문번호로
        이 차수에 모은다. 잔량은 거래소가 바로 취소해 엔진이 끝난 뒤 늦게 체결될 주문이 없다
        (2026-11-06 엠에스바이오: 미체결로 남은 1차 지정가가 엔진 종료 26분 뒤 체결돼 보호 없이 남음)."""
        amount = int(leg.amount - leg.spent)
        self.order_reason = f"{i+1}차"
        self.order_limit = leg.target if i else 0.0
        self.last_order_no = ""
        self._awaiting_order = True
        try:
            fill = await buy_fn(amount)
        finally:
            self.order_limit = 0.0
            self._awaiting_order = False
        early, self._early_fills = self._early_fills, []
        order_no, self.last_order_no = self.last_order_no, ""
        # 1차 지정가(매도 3호가)는 호출측이 정해 체결가 자리로 돌려준다.
        qty = int(amount // (leg.target if i else fill)) if fill > 0 else 0
        leg.tries += 1
        if (fill <= 0 or qty <= 0) and i == 0:
            self.phase = Phase.SKIPPED
            self._emit("SKIP: 매도 3호가 지정가 1차 매수 실패 — 추가 매수 중단")
        elif fill <= 0 or qty <= 0:
            leg.filled = True  # 주문 거부·전송 실패 — 무한 재주문 방지
            self._emit(f"⚠️ {i+1}차 지정가 주문 실패 — 이 차수는 건너뜀")
        elif not order_no:
            # 주문번호를 모르는 호출측: 즉시 체결로 본다(백테스트·테스트).
            qty = int(amount // fill)
            new_shares = self.shares + qty
            self.avg_cost = (self.avg_cost * self.shares + fill * qty) / new_shares
            self.shares = new_shares
            leg.bought += qty
            leg.spent += fill * qty
            leg.filled = True
            self._emit(f"{i+1}차 매수 {qty}주 @ {fill:,.0f} (평단 {self.avg_cost:,.0f})")
            self._avg_synced = False
            await self._sync_from_account()
        else:
            leg.order_no = order_no
            leg.ordered = leg.bought + qty
            leg.sent_at = self.clock()
            if i:
                self._emit(f"{i+1}차 지정가(IOC) {qty}주 @ {leg.target:,.0f} 주문 — "
                           f"이 가격 이하로만 체결, 나머지는 취소")
            else:
                self._emit(f"1차 매도 3호가 지정가(IOC) {qty}주 @ {fill:,.0f} 주문 "
                           f"({leg.tries}/{FIRST_IOC_TRIES})")
        for f in early:
            self.on_fill(*f)

    def on_fill(self, side: str, qty: int, price: float, order_no: str = "") -> None:
        """실시간 체결(00) 반영 — 평단을 실체결가로 즉시 확정.

        주문 REST 응답에는 체결가가 없고(주문번호만), 계좌 평단은 폴링이라
        몇 틱 늦는다. 이 이벤트는 단위체결가(FID 914)를 실시간으로 주므로
        가장 빠르고 정확한 경로다. 계좌 평단과 달리 이 엔진이 낸 주문만
        누적되어 기존 보유분이 섞이지 않는다.

        동기 메서드다 — WS 디스패치에서 곧바로 호출되며 I/O 가 없다.
        """
        if qty <= 0 or self.phase in (Phase.INIT, Phase.SKIPPED):
            return
        if side == "buy" and self._awaiting_order:
            self._early_fills.append((side, qty, price, order_no))
            return
        if side == "buy":
            if price <= 0:
                return
            total = self.fill_qty + qty
            self.fill_avg = (self.fill_avg * self.fill_qty + price * qty) / total
            self.fill_qty = total
        else:
            # 매도는 수량만 줄인다(주당 평단은 변하지 않는다).
            self.fill_qty = max(0, self.fill_qty - qty)
        leg = self._leg_of(order_no) if side == "buy" else None
        if leg is not None:
            # 2차 이후 IOC — 보유는 추정 없이 체결로만 는다.
            leg.bought += qty
            leg.spent += price * qty
            if self.phase != Phase.DONE:
                self.shares += qty
            if leg.bought >= leg.ordered:
                leg.order_no = ""
                leg.filled = True
                self._emit(f"{self._leg_no(leg)}차 매수 체결 완료 {leg.bought}주 "
                           f"(평균 {leg.spent / leg.bought:,.0f})")
        elif side == "buy" and self._unconfirmed > 0 and self.phase != Phase.DONE:
            add = min(qty, self._unconfirmed)
            self._unconfirmed -= add
            self._emit(f"미확인 매수 {add}주 체결 확인 → 보유 {self.shares}주 → {self.shares + add}주")
            self.shares += add
        if self.fill_qty > 0:
            if abs(self.fill_avg - self.avg_cost) >= 1:
                self._emit(f"평단 확정(실체결): {self.avg_cost:,.0f} → {self.fill_avg:,.0f}")
            self.avg_cost = self.fill_avg
            self._avg_synced = True
        self._note_exits()

    async def _sync_from_account(self) -> None:
        """보유수량·평단을 계좌(실보유) 기준으로 보정한다.

        엔진이 자체 추정한 수량/평단은 두 가지 이유로 틀어진다:
          1. 시장가 주문의 체결가를 알 수 없어 '직전 틱 가격'으로 평단을 계산
          2. 부분체결·주문거부 시 추정 수량이 실보유보다 많아짐

        보정 규칙(보수적):
        - 계좌 수량이 추정보다 **적으면** 실보유에 맞춘다(과다 매도 방지).
        - 계좌 수량이 추정보다 **많으면** 건드리지 않는다. 자동매매 이전부터
          갖고 있던 물량(보유 종목 가져오기 등)일 수 있어, 엔진이 남의 물량까지
          팔지 않게 한다.
        - 수량이 정확히 일치할 때만 평단을 계좌 값으로 채택한다. 불일치 상태의
          계좌 평단은 외부 물량이 섞인 값이라 익절·손절 기준으로 부적절하다.
        - 계좌가 0을 보고하면 무시한다. 주문 직후 계좌(kt00018)가 아직 체결을
          반영하지 못한 것일 수 있어, 0을 믿으면 보유를 놓친다.
        """
        if self.position_fn is None:
            return
        try:
            pos = await self.position_fn()
        except Exception:  # noqa: BLE001  (조회 실패 시 추정치 유지)
            return
        if not pos:
            return
        qty, avg = int(pos[0]), float(pos[1] or 0.0)
        if qty <= 0:
            return
        # 실체결(00)로 확인된 수량 밑으로는 줄이지 않는다 — 계좌가 체결을 늦게
        # 반영한 것이지 물량이 없는 게 아니다. 이 엔진의 주문만 누적한 값이라
        # 기존 보유분이 섞일 염려도 없다.
        floor = max(qty, min(self.shares, self.fill_qty))
        if floor < self.shares:
            self._emit(
                f"⚠️ 계좌 잔량 {qty}주 < 엔진 추정 {self.shares}주 "
                f"— 부분체결/미체결로 보고 {floor}주로 맞춤(나중에 체결되면 되돌림)"
            )
            self._unconfirmed += self.shares - floor
            self.shares = floor
        # 실체결(00) 로 확정된 평단이 있으면 그쪽이 우선이다. 계좌 평단은
        # 기존 보유분까지 섞인 집계값이라 이 엔진의 손익 기준으로는 부정확하다.
        if avg > 0 and qty == self.shares and self.fill_qty <= 0:
            if abs(avg - self.avg_cost) >= 1:
                self._emit(f"평단 보정(계좌 기준): {self.avg_cost:,.0f} → {avg:,.0f}")
            self.avg_cost = avg
            self._avg_synced = True

    async def on_tick(
        self,
        tick: Tick,
        buy_fn: Callable[[int], Awaitable[float]],
        sell_fn: Callable[[int], Awaitable[float]],
    ) -> None:
        """틱 1개를 받아 설정에 맞는 판단 시점에 전략을 실행한다.

        3분봉 모드에서는 epoch 기준 180초 구간별 마지막 틱을 종가로 삼는다.
        다음 구간의 첫 틱이 도착했을 때만 직전 종가가 확정되며, 그 첫 틱은
        새 봉의 종가 후보로 보관된다. 틱의 ``time``이 없으면 봉 경계를 안전하게
        판정할 수 없으므로 주문 판단을 하지 않는다.
        """
        if not self.config.use_3min_bar_timing:
            # AUTO_TRADING 중 설정은 잠기지만, 단독 엔진 사용이나 향후 호출부가
            # 모드를 바꾸더라도 오래된 봉이 뒤늦게 실행되지 않게 비운다.
            self._bar_bucket = None
            self._bar_close = None
            try:
                await self._on_strategy_tick(tick, buy_fn, sell_fn)
            finally:
                self._note_exits()
            return

        if tick.time <= 0:
            return

        bucket = tick.time // 180
        if self._bar_bucket is None:
            self._bar_bucket = bucket
            self._bar_close = tick
            return
        if bucket < self._bar_bucket:
            # 재연결 등으로 늦게 도착한 과거 틱이 현재 봉의 종가를 덮지 않게 한다.
            return
        if bucket == self._bar_bucket:
            self._bar_close = tick
            return

        completed = self._bar_close
        self._bar_bucket = bucket
        self._bar_close = tick
        if completed is not None:
            try:
                await self._on_strategy_tick(completed, buy_fn, sell_fn)
            finally:
                self._note_exits()

    async def _on_strategy_tick(
        self,
        tick: Tick,
        buy_fn: Callable[[int], Awaitable[float]],
        sell_fn: Callable[[int], Awaitable[float]],
    ) -> None:
        """틱 또는 확정 3분봉 종가 1개로 매매 조건을 평가한다."""
        if self.phase in (Phase.INIT, Phase.SKIPPED, Phase.DONE):
            return
        self.decision_tick_received_ns = tick.received_ns
        price = tick.price
        c = self.config

        # 1) 분할매수: 1차는 즉시(시가), 이후는 목표가 도달 시
        if self.phase == Phase.ACCUMULATING:
            # 지연 진입 가드. 갭 필터는 셋업 시점의 Z 로만 평가되는데, 1차
            # 매수는 가격 조건 없이(i==0) 첫 틱에 발화한다. 셋업이 레이트리밋
            # 재시도로 밀리거나 첫 틱이 늦게 오면, 그 사이 갭 상한을 넘어선
            # 가격에 그대로 진입한다 — 필터가 걸렀어야 할 자리다. 아직 한 주도
            # 사기 전이라면 실가격으로 같은 필터를 다시 건다.
            # (2차 이후는 price <= target 조건이 있어 이 가드가 필요 없다.)
            if (self.shares <= 0 and not any(leg.order_no for leg in self.legs[:1])
                    and price >= self.x * (1 + c.ulc_w)):
                self.phase = Phase.SKIPPED
                self._emit(
                    f"SKIP: 진입 지연 중 갭 초과 현재가={price:,.0f} >= "
                    f"X*(1+w)={self.x * (1 + c.ulc_w):,.0f}"
                )
                return
            self._settle_ioc()
            if self.phase != Phase.ACCUMULATING:
                return
            for i, leg in enumerate(self.legs):
                if leg.filled:
                    continue
                if leg.order_no:
                    if i == 0:
                        break  # 1차 결과 전에는 2차도 내지 않는다
                    continue
                if i > 0:
                    if price <= leg.target:
                        await self._buy_tracked(i, leg, buy_fn)
                        break  # 한 틱에 한 단계만
                    continue
                if c.ulc_first_buy_ask3:
                    # 1차: 매도 3호가 IOC. 다 체결되거나 정리될 때까지 2차는 기다린다.
                    await self._buy_tracked(0, leg, buy_fn)
                    if self.phase != Phase.ACCUMULATING:
                        return
                    break
                # 1차: 첫 판단 시 시장가
                self.order_reason = f"{i+1}차"
                fill = await buy_fn(leg.amount)
                if fill > 0:
                    qty = int(leg.amount // fill)
                    if qty > 0:
                        new_shares = self.shares + qty
                        self.avg_cost = (self.avg_cost * self.shares + fill * qty) / new_shares
                        self.shares = new_shares
                        leg.filled = True
                        self._emit(f"{i+1}차 매수 {qty}주 @ {fill:,.0f} (평단 {self.avg_cost:,.0f})")
                        # 위 수량·평단은 직전 틱 가격 기준 추정치다.
                        # 익절·손절이 이 평단에 걸리므로 계좌로 보정한다.
                        self._avg_synced = False
                        await self._sync_from_account()
                else:
                    leg.filled = True  # 체결 실패해도 무한루프 방지
                break  # 한 틱에 한 단계만
            if self.all_filled:
                self.phase = Phase.HOLDING
                self._emit("분할매수 완료 → HOLDING")

        if self.shares <= 0:
            return

        # 익절·손절은 모두 평단 기준이다. 주문 직후에는 계좌(kt00018)가 아직
        # 체결을 반영하지 못해 보정이 실패할 수 있으므로, 확인될 때까지 판단
        # *직전에* 재시도한다. 확인된 뒤에는 다시 조회하지 않는다(다음 매수까지
        # 평단이 변하지 않으므로). 이 보정 없이는 추정 평단으로 익절선을
        # 계산해 엉뚱한 가격에 청산된다.
        if not self._avg_synced:
            await self._sync_from_account()
            if self.shares <= 0:
                return

        # 손절 활성 조건: 마지막 분할 매수 체결 이후
        stop_active = self.all_filled

        # 2) 트레일링 모드
        if self.phase == Phase.TRAILING:
            self.trail_max = max(self.trail_max, price)
            # 손절 우선
            if self._stop_hit(price):
                await self._handle_stop(sell_fn, "트레일링 중 손절")
                return
            # 상한가 도달 — 가격제한폭은 공식 기준가 기준이라 X(시간외 포함 마지막 가격)가
            # 아니라 실제 상한가로 판단한다. 모르면 예전처럼 X*1.295로 근사.
            if price >= (self.limit_up or self.x * 1.295):
                await self._exit_all(sell_fn, "상한가 도달")
                return
            # 보장 익절
            if price >= self.avg_cost * (1 + c.ulc_g):
                await self._exit_all(sell_fn, "보장 익절")
                return
            # 트레일링 스탑
            if price <= self.trail_max * (1 - c.ulc_t):
                await self._exit_all(sell_fn, f"트레일링 스탑 (max {self.trail_max:,.0f})")
                return
            return

        # 3) 익절/손절 — ACCUMULATING 도 포함한다.
        # 익절은 1차 매수 직후부터 활성이다(원 명세는 손절에만 '2차/3차 체결
        # 이후' 게이트를 건다). HOLDING 에서만 평가하면, 1차 매수 후 2차
        # 목표가까지 내려오지 않고 바로 급등하는 — 이 전략의 최선 시나리오 —
        # 에서 익절을 영영 못 한다. 익절이 발동하면 DONE 으로 가므로 남은
        # 분할 leg 는 자연히 소멸한다. 손절은 stop_active 로 계속 게이트.
        if self.phase in (Phase.ACCUMULATING, Phase.HOLDING):
            if stop_active and self._stop_hit(price):
                await self._handle_stop(sell_fn, "손절")
                return
            if price >= self._tp_line():
                if self._tp_half():
                    # 반익절 수량도 추정치가 아닌 실보유에서 계산한다.
                    await self._sync_from_account()
                    half = self.shares // 2
                    if half > 0:
                        self.order_reason = "익절 절반"
                        fill = await sell_fn(half)
                        if fill <= 0:
                            # 주문 전송 실패(fill=0 은 주문번호를 못 받은 경우라
                            # 중복 주문 위험 없음). 상태를 바꾸지 않고 다음 틱에
                            # 재시도한다 — 익절 조건은 다음 틱에도 대개 참이다.
                            self._emit("⚠️ 반익절 주문 실패 — 다음 틱에 재시도")
                            return
                        self.shares -= half
                        self._emit(f"익절: 절반 {half}주 매도 @ {fill:,.0f} → 트레일링 가동")
                    self.trail_max = price
                    self.phase = Phase.TRAILING
                else:
                    await self._exit_all(sell_fn, "익절 전량")
                return

    # ------------------------------------------------------------------
    # 다음 거래일 이월
    #
    # 보유 중에 장이 끝나면 엔진을 저장해 다음 장에서 그대로 이어간다. 같은 매매의
    # 연속이므로 X·Z·시나리오·분할 계획·평단·트레일링 고점은 진입일 값 그대로다.
    # 날마다 바뀌는 것만 새로 정한다: 실제 상한가(그날 공식 기준가 기준)와
    # 미체결 수량(지정가 주문은 장 마감에 소멸).
    # ------------------------------------------------------------------
    @property
    def carryable(self) -> bool:
        """장 마감 때 다음 거래일로 이어갈 보유가 있는가."""
        return (self.phase in (Phase.ACCUMULATING, Phase.HOLDING, Phase.TRAILING)
                and self.shares > 0)

    def view(self) -> dict:
        """화면용 요약: 시나리오·X·Z·분할 계획(차수별 목표가·금액·체결)·평단·청산 기준.
        트레일링 고점은 틱마다 바뀌어 넣지 않는다(손절·보장 익절 가격만)."""
        c = self.config
        held = self.shares > 0 and self.avg_cost > 0
        self._note_exits()
        lv = self._exit_levels()
        return {
            "scenario": self.scenario, "x": self.x, "z": self.z, "phase": self.phase.value,
            "legs": [{"no": i, "target": leg.target, "amount": leg.amount, "filled": leg.filled,
                      "bought": leg.bought,
                      "pending": bool(leg.order_no) and self.phase == Phase.ACCUMULATING}
                     for i, leg in enumerate(self.legs, 1)],
            "shares": self.shares, "avg_cost": self.avg_cost if held else 0.0,
            "take_profit": lv["tp"],
            "take_profit_half": self._tp_half(),
            "stop": lv["stop"],
            "stop_active": lv["stop_active"],
            "guarantee": lv["guarantee"],
            "trailing_pct": c.ulc_t,
            "limit_up": self.limit_up or None,
            "exit_marks": list(self.exit_marks),
        }

    def to_dict(self) -> dict:
        return {
            "x": self.x, "z": self.z, "phase": self.phase.value, "scenario": self.scenario,
            "legs": [asdict(leg) for leg in self.legs],
            "avg_cost": self.avg_cost, "shares": self.shares,
            "fill_qty": self.fill_qty, "fill_avg": self.fill_avg,
            "trail_max": self.trail_max, "stop_deferred": self._stop_deferred,
            "unconfirmed": self._unconfirmed,
            "exit_marks": self.exit_marks,
        }

    @classmethod
    def from_dict(cls, code: str, config: AutoConfig, data: dict,
                  log: Callable[[str], None],
                  position_fn: Optional[Callable[[], Awaitable[Optional[tuple]]]] = None,
                  ) -> "UlcEngine":
        eng = cls(code=code, config=config, x=float(data["x"]), z=float(data["z"]),
                  log=log, position_fn=position_fn)
        eng.phase = Phase(data["phase"])
        eng.scenario = int(data.get("scenario") or 0)
        eng.legs = [BuyLeg(**leg) for leg in data.get("legs") or []]
        for leg in eng.legs:
            leg.order_no = ""  # IOC 는 그 자리에서 끝난다 — 저장된 대기 주문은 없다
        eng.avg_cost = float(data.get("avg_cost") or 0.0)
        eng.shares = int(data.get("shares") or 0)
        eng.fill_qty = int(data.get("fill_qty") or 0)
        eng.fill_avg = float(data.get("fill_avg") or 0.0)
        eng.trail_max = float(data.get("trail_max") or 0.0)
        eng._stop_deferred = bool(data.get("stop_deferred"))
        eng._unconfirmed = int(data.get("unconfirmed") or 0)
        eng.exit_marks = list(data.get("exit_marks") or [])
        # 평단은 저장값(실체결 평단)을 그대로 믿는다. 수량은 begin_session 이 계좌로 대조한다.
        eng._avg_synced = True
        return eng

    def begin_session(self, account_qty: int, limit_up: float) -> None:
        """이월 엔진의 새 거래일 시작. 계좌 보유 수량으로 대조하고 당일 값을 갱신한다.

        ``account_qty`` 는 장 시작 시점의 계좌 보유 수량이다(아직 주문이 없어 반영
        지연이 없다). 밤사이 시간외 등에서 직접 판 만큼은 엔진에서도 뺀다 — 실체결
        누적(fill_qty)이 그보다 크면 청산 때 없는 물량을 팔려다 주문이 거부된다.
        계좌가 더 많으면(직접 더 산 경우) 지금처럼 엔진 물량만 관리한다.
        """
        if self._unconfirmed > 0:
            self._emit(f"전일 미체결 매수 {self._unconfirmed}주는 장 마감으로 소멸 — 이월 대상 아님")
            self._unconfirmed = 0
        if account_qty < self.shares:
            self._emit(f"⚠️ 계좌 보유 {account_qty}주 < 이월 수량 {self.shares}주 — 계좌에 맞춤")
            self.shares = account_qty
        self.fill_qty = min(self.fill_qty, self.shares)
        self.limit_up = limit_up
        self._bar_bucket = None
        self._bar_close = None

    # ------------------------------------------------------------------
    def _sc3_full(self) -> bool:
        return self.scenario == 3 and len(self.legs) == 3 and self.all_filled

    def _tp_half(self) -> bool:
        """익절 때 절반 매도 후 트레일링인가. SC3는 ``ulc_sc3_tp_all`` 이면 전량 매도 —
        2026-09~11 SC3 62건 백테스트에서 절반+고점 −2% 트레일링이 전량 매도보다 못했다."""
        c = self.config
        return bool(c.ulc_trailing) and not (self.scenario == 3 and c.ulc_sc3_tp_all)

    def _tp_line(self) -> float:
        """익절선 = 평단 × (1+ulc_tp). SC3는 ``ulc_sc3_tp`` 가 있으면 그 비율(1차부터)."""
        c = self.config
        ratio = c.ulc_sc3_tp if c.ulc_sc3_tp and self.scenario == 3 else c.ulc_tp
        return self.avg_cost * (1 + ratio)

    def _stop_line(self) -> float:
        """손절선 = 평단 × (1−ulc_sl). SC3 3차 매수 뒤엔 ``ulc_sc3_sl_last`` 가 있으면
        3차 매수가(그 차수 체결 평균, 체결이 없으면 목표가) × (1−값)."""
        c = self.config
        if c.ulc_sc3_sl_last and self._sc3_full():
            leg = self.legs[2]
            base = leg.spent / leg.bought if leg.bought else leg.target
            return base * (1 - c.ulc_sc3_sl_last)
        return self.avg_cost * (1 - c.ulc_sl)

    def _stop_hit(self, price: float) -> bool:
        """손절 조건 성립 여부.

        기본: 현재가 ≤ 평단×(1−sl).
        ``ulc_stop_requires_below_prev_close``: 위 조건과 **동시에** 현재가 <
        전일 종가(X)여야 손절한다(AND). 손절선 아래라도 X 이상이면 보유한다.
        """
        stop_line = self._stop_line()
        if price > stop_line:
            return False
        if self.config.ulc_stop_requires_below_prev_close and price >= self.x:
            if not self._stop_deferred:
                self._stop_deferred = True
                self._emit(
                    f"손절선 {stop_line:,.0f} 도달, 현재가 {price:,.0f} ≥ 전일 종가 "
                    f"{self.x:,.0f} → 손절 대기(두 조건 모두 성립 시 손절)")
            return False
        return True

    async def _handle_stop(
        self, sell_fn: Callable[[int], Awaitable[float]], reason: str,
    ) -> None:
        """손절선 도달: 설정에 따라 자동 청산하거나 보유 그대로 수동 인계."""
        if self.config.ulc_manual_on_stop and self.all_filled:
            self.manual_handoff_reason = reason
            self.phase = Phase.DONE
            self._emit(
                f"{reason} 기준 도달: 자동매도 생략 → 수동매매 인계 "
                f"(평단 {self.avg_cost:,.0f}, 보유 {self.shares}주)"
            )
            return
        await self._exit_all(sell_fn, reason)

    async def _exit_all(self, sell_fn: Callable[[int], Awaitable[float]], reason: str) -> None:
        # 청산 수량은 추정치가 아니라 실보유를 따른다(과다 매도 → 주문거부 방지).
        await self._sync_from_account()
        if self.shares > 0:
            self.order_reason = reason
            fill = await sell_fn(self.shares)
            if fill <= 0:
                # 주문 전송 실패. 여기서 DONE 으로 가면 "팔았다"는 착각 속에
                # 하락 중인 포지션이 방치된다 — 청산은 이 엔진에서 가장 실패하면
                # 안 되는 동작이다. phase 를 유지해 다음 틱에 청산 조건이 다시
                # 평가되게 한다(전송 실패라 주문번호가 없으므로 중복 주문 아님).
                self._emit(f"⚠️ 청산 주문 실패({reason}) — 다음 틱에 재시도")
                return
            self._emit(f"{reason}: 전량 {self.shares}주 매도 @ {fill:,.0f}")
            self.shares = 0
        self.phase = Phase.DONE
