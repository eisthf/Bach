# CLAUDE.md

이 파일은 이 저장소에서 작업하는 Claude Code에게 지침을 제공한다.

## 프로젝트 개요

**Bach** — 종목별 차트·실시간 시세·상태머신 기반 수동/자동매매 웹 앱.
키움증권 REST/WebSocket API를 붙여 실거래도 하지만, 기본은 **mock 모드**라
자격증명 없이 UI·상태머신·차트·자동매매를 전부 시연할 수 있다.

- **백엔드**: Python 3.11 + FastAPI (`backend/`). REST + WebSocket 단일 프로세스.
- **프런트**: React 18 + Vite + lightweight-charts (`frontend/`). Light theme.
- **multi-account**: 여러 계좌(예: 모의투자 + 실전)를 한 화면에서 동시 운용.

상세 사양은 [project_requirement.md](project_requirement.md), 사용 흐름·원격 접속·
실거래 설정은 [README.md](README.md) 참고.

## 개발 명령

```bash
./dev.sh          # 백엔드(8000) + 프런트(5173) 동시 실행. .env 설정 그대로
./dev.sh --demo   # 합성 mock 계좌 1개만. 장 시작/종료 수동 토글 가능 (실주문 없음)
```
`dev.sh`가 최초 1회 셋업(venv·`uv pip install`·`npm install`·`.env` 복사)도 처리한다.
Ctrl+C 한 번에 양쪽 정리. Vite가 `/api`·`/ws`를 백엔드로 프록시한다.

```bash
cd backend && uv run pytest        # 백엔드 회귀 테스트 (pytest, asyncio_mode=auto)
```

프런트 스모크(Playwright, 개발용, 서버가 떠 있어야 함):
```bash
cd frontend && node smoke.mjs          # 기본 흐름
node smoke_multi.mjs                    # multi-account
node smoke-mobile.mjs                   # 모바일 레이아웃
node smoke-restore.mjs                  # 재시작 후 상태 복원
node smoke-screener.mjs                 # 상한가 종목 페이지
```
포트 8000이 이미 쓰이고 있으면 `BACH_BACKEND_PORT`로 두 번째 인스턴스를 띄운다
(`BACH_BACKEND_PORT=8010 npx vite --port 5174`).

`backend/verify_kiwoom.py` — 실제 키움 자격증명/네트워크 환경에서 provider 검증용.

ULC 백테스트(과거 1분봉을 실제 `UlcEngine`에 재생, 차트 조회만·주문 없음):
```bash
cd backend && uv run python backtest.py 079650:20260903 --state real     --variant "3분봉:use_3min_bar_timing=true"
```
받은 데이터는 `backend/backtest_data/`에 캐시(gitignore). 근사 가정은 `app/backtest.py` 머리말.

## 아키텍처

### 백엔드 (`backend/app/`)

