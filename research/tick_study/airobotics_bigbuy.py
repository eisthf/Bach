"""아이로보틱스(066430) 12/1 상한가 이후 눌림 구간에서 '큰 매수 체결 뒤 가격이 올랐는가' 조사(조회 전용).

틱 = ka10079 1틱 차트(fetch_tick_chart.py가 저장한 {code}_{day}_tick.json). 매수·매도 구분은 tick rule
추정(오르면 매수, 내리면 매도, 같으면 직전 방향 — 실제 부호 대비 약 90%).
큰 매수 = 1초 단위 추정 매수 체결 금액이 그 종목 최근 10분 '초별 체결 금액' 중앙값의 RATIO배 이상 & MIN_AMT 이상
(운영 big_tick.py와 같은 발상: 1초 합산·10분 중앙값). 시가·종가 단일가(09:00:00 이전·15:20 이후) 제외.
사용: python airobotics_bigbuy.py [ratio] [min_amount]
"""
import json
import statistics
import sys
from collections import defaultdict, deque
from pathlib import Path

HERE = Path(__file__).parent
CODE = "066430"
DAYS = ["20261202", "20261203", "20261204", "20261207", "20261208", "20261209", "20261210", "20261211"]
RATIO = float(sys.argv[1]) if len(sys.argv) > 1 else 10
MIN_AMT = float(sys.argv[2]) if len(sys.argv) > 2 else 30_000_000
HORIZONS = [60, 300, 1800]


def sec(tm):  # HHMMSS → 초
    return int(tm[:2]) * 3600 + int(tm[2:4]) * 60 + int(tm[4:6])


def load(day):
    p = HERE / f"{CODE}_{day}_tick.json"
    if not p.exists():
        return None
    rows = json.loads(p.read_text(encoding="utf-8"))
    out, prev, side = [], None, 0
    rows = [r for r in rows if r["cntr_tm"][8:] <= "153100"]  # 정규장만(시간외 단일가 제외)
    for r in rows:
        px, q, tm = abs(float(r["cur_prc"])), float(r["trde_qty"]), r["cntr_tm"][8:]
        if prev is not None:
            side = 1 if px > prev else -1 if px < prev else side
        prev = px
        out.append({"s": sec(tm), "tm": tm, "p": px, "q": q, "a": px * q, "side": side})
    return out


def fmt(s):
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def analyze(day, ticks, next_close):
    cont = [t for t in ticks if 9 * 3600 <= t["s"] < 15 * 3600 + 20 * 60 and t["tm"] != "090000"]
    per = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])  # 초 → [매수금액, 매도금액, 첫가, 끝가]
    for t in cont:
        b = per[t["s"]]
        if t["side"] > 0:
            b[0] += t["a"]
        elif t["side"] < 0:
            b[1] += t["a"]
        if not b[2]:
            b[2] = t["p"]
        b[3] = t["p"]
    secs = sorted(per)
    # 가격 경로(틱 단위) — 이후 가격 조회용
    path_s = [t["s"] for t in ticks]
    path_p = [t["p"] for t in ticks]
    import bisect

    def price_at(s):
        i = bisect.bisect_right(path_s, s) - 1
        return path_p[max(i, 0)]

    def extremes(s0, s1):
        i, j = bisect.bisect_right(path_s, s0), bisect.bisect_right(path_s, s1)
        seg = path_p[i:j] or [price_at(s0)]
        return max(seg), min(seg)

    close = ticks[-1]["p"]
    win = deque()
    events = []
    for s in secs:
        buy, sell, p0, p1 = per[s]
        while win and win[0][0] < s - 600:
            win.popleft()
        if len(win) >= 30:
            med = statistics.median(a for _, a in win)
            if buy >= MIN_AMT and med > 0 and buy / med >= RATIO:
                after = {h: price_at(s + h) / p1 - 1 for h in HORIZONS}
                hi, lo = extremes(s, s + 1800)
                events.append({"day": day, "s": s, "p": p1, "buy": buy, "sell": sell, "ratio": buy / med,
                               "after": after, "hi30": hi / p1 - 1, "lo30": lo / p1 - 1,
                               "close": close / p1 - 1,
                               "next": (next_close / p1 - 1) if next_close else None})
        win.append((s, buy + sell))
    return events


def main():
    data = {d: load(d) for d in DAYS}
    days = [d for d in DAYS if data[d]]
    print(f"큰 매수: 1초 추정 매수금액 ≥ 최근10분 초별 중앙값 {RATIO:g}배 & {MIN_AMT/1e6:,.0f}백만 이상\n")
    print("일자      시가   고가   저가   종가   틱수   거래대금(억)")
    for d in days:
        t = data[d]
        ps = [x["p"] for x in t]
        print(f"{d}  {ps[0]:>5,.0f} {max(ps):>6,.0f} {min(ps):>6,.0f} {ps[-1]:>6,.0f} {len(t):>6} "
              f"{sum(x['a'] for x in t)/1e8:>8.1f}")
    allev = []
    for i, d in enumerate(days):
        nxt = data[days[i + 1]][-1]["p"] if i + 1 < len(days) else None
        allev += analyze(d, data[d], nxt)
    print(f"\n큰 매수 {len(allev)}건")
    print("일자     시각      가격   매수(백만) 배율  같은초 매도  1분    5분   30분   30분내최고 30분내최저  당일종가  다음날종가")
    for e in allev:
        a = e["after"]
        nx = f"{e['next']*100:+6.1f}%" if e["next"] is not None else "    -  "
        print(f"{e['day']} {fmt(e['s'])} {e['p']:>6,.0f} {e['buy']/1e6:>8.0f} {e['ratio']:>5.0f} {e['sell']/1e6:>8.0f}  "
              f"{a[60]*100:+5.1f}% {a[300]*100:+5.1f}% {a[1800]*100:+5.1f}%  {e['hi30']*100:+6.1f}%  {e['lo30']*100:+6.1f}%  "
              f"{e['close']*100:+6.1f}%  {nx}")
    if allev:
        for h in HORIZONS:
            v = [e["after"][h] for e in allev]
            up = sum(1 for x in v if x > 0)
            print(f"{h//60:>3}분 뒤 평균 {statistics.mean(v)*100:+.2f}%  중앙 {statistics.median(v)*100:+.2f}%  오름 {up}/{len(v)}")
        v = [e["close"] for e in allev]
        print(f"당일 종가까지 평균 {statistics.mean(v)*100:+.2f}%  중앙 {statistics.median(v)*100:+.2f}%")
    json.dump(allev, open(HERE / f"{CODE}_bigbuy_events.json", "w", encoding="utf-8"), ensure_ascii=False)


if __name__ == "__main__":
    main()
