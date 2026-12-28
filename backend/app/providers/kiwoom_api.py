"""키움증권 REST/WebSocket 클라이언트 — self-contained.

`docs/kiwoom_rest_api_full_v4.md` 공식 명세를 기준으로 Bach 내부에 직접 구현했다.
외부 `kiwoom` 프로젝트를 런타임에 import 하지 않는다.

⚠️ 명세서만 보면 빠지는 함정들(키움 파이썬 코드에서 확인):

1. **주문 필드 시프트 (kt10000/kt10001)** — 명세 표에서 "0:보통,3:시장가,6:최유리…"
   설명이 `ord_uv` 행에 붙어 있으나 실제로는 `trde_tp`(매매구분) 값이다.
   시장가 주문 = ``trde_tp="3"``, ``ord_uv=""``. `dmst_stex_tp="KRX"` 필수.
   (v4 명세에서는 `trde_tp` 행에 바르게 붙어 있다 — v3 문서의 표 추출 결함이었다.)
2. **0B 실시간 거래량 FID** — 거래량은 FID 15(체결량)/13(누적거래량)이다.
   FID 11은 *전일대비*(가격 변화)이므로 거래량으로 쓰면 안 된다.
   가격=10, 시가=16, 고가=17, 저가=18.
3. **부호/제로패딩 가격** — 모든 가격 문자열은 ``+/-`` 부호와 0-padding을 포함한다.
   반드시 ``abs()`` + strip 으로 파싱한다(부호는 등락 방향일 뿐).
4. **계좌 종목코드 접두 'A'** — kt00018 응답의 ``stk_cd``는 ``A005930`` 형태 →
   ``lstrip("A")`` 필요.
5. **호스트 분기** — mock(모의투자)/live(실전) 호스트를 KIWOOM_MOCK 으로 분기한다.
6. **WebSocket PING** — 서버가 보내는 ``trnm:"PING"`` 메시지를 그대로 echo 해야
   연결이 유지된다. ``LOGIN`` 응답 ``return_code==0`` 확인 후 ``REG`` 등록.
7. **분봉 응답** — ``ka10080``은 최신봉부터(newest-first) 반환하며 cont-yn/next-key로
   페이징한다. 체결일시는 ``cntr_tm``(YYYYMMDDHHMMSS; v4 명세에서 ``cntr_dt``는
   삭제됐지만 호환을 위해 둘 다 읽는다), 종가는 ``cur_prc``
   (``close_pric`` 아님), 거래량은 ``trde_qty``.
8. **시간외 체결이 '현재가·종가'에 섞인다** (2026-09-28 뷰노로 확인) — KRX 코드로
   조회해도 15:30 이후 체결(~19:57)이 분봉·일봉·현재가(ka10001/ka10081 ``cur_prc``)에
   반영된다. 정규장 종가는 분봉의 15:30 봉(종가 단일가)이다. 거래소별 코드는
   ``338220``(KRX) / ``338220_NX``(NXT, 08:00 프리마켓부터) / ``338220_AL``(통합,
   거래량 합산)이고, 순위 API는 ``stex_tp``(1 KRX, 2 NXT, 3 통합)로 고른다.
9. **장전 단일가 예상체결가가 REST에 없다** (2026-11-23~28 확인) — 08:40·08:59:40에 ka10001
   ``exp_cntr_pric``는 빈 값, 08:40의 ka10007·ka10095는 ``-0``(ka10007 예상 매도·매수 호가만
   NXT 값). 08:59:40에는 ka10007·ka10095와 실시간 0H(주식예상체결)가 같은 값을 준다(2026-11-30 확인) —
   시가 단일가 1차는 0H(``KiwoomProvider.auction_expected``)를 쓴다.
10. **계좌 TR은 TR별 초당 1회** (2026-11-12 18시부터, 이전 5회) — kt00001·kt00007·kt00018 등
   19개(``ACCOUNT_TRS``). 넘으면 1700 '허용된 API 요청 개수를 초과'. 게이트가 같은 TR·같은
   토큰끼리 ``ACCOUNT_TR_INTERVAL`` 간격을 두고, 본문으로 온 1700~1702도 물러섰다 재시도한다.
"""
from __future__ import annotations

import calendar
import logging
import re
import threading
import time as _time
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional

import requests

from ..event_log import record_event
from ..timing import mark

logger = logging.getLogger("bach.kiwoom")


class KiwoomRequestError(RuntimeError):
    """안전하게 표시할 수 있는 키움 요청 실패."""


class KiwoomAuthError(KiwoomRequestError):
    """토큰 인증 거부. 본문·인증정보 대신 안전한 오류 식별자만 전달한다."""


def is_auth_error(data: dict) -> bool:
    code = str(data.get("return_code", ""))
    message = str(data.get("return_msg") or "")
    return code == "8005" or bool(re.search(r"\b8005\b", message))

# ---------------------------------------------------------------------------
# REST 호출 게이트 (함정: 동시/연속 호출 시 키움이 HTTP 429로 rate-limit)
# 종목 여러 개를 한꺼번에 추가하면 ka10080가 동시에 날아가 일부가 429 → 빈 봉.
# 전역 게이트로 호출을 MIN_REST_INTERVAL 간격으로 직렬화하고, 429가 보이면
# 전역 쿨다운을 늘려 모든 호출자가 함께 백오프하도록 한다.
#
# 주문(kt10000/kt10001)은 우선 통과한다. 예전엔 호출마다 미래 슬롯을 순서대로
# 예약했기 때문에, 차트 봉 조회(ka10080 페이징)가 여러 슬롯을 먼저 잡아 두면
# 뒤이어 온 손절 매도가 그 줄 끝에서 N×0.35초를 기다렸다. 이제 슬롯은 '보낼
# 수 있는 시점에 가장 먼저 잡는 쪽'이 가져가고, 주문이 대기 중이면 일반
# 호출은 양보한다. 주문의 최대 대기 ≈ 직전 호출 후 남은 간격(≤0.35초) + 429 쿨다운.
# 간격 자체는 주문에도 똑같이 적용한다 — 주문은 재전송하지 않으므로(retries=1)
# 429를 맞으면 그대로 실패하기 때문이다.
# ---------------------------------------------------------------------------
_rest_cond = threading.Condition()
_next_allowed = 0.0           # 다음 호출이 허용되는 monotonic 시각
_orders_waiting = 0           # 게이트 앞에서 대기 중인 주문 수
MIN_REST_INTERVAL = 0.35      # 초당 ~3건

# 계좌 TR 19개는 2026-11-12 18시부터 TR별 초당 1회(이전 5회)다(키움 공지 2026-11-09).
# 전역 0.35초 간격만으로는 같은 TR이 1초 안에 두 번 나가 1700(허용된 API 요청 개수 초과)을
# 맞는다 — 잔고(kt00018)는 주문 직후 캐시를 비워 여러 엔진이 잇달아 부른다.
# 같은 TR·같은 토큰(=앱키, 계좌마다 다르다)끼리 ACCOUNT_TR_INTERVAL 간격을 둔다.
ACCOUNT_TRS = frozenset({
    "kt00001", "kt00002", "kt00003", "kt00004", "kt00005", "kt00007", "kt00008", "kt00009",
    "kt00013", "kt00015", "kt00016", "kt00017", "kt00018",
    "kt50020", "kt50021", "kt50030", "kt50031", "kt50032", "kt50075",
})
ACCOUNT_TR_INTERVAL = 1.05
_tr_next: dict = {}           # (api-id, 토큰 해시) → 그 TR 다음 호출 허용 시각