| 파일 | 역할 |
|---|---|
| `main.py` | FastAPI 진입점. REST + `/ws` WebSocket. 계좌 스코프 라우팅(`/api/{account}/...`), 전역 장 시계(`/api/market*`), 선택적 `X-API-Token` 인증 |
| `hub.py` | `AccountManager`(여러 계좌 총괄, 공유 장 시계 + 공유 WS 버스) + 계좌별 `Hub`(종목·상태머신·틱태스크·자동매매 엔진·미체결·영속화) |
| `accounts.py` | `ACCOUNTS` 환경변수 파싱, 계좌별 prefix 자격증명(`MOCK_APPKEY` 등) 로드, provider/broker 쌍 조립 |
| `state_machine.py` | [상한가 매매] 종목별 상태머신. `IDLE`(대기)/`MONITOR`/`AUTO_TRADING` + 장전/장중 가드. 수동 매매는 상태머신 밖(목록 이동) |
| `market_clock.py` | 장 단계(PRE_OPEN/OPEN/CLOSED). mock=수동 토글, live=실제 KST 시계 자동 판정. 차트 시간축 epoch 변환 헬퍼 |
| `models.py` | Pydantic 모델 + enum. 프런트와 주고받는 모든 페이로드의 단일 정의처 |
| `screener.py` | 상한가 종목 스크리너(D 종가 vs 직전 거래일 +29~30%) + 거래대금 상위 양봉 스크리너(거래대금 ≥150억 & 현재가/종가 > 시가, 시가 대비 상승률 필터). 거래일 탐색 + 합성 mock 소스 포함 |
| `strategy/ulc.py` | 상한가 따라잡기(ULC) 자동매매 엔진. 틱 기반 진입필터·분할매수·익절/손절/트레일링 |
| `strategy/big_candle_trade.py` | 대금 양봉·구간 매매 엔진. 매입 구간(기준 캔들 몸통에서 자동 / `kind="zone"`이면 수동 지정)에서 여러 거래일에 걸친 2분할 매수·절반 익절+트레일링(또는 전량 익절)·구간 이탈 손절. 틱/분 감시. 상태 직렬화 |
| `big_candle_trade.py` | 계좌별 대금 양봉·구간 매매 관리자(한 목록, `kind`로 구분). [상한가 매매] 목록과 분리된 목록·틱 루프·세션별 일봉 맥락(전일 종가·경과 거래일·기준 캔들 확정)·영속화(`state.{계좌}.candle.json`)·재시작 잔고 대조·수동 인계 |
| `manual_trade.py` | 계좌별 수동 매매 관리자. 어느 자동매매에서든 [수동 전환]한 종목 + 직접 추가한 종목. 엔진 없음(보유·평단=계좌 잔고), 틱 루프·자동 손절·익절(`ExitRule`: 평단 대비 % 또는 가격 라인 — 손절 라인은 '미만', 나머지는 경계 포함, 발동 시 전량 시장가 1회 후 둘 다 해제. 익절 `partial`이면 절반 매도 후 `tp_stage` 1 — max(고점 −`trail_pct`%, 바닥)에서 남은 전량 — 바닥 `trail_floor` 기본 익절 기준가(`tp`)·본전(`avg`), `final_pct`면 평단 +%에서 전량, `final_trail`이면 둘 중 먼저(미체결 매도 수량은 뺌))·영속화(`state.{계좌}.manual.json`) |
| `bonus_issue.py` | 무상증자 매매. `BonusWatcher`(전역, KIND 공시검색 60초 폴링·직전 평일~오늘 → 새 무상증자 결정 공시, 권리락 안내, DART 본문 조건)·`BonusTradeManager`(계좌별 자동 매수 설정·카드 기록 `BuyJob`(매수 작업·권리락 일정·갭상승 `GapPlan`), `state.{계좌}.bonus.json`). 카드 = 수동 매매 목록의 origin `bonus` 종목 |
| `big_tick.py` | 큰 체결 틱 관찰기(기록 전용, 주문과 무관). 대금 양봉·구간·수동 매매 틱 루프가 먹인다 — 같은 방향 체결 1초 합산 묶음이 그 종목 최근 10분 묶음 중앙값의 `BIG_TICK_RATIO`(10)배·`BIG_TICK_MIN_AMOUNT`(3천만) 이상이면 `logs/bigticks/{계좌}.{날짜}.jsonl`에 매매 맥락(목록·단계·구간 안 여부·보유)과 함께 남긴다. 방향 = 0B FID 15 부호(`Tick.side`). live는 09:00~15:20만(단일가 제외), 우리 체결은 ±3초로 `own_qty` 표시. `BIG_TICK_WATCH=0`이면 끔 |
| `backtest.py` | ULC 백테스트. 1분봉 → 합성 틱으로 운영 엔진을 재생(CLI는 `backend/backtest.py`) |
| `providers/base.py` | `DataProvider` / `Broker` ABC. `VALID_INTERVALS=(3,5,10,30,60,1440)`, `DAY_INTERVAL=1440` |
| `providers/mock.py` | 자격증명 없는 합성 시뮬레이터(시드 기반 랜덤워크 봉 + 틱 + 즉시체결 브로커) |
| `providers/kiwoom_api.py` | 키움 REST/WebSocket **self-contained** 클라이언트. 외부 `kiwoom` 프로젝트를 런타임에 import 하지 않음 |
| `providers/kiwoom.py` | `kiwoom_api`를 `DataProvider`/`Broker` 계약에 맞추는 어댑터. 포지션 진실원 = 계좌 잔고(kt00018) |
| `providers/krx_api.py` | KRX Open API 전종목 일별시세 클라이언트(스크리너 전용). `KRX_OPEN_API_KEY` 필요 |

### 프런트 (`frontend/src/`)

