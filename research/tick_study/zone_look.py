"""아이로보틱스 12/7 저가(1,845) 근처 구간에 가격이 들어온 때의 체결 흐름."""
import sys, statistics
from collections import defaultdict
sys.argv = sys.argv[:1]
from airobotics_bigbuy import load, fmt
ZLO, ZHI = 1800, 1880
for day in ["20261208", "20261211"]:
    t = load(day)
    inz = [x for x in t if ZLO <= x["p"] <= ZHI and x["tm"] < "152000"]
    if not inz: continue
    print(f"\n== {day}: 구간({ZLO}~{ZHI}) 체결 {len(inz)}틱, {inz[0]['tm']}~{inz[-1]['tm']}, 최저 {min(x['p'] for x in inz):,.0f}")
    # 분별 흐름 (구간 체결 첫 시각 30분 전 ~ 마지막 60분 뒤)
    s0, s1 = inz[0]["s"] - 1200, inz[-1]["s"] + 3600
    m = defaultdict(lambda: [0,0,0,0,0,0])  # buy, sell, o,h,l,c
    for x in t:
        if not (s0 <= x["s"] <= s1): continue
        k = x["s"]//60
        b = m[k]
        if x["side"]>0: b[0]+=x["a"]
        elif x["side"]<0: b[1]+=x["a"]
        if not b[2]: b[2]=x["p"]; b[4]=x["p"]
        b[3]=max(b[3],x["p"]); b[4]=min(b[4],x["p"]); b[5]=x["p"]
    print(" 분     시가   고가   저가   종가  매수(백만) 매도(백만) 최대1초매수(백만)")
    sec_buy = defaultdict(float)
    for x in t:
        if x["side"]>0: sec_buy[x["s"]]+=x["a"]
    for k in sorted(m):
        b=m[k]; mx=max((sec_buy[s] for s in range(k*60,k*60+60)), default=0)
        print(f" {fmt(k*60)[:5]} {b[2]:>6,.0f} {b[3]:>6,.0f} {b[4]:>6,.0f} {b[5]:>6,.0f} {b[0]/1e6:>8.1f} {b[1]/1e6:>8.1f} {mx/1e6:>8.1f}")
