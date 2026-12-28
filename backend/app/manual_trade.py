"""계좌별 수동 매매 관리자.

어떤 자동매매(ULC [상한가 매매], 대금 양봉, 구간)에서든 사람이 넘겨받은 종목과, 처음부터 사람이
직접 사고파는 종목을 한 목록에서 관리한다. 자동매매 화면에는 수동 매매가 없다 — 전환하면
종목이 원래 목록에서 빠지고 이 목록으로 옮겨진다(되돌리기는 없다: 보유 0이 되면 지우고
해당 화면에 새로 추가한다).

- 엔진이 없다. 보유·평단은 계좌 잔고(Broker.position)가 진실원이다. 그래서 전환 때 남아 있던
  엔진의 미체결 주문이 나중에 체결돼도 계산이 어긋나지 않는다(화면의 미체결 목록으로 보인다).
- 상태머신·MARKET-CLOSE와 무관하고, 재시작하면 목록을 그대로 복원한다. 계좌 보유 중 어느
  목록에도 없는 종목(HTS·모바일 매수 등)도 재시작·[보유 종목 가져오기] 때 이리로 들어온다.
- 자동 손절·익절(``ExitRule``)을 종목별로 켤 수 있다. 각각 '평단 대비 %' 또는 '가격 라인' 방식:
    손절  pct: 현재가 ≤ 평단 × (1 − x%)   price: 현재가 < 손절 라인
    익절  pct: 현재가 ≥ 평단 × (1 + y%)   price: 현재가 ≥ 익절 라인
  정규장 틱에서만 판단하고, 조건이 되면 보유 전량을 시장가로 한 번 판다. 주문을 보내면 손절·익절
  **둘 다** 꺼진다(재시작·미체결 중 다시 팔지 않게). 비율 방식의 기준 평단은 계좌 평단이라 수동으로
  더 사면 선도 따라 움직인다.
  익절을 '부분'(``partial``)으로 두면 익절 기준에서 보유의 절반만 팔고(``tp_stage`` 1), 나머지는 그 뒤
  고점 대비 −``trail_pct``% 또는 익절 기준가 재도달(되밀림) 중 먼저 오는 쪽에서 전량 판다. 손절은 계속 본다.
  ``final_pct``(>0)를 두면 트레일링 대신 평단 +``final_pct``% 이상에서 남은 전량을 판다(되밀림 매도 없음,
  손절은 계속 본다). ``final_trail``이면 둘을 함께 — +``final_pct``% 도달 또는 트레일링 매도선 중 먼저 오는 쪽.
  트레일링 바닥(``trail_floor``)은 절반 익절 기준가(``tp``, 기본) 또는 평단(``avg``, 본전) — 매도선 =
  max(고점 × (1 − t%), 바닥). 무상증자 매매 기본: +10% 절반 → 나머지는 +20% 전량 또는 고점 −10%(바닥 본전).
- 권리락 보정(무상증자): 권리락일부터 신주가 들어오기 전까지 계좌 평단(kt00018)은 권리락 전 값 그대로인데
  주가는 1/(1+배정)로 내려간다. 그대로 두면 손절이 잘못 발동하고 익절은 닿지 않는다. 그래서 이 기간엔
  평단을 (1+배정)으로 나눠 쓰고, 권리락 전에 정한 가격(손절·익절 라인, 절반 익절 기준가, 트레일링 고점)은
  권리락일 첫 판정 때 한 번 같은 비율로 나눈다(``ex_adj``). 보정은 권리락 전부터 들고 있던 수량에만 —
  보유가 그보다 늘면(신주 입고·권리락 뒤 매수) 또는 상장 예정일부터는 계좌 평단을 그대로 쓴다.
  일정은 무상증자 매매 카드(``BonusTradeManager.ex_rights``)에서 받는다.
- 한 종목은 한 방식으로만(``occupied``) — 다른 목록과 같은 종목을 함께 두지 않는다.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional

from .market_clock import now_kst
from .models import Position, Tick
from .trade_history import _day

if TYPE_CHECKING:
    from .hub import Hub

logger = logging.getLogger("bach.manual_trade")

# 어디서 넘어왔는가(화면 배지·로그용).
ORIGINS = {
    "added": "직접 추가",
    "ulc": "상한가 매매",
    "candle": "대금 양봉 매매",
    "zone": "구간 매매",
    "restore": "재시작 잔고",
    "import": "보유 종목 가져오기",
    "bonus": "무상증자 매매",
}


EXIT_MODES = ("pct", "price")
TRAIL_FLOORS = ("tp", "avg")


@dataclass
class ExitRule:
    """자동 손절 또는 익절 한 가지. mode="pct"면 평단 대비 %, "price"면 가격 라인.

    익절만: ``partial``이면 기준에서 절반 매도 후 나머지는 고점 −``trail_pct``% 트레일링(기준가 재도달 시 전량).
    ``final_pct``(>0)면 트레일링 대신 평단 +``final_pct``% 이상에서 나머지 전량. ``final_trail``이면 트레일링도 함께.
    ``trail_floor``: 트레일링 매도선의 바닥 — "tp"(절반 익절 기준가) / "avg"(평단, 본전).
    """
    enabled: bool = False
    mode: str = "pct"
    pct: float = 5.0
    price: float = 0.0
    partial: bool = False
    trail_pct: float = 5.0
    final_pct: float = 0.0
    final_trail: bool = False
    trail_floor: str = "tp"

    def trails(self) -> bool:
        """부분 익절 뒤 남은 수량에 트레일링 매도선이 있는가."""
        return self.partial and (self.final_pct <= 0 or self.final_trail)

    def trail_line(self, peak: float, tp_level: float, avg: float) -> float:
        """남은 수량의 트레일링 매도선 = max(고점 × (1 − t%), 바닥)."""
        floor = avg if self.trail_floor == "avg" and avg > 0 else tp_level
        return max(peak * (1 - self.trail_pct / 100), floor)

    def rest_text(self) -> str:
        """부분 익절 뒤 남은 수량을 파는 방식(로그·설명용)."""
        floor = "본전" if self.trail_floor == "avg" else "익절 기준가"
        trail = f"고점 −{self.trail_pct:g}%(바닥 {floor})"
        if self.final_pct > 0 and self.final_trail:
            return f"평단 +{self.final_pct:g}% 또는 {trail}"
        if self.final_pct > 0:
            return f"평단 +{self.final_pct:g}%"
        return f"{trail} 트레일링"

    def final_level(self, avg: float) -> Optional[float]:
        """부분 익절 뒤 남은 수량의 익절가(평단 +final_pct%). 트레일링 방식이면 None."""
        if not (self.partial and self.final_pct > 0 and avg > 0):
            return None
        return avg * (1 + self.final_pct / 100)

    def level(self, avg: float, side: str) -> Optional[float]:
        """발동 가격. 비율 방식은 평단이 있어야 정해진다."""
        if self.mode == "price":
            return self.price if self.price > 0 else None
        if avg <= 0:
            return None
        return avg * (1 - self.pct / 100) if side == "stop" else avg * (1 + self.pct / 100)

    def hit(self, price: float, avg: float, side: str) -> Optional[float]:
        """현재가가 조건을 넘었으면 발동 가격, 아니면 None. 손절 라인은 '미만', 나머지는 경계 포함."""
        level = self.level(avg, side)
        if not self.enabled or level is None:
            return None
        if side == "take_profit":
            return level if price >= level else None
        if self.mode == "price":
            return level if price < level else None
        return level if price <= level else None

    def to_dict(self) -> dict:
        return {"enabled": self.enabled, "mode": self.mode, "pct": self.pct, "price": self.price,
                "partial": self.partial, "trail_pct": self.trail_pct, "final_pct": self.final_pct,
                "final_trail": self.final_trail, "trail_floor": self.trail_floor}

    @classmethod
    def parse(cls, data: Optional[dict], side: str, default_pct: float) -> "ExitRule":
        """요청·저장값을 검사해 만든다. 잘못된 값이면 ValueError."""
        data = data or {}
        name = "손절" if side == "stop" else "익절"
        mode = str(data.get("mode") or "pct")
        if mode not in EXIT_MODES:
            raise ValueError(f"{name} 방식은 pct 또는 price 여야 합니다.")
        try:
            pct = float(data.get("pct", default_pct))
            price = float(data.get("price") or 0)
            trail = float(data.get("trail_pct") or 5.0)
            final = float(data.get("final_pct") or 0)
        except (TypeError, ValueError):
            raise ValueError(f"{name} 값은 숫자여야 합니다.") from None
        enabled = bool(data.get("enabled"))
        partial = side == "take_profit" and bool(data.get("partial"))
        floor = str(data.get("trail_floor") or "tp")
        if floor not in TRAIL_FLOORS:
            raise ValueError("트레일링 바닥은 tp 또는 avg 여야 합니다.")
        high = 100 if side == "stop" else 1000
        if not (0 < pct < high) and (enabled and mode == "pct"):
            raise ValueError(f"{name} 비율은 0 초과 {high}% 미만이어야 합니다.")
        if enabled and mode == "price" and price <= 0:
            raise ValueError(f"{name} 라인 가격을 정하세요.")
        if partial and enabled and not 0 < trail < 50:
            raise ValueError("트레일링 비율은 0 초과 50% 미만이어야 합니다.")
        if partial and enabled and not 0 <= final < 1000:
            raise ValueError("나머지 익절 비율은 0(트레일링) 이상 1000% 미만이어야 합니다.")
        if partial and enabled and final > 0 and mode == "pct" and final <= pct:
            raise ValueError("나머지 익절 비율은 절반 익절 비율보다 커야 합니다.")
        return cls(enabled=enabled, mode=mode, pct=pct if 0 < pct < high else default_pct,
                   price=max(0.0, price), partial=partial, trail_pct=trail if 0 < trail < 50 else 5.0,
                   final_pct=final if partial and 0 < final < 1000 else 0.0,
                   final_trail=partial and final > 0 and bool(data.get("final_trail")),
                   trail_floor=floor if partial else "tp")


@dataclass
class ManualItem:
    code: str
    name: str
    origin: str = "added"
    notice: str = ""
    created_at: str = ""
    stop: ExitRule = field(default_factory=lambda: ExitRule(pct=5.0))
    take_profit: ExitRule = field(default_factory=lambda: ExitRule(pct=10.0))
    task: Optional[asyncio.Task] = None
    exit_triggered: bool = False
    exit_checked_at: float = 0.0
    # 부분 익절 뒤(1): 절반을 판 익절 기준가와 그 뒤 고점. 재시작해도 이어 가도록 저장한다.
    tp_stage: int = 0
    tp_level: float = 0.0
    peak: float = 0.0
    # 파일에 마지막으로 쓴 고점과 그 시각(monotonic). 고점은 틱마다 오르므로 몇 초 간격으로 묶어 쓴다.
    peak_saved: float = 0.0
    peak_saved_at: float = 0.0
    # 권리락 보정 기록: {"ex_date", "factor", "qty"(권리락 전 보유 — 팔면 줄인다)}. 재시작해도 이어 간다.
    ex_adj: Optional[dict] = None
    # 손절·익절을 마지막으로 저장한 날. 권리락일 이후에 저장한 라인은 이미 권리락 후 가격이라 나누지 않는다.
    exits_day: str = ""


class ManualTradeManager:
    # 고빈도 틱마다 계좌 잔고를 조회하지 않는다(KiwoomBroker 2초 캐시와 별개로 한 번 더 줄인다).
    STOP_CHECK_SEC = 1.0
    # 부분 익절 뒤 고점 저장 간격. 저장하지 않으면 재시작 때 마지막 저장값으로 돌아가 매도선이 낮아진다
    # (2026-12-16 슈피겐코리아: 고점 14,300이 재시작으로 13,910이 돼 12/18 매도선 12,870 대신 본전에서 팔림).
    PEAK_SAVE_SEC = 5.0

    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        self.items: Dict[str, ManualItem] = {}
        self._path: Path = hub._state_path.with_suffix(".manual.json")
        self._restoring = False

    # -- 조회 ----------------------------------------------------------------
    def occupied(self) -> set[str]:
        return set(self.items)

    def payload(self, code: str) -> Optional[dict]:
        it = self.items.get(code)
        if it is None:
            return None
        verified = True
        try:
            pos = self.hub.broker.position(code)
        except Exception:  # noqa: BLE001
            pos = Position(code=code)
            verified = False
        avg = self.basis_avg(it, pos) if verified else 0.0
        adj = self._ex_active(it, pos) if verified else None
        return {
            "code": code, "name": it.name, "origin": it.origin, "notice": it.notice,
            "created_at": it.created_at,
            "exits": {
                side: {**rule.to_dict(), "level": rule.level(avg, side)}
                for side, rule in (("stop", it.stop), ("take_profit", it.take_profit))
            },
            "trailing": ({"tp_level": it.tp_level, "peak": it.peak,
                          "trail_pct": it.take_profit.trail_pct, "final_pct": it.take_profit.final_pct,
                          "final_level": it.take_profit.final_level(avg),
                          "final_trail": it.take_profit.final_trail,
                          "trail_floor": it.take_profit.trail_floor,
                          # 지금 트레일링 매도선(없으면 None) — 화면이 같은 계산을 되풀이하지 않게
                          "line": (it.take_profit.trail_line(it.peak, it.tp_level, avg)
                                   if it.take_profit.trails() else None)}
                         if it.tp_stage == 1 else None),
            # 권리락 보정 중이면 손절·익절이 쓰는 평단(계좌 평단 ÷ factor)
            "ex_adjust": ({"factor": adj["factor"], "ex_date": adj["ex_date"], "avg": avg}
                          if adj is not None else None),
            "position": pos.model_dump(), "position_verified": verified,
        }

    def list_payload(self) -> List[dict]:
        return [p for p in (self.payload(c) for c in list(self.items)) if p is not None]

    def broadcast(self, code: str) -> None:
        p = self.payload(code)
        if p is not None:
            self.hub.broadcast({"type": "manual_trade", "item": p})

    async def broadcast_async(self, code: str) -> None:
        # payload는 계좌 조회(블로킹 HTTP)를 탈 수 있어 스레드에서 만든다.
        p = await asyncio.to_thread(self.payload, code)
        if p is not None:
            self.hub.broadcast({"type": "manual_trade", "item": p})

    def _log(self, code: str, text: str, **fields) -> None:
        self.hub._log(f"[{code}] 수동매매: {text}", **({"event": "manual_trade", "code": code} | fields))

    # -- 영속화 --------------------------------------------------------------
    def persist(self) -> None:
        if self._restoring:
            return
        for it in self.items.values():
            it.peak_saved = it.peak
        data = {"items": [
            {"code": it.code, "name": it.name, "origin": it.origin, "notice": it.notice,
             "created_at": it.created_at,
             "stop": it.stop.to_dict(), "take_profit": it.take_profit.to_dict(),
             "tp_stage": it.tp_stage, "tp_level": it.tp_level, "peak": it.peak,
             **({"ex_adj": it.ex_adj} if it.ex_adj else {}),
             **({"exits_day": it.exits_day} if it.exits_day else {})}
            for it in self.items.values()
        ]}
        try:
            self._path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            logger.warning("수동 매매 상태 저장 실패(%s): %s", self._path, e)

    def load_saved(self) -> List[dict]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except Exception as e:  # noqa: BLE001
            logger.warning("수동 매매 상태 로드 실패(%s): %s", self._path, e)
            self.hub._log(f"⚠️ 수동 매매 상태 파일을 읽지 못했습니다: {self._path.name}")
            return []
        return [e for e in raw.get("items") or [] if str(e.get("code") or "").strip()]

    def restore(self, saved: List[dict]) -> None:
        """저장된 목록 복원(재시작). 계좌 잔고 끌어오기는 Hub.restore가 맡는다."""
        self._restoring = True
        try:
            for entry in saved:
                code = str(entry["code"]).strip()
                if code in self.items:
                    continue
                if "stop" not in entry and "stop_enabled" in entry:
                    # 이전 저장 형식: 평단 대비 자동 손절만 있었다.
                    entry = {**entry, "stop": {"enabled": entry.get("stop_enabled"), "mode": "pct",
                                               "pct": entry.get("stop_pct", 5.0)}}
                it = ManualItem(code=code, name=entry.get("name") or code,
                                origin=entry.get("origin") or "added",
                                notice=entry.get("notice", ""),
                                created_at=entry.get("created_at", ""),
                                stop=self._load_rule(code, entry.get("stop"), "stop", 5.0),
                                take_profit=self._load_rule(code, entry.get("take_profit"),
                                                            "take_profit", 10.0),
                                tp_stage=int(entry.get("tp_stage") or 0),
                                tp_level=float(entry.get("tp_level") or 0),
                                peak=float(entry.get("peak") or 0),
                                ex_adj=entry.get("ex_adj") or None,
                                exits_day=str(entry.get("exits_day") or ""))
                it.peak_saved = it.peak
                self.items[code] = it
                self._start_loop(it)
        finally:
            self._restoring = False

    def _load_rule(self, code: str, data, side: str, default_pct: float) -> ExitRule:
        try:
            return ExitRule.parse(data, side, default_pct)
        except ValueError:
            self.hub._log(f"[{code}] ⚠️ 저장된 자동 {'손절' if side == 'stop' else '익절'} 설정 오류 — 끔")
            return ExitRule(pct=default_pct)

    # -- 등록·제거 -----------------------------------------------------------
    def add(self, code: str, name: str = "", origin: str = "added", notice: str = "",
            stop_enabled: bool = False, stop_pct: float = 5.0,
            exits: Optional[tuple] = None) -> dict:
        """목록에 올린다. 이미 있으면 그대로(알림만 갱신). 다른 목록이 쓰는 종목은 거부.

        ``exits`` = (손절 ExitRule, 익절 ExitRule) — 처음부터 손절·익절을 정해 올릴 때(무상증자 매매).
        """
        existing = self.items.get(code)
        if existing is not None:
            if notice:
                existing.notice = notice
                self.persist()
                self.broadcast(code)
            return self.payload(code)
        if code in self.hub.stocks:
            raise ValueError("[상한가 매매] 목록에 있는 종목입니다. 그 화면에서 [수동 전환]하세요.")
        if code in self.hub.candle_trades.occupied():
            raise ValueError("대금 양봉·구간 매매에서 운용 중인 종목입니다. 그 화면에서 [수동 전환]하세요.")
        it = ManualItem(code=code, name=name or code, origin=origin, notice=notice,
                        created_at=now_kst().isoformat(timespec="seconds"),
                        stop=ExitRule(enabled=stop_enabled, mode="pct",
                                      pct=stop_pct if 0 < stop_pct < 100 else 5.0))
        if exits is not None:
            it.stop, it.take_profit = exits
        self.items[code] = it
        self._start_loop(it)
        self.persist()
        if not self._restoring:
            self._log(code, f"목록에 추가({ORIGINS.get(origin, origin)})"
                      + (f" — {notice}" if notice else ""), origin=origin)
            self.broadcast(code)
            lt = self.hub.data.last_tick(code)
            if lt is not None:
                self.hub.broadcast({"type": "tick", "tick": lt.model_dump()})
        return self.payload(code)

    async def remove(self, code: str) -> None:
        """목록에서 지운다. 계좌에 보유가 남았으면 거부(관리하지 않는 보유가 생기지 않게)."""
        it = self._get(code)
        self.hub.broker.invalidate()
        try:
            pos = await asyncio.to_thread(self.hub.broker.position, code)
        except Exception:  # noqa: BLE001
            raise ValueError("계좌 잔고를 확인하지 못해 지울 수 없습니다. 잠시 후 다시 시도하세요.")
        if pos.quantity > 0:
            raise ValueError(f"계좌에 {pos.quantity}주를 보유 중입니다. 전량 매도한 뒤 지우세요.")
        await self._stop_loop(it)
        self.items.pop(code, None)
        self.persist()
        self._log(code, "목록에서 지움")
        self.hub.broadcast({"type": "manual_trade_removed", "code": code})

    def set_exits(self, code: str, stop: Optional[dict], take_profit: Optional[dict]) -> dict:
        """자동 손절·익절 설정. 둘 다 켜져 있고 발동 가격을 알 수 있으면 손절 < 익절이어야 한다."""
        it = self._get(code)
        new_stop = ExitRule.parse(stop, "stop", 5.0)
        new_tp = ExitRule.parse(take_profit, "take_profit", 10.0)
        info = self._ex_pending(it)
        if info is not None and it.exits_day < info["ex_date"]:
            # 권리락 전에 저장한 라인을 고치지 않고 그대로 다시 저장한 쪽만 권리락 후 가격으로 바꾼다.
            for new, old in ((new_stop, it.stop), (new_tp, it.take_profit)):
                if new.mode == old.mode == "price" and new.price == old.price > 0:
                    new.price = round(new.price / (1 + info["ratio"]))
        if new_stop.enabled and new_tp.enabled:
            try:
                avg = self.basis_avg(it, self.hub.broker.position(code))
            except Exception:  # noqa: BLE001
                avg = 0.0
            lo, hi = new_stop.level(avg, "stop"), new_tp.level(avg, "take_profit")
            if lo is not None and hi is not None and lo >= hi:
                raise ValueError(f"손절 가격({lo:,.0f})은 익절 가격({hi:,.0f})보다 낮아야 합니다.")
        self._apply_exits(it, new_stop, new_tp)
        self.persist()
        self._log(code, f"자동 청산 설정 — {self.describe(it)}")
        self.broadcast(code)
        return self.payload(code)

    def _apply_exits(self, it: ManualItem, stop: ExitRule, take_profit: ExitRule) -> None:
        # 부분 익절 뒤 트레일링은 익절을 끄지 않는 한 이어 간다(비율·선을 고쳐도 남은 절반은 그대로 관리).
        it.stop, it.take_profit = stop, take_profit
        it.exits_day = self._today()
        if not take_profit.enabled:
            it.tp_stage, it.tp_level, it.peak = 0, 0.0, 0.0
        it.exit_triggered = False
        it.exit_checked_at = 0.0

    def replace_exits(self, code: str, stop: ExitRule, take_profit: ExitRule, why: str) -> None:
        """(무상증자 매매) 검사 없이 손절·익절을 통째로 바꾼다 — 수동 모드 전환·갭상승 매수 뒤 감시."""
        it = self._get(code)
        self._apply_exits(it, stop, take_profit)
        if not (stop.enabled or take_profit.enabled):
            it.tp_stage, it.tp_level, it.peak = 0, 0.0, 0.0
        self.persist()
        self._log(code, f"자동 청산 {why} — {self.describe(it)}")
        self.broadcast(code)

    # -- 권리락 보정 -----------------------------------------------------------
    @staticmethod
    def _today() -> str:
        return now_kst().date().isoformat()

    def _ex_info(self, code: str) -> Optional[dict]:
        bonus = getattr(self.hub, "bonus_trades", None)
        return bonus.ex_rights(code) if bonus is not None else None

    def _ex_period(self, code: str) -> Optional[dict]:
        """권리락일부터 신주 상장 전까지면 권리락 일정, 아니면 None."""
        info = self._ex_info(code)
        today = self._today()
        if (info is None or info["ratio"] <= 0 or not info["ex_date"] or today < info["ex_date"]
                or (info["listing_date"] and today >= info["listing_date"])):
            return None
        return info

    def _ex_pending(self, it: ManualItem) -> Optional[dict]:
        """권리락 기간인데 아직 보정 기록이 없으면(가격 라인을 나누기 전) 권리락 일정."""
        info = self._ex_period(it.code)
        if info is None or (it.ex_adj is not None and it.ex_adj.get("ex_date") == info["ex_date"]):
            return None
        return info

    def _held_before_ex(self, code: str, quantity: int, ex_date: str) -> int:
        """보유 수량 중 권리락 전부터 든 수량 — 권리락일 이후에 산 수량은 이미 권리락 후 가격이라 뺀다."""
        since = ex_date.replace("-", "")  # 체결 기록의 날짜는 YYYYMMDD
        bought = sum(row["qty"] for row in self.hub.trade_history.for_code(code)
                     if row["side"] == "buy" and _day(row["time"]) >= since)
        return max(0, quantity - bought)

    def _sync_ex_rights(self, it: ManualItem, pos: Position) -> None:
        """권리락일 첫 판정: 보정 기록을 만들고 권리락 전 가격들을 한 번 나눈다. 판 수량은 기록에서 줄인다."""
        info = self._ex_period(it.code)
        if info is None:
            return
        if self._ex_pending(it) is None:
            if 0 <= pos.quantity < it.ex_adj["qty"]:
                it.ex_adj["qty"] = pos.quantity  # 판 만큼 줄인다 — 다시 늘면 신주 입고·새 매수
                self.persist()
            return
        factor = 1 + info["ratio"]
        it.ex_adj = {"ex_date": info["ex_date"], "factor": factor, "qty": self._held_before_ex(it.code, pos.quantity, info["ex_date"])}
        moved = []
        for side, rule in (("손절", it.stop), ("익절", it.take_profit)):
            # 권리락일 이후에 저장한 라인은 보정된 차트를 보고 정한 가격이라 그대로 둔다.
            if it.exits_day < info["ex_date"] and rule.mode == "price" and rule.price > 0:
                old, rule.price = rule.price, round(rule.price / factor)
                moved.append(f"{side} 라인 {old:,.0f}→{rule.price:,.0f}")
        if it.tp_stage == 1:
            it.tp_level, it.peak = it.tp_level / factor, it.peak / factor
            moved.append(f"절반 익절 기준 →{it.tp_level:,.0f}")
        self.persist()
        self._log(it.code, f"권리락({info['ex_date']}, 1주당 {info['ratio']:g}주) — 권리락 전 보유 {it.ex_adj['qty']}주의 "
                           f"손절·익절 평단을 ÷{factor:g}로 계산"
                           + (f" ({info['listing_date']} 상장 전까지)" if info["listing_date"] else "")
                           + (f", {', '.join(moved)}" if moved else ""),
                  event="manual_ex_rights", factor=factor, quantity=pos.quantity)

    def _ex_active(self, it: ManualItem, pos: Position) -> Optional[dict]:
        """지금 평단을 나눠 써야 하면 보정 기록, 아니면 None."""
        adj = it.ex_adj
        if not adj or adj.get("qty", 0) <= 0 or pos.quantity <= 0 or pos.quantity > adj["qty"]:
            return None
        info = self._ex_info(it.code)
        today = self._today()
        if today < adj["ex_date"]:
            return None
        if info is not None and info["ex_date"] == adj["ex_date"] and info["listing_date"] \
                and today >= info["listing_date"]:
            return None
        return adj

    def basis_avg(self, it: ManualItem, pos: Position) -> float:
        """손절·익절이 쓰는 평단 — 권리락 보정 중이면 계좌 평단 ÷ (1+배정)."""
        adj = self._ex_active(it, pos)
        return pos.avg_price / adj["factor"] if adj is not None else pos.avg_price

    @staticmethod
    def describe(it: ManualItem) -> str:
        def one(rule: ExitRule, side: str) -> str:
            name = "손절" if side == "stop" else "익절"
            if not rule.enabled:
                return f"{name} 끔"
            if rule.mode == "price":
                text = f"{name} {rule.price:,.0f}원 {'미만' if side == 'stop' else '이상'}"
            else:
                text = f"{name} 평단 {'−' if side == 'stop' else '+'}{rule.pct:g}%"
            if rule.partial:
                text += f"(절반, 나머지 {rule.rest_text()})"
            return text
        return f"{one(it.stop, 'stop')}, {one(it.take_profit, 'take_profit')}"

    def clear_notice(self, code: str) -> dict:
        it = self._get(code)
        it.notice = ""
        self.persist()
        self.broadcast(code)
        return self.payload(code)

    # -- 틱·체결 -------------------------------------------------------------
    def _start_loop(self, it: ManualItem) -> None:
        if it.task is None or it.task.done():
            it.task = asyncio.create_task(self._tick_loop(it))

    async def _stop_loop(self, it: ManualItem) -> None:
        task, it.task = it.task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _tick_loop(self, it: ManualItem) -> None:
        try:
            # aclosing: 지울 때 구독 해제(finally)가 즉시 돌게 한다(시세 구독은 종목당 하나).
            async with aclosing(self.hub.data.stream_ticks(it.code)) as ticks:
                async for tick in ticks:
                    self.hub.broadcast({"type": "tick", "tick": tick.model_dump()})
                    if self.hub.clock.is_open():
                        self.hub.big_ticks.observe(it.code, tick, lambda: {
                            "list": "manual", "name": it.name, "origin": it.origin,
                            "tp_stage": it.tp_stage,
                        })
                    await self._run_exits(it, tick)
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            logger.exception("[%s] 수동 매매 틱 루프 오류", it.code)
            self._log(it.code, "⚠️ 틱 처리 오류 — 로그 확인 필요")

    async def _run_exits(self, it: ManualItem, tick: Tick) -> None:
        """자동 손절·익절. 조건 충족 시 계좌 보유수량 전량(부분 익절이면 절반)을 한 번만 주문."""
        if (not (it.stop.enabled or it.take_profit.enabled) or it.exit_triggered
                or not self.hub.clock.is_open() or tick.price <= 0):
            return
        now = time.monotonic()
        if it.tp_stage == 1 and tick.price > it.peak:
            it.peak = tick.price  # 고점은 매 틱 따라간다(잔고 조회 간격과 무관)
        if it.tp_stage == 1 and it.peak > it.peak_saved and now - it.peak_saved_at >= self.PEAK_SAVE_SEC:
            # 새 고점을 묶어 저장한다 — 마지막 고점 뒤 틱이 없더라도 장 마감·종료 때 close()가 쓴다.
            it.peak_saved_at = now
            self.persist()
        if now - it.exit_checked_at < self.STOP_CHECK_SEC:
            return
        it.exit_checked_at = now
        try:
            pos = await asyncio.to_thread(self.hub.broker.position, it.code)
        except Exception as exc:  # noqa: BLE001
            self._log(it.code, f"자동 청산 잔고 조회 실패: {type(exc).__name__}",
                      event="manual_stop_error", stage="position", error_type=type(exc).__name__)
            return
        self._sync_ex_rights(it, pos)
        if pos.quantity <= 0:
            return
        avg = self.basis_avg(it, pos)
        qty = pos.quantity
        side, level = "stop", it.stop.hit(tick.price, avg, "stop")
        rule = it.stop
        partial = False
        rest = ""  # 부분 익절 뒤 남은 수량을 파는 까닭: final(평단 +final%) / trail(트레일링 매도선)
        if level is None and it.tp_stage == 1:
            # 부분 익절 뒤: 평단 +final% 이상이면 남은 전량, 트레일링이면 매도선(max(고점 −t%, 바닥)) 이하에서
            # 남은 전량. 그 전엔 손절만 본다.
            rule = it.take_profit
            final = rule.final_level(avg)
            if final is not None and tick.price >= final:
                side, level, rest = "take_profit", final, "final"
            elif rule.trails():
                line = rule.trail_line(it.peak, it.tp_level, avg)
                if tick.price <= line:
                    side, level, rest = "take_profit", line, "trail"
            if rest:
                qty = await self._sellable(it.code, pos.quantity)
                if qty <= 0:
                    return
        elif level is None:
            side, level = "take_profit", it.take_profit.hit(tick.price, avg, "take_profit")
            rule = it.take_profit
            partial = level is not None and rule.partial and pos.quantity >= 2
            if partial:
                qty = pos.quantity // 2
        if level is None:
            return
        name = "손절" if side == "stop" else "익절"
        if partial:
            name = "부분 익절"
        elif rest == "final":
            name = "나머지 익절"
        elif rest == "trail":
            floor_avg = rule.trail_floor == "avg"
            trail = it.peak * (1 - rule.trail_pct / 100)
            name = ("트레일링 익절" if level <= trail else
                    "본전 매도(트레일링 바닥)" if floor_avg else "익절(기준가 되밀림)")
        if rest == "final":
            basis = f"평단 {avg:,.0f} +{rule.final_pct:g}% = {level:,.0f}"
        elif rest == "trail":
            floor_txt = f"평단 {avg:,.0f}" if rule.trail_floor == "avg" else f"익절 기준 {it.tp_level:,.0f}"
            basis = f"고점 {it.peak:,.0f} −{rule.trail_pct:g}% / {floor_txt} 중 높은 값 {level:,.0f}"
        elif rule.mode == "price":
            basis = f"{'손절' if side == 'stop' else '익절'} 라인 {level:,.0f}"
        else:
            basis = f"평단 {avg:,.0f} {'−' if side == 'stop' else '+'}{rule.pct:g}% = {level:,.0f}"

        # 주문 호출 동안 다음 틱이 중복 주문을 내지 못하게 먼저 잠근다.
        it.exit_triggered = True
        try:
            result = await asyncio.to_thread(self.hub.broker.sell, it.code, qty)
            self.hub.tag_order(result, "manual", f"수동 자동{name}",
                               {"exit": rule.to_dict(), "level": level, "avg": avg,
                                **({"peak": it.peak} if it.tp_stage == 1 else {})})
        except Exception as exc:  # noqa: BLE001
            it.exit_triggered = False
            self._log(it.code, f"⚠️ 자동 {name} 주문 오류 — 다음 틱에 재시도",
                      event="manual_stop_error", stage="sell", price=tick.price,
                      stop_price=level, quantity=qty, error_type=type(exc).__name__)
            return
        if not result.ok:
            it.exit_triggered = False
            self._log(it.code, f"⚠️ 자동 {name} 주문 실패 — 다음 틱에 재시도",
                      event="manual_stop_error", stage="sell", price=tick.price,
                      stop_price=level, quantity=qty)
            return

        self.hub.broker.invalidate()
        if partial:
            # 절반만 팔았다 — 남은 절반은 트레일링(또는 나머지 익절가)으로 관리한다(손절도 계속 본다).
            it.tp_stage, it.tp_level, it.peak = 1, level, tick.price
            it.exit_triggered = False
            self.persist()
            self._log(it.code,
                      f"자동 부분 익절: {qty}/{pos.quantity}주 시장가 매도 전송 (현재가 {tick.price:,.0f}, {basis}) "
                      f"— 나머지는 {rule.rest_text()}에서 매도",
                      event="manual_stop_triggered", side="take_profit_partial", price=tick.price,
                      stop_price=level, avg_price=avg, mode=rule.mode, pct=rule.pct, quantity=qty)
        else:
            # 시장가 주문이 미체결인 동안 재시작해도 같은 수량을 다시 팔지 않도록
            # 손절·익절을 둘 다 끈다(일회성).
            it.stop.enabled = False
            it.take_profit.enabled = False
            it.tp_stage, it.tp_level, it.peak = 0, 0.0, 0.0
            self.persist()
            self._log(it.code,
                      f"자동 {name}: {qty}주 시장가 매도 전송 (현재가 {tick.price:,.0f}, {basis}) "
                      "— 자동 손절·익절 해제",
                      event="manual_stop_triggered", side=side, price=tick.price, stop_price=level,
                      avg_price=avg, mode=rule.mode, pct=rule.pct, quantity=qty)
        await self.broadcast_async(it.code)
        await self.hub.refresh_orders()

    async def _sellable(self, code: str, held: int) -> int:
        """보유에서 아직 체결 안 된 매도 주문 수량을 뺀 것(부분 익절 매도가 미체결일 때 이중 매도 방지)."""
        try:
            orders = await asyncio.to_thread(self.hub.broker.unfilled_orders)
        except Exception:  # noqa: BLE001
            return held
        pending = 0
        for o in (orders or {}).get(code, []):
            if o.get("side") == "sell":
                pending += int(o.get("unfilled") or o.get("qty") or 0)
        return max(0, held - pending)

    def on_fill(self, fill: dict) -> None:
        code = fill.get("code")
        if code not in self.items:
            return
        side = "매수" if fill.get("side") == "buy" else "매도"
        self._log(code, f"체결: {side} {fill.get('qty')}주 @ {fill.get('price', 0):,.0f} "
                        f"(미체결 {fill.get('unfilled')})")
        loop = asyncio.get_running_loop()
        loop.create_task(self.broadcast_async(code))
        loop.create_task(self.hub.refresh_orders())

    async def refresh_all(self) -> None:
        for code in list(self.items):
            await self.broadcast_async(code)

    # -- 기타 ----------------------------------------------------------------
    def _get(self, code: str) -> ManualItem:
        it = self.items.get(code)
        if it is None:
            raise KeyError(code)
        return it

    async def close(self) -> None:
        for it in list(self.items.values()):
            await self._stop_loop(it)
        if any(it.peak > it.peak_saved for it in self.items.values()):
            self.persist()  # 저장 간격 안에 오른 마지막 고점