| 파일 | 역할 |
|---|---|
| `store.jsx` | 전역 상태(Context) + WebSocket. 메시지의 `account` 필드로 계좌별 슬라이스에 라우팅 |
| `api.js` | REST 래퍼. 계좌 스코프는 `/api/{account}/...`, 전역은 `/api/market*`·`/api/screener/*` |
| `indicators.js` | SMA 계산(전체 재계산 `sma`, 틱 갱신용 O(period) `lastSma`) |
| `router.js` | 최소 해시 라우터(`#/`, `#/upper-limit`, `#/big-candle`, `#/candle-trade`, `#/zone-trade`, `#/bonus-trade`, `#/manual-trade`, `#/trade-history`). react-router 의존 없음 |
| `App.jsx` | 라우팅 + 공통 헤더, 계좌 컬럼 레이아웃, 계좌 필터 세그먼트 |
| `components/ManualExits.jsx` | 수동 매매 자동 손절·익절 폼 + 차트 선(평단·손절·익절). 카드가 초안을 들고, 선을 끌면 가격 라인 방식으로 바뀜(저장은 폼). 두 점 변화율 [측정]·[봉 정보](마우스 올린 봉의 OHLC·전일 종가 대비·거래량·이평 상자)·높이 [기본/1.5배]는 Chart 자체 기능(모든 차트) |
| `components/UlcPlan.jsx` | [상한가 매매] 카드의 시나리오(SC1~3)·분할 매수 계획·평단·익절/손절 기준 + 차트 가격선. 서버 `UlcEngine.view()`가 `StockStatus.engine`으로 온다(틱마다 바뀌는 트레일링 고점은 제외). 익절·켜진 손절선은 기준이 바뀐 시각 기록(`exit_marks`)으로 시점별 계단선(Chart `priceSteps`) |
| `components/PageNav.jsx` | 페이지 탭을 두 묶음으로 — 조회(상한가 종목·대금 양봉·매매 기록) / 매매(상한가 매매·대금 양봉 매매·구간 매매·수동 매매) |
| `pages/` | UpperLimitPage — 상한가 종목 조회/표, BigCandlePage — 거래대금 상위 양봉 조회/표, CandleTradePage — 대금 양봉 매매, ZoneTradePage — 구간 매매(둘 다 `components/CandleTradeCard`), BonusTradePage — 무상증자 매매(일봉+1시간봉), ManualTradePage — 수동 매매(origin `bonus` 제외), TradeHistoryPage — 매매 기록(기간별 체결 종목 목록 `GET /api/{account}/traded-stocks`, 기본 지난 두 달 → 일봉 차트에 체결 표시) |
| `components/` | Chart, PriceTicker, StateButton, ManualTradePanel, AutoConfigForm, IntervalSelector, StockInput, StockPanel, MarketControls, AccountSummary, PageNav |

## 핵심 개념

- **[상한가 매매] = 상한가 자동매매 전용, 수동 매매는 별도 화면**(`#/manual-trade`, `manual_trade.py`).
  상태머신: `[*] → IDLE`(대기). `PUSH`(장전에만 `IDLE↔MONITOR`), `MARKET-OPEN`(`MONITOR→AUTO`),
  `MARKET-CLOSE`(모두 `→IDLE` + 장 단계 `PRE_OPEN` 리셋), `POSITION-FLAT`(엔진 전량매도로 보유 0 →
  `AUTO→IDLE`). 장중 `IDLE`은 종착(그날 끝). **청산 버튼은 없다**(청산은 매매의 결과).
  **[수동 전환]은 어느 상태에서든**(자동매매 중의 PUSH 포함, `Hub.transfer_to_manual`) 종목을 [상한가 매매]에서
  빼 수동 매매 목록으로 옮긴다 — 되돌리기 없음(보유 0에서 지우고 해당 화면에 새로 추가). 대금 양봉·구간의
  [수동 전환]도 설정 중·감시 중·보유 중 어디서든 같은 곳으로 간다. 엔진 잔량·손절 수동 인계·장중 재시작·
  이월 재개 실패처럼 보유가 남은 자동 인계도 수동 매매로 간다(보유 0이면 [상한가 매매]에 대기로 남음).
  전환 순서: 엔진 평가가 끝나길 기다려 엔진 분리(새 주문 차단) → 틱 루프 종료(구독 해제) → 수동 매매에
  올림. 엔진이 낸 미체결은 취소하지 않고 알림에 건수만 남긴다(보유·평단은 계좌 잔고라 나중 체결도 맞는다).
  전환 로그는 `to_state="MANUAL"`(옛 로그는 `MANUAL_TRADING`). 예전 저장값 `MANUAL_TRADING`은 IDLE로 읽는다.
- **자동매매 이월**: 단, 보유 중인 `AUTO_TRADING`은 `MARKET-CLOSE`에서 끝내지 않고 엔진을
  저장(`state.{계좌}.json`의 `engine`)해 다음 거래일에 **같은 매매로** 이어간다 — X·Z·분할
  계획·평단·트레일링 고점은 진입일 값 그대로, 당일 상한가와 계좌 보유 수량만 장 시작 때 새로
  맞춘다(대조 전·장외에는 주문 없음). 최대 보유 기간은 없다 — 그만두기는 사람이 PUSH(→MANUAL).
  장외 재시작은 이월 엔진을 되살리고, 장중 재시작은 수동 매매로 옮긴다.
