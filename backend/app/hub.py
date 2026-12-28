"""계좌 허브 — multi-account.

``AccountManager`` 가 여러 계좌(예: 모의투자 + 실전)를 총괄한다:
- 장 시계(MarketClock)는 **공유** (두 계좌가 동일한 KST 장 시각을 따른다).
- WebSocket 클라이언트 버스(broadcast)도 공유 — 메시지에 ``account`` 필드를 달아
  프런트가 계좌별로 라우팅한다.
- 계좌마다 ``Hub`` 가 종목/상태머신/틱태스크/자동매매 엔진/미체결/영속화를 담당한다.

서버가 상태머신의 권위를 가지며, 틱 스트림과 이벤트(체결/로그/상태변화)를
연결된 WebSocket 클라이언트에 (계좌 태그와 함께) 브로드캐스트한다.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Dict, List, Optional, Set

logger = logging.getLogger("bach.hub")

from .accounts import AccountConfig, load_account_configs
from .event_log import record_event
from .market_clock import MarketClock, chart_epoch, now_kst, session_open_epoch
from .models import (
    AutoConfig,
    MarketPhase,
    Position,
    StockStatus,
    Tick,
    TradeState,
)
from .providers import build_provider
from .state_machine import StateMachine
from .strategy.ulc import Phase, UlcEngine, describe_exit, exit_settings
from .timing import order_trace, durations


def auction_boundary(cfg, gap: float) -> Optional[float]:
    """시가 단일가 1차: 예상 갭이 시나리오·진입 경계 ± ``ulc_auction_margin`` 안이면 그 경계, 아니면 None.

    경계 = SC1/SC2(``ulc_p``)·SC2/SC3(``ulc_p1``)·갭 상한(``ulc_w``), 하락 시가를 막으면 0도.
    """
    m = cfg.ulc_auction_margin
    if not m:
        return None
    bounds = [cfg.ulc_p, cfg.ulc_p1, cfg.ulc_w] + ([] if cfg.ulc_allow_lower_open else [0.0])
    near = [b for b in bounds if abs(gap - b) < m]
    return min(near, key=lambda b: abs(gap - b)) if near else None


@dataclass
class Stock:
    code: str
    name: str
    machine: StateMachine
    config: AutoConfig
    task: Optional[asyncio.Task] = None
    engine: Optional[UlcEngine] = None
    setup_task: Optional[asyncio.Task] = None
    setup_missing: tuple = ()  # 직전 셋업 시도에서 못 얻은 기준가("X"/"Z")
    recovery_notice: str = ""
    setup_ready_ns: int = 0
    open_received_ns: int = 0
    engine_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    startup_tick_ns: int = 0
    # 전 거래일에서 이월된 엔진이 장 시작 후 계좌 대조를 마칠 때까지 주문을 막는다.
    resume_pending: bool = False
    # 장 시작 단일가 1차 주문(Hub._auction_order). 엔진이 생기기 전 체결을 여기 모았다가 엔진 1차로 넘긴다.
    # {"day", "status"(sending/sent/skipped/failed/cancelled), "order_no", "amount", "qty",
    #  "expected", "upper", "scenario", "bought", "spent"}
    auction: Optional[dict] = None
    status_logged: str = ""  # 매매 방식(감리구분)을 로그에 남긴 날 — 하루 한 번만


def _engine_signature(eng) -> tuple:
    """화면에 보이는 엔진 요약이 바뀌었는지 가리는 값(트레일링 고점처럼 틱마다 바뀌는 값은 뺀다)."""
    return (eng.phase, eng.scenario, eng.z, eng.shares, round(eng.avg_cost, 2),
            tuple((leg.target, leg.amount, leg.filled) for leg in eng.legs))


class Hub:
    """단일 계좌의 종목/매매를 담당. 시계와 WS 버스는 manager에서 공유."""

    # 시가 단일가가 정적 VI(예상 시가 ±10%)로 2분 연장되면 첫 체결이 09:02 이후다.
    # 랜덤엔드(최대 30초) 여유까지 더해 그 경우에도 셋업이 시간 초과되지 않게 한다.
    AUTO_SETUP_TIMEOUT = 180.0
    AUTO_SETUP_INTERVAL = 3.0  # 재확인 상한. 시가는 검증 이벤트가 오면 즉시 깨어난다.

    def __init__(self, cfg: AccountConfig, clock: MarketClock, manager: "AccountManager") -> None:
        self.account = cfg.id
        self.label = cfg.label
        self.danger = cfg.danger
        self.cfg = cfg
        self.clock = clock          # 공유 시계
        self.manager = manager      # WS 버스 + 글로벌 로그
        self.live = (cfg.provider == "kiwoom")
        self.data, self.broker = build_provider(cfg)
        self.stocks: Dict[str, Stock] = {}
        self._lock = asyncio.Lock()
        self._orders_task: Optional[asyncio.Task] = None
        self._resync_task: Optional[asyncio.Task] = None
        self._connection_task: Optional[asyncio.Task] = None
        self._auction_task: Optional[asyncio.Task] = None
        self._account_sync_task: Optional[asyncio.Task] = None
        self._sync_state = "pending"
        # 계좌별 영속화 파일. mock 계좌는 하위호환을 위해 기존 state.json 사용.
        base = Path(__file__).resolve().parent.parent
        self._state_path = Path(
            os.getenv(f"BACH_STATE_{cfg.id.upper()}")
            or (base / ("state.json" if cfg.id == "mock" else f"state.{cfg.id}.json"))
        )
        self._restoring = False
        from .trade_history import TradeHistory
        self.trade_history = TradeHistory(self._state_path.with_suffix(".trades.json"))
        # 큰 체결 틱 관찰(기록 전용, 주문과 무관) — 대금 양봉·구간·수동 매매 틱 루프가 먹인다.
        from .big_tick import BigTickObserver
        self.big_ticks = BigTickObserver(cfg.id, live=self.live)
        # 대금 양봉 매매: 여러 거래일에 걸친 별도 목록(상태머신·장 마감 초기화와 무관).
        from .big_candle_trade import CandleTradeManager
        self.candle_trades = CandleTradeManager(self)
        self._probe_tasks: set = set()  # 예상체결가 확인 조회(주문과 무관) — 작업 참조 유지
        # 수동 매매: 어떤 자동매매에서든 사람이 넘겨받은 종목 + 직접 사고파는 종목.
        from .manual_trade import ManualTradeManager
        self.manual_trades = ManualTradeManager(self)
        # 무상증자 매매: 공시 감지 → 매수 작업. 매수한 종목은 수동 매매 목록(origin "bonus")에 둔다.
        from .bonus_issue import BonusTradeManager
        self.bonus_trades = BonusTradeManager(self)
        self.data.trade_history = self.trade_history
        self.recovery_notice = ""
        self._adopting: set[str] = set()  # 관리 밖 매수 체결로 수동 매매에 옮기는 중인 종목
        # 주문체결(00) 이벤트 → 포지션 즉시 갱신(폴링 대신 이벤트 기반).
        if hasattr(self.data, "on_order_fill"):
            self.data.on_order_fill = self._on_order_fill
        self.data.set_account(self.account)

    # -- 브로드캐스트 (계좌 태그 주입) ------------------------------------
    def broadcast(self, msg: dict) -> None:
        self.manager.broadcast({**msg, "account": self.account})

    def _log(self, text: str, **fields) -> None:
        # 로그는 계좌 라벨을 접두로 달아 한 패널에서 구분 가능하게.
        record_event(text, account=self.account, **fields)
        self.manager.broadcast({"type": "log", "text": text, "account": self.account})

    def ulc_first_orders_pending(self) -> bool:
        """[상한가 매매]에 아직 1차 주문을 내지 못한 자동매매 종목이 있는가.

        09:00 직후 다른 전략(대금 양봉 1차·무상증자 매수)이 REST 게이트를 먼저 잡지 않게 양보할 때 본다.
        """
        for stock in self.stocks.values():
            if stock.machine.state != TradeState.AUTO_TRADING:
                continue
            eng = stock.engine
            if eng is None:                       # 셋업(기준가 확인) 진행 중
                return True
            if not any(leg.filled for leg in getattr(eng, "legs", [])):
                return True
        return False

    def tag_order(self, result, strategy: str, reason: str = "", ctx: dict | None = None) -> None:
        """보낸 주문의 주문번호에 전략·사유를 붙여 체결 기록(trades.json)에 남긴다.

        이벤트 로그는 넘겨 쓰다 지워지므로, 나중에 매매를 되짚을 근거를 체결 기록에 둔다.
        기록 실패가 주문 흐름을 막지 않게 격리한다.
        """
        if result is None or not result.ok or not result.order_no:
            return
        try:
            self.trade_history.tag_order(result.order_no, {"strategy": strategy, "reason": reason, "ctx": ctx})
        except Exception:  # noqa: BLE001
            logger.exception("[%s] 주문 태그 기록 실패", result.code)

    def _log_transition(self, stock: Stock, previous, reason: str, to_state: Optional[str] = None,
                        **fields) -> None:
        """상태 전환 로그. ``to_state="MANUAL"``은 수동 매매 목록으로 옮긴 경우(상태머신 밖)."""
        before = previous.value if isinstance(previous, TradeState) else previous
        after = to_state or stock.machine.state.value
        self._log(
            f"[{stock.code}] 상태 전환: {before} → {after} (원인: {reason})",
            event="state_transition", code=stock.code, from_state=before,
            to_state=after, reason=reason, market_phase=self.clock.phase.value, **fields,
        )
        if before == TradeState.AUTO_TRADING.value and after in (TradeState.IDLE.value, "MANUAL"):
            # 자동매매가 끝나 사람에게 넘어간 시점. 이벤트 로그는 결국 지워지므로 체결 기록 옆에
            # 오래 남긴다. 보유 수량이 남았는지는 읽는 쪽이 체결 기록으로 판단한다(엔진 정상 청산 포함).
            try:
                self.trade_history.record_event({
                    "code": stock.code, "kind": "handoff", "strategy": "ulc", "reason": reason,
                    "qty": fields.get("position_quantity"),
                })
            except Exception:  # noqa: BLE001
                logger.exception("[%s] 인계 기록 실패", stock.code)

    # -- 종목 관리 ---------------------------------------------------------
    def add_stock(self, code: str, name: str = "") -> Stock:
        if code in self.stocks:
            return self.stocks[code]
        if code in self.candle_trades.occupied():
            # 한 종목은 한 방식으로만 운용한다(포지션 진실원이 계좌 하나뿐이다).
            raise ValueError("대금 양봉·구간 매매에서 운용 중인 종목입니다. 먼저 그 페이지에서 감시 중지·수동 전환하세요.")
        if code in self.manual_trades.occupied():
            raise ValueError("수동 매매 목록에 있는 종목입니다. 한 종목은 한 방식으로만 운용합니다"
                             "(보유 0이 되면 수동 매매에서 지운 뒤 추가하세요).")
        stock = Stock(
            code=code,
            name=name or code,
            machine=StateMachine(self.clock),
            config=AutoConfig(),
        )
        self.stocks[code] = stock
        stock.task = asyncio.create_task(self._tick_loop(stock))
        self._persist()
        if self._restoring:
            return stock
        self._log_transition(stock, None, "STOCK_ADDED")
        self._log(f"[{code}] 종목 추가됨")
        self.broadcast_status(code)
        lt = self.data.last_tick(code)
        if lt is not None:
            self.broadcast({"type": "tick", "tick": lt.model_dump()})
        return stock

    def remove_stock(self, code: str) -> None:
        if code in self.stocks:
            self._cancel_setup(self.stocks[code])
        stock = self.stocks.pop(code, None)
        if stock and stock.task:
            stock.task.cancel()
        self._persist()
        self._log(f"[{code}] 종목 제거됨", event="stock_removed", code=code,
                  from_state=stock.machine.state.value if stock else None)

    def get(self, code: str) -> Optional[Stock]:
        return self.stocks.get(code)

    # -- 영속화 (종목 + 자동매매 설정) ------------------------------------
    def _persist(self) -> None:
        if self._restoring:
            return
        data = {
            "stocks": [
                {"code": s.code, "name": s.name, "config": s.config.model_dump(),
                 "state": s.machine.state.value, "recovery_notice": s.recovery_notice,
                 **({"engine": s.engine.to_dict()} if self._carry_engine(s) else {})}
                for s in self.stocks.values()
            ]
        }
        try:
            self._state_path.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("상태 저장 실패(%s): %s", self._state_path, e)

    @staticmethod
    def _carry_engine(stock: Stock) -> bool:
        """다음 거래일로 이어갈(저장할) 자동매매 엔진이 있는가."""
        return (stock.machine.state == TradeState.AUTO_TRADING
                and stock.engine is not None and stock.engine.carryable)

    def _position_fn(self, stock: Stock):
        async def position_fn():
            """엔진이 평단·수량을 계좌 기준으로 보정할 때 쓰는 조회(블로킹 → 스레드)."""
            p = await asyncio.to_thread(self.broker.position, stock.code)
            return (p.quantity, p.avg_price) if p else None
        return position_fn

    def _load_state(self) -> Dict[str, dict]:
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except Exception as e:  # noqa: BLE001
            logger.warning("상태 로드 실패(%s): %s", self._state_path, e)
            return {}
        out: Dict[str, dict] = {}
        for s in raw.get("stocks", []) or []:
            code = str(s.get("code", "")).strip()
            if code:
                out[code] = s
        return out

    async def restore(self) -> None:
        """재시작 복원. 엔진 이력은 (장외 이월분 말고는) 복원하지 않는다.

        계좌에 보유가 있는 종목은 수동 매매 목록으로 넘긴다 — [상한가 매매]는 자동매매 전용이고,
        재시작 뒤 그 보유를 누가 어떻게 샀는지는 계좌만 안다. 보유가 없는 [상한가 매매] 종목은 대기로 둔다.
        """
        saved = self._load_state()
        positions = {}
        position_error = False
        try:
            positions = {p.code: p for p in await asyncio.to_thread(self.broker.all_positions)
                         if p.quantity > 0}
        except Exception:  # noqa: BLE001
            position_error = True
            logger.exception("[%s] 재시작 잔고 확인 실패", self.account)
            self.recovery_notice = "재시작 잔고 확인 실패 — 보유 종목·미체결을 계좌에서 직접 확인 필요"
            self._log(f"⚠️ {self.recovery_notice}")
        # 대금 양봉·수동 매매를 먼저 복원한다 — 그 종목의 잔고를 다른 목록으로 끌어오지 않도록.
        await self.candle_trades.restore(None if position_error else positions)
        self.manual_trades.restore(self.manual_trades.load_saved())
        self.bonus_trades.restore()
        occupied = self.candle_trades.occupied() | self.manual_trades.occupied()
        self._restoring = True
        to_manual: List[tuple] = []
        try:
            for code in dict.fromkeys([*saved, *positions]):
                if code in occupied:
                    continue
                entry = saved.get(code, {})
                name = entry.get("name") or ""
                if not name:
                    try:
                        name = await asyncio.to_thread(self.data.stock_name, code) or ""
                    except Exception:  # noqa: BLE001
                        pass
                state = entry.get("state")
                if code in positions:
                    if code in saved:
                        stock = self.add_stock(code, name)
                        self._restore_config(stock, entry)
                        if self._restore_carried(stock, entry, positions, position_error):
                            continue
                        self.stocks.pop(code, None)
                        if stock.task:
                            stock.task.cancel()
                    reasons = []
                    if state in (TradeState.AUTO_TRADING.value, TradeState.MONITOR.value):
                        reasons.append(f"저장된 {state} 자동 재개 안 함")
                    if entry.get("engine") and self.clock.is_open():
                        reasons.append("이월 자동매매는 장중 재시작 시 이어가지 않음")
                    reasons.append(f"계좌 잔량 {positions[code].quantity}주")
                    if code not in saved:
                        reasons.append("어느 목록에도 없던 보유")
                    to_manual.append((code, name, entry, state,
                                      "재시작 수동 인계: " + "; ".join(reasons)
                                      + ". 보유 종목·미체결을 확인하고 수동 관리하세요."))
                    continue
                stock = self.add_stock(code, name)
                self._restore_config(stock, entry)
                if self._restore_carried(stock, entry, positions, position_error):
                    continue
                reasons = []
                if state in (TradeState.AUTO_TRADING.value, TradeState.MONITOR.value):
                    reasons.append(f"저장된 {state} 자동 재개 안 함")
                if entry.get("engine") and self.clock.is_open():
                    reasons.append("이월 자동매매는 장중 재시작 시 이어가지 않음")
                if position_error:
                    reasons.append("계좌 잔고 확인 실패 — 보유가 있으면 [수동 전환]하세요")
                stock.machine.state = TradeState.IDLE
                stock.engine = None
                self._log_transition(stock, state, "SERVER_RESTORE")
                stock.recovery_notice = (
                    "재시작: " + "; ".join(reasons) + "." if reasons
                    else entry.get("recovery_notice", "")
                )
                if stock.recovery_notice:
                    logger.warning("[%s][%s] %s", self.account, code, stock.recovery_notice)
                    self._log(f"[{code}] ⚠️ {stock.recovery_notice}")
                self.broadcast_status(code)
        finally:
            self._restoring = False
        for code, name, entry, state, notice in to_manual:
            # 예전 [상한가 매매] 수동매매의 자동 손절 설정을 이어받는다(저장 파일의 옛 필드).
            cfg = entry.get("config") or {}
            try:
                pct = float(cfg.get("manual_stop_pct", 5.0))
            except (TypeError, ValueError):
                pct = 5.0
            self.manual_trades.add(code, name, "restore", notice,
                                   stop_enabled=bool(cfg.get("manual_stop_enabled")), stop_pct=pct)
            logger.warning("[%s][%s] %s", self.account, code, notice)
            self._log(f"[{code}] 상태 전환: {state or '-'} → MANUAL (원인: SERVER_RESTORE)",
                      event="state_transition", code=code, from_state=state, to_state="MANUAL",
                      reason="SERVER_RESTORE", market_phase=self.clock.phase.value)
            if state == TradeState.AUTO_TRADING.value:
                self._record_handoff(code, "SERVER_RESTORE", positions[code].quantity)
        self._persist()
        self._log(f"종목 복원: [상한가 매매] {len(self.stocks)}개, 수동 매매 {len(self.manual_trades.items)}개")

    def _restore_config(self, stock: Stock, entry: dict) -> None:
        cfg = entry.get("config")
        if cfg:
            # cfb3c04 판 저장본(ulc_sc3_tp_full 키가 있다)은 SC3 3차가 손절이 기본 꺼짐(0)이던 때
            # 설정 전체를 저장한 것이다. 사람이 끈 값이 아니므로 새 기본값(3%)으로 옮긴다.
            # 다음 저장부터는 그 키가 없어 사람이 0으로 둔 값은 그대로 남는다.
            if "ulc_sc3_tp_full" in cfg and not cfg.get("ulc_sc3_sl_last"):
                cfg = {k: v for k, v in cfg.items() if k != "ulc_sc3_sl_last"}
            try:
                stock.config = AutoConfig(**cfg)
            except Exception:  # noqa: BLE001
                self._log(f"[{stock.code}] 저장 설정 오류 — 기본 설정으로 복원")

    def _restore_carried(self, stock: Stock, entry: dict, positions: dict,
                         position_error: bool) -> bool:
        """장외 재시작이면 저장된 이월 엔진을 되살린다. 되살렸으면 True.

        장중 재시작은 종전대로 수동 인계한다 — 저장 이후 체결·주문 상황을 알 수 없다.
        장외에는 주문이 없으므로 마지막 저장(장 마감 시점) 그대로 이어갈 수 있다.
        계좌 확인에 실패했거나 보유가 없으면 이어가지 않는다.
        """
        data = entry.get("engine")
        if (not data or entry.get("state") != TradeState.AUTO_TRADING.value
                or self.clock.is_open() or position_error or stock.code not in positions):
            return False
        try:
            eng = UlcEngine.from_dict(stock.code, stock.config, data, log=self._log,
                                      position_fn=self._position_fn(stock))
        except Exception:  # noqa: BLE001 — 깨진 저장본은 수동 인계로
            logger.exception("[%s][%s] 이월 엔진 복원 실패", self.account, stock.code)
            return False
        stock.engine = eng
        stock.machine.state = TradeState.AUTO_TRADING
        stock.recovery_notice = self._carry_notice(eng)
        self._log_transition(stock, entry.get("state"), "SERVER_RESTORE_CARRY")
        self._log(f"[{stock.code}] {stock.recovery_notice}", event="auto_carry_restored",
                  code=stock.code, shares=eng.shares)
        self.broadcast_status(stock.code)
        return True

    @staticmethod
    def _carry_notice(eng: UlcEngine) -> str:
        return (f"자동매매 이월: 다음 장 시작에 이어감 (X={eng.x:,.0f}, Z={eng.z:,.0f}, "
                f"평단 {eng.avg_cost:,.0f}, {eng.shares}주, {eng.phase.value}). "
                "그만두려면 PUSH로 수동 전환")

    async def import_held(self) -> List[str]:
        """계좌(kt00018) 보유 종목 중 어느 목록에도 없는 것을 수동 매매로 가져온다. 추가 코드 반환."""
        try:
            positions = await asyncio.to_thread(self.broker.all_positions)
        except Exception as e:  # noqa: BLE001
            logger.warning("보유 종목 조회 실패: %s", e)
            raise ValueError("계좌 보유 종목을 조회하지 못했습니다.") from e
        added: List[str] = []
        taken = set(self.stocks) | self.candle_trades.occupied() | self.manual_trades.occupied()
        for p in positions:
            if p.quantity <= 0 or p.code in taken:
                continue
            name = ""
            try:
                name = await asyncio.to_thread(self.data.stock_name, p.code) or ""
            except Exception:  # noqa: BLE001
                name = ""
            self.manual_trades.add(p.code, name, "import")
            added.append(p.code)
        if added:
            self._log(f"보유 종목 가져오기: {len(added)}개 수동 매매에 추가 ({', '.join(added)})")
        return added

    # -- 수동 전환 ---------------------------------------------------------
    def _record_handoff(self, code: str, reason: str, qty) -> None:
        # 자동매매가 끝나 사람에게 넘어간 시점. 이벤트 로그는 결국 지워지므로 체결 기록 옆에 남긴다.
        try:
            self.trade_history.record_event({
                "code": code, "kind": "handoff", "strategy": "ulc", "reason": reason, "qty": qty,
            })
        except Exception:  # noqa: BLE001
            logger.exception("[%s] 인계 기록 실패", code)

    async def transfer_to_manual(self, code: str, reason: str = "USER_MANUAL", notice: str = "") -> dict:
        """[상한가 매매] 종목을 수동 매매 목록으로 옮긴다(어느 상태에서든). 되돌리기는 없다.

        순서: 셋업 취소 → 진행 중인 엔진 평가가 끝나길 기다려 엔진을 뗀다(새 주문 차단) →
        틱 루프를 끝내 시세 구독을 해제 → 계좌 잔고·미체결 확인 → 수동 매매에 올린다.
        엔진이 이미 낸 미체결 주문은 취소하지 않는다(나중 체결도 계좌 잔고로 반영된다) — 알림에 건수를 남긴다.
        """
        stock = self.stocks.get(code)
        if stock is None:
            raise KeyError(code)
        self._cancel_setup(stock)
        async with stock.engine_lock:
            previous = stock.machine.state
            had_engine = stock.engine is not None
            stock.engine = None
            stock.resume_pending = False
            if self.stocks.get(code) is stock:
                self.stocks.pop(code)
        await self._stop_tick(stock)
        self._persist()
        self.broadcast({"type": "stock_removed", "code": code})

        self.broker.invalidate()
        qty: Optional[int]
        try:
            qty = (await asyncio.to_thread(self.broker.position, code)).quantity
        except Exception:  # noqa: BLE001
            qty = None
        try:
            pending = len((await asyncio.to_thread(self.broker.unfilled_orders)).get(code) or [])
        except Exception:  # noqa: BLE001
            pending = 0
        self._log_transition(stock, previous, reason, to_state="MANUAL",
                             position_quantity=qty, position_verified=qty is not None)
        parts = [notice] if notice else []
        if previous == TradeState.AUTO_TRADING and had_engine and not notice:
            parts.append("상한가 자동매매에서 수동 전환")
        if qty is None:
            parts.append("계좌 잔고 확인 실패 — 계좌에서 직접 확인하세요")
        if pending:
            parts.append(f"미체결 주문 {pending}건이 남아 있습니다 — 체결·취소를 계좌에서 확인하세요")
        return self.manual_trades.add(code, stock.name, "ulc", ". ".join(parts))

    async def _stop_tick(self, stock: Stock) -> None:
        task, stock.task = stock.task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # -- 상태 직렬화 -------------------------------------------------------
    def status_of(self, code: str) -> Optional[StockStatus]:
        stock = self.stocks.get(code)
        if not stock:
            return None
        verified = True
        try:
            pos = self.broker.position(code)
        except Exception:  # noqa: BLE001
            pos = Position(code=code)
            verified = False
        return StockStatus(
            code=code,
            name=stock.name,
            state=stock.machine.state,
            config=stock.config,
            position=pos,
            position_verified=verified,
            recovery_notice=stock.recovery_notice,
            engine=stock.engine.view() if stock.engine is not None else None,
        )

    def broadcast_status(self, code: str) -> None:
        st = self.status_of(code)
        if st:
            self.broadcast({"type": "status", "status": st.model_dump()})

    # -- 주문체결(00) 이벤트 기반 포지션 갱신 -----------------------------
    def _on_order_fill(self, fill: Optional[dict]) -> None:
        self.broker.invalidate()
        if fill is None:
            if self._resync_task is None or self._resync_task.done():
                self._resync_task = asyncio.create_task(self._refresh_all_positions())
            return
        self.big_ticks.note_fill(fill)
        code = fill.get("code")
        if code and code in self.manual_trades.items:
            self.manual_trades.on_fill(fill)
            return
        if code and code not in self.stocks and code in self.candle_trades.items:
            self.candle_trades.on_fill(fill)
            asyncio.create_task(self.refresh_orders())
            return
        if not code or code not in self.stocks:
            return
        side = "매수" if fill.get("side") == "buy" else "매도"
        self._log(
            f"[{code}] 체결: {side} {fill.get('qty')}주 @ "
            f"{fill.get('price', 0):,.0f} (미체결 {fill.get('unfilled')})"
        )
        stock = self.stocks.get(code)
        rec = stock.auction if stock is not None else None
        if (fill.get("side") == "buy" and rec and rec.get("order_no")
                and str(fill.get("order_no") or "") == rec["order_no"]
                and stock.engine is None and stock.machine.state != TradeState.IDLE):
            # 장 시작 단일가 1차 체결 — 엔진이 생기면(시가 확인 뒤) 1차로 넘긴다.
            qty = int(fill.get("qty") or 0)
            rec["bought"] += qty
            rec["spent"] += qty * float(fill.get("price") or 0)
            asyncio.create_task(self._refresh_status(code))
            return
        if fill.get("side") == "buy" and stock is not None and self._unmanaged(stock):
            # 관리하는 자동매매가 없는데 매수가 체결됐다(늦게 체결된 주문, HTS 주문 등).
            # 그대로 두면 손절·익절 없이 남는다(2026-11-06 엠에스바이오) — 수동 매매로 옮긴다.
            if code not in self._adopting:
                self._adopting.add(code)
                asyncio.create_task(self._adopt_unmanaged_buy(code, fill))
            return
        # 자동매매 중이면 엔진 평단을 실체결가로 즉시 확정한다. 계좌 폴링을
        # 기다리면 그 사이 익절·손절이 낡은 추정 평단으로 판단된다.
        if stock is not None and stock.engine is not None:
            try:
                stock.engine.on_fill(
                    str(fill.get("side") or ""),
                    int(fill.get("qty") or 0),
                    float(fill.get("price") or 0.0),
                    str(fill.get("order_no") or ""),
                )
            except Exception:  # noqa: BLE001  (체결 통지가 엔진을 죽이지 않게)
                logger.exception("[%s] 엔진 체결 반영 실패", code)
        asyncio.create_task(self._refresh_status(code))
        asyncio.create_task(self.refresh_orders())

    @staticmethod
    def _unmanaged(stock: Stock) -> bool:
        """매수 체결을 받아 줄 엔진이 없는가: 대기(엔진 없음) 또는 진입 안 함(SKIP)으로 끝난 엔진."""
        eng = stock.engine
        if eng is None:
            return stock.machine.state == TradeState.IDLE
        return eng.phase == Phase.SKIPPED

    async def _adopt_unmanaged_buy(self, code: str, fill: dict) -> None:
        try:
            notice = (f"[상한가 매매] 자동매매가 관리하지 않는 매수 체결 {fill.get('qty')}주 @ "
                      f"{float(fill.get('price') or 0):,.0f} — 수동 매매로 옮김. 손절·익절을 설정하세요")
            self._log(f"[{code}] ⚠️ {notice}")
            await self.transfer_to_manual(code, "UNMANAGED_FILL", notice)
        except KeyError:
            pass  # 그 사이 지워졌거나 이미 옮겨짐
        except Exception:  # noqa: BLE001
            logger.exception("[%s] 관리 밖 체결 수동 인계 실패", code)
        finally:
            self._adopting.discard(code)

    async def _refresh_status(self, code: str) -> None:
        st = await asyncio.to_thread(self.status_of, code)
        if st:
            self.broadcast({"type": "status", "status": st.model_dump()})

    async def _refresh_all_positions(self) -> None:
        self._sync_state = "syncing"
        try:
            await asyncio.to_thread(self.broker.all_positions)
        except Exception as exc:
            self._sync_state = "error"
            self._log("재접속 후 잔고 확인 실패",
                      event="broker_resync", error_type=type(exc).__name__)
            for code in list(self.stocks):
                await self._refresh_status(code)
            await self.manual_trades.refresh_all()
            return
        self._sync_state = "ok"
        for code in list(self.stocks.keys()):
            if self.live:
                try:
                    name = await asyncio.to_thread(self.data.stock_name, code, refresh=True)
                    stock = self.stocks.get(code)
                    if stock is not None and name:
                        stock.name = name
                    tick = self.data.last_tick(code)
                    if stock is not None and tick is not None:
                        self.broadcast({"type": "tick", "tick": tick.model_dump()})
                except Exception:
                    pass  # 잔고 갱신은 시세 조회 실패와 독립적으로 전달한다.
            await self._refresh_status(code)
        await self.manual_trades.refresh_all()
        await self.refresh_orders()

    def connection_payload(self) -> dict:
        if not self.live:
            return {"auth": "demo", "rest": "demo", "stream": "demo", "sync": "demo"}
        return {**self.data.connection_status(), "sync": self._sync_state}

    async def _connection_loop(self) -> None:
        previous = None
        while True:
            status = self.connection_payload()
            if status != previous:
                self.broadcast({"type": "broker_connection", "status": status})
                previous = status
            if self._sync_state == "error" and status["auth"] == "ok" and status["stream"] == "connected":
                self._on_order_fill(None)
            await asyncio.sleep(2)

    # -- 미체결 주문 ------------------------------------------------------
    async def refresh_orders(self) -> None:
        """계좌 미체결 주문(ka10075)을 조회해 종목별로 브로드캐스트."""
        try:
            orders = await asyncio.to_thread(self.broker.unfilled_orders)
        except Exception as e:  # noqa: BLE001
            logger.warning("미체결 조회 실패: %s", e)
            return
        self.broadcast({"type": "orders", "orders": orders})

    async def _orders_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(5)
                if self.stocks or self.candle_trades.items or self.manual_trades.items:
                    await self.refresh_orders()
            except asyncio.CancelledError:
                break
            except Exception as e:  # noqa: BLE001
                logger.warning("미체결 루프 오류: %s", e)

    # -- 틱 루프 (종목별) --------------------------------------------------
    async def _tick_loop(self, stock: Stock) -> None:
        code = stock.code
        try:
            # aclosing: 수동 전환으로 끝낼 때 구독 해제(finally)가 즉시 돌게 한다 — 이어서
            # 수동 매매가 같은 종목 구독을 연다(시세 구독은 종목당 하나).
            async with aclosing(self.data.stream_ticks(code)) as ticks:
                async for tick in ticks:
                    self.broadcast({"type": "tick", "tick": tick.model_dump()})
                    if stock.machine.state == TradeState.AUTO_TRADING and stock.engine:
                        await self._run_engine_tick(stock, tick)
        except asyncio.CancelledError:
            pass

    async def _run_engine_tick(self, stock: Stock, tick: Tick) -> None:
        async with stock.engine_lock:
            # 준비 직후 평가한 캐시 틱과 그 이전의 대기열 틱은 재평가하지 않는다.
            if tick.received_ns and tick.received_ns <= stock.startup_tick_ns:
                return
            if stock.machine.state != TradeState.AUTO_TRADING:
                return
            # 이월 엔진은 장외(시간외 체결 틱 포함)에 판단하지 않고, 장 시작 후에도
            # 계좌 대조를 마칠 때까지 기다린다.
            if self.clock.phase != MarketPhase.OPEN or stock.resume_pending:
                return
            await self._evaluate_engine_tick(stock, tick)

    async def _evaluate_startup_tick(self, stock: Stock) -> None:
        """준비 중 소비된 최근 검증 틱을 재사용. 주문 재시도 루프 밖에서 실행."""
        async with stock.engine_lock:
            eng = stock.engine
            if (not self._setup_allowed(stock) or eng is None
                    or eng.phase != Phase.ACCUMULATING
                    or eng.order_sent
                    or eng.config.use_3min_bar_timing):
                return
            tick = self.data.last_tick(stock.code)
            age_ns = time.perf_counter_ns() - tick.received_ns if tick else -1
            valid = (tick is not None and tick.code == stock.code
                     and tick.open_verified and tick.open > 0 and tick.price > 0
                     and tick.received_ns > 0 and 0 <= age_ns <= 3_000_000_000
                     and session_open_epoch() <= tick.time <= chart_epoch())
            self._log(
                f"[{stock.code}] 준비 직후 틱 {'평가' if valid else '대기: 최근 검증 틱 없음'}",
                event="auto_startup_tick", code=stock.code, evaluated=valid,
                tick_age_ms=round(age_ns / 1_000_000, 3) if tick else None,
                tick_verified=tick.open_verified if tick else False,
            )
            if not valid:
                return
            stock.startup_tick_ns = tick.received_ns
            await self._evaluate_engine_tick(stock, tick)

    async def _evaluate_engine_tick(self, stock: Stock, tick: Tick) -> None:
        """엔진에 틱 1개를 흘린다.

        주문(broker.buy/sell)은 블로킹 HTTP + rate-limit 대기라 반드시
        to_thread로 내보낸다. 루프에서 직접 호출하면 주문이 나가는 동안 전
        종목의 틱 수신·WS 브로드캐스트·PING echo가 통째로 멈춘다.
        호출자는 engine_lock을 보유해야 한다(준비 직후 평가와 틱 루프 직렬화).
        """
        eng = stock.engine
        if eng is None:
            return
        # 첫 주문 전에만 계획 재검증. 보유 이후에는 분할 계획을 변경하지 않는다.
        if (self.live and eng.phase == Phase.ACCUMULATING
                and eng.shares == 0 and not eng.order_sent):
            if not tick.open_verified:
                return
            if eng.z != tick.open:
                old_z = eng.z
                eng.z = tick.open
                eng.setup()
                self._log(
                    f"[{stock.code}] 첫 매수 전 시가 보정: {old_z:,.0f} → {tick.open:,.0f}",
                    event="auto_open_revalidated", code=stock.code,
                    old_open=old_z, verified_open=tick.open, source="KRX_0B",
                    tick_time=tick.time, scenario=eng.scenario,
                )
        before_shares = eng.shares
        before_view = _engine_signature(eng)

        def ulc_ctx() -> dict:
            return {"scenario": eng.scenario, "x": eng.x, "z": eng.z, "exit": exit_settings(eng.config)}

        async def buy_fn(amount: int) -> float:
            trace = {"decision": time.perf_counter_ns(), "tick_received": eng.decision_tick_received_ns,
                     "open_received": stock.open_received_ns,
                     "setup_ready": stock.setup_ready_ns}
            token = order_trace.set(trace)
            result = None
            error_type = None
            try:
                limit = eng.order_limit
                ask3 = (limit <= 0 and eng.config.ulc_first_buy_ask3
                        and not any(leg.filled for leg in eng.legs))
                if limit > 0:
                    # 2차 이후: 목표가 IOC 지정가 — 되튄 가격에 사지 않는다.
                    result = await asyncio.to_thread(
                        self.broker.buy_limit, stock.code, int(amount // limit), limit, True)
                elif ask3:
                    # 1차: 매도 3호가 IOC — 미체결로 남아 엔진 종료 뒤 체결되지 않게.
                    result = await asyncio.to_thread(self.broker.buy_ask3, stock.code, amount, True)
                else:
                    result = await asyncio.to_thread(self.broker.buy, stock.code, amount)
                self.tag_order(result, "ulc", eng.order_reason, ulc_ctx())
                if not result.ok:
                    self._log(f"[{stock.code}] 자동매수 실패: {result.message}")
                elif limit > 0 or ask3:
                    eng.last_order_no = result.order_no or ""
                    if not hasattr(self.data, "on_order_fill"):
                        # 체결 통지가 없는 브로커(mock)는 주문 응답이 곧 체결 결과다.
                        eng.on_fill("buy", result.filled_qty, result.price, result.order_no or "")
                return result.price if result.ok else 0.0
            except (Exception, asyncio.CancelledError) as exc:
                error_type = type(exc).__name__
                raise
            finally:
                trace["returned"] = time.perf_counter_ns()
                order_trace.reset(token)
                record_event(
                    f"[{stock.code}] 자동매수 지연 계측",
                    event="auto_buy_timing", account=self.account, code=stock.code,
                    trace_id=f"{self.account}:{stock.code}:{trace['decision']}",
                    scenario=eng.scenario, amount_krw=amount,
                    order_no=result.order_no if result else None,
                    ok=result.ok if result else False, error_type=error_type,
                    http_attempted=bool(trace.get("http_start")),
                    **durations(trace),
                )

        async def sell_fn(qty: int) -> float:
            res = await asyncio.to_thread(self.broker.sell, stock.code, qty)
            self.tag_order(res, "ulc", eng.order_reason, ulc_ctx())
            return res.price if res.ok else 0.0

        await eng.on_tick(tick, buy_fn, sell_fn)

        changed = eng.shares != before_shares
        if eng.phase == Phase.DONE and stock.machine.state == TradeState.AUTO_TRADING:
            manual_handoff_reason = eng.manual_handoff_reason
            # 엔진의 믿음이 아니라 계좌로 청산을 확인한다. 부분체결·미체결로
            # 잔량이 남았는데 '청산 완료'라고 기록하면, 아무도 관리하지 않는
            # 포지션이 조용히 생긴다. 재매도를 자동으로 걸지는 않는다 —
            # 매도 주문이 아직 미체결일 수 있어 중복 매도 위험이 있다.
            # 잔량이 있거나 확인하지 못하면 수동 매매로 옮겨 사람이 인수하게 한다.
            self.broker.invalidate()
            try:
                pos = await asyncio.to_thread(self.broker.position, stock.code)
            except Exception:  # noqa: BLE001
                pos = None
            reason = "STOP_MANUAL_HANDOFF" if manual_handoff_reason else "ENGINE_DONE"
            notice = ""
            if manual_handoff_reason:
                qty = f"계좌 잔량 {pos.quantity}주" if pos is not None else "계좌 잔고 확인 실패"
                notice = (f"{manual_handoff_reason} 기준 도달 수동 인계: 자동 매도하지 않음. {qty}. "
                          "보유·미체결을 확인하고 수동 관리하세요")
            elif pos is None:
                notice = "자동매매 종료 수동 인계: 계좌 잔고 확인 실패. 보유·미체결을 확인하세요"
            elif pos.quantity > 0:
                notice = (f"자동매매 종료 — 계좌 잔량 {pos.quantity}주 남음(부분체결/미체결 가능). "
                          "수동 매매에서 확인 필요")
            if notice:
                self._log(f"[{stock.code}] ⚠️ {notice}")
                # 이 틱 평가가 engine_lock을 쥐고 있으므로 옮기기는 따로 돌린다(락이 풀린 뒤 진행).
                stock.engine = None
                asyncio.get_running_loop().create_task(
                    self.transfer_to_manual(stock.code, reason, notice))
                return
            previous = stock.machine.state
            stock.machine.on_position_flat()
            stock.engine = None
            self._log_transition(stock, previous, reason, position_quantity=0,
                                 position_verified=True)
            self._log(f"[{stock.code}] 자동매매 청산 완료(보유수량 0) → 대기")
            changed = True
        if not changed and stock.engine is eng and _engine_signature(eng) != before_view:
            # 수량은 그대로인데 시나리오·계획·단계가 바뀌었다(시가 보정, SKIP, 트레일링 시작 등) — 화면만 갱신.
            await self._refresh_status(stock.code)
        if changed:
            self._persist()
            # 주문이 나갔으면 포지션 캐시가 무효화된 상태다. broadcast_status는
            # 계좌 조회(블로킹 HTTP)를 탈 수 있으므로 스레드에서 캐시를 덥힌 뒤
            # 브로드캐스트한다(_refresh_status가 그 순서를 담당).
            await self._refresh_status(stock.code)

    # -- 상태 전이 이벤트 --------------------------------------------------
    async def push(self, code: str) -> Optional[str]:
        """PUSH. 대기 ↔ 감시를 오가고, 자동매매(이월 포함) 중이면 수동 매매로 옮긴다.

        반환: 새 상태 값, 수동 매매로 옮겼으면 "MANUAL", 종목이 없으면 None.
        """
        stock = self.stocks.get(code)
        if not stock:
            return None
        if stock.machine.state == TradeState.AUTO_TRADING:
            await self.transfer_to_manual(code, "PUSH")
            return "MANUAL"
        previous = stock.machine.state
        new_state = stock.machine.push()
        self._log_transition(stock, previous, "PUSH", source="push_action")
        if new_state == TradeState.IDLE:
            self._cancel_setup(stock)
            stock.engine = None
            # PUSH = 오늘 안 산다: 이미 낸 장 시작 단일가 1차는 취소한다. 취소 전에 체결됐거나 취소가
            # 실패해 나중에 체결되면 '엔진 없는 대기 종목의 매수 체결' 안전망이 수동 매매로 넘긴다.
            await self._cancel_auction_rest(stock, "PUSH")
        if new_state == TradeState.MONITOR:
            stock.recovery_notice = ""
        self._persist()
        self._log(f"[{code}] PUSH → {new_state.value}")
        self.broadcast_status(code)
        return new_state.value

    def set_config(self, code: str, config: AutoConfig) -> None:
        stock = self.stocks.get(code)
        if stock:
            stock.config = config
            self._persist()
            self.broadcast_status(code)

    # -- 장 이벤트 적용 (manager가 전 계좌에 대해 호출) --------------------
    def _cancel_setup(self, stock: Stock) -> None:
        if stock.setup_task is not None:
            stock.setup_task.cancel()
            stock.setup_task = None
            stock.recovery_notice = ""

    def _setup_allowed(self, stock: Stock) -> bool:
        return (self.stocks.get(stock.code) is stock
                and stock.machine.state == TradeState.AUTO_TRADING
                and self.clock.phase == MarketPhase.OPEN)

    async def _prepare_auto(self, stock: Stock) -> None:
        """종목별 독립 대기. 조회 시간까지 포함해 제한 시간이 지나면 수동 인계."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.AUTO_SETUP_TIMEOUT
        stock.setup_missing = ()
        try:
            while self._setup_allowed(stock):
                try:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    ok = await asyncio.wait_for(self._start_auto(stock), remaining)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"[{stock.code}] 기준가 조회 재시도: {type(exc).__name__}",
                              event="auto_setup_error", code=stock.code)
                    ok = False
                    if not isinstance(exc, asyncio.TimeoutError):
                        # 조회 예외면 무엇이 없는지 모르므로 폴링 간격으로 재시도한다.
                        stock.setup_missing = ()
                if not self._setup_allowed(stock):
                    return
                if ok:
                    stock.recovery_notice = ""
                    self.broadcast_status(stock.code)
                    self._persist()
                    # 주문은 셋업의 wait_for/재시도 범위에 포함하지 않는다.
                    await self._evaluate_startup_tick(stock)
                    return
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                wait = min(self.AUTO_SETUP_INTERVAL, remaining)
                wait_open = getattr(self.data, "wait_day_open", None)
                if stock.setup_missing == ("Z",) and wait_open is not None:
                    # 시가만 없으면 검증된 첫 체결이 들어오는 즉시 깨어난다.
                    await wait_open(stock.code, wait)
                else:
                    await asyncio.sleep(wait)
            if self._setup_allowed(stock):
                previous = stock.machine.state
                stock.machine.state = TradeState.IDLE
                stock.recovery_notice = "기준가 확인 시간 초과 — 자동매매 미시작, 수동 확인 필요"
                self._log_transition(stock, previous, "AUTO_SETUP_TIMEOUT")
                try:
                    diag = self.data.open_diagnostics(stock.code)
                except Exception:  # noqa: BLE001 — 진단 실패가 수동 인계를 막지 않게
                    diag = {}
                self._log(f"[{stock.code}] ⚠️ 자동매매 셋업 실패(기준가 확인 시간 초과) → 대기",
                          event="auto_setup_timeout", code=stock.code,
                          missing=list(stock.setup_missing), open_diag=diag)
                self.broadcast_status(stock.code)
                self._persist()
                rec = stock.auction
                if rec and rec.get("order_no"):
                    await self._cancel_auction_rest(stock, "AUTO_SETUP_TIMEOUT")
                    if rec["bought"] > 0:
                        if stock.setup_task is asyncio.current_task():
                            stock.setup_task = None  # 옮기기가 이 작업 자신을 취소하지 않게
                        await self.transfer_to_manual(
                            stock.code, "AUTO_SETUP_TIMEOUT",
                            f"시가 단일가 1차 {rec['bought']}주를 샀지만 자동매매를 시작하지 못함(기준가 확인 "
                            "시간 초과) — 손절·익절을 설정하세요")
        finally:
            if stock.setup_task is asyncio.current_task():
                stock.setup_task = None

    async def apply_market_open(self) -> None:
        if not self.live:
            # 데모(수동 장 시계)에는 동시호가가 없다 — [장 시작] 순간 시가 단일가 1차를 낸 것으로 흉내 낸다.
            today = now_kst().date().isoformat()
            for stock in list(self.stocks.values()):
                if self._auction_wanted(stock, today):
                    stock.auction = {"day": today, "status": "sending"}
                    await self._auction_order(stock)
        for stock in self.stocks.values():
            prev = stock.machine.state
            new = stock.machine.on_market_open()
            self._log_transition(stock, prev, "MARKET_OPEN")
            if prev == TradeState.AUTO_TRADING and stock.engine is not None:
                stock.resume_pending = True
                stock.recovery_notice = "이월 자동매매 재개 준비: 계좌 보유 확인 중 (주문 없음)"
                self._log(f"[{stock.code}] {stock.recovery_notice}",
                          event="auto_carry_wait", code=stock.code)
                stock.setup_task = asyncio.create_task(self._resume_carried(stock))
            elif prev == TradeState.MONITOR and new == TradeState.AUTO_TRADING:
                stock.recovery_notice = (
                    f"자동매매 준비: 기준가 확인 대기 중 (최대 {self.AUTO_SETUP_TIMEOUT:g}초, 주문 없음)")
                self._log(f"[{stock.code}] {stock.recovery_notice}",
                          event="auto_setup_wait", code=stock.code)
                stock.setup_task = asyncio.create_task(self._prepare_auto(stock))
            self.broadcast_status(stock.code)
        self._persist()

    def apply_market_close(self) -> None:
        for stock in self.stocks.values():
            self._cancel_setup(stock)
            stock.resume_pending = False
            previous = stock.machine.state
            if self._carry_engine(stock):
                # 보유 중인 자동매매는 끝내지 않고 다음 거래일에 그대로 이어간다.
                eng = stock.engine
                stock.recovery_notice = self._carry_notice(eng)
                self._log_transition(stock, previous, "MARKET_CLOSE_CARRY",
                                     shares=eng.shares, phase=eng.phase.value)
                self._log(f"[{stock.code}] {stock.recovery_notice}",
                          event="auto_carry", code=stock.code, shares=eng.shares,
                          avg_cost=eng.avg_cost, x=eng.x, z=eng.z)
            else:
                stock.machine.on_market_close()
                stock.engine = None
                self._log_transition(stock, previous, "MARKET_CLOSE")
            self.broadcast_status(stock.code)
        self._persist()
        if self.live:
            # 장중에 HTS·모바일로 낸 주문, 끊김 중 놓친 체결 통지를 그날 계좌 내역으로 채운다.
            self._start_account_sync([now_kst().strftime("%Y%m%d")])

    def apply_market_reset(self) -> None:
        for stock in list(self.stocks.values()):
            if (stock.machine.state == TradeState.AUTO_TRADING and stock.engine is not None
                    and stock.engine.shares > 0):
                self._start_transfer(stock.code, "MARKET_RESET")
                continue
            self._cancel_setup(stock)
            previous = stock.machine.state
            stock.machine.state = TradeState.IDLE
            stock.engine = None
            stock.resume_pending = False
            self._log_transition(stock, previous, "MARKET_RESET")
            self.broadcast_status(stock.code)
        self._persist()

    def _start_transfer(self, code: str, reason: str, notice: str = "") -> None:
        try:
            asyncio.get_running_loop().create_task(self.transfer_to_manual(code, reason, notice))
        except RuntimeError:
            # 이벤트 루프 밖(동기 호출): 목록만 옮길 수 없으니 엔진만 떼고 대기로 둔다.
            stock = self.stocks.get(code)
            if stock is not None:
                stock.engine = None
                stock.machine.state = TradeState.IDLE
                stock.recovery_notice = notice or "자동매매 중단 — 보유가 있으면 [수동 전환]하세요"

    async def _resume_carried(self, stock: Stock) -> None:
        """이월 엔진 재개: 당일 상한가를 받고 계좌 보유로 수량을 대조한다.

        잔고 조회에 실패하면 주문 없이 재시도하고, 제한 시간이 지나면 수동 인계한다.
        계좌에 보유가 없으면(밤사이 직접 매도) 이월을 끝낸다.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.AUTO_SETUP_TIMEOUT
        eng = stock.engine
        try:
            limits = await self._price_limits(stock)
            qty: Optional[int] = None
            while self._setup_allowed(stock) and stock.engine is eng:
                try:
                    self.broker.invalidate()
                    positions = await asyncio.to_thread(self.broker.all_positions)
                    qty = next((p.quantity for p in positions if p.code == stock.code), 0)
                    break
                except Exception as exc:  # noqa: BLE001
                    self._log(f"[{stock.code}] 이월 재개 잔고 확인 실패({type(exc).__name__})"
                              " — 주문 보류, 재시도", event="auto_carry_error", code=stock.code)
                if loop.time() >= deadline:
                    break
                await asyncio.sleep(self.AUTO_SETUP_INTERVAL)
            if not self._setup_allowed(stock) or stock.engine is not eng:
                return
            previous = stock.machine.state
            if qty is None:
                notice = "이월 자동매매 재개 실패(계좌 잔고 확인 시간 초과) — 수동 확인 필요"
                self._log(f"[{stock.code}] ⚠️ {notice}")
                stock.resume_pending = False
                if stock.setup_task is asyncio.current_task():
                    stock.setup_task = None
                await self.transfer_to_manual(stock.code, "AUTO_CARRY_TIMEOUT", notice)
                return
            elif qty <= 0:
                stock.machine.on_position_flat()
                stock.engine = None
                stock.recovery_notice = ""
                self._log_transition(stock, previous, "AUTO_CARRY_FLAT")
                self._log(f"[{stock.code}] 이월 종료: 계좌 보유 없음 → 대기")
            else:
                eng.begin_session(qty, float(limits["upper"]) if limits else 0.0)
                stock.recovery_notice = ""
                self._log(f"[{stock.code}] 이월 자동매매 재개 (X={eng.x:,.0f}, Z={eng.z:,.0f}, "
                          f"평단 {eng.avg_cost:,.0f}, {eng.shares}주, {eng.phase.value})",
                          event="auto_carry_resumed", code=stock.code, shares=eng.shares,
                          account_qty=qty)
            self.broadcast_status(stock.code)
            self._persist()
        finally:
            stock.resume_pending = False
            if stock.setup_task is asyncio.current_task():
                stock.setup_task = None

    # -- 장 시작 단일가 1차 --------------------------------------------------
    def _auction_wanted(self, stock: Stock, today: str) -> bool:
        return (stock.machine.state == TradeState.MONITOR and stock.config.ulc_first_buy_auction
                and (stock.auction is None or stock.auction.get("day") != today))

    async def _auction_loop(self) -> None:
        """(live) 09:00 ``ulc_auction_lead_sec``초 전에 MONITOR 종목의 시가 단일가 1차를 낸다."""
        while True:
            try:
                now = now_kst()
                open_at = now.replace(hour=9, minute=0, second=0, microsecond=0)
                near = now.weekday() < 5 and open_at - timedelta(minutes=3) <= now < open_at
                if (now.weekday() < 5 and open_at - timedelta(minutes=15) <= now < open_at - timedelta(minutes=3)
                        and self.clock.phase == MarketPhase.PRE_OPEN):
                    # 08:45~08:57: 감시 종목의 오늘 매매 방식(단기과열 등)을 미리 받아 둔다(날짜별 캐시) —
                    # 08:59:40 단일가 1차·개장 셋업이 REST 를 더 기다리지 않게.
                    for stock in list(self.stocks.values()):
                        if stock.machine.state == TradeState.MONITOR:
                            await self._single_price(stock)
                if near and self.clock.phase == MarketPhase.PRE_OPEN:
                    today = now.date().isoformat()
                    for stock in list(self.stocks.values()):
                        lead = timedelta(seconds=stock.config.ulc_auction_lead_sec)
                        if (self._auction_wanted(stock, today)
                                and open_at - lead <= now < open_at - timedelta(seconds=1)):
                            stock.auction = {"day": today, "status": "sending"}
                            asyncio.create_task(self._auction_order(stock))
                await asyncio.sleep(0.5 if near else 20)
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001
                logger.exception("시가 단일가 1차 루프 오류")
                await asyncio.sleep(5)

    async def _auction_order(self, stock: Stock) -> None:
        """예상체결가를 시가로 보고 진입·시나리오를 판단해 1차 금액 ÷ 예상가 수량을 상한가 지정가로 낸다.

        단일가는 한 가격에 모두 체결되므로 상한가 지정가는 '시가가 얼마로 정해지든 체결'되게 하는 장치다
        (실제 체결가 = 시가). 단일가에는 IOC 를 쓸 수 없어 일반 지정가다 — 못 산 잔량은 시가 확인 뒤
        취소한다. 예상가가 없거나 진입 안 함 조건이면 내지 않고, 개장 뒤 기존 1차 방식으로 산다.
        """
        code, rec = stock.code, stock.auction

        quote: Optional[dict] = None

        def give_up(status: str, why: str) -> None:
            rec["status"] = status
            # ka10001 응답 원문(raw)을 함께 남긴다 — 예상가가 0으로 온 까닭을 되짚는 근거.
            self._log(f"[{code}] 시가 단일가 1차 안 냄 — {why}. 개장 뒤 1차 방식으로",
                      event="auction_skip", code=code, reason=why, quote_raw=(quote or {}).get("raw"))

        single = await self._single_price(stock)
        if single:
            return give_up("skipped", f"단일가 매매 종목({single})")
        try:
            x = await asyncio.to_thread(self.data.prev_close, code)
            quote = await asyncio.to_thread(self.data.auction_quote, code)
        except Exception as exc:  # noqa: BLE001
            return give_up("failed", f"예상체결가 조회 실패({type(exc).__name__})")
        finally:
            # ka10001 조회 뒤에 다른 경로(ka10007·ka10095·0H)도 같은 시각에 원문을 남긴다. 주문 판단과
            # 무관하고, 주문은 REST 게이트에서 우선이라 이 조회가 단일가 주문을 늦추지 않는다.
            self._spawn_expected_probe(code)
        if quote is None:
            return give_up("failed", "예상체결가 조회 응답 없음")
        # 예상체결가는 실시간 0H(키움)를 쓴다 — ka10001 exp_cntr_pric 는 장전에 늘 빈 값이다.
        live = self.data.auction_expected(code)
        exp = float(live or quote.get("expected") or 0)
        upper = float(quote.get("upper") or 0)
        if not x or exp <= 0 or upper <= 0:
            return give_up("skipped", f"예상체결가·상한가 없음(X={x}, 예상가={exp:g}, 상한가={upper:g})")
        near = auction_boundary(stock.config, exp / float(x) - 1)
        if near is not None:
            # 시가 확정은 랜덤엔드·VI로 09:00 뒤로 밀리고 그동안 예상가가 1~2%p 움직인다 — 경계 근처면
            # 실제 시가로 시나리오·진입이 뒤집힐 수 있어 단일가에 걸지 않는다.
            return give_up("skipped", f"예상가 {exp:,.0f}(X {float(x):,.0f} 대비 {(exp / float(x) - 1) * 100:+.1f}%)가 "
                                      f"경계 {near * 100:g}% ±{stock.config.ulc_auction_margin * 100:g}%p 안")
        probe = UlcEngine(code=code, config=stock.config, x=float(x), z=exp, log=lambda _m: None)
        probe.setup()
        if probe.phase != Phase.ACCUMULATING:
            return give_up("skipped", f"예상가 {exp:,.0f}(X {float(x):,.0f} 대비 {(exp / float(x) - 1) * 100:+.1f}%)"
                           " 기준 진입 안 함 조건 — 개장 뒤 실제 시가로 다시 판단")
        amount = probe.legs[0].amount
        qty = int(amount // exp)
        if qty <= 0:
            return give_up("skipped", f"1차 금액 {amount:,}원으로 예상가 {exp:,.0f}원 1주도 못 삼")
        if stock.machine.state != TradeState.MONITOR or self.stocks.get(code) is not stock:
            rec["status"] = "cancelled"
            return
        result = await asyncio.to_thread(self.broker.buy_limit, code, qty, upper)
        self.tag_order(result, "ulc", "1차(시가 단일가)",
                       {"scenario": probe.scenario, "x": float(x), "z_expected": exp,
                        "exit": exit_settings(stock.config)})
        if not result.ok:
            return give_up("failed", f"주문 실패: {result.message}")
        rec.update(status="sent", order_no=result.order_no or "", amount=amount, qty=qty,
                   expected=exp, upper=upper, scenario=probe.scenario, bought=0, spent=0.0)
        if not hasattr(self.data, "on_order_fill") and result.filled_qty > 0:
            # 체결 통지가 없는 브로커(mock)는 주문 응답이 곧 체결 결과다.
            rec["bought"], rec["spent"] = result.filled_qty, result.filled_qty * result.price
        self._log(f"[{code}] 1차 시가 단일가 주문: {qty}주 상한가 {upper:,.0f} 지정가 — 예상체결가 "
                  f"{exp:,.0f} 기준 SC{probe.scenario}, {amount:,}원(체결가 = 시가)",
                  event="auction_order", code=code, order_no=rec["order_no"], qty=qty,
                  expected=exp, upper=upper, scenario=probe.scenario, amount=amount,
                  quote_raw=quote.get("raw"))
        if stock.machine.state != TradeState.MONITOR:
            await self._cancel_auction_rest(stock, "PUSH")  # 주문하는 사이 PUSH 됐다
        self.broadcast_status(code)

    def _spawn_expected_probe(self, code: str) -> None:
        task = asyncio.create_task(self._log_expected_probe(code))
        self._probe_tasks.add(task)
        task.add_done_callback(self._probe_tasks.discard)

    async def _log_expected_probe(self, code: str) -> None:
        """확인용: 예상체결가 다른 경로 원문 기록(event ``auction_probe``)."""
        try:
            probe = await asyncio.to_thread(self.data.expected_probe, code)
        except Exception as exc:  # noqa: BLE001
            probe = {"error": type(exc).__name__}
        if probe is None:
            return
        self._log(f"[{code}] 예상체결가 다른 경로 확인(ka10007·ka10095·실시간 0H) — 주문과 무관",
                  event="auction_probe", code=code, probe=probe)

    async def _cancel_auction_rest(self, stock: Stock, why: str) -> None:
        """시가 단일가 1차의 못 산 잔량을 취소한다(kt10003, 잔량 전부)."""
        rec = stock.auction
        if not rec or not rec.get("order_no") or rec.get("status") != "sent" or rec["bought"] >= rec["qty"]:
            return
        res = await asyncio.to_thread(self.broker.cancel_order, stock.code, rec["order_no"])
        if why == "PUSH":
            rec["status"] = "cancelled"
        text = (f"[{stock.code}] 시가 단일가 1차 잔량 취소({why}): {rec['bought']}/{rec['qty']}주 체결 — "
                + ("취소 접수" if res.ok else f"취소 안 됨: {res.message}"))
        self._log(text, event="auction_cancel", code=stock.code, reason=why, ok=res.ok,
                  order_no=rec["order_no"], bought=rec["bought"], qty=rec["qty"])

    async def _price_limits(self, stock: Stock) -> Optional[dict]:
        """당일 기준가·상한가. 미지원·실패는 None(엔진이 X*1.295로 근사)."""
        fetch = getattr(self.data, "price_limits", None)
        if fetch is None:
            return None
        try:
            return await asyncio.to_thread(fetch, stock.code)
        except Exception as exc:  # noqa: BLE001 — 상한가 조회 실패가 매매 준비를 막지 않게
            self._log(f"[{stock.code}] 상한가 조회 실패({type(exc).__name__}) — X*1.295로 근사",
                      event="auto_setup_limits_error", code=stock.code,
                      error_type=type(exc).__name__)
            return None

    async def _single_price(self, stock: Stock) -> str:
        """오늘 단일가 매매(30분마다 체결) 종목이면 사유, 아니면 "". 조회 실패는 연속 매매로 본다(로그만)."""
        fetch = getattr(self.data, "trading_status", None)
        if fetch is None:
            return ""
        try:
            info = await asyncio.to_thread(fetch, stock.code)
        except Exception as exc:  # noqa: BLE001
            self._log(f"[{stock.code}] 매매 방식(감리구분) 조회 실패({type(exc).__name__}) — 연속 매매로 보고 진행",
                      event="trading_status_error", code=stock.code, error_type=type(exc).__name__)
            return ""
        if not info:
            return ""
        if (stock.status_logged or "") != now_kst().date().isoformat():
            stock.status_logged = now_kst().date().isoformat()
            self._log(f"[{stock.code}] 매매 방식: 감리구분 {info.get('audit') or '-'}, 투자유의 {info.get('warning') or '-'}"
                      + (f" → 단일가 매매({info['single_price']})" if info.get("single_price") else ""),
                      event="trading_status", code=stock.code, audit=info.get("audit"),
                      warning=info.get("warning"), single_price=info.get("single_price") or "")
        return str(info.get("single_price") or "")

    async def _start_auto(self, stock: Stock) -> bool:
        """전일 종가 REST와 검증된 시가 캐시가 모두 준비되면 엔진을 만든다.

        키움 day_open은 0B 콜백이 채운 당일 캐시만 읽는다. 준비 재시도는
        시가 REST를 호출하지 않으며, 미확정 시가를 분봉으로 보완하지 않는다.
        """
        async def query(stage, fn, *args):
            try:
                return await asyncio.to_thread(fn, *args)
            except Exception as exc:
                self._log(
                    f"[{stock.code}] 셋업 조회 실패: {stage} ({type(exc).__name__})",
                    event="auto_setup_error", code=stock.code, stage=stage,
                    error_type=type(exc).__name__,
                )
                raise

        x_started = time.perf_counter_ns()
        x = await query("prev_close", self.data.prev_close, stock.code)
        x_finished = time.perf_counter_ns()
        # 상한가는 X가 아니라 공식 기준가로 정해진다. 제공자가 당일 캐시하므로
        # 첫 시도(대개 시가 대기 중)에만 REST가 나간다. 실패해도 셋업은 막지 않는다.
        limits = await self._price_limits(stock)
        single = await self._single_price(stock)
        z = await query("day_open", self.data.day_open, stock.code)
        self._log(f"[{stock.code}] 셋업 기준가 조회: X={x}, Z={z}",
                  event="auto_setup_prices", code=stock.code, stage="primary", x=x, z=z)
        if not x or not z:
            stock.setup_missing = tuple(key for key, value in (("X", x), ("Z", z)) if not value)
            self._log(f"[{stock.code}] 셋업 기준가 미확보: X={x}, Z={z}",
                      event="auto_setup_missing_prices", code=stock.code, x=x, z=z,
                      missing=list(stock.setup_missing))
            return False

        eng = UlcEngine(
            code=stock.code,
            config=stock.config,
            x=float(x),
            z=float(z),
            log=self._log,
            position_fn=self._position_fn(stock),
            limit_up=float(limits["upper"]) if limits else 0.0,
            single_price=single,
        )
        if limits and abs(limits["base"] - float(x)) >= 1:
            # 시간외(KRX·NXT)에서 가격이 움직여 마지막 거래가(X) ≠ 공식 기준가.
            self._log(f"[{stock.code}] X(전일 마지막 거래가) {float(x):,.0f} ≠ 기준가 "
                      f"{limits['base']:,.0f} — 상한가 도달 판단은 실제 상한가 "
                      f"{limits['upper']:,.0f}", event="auto_setup_after_hours_x",
                      code=stock.code, x=x, base=limits["base"], upper=limits["upper"])
        eng.setup()
        rec = stock.auction
        auction = bool(rec and rec.get("order_no") and rec.get("day") == now_kst().date().isoformat())
        if auction:
            # 시가가 정해졌다 — 단일가에서 못 산 잔량은 남기지 않는다(늦게 체결돼 관리 밖에 남는 것 방지).
            await self._cancel_auction_rest(stock, "OPEN")
        if not self._setup_allowed(stock):
            return False
        if auction:
            # 여기서 엔진을 붙일 때까지 await 가 없다 — 그 사이 체결은 rec 에 모두 들어와 있다.
            eng.adopt_auction(rec["order_no"], rec["amount"], rec["qty"], rec["bought"], rec["spent"])
        stock.setup_ready_ns = time.perf_counter_ns()
        source_clock = getattr(self.data, "open_received_ns", None)
        try:
            stock.open_received_ns = source_clock(stock.code) if source_clock else 0
        except Exception:
            # 계측 미지원은 매매 준비 실패 사유가 아니다.
            stock.open_received_ns = 0
        stock.engine = eng
        stock.startup_tick_ns = 0
        record_event(
            f"[{stock.code}] 자동매매 준비 시간", event="auto_setup_timing",
            account=self.account, code=stock.code, scenario=eng.scenario,
            prev_close_lookup_ms=round((x_finished - x_started) / 1_000_000, 3),
            **durations({"open_received": stock.open_received_ns,
                         "setup_ready": stock.setup_ready_ns}),
        )
        # 청산 설정은 종목마다 다를 수 있고 종목을 지우면 저장 파일에서도 사라진다 — 시작 시점 값을 남긴다.
        settings = exit_settings(eng.config)
        self._log(f"[{stock.code}] 자동매매 시작 (X={x:,.0f}, Z={z:,.0f}) — {describe_exit(settings)}",
                  event="message", code=stock.code, scenario=eng.scenario, x=x, z=z,
                  config=eng.config.model_dump())
        return True

    # -- 라이프사이클 -----------------------------------------------------
    def start(self) -> None:
        """live 계좌면 미체결 폴링 루프 기동."""
        if self.live and self._orders_task is None:
            self.data.start()
            self._orders_task = asyncio.create_task(self._orders_loop())
            self._auction_task = asyncio.create_task(self._auction_loop())
            self._connection_task = asyncio.create_task(self._connection_loop())
            self._start_account_sync()

    # 서버가 꺼져 있던 동안의 체결(HTS·모바일 주문, 재시작 중 놓친 통지)을 계좌 내역으로 채운다.
    ACCOUNT_SYNC_LOOKBACK = 5  # 기록이 없거나 오래됐을 때 되짚는 최대 평일 수(오늘 제외)

    def account_sync_days(self, today: Optional[str] = None) -> List[str]:
        """조회할 거래일(YYYYMMDD, 평일): 마지막 체결 기록일(그날도 일부만 받았을 수 있다) ~ 오늘.

        최대 ``ACCOUNT_SYNC_LOOKBACK`` 평일 전까지만. 휴장일은 빈 내역으로 끝난다.
        """
        from datetime import datetime, timedelta
        end = datetime.strptime(today, "%Y%m%d") if today else now_kst().replace(tzinfo=None)
        floor, n = end, 0
        while n < self.ACCOUNT_SYNC_LOOKBACK:
            floor -= timedelta(days=1)
            if floor.weekday() < 5:
                n += 1
        last = self.trade_history.last_day()
        start = max(floor.strftime("%Y%m%d"), last or "")
        days, d = [], end
        while d.strftime("%Y%m%d") >= start:
            if d.weekday() < 5:
                days.append(d.strftime("%Y%m%d"))
            d -= timedelta(days=1)
        return days[::-1]

    async def sync_account_orders(self, days: Optional[List[str]] = None) -> None:
        """계좌 주문체결내역(``Broker.order_history``)에서 체결 기록에 없는 주문을 채운다.

        조회는 스레드에서, 비교·저장은 체결 기록 스레드에서 한다 — 매매 경로·틱 루프를 막지 않는다.
        한 거래일 조회가 실패하면 그날 기록은 그대로 두고(이벤트 로그에만 남김) 다음 날로 넘어간다.
        """
        for day in days if days is not None else self.account_sync_days():
            try:
                orders = await asyncio.to_thread(self.broker.order_history, day)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[%s] %s 계좌 주문체결내역 조회 실패: %s", self.account, day, exc)
                record_event(f"{day} 계좌 주문체결내역 조회 실패 — 체결 기록 보충 건너뜀: {exc}",
                             account=self.account, event="account_order_sync", day=day, ok=False)
                continue
            if orders:
                self.trade_history.merge_account_orders(day, orders)

    def _start_account_sync(self, days: Optional[List[str]] = None) -> None:
        if self._account_sync_task is not None and not self._account_sync_task.done():
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # 이벤트 루프 밖(동기 호출)에서는 건너뛴다 — 다음 시작·장 마감에 채운다.
        self._account_sync_task = asyncio.create_task(self.sync_account_orders(days))

    async def close(self) -> None:
        tasks = [self._orders_task, self._resync_task, self._connection_task, self._account_sync_task,
                 self._auction_task]
        for stock in self.stocks.values():
            tasks.extend([stock.task, stock.setup_task])
        tasks = [t for t in tasks if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.candle_trades.close()
        await self.bonus_trades.close()
        await self.manual_trades.close()
        await self.data.close()
        self.big_ticks.close()
        await asyncio.to_thread(self.trade_history.close)


class AccountManager:
    """여러 계좌 Hub를 총괄. 시계와 WS 버스를 공유."""

    def __init__(self) -> None:
        self.configs = load_account_configs()
        self.live = any(c.provider == "kiwoom" for c in self.configs)
        # live: 실제 KST 시계 자동 / mock-only: 수동 토글
        self.clock = MarketClock(auto=self.live)
        self._clients: Set[asyncio.Queue] = set()
        self._clock_task: Optional[asyncio.Task] = None
        self.hubs: Dict[str, Hub] = {}
        for cfg in self.configs:
            self.hubs[cfg.id] = Hub(cfg, self.clock, self)
        from .bonus_issue import BonusWatcher
        self.bonus_watcher = BonusWatcher(self)
        logger.info("계좌 활성화: %s", ", ".join(f"{c.id}({c.label})" for c in self.configs))

    # -- WebSocket pub/sub -------------------------------------------------
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self._clients.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._clients.discard(q)

    def broadcast(self, msg: dict) -> None:
        for q in self._clients:
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                # 가득 차면 가장 오래된 메시지를 버리고 최신을 넣는다. 느린
                # 클라이언트는 중간이 비지만(틱은 최신이 중요) 연결은 유지된다.
                #
                # 예전처럼 큐를 _clients 에서 퇴출하면 안 된다: 그 큐를 기다리는
                # /ws 핸들러는 put 이 끊겨 q.get() 에서 영원히 잠들고, 소켓이
                # 좀비로 남았다. 메시지를 계속 흘려보내면 죽은 소켓은 다음
                # send_json 실패로 핸들러가 깨어나 unsubscribe 로 정리된다.
                try:
                    q.get_nowait()
                    q.put_nowait(msg)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass

    def _log(self, text: str) -> None:
        """계좌에 속하지 않는 전역 로그(장 이벤트 등)."""
        record_event(text)
        self.broadcast({"type": "log", "text": text})

    # -- 조회 --------------------------------------------------------------
    def get(self, account: str) -> Optional[Hub]:
        return self.hubs.get(account)

    def accounts_payload(self) -> List[dict]:
        return [
            {"id": c.id, "label": c.label,
             "live": c.provider == "kiwoom", "danger": c.danger,
             "recovery_notice": self.hubs[c.id].recovery_notice,
             "connection": self.hubs[c.id].connection_payload()}
            for c in self.configs
        ]

    # -- 라이프사이클 -----------------------------------------------------
    async def restore(self) -> None:
        for hub in self.hubs.values():
            await hub.restore()

    def start(self) -> None:
        for hub in self.hubs.values():
            hub.start()
        self.start_clock()
        self.bonus_watcher.start()

    # -- 장 이벤트 (공유 시계) ---------------------------------------------
    async def market_open(self) -> None:
        self.clock.open()
        self._log("📈 장 시작 (MARKET-OPEN)")
        for hub in self.hubs.values():
            await hub.apply_market_open()
        self.broadcast_market()

    def market_close(self) -> None:
        self.clock.reset()
        self._log("📉 장 종료 (MARKET-CLOSE) → 장전·대기 초기 상태로 리셋")
        for hub in self.hubs.values():
            hub.apply_market_close()
        self.broadcast_market()

    def market_reset(self) -> None:
        self.clock.reset()
        for hub in self.hubs.values():
            hub.apply_market_reset()
        self._log("⏮ 장 상태 초기화 (PRE_OPEN)")
        self.broadcast_market()

    def broadcast_market(self) -> None:
        self.broadcast({
            "type": "market",
            "phase": self.clock.phase.value,
            "auto": self.clock.auto,
        })

    # -- 실시간 KST 자동 시계 (live 모드) ----------------------------------
    def start_clock(self) -> None:
        if not self.live:
            return
        if self._clock_task is None:
            self._clock_task = asyncio.create_task(self._auto_clock_loop())

    async def _auto_clock_loop(self) -> None:
        last = self.clock.phase
        self._log(f"🕘 실시간 장 시계 시작 (현재 단계: {last.value})")
        self.broadcast_market()
        while True:
            try:
                await asyncio.sleep(5)
                cur = self.clock.phase
                if cur == last:
                    continue
                if last == MarketPhase.PRE_OPEN and cur == MarketPhase.OPEN:
                    await self.market_open()
                elif last == MarketPhase.OPEN and cur == MarketPhase.CLOSED:
                    self.market_close()
                else:
                    self.broadcast_market()
                last = cur
            except asyncio.CancelledError:
                break
            except Exception as e:  # noqa: BLE001
                self._log(f"⚠️ 장 시계 오류: {e}")


manager = AccountManager()
