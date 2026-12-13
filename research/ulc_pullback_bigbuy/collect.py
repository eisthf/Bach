"""1단계: KRX 확정 일별 시세로 상한가 종목(D0)과 눌림 구간·관찰일 목록을 만든다(조회 전용).

D0 = 정규장 종가가 직전 거래일 종가 대비 +29% 이상, D0 시총 ≥ 500억, 거래대금 ≥ 100억, 보통주(우선주·스팩 제외).
구간(미리 정한 규칙): D1~D4 중 가장 낮은 저가 L(눌림 저점, D4 마감에 확정) — L ≤ D0 종가×0.95일 때만(실제 눌림).
  구간 = [L×0.975, L×1.02]. 관찰 = D5~D9 다섯 거래일. 아이로보틱스(12/1)면 L=12/7 1,845 → 1,799~1,882, 12/8부터.
틱은 키움이 약 한 달치만 줘서 관찰일이 11/16 이후인 것만 남긴다.
결과: events.json, daily.json
"""
import json, sys
from datetime import date, timedelta
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2] / "backend"
sys.path.insert(0, str(BACKEND))
from dotenv import load_dotenv
load_dotenv(BACKEND / ".env")
from app.providers import krx_api

HERE = Path(__file__).parent
START, END = date(2026, 10, 27), date(2026, 12, 11)
TICK_FROM = "20261116"

daily = {}
d = START
while d <= END:
    if d.weekday() < 5:
        ds = d.strftime("%Y%m%d")
        qs = krx_api.daily_quotes(ds)
        if qs:
            daily[ds] = {q.code: [q.open, q.high, q.low, q.close, q.amount, q.market_cap, q.name] for q in qs}
            print(ds, len(qs), flush=True)
    d += timedelta(days=1)
days = sorted(daily)
json.dump(daily, open(HERE / "daily.json", "w", encoding="utf-8"), ensure_ascii=False)

events = []
for i in range(1, len(days)):
    d0, prev = days[i], days[i - 1]
    for code, (o, h, l, c, amt, cap, name) in daily[d0].items():
        pc = daily[prev].get(code)
        if not pc or not pc[3] or c < pc[3] * 1.29:
            continue
        if cap < 50_000_000_000 or amt < 10_000_000_000:
            continue
        if not code[-1] == "0" or "스팩" in name or name.endswith(("우", "우B")):
            continue
        post = days[i + 1:i + 10]
        if len(post) < 5:
            continue
        lows = [(daily[x][code][2], x) for x in post[:4] if code in daily[x]]
        if len(lows) < 4:
            continue
        L, ldate = min(lows)
        ev = {"code": code, "name": name, "d0": d0, "d0_close": c, "L": L, "L_date": ldate,
              "zone": [round(L * 0.975), round(L * 1.02)], "pullback": L <= c * 0.95,
              "watch": post[4:9]}
        ev["enter_days"] = [x for x in ev["watch"] if code in daily[x] and daily[x][code][2] <= ev["zone"][1]
                            and daily[x][code][1] >= ev["zone"][0]]
        events.append(ev)
json.dump(events, open(HERE / "events.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
ok = [e for e in events if e["pullback"] and e["watch"] and e["watch"][0] >= TICK_FROM]
print(f"상한가 {len(events)}건, 눌림·틱 기간 안 {len(ok)}건, 그중 구간 진입 {sum(1 for e in ok if e['enter_days'])}건")
for e in ok:
    print(e["d0"], e["code"], e["name"], e["d0_close"], "L", e["L"], e["L_date"], e["zone"], "진입일", e["enter_days"][:1])