- **장 시계는 전 계좌 공유**: kiwoom 계좌가 하나라도 있으면 실제 KST 시계로 자동
  판정되고 수동 장 토글이 409로 거부된다. 수동 토글 데모는 `./dev.sh --demo`
  (또는 `ACCOUNTS=mock` + `MOCK_PROVIDER=mock`).
- **서버가 권위**: 상태머신·틱 스트림·이벤트는 서버가 관리하고 WS로 브로드캐스트한다.
- **영속화**: 계좌별 종목 목록은 `backend/state.json`(데모는 `state.demo.json`), 수동 매매 목록은
  옆 파일 `.manual.json`. 재시작 시 `manager.restore()`로 복원 — 대금 양봉·수동 매매를 먼저 복원하고,
  [상한가 매매] 종목 중 계좌 보유가 있는 것과 어느 목록에도 없는 계좌 보유는 수동 매매로 넘긴다.
  체결 기록은 `state.{계좌}.trades.json`(`trade_history.py`, 개수 제한 없음). 주문을 낸 쪽이
  `Hub.tag_order`로 주문번호에 전략·사유·맥락(`strategy` ulc/candle/zone/manual, `reason` "1차"·"익절 절반"·
  청산 사유, `ctx` X·Z·시나리오·청산 설정(`exit`) / 기준 캔들·매입 구간·익절 %)을 붙여 체결 행에 함께 남긴다 — 이벤트 로그
  (`logs/events.log`, 10MB×11개 넘겨쓰기)는 결국 지워지므로 매매 되짚기(차트 스킬)의 근거는 이쪽이다.
  엔진은 주문 직전에 `order_reason`을 적어 두고(콜백 시그니처는 그대로), 체결 통지가 주문 응답보다
  먼저 와도 (거래일, 주문번호)로 소급해 붙는다.
  서버가 꺼져 있던 동안의 체결(HTS·모바일 주문, 끊김 중 놓친 통지)은 서버 시작·장 마감 때 계좌 주문체결내역
  (`Broker.order_history`, 키움 kt00007, 마지막 기록일~오늘·최대 5평일 전)으로 (거래일, 주문번호)별 모자란 수량만
  채운다(`source="account"`, `time_source="order"`, HTS·모바일은 `strategy="manual"`). 보충 뒤 늦게 온 체결 통지는 보충 행을 대신한다.
  체결이 아닌 매매 이벤트는 옆 파일 `state.{계좌}.events.json`(`TradeHistory.record_event`)에 남긴다 —
  지금은 `kind="handoff"`(자동매매 → 사람 인계): ULC는 `_log_transition`의 `AUTO_TRADING → IDLE`·`→ MANUAL`
  전부(원인 코드, 보유 여부는 읽는 쪽이 체결로 판단), 대금 양봉·구간은 엔진 `hand_off`(`on_handoff` 콜백,
  `ctx.created`로 매매 건 연결).
  `자동매매 시작` 로그에도 그 종목의 설정 전체(`config` 필드)와 청산 설정 요약(`describe_exit`)을 남긴다 —
  종목별 설정은 종목을 지우면 `state.json`에서도 사라지므로, 손절이 왜 그 가격에서 났는지 되짚는 근거다.
- **자동매매 전략(ULC)**: `X`=전일 **마지막 거래가**(키움 일봉 종가 — 시간외 KRX·NXT
  포함이라 시간외 상한가 종목은 공식 기준가와 다르다), `Z`=당일 시가. '상한가 도달' 청산만은
  X가 아니라 **실제 상한가**(ka10001 `upl_pric`, 공식 기준가=전일 정규장 종가 기준)로 판단. 진입필터 →
  시나리오(SC1/SC2/SC3)별 2~3분할 매수(1차는 기본 장 시작 단일가 — 09:00 20초 전 실시간 0H 예상체결가를 시가로 보고
  판단해 금액÷예상가 수량을 상한가 지정가로(예상 갭이 경계 0·5·7·15% ±`ulc_auction_margin`(2%p) 안이면 안 냄 — 시가 확정이
  랜덤엔드·VI로 밀리는 동안 예상가가 움직인다. 옵션 `ulc_first_buy_auction`으로 끔), 시가 확인 뒤 잔량 취소(kt10003)·체결분을 엔진 1차로, 09:00 전
  PUSH 면 취소. 못 내면 개장 뒤 매도 3호가 IOC — 못 사면 최대 3번 후 SKIP. 2차 이후는 목표가 IOC 지정가 —
  체결로만 차수 완료, 못 사면 다시 내려올 때 재주문) → 평단 기준
  익절/손절/트레일링. 단일가 매매 종목(정규장에도 30분마다 한 번 체결 — ka10100 감리구분 단기과열·관리종목·정리매매·거래정지,
  `trading_status`, 08:45~08:57 미리 조회·날짜별 캐시, 조회 실패면 연속 매매로 보고 진행)은 시가 단일가 1차도 안 내고 SKIP.
  엔진 없는 대기·SKIP 종목에 매수 체결이 오면 수동 매매로 옮긴다.
  평단·수량 진실원 = 실체결 이벤트 + 계좌 보정. 상세: [docs/trading-strategy.md](docs/trading-strategy.md).
