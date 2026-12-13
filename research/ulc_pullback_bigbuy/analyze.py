"""3단계: 눌림 구간 진입 때 '즉시 매수' vs '큰 매수 체결 추종'을 비교한다(조회 전용 데이터, 가상 매수).

매수·매도 구분은 tick rule 추정(오르면 매수, 내리면 매도, 같으면 직전 방향 — 실제 부호 대비 약 90%).
큰 매수 = 1초 추정 매수금액 ≥ 그날 최근 10분 '초별 체결금액' 중앙값 × RATIO & ≥ MIN_AMT (표본 30초 이상).
시가 단일가 첫 틱과 15:20 이후는 묶음에서 뺀다.

진입 방식 (사건마다 관찰일 D5~D9 중 구간 진입일만, 한 번만 산다):
  A    즉시: 첫 구간 안 틱 가격에 매수(지금 엔진 규칙)
  B0   큰 매수가 나온 1초 안에 가격이 구간을 건드렸으면 그 초 마지막 가격에 매수(상한 없음)
  B60  큰 매수 직전 60초 안에 구간 안 체결이 있었으면 그 초 마지막 가격에 매수(상한 없음)
  Bcap B60이되 매수가 ≤ 구간 상단×1.01일 때만(넘으면 다음 신호를 기다림)
결과: 매수가 대비 그날 종가·D+1·D+3 종가, 매수 후 D+3까지 최고(MFE)·최저(MAE).
"""
import bisect
import json
import statistics
import sys
from collections import defaultdict, deque
from pathlib import Path

HERE = Path(__file__).parent
TICK_FROM = "20261116"
SETS = [(10, 30_000_000), (10, 10_000_000), (5, 10_000_000), (20, 50_000_000)]


def load_ticks(code, day):
    p = HERE / "ticks" / f"{code}_{day}.json"
    if not p.exists():
        return None
    rows = [r for r in json.loads(p.read_text(encoding="utf-8")) if r["cntr_tm"][8:] <= "153100"]
    out, prev, side = [], None, 0
    for r in rows:
        px, q, tm = abs(float(r["cur_prc"])), float(r["trde_qty"]), r["cntr_tm"][8:]
        if prev is not None:
            side = 1 if px > prev else -1 if px < prev else side
        prev = px
        s = int(tm[:2]) * 3600 + int(tm[2:4]) * 60 + int(tm[4:6])
        out.append((s, px, q, side))
    return out


def seconds(ticks):
    """초 → [매수금액, 총금액, 최저가, 최고가, 마지막가]. 첫 틱(시가 단일가)·15:20 이후 제외."""
    per = {}
    for i, (s, px, q, side) in enumerate(ticks):
        if i == 0 or s >= 15 * 3600 + 20 * 60:
            continue
        b = per.setdefault(s, [0.0, 0.0, px, px, px])
        if side > 0:
            b[0] += px * q
        b[1] += px * q
        b[2], b[3], b[4] = min(b[2], px), max(b[3], px), px
    return per


def big_buys(per, ratio, min_amt):
    win, out = deque(), []
    for s in sorted(per):
        buy, tot, lo, hi, last = per[s]
        while win and win[0][0] < s - 600:
            win.popleft()
        if len(win) >= 30:
            med = statistics.median(a for _, a in win)
            if buy >= min_amt and med > 0 and buy / med >= ratio:
                out.append((s, last, lo, hi, buy, buy / med))
        win.append((s, tot))
    return out


def hms(s):
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def outcome(daily, days, code, day, s, price, ticks):
    """매수가 대비 그날 종가·D+1·D+3 종가, D+3까지 최고·최저."""
    i = days.index(day)
    after = [t for t in ticks if t[0] >= s]
    hi = max(t[1] for t in after) if after else price
    lo = min(t[1] for t in after) if after else price
    res = {"close0": daily[day][code][3] / price - 1}
    for k in (1, 3):
        if i + k < len(days) and code in daily[days[i + k]]:
            res[f"close{k}"] = daily[days[i + k]][code][3] / price - 1
            for j in range(1, k + 1):
                hi, lo = max(hi, daily[days[i + j]][code][1]), min(lo, daily[days[i + j]][code][2])
        else:
            res[f"close{k}"] = None
    res["mfe"], res["mae"] = hi / price - 1, lo / price - 1
    return res


def run(events, daily, days, ratio, min_amt, verbose=False):
    trades = {m: [] for m in ("A", "B0", "B60", "Bcap")}
    rows = []
    for e in events:
        code, (zlo, zhi) = e["code"], e["zone"]
        got = {}
        missing = False
        for day in e["enter_days"]:
            ticks = load_ticks(code, day)
            if not ticks:
                missing = True
                continue
            ts = [t[0] for t in ticks]
            if "A" not in got:
                for (s, px, q, side) in ticks:
                    if zlo <= px <= zhi:
                        got["A"] = (day, s, px, ticks)
                        break
            per = seconds(ticks)
            # 구간 안 체결 시각(B60용)
            inz = [t[0] for t in ticks if zlo <= t[1] <= zhi]
            for (s, last, lo, hi, buy, r) in big_buys(per, ratio, min_amt):
                touched = lo <= zhi and hi >= zlo
                k = bisect.bisect_right(inz, s) - 1
                recent = k >= 0 and inz[k] >= s - 60
                if "B0" not in got and touched:
                    got["B0"] = (day, s, last, ticks, buy, r)
                if recent or touched:
                    if "B60" not in got:
                        got["B60"] = (day, s, last, ticks, buy, r)
                    if "Bcap" not in got and last <= zhi * 1.01:
                        got["Bcap"] = (day, s, last, ticks, buy, r)
        row = {"ev": e, "missing": missing}
        for m, g in got.items():
            day, s, px, ticks = g[:4]
            o = outcome(daily, days, code, day, s, px, ticks)
            o.update({"day": day, "s": s, "price": px})
            if len(g) > 4:
                o.update({"buy": g[4], "ratio": g[5]})
            trades[m].append(o)
            row[m] = o
        rows.append(row)
    return trades, rows


