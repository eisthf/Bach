"""계좌별 대금 양봉 매매 관리자.

기존 매매(Hub.stocks + 상태머신)와 **분리된** 목록이다. 이유:
- 여러 거래일에 걸쳐 감시·보유하므로 MARKET-CLOSE 초기화 대상이 아니다.
- 재시작하면 기존 매매는 전부 수동 인계되지만, 대금 양봉 매매는 저장된 단계부터
  이어서 감시해야 한다(단, 계좌 잔고로 대조한 뒤에만 주문을 재개한다).

구간 매매(kind="zone", 매입 구간을 사람이 정하는 같은 전략)도 이 관리자가 같은 목록에서
다룬다 — 한 종목은 한 방식으로만이라는 점유 규칙을 그대로 공유한다.

전략 엔진(``strategy/big_candle_trade.py``)이 모르는 하루치 맥락 — 전일 종가와
기준일 이후 경과 거래일 — 은 여기서 세션마다 일봉을 조회해 넣는다. 같은 조회로
기준일 일봉도 확인한다(장중 스냅샷으로 등록했다면 시가·종가가 확정값과 다르다).

같은 계좌에서 같은 종목을 두 방식이 동시에 다루지 않는다(``occupied``).
포지션 진실원이 계좌 잔고 하나라, 두 엔진이 같은 수량을 서로 제 것으로
판단하면 이중 매도·과다 매도가 날 수 있기 때문이다. 수동 전환(사용자 요청은 어느 단계에서든,
자동 인계는 보유가 맞지 않을 때)하면 종목은 수동 매매 목록(``manual_trade.py``)으로 옮겨지고,
이 목록의 항목은 '수동 전환됨' 기록으로 남는다.

주문·체결·시세는 Hub의 provider/broker를 그대로 쓴다.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Dict, Optional

from .market_clock import now_kst
from .models import CandleTradeConfig, Tick
from .providers.base import DAY_INTERVAL
from .strategy.big_candle_trade import CandleTradeEngine, CzPhase, leg_ratios

if TYPE_CHECKING:
    from .hub import Hub

logger = logging.getLogger("bach.big_candle_trade")


def _bar_date(epoch: int) -> str:
    """봉 시각(KST 벽시계를 UTC처럼 환산한 epoch) → YYYY-MM-DD."""
    return datetime.fromtimestamp(epoch, tz=timezone.utc).date().isoformat()


@dataclass
class CandleItem:
    code: str
    name: str
    engine: CandleTradeEngine
    task: Optional[asyncio.Task] = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # 계좌 잔고로 엔진 수량을 확인했는가. 확인 전엔 주문하지 않는다(재시작 직후).
    verified: bool = True
    verify_checked_at: float = 0.0
    # 1차 매수를 ULC 1차에 양보하기 시작한 시각(monotonic). 0이면 양보한 적 없음.
    yield_started_at: float = 0.0
    # 하루 맥락(일봉) 조회를 마지막으로 시도한 시각(monotonic). 실패 시 재시도 간격용.
    day_checked_at: float = 0.0
    notice: str = ""
    created_at: str = ""


class CandleTradeManager:
    VERIFY_RETRY_SEC = 10.0
    DAY_RETRY_SEC = 10.0
    # 경과 거래일·전일 종가 계산용 일봉 조회량. 기한(entry_days) 최대 60거래일 + 여유.
    DAY_LOOKBACK = 90
    # 09:00 직후 상한가 매매(ULC) 1차 주문에 길을 내주는 최대 대기.
    # REST 호출은 0.35초 간격 한 줄로 나가므로, 1차 매수가 먼저 끼어들면
    # 그만큼 ULC 1차가 밀린다. ULC는 시가 직후 몇 초가 전부라 우선권을 준다.
    # 다만 ULC 셋업이 지연돼도 대금 양봉 매매가 영영 막히지 않도록 상한을 둔다.
    ULC_YIELD_MAX_SEC = 90.0

    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        self.items: Dict[str, CandleItem] = {}
        self._path: Path = hub._state_path.with_suffix(".candle.json")
        self._restoring = False

    # -- 조회 ----------------------------------------------------------------
    def occupied(self) -> set[str]:
        """기존 매매 목록에 올릴 수 없는 종목(대금 양봉·구간 매매가 설정 중이거나 운용 중)."""
        return {c for c, it in self.items.items()
                if it.engine.phase == CzPhase.DRAFT or it.engine.phase.active}

    def payload(self, code: str) -> Optional[dict]:
        it = self.items.get(code)
        if it is None:
            return None
        eng = it.engine
        legs = []
        for i, leg in enumerate(eng.legs):
            legs.append({
                "no": i + 1, "ratio": leg.ratio, "amount": leg.amount, "status": leg.status,
                "qty": leg.qty, "price": leg.price, "confirmed": leg.fill_qty > 0,
                "date": leg.date, "trigger": eng.add_trigger() if i == 1 else None,
                "trigger_basis": eng.add_plan()[1] if i == 1 else "",
                "possible": eng.add_possible() if i == 1 else None,
            })
        zone = eng.zone()
        return {
            "code": code, "name": it.name, "kind": eng.kind, "phase": eng.phase.value,
            "config": eng.config.model_dump(), "legs": legs,
            "base": {"date": eng.base_date, "open": eng.base_open, "close": eng.base_close,
                     "confirmed": eng.base_confirmed},
            "zone": {"low": zone[0], "high": zone[1]} if zone else None,
            "zone_editable": eng.kind == "zone" and not eng.bought
            and (eng.phase == CzPhase.DRAFT or eng.phase.active),
            "watch_from": eng.watch_from,
            "day": eng.day, "days_elapsed": eng.days_elapsed, "prev_close": eng.prev_close,
            "stop_armed": eng.stop_armed, "stop_line": eng.stop_line(), "peak": eng.peak,
            "take_profit_price": eng.take_profit_price(), "trailing_stop": eng.trailing_stop(),
            "shares": eng.shares, "sold_qty": eng.sold_qty, "avg_cost": eng.avg_cost,
            "round": {"no": eng.round_no, "carry_qty": eng.carry_qty, "carry_cost": eng.carry_cost,
                      "carry_avg": eng.carry_cost / eng.carry_qty if eng.carry_qty else 0.0,
                      "budget": eng.round_budget},
            "pending_amount": eng.pending_amount,
            "rezone_allowed": eng.kind == "zone" and eng.shares > 0
            and eng.phase in (CzPhase.ACCUMULATING, CzPhase.HOLDING),
            "exit_reason": eng.exit_reason,
            "verified": it.verified, "notice": it.notice, "created_at": it.created_at,
        }

    def list_payload(self) -> list[dict]:
        return [self.payload(c) for c in self.items]

    def broadcast(self, code: str) -> None:
        p = self.payload(code)
        if p is not None:
            self.hub.broadcast({"type": "candle_trade", "item": p})

    def _log(self, code: str, text: str) -> None:
        it = self.items.get(code)
        label = "구간매매" if it is not None and it.engine.kind == "zone" else "대금양봉"
        self.hub._log(f"[{code}] {label}: {text}", event="candle_trade", code=code)

    # -- 영속화 --------------------------------------------------------------
    def persist(self) -> None:
        if self._restoring:
            return
        data = {"items": [
            {"code": it.code, "name": it.name, "config": it.engine.config.model_dump(),
             "engine": it.engine.to_dict(), "notice": it.notice, "created_at": it.created_at}
            for it in self.items.values()
        ]}
        try:
            self._path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            logger.warning("대금 양봉 매매 상태 저장 실패(%s): %s", self._path, e)

    async def restore(self, positions: Optional[dict]) -> None:
        """저장된 대금 양봉 매매를 복원한다. ``positions``는 {code: Position} 또는
        None(잔고 조회 실패). 조회 실패면 확인될 때까지 주문을 보류한다."""
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            legacy = self.hub._state_path.with_suffix(".close.json")
            if legacy.exists():
                # 이전 '종가 매매'(다른 전략) 기록은 옮기지 않는다. 그 종목의 계좌 잔고는
                # 점유되지 않았으므로 재시작 잔고 가져오기로 수동 매매 목록에 올라온다.
                self.hub._log(f"⚠️ 이전 종가 매매 기록({legacy.name})은 대금 양봉 매매로 옮기지 않았습니다 — "
                              "보유 종목은 수동 매매 목록에서 확인하세요.")
            return
        except Exception as e:  # noqa: BLE001
            logger.warning("대금 양봉 매매 상태 로드 실패(%s): %s", self._path, e)
            self.hub._log(f"⚠️ 대금 양봉 매매 상태 파일을 읽지 못했습니다: {self._path.name}")
            return
        self._restoring = True
        try:
            for entry in raw.get("items") or []:
                code = str(entry.get("code") or "").strip()
                if not code:
                    continue
                try:
                    cfg = CandleTradeConfig(**(entry.get("config") or {}))
                    eng = CandleTradeEngine.from_dict(code, cfg, entry.get("engine") or {},
                                                     log=self._engine_log(code))
                except Exception:  # noqa: BLE001
                    logger.exception("[%s] 대금 양봉 매매 복원 실패", code)
                    self.hub._log(f"[{code}] ⚠️ 대금 양봉 매매 저장 상태 오류 — 복원하지 않음(계좌에서 확인 필요)")
                    continue
                it = CandleItem(code=code, name=entry.get("name") or code, engine=eng,
                               notice=entry.get("notice", ""),
                               created_at=entry.get("created_at", ""))
                eng.on_handoff = self._handoff_recorder(it)
                self.items[code] = it
                if eng.phase.active and eng.shares > 0:
                    if positions is None:
                        it.verified = False
                        it.notice = "재시작 잔고 확인 실패 — 확인될 때까지 주문 보류"
                    else:
                        pos = positions.get(code)
                        self._reconcile(it, pos.quantity if pos else 0)
                if eng.phase.active:
                    self._start_loop(it)
                self._log(code, f"복원: {eng.phase.value}"
                          + (f", 보유 {eng.shares}주 평단 {eng.avg_cost:,.0f}" if eng.shares else ""))
        finally:
            self._restoring = False
        self.persist()

    def _reconcile(self, it: CandleItem, account_qty: int) -> None:
        """계좌 잔고로 엔진 수량을 확인한다(보수적)."""
        eng = it.engine
        it.verified = True
        if account_qty <= 0:
            eng.phase = CzPhase.DONE
            eng.exit_reason = "계좌 잔고 0주(외부 청산 추정)"
            it.notice = f"계좌에 보유 수량이 없어 종료했습니다(엔진 기록 {eng.shares}주)."
            self._log(it.code, f"⚠️ {it.notice}")
        elif account_qty < eng.shares:
            # 엔진이 제 몫보다 많이 팔려 들 수 있다 → 자동 운용을 멈추고 사람에게.
            it.notice = f"계좌 잔고 {account_qty}주 < 엔진 기록 {eng.shares}주 — 수동 인계"
            eng.hand_off(it.notice)
            self._log(it.code, f"⚠️ {it.notice}")
            asyncio.get_running_loop().create_task(self._move_to_manual(it))
        elif it.notice.startswith("재시작 잔고 확인 실패"):
            it.notice = ""

    # -- 예수금 가드 / 주문 우선순위 -------------------------------------------
    def committed_krw(self, exclude: str = "") -> int:
        """이 계좌에서 이미 '쓰기로 되어 있는' 금액.

        - 다른 대금 양봉 매매의 남은 차수 금액(아직 안 산 몫)
        - [상한가 매매]에서 오늘 자동매매가 예정·진행 중인 종목(MONITOR/AUTO_TRADING)의 총 투자액
        설정 중(DRAFT)인 대금 양봉 매매는 아직 주문을 시작하지 않았으므로 제외한다.
        """
        from .models import TradeState

        total = 0
        for code, it in self.items.items():
            if code == exclude or not it.engine.phase.active:
                continue
            total += sum(leg.amount for leg in it.engine.legs if leg.status == "waiting")
        for stock in self.hub.stocks.values():
            if stock.machine.state in (TradeState.MONITOR, TradeState.AUTO_TRADING):
                total += int(stock.config.max_buy_amount)
        return total

    async def _budget_notice(self, it: CandleItem) -> str:
        """주문가능금액 확인. 1차 금액도 모자라면 예외, 계획 전체가 모자라면 경고 문구.

        주문가능금액을 못 얻는 환경(mock 등)에서는 검사를 건너뛴다 — 없는 값으로
        막으면 데모가 통째로 멈춘다.
        """
        try:
            summary = await asyncio.to_thread(self.hub.broker.account_summary)
        except Exception:  # noqa: BLE001
            return ""
        orderable = int((summary or {}).get("orderable") or 0)
        if orderable <= 0:
            return ""
        eng = it.engine
        committed = self.committed_krw(exclude=it.code)
        first = eng.legs[0].amount
        plan = sum(leg.amount for leg in eng.legs)
        if orderable < committed + first:
            raise ValueError(
                f"주문가능금액이 부족합니다. 가능 {orderable:,}원, "
                f"다른 전략 약정 {committed:,}원 + 1차 {first:,}원 필요."
            )
        if orderable < committed + plan:
            return (f"주문가능금액 {orderable:,}원 < 계획 {plan:,}원"
                    + (f" + 다른 전략 약정 {committed:,}원" if committed else "")
                    + " — 뒤 차수에서 잔고 부족으로 매수가 실패할 수 있습니다.")
        return ""

    async def _rezone_budget_check(self, it: CandleItem, budget: int) -> str:
        """새 구간 회차 예산의 예수금 가드 — [감시 시작]과 같은 규칙(1차 몫도 못 대면 막고,
        회차 전체를 못 대면 경고)."""
        try:
            summary = await asyncio.to_thread(self.hub.broker.account_summary)
        except Exception:  # noqa: BLE001
            return ""
        orderable = int((summary or {}).get("orderable") or 0)
        if orderable <= 0:
            return ""
        committed = self.committed_krw(exclude=it.code)
        first = int(budget * leg_ratios(it.engine.config)[0] / 100)
        if orderable < committed + first:
            raise ValueError(
                f"주문가능금액이 부족합니다. 가능 {orderable:,}원, "
                f"다른 전략 약정 {committed:,}원 + 새 구간 1차 {first:,}원 필요."
            )
        if orderable < committed + budget:
            return (f"주문가능금액 {orderable:,}원 < 새 구간 매수 {budget:,}원"
                    + (f" + 다른 전략 약정 {committed:,}원" if committed else "")
                    + " — 2차에서 잔고 부족으로 매수가 실패할 수 있습니다.")
        return ""

    def _ulc_first_orders_pending(self) -> bool:
        return self.hub.ulc_first_orders_pending()

    def _should_yield_to_ulc(self, it: CandleItem) -> bool:
        """1차 매수(WATCHING)를 ULC 1차 주문 뒤로 미룰지."""
        if not self._ulc_first_orders_pending():
            it.yield_started_at = 0.0
            return False
        now = time.monotonic()
        if not it.yield_started_at:
            it.yield_started_at = now
            self._log(it.code, "1차 매수 대기: 상한가 매매 1차 주문을 먼저 보냅니다")
            return True
        return now - it.yield_started_at < self.ULC_YIELD_MAX_SEC

    # -- 등록·설정 -----------------------------------------------------------
    def add(self, code: str, name: str = "", base: Optional[dict] = None) -> dict:
        """등록(설정 중). ``base``는 기준 캔들 {date, open, close} — 대금 양봉 조회일의 봉."""
        self._check_free(code)
        base = base or {}
        date = str(base.get("date") or "").strip()
        try:
            open_, close = float(base.get("open") or 0), float(base.get("close") or 0)
        except (TypeError, ValueError):
            open_ = close = 0.0
        if not date or open_ <= 0 or close <= open_:
            raise ValueError("기준 캔들(조회일 양봉의 날짜·시가·종가)이 필요합니다.")
        existing = self.items.get(code)
        if existing is not None and code in self.occupied():
            if existing.engine.kind != "candle":
                raise ValueError("구간 매매에서 운용 중인 종목입니다. 한 종목은 한 방식으로만 운용합니다.")
            return self.payload(code)
        eng = CandleTradeEngine(code, CandleTradeConfig(), log=self._engine_log(code))
        eng.set_base(date, open_, close, confirmed=False)
        self._insert(code, name, eng)
        self._log(code, f"등록(설정 중) — 기준 캔들 {date} 시가 {open_:,.0f} 종가 {close:,.0f}")
        self.broadcast(code)
        return self.payload(code)

    def add_zone(self, code: str, name: str = "", zone: Optional[dict] = None) -> dict:
        """구간 매매 등록(설정 중). 구간은 지금 주거나 나중에 ``set_zone``으로 정한다."""
        self._check_free(code)
        existing = self.items.get(code)
        if existing is not None and code in self.occupied():
            if existing.engine.kind != "zone":
                raise ValueError("대금 양봉 매매에서 운용 중인 종목입니다. 한 종목은 한 방식으로만 운용합니다.")
            return self.payload(code)
        eng = CandleTradeEngine(code, CandleTradeConfig(), kind="zone", log=self._engine_log(code))
        self._insert(code, name, eng)
        self._log(code, "등록(설정 중)")
        zone = zone or {}
        if zone.get("low") and zone.get("high"):
            eng.set_zone(zone["low"], zone["high"])
            self.persist()
        self.broadcast(code)
        return self.payload(code)

    async def redo(self, code: str) -> dict:
        """[다시 설정]: 끝난 매매(종료·수동 전환)를 같은 설정으로 새로 등록(설정 중).
        구간 매매는 마지막 매입 구간(새 구간 회차였다면 그 구간)을, 대금 양봉은 기준 캔들을 이어받는다.
        회차·이월·차수 기록은 넘기지 않는다 — 감시 시작은 사람이 확인하고 누른다."""
        it = self._get(code)
        old = it.engine
        if old.phase == CzPhase.DRAFT or old.phase.active:
            raise ValueError("끝난 매매만 다시 설정할 수 있습니다.")
        self._check_free(code)
        await self._stop_loop(it)
        config = old.config.model_copy(deep=True)
        eng = CandleTradeEngine(code, config, kind=old.kind, log=self._engine_log(code))
        if old.kind == "zone":
            z = old.zone()
            if z:
                eng.zone_low, eng.zone_high = z
            what = f"매입 구간 {z[0]:,.0f} ~ {z[1]:,.0f}" if z else "매입 구간 없음"
        else:
            eng.set_base(old.base_date, old.base_open, old.base_close, confirmed=old.base_confirmed)
            what = f"기준 캔들 {old.base_date}"
        self._insert(code, it.name, eng)
        self._log(code, f"다시 설정(설정 중) — 이전 매매의 설정·{what} 이어받음")
        self.broadcast(code)
        return self.payload(code)

    def set_zone(self, code: str, low: float, high: float) -> dict:
        it = self._get(code)
        if not (it.engine.phase == CzPhase.DRAFT or it.engine.phase.active):
            raise ValueError("종료된 매매는 구간을 바꿀 수 없습니다.")
        it.engine.set_zone(low, high)
        self.persist()
        self.broadcast(code)
        return self.payload(code)

    async def rezone(self, code: str, low: float, high: float, budget: int) -> dict:
        """새 구간(재진입): 대기 차수 취소, 보유 이월, 새 구간에서 ``budget``원으로 새 1차·2차."""
        it = self._get(code)
        async with it.lock:
            notice = await self._rezone_budget_check(it, int(budget))
            it.engine.rezone(low, high, budget)
            it.notice = notice
            if notice:
                self._log(code, f"⚠️ {notice}")
            self.persist()
        await self._broadcast_with_position(code)
        return self.payload(code)

    async def set_round_budget(self, code: str, budget: int) -> dict:
        """새 구간 회차의 매수 금액 변경(그 회차 1차 전). 예수금 가드는 새 구간 설정과 같다."""
        it = self._get(code)
        async with it.lock:
            notice = await self._rezone_budget_check(it, int(budget))
            it.engine.set_round_budget(budget)
            it.notice = notice
            if notice:
                self._log(code, f"⚠️ {notice}")
            self.persist()
        self.broadcast(code)
        return self.payload(code)

    def _check_free(self, code: str) -> None:
        if code in self.hub.stocks:
            raise ValueError("이미 [상한가 매매] 목록에 있는 종목입니다. 한 종목은 한 방식으로만 운용합니다.")
        if code in self.hub.manual_trades.occupied():
            raise ValueError("수동 매매 목록에 있는 종목입니다. 한 종목은 한 방식으로만 운용합니다"
                             "(보유 0이 되면 수동 매매에서 지운 뒤 등록하세요).")

    def _insert(self, code: str, name: str, eng: CandleTradeEngine) -> None:
        # 끝난 기록(DONE/MANUAL)은 새 등록으로 대체한다.
        it = CandleItem(code=code, name=name or code, engine=eng,
                        created_at=now_kst().isoformat(timespec="seconds"))
        eng.on_handoff = self._handoff_recorder(it)
        self.items[code] = it
        self.persist()

    async def set_config(self, code: str, config: CandleTradeConfig) -> dict:
        it = self._get(code)
        if not (it.engine.phase == CzPhase.DRAFT or it.engine.phase.active):
            raise ValueError("종료된 매매는 설정을 바꿀 수 없습니다.")
        async with it.lock:
            it.engine.reconfigure(config)
            await self._refresh_budget_notice(it)
            self.persist()
        self.broadcast(code)
        return self.payload(code)

    async def _refresh_budget_notice(self, it: CandleItem) -> None:
        """감시 중(1차 전) 설정을 바꾸면 [감시 시작] 때의 예수금 경고를 새 계획으로 다시 계산한다.
        저장은 막지 않는다 — 1차도 못 대면 그 문구를 경고로 남긴다. 예수금이 아닌 알림은 그대로 둔다."""
        if it.notice and not it.notice.startswith("주문가능금액"):
            return
        if it.engine.phase != CzPhase.WATCHING:
            if it.engine.phase == CzPhase.DRAFT:
                it.notice = ""
            return
        try:
            notice = await self._budget_notice(it)
        except ValueError as e:
            notice = str(e)
        if notice != it.notice:
            it.notice = notice
            self._log(it.code, f"⚠️ {notice}" if notice else "예수금 경고 해제(설정 변경)")

    async def remove(self, code: str) -> None:
        it = self._get(code)
        if it.engine.phase.active:
            raise ValueError("운용 중인 종목은 삭제할 수 없습니다. 먼저 감시 중지나 수동 전환을 하세요.")
        await self._stop_loop(it)
        self.items.pop(code, None)
        self.persist()
        self.hub.broadcast({"type": "candle_trade_removed", "code": code})

    # -- 시작·중지·인계 ------------------------------------------------------
    async def start(self, code: str) -> dict:
        """[감시 시작]. 주문은 매입 구간에 들어올 때 나간다."""
        it = self._get(code)
        async with it.lock:
            notice = await self._budget_notice(it)
            it.engine.start()
            it.notice = notice
            if notice:
                self._log(code, f"⚠️ {notice}")
            self._start_loop(it)
            self.persist()
        self.broadcast(code)
        return self.payload(code)

    async def stop(self, code: str) -> dict:
        """1차 매수 전 감시 중지(설정 중으로 되돌림)."""
        it = self._get(code)
        async with it.lock:
            if not it.engine.stop():
                raise ValueError("1차 매수 전 감시 중인 종목만 중지할 수 있습니다.")
            it.notice = ""
        await self._stop_loop(it)
        self.persist()
        self.broadcast(code)
        return self.payload(code)

    async def hand_off(self, code: str) -> dict:
        """수동 전환: 엔진을 멈추고 종목을 수동 매매 목록으로 옮긴다. 설정 중·감시 중(보유 없음)에도 된다."""
        it = self._get(code)
        async with it.lock:
            if not (it.engine.phase == CzPhase.DRAFT or it.engine.phase.active):
                raise ValueError("이미 끝난 매매입니다.")
            it.engine.hand_off("사용자 수동 전환")
        await self._move_to_manual(it)
        return self.payload(code)

    async def _move_to_manual(self, it: CandleItem) -> None:
        # 시세 구독은 종목당 하나다. 대금 양봉 매매 루프를 완전히 끝낸 뒤(구독 해제 포함)
        # 수동 매매 목록에 올려야 새 구독이 덮이거나 지워지지 않는다.
        await self._stop_loop(it)
        self.persist()
        manual = self.hub.manual_trades
        if it.code not in manual.items and it.code not in self.hub.stocks:
            parts = [f"{'구간' if it.engine.kind == 'zone' else '대금 양봉'} 매매에서 수동 전환"]
            if it.engine.exit_reason and it.engine.exit_reason != "사용자 수동 전환":
                parts.append(it.engine.exit_reason)
            try:
                pending = len((await asyncio.to_thread(self.hub.broker.unfilled_orders)).get(it.code) or [])
            except Exception:  # noqa: BLE001
                pending = 0
            if pending:
                parts.append(f"미체결 주문 {pending}건이 남아 있습니다 — 체결·취소를 계좌에서 확인하세요")
            manual.add(it.code, it.name, it.engine.kind, ". ".join(parts))
            self._log(it.code, "수동 매매 목록으로 이동")
        self.broadcast(it.code)

    # -- 틱·체결 -------------------------------------------------------------
    def _start_loop(self, it: CandleItem) -> None:
        if it.task is None or it.task.done():
            it.task = asyncio.create_task(self._tick_loop(it))

    async def _stop_loop(self, it: CandleItem) -> None:
        task, it.task = it.task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _tick_loop(self, it: CandleItem) -> None:
        try:
            # aclosing: 종료 시 구독 해제(finally)가 즉시 돌게 한다. 그냥 break 하면
            # 제너레이터 정리가 GC 시점으로 밀려, 뒤이어 [상한가 매매]가 연 같은 종목
            # 구독을 늦게 지울 수 있다.
            async with aclosing(self.hub.data.stream_ticks(it.code)) as ticks:
                async for tick in ticks:
                    self.hub.broadcast({"type": "tick", "tick": tick.model_dump()})
                    if self.hub.clock.is_open():
                        self.hub.big_ticks.observe(it.code, tick, lambda: self._observe_ctx(it, tick))
                        await self._on_tick(it, tick)
                    if not it.engine.phase.active:
                        break
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            logger.exception("[%s] 대금 양봉 매매 틱 루프 오류", it.code)
            self._log(it.code, "⚠️ 틱 처리 오류 — 로그 확인 필요")

    @staticmethod
    def _observe_ctx(it: CandleItem, tick: Tick) -> dict:
        """큰 체결 기록에 붙이는 매매 맥락(묶음 첫 틱 시점)."""
        eng = it.engine
        zone = eng.zone()
        return {
            "list": eng.kind,                      # "candle" | "zone"
            "name": it.name,
            "phase": eng.phase.value,
            "in_zone": eng.in_zone(tick.price),
            "zone_low": zone[0] if zone else None,
            "zone_high": zone[1] if zone else None,
            "round": eng.round_no,
            "shares": eng.shares,
            "avg": round(eng.avg_cost, 2) if eng.shares else None,
            "base_date": eng.base_date or None,
        }

    async def _on_tick(self, it: CandleItem, tick: Tick) -> None:
        async with it.lock:
            eng = it.engine
            if not eng.phase.active:
                return
            if not it.verified:
                if not await self._retry_verify(it):
                    return
                if not eng.phase.active:
                    return
            today = self._today()
            before = (eng.phase, eng.shares)
            if eng.needs_day(today):
                if not await self._begin_day(it, today):
                    return
                if eng.phase != before[0]:          # 기한 만료 등
                    self.persist()
                    self.broadcast(it.code)
                    return
                self.persist()
                self.broadcast(it.code)
            if (eng.phase == CzPhase.WATCHING and eng.in_zone(tick.price)
                    and self._should_yield_to_ulc(it)):
                return
            await eng.on_tick(tick, today, self._buy_fn(it), self._sell_fn(it))
            if eng.phase == CzPhase.DONE and before[0] != CzPhase.DONE and eng.bought:
                await self._after_exit(it)
            elif eng.phase == CzPhase.MANUAL and before[0] != CzPhase.MANUAL:
                it.notice = eng.exit_reason
                asyncio.get_running_loop().create_task(self._move_to_manual(it))
            if (eng.phase, eng.shares) != before:
                self.persist()
                await self._broadcast_with_position(it.code)

    async def _begin_day(self, it: CandleItem, today: str) -> bool:
        """일봉으로 오늘의 맥락(전일 종가, 기준일 이후 경과 거래일)을 엔진에 넣는다.
        조회 실패면 False — 그동안은 평가하지 않고 ``DAY_RETRY_SEC`` 뒤 다시 시도한다
        (기한·손절 판단 근거 없이 주문하지 않는다)."""
        now = time.monotonic()
        if it.day_checked_at and now - it.day_checked_at < self.DAY_RETRY_SEC:
            return False
        it.day_checked_at = now
        eng = it.engine
        try:
            bars = await asyncio.to_thread(self.hub.data.get_bars, it.code, DAY_INTERVAL,
                                           self.DAY_LOOKBACK)
        except Exception as e:  # noqa: BLE001
            self._log(it.code, f"⚠️ 일봉 조회 실패 — 잠시 후 재시도({e})")
            return False
        days = sorted({_bar_date(b.time): b for b in bars}.items())
        prev = [b for d, b in days if d < today]
        prev_close = prev[-1].close if prev else None
        if eng.kind == "zone":
            # 구간 매매: 감시를 시작한 첫 세션부터 1거래일째로 센다.
            if not eng.watch_from:
                eng.watch_from = today
            elapsed = sum(1 for d, _ in days if eng.watch_from <= d < today) + 1
            eng.begin_day(today, prev_close, elapsed)
            it.day_checked_at = 0.0
            return True
        if today > eng.base_date and not eng.base_confirmed and not eng.phase.holding:
            base = dict(days).get(eng.base_date)
            if base is not None:
                if base.close > base.open:
                    if (base.open, base.close) != (eng.base_open, eng.base_close):
                        self._log(it.code, f"기준 캔들 확정값 반영: 시가 {base.open:,.0f} 종가 {base.close:,.0f}"
                                           f" (등록 시 {eng.base_open:,.0f}/{eng.base_close:,.0f})")
                    eng.set_base(eng.base_date, base.open, base.close, confirmed=True)
                else:
                    eng.phase = CzPhase.DONE
                    eng.exit_reason = f"기준일({eng.base_date}) 일봉이 양봉으로 끝나지 않음"
                    self._log(it.code, eng.exit_reason)
                    return True
        elapsed = 0 if today <= eng.base_date else \
            sum(1 for d, _ in days if eng.base_date < d < today) + 1
        eng.begin_day(today, prev_close, elapsed)
        it.day_checked_at = 0.0
        return True

    async def _retry_verify(self, it: CandleItem) -> bool:
        now = time.monotonic()
        if now - it.verify_checked_at < self.VERIFY_RETRY_SEC:
            return False
        it.verify_checked_at = now
        try:
            pos = await asyncio.to_thread(self.hub.broker.position, it.code)
        except Exception:  # noqa: BLE001
            return False
        self._reconcile(it, pos.quantity)
        self.persist()
        self.broadcast(it.code)
        return it.verified and it.engine.phase.active

    async def _after_exit(self, it: CandleItem) -> None:
        """청산 후 계좌로 확인. 잔량이 남았으면 수동 인계(재매도는 걸지 않는다 —
        매도 주문이 아직 미체결일 수 있어 중복 매도 위험)."""
        self.hub.broker.invalidate()
        try:
            pos = await asyncio.to_thread(self.hub.broker.position, it.code)
        except Exception:  # noqa: BLE001
            pos = None
        if pos is None:
            it.notice = "청산 후 계좌 잔고 확인 실패 — 계좌에서 직접 확인하세요."
            self._log(it.code, f"⚠️ {it.notice}")
        elif pos.quantity > 0:
            it.notice = f"청산 후 계좌 잔량 {pos.quantity}주(부분체결/미체결 가능) — 수동 매매에서 확인"
            self._log(it.code, f"⚠️ {it.notice}")
            it.engine.phase = CzPhase.MANUAL
            asyncio.get_running_loop().create_task(self._move_to_manual(it))
        else:
            self._log(it.code, f"청산 완료({it.engine.exit_reason})")

    def on_fill(self, fill: dict) -> None:
        code = fill.get("code")
        it = self.items.get(code)
        if it is None:
            return
        side = "매수" if fill.get("side") == "buy" else "매도"
        self._log(code, f"체결: {side} {fill.get('qty')}주 @ {fill.get('price', 0):,.0f} "
                        f"(미체결 {fill.get('unfilled')})")
        try:
            it.engine.on_fill(str(fill.get("side") or ""), int(fill.get("qty") or 0),
                              float(fill.get("price") or 0.0))
        except Exception:  # noqa: BLE001
            logger.exception("[%s] 대금 양봉 매매 체결 반영 실패", code)
        self.persist()
        asyncio.get_running_loop().create_task(self._broadcast_with_position(code))

    # -- 주문 콜백 -----------------------------------------------------------
    def _tag(self, it: CandleItem, res) -> None:
        """주문번호에 전략(candle/zone)·사유·매매 맥락을 붙여 체결 기록에 남긴다."""
        eng = it.engine
        z = eng.zone()
        ctx = {"created": it.created_at, "zone": list(z) if z else None,
               "take_profit_pct": eng.config.take_profit_pct, "take_profit_mode": eng.config.take_profit_mode,
               "take_profit_line": eng.config.take_profit_line, "trailing": eng.config.trailing,
               "stop_margin_pct": eng.config.stop_margin_pct, "stop_mode": eng.config.stop_mode,
               "round": eng.round_no,
               "entry_days": eng.config.entry_days}
        if eng.kind == "candle":
            ctx.update(base_date=eng.base_date, base_open=eng.base_open, base_close=eng.base_close)
        self.hub.tag_order(res, eng.kind, eng.order_reason, ctx)

    def _buy_fn(self, it: CandleItem):
        async def buy_fn(amount: int) -> float:
            res = await asyncio.to_thread(self.hub.broker.buy, it.code, amount)
            self._tag(it, res)
            if not res.ok:
                self._log(it.code, f"매수 실패: {res.message}")
            return res.price if res.ok else 0.0
        return buy_fn

    def _sell_fn(self, it: CandleItem):
        async def sell_fn(qty: int) -> int:
            """주문한 수량을 돌려준다(실패 0)."""
            # 엔진 수량과 계좌 잔고 중 작은 쪽만 판다(남의 물량·과다 매도 방지).
            try:
                pos = await asyncio.to_thread(self.hub.broker.position, it.code)
                qty = min(qty, pos.quantity)
            except Exception:  # noqa: BLE001
                pass
            if qty <= 0:
                self._log(it.code, "⚠️ 매도할 계좌 잔고가 없습니다")
                return 0
            res = await asyncio.to_thread(self.hub.broker.sell, it.code, qty)
            self._tag(it, res)
            if not res.ok:
                self._log(it.code, f"매도 실패: {res.message}")
            return qty if res.ok else 0
        return sell_fn

    # -- 기타 ----------------------------------------------------------------
    async def _broadcast_with_position(self, code: str) -> None:
        self.broadcast(code)
        # 포지션 표시는 [상한가 매매]와 같은 status 경로가 아니므로 카드 전용 필드로 보낸다.
        try:
            pos = await asyncio.to_thread(self.hub.broker.position, code)
        except Exception:  # noqa: BLE001
            return
        self.hub.broadcast({"type": "candle_trade_position", "code": code,
                            "position": pos.model_dump()})

    def _handoff_recorder(self, it: CandleItem):
        """엔진의 수동매매 인계를 체결 기록 옆 매매 이벤트(state.{계좌}.events.json)에 남긴다."""
        def record(reason: str) -> None:
            self.hub.trade_history.record_event({
                "code": it.code, "kind": "handoff", "strategy": it.engine.kind, "reason": reason,
                "qty": it.engine.shares, "ctx": {"created": it.created_at},
            })
        return record

    def _engine_log(self, code: str):
        return lambda text: self._log(code, text)

    def _get(self, code: str) -> CandleItem:
        it = self.items.get(code)
        if it is None:
            raise KeyError(code)
        return it

    @staticmethod
    def _today() -> str:
        return now_kst().date().isoformat()

    async def close(self) -> None:
        for it in list(self.items.values()):
            await self._stop_loop(it)
