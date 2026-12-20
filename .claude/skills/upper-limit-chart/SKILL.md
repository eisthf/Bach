---
name: upper-limit-chart
description: 기간 안에 상한가로 마감한 종목들의 일봉 차트를 HTML 한 장으로 만든다. 상한가 이후 최근 거래일까지의 캔들·거래량, MA5/10/20/60, Envelope(20, ±10%), MACD, 시가총액, 봉 정보, 두 점 변화율 측정, 종목 검색·정렬 포함. "상한가 종목 차트 보여줘", "9월 이후 상한가 종목 일봉", "상한가 이후 주가 흐름", "최근 상한가 종목들 어떻게 됐어" 같은 요청에 사용. 기간을 말하지 않으면 최근 90일. 내가 실제로 매매한 상한가 따라잡기(ULC) 기록 차트는 ulc-trade-chart 스킬.
---

# 상한가 종목 일봉 차트

**조회 API만 쓰고 주문은 내지 않는다.** `backend/.env`의 `KRX_OPEN_API_KEY`, `REAL_APPKEY`·`REAL_SECRETKEY`와
`frontend/node_modules`(차트 라이브러리를 HTML에 넣음)가 필요하다.

## 실행

```bash
cd backend && PYTHONIOENCODING=utf-8 uv run python ../.claude/skills/upper-limit-chart/upper_limit_chart.py --from 2026-09-01
```

- `--from` / `--to`: 상한가 기간(포함, YYYY-MM-DD). 기본은 90일 전 ~ 오늘. 봉도 `--to`까지만. 기간을 말하지 않으면 묻지 말고 기본값
- `--out <dir>`: 출력 폴더(기본 `research/upper_limit_charts/`). 파일명 `upper_limit_<from>_<최근 거래일>.html`

캐시: `backend/backtest_data/upper_limit/`(git 미추적). 처음 받는 기간은 종목당 일봉 1회라 365종목에 몇 분 걸릴 수 있다 — 길면 백그라운드로.

## 만든 뒤

1. 출력 확인: `일봉 실패/상한가일 봉 없음`이 비어 있어야 한다. `거래일 A~B`의 B가 기대한 최근 거래일인지 본다
   (KRX 자료는 늦게 게시될 수 있다. 빠졌으면 그대로 사용자에게 알린다).
2. 템플릿을 고쳤으면 `.claude/launch.json`의 `research-static`(8765)을 `preview_start`로 띄워
   `http://localhost:8765/upper_limit_charts/<파일>`에서 콘솔 오류·봉 정보·변화율 측정을 확인하고 서버를 멈춘다.
3. `SendUserFile`로 HTML(display: render)을 보내고, 종목·건수·최종 거래일과 상장폐지 종목을 짧게 말한다.

## 정의

- **상한가** = KRX 정규장 종가의 등락률(`FLUC_RT`, 공식 기준가 대비)이 +29~30%. 시간외에서만 상한가였던 종목,
  상장 첫날(앞 거래일 자료에 없는 종목), 정리매매의 30% 초과는 제외. 근접·제외 목록은 실행 출력에 나온다.
- **캔들** = 키움 수정주가 일봉(Bach 차트와 같은 자료). 첫 상한가 앞 130봉까지 싣고 처음엔 상한가 무렵부터 보인다.
- **시가총액** = KRX `MKTCAP`(최근 거래일, 상한가 당일).
- 이평·Envelope 정의와 색은 `frontend/src/indicators.js`와 같다 — 그쪽이 바뀌면 `template.html`도 맞춘다.
- **MACD**: 화면 버튼으로 5·20·9(기본, 단기)와 12·26·9(표준)를 바꾼다. 빠른 EMA − 느린 EMA, 시그널 = MACD의 EMA9, 오실레이터 = MACD − 시그널. 첫 봉 종가에서 시작하는 EMA.

## 함정

- 2026-09-14 무렵부터 키움 일봉 **종가에 시간외 체결이 섞여** 정규장 종가와 다르다. 다르면 봉 정보에 '정규장 종가'를 따로
  보이고, '상한가 종가 대비' 수익률은 상한가일 정규장 종가를 기준으로 한다.
- **상장폐지 종목**은 키움이 일봉을 안 주거나 폐지 뒤 봉만 준다 → KRX 일별시세(수정 전 가격)로 그린다.
- 차트 라이브러리의 클릭 이벤트는 500ms 안의 두 번째 클릭을 삼킨다 → 측정은 DOM 클릭을 직접 받는다.

## 파일

- `upper_limit_chart.py`: 수집·계산·HTML 생성
- `template.html`: 차트 페이지. `/*__LIB__*/`·`/*__META__*/null`·`/*__DATA__*/null` 자리를 채운다