- **상한가 스크리너**: 시장 전체 데이터라 **계좌 스코프가 아니다**(`/api/screener/*`).
  키움에 전종목 일별시세 API가 없어 KRX Open API를 별도 소스로 쓴다. 키가 없으면
  합성 mock으로 자동 대체되며, 응답의 `source` 필드로 항상 구분되고 UI에 '데모
  데이터' 배지가 붙는다 — 합성값을 실데이터로 오인하는 게 가장 위험하다.
  당일 목록은 키움 ka10017 **통합(KRX+NXT)** 조회라 15:30 이후 시간외 체결이 현재가에
  섞인다. 마감 후엔 종목마다 KRX 3분봉의 15:30 종가 단일가 봉으로 정규장 종가를 붙여
  '시간외 상한가'(`after_hours`)를 구분하고, 다음 날 KRX 확정 자료에는 저장된 조회에서
  그 종목들만 덧붙인다. 스크리너 차트 3분봉은 통합 코드(`_AL`)로 08:00~20:00 봉을 보여준다.
  (주의: 키움 현재가·일봉 종가도 시간외 체결을 반영한다 — `kiwoom_api.py` 함정 8.)
- **거래대금 양봉 스크리너**(`/api/screener/big-candle`): 오늘 세션은 실전 키움 계좌의
  ka10032(거래대금 상위, 시가 없음) + ka10028(시가대비 등락률, 거래대금 값 없음)을
  종목코드로 결합한다 — 장중엔 현재가, 15:30 이후엔 종가 기준. 과거일은 KRX 확정
  일별 자료(`ACC_TRDVAL`). 장중 스냅샷 종목의 차트는 `include_today`로 진행 중인
  오늘 세션을 보여준다(상한가 스크리너는 완료된 세션만).
- **대금 양봉 매매**(`/api/{account}/candle-trades`, `#/candle-trade`): 대금 양봉 차트의 [대금
  양봉 매매 등록]으로 조회일 봉을 **기준 캔들**로 '설정 중' 추가 → [감시 시작]. 매입 구간 =
  몸통(시가~종가) 양 끝에서 몸통의 x%(기본 10)씩 안쪽. 기준일 **다음 거래일부터** 가격이 구간에
  들어오면 1차(50%), 기한(기본 5거래일) 넘기면 매매 없이 종료. 2차는 1차 다음 날부터 구간 안 &
  조건가 이하 — 조건가 기준(`add_mode`)은 **혼합(기본): 1차가~하단 여유 (P−L)/P > u%(5)일 때만
  min(P×(1−u%), H − k%(80)×(H−L)) — 둘 중 더 깊은 가격, 아니면 2차 없음**(`split=false`면 분할 없이 1차에
  총 투자액을 한 번에 사고 2차 없음 — 1차 매수 후엔 바꿀 수 없다)(H·L=구간 상단·하단.
  구간 비율 가격은 1차가와 무관하게 '상단에서 폭의 k% 아래 = 하단에서 (100−k)% 위'. 넓은 구간에서
  −5% 고정은 너무 위쪽 매수, 여유가 빠듯해도 최소 −5%) / 고정(1차가 −u%) /
  구간 폭 비율(H − k%×(H−L), 1차가 대비 하락 2% 미만이면 2차 없음). 평단 +p%(20)(또는 `take_profit_mode="line"`이면 사람이 그은 익절 라인 이상 — 입력·차트 찍기·끌기)면
  남은 계획 취소 후 절반 매도·나머지는 고점 −t%(5) 트레일링(기본) — `trailing`을
  끄면 익절가에서 전량 매도로 끝(이미 트레일링 중이면 꺼도 끝까지 트레일링).
  구간 이탈 손절: 손절선 = 구간 하단 × (1 − m%)(`stop_margin_pct` 기본 0). `stop_mode` 기본 "close"(종가 확인) —
  매일 아침 전일 종가 < 손절선이면 그날 손절선 아래 가격에서 전량 매도(1차 다음 날부터, 손절이 꺼진 날의 장중 이탈은
  무시) / "instant"(즉시) — 보유 중 손절선 아래 가격이 한 번이라도 나오면 바로 전량(1차 당일 포함). 감시는 틱(기본)
  또는 완성된 N분봉 종가. 전일 종가·경과 거래일은 세션 첫 틱에 **일봉**으로 계산(조회 실패면
  주문 보류)하고, 같은 조회로 기준일 일봉 확정값을 반영한다(장중 스냅샷 등록 대비).
  상태머신·MARKET-CLOSE와 무관하고 재시작 시 저장 단계부터 이어간다(계좌 잔고로 대조 — 부족하면
  수동 인계, 조회 실패면 주문 보류). 이전 '종가 매매' 기록(`.close.json`)은 옮기지 않는다.
  **한 종목은 한 방식으로만**: [상한가 매매]·대금 양봉/구간·수동 매매 세 목록에 같은 종목을 함께 둘 수 없고,
  재시작 잔고 가져오기에서도 제외. [수동 전환]은 엔진을 멈추고 수동 매매 목록으로 옮긴다.
