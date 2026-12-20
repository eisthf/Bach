"""상한가 종목 일봉 차트 HTML 생성 — 조회 전용(주문 없음).

- KRX Open API 전종목 일별시세: 정규장 종가가 기준가 대비 +29~30%인 종목(Bach 스크리너와 같은 구간).
  등락률은 KRX FLUC_RT(공식 기준가 대비)라 권리락·병합 뒤 기준가 조정도 맞다.
- 시가총액: KRX MKTCAP(상한가 당일, 최근 거래일)
- 키움 ka10081 수정주가 일봉(Bach 일봉 차트와 같은 자료. 2026-09-14부터 종가에 시간외 체결이 섞인다)

실행: cd backend && uv run python ../.claude/skills/upper-limit-chart/upper_limit_chart.py --from 2026-09-01
"""
import argparse
import datetime as dt
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from dotenv import load_dotenv

REPO = Path(__file__).resolve().parents[3]
BACKEND = REPO / 'backend'
load_dotenv(BACKEND / '.env')
sys.path.insert(0, str(BACKEND))
from app.providers import kiwoom_api as KW  # noqa: E402
from app.providers import krx_api as K  # noqa: E402

CACHE = BACKEND / 'backtest_data' / 'upper_limit'
LO, HI = 29.0, 30.0
PRE = 130  # 첫 상한가 앞에 싣는 봉 수(60일선 계산 + 왼쪽으로 밀어 보기)


