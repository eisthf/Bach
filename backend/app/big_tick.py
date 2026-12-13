"""큰 체결 틱 관찰기 — 주문과 무관한 기록 전용.

구간 매매 아이디어("구간에 들어오면 바로 사지 말고 큰 매수 체결을 따라 사자")의 근거를 모으려고
대금 양봉·구간·수동 매매 종목의 틱 루프에서 큰 체결 묶음을 파일에 남긴다. 주문 규칙은 그대로다.

판정
- 체결 방향은 키움 0B FID 15(체결량) 부호(`Tick.side`): +1 매수 체결, −1 매도 체결. 0이면 버린다.
- 큰 시장가 주문 하나가 여러 호가를 쓸면 체결 메시지가 여러 개로 쪼개져 오므로, 같은 방향 체결을
  첫 틱부터 ``BURST_SEC``(1초) 동안 합쳐 한 묶음으로 본다.
- 기준 = 그 종목 최근 ``WINDOW_SEC``(10분) 묶음 금액의 중앙값(방향 무관). 묶음 금액이 기준의
  ``ratio``배 이상이고 ``min_amount`` 이상이면 기록한다. 표본이 ``MIN_SAMPLES``개 미만이면 기록하지 않는다.
  기준을 넉넉히 낮게 잡아 많이 남기고, 쓸 기준은 나중에 데이터로 고른다.
- 실전(live) 시계에서는 09:00~15:20 연속매매 체결만 본다(시가·종가 단일가 제외). VI 단일가는 알 수 없어
  직전 틱과의 간격(``gap_sec``)을 남긴다 — 정적 VI면 2분 넘게 비어 있다.

자기 체결
- 우리 주문의 체결도 0B에 찍힌다. 체결 통지(`note_fill`)가 0B보다 늦게 올 수 있어 기록은 묶음이 끝나고
  ``FLUSH_DELAY``(5초) 뒤에 쓰며, 그때 묶음 시간 ±``SELF_FILL_SEC``(3초) 안의 같은 종목 우리 체결을
  ``own_qty``(매수 +, 매도 −)·``own_amount``로 붙인다. 거를지는 읽는 쪽이 정한다.

파일: ``{BACH_LOG_DIR 또는 backend/logs}/bigticks/{계좌}.{YYYYMMDD}.jsonl`` (한 줄 = 한 묶음).
이후 가격 경로(5분·30분·종가·다음 날)는 실시간으로 계산하지 않고 분석할 때 분봉으로 붙인다.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import statistics
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, time as dtime
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Tuple

from .market_clock import now_kst
from .models import Tick

logger = logging.getLogger("bach.big_tick")

BURST_SEC = 1.0
WINDOW_SEC = 600.0
MIN_SAMPLES = 30
FLUSH_DELAY = 5.0
SELF_FILL_SEC = 3.0
SESSION_START = dtime(9, 0, 0)
SESSION_END = dtime(15, 20, 0)
DEFAULT_RATIO = 10.0
DEFAULT_MIN_AMOUNT = 30_000_000


def default_directory() -> Path:
    base = os.getenv("BACH_LOG_DIR") or (Path(__file__).resolve().parent.parent / "logs")
    return Path(base) / "bigticks"


@dataclass
class _Burst:
    side: int
    start: float          # monotonic
    end: float
    wall: datetime        # 첫 틱 벽시계(KST)
    gap_sec: Optional[float]
    ctx: dict
    amount: float = 0.0
    qty: float = 0.0
    ticks: int = 0
    price_first: float = 0.0
    price_last: float = 0.0
    day_amount: float = 0.0


@dataclass
class _Book:
    bursts: Deque[Tuple[float, float]] = field(default_factory=deque)  # (끝 시각, 금액)
    open: Dict[int, _Burst] = field(default_factory=dict)              # 방향 → 진행 중 묶음
    last_t: Optional[float] = None
    fills: Deque[Tuple[float, int, float, float]] = field(default_factory=deque)  # (시각, 방향, 수량, 가격)


class BigTickObserver:
    def __init__(self, account: str, *, live: bool, directory: Optional[Path] = None,
                 enabled: Optional[bool] = None, ratio: Optional[float] = None,
                 min_amount: Optional[float] = None) -> None:
        self.account = account
        self.live = live
        self.directory = directory if directory is not None else default_directory()
        self.enabled = (os.getenv("BIG_TICK_WATCH", "1") != "0") if enabled is None else enabled
        self.ratio = ratio if ratio is not None else float(os.getenv("BIG_TICK_RATIO") or DEFAULT_RATIO)
        self.min_amount = (min_amount if min_amount is not None
                           else float(os.getenv("BIG_TICK_MIN_AMOUNT") or DEFAULT_MIN_AMOUNT))
        self._books: Dict[str, _Book] = {}
        self._pending: List[Tuple[float, str, _Burst, float, float, int]] = []
        self._timer: Optional[asyncio.TimerHandle] = None
        self.written = 0

    # -- 입력 ------------------------------------------------------------------
    def observe(self, code: str, tick: Tick, ctx: Callable[[], dict],
                now: Optional[float] = None, wall: Optional[datetime] = None) -> None:
        """틱 하나. ``ctx``는 묶음이 시작될 때만 불러 매매 맥락(목록·단계·구간 등)을 찍는다."""
        if not self.enabled:
            return
        try:
            self._observe(code, tick, ctx, time.monotonic() if now is None else now,
                          wall or now_kst())
        except Exception:  # noqa: BLE001 — 관찰이 매매 틱 처리를 막지 않게 격리
            logger.exception("[%s] 큰 체결 관찰 오류", code)

    def _observe(self, code: str, tick: Tick, ctx: Callable[[], dict],
                 now: float, wall: datetime) -> None:
        if self.live and not (SESSION_START <= wall.time() < SESSION_END):
            return
        book = self._books.setdefault(code, _Book())
        self._close_stale(code, book, now)
        gap = None if book.last_t is None else now - book.last_t
        book.last_t = now
        if tick.side not in (1, -1) or tick.volume <= 0 or tick.price <= 0:
            return
        burst = book.open.get(tick.side)
        if burst is None:
            burst = _Burst(side=tick.side, start=now, end=now, wall=wall,
                           gap_sec=None if gap is None else round(gap, 1),
                           ctx=dict(ctx() or {}), price_first=tick.price)
            book.open[tick.side] = burst
            self._schedule()
        burst.end = now
        burst.amount += tick.price * tick.volume
        burst.qty += tick.volume
        burst.ticks += 1
        burst.price_last = tick.price
        burst.day_amount = tick.amount
        self.flush(now)

    def note_fill(self, fill: dict, now: Optional[float] = None) -> None:
        """우리 주문 체결(키움 00). 자기 체결 표시용."""
        if not self.enabled or not fill:
            return
        code = str(fill.get("code") or "")
        qty = float(fill.get("qty") or 0)
        if not code or qty <= 0:
            return
        side = 1 if fill.get("side") == "buy" else -1
        book = self._books.setdefault(code, _Book())
        t = time.monotonic() if now is None else now
        book.fills.append((t, side, qty, float(fill.get("price") or 0)))
        while book.fills and book.fills[0][0] < t - 60:
            book.fills.popleft()

    def forget(self, code: str) -> None:
        """종목이 목록을 떠날 때. 진행 중 묶음은 버리고(판정할 기준이 끊긴다) 대기 기록은 그대로 쓴다."""
        self._books.pop(code, None)

    # -- 판정·기록 -------------------------------------------------------------
    def _close_stale(self, code: str, book: _Book, now: float) -> None:
        for side, burst in list(book.open.items()):
            if now - burst.start >= BURST_SEC:
                del book.open[side]
                self._finalize(code, book, burst)

    def _finalize(self, code: str, book: _Book, burst: _Burst) -> None:
        while book.bursts and book.bursts[0][0] < burst.end - WINDOW_SEC:
            book.bursts.popleft()
        samples = len(book.bursts)
        median = statistics.median(a for _, a in book.bursts) if samples else 0.0
        book.bursts.append((burst.end, burst.amount))
        if samples < MIN_SAMPLES or median <= 0:
            return
        ratio = burst.amount / median
        if burst.amount < self.min_amount or ratio < self.ratio:
            return
        self._pending.append((burst.end + FLUSH_DELAY, code, burst, median, ratio, samples))

    def flush(self, now: Optional[float] = None, force: bool = False) -> None:
        """끝난 묶음을 판정하고, 자기 체결을 맞춰 볼 시간이 지난 기록을 파일에 쓴다."""
        now = time.monotonic() if now is None else now
        for code, book in self._books.items():
            self._close_stale(code, book, now)
        due = [p for p in self._pending if force or p[0] <= now]
        if not due:
            return
        self._pending = [p for p in self._pending if not (force or p[0] <= now)]
        for _, code, burst, median, ratio, samples in due:
            self._write(self._record(code, burst, median, ratio, samples))

    def _record(self, code: str, b: _Burst, median: float, ratio: float, samples: int) -> dict:
        own_qty = own_amount = 0.0
        book = self._books.get(code)
        for t, side, qty, price in (book.fills if book else ()):
            if b.start - SELF_FILL_SEC <= t <= b.end + SELF_FILL_SEC:
                own_qty += side * qty
                own_amount += qty * price
        rec = {
            "t": b.wall.isoformat(timespec="milliseconds"),
            "account": self.account,
            "code": code,
            "side": "buy" if b.side > 0 else "sell",
            "amount": round(b.amount),
            "qty": int(b.qty),
            "ticks": b.ticks,
            "price_first": b.price_first,
            "price_last": b.price_last,
            "ratio": round(ratio, 1),
            "median": round(median),
            "samples": samples,
            "gap_sec": b.gap_sec,
            "day_amount": round(b.day_amount),
            "own_qty": int(own_qty),
            "own_amount": round(own_amount),
        }
        rec.update(b.ctx)
        return rec

    def _write(self, rec: dict) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            day = rec["t"][:10].replace("-", "")
            path = self.directory / f"{self.account}.{day}.jsonl"
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self.written += 1
        except Exception:  # noqa: BLE001
            logger.exception("큰 체결 기록 쓰기 실패")

    def _schedule(self) -> None:
        """틱이 끊겨도 묶음 판정·기록이 밀리지 않게 한 번 더 깨운다."""
        if self._timer is not None and not self._timer.cancelled():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def fire() -> None:
            self._timer = None
            self.flush()
            if self._pending or any(b.open for b in self._books.values()):
                self._schedule()

        self._timer = loop.call_later(BURST_SEC + FLUSH_DELAY + 0.1, fire)

    def close(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self.flush(force=True)