- **구간 매매**(`#/zone-trade`, 엔진 `kind="zone"`): 임의 종목에 같은 전략을 쓰되 매입 구간 상단·하단을
  사람이 정한다(차트 클릭으로 수평선 찍기·선을 마우스/터치로 끌어 옮기기, 호가 단위로 맞춤 / 숫자 입력,
  `PUT .../candle-trades/{code}/zone`). 끄는 동안엔 Chart 안에서만 선을 옮기고 놓을 때 한 번 반영한다
  (도중에 카드가 재렌더되며 경고 등이 생기면 차트가 밀려 끌기가 튄다).
  기준 캔들이 없으므로 **감시를 시작한 거래일부터** 평가하고 기한도 그날을 1일째로 센다(`watch_from`).
  구간은 1차 매수 전까지만 바꿀 수 있다 — 그 뒤엔 **새 구간(재진입, `rezone`, `POST .../rezone`)**만: 보유 중·익절 전
  (ACCUMULATING/HOLDING)에 대기 차수를 취소하고 보유를 이월(`carry_qty`·`carry_cost`)한 채 새 구간에서 새 1차·2차
  (회차 예산 = 기본 취소된 차수 금액, 화면에서 수정 가능, 예수금 가드 — 그 회차 1차 전까지는
  `PUT .../round-budget`으로 다시 바꿀 수 있다. 2회차부터 화면은 총 투자액 대신 '투입 예정 총액 = 이월분 매입 + 이번 회차'를 보인다). 이번 회차에 체결이 없을 때의
  재설정은 새 회차가 아니라 그 회차의 구간·금액 변경(회차·이월 유지). 새 1차는 기한 없이 구간 진입 즉시, 평단은 이월+새
  체결 합산(익절 기준), 손절은 새 구간 기준(이월분이 있으면 1차 전이라도 전일 종가로 판단, 장중 설정 시 즉시 재판단).
  끝난 매매(종료·수동 전환)는 **[다시 설정]**(`POST .../redo`)으로 같은 설정·마지막 매입 구간(대금 양봉은 기준 캔들)을
  이어받은 새 '설정 중' 매매로 올린다(회차·이월·차수 기록은 넘기지 않음, 감시 시작은 사람이).
  같은 목록·엔드포인트(등록 시 `kind: "zone"`)라 한 종목
  한 방식 규칙·예수금 가드·재시작 복원을 그대로 공유한다. ('수동매매'는 [상한가 매매]의 MANUAL_TRADING이라
  이름을 피했다.)