def krx_day(day):
    """그날 전종목. 빈 응답(휴장·미게시)은 캐시하지 않는다."""
    path = CACHE / f'krx_{day}.json'
    if path.exists():
        return day, json.loads(path.read_text(encoding='utf-8'))
    out, counts = {}, []
    for mkt, ep in K._ENDPOINTS.items():
        for attempt in range(4):
            try:
                r = requests.post(K._BASE + ep, headers={'AUTH_KEY': K.api_key()}, json={'basDd': day}, timeout=30)
                r.raise_for_status()
                body = r.json()
                if 'OutBlock_1' not in body:
                    raise RuntimeError(str(body)[:200])
                rows = body['OutBlock_1']
                break
            except Exception:  # noqa: BLE001
                if attempt == 3:
                    raise
                time.sleep(2 * (attempt + 1))
        for x in rows:
            q = K._to_quote(x, mkt)
            if q:
                out[q.code] = [q.name, mkt, q.open, q.high, q.low, q.close, q.volume, q.market_cap,
                               q.listed_shares, float(x.get('FLUC_RT') or 0), q.amount]
        counts.append(len(rows))
    if any(counts) and not all(counts):
        raise RuntimeError(f'{day}: 한쪽 시장만 비어 있음(게시 중일 수 있음)')
    if out:
        path.write_text(json.dumps(out, ensure_ascii=False), encoding='utf-8')
    return day, out


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--from', dest='start', default=(dt.date.today() - dt.timedelta(90)).isoformat(),
                   help='상한가 시작일 YYYY-MM-DD(기본: 90일 전)')
    p.add_argument('--to', dest='end', default=dt.date.today().isoformat(),
                   help='마지막 날(기본: 오늘, 봉도 이날까지)')
    p.add_argument('--out', help='출력 폴더(기본 research/upper_limit_charts/)')
    a = p.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)
    d0, d1 = dt.date.fromisoformat(a.start), dt.date.fromisoformat(a.end)
    # 첫날의 신규상장 판별용으로 앞 거래일까지 받는다
    days = [d0 + dt.timedelta(i) for i in range(-10, (d1 - d0).days + 1)]
    days = [d.strftime('%Y%m%d') for d in days if d.weekday() < 5]
    with ThreadPoolExecutor(4) as ex:
        krx = {d: q for d, q in ex.map(krx_day, days) if q}
    sess = sorted(krx)
    last = sess[-1]
    print(f'거래일 {sess[0]}~{last} {len(sess)}일, 빈 날 {sorted(set(days) - set(sess))}', flush=True)

    events, near, ipo = {}, [], []
    for prev, d in zip(sess, sess[1:]):
        if d < a.start.replace('-', ''):
            continue
        for code, q in krx[d].items():
            name, mkt, o, h, l, c, vol, cap, sh, fl, amt = q
            if vol and code not in krx[prev] and fl >= LO:
                ipo.append((d, code, name, fl))
                continue
            if not vol:
                continue
            if LO <= fl <= HI:
                events.setdefault(code, []).append({'d': d, 'close': c, 'pct': fl, 'cap': cap, 'amt': amt})
            elif 25 <= fl < LO and c == h or HI < fl:
                near.append((d, code, name, c, fl))
    print(f'상한가 {sum(map(len, events.values()))}건 / {len(events)}종목', flush=True)
    print('구간 밖이지만 근접(종가=고가 25~29%, 30% 초과):', near, flush=True)
    print('상장 첫날 제외:', ipo, flush=True)

    token = KW.get_access_token(os.environ['REAL_APPKEY'], os.environ['REAL_SECRETKEY'], mock=False)
    need = len(sess) + PRE + 5
    # 상장폐지 종목은 키움이 일봉을 안 주거나 폐지 뒤 봉만 준다 → KRX 일별시세(원시 가격)로 만든다.
    gone = sorted(c for c in events if c not in krx[last])
    older = {}
    if gone:
        back = [dt.date.fromisoformat(a.start) - dt.timedelta(i) for i in range(1, 116)]
        back = [d.strftime('%Y%m%d') for d in back if d.weekday() < 5]
        with ThreadPoolExecutor(4) as ex:
            older = {d: q for d, q in ex.map(krx_day, back) if q}
    allk = older | krx

    def krx_bars(code):
        out = []
        for d in sorted(allk):
            q = allk[d].get(code)
            if q:
                o, h, l, c = q[2:6]
                out.append([d, o or c, h or c, l or c, c, q[6], q[10]])
        return out

    data, failed = [], []
    for n, (code, ev) in enumerate(sorted(events.items()), 1):
        path = CACHE / f'day_{code}_{last}.json'
        if code in gone:
            bars = krx_bars(code)
        elif path.exists():
            bars = json.loads(path.read_text(encoding='utf-8'))
        else:
            raw = KW.fetch_day_bars(token, code, mock=False, today=last, lookback_extra=need)
            bars = [[b['_date'], b['open'], b['high'], b['low'], b['close'], b['volume'], b['amount']]
                    for b in raw if b['_date'] <= last]
            if bars:
                path.write_text(json.dumps(bars), encoding='utf-8')
        dates = [b[0] for b in bars]
        if any(e['d'] not in dates for e in ev):
            failed.append((code, [e['d'] for e in ev], len(bars)))
            continue
        lastd = next(d for d in reversed(sess) if code in krx[d])
        lq = krx[lastd][code]
        lo = max(0, dates.index(ev[0]['d']) - PRE)
        rows = []
        for d, o, h, l, c, v, _ in bars[lo:]:
            q = krx.get(d, {}).get(code)
            # 정규장 종가를 수정주가 배율로 환산(시가는 두 자료가 같아 배율이 된다). 일봉 종가와 같으면 0.
            reg = round(q[5] * o / q[2], 2) if q and q[2] and v else 0
            rows.append([d, *(int(x) if x == int(x) else x for x in (o, h, l, c, v)),
                         0 if abs(reg - c) < max(1, c * .0005) else round(reg)])
        data.append({'code': code, 'name': lq[0], 'market': lq[1], 'cap': lq[7], 'capDate': lastd,
                     'gone': code in gone, 'events': ev, 'bars': rows})
        if n % 50 == 0:
            print(f'  일봉 {n}/{len(events)}', flush=True)
    data.sort(key=lambda s: (s['events'][-1]['d'], s['cap']), reverse=True)
    meta = {'start': a.start, 'last': last, 'sessions': sum(d >= a.start.replace('-', '') for d in sess),
            'n': len(data), 'events': sum(len(s['events']) for s in data)}
    (CACHE / 'charts_data.json').write_text(json.dumps({'meta': meta, 'data': data}, ensure_ascii=False), encoding='utf-8')
    print('일봉 실패/상한가일 봉 없음:', failed)
    print('상장폐지(KRX 시세 사용):', [(s['code'], s['name'], s['capDate']) for s in data if s['gone']])
    lib = (REPO / 'frontend/node_modules/lightweight-charts/dist/lightweight-charts.standalone.production.js').read_text(encoding='utf-8')
    html = Path(__file__).with_name('template.html').read_text(encoding='utf-8')
    dump = lambda x: json.dumps(x, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c')  # noqa: E731
    html = (html.replace('/*__LIB__*/', lib.replace('</script', '<\\/script'))
                .replace('/*__META__*/null', dump(meta)).replace('/*__DATA__*/null', dump(data)))
    folder = Path(a.out) if a.out else REPO / 'research' / 'upper_limit_charts'
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / (f"upper_limit_{a.start.replace('-', '')}_{last}.html")
    out.write_text(html, encoding='utf-8')
    print(out, f'{len(html) // 1024} KB')
    print(meta)


if __name__ == '__main__':
    main()