def pct(x):
    return "   -  " if x is None else f"{x * 100:+6.1f}%"


def summary(trades, n_events):
    print(f"{'방식':5} {'매수':>4}  {'당일종가':>8} {'D+1종가':>8} {'D+3종가':>8} {'D+3 오름':>8} {'MFE중앙':>8} {'MAE중앙':>8}")
    for m, ts in trades.items():
        if not ts:
            print(f"{m:5} {0:>4}/{n_events}")
            continue
        c0 = [t["close0"] for t in ts]
        c1 = [t["close1"] for t in ts if t["close1"] is not None]
        c3 = [t["close3"] for t in ts if t["close3"] is not None]
        up3 = f"{sum(1 for x in c3 if x > 0)}/{len(c3)}" if c3 else "-"
        print(f"{m:5} {len(ts):>4}/{n_events}  {pct(statistics.mean(c0))}  {pct(statistics.mean(c1) if c1 else None)}  "
              f"{pct(statistics.mean(c3) if c3 else None)}  {up3:>8} {pct(statistics.median(t['mfe'] for t in ts))}  "
              f"{pct(statistics.median(t['mae'] for t in ts))}")


def main():
    events = json.load(open(HERE / "events.json", encoding="utf-8"))
    daily = json.load(open(HERE / "daily.json", encoding="utf-8"))
    days = sorted(daily)
    events = [e for e in events if e["pullback"] and e["watch"] and e["watch"][0] >= TICK_FROM and e["enter_days"]]
    print(f"구간 진입 사건 {len(events)}건 (평균은 매수가 대비 단순 수익률, 비용 제외)\n")
    for ratio, min_amt in SETS:
        trades, rows = run(events, daily, days, ratio, min_amt)
        print(f"== 큰 매수 기준: 평소 {ratio}배 & {min_amt / 1e6:,.0f}백만 이상")
        summary(trades, len(events))
        # 같은 사건에서 A와 Bcap 비교(둘 다 산 사건), 큰 매수 유무에 따른 A 성과
        both = [r for r in rows if "A" in r and "Bcap" in r and r["A"]["close3"] is not None and r["Bcap"]["close3"] is not None]
        if both:
            d = [r["Bcap"]["close3"] - r["A"]["close3"] for r in both]
            dp = [r["Bcap"]["price"] / r["A"]["price"] - 1 for r in both]
            print(f"  둘 다 산 {len(both)}건: Bcap 매수가가 A보다 평균 {statistics.mean(dp)*100:+.1f}%, "
                  f"D+3 수익률 차 평균 {statistics.mean(d)*100:+.1f}%p")
        with_b = [r["A"]["close3"] for r in rows if "A" in r and "B60" in r and r["A"]["close3"] is not None]
        no_b = [r["A"]["close3"] for r in rows if "A" in r and "B60" not in r and r["A"]["close3"] is not None]
        if with_b and no_b:
            print(f"  A(즉시)의 D+3: 구간에서 큰 매수 나온 사건 {len(with_b)}건 평균 {statistics.mean(with_b)*100:+.1f}% / "
                  f"안 나온 사건 {len(no_b)}건 평균 {statistics.mean(no_b)*100:+.1f}%")
        print()
    # 사건별 상세(기본 기준)
    trades, rows = run(events, daily, days, *SETS[0])
    print(f"== 사건별 (기본 기준 {SETS[0][0]}배 & {SETS[0][1]/1e6:,.0f}백만)")
    print("D0       종목           구간            A: 일자 시각 가격 → D+3            Bcap/B60: 일자 시각 가격 매수(백만) → D+3")
    for r in rows:
        e = r["ev"]
        a = r.get("A")
        b = r.get("Bcap") or r.get("B60")
        tag = "Bcap" if r.get("Bcap") else ("B60 " if r.get("B60") else "    ")
        at = f"{a['day'][4:]} {hms(a['s'])} {a['price']:>8,.0f} {pct(a['close3'])}" if a else "-".ljust(32)
        bt = (f"{tag} {b['day'][4:]} {hms(b['s'])} {b['price']:>8,.0f} {b['buy']/1e6:>5.0f} {pct(b['close3'])}" if b else "큰 매수 없음")
        print(f"{e['d0']} {e['name'][:8]:<8} {e['zone'][0]:>7,}~{e['zone'][1]:<7,} {at}   {bt}"
              + ("  (틱 일부 없음)" if r["missing"] else ""))


if __name__ == "__main__":
    main()