- **무상증자 매매**(`#/bonus-trade`, `bonus_issue.py`): 키움에 공시 API가 없어 KIND 공시검색(직전 평일~오늘)을
  평일 07~20시 60초마다 본다(`BONUS_POLL_SEC`, `BONUS_WATCH=0`이면 끔). 공시와 같은 분에 매매정지가 걸려 재개 단일가까지
  체결이 없으니 자주 볼 필요가 없다. 대상 = 유가·코스닥 '무상증자…결정' 최초 공시(정정·종속회사 제외), 유무상은
  설정으로만. 1주당 배정(DART 본문)이 `min_ratio`(기본 1주, 0이면 안 봄) 이상일 때만 산다 — 본문을 읽기 전엔 주문을
  기다리고, 미달·못 읽음이면 그 즉시 '매수 안 함'. 계좌별 **자동 매수 스위치(기본 꺼짐)**가 켜진 계좌에만 카드를 올린다 —
  사지 않는 공시(유무상 제외·배정 미달·감지 때 목표 시각이 이미 지남·시가 상한 초과·기한 넘김)도 손절·익절을 끈 '수동' 카드로 남는다(사람이 권리락 뒤 지켜보다 지운다).
  설정 '새 공시는 등록만'(`register_only`, 기본 꺼짐)이면 새 공시는 모두 사지 않고 '수동' 카드로만 올린다 — 이미 매수 대기·자동 감시 중인 종목은 그대로 진행.
  금액(기본 100만), 익절 +10% 절반 → 나머지는 +20% 전량(`take_profit_final_pct`) 또는 고점 −10% 트레일링(`take_profit_trail`·`trail_pct`, 바닥 `trail_floor` 기본 본전=평단 — 매도선 max(고점×0.9, 평단)) 중 먼저 오는 쪽·손절 −15%(평단 대비, 절반 판 뒤에도, 산 뒤엔 종목별로 % 또는 선으로
  변경 — 수동 매매 `ExitRule`). 권리락일부터 신주 상장 전까지는 계좌 평단(kt00018)이 권리락 전 값이라 손절·익절 평단을
  (1+배정)으로 나눠 쓰고, 권리락 전 가격(라인·절반 익절 기준·트레일링 고점)은 권리락일 첫 판정에 한 번 나눈다(권리락일 이후에 저장한 라인은 그대로 — `exits_day`, `ManualItem.ex_adj`,
  권리락 전부터 든 수량에만(권리락일 이후 매수분은 체결 기록으로 뺌) — 보유가 늘면(신주 입고) 또는 상장일부터 계좌 평단 그대로). 예전 저장값이 옛 기본값(+25%/−10%) 그대로면 새 기본값으로 옮긴다(`version` 2), `version` 3 전 저장값은 익절만 +10% 절반 → +20%로 옮긴다. `version` 4 전 저장값은 나머지 트레일링(−10%, 바닥 본전)을 켠다(이미 산 카드의 규칙은 그대로).
  장중 공시는 매매정지 → 약 40분 뒤 재개 단일가가 첫 체결(`resume_min`, `kind="intraday"` — 그대로 산다). 장전·장후 공시와
  재개가 15:20을 넘는 장중 공시는 다음 장 시작 단일가(`kind="open"`)에서, 시가 예상가가 기준가 +`open_max_pct`(10%) 이하일
  때만 산다(주문 방식이 시장가·상한가여도 예상가 확인 뒤). 주문 방식: 예상 체결가(기본, 단일가 마감
  `lead_sec`초 전 ka10001 `exp_cntr_pric`로 수량 → 상한가 지정가) / 상한가 지정가 / 시장가 / 재개 후 첫 체결가.
  카드 상태: 매수 대기 / 자동 감시 / 수동 / 갭상승 대기. [수동으로]는 언제든(`POST .../bonus/{code}/manual`), 수동에서
  **갭상승 모드**(`PUT .../bonus/{code}/gap`): 켠 날 다음 거래일부터 매일 장 시작 직후 일봉으로 시가 ≥ 전일 종가(옵션: 전일
  양봉이면 전일 시가) × (1+g%)면 금액만큼 시장가 → 갭상승용 손절·익절(기본 −3%/+10%, % 또는 가격) 감시. 안 맞으면 다음 날 다시.
  카드가 화면을 떠나는 건 [수동 매매 화면으로](origin `from_bonus`)·[구간 매매로](보유 0일 때, 구간 매매 '설정 중')·삭제뿐.
  권리락 일정: 공시 감지 뒤 DART 본문(`fetch_terms`, 실패 시 2분마다 5회)으로 1주당 배정·신주배정기준일·상장예정일 →
  권리락일 = 기준일 직전 평일(예정). KIND 권리락 안내(코스닥 '권리락(무상증자)'는 '무상증자' 검색에, 유가 '권리락 기준가격
  안내'는 5번에 한 번 '권리락' 검색)가 오면 안내 다음 평일로 확정. 카드 일봉에 공시·권리락 안내·권리락일 표시(Chart `eventMarks`).
  거부(정지 중)면 15초마다 재시도, 재시도 전 계좌 보유·미체결 확인(중복 매수 방지), 기한 = 목표일 15:30.
  데모(수동 장 시계)는 요일·장 시간을 무시하고 `/api/bonus/simulate`로 가짜 공시를 넣는다(키움 계좌가 있으면 409).
  09:00 보호: 어느 계좌든 [상한가 매매] 1차 주문이 남아 있으면(`Hub.ulc_first_orders_pending`, 대금 양봉과 공용)
  무상증자 매매의 키움 호출(조회·주문)은 최대 90초 기다린다 — REST 게이트가 프로세스 전역이라서. KIND 조회는
  08:59:30~09:01:30에 쉬고, WS 방송은 새 공시·감시 상태 변화 때만(`bonus_watch` / `bonus_watch_status`).
- **큰 체결 관찰**(`big_tick.py`): "구간에 들어오면 바로 사지 말고 큰 매수 체결을 따라 사자"는 아이디어의
  근거 수집용. 주문 규칙은 그대로 두고 기록만 한다 — 기준(배율·금액·합산 창)은 몇 주 쌓인 기록으로 고른 뒤
  진입 조건으로 넣을지 정한다. 이후 가격 경로는 분석할 때 분봉으로 붙인다.
- **상한가 매매와의 병행**: 서로 다른 종목이면 두 전략이 동시에 돈다. 공유 자원은 계좌 현금과
  REST 게이트뿐이라 두 가지를 보완했다 — (1) **예수금 가드**: [감시 시작] 전에 주문가능금액
  (kt00001)을 조회해 `다른 전략 약정(다른 대금 양봉 매매 남은 차수 + MONITOR/AUTO 종목의
  max_buy_amount) + 1차 금액`을 못 대면 409로 막고, 계획 전체를 못 대면 경고만 남긴다
  (주문가능금액을 못 얻는 mock 등에서는 검사를 건너뛴다). (2) **09:00 주문 우선순위**:
  대금 양봉 1차 매수는 [상한가 매매]에 1차 주문을 아직 못 낸 AUTO_TRADING 종목이 있으면 양보한다
  (최대 `ULC_YIELD_MAX_SEC`=90초). ULC는 시가 직후 몇 초가 전부지만 대금 양봉 매매는 급하지 않다.

## 규칙 / 관례

- **코드가 진실원**. 문서(`docs/`, README)는 코드를 뒤따른다 — 불일치 시 코드 확인.
- 주석·커밋 메시지·UI 문자열은 **한국어**.
- provider는 mock/kiwoom 어느 쪽이든 `base.py`의 동일 계약을 지킨다. 새 데이터
  소스나 브로커 기능은 ABC에 먼저 반영.
- kiwoom API에는 명세서만 보면 빠지는 함정이 많다(주문 필드 시프트, 0B 거래량
  FID, 부호/제로패딩 가격, 종목코드 `A` 접두, WebSocket PING echo 등).
  `providers/kiwoom_api.py` 상단 주석에 정리돼 있으니 그쪽 수정 전 반드시 읽을 것.
- 봉/틱 시간축은 KST 벽시계를 UTC인 것처럼 환산한다(lightweight-charts가 UTC
  렌더링). `market_clock.chart_epoch` 참고. 시간축 회귀는 `test_chart_axis.py`.
- 새 기능은 `backend/tests/`에 회귀 테스트를 추가한다(WS 버스는 `FakeManager`로
  대체, `_persist`는 꺼서 `state.json`을 건드리지 않음 — `conftest.py` 참고).
- `dev.sh`는 서버를 `setsid`(새 세션)로 띄운다. 따라서 `trap`에 **`SIGHUP`이
  반드시 있어야** 한다 — 빠지면 SSH 끊김·터미널 종료 시 스크립트만 죽고 서버는
  SIGHUP 면역이라 고아로 남아 포트 8000을 영구 점유한다. 실제로 겪은 문제다.

## 참조 프로젝트

### `/home/rblue/work/kiwoom` — 키움 API 연동 모듈 (설계 참조용, 런타임 의존 없음)

초기 설계의 참고 코드였다. 현재 Bach는 키움 연동을 `providers/kiwoom_api.py`에
**self-contained**로 재구현했으므로 이 프로젝트를 import 하지 않는다.
전략 사양 원문(`doc/상한가 전략.md`, `doc/상한가 전략 시각화.md`,
`trading_config.yaml`)을 확인할 때만 참고한다.

## 문서 (`docs/`)

- [trading-strategy.md](docs/trading-strategy.md) — ULC 자동매매 전략 (구현 기준)
- [kiwoom_rest_api_full_v4.md](docs/kiwoom_rest_api_full_v4.md) — 키움 REST API 명세 (국내·미국주식·실시간·오류코드). PDF + JSON 원문 병합본
- [kiwoom-rest-api-spec.json](docs/kiwoom-rest-api-spec.json) — 같은 명세의 기계 판독용 JSON 원본 (필수 여부·Header/Body 구분은 없음)
- [remote-access-proxy-websocket.md](docs/remote-access-proxy-websocket.md) — HTTP 프록시 경유 시 WebSocket 끊김 원인/우회(SSH 포워딩)