def _reserve_slot(priority: bool = False, tr_key: Optional[tuple] = None) -> None:
    """전역 직렬화: 보낼 수 있는 시각이 되면 슬롯을 잡는다.

    ``priority=True``(주문)는 대기 중인 일반 호출보다 먼저 슬롯을 가져간다.
    ``tr_key``(계좌 TR)는 같은 키의 직전 호출에서 ``ACCOUNT_TR_INTERVAL`` 도 지나야 한다.
    """
    global _next_allowed, _orders_waiting
    with _rest_cond:
        if priority:
            _orders_waiting += 1
        try:
            while True:
                now = _time.monotonic()
                wait = max(_next_allowed, _tr_next.get(tr_key, 0.0) if tr_key else 0.0) - now
                if wait <= 0 and (priority or _orders_waiting == 0):
                    _next_allowed = now + MIN_REST_INTERVAL
                    if tr_key:
                        _tr_next[tr_key] = now + ACCOUNT_TR_INTERVAL
                    return
                # 시각이 안 됐으면 그때까지, 주문에 양보 중이면 주문이 슬롯을
                # 잡고 깨울 때까지(안전하게 상한을 둔다) 기다린다.
                _rest_cond.wait(wait if wait > 0 else 1.0)
        finally:
            if priority:
                _orders_waiting -= 1
                _rest_cond.notify_all()


def _account_tr_key(headers: dict) -> Optional[tuple]:
    api = headers.get("api-id")
    if api not in ACCOUNT_TRS:
        return None
    return api, hash(headers.get("authorization", ""))


def is_rate_limited(data: dict) -> bool:
    """1700(API별)·1701(전체)·1702(그룹) 유량 초과 응답인가."""
    code = str(data.get("return_code", ""))
    return code in ("1700", "1701", "1702") or bool(
        re.search(r"(?<!\d)170[012](?!\d)", str(data.get("return_msg") or "")))


def _rate_limit_code(data) -> str:
    """유량 초과 응답의 오류코드(1700 API별 / 1701 전체 / 1702 그룹). 본문은 남기지 않는다."""
    if not isinstance(data, dict):
        return ""
    code = str(data.get("return_code", ""))
    if code in ("1700", "1701", "1702"):
        return code
    m = re.search(r"(?<!\d)(170[012])(?!\d)", str(data.get("return_msg") or ""))
    return m.group(1) if m else ""


def _log_rate_limited(api: str, http: int, code: str, attempt: int) -> None:
    """계좌 TR 한도를 TR별(1700)로 볼지 19개 묶음(1702)으로 볼지 가릴 근거."""
    try:
        record_event(f"유량 초과: {api} ({code or 'HTTP ' + str(http)})", event="rest_rate_limited",
                     api=api, http=http, code=code, attempt=attempt + 1,
                     account_tr=api in ACCOUNT_TRS)
    except Exception:  # noqa: BLE001 — 기록 실패가 조회를 막으면 안 된다
        pass


def _penalize(seconds: float) -> None:
    """429 등으로 전역 쿨다운을 늘린다(이후 모든 호출자가 함께 백오프)."""
    global _next_allowed
    with _rest_cond:
        _next_allowed = max(_next_allowed, _time.monotonic() + seconds)


def _post(url: str, headers: dict, body: dict, timeout: float,
          retries: int = 5) -> requests.Response:
    """성공 응답 반환, 실패 시 예외. 주문 호출은 retries=1로 재전송을 금지한다."""
    resp: Optional[requests.Response] = None
    for attempt in range(retries):
        is_order = headers.get("api-id") in ("kt10000", "kt10001", "kt10003")
        if is_order:
            mark("gate_start")
        tr_key = _account_tr_key(headers)
        _reserve_slot(priority=is_order, tr_key=tr_key)
        if is_order:
            mark("http_start")
        try:
            try:
                resp = requests.post(url, headers=headers, json=body, timeout=timeout)
            finally:
                if is_order:
                    mark("http_end")
        except requests.RequestException as e:  # 네트워크 오류도 잠깐 백오프 후 재시도
            logger.warning("REST 연결 오류(%s/%s): %s", attempt + 1, retries, e)
            _penalize(0.4 * (attempt + 1))
            continue
        if resp.status_code == 429:
            try:
                body = resp.json()
            except ValueError:
                body = None
            _log_rate_limited(headers.get("api-id", ""), 429, _rate_limit_code(body), attempt)
            if tr_key:
                with _rest_cond:
                    _tr_next[tr_key] = max(_tr_next.get(tr_key, 0.0),
                                           _time.monotonic() + ACCOUNT_TR_INTERVAL * (attempt + 1))
            _penalize(0.5 * (attempt + 1))
            continue
        if resp.status_code == 401:
            raise KiwoomAuthError(f"{headers.get('api-id')}: HTTP 401")
        try:
            data = resp.json()
        except ValueError:
            raise KiwoomRequestError(f"{headers.get('api-id')}: 응답 파싱 실패") from None
        if isinstance(data, dict) and is_auth_error(data):
            raise KiwoomAuthError(f"{headers.get('api-id')}: 토큰 인증 거부")
        if isinstance(data, dict) and not is_order and is_rate_limited(data):
            # 본문으로 오는 유량 초과도 429처럼 물러섰다가 다시 보낸다(주문은 재전송 금지).
            _log_rate_limited(headers.get("api-id", ""), resp.status_code, _rate_limit_code(data), attempt)
            if tr_key:
                with _rest_cond:
                    _tr_next[tr_key] = max(_tr_next.get(tr_key, 0.0),
                                           _time.monotonic() + ACCOUNT_TR_INTERVAL * (attempt + 1))
            _penalize(0.5 * (attempt + 1))
            continue
        if resp.status_code != 200 or not isinstance(data, dict) or str(data.get("return_code")) != "0":
            raise KiwoomRequestError(f"{headers.get('api-id')}: 요청 실패(HTTP {resp.status_code})")
        return resp
    raise KiwoomRequestError(f"{headers.get('api-id')}: 요청 재시도 한도 초과")

# ---------------------------------------------------------------------------
# 호스트 (mock=모의투자, live=실전)
# ---------------------------------------------------------------------------
_LIVE_REST = "https://api.kiwoom.com"
_MOCK_REST = "https://mockapi.kiwoom.com"
_LIVE_WS = "wss://api.kiwoom.com:10000/api/dostk/websocket"
_MOCK_WS = "wss://mockapi.kiwoom.com:10000/api/dostk/websocket"


def rest_host(mock: bool) -> str:
    return _MOCK_REST if mock else _LIVE_REST


def ws_url(mock: bool) -> str:
    return _MOCK_WS if mock else _LIVE_WS


# ---------------------------------------------------------------------------
# 파싱 유틸
# ---------------------------------------------------------------------------
def parse_price(val) -> float:
    """키움 가격 문자열 파싱: 부호(+/-)·쉼표·제로패딩 제거 후 절댓값."""
    s = str(val).strip().replace(",", "").replace("+", "")
    if not s or s in ("nan", "None"):
        return 0.0
    try:
        return abs(float(s))
    except ValueError:
        return 0.0


