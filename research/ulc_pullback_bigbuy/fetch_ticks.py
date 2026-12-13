"""2단계: 구간 진입일(일봉 범위가 구간과 겹친 관찰일) 틱을 키움 ka10079로 받는다(조회 전용, 주문 없음).
연속조회 키 'A+코드+다음 거래일+00000001'로 그날 장 마감 틱부터 받는다(fetch_tick_chart.py 방식). 결과: ticks/{code}_{day}.json
"""
import json, sys, time, shutil
from pathlib import Path

HERE = Path(__file__).parent
BACKEND = HERE.parents[1] / "backend"
sys.path.insert(0, str(BACKEND))
from dotenv import load_dotenv
load_dotenv(BACKEND / ".env")
from app.accounts import _account_config
from app.providers import kiwoom_api as kw

TICK_FROM = "20261116"
events = json.load(open(HERE / "events.json", encoding="utf-8"))
days = sorted(json.load(open(HERE / "daily.json", encoding="utf-8")))
jobs = sorted({(e["code"], d) for e in events if e["pullback"] and e["watch"] and e["watch"][0] >= TICK_FROM
               for d in e["enter_days"]})
out_dir = HERE / "ticks"
out_dir.mkdir(exist_ok=True)
old = HERE.parent / "tick_study"
cfg = _account_config("real")
tok = kw.fetch_access_token(cfg.appkey, cfg.secret, mock=cfg.kiwoom_mock).value
url = f"{kw.rest_host(cfg.kiwoom_mock)}/api/dostk/chart"
print(f"{len(jobs)}종목·일", flush=True)
for n, (code, day) in enumerate(jobs, 1):
    out = out_dir / f"{code}_{day}.json"
    if out.exists():
        continue
    if (old / f"{code}_{day}_tick.json").exists():
        shutil.copy(old / f"{code}_{day}_tick.json", out)
        continue
    i = days.index(day)
    nxt = days[i + 1] if i + 1 < len(days) else "20261214"
    keep, cont, nkey, jump, pages = [], "Y", f"A{code}{nxt}00000001", True, 0
    while pages < 400:
        hdr = {"Content-Type": "application/json;charset=UTF-8", "authorization": f"Bearer {tok}", "api-id": "ka10079"}
        if cont == "Y":
            hdr.update({"cont-yn": "Y", "next-key": nkey})
        r = kw._post(url, hdr, {"stk_cd": code, "tic_scope": "1", "upd_stkpc_tp": "1"}, timeout=15)
        d = r.json() if r is not None and r.status_code == 200 else {}
        if d.get("return_code") != 0:
            print("조회 실패", code, day, d.get("return_msg"), flush=True); break
        rows = [x for x in (d.get("stk_tic_chart_qry") or []) if x.get("cntr_tm")]
        if jump:
            jump = False
            if not rows or rows[0]["cntr_tm"][:8] != day:
                print(f"  {code} {day} 건너뛰기 실패(첫 틱 {rows[0]['cntr_tm'] if rows else '-'}) - 최신부터", flush=True)
                cont, nkey = "N", ""
                continue
        pages += 1
        keep += [x for x in rows if x["cntr_tm"][:8] == day]
        oldest = rows[-1]["cntr_tm"] if rows else ""
        cont, nkey = r.headers.get("cont-yn", "N"), r.headers.get("next-key", "")
        if not rows or oldest[:8] < day or cont != "Y" or not nkey:
            break
        time.sleep(0.4)
    keep.sort(key=lambda x: x["cntr_tm"])
    if keep:
        out.write_text(json.dumps(keep, ensure_ascii=False), encoding="utf-8")
    print(f"[{n}/{len(jobs)}] {code} {day} {pages}쪽 {len(keep)}틱", flush=True)