def parse_int(val) -> int:
    return int(parse_price(val))


def _kst_epoch(yyyymmddhhmmss: str) -> int:
    """'YYYYMMDDHHMMSS'(KST) → epoch seconds.

    lightweight-charts는 UTC로 렌더링하므로, KST 벽시계 시각이 그대로 보이도록
    naive KST 시각을 UTC인 것처럼 timegm 으로 환산한다(시간축 일관성 목적).
    """
    s = str(yyyymmddhhmmss).strip()
    s = (s + "000000")[:14] if len(s) < 14 else s[:14]
    dt = datetime.strptime(s, "%Y%m%d%H%M%S")
    return calendar.timegm(dt.timetuple())


# ---------------------------------------------------------------------------
# OAuth 토큰 (au10001)
# ---------------------------------------------------------------------------
@dataclass(repr=False, frozen=True)
class AccessToken:
    value: str
    expires_dt: str


def fetch_access_token(appkey: str, secretkey: str, mock: bool = False) -> AccessToken:
    url = f"{rest_host(mock)}/oauth2/token"
    headers = {"Content-Type": "application/json;charset=UTF-8"}
    body = {
        "grant_type": "client_credentials",
        "appkey": appkey,
        "secretkey": secretkey,
    }
    resp = requests.post(url, headers=headers, json=body, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    if data.get("return_code") != 0 or not data.get("token"):
        # 응답의 코드·메시지는 키·토큰을 담지 않아 로그에 남겨도 안전하다. 원인 구분에
        # 필요하다(예: 8001 키 검증 실패 / 8050 IP 미등록 / 8030 실전·모의 불일치).
        code, message = data.get("return_code"), str(data.get("return_msg") or "").strip()
        exc = KiwoomAuthError(f"키움 토큰 발급 실패 [return_code={code}] {message}".strip())
        exc.return_code, exc.return_msg = code, message
        raise exc
    return AccessToken(str(data["token"]), str(data.get("expires_dt") or ""))


def get_access_token(appkey: str, secretkey: str, mock: bool = False) -> str:
    """단발성 진단 스크립트용. 장기 실행 제공자는 만료일도 보관한다."""
    return fetch_access_token(appkey, secretkey, mock).value


# ---------------------------------------------------------------------------
# 종목명 (ka10007 시세표성정보)
# ---------------------------------------------------------------------------
def fetch_quote(token: str, code: str, mock: bool = False) -> Optional[dict]:
    """ka10007로 종목명+현재가/시고저를 한 번에 조회. 실패 시 None.

    반환: {name, price, open, high, low}. 가격은 부호/패딩 처리된 절댓값.
    """
    url = f"{rest_host(mock)}/api/dostk/mrkcond"
    headers = {
        "Content-Type": "application/json;charset=UTF-8",
        "authorization": f"Bearer {token}",
        "api-id": "ka10007",
    }
    resp = _post(url, headers, {"stk_cd": code}, timeout=10, retries=3)
    if resp is None or resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return None
    if data.get("return_code") != 0:
        return None
    return {
        "name": (data.get("stk_nm") or "").strip() or None,
        "price": parse_price(data.get("cur_prc")),
        "open": parse_price(data.get("open_pric")),
        "high": parse_price(data.get("high_pric")),
        "low": parse_price(data.get("low_pric")),
    }


# 정규장에도 30분마다 한 번만 체결되는(단일가 매매) 지정. ka10100 감리구분(auditInfo)·투자유의(orderWarning).
# 2026-12-15 한국전자인증(041460): 09:00·09:30·10:00 봉만 있고 IOC 지정가 주문이 거부됨.
def single_price_reason(info: dict) -> str:
    """종목정보(ka10100)에서 단일가 매매 사유. 연속 매매면 ""."""
    audit = str(info.get("auditInfo") or "")
    warning = str(info.get("orderWarning") or "").strip()
    if "거래정지" in audit:
        return "거래정지"
    if "단기과열" in audit or warning == "3":
        return "단기과열종목"
    if warning == "2":
        return "정리매매"
    if "관리종목" in audit:
        return "관리종목"
    return ""


def fetch_stock_info(token: str, code: str, mock: bool = False) -> Optional[dict]:
    """ka10100 종목정보: 감리구분·투자유의와 단일가 매매 사유. 실패하면 None."""
    url = f"{rest_host(mock)}/api/dostk/stkinfo"
    headers = {"Content-Type": "application/json;charset=UTF-8",
               "authorization": f"Bearer {token}", "api-id": "ka10100"}
    resp = _post(url, headers, {"stk_cd": code}, timeout=10, retries=3)
    if resp is None or resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return None
    if data.get("return_code") != 0:
        return None
    return {"audit": str(data.get("auditInfo") or ""), "warning": str(data.get("orderWarning") or ""),
            "single_price": single_price_reason(data)}


def fetch_price_limits(token: str, code: str, mock: bool = False) -> Optional[dict]:
    """ka10001 당일 공식 기준가·상한가·하한가. 실패하거나 값이 없으면 None.

    기준가는 전일 정규장 종가(함정 8 — 일봉 종가와 다를 수 있다). 장전(08시대)에도
    당일 값으로 채워져 있다(2026-09-29 확인).
    """
    url = f"{rest_host(mock)}/api/dostk/stkinfo"
    headers = {"Content-Type": "application/json;charset=UTF-8",
               "authorization": f"Bearer {token}", "api-id": "ka10001"}
    resp = _post(url, headers, {"stk_cd": code}, timeout=10, retries=3)
    if resp is None or resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return None
    if data.get("return_code") != 0:
        return None
    base, upper = parse_price(data.get("base_pric")), parse_price(data.get("upl_pric"))
    if base <= 0 or upper <= base:
        return None
    return {"base": base, "upper": upper, "lower": parse_price(data.get("lst_pric"))}


def fetch_auction_quote(token: str, code: str, mock: bool = False) -> Optional[dict]:
    """ka10001 기준가·상한가·현재가 + 예상체결가. 실패하면 None.

    예상체결가(``exp_cntr_pric``)는 단일가 접수 중(장 시작 전·매매정지 후 재개 단일가)에만
    의미가 있고 그 밖에는 0이거나 직전 값이다 — 쓰는 쪽이 시점을 가린다. 캐시하지 않는다.
    ``raw`` 에 응답 원문(JSON)을 함께 돌려준다 — 예상가가 0으로 오는 경우(2026-11-23 18064K 08:59:40)를
    되짚을 근거다. ``return_code`` 가 0이 아니어도 값을 0으로 채워 원문과 함께 돌려준다.
    """
    url = f"{rest_host(mock)}/api/dostk/stkinfo"
    headers = {"Content-Type": "application/json;charset=UTF-8",
               "authorization": f"Bearer {token}", "api-id": "ka10001"}
    resp = _post(url, headers, {"stk_cd": code}, timeout=10, retries=1)
    if resp is None:
        return None
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return {"base": 0.0, "upper": 0.0, "price": 0.0, "expected": 0.0, "expected_qty": 0,
                "raw": {"http_status": resp.status_code, "text": resp.text[:2000]}}
    if not isinstance(data, dict):
        data = {"body": data}
    if resp.status_code != 200 or data.get("return_code") != 0:
        return {"base": 0.0, "upper": 0.0, "price": 0.0, "expected": 0.0, "expected_qty": 0,
                "raw": {"http_status": resp.status_code, **data}}
    return {"base": parse_price(data.get("base_pric")), "upper": parse_price(data.get("upl_pric")),
            "price": parse_price(data.get("cur_prc")),
            "expected": parse_price(data.get("exp_cntr_pric")),
            "expected_qty": parse_int(data.get("exp_cntr_qty")),
            "raw": data}


# 예상체결가 후보 조회에서 남길 필드(응답 원문 전체는 너무 길다).
_PROBE_KEYS = ("return_code", "return_msg", "tm", "cur_prc", "base_pric", "exp_cntr_pric", "exp_cntr_qty",
               "exp_sel_pri_bid", "exp_buy_pri_bid", "exp_cntr_tm")


def _probe_fields(data: dict) -> dict:
    out = {k: data.get(k) for k in _PROBE_KEYS if k in data}
    out.update({k: v for k, v in data.items() if k.startswith("exp_") and k not in out})
    return out


def fetch_expected_probe(token: str, code: str, mock: bool = False) -> dict:
    """ka10007(시세표성정보)·ka10095(관심종목정보)의 예상체결 관련 필드 원문 — 확인용.

    ka10001이 장전 단일가에 예상체결가를 비워 준다(2026-11-24~28 8건 전부). 같은 시각에 다른 두
    API는 값을 주는지 원문으로 남겨 가린다. 주문 판단에는 쓰지 않는다. API마다 실패를 따로 담는다.
    """
    out: dict = {}
    for api, path, body in (("ka10007", "mrkcond", {"stk_cd": code}),
                            ("ka10095", "stkinfo", {"stk_cd": code})):
        headers = {"Content-Type": "application/json;charset=UTF-8",
                   "authorization": f"Bearer {token}", "api-id": api}
        try:
            resp = _post(f"{rest_host(mock)}/api/dostk/{path}", headers, body, timeout=10, retries=1)
            data = resp.json()
        except Exception as exc:  # noqa: BLE001 — 확인용 조회라 실패도 기록만
            out[api] = {"error": type(exc).__name__}
            continue
        if not isinstance(data, dict):
            out[api] = {"http_status": resp.status_code, "body": str(data)[:500]}
            continue
        if api == "ka10095":
            rows = data.get("atn_stk_infr") or []
            row = rows[0] if rows and isinstance(rows[0], dict) else {}
            out[api] = {"http_status": resp.status_code, "return_code": data.get("return_code"),
                        "return_msg": data.get("return_msg"), **_probe_fields(row)}
        else:
            out[api] = {"http_status": resp.status_code, **_probe_fields(data)}
    return out


def fetch_ask3(token: str, code: str, mock: bool = False) -> float:
    """ka10004 KRX 매도 3호가. 유효한 가격이 없으면 0."""
    url = f"{rest_host(mock)}/api/dostk/mrkcond"
    headers = {"Content-Type": "application/json;charset=UTF-8",
               "authorization": f"Bearer {token}", "api-id": "ka10004"}
    resp = _post(url, headers, {"stk_cd": code}, timeout=10, retries=1)
    return parse_price(resp.json().get("sel_3th_pre_bid"))


def fetch_stock_name(token: str, code: str, mock: bool = False) -> Optional[str]:
    """종목명만 필요할 때의 얇은 래퍼."""
    q = fetch_quote(token, code, mock=mock)
    return q.get("name") if q else None


# ---------------------------------------------------------------------------
# 당일 상한가 (ka10017)
# ---------------------------------------------------------------------------
def base_code(raw) -> str:
    """거래소별 종목코드(``A338220``, ``338220_AL``, ``338220_NX``) → 6자리 코드."""
    return str(raw or "").strip().lstrip("A").split("_")[0]


def fetch_upper_limits(token: str, mock: bool = False, exchange: str = "3") -> Optional[List[dict]]:
    """ka10017 당일 상한가 종목을 정규화한다.

    ``None``은 호출 실패, 빈 목록은 정상 응답이지만 해당 종목이 없음을 뜻한다.
    과거 날짜를 받지 않는 API라 과거 스크리닝에는 사용하지 않는다.
    """
    url = f"{rest_host(mock)}/api/dostk/stkinfo"
    headers = {
        "Content-Type": "application/json;charset=UTF-8",
        "authorization": f"Bearer {token}",
        "api-id": "ka10017",
    }
    body = {
        "mrkt_tp": "000",       # 전체 시장
        "updown_tp": "1",       # 상한
        "sort_tp": "1",         # 종목코드순
        "stk_cnd": "0",         # 전체
        "trde_qty_tp": "0000",
        "crd_cnd": "0",
        "trde_gold_tp": "0",
        # 기본 3=통합(KRX+NXT): 시간외에 상한가에 닿은 종목도 잡는다. 1=KRX.
        "stex_tp": exchange,
    }
    resp = _post(url, headers, body, timeout=10, retries=3)
    if resp is None or resp.status_code != 200:
        status = resp.status_code if resp is not None else "—"
        logger.warning("당일 상한가 조회 실패(HTTP %s)", status)
        return None
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        logger.warning("당일 상한가 응답 파싱 실패")
        return None
    if data.get("return_code") != 0:
        logger.warning("당일 상한가 조회 거부: %s", data.get("return_msg"))
        return None

    out: List[dict] = []
    for row in data.get("updown_pric") or []:
        code = base_code(row.get("stk_cd"))
        price = parse_int(row.get("cur_prc"))
        change = parse_int(row.get("pred_pre"))
        if not code or price <= 0:
            continue
        out.append({
            "code": code,
            "name": str(row.get("stk_nm") or "").strip(),
            "price": price,
            "prev_close": max(0, price - change),
            "change_pct": parse_price(row.get("flu_rt")),
            "volume": parse_int(row.get("trde_qty")),
        })
    return out


# ---------------------------------------------------------------------------
# 당일 거래대금 상위 양봉 (ka10032 + ka10028)
#
# 한 API로는 안 된다: ka10032(거래대금상위)는 거래대금은 주지만 시가가 없고,
# ka10028(시가대비등락률)은 시가·시가대비는 주지만 거래대금 값이 없다(조건
# 필터만 있고 150억 단계도 없다). 그래서 ka10032로 거래대금 ≥ 기준 종목을
# 고르고, ka10028(거래대금 ≥100억, 시가대비 상위)의 시가·현재가를 종목코드로
# 붙인다. ka10028 '상위'는 시가대비 ≥0 종목만 내려주므로, 기준 이상 종목 중
# 시가보다 오른 종목은 빠짐없이 들어 있다(없으면 하락/보합 종목).
# 거래소는 KRX(stex_tp=1) — 차트 일봉 거래대금 띠와 같은 기준이다.
# ---------------------------------------------------------------------------
def _paged_rows(url: str, api_id: str, token: str, body: dict, key: str,
                stop=None, max_pages: int = 30) -> Optional[List[dict]]:
    """연속조회로 목록을 모은다. ``stop(row)``가 참이면 그 페이지에서 멈춘다.

    ``None``은 호출 실패(부분 결과로 잘못 판단하지 않도록 전체를 버린다).
    """
    base = {
        "Content-Type": "application/json;charset=UTF-8",
        "authorization": f"Bearer {token}",
        "api-id": api_id,
    }
    rows: List[dict] = []
    cont_yn, next_key = "N", ""
    for _ in range(max_pages):
        hdr = dict(base)
        if cont_yn == "Y" and next_key:
            hdr["cont-yn"] = "Y"
            hdr["next-key"] = next_key
        try:
            resp = _post(url, hdr, body, timeout=10, retries=3)
        except KiwoomAuthError:
            raise  # 어댑터(_call)가 토큰을 갱신하고 재시도한다
        except KiwoomRequestError as e:
            logger.warning("%s 조회 실패: %s", api_id, e)
            return None
        if resp is None or resp.status_code != 200:
            logger.warning("%s 조회 실패(HTTP %s)", api_id,
                           resp.status_code if resp is not None else "—")
            return None
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            logger.warning("%s 응답 파싱 실패", api_id)
            return None
        if str(data.get("return_code")) != "0":
            logger.warning("%s 조회 거부: %s", api_id, data.get("return_msg"))
            return None
        page = [r for r in (data.get(key) or []) if isinstance(r, dict)]
        rows.extend(page)
        headers = getattr(resp, "headers", None) or {}
        cont_yn, next_key = headers.get("cont-yn", "N"), headers.get("next-key", "")
        if cont_yn != "Y" or not page or (stop and stop(page[-1])):
            break
    return rows


# ka10099 시장구분 중 상장지수상품(ETF·ETN). 거래대금·등락률 순위 API(ka10032 등)에는
# ETF 제외 조건이 없거나 API마다 달라, 종목 목록으로 코드를 모아 직접 가른다.
ETP_MARKETS = ("8", "60", "70", "90")   # ETF, ETN, 손실제한 ETN, 변동성 ETN


def fetch_etp_codes(token: str, mock: bool = False) -> Optional[set]:
    """ETF·ETN 종목코드 집합. ``None``은 호출 실패(일부 시장만 받은 결과도 버린다)."""
    codes: set = set()
    for market in ETP_MARKETS:
        rows = _paged_rows(f"{rest_host(mock)}/api/dostk/stkinfo", "ka10099", token,
                           {"mrkt_tp": market}, "list", max_pages=50)
        if rows is None:
            return None
        codes.update(str(r.get("code") or "").strip().lstrip("AQ") for r in rows)
    codes.discard("")
    return codes


def fetch_big_candles(token: str, min_amount_krw: int,
                      mock: bool = False) -> Optional[dict]:
    """당일 거래대금 ≥ ``min_amount_krw`` 이면서 현재가 > 시가(양봉)인 종목.

    반환: ``{"scanned": 거래대금 기준 이상 종목 수, "stocks": [...]}``.
    ``None``은 호출 실패, ``stocks``가 비면 정상 응답이지만 해당 종목이 없음.
    종목 dict: code, name, open, high(고가), price(현재가), change_pct(전일대비 %),
    volume, amount(원).
    """
    min_mil = min_amount_krw / 1_000_000   # ka10032 거래대금 단위: 백만원
    ranked = _paged_rows(
        f"{rest_host(mock)}/api/dostk/rkinfo", "ka10032", token,
        {"mrkt_tp": "000", "mang_stk_incls": "1", "stex_tp": "1"},
        "trde_prica_upper",
        # 거래대금 내림차순이라 기준 미만이 보이면 더 볼 필요가 없다.
        stop=lambda r: parse_price(r.get("trde_prica")) < min_mil,
    )
    if ranked is None:
        return None
    rising = _paged_rows(
        f"{rest_host(mock)}/api/dostk/stkinfo", "ka10028", token,
        {
            "sort_tp": "1",            # 시가 기준
            "trde_qty_cnd": "0000",
            "mrkt_tp": "000",
            "updown_incls": "1",       # 상·하한가 포함
            "stk_cnd": "0",
            "crd_cnd": "0",
            "trde_prica_cnd": "1000",  # 거래대금 100억 이상(150억 단계는 없다)
            "flu_cnd": "1",            # 시가대비 상위
            "stex_tp": "1",
        },
        "open_pric_pre_flu_rt",
        # 시가대비 내림차순. 0 이하부터는 양봉이 아니다.
        stop=lambda r: _signed(r.get("open_pric_pre")) <= 0,
    )
    if rising is None:
        return None

    by_code = {str(r.get("stk_cd") or "").strip().lstrip("A"): r for r in rising}
    out: List[dict] = []
    scanned = 0
    for r in ranked:
        amount = int(round(parse_price(r.get("trde_prica")) * 1_000_000))
        if amount < min_amount_krw:
            continue
        scanned += 1
        code = str(r.get("stk_cd") or "").strip().lstrip("A")
        row = by_code.get(code)
        if not code or row is None:
            continue
        open_ = parse_int(row.get("open_pric"))
        price = parse_int(row.get("cur_prc"))
        if open_ <= 0 or price <= open_:
            continue
        out.append({
            "code": code,
            "name": str(r.get("stk_nm") or row.get("stk_nm") or "").strip(),
            "open": open_,
            "high": parse_int(row.get("high_pric")),
            "price": price,
            "change_pct": _signed(row.get("flu_rt")),
            "volume": parse_int(r.get("now_trde_qty")),
            "amount": amount,
        })
    return {"scanned": scanned, "stocks": out}


def _signed(val) -> float:
    """부호를 살리는 백분율 파싱('+1.23' → 1.23, '-0.50' → -0.5)."""
    s = str(val or "").strip().replace(",", "")
    try:
        return float(s) if s else 0.0
    except ValueError:
        return 0.0


# ---------------------------------------------------------------------------
# 분봉 차트 (ka10080)
# ---------------------------------------------------------------------------
def fetch_min_bars(
    token: str,
    code: str,
    tic_scope: int,
    mock: bool = False,
    today: Optional[str] = None,
    lookback_extra: int = 60,
    max_pages: int = 50,
) -> List[dict]:
    """분봉을 시간 오름차순(normalized)으로 반환.

    가장 최근 거래일 봉 전체 + 이전 ``lookback_extra``개(SMA 계산용)를 포함하도록
    충분히 페이징한다. today가 지정되면 그 날짜를 기준으로 한다.
    반환 dict: {time(epoch), open, high, low, close, volume, _date}.
    """
    import time as _time

    # 날짜 미지정 시 첫 응답의 최신 거래일을 사용한다. 주말·휴일에는 오늘 날짜를
    # 기준으로 찾으면 직전 거래일의 하루치가 아닌 끝 60봉만 남는다.
    session_date = today
    url = f"{rest_host(mock)}/api/dostk/chart"
    base_hdr = {
        "Content-Type": "application/json;charset=UTF-8",
        "authorization": f"Bearer {token}",
        "api-id": "ka10080",
    }
    body = {"stk_cd": code, "tic_scope": str(tic_scope), "upd_stkpc_tp": "1"}

    rows: List[dict] = []
    cont_yn, next_key = "N", ""
    older_seen = 0  # today 이전 날짜 봉 수집 개수
    for _ in range(max_pages):
        hdr = dict(base_hdr)
        if cont_yn == "Y" and next_key:
            hdr["cont-yn"] = "Y"
            hdr["next-key"] = next_key
        resp = _post(url, hdr, body, timeout=15)
        if resp is None or resp.status_code != 200:
            sc = resp.status_code if resp is not None else "—"
            logger.warning("[%s] 분봉 조회 실패(HTTP %s)", code, sc)
            break
        try:
            data = resp.json()
        except Exception as e:  # noqa: BLE001
            logger.warning("[%s] 분봉 파싱 오류: %s", code, e)
            break
        if data.get("return_code") != 0:
            logger.warning("[%s] 분봉 API 오류: %s", code, data.get("return_msg"))
            break
        page = data.get("stk_min_pole_chart_qry") or []
        if isinstance(page, dict):
            page = [page]
        for raw in page:
            dt_raw = str(raw.get("cntr_dt") or raw.get("cntr_tm") or "").strip()
            d8 = dt_raw[:8]
            if session_date is None and len(d8) == 8:
                session_date = d8
            o = parse_price(raw.get("open_pric"))
            rows.append({
                "time": _kst_epoch(dt_raw),
                "open": o,
                "high": parse_price(raw.get("high_pric")) or o,
                "low": parse_price(raw.get("low_pric")) or o,
                "close": parse_price(raw.get("cur_prc")) or o,
                "volume": parse_price(raw.get("trde_qty")),
                "_date": d8,
            })
            if session_date and d8 and d8 < session_date:
                older_seen += 1
        cont_yn = resp.headers.get("cont-yn", "N")
        next_key = resp.headers.get("next-key", "")
        if older_seen >= lookback_extra or cont_yn != "Y" or not next_key:
            break
        _time.sleep(0.15)

    rows.sort(key=lambda r: r["time"])
    # 기준 거래일 첫 봉 인덱스 → 그 앞 lookback_extra개만 남기고 절삭
    first_today = next((i for i, r in enumerate(rows) if r["_date"] >= session_date), None) if session_date else None
    if first_today is None:
        return rows[-lookback_extra:] if lookback_extra else rows
    start = max(0, first_today - lookback_extra)
    return rows[start:]


def fetch_min_bars_on(
    token: str,
    code: str,
    day: str,
    tic_scope: int = 1,
    mock: bool = False,
    max_pages: int = 10,
) -> List[dict]:
    """특정 거래일(YYYYMMDD) 하루치 분봉을 시간 오름차순으로 반환(백테스트용).

    ka10080 의 ``base_dt`` 로 그 날짜부터 과거로 페이징하고, 해당 날짜 봉만 남긴다.
    반환 dict: {time(epoch), open, high, low, close, volume, _date, _hhmm}.
    """
    import time as _time

    url = f"{rest_host(mock)}/api/dostk/chart"
    base_hdr = {
        "Content-Type": "application/json;charset=UTF-8",
        "authorization": f"Bearer {token}",
        "api-id": "ka10080",
    }
    body = {"stk_cd": code, "tic_scope": str(tic_scope), "upd_stkpc_tp": "1", "base_dt": day}
    by_time: dict = {}
    cont_yn, next_key = "N", ""
    for _ in range(max_pages):
        hdr = dict(base_hdr)
        if cont_yn == "Y" and next_key:
            hdr["cont-yn"] = "Y"
            hdr["next-key"] = next_key
        resp = _post(url, hdr, body, timeout=15)
        if resp is None or resp.status_code != 200:
            sc = resp.status_code if resp is not None else "—"
            raise KiwoomRequestError(f"[{code}] {day} 분봉 조회 실패(HTTP {sc})")
        data = resp.json()
        if data.get("return_code") != 0:
            raise KiwoomRequestError(f"[{code}] {day} 분봉 API 오류: {data.get('return_msg')}")
        page = data.get("stk_min_pole_chart_qry") or []
        if isinstance(page, dict):
            page = [page]
        older = False
        for raw in page:
            dt_raw = str(raw.get("cntr_tm") or "").strip()
            if dt_raw[:8] != day:
                older = older or dt_raw[:8] < day
                continue
            o = parse_price(raw.get("open_pric"))
            by_time[dt_raw] = {
                "time": _kst_epoch(dt_raw),
                "open": o,
                "high": parse_price(raw.get("high_pric")) or o,
                "low": parse_price(raw.get("low_pric")) or o,
                "close": parse_price(raw.get("cur_prc")) or o,
                "volume": parse_price(raw.get("trde_qty")),
                "_date": day,
                "_hhmm": dt_raw[8:12],
            }
        cont_yn = resp.headers.get("cont-yn", "N")
        next_key = resp.headers.get("next-key", "")
        if older or cont_yn != "Y" or not next_key:
            break
        _time.sleep(0.3)
    return sorted(by_time.values(), key=lambda r: r["time"])


# ---------------------------------------------------------------------------
# 일봉 차트 (ka10081)
# ---------------------------------------------------------------------------
def fetch_day_bars(
    token: str,
    code: str,
    mock: bool = False,
    today: Optional[str] = None,
    lookback_extra: int = 60,
    max_pages: int = 10,
) -> List[dict]:
    """최근 일봉을 시간 오름차순으로 정규화해 반환한다."""
    import time as _time

    today = today or datetime.now().strftime("%Y%m%d")
    url = f"{rest_host(mock)}/api/dostk/chart"
    base_hdr = {
        "Content-Type": "application/json;charset=UTF-8",
        "authorization": f"Bearer {token}",
        "api-id": "ka10081",
    }
    body = {"stk_cd": code, "base_dt": today, "upd_stkpc_tp": "1"}
    wanted = max(1, lookback_extra + 1)  # 오늘 진행봉 + 이전 SMA 계산 구간
    rows: List[dict] = []
    cont_yn, next_key = "N", ""
    for _ in range(max_pages):
        hdr = dict(base_hdr)
        if cont_yn == "Y" and next_key:
            hdr["cont-yn"] = "Y"
            hdr["next-key"] = next_key
        resp = _post(url, hdr, body, timeout=15)
        if resp is None or resp.status_code != 200:
            sc = resp.status_code if resp is not None else "—"
            logger.warning("[%s] 일봉 조회 실패(HTTP %s)", code, sc)
            break
        try:
            data = resp.json()
        except Exception as e:  # noqa: BLE001
            logger.warning("[%s] 일봉 파싱 오류: %s", code, e)
            break
        if data.get("return_code") != 0:
            logger.warning("[%s] 일봉 API 오류: %s", code, data.get("return_msg"))
            break
        page = data.get("stk_dt_pole_chart_qry") or []
        if isinstance(page, dict):
            page = [page]
        for raw in page:
            day = str(raw.get("dt") or "").strip()[:8]
            if not day:
                continue
            o = parse_price(raw.get("open_pric"))
            rows.append({
                "time": _kst_epoch(day),
                "open": o,
                "high": parse_price(raw.get("high_pric")) or o,
                "low": parse_price(raw.get("low_pric")) or o,
                "close": parse_price(raw.get("cur_prc")) or o,
                "volume": parse_price(raw.get("trde_qty")),
                # trde_prica 단위는 백만원 → 원으로 환산.
                "amount": parse_price(raw.get("trde_prica")) * 1_000_000,
                "_date": day,
            })
        cont_yn = resp.headers.get("cont-yn", "N")
        next_key = resp.headers.get("next-key", "")
        if len(rows) >= wanted or cont_yn != "Y" or not next_key:
            break
        _time.sleep(0.15)

    # 페이지 경계 중복을 날짜 기준으로 제거하고 최근 요청 개수만 유지한다.
    by_day = {row["_date"]: row for row in rows}
    normalized = sorted(by_day.values(), key=lambda row: row["time"])
    return normalized[-wanted:]


def fetch_prev_close(token: str, code: str, mock: bool = False,
                     today: Optional[str] = None) -> Optional[float]:
    """직전 거래일 '마지막 거래 가격'을 반환(없으면 None) — ULC의 X.

    일봉 ``cur_prc``는 시간외(KRX·NXT) 체결까지 반영하므로 공식 기준가(정규장 종가)와
    다를 수 있다(함정 8). ULC는 의도적으로 이 값을 X로 쓴다 — 가격제한폭이 필요하면
    ``fetch_price_limits``를 쓸 것.
    """
    today = today or datetime.now().strftime("%Y%m%d")
    url = f"{rest_host(mock)}/api/dostk/chart"
    headers = {
        "Content-Type": "application/json;charset=UTF-8",
        "authorization": f"Bearer {token}",
        "api-id": "ka10081",
    }
    body = {"stk_cd": code, "base_dt": today, "upd_stkpc_tp": "1"}
    resp = _post(url, headers, body, timeout=15)
    if resp is None or resp.status_code != 200:
        sc = resp.status_code if resp is not None else "—"
        logger.warning("[%s] 일봉 조회 실패(HTTP %s)", code, sc)
        return None
    try:
        data = resp.json()
    except Exception as e:  # noqa: BLE001
        logger.warning("[%s] 일봉 파싱 오류: %s", code, e)
        return None
    if data.get("return_code") != 0:
        logger.warning("[%s] 일봉 API 오류: %s", code, data.get("return_msg"))
        return None
    rows = data.get("stk_dt_pole_chart_qry") or []
    if isinstance(rows, dict):
        rows = [rows]
    # 최신순. today(당일, 미확정)을 건너뛰고 직전 거래일 종가를 선택.
    for r in rows:
        d = str(r.get("dt") or "").strip()[:8]
        if d and d < today:
            return parse_price(r.get("cur_prc"))
    return None


# ---------------------------------------------------------------------------
# 주문 (kt10000 매수 / kt10001 매도)
# ---------------------------------------------------------------------------
def place_order(
    token: str,
    code: str,
    quantity: int,
    side: str,            # "buy" | "sell"
    mock: bool = False,
    order_type: str = "3",  # 매매구분(trde_tp): 3=시장가, 6=최유리지정가, 0=보통, 10=보통(IOC)
    price: str = "",        # 주문단가(ord_uv): 시장가면 ""
) -> Optional[str]:
    """주문 전송 후 주문번호(ord_no) 반환, 실패 시 None.

    ⚠️ 시장가는 trde_tp="3"·ord_uv="" (명세표의 ord_uv 설명은 실제 trde_tp 값).
    """
    api_id = "kt10000" if side == "buy" else "kt10001"
    url = f"{rest_host(mock)}/api/dostk/ordr"
    headers = {
        "Content-Type": "application/json;charset=UTF-8",
        "authorization": f"Bearer {token}",
        "api-id": api_id,
    }
    body = {
        "dmst_stex_tp": "KRX",
        "stk_cd": code,
        "ord_qty": str(quantity),
        "ord_uv": price,
        "trde_tp": order_type,
        "cond_uv": "",
    }
    resp = _post(url, headers, body, timeout=10, retries=1)
    if resp is None or resp.status_code != 200:
        sc = resp.status_code if resp is not None else "—"
        logger.error("[%s] %s 주문 실패(HTTP %s)", code, side, sc)
        return None
    try:
        data = resp.json()
    except Exception as e:  # noqa: BLE001
        logger.error("[%s] %s 주문 파싱 오류: %s", code, side, e)
        return None
    if data.get("return_code") != 0:
        logger.error("[%s] %s 주문 실패: %s", code, side, data.get("return_msg"))
        return None
    order_no = data.get("ord_no")
    logger.info("✅ [%s] %s 주문 성공: 주문번호 %s, 수량 %s", code, side, order_no, quantity)
    return order_no


def cancel_order(token: str, code: str, orig_order_no: str, mock: bool = False) -> Optional[str]:
    """취소 주문(kt10003) — 원주문의 미체결 잔량 전부(cncl_qty "0"). 새 주문번호, 실패 시 None.

    이미 전량 체결됐거나 잔량이 없으면 키움이 거부한다(return_code ≠ 0 → KiwoomRequestError).
    """
    url = f"{rest_host(mock)}/api/dostk/ordr"
    headers = {
        "Content-Type": "application/json;charset=UTF-8",
        "authorization": f"Bearer {token}",
        "api-id": "kt10003",
    }
    body = {"dmst_stex_tp": "KRX", "orig_ord_no": orig_order_no, "stk_cd": code, "cncl_qty": "0"}
    resp = _post(url, headers, body, timeout=10, retries=1)
    data = resp.json()
    logger.info("✅ [%s] 취소 주문 성공: 원주문 %s → %s", code, orig_order_no, data.get("ord_no"))
    return data.get("ord_no") or None


# ---------------------------------------------------------------------------
# 계좌 잔고 (kt00018) — 보유 포지션
# ---------------------------------------------------------------------------
def fetch_account_summary(token: str, mock: bool = False) -> Optional[dict]:
    """계좌 요약: 예수금/주문가능금액(kt00001) + 평가금액/손익/총자산(kt00018).

    반환: {deposit, orderable, stock_eval, eval_pnl, purchase, total_asset} 또는 None.
    """
    host = rest_host(mock)
    base = {
        "Content-Type": "application/json;charset=UTF-8",
        "authorization": f"Bearer {token}",
    }
    out: dict = {}

    # 예수금/주문가능금액 (kt00001)
    r = _post(f"{host}/api/dostk/acnt", {**base, "api-id": "kt00001"},
              {"qry_tp": "2"}, timeout=10)
    if r is not None and r.status_code == 200:
        try:
            d = r.json()
            if d.get("return_code") == 0:
                out["deposit"] = parse_price(d.get("entr"))         # 예수금
                out["orderable"] = parse_price(d.get("ord_alow_amt"))  # 주문가능금액
        except Exception:  # noqa: BLE001
            pass

    # 평가금액/손익/총자산 (kt00018)
    r = _post(f"{host}/api/dostk/acnt", {**base, "api-id": "kt00018"},
              {"qry_tp": "1", "dmst_stex_tp": "KRX"}, timeout=10)
    if r is not None and r.status_code == 200:
        try:
            d = r.json()
            if d.get("return_code") == 0:
                out["stock_eval"] = parse_price(d.get("tot_evlt_amt"))   # 주식평가금액
                out["eval_pnl"] = _signed(d.get("tot_evlt_pl"))         # 총평가손익(부호)
                out["purchase"] = parse_price(d.get("tot_pur_amt"))     # 총매입금액
                out["total_asset"] = parse_price(d.get("prsm_dpst_aset_amt"))  # 추정예탁자산
        except Exception:  # noqa: BLE001
            pass

    return out or None


def fetch_unfilled(token: str, mock: bool = False) -> List[dict]:
    """계좌 미체결 주문(ka10075)을 한 번에 조회. 주문 dict 리스트 반환."""
    url = f"{rest_host(mock)}/api/dostk/acnt"
    headers = {
        "Content-Type": "application/json;charset=UTF-8",
        "authorization": f"Bearer {token}",
        "api-id": "ka10075",
    }
    body = {"all_stk_tp": "0", "trde_tp": "0", "stk_cd": "", "stex_tp": "0"}
    resp = _post(url, headers, body, timeout=10)
    if resp is None or resp.status_code != 200:
        return []
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return []
    if data.get("return_code") != 0:
        return []
    out: List[dict] = []
    for o in data.get("oso", []) or []:
        code = str(o.get("stk_cd", "")).lstrip("A").strip()
        if not code:
            continue
        io = str(o.get("io_tp_nm", ""))
        out.append({
            "code": code,
            "side": "sell" if "매도" in io else "buy",
            "order_type": str(o.get("trde_tp", "")).strip(),  # 시장가/지정가 등
            "qty": parse_int(o.get("ord_qty")),
            "unfilled": parse_int(o.get("oso_qty")),
            "filled": parse_int(o.get("cntr_qty")),
            "price": parse_price(o.get("ord_pric")),
            "order_no": str(o.get("ord_no", "")).strip(),
            "status": str(o.get("ord_stt", "")).strip(),  # 접수/확인 등
        })
    return out


def _signed(val) -> float:
    """부호 보존 파싱(평가손익 등 음수 의미 있는 값)."""
    s = str(val).strip().replace(",", "")
    if not s or s in ("nan", "None"):
        return 0.0
    try:
        return float(s.replace("+", ""))
    except ValueError:
        return 0.0


def fetch_order_history(token: str, day: str, code: str = "", mock: bool = False,
                        max_pages: int = 20) -> List[dict]:
    """그날(YYYYMMDD) 계좌 주문의 체결 내역(kt00007, 체결내역만). 주문 단위 dict 리스트, 주문순.

    Bach 서버가 꺼져 있을 때 HTS(영웅문)로 낸 주문처럼 체결 통지(00)로 받지 못한 체결을
    나중에 되짚는 용도(매매 기록 차트). 주문 하나가 여러 번 나눠 체결돼도 한 행이며,
    ``price``(cntr_uv)는 그 주문의 체결 단가, ``time``은 주문 시각(HH:MM:SS)이다.
    ``channel``(comm_ord_tp)은 "영웅문4"·"영웅문S#"·"REST API" 등 주문 경로.
    조회 실패는 ``KiwoomRequestError``(빈 결과와 구분한다).
    """
    import time as _time

    url = f"{rest_host(mock)}/api/dostk/acnt"
    base_hdr = {
        "Content-Type": "application/json;charset=UTF-8",
        "authorization": f"Bearer {token}",
        "api-id": "kt00007",
    }
    body = {"ord_dt": day, "qry_tp": "4", "stk_bond_tp": "1", "sell_tp": "0",
            "stk_cd": code, "fr_ord_no": "", "dmst_stex_tp": "%"}
    out: List[dict] = []
    cont_yn, next_key = "N", ""
    for _ in range(max_pages):
        hdr = dict(base_hdr)
        if cont_yn == "Y" and next_key:
            hdr["cont-yn"] = "Y"
            hdr["next-key"] = next_key
        resp = _post(url, hdr, body, timeout=15)
        if resp is None or resp.status_code != 200:
            sc = resp.status_code if resp is not None else "—"
            raise KiwoomRequestError(f"{day} 주문체결내역 조회 실패(HTTP {sc})")
        data = resp.json()
        if data.get("return_code") != 0:
            raise KiwoomRequestError(f"{day} 주문체결내역 API 오류: {data.get('return_msg')}")
        for o in data.get("acnt_ord_cntr_prps_dtl") or []:
            qty = parse_int(o.get("cntr_qty"))
            stk = str(o.get("stk_cd", "")).strip()
            if qty <= 0 or not stk:
                continue
            io = str(o.get("io_tp_nm", ""))
            out.append({
                "code": stk[1:] if stk[:1] in ("A", "J", "Q") else stk,
                "side": "sell" if "매도" in io else "buy",
                "qty": qty,
                "price": parse_price(o.get("cntr_uv")),
                "order_no": str(o.get("ord_no", "")).strip(),
                "time": str(o.get("ord_tm", "")).strip(),
                "order_type": str(o.get("trde_tp", "")).strip(),
                "channel": str(o.get("comm_ord_tp", "")).strip(),
                "exchange": str(o.get("dmst_stex_tp", "")).strip(),
                "modify": str(o.get("mdfy_cncl", "")).strip(),
            })
        cont_yn = resp.headers.get("cont-yn", "N")
        next_key = resp.headers.get("next-key", "")
        if cont_yn != "Y" or not next_key:
            break
        _time.sleep(0.3)
    return out


def fetch_positions(token: str, mock: bool = False) -> Dict[str, dict]:
    """보유 종목 dict 반환.

    {code: {quantity, avg_price, current_price, sellable_qty, eval_pnl}}.
    동일 종목 복수 로트는 수량 합산·가중평균 단가로 집계한다.
    """
    url = f"{rest_host(mock)}/api/dostk/acnt"
    headers = {
        "Content-Type": "application/json;charset=UTF-8",
        "authorization": f"Bearer {token}",
        "api-id": "kt00018",
    }
    body = {"qry_tp": "1", "dmst_stex_tp": "KRX"}
    resp = _post(url, headers, body, timeout=10)
    if resp is None or resp.status_code != 200:
        sc = resp.status_code if resp is not None else "—"
        logger.error("계좌 잔고 조회 실패(HTTP %s)", sc)
        raise RuntimeError("계좌 잔고 조회 실패")
    try:
        data = resp.json()
    except Exception as e:  # noqa: BLE001
        logger.error("계좌 잔고 파싱 오류: %s", e)
        raise RuntimeError("계좌 잔고 조회 실패")
    if data.get("return_code") != 0:
        logger.error("계좌 잔고 조회 실패: %s", data.get("return_msg"))
        raise RuntimeError("계좌 잔고 조회 실패")

    out: Dict[str, dict] = {}
    for item in data.get("acnt_evlt_remn_indv_tot", []) or []:
        code = str(item.get("stk_cd", "")).lstrip("A")
        if not code:
            continue
        qty = parse_int(item.get("rmnd_qty"))
        buy = parse_price(item.get("pur_pric"))
        cur = parse_price(item.get("cur_prc"))
        sellable = parse_int(item.get("trde_able_qty"))
        pnl = parse_price(item.get("evltv_prft"))  # 부호 소실: 표시용 근사
        if code in out:
            agg = out[code]
            tot_qty = agg["quantity"] + qty
            if tot_qty > 0:
                agg["avg_price"] = (
                    agg["avg_price"] * agg["quantity"] + buy * qty
                ) / tot_qty
            agg["quantity"] = tot_qty
            agg["sellable_qty"] += sellable
            agg["current_price"] = cur or agg["current_price"]
        else:
            out[code] = {
                "quantity": qty,
                "avg_price": buy,
                "current_price": cur,
                "sellable_qty": sellable,
                "eval_pnl": pnl,
            }
    return out
