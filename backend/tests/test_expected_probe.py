"""예상체결가 다른 경로 확인 — ka10007·ka10095 원문과 실시간 0H(주식예상체결).

키움 ka10001이 장전 단일가에 예상체결가를 비워 준다(2026-11-24~28 8건 전부). 같은 시각에 다른 두
REST API와 실시간 0H는 값을 주는지 로그로 가린다. 주문 판단에는 쓰지 않는다.
"""
import json
from types import SimpleNamespace
from datetime import datetime

from app.providers import kiwoom as kp
from app.providers import kiwoom_api as kw
from app.providers.kiwoom import KiwoomDataProvider

from test_ulc_auction_first_leg import _monitor, _stub


class _Resp:
    def __init__(self, body, status=200):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def test_fetch_expected_probe_keeps_expected_fields(monkeypatch):
    bodies = {
        "ka10007": {"return_code": 0, "return_msg": "정상", "tm": "085940", "cur_prc": "171300",
                    "exp_cntr_pric": "-0", "exp_cntr_qty": "0", "exp_sel_pri_bid": "+171600",
                    "stk_nm": "버리는 필드"},
        "ka10095": {"return_code": 0, "return_msg": "정상",
                    "atn_stk_infr": [{"cur_prc": "+171600", "exp_cntr_pric": "+172000",
                                      "exp_cntr_qty": "1200", "elwexpr_dt": "00000000"}]},
    }
    monkeypatch.setattr(kw, "_post", lambda url, headers, *a, **k: _Resp(bodies[headers["api-id"]]))
    out = kw.fetch_expected_probe("T", "005930")
    assert out["ka10007"]["exp_cntr_pric"] == "-0" and out["ka10007"]["exp_sel_pri_bid"] == "+171600"
    assert "stk_nm" not in out["ka10007"]
    assert out["ka10095"]["exp_cntr_pric"] == "+172000" and out["ka10095"]["return_code"] == 0


def test_fetch_expected_probe_records_failure_per_api(monkeypatch):
    def post(url, headers, *a, **k):
        if headers["api-id"] == "ka10007":
            raise kw.KiwoomRequestError("ka10007: 요청 실패(HTTP 500)")
        return _Resp({"return_code": 0, "atn_stk_infr": []})
    monkeypatch.setattr(kw, "_post", post)
    out = kw.fetch_expected_probe("T", "005930")
    assert out["ka10007"] == {"error": "KiwoomRequestError"}
    assert out["ka10095"]["return_code"] == 0


def _provider(monkeypatch, now):
    provider = KiwoomDataProvider.__new__(KiwoomDataProvider)
    provider._subscribed = {"005930", "261780"}
    provider._expected_ws, provider._expected_logged = {}, {}
    provider._auth = SimpleNamespace(account="real")
    monkeypatch.setattr(kp, "now_kst", lambda: now)
    events = []
    monkeypatch.setattr(kp, "record_event", lambda text, **f: events.append(f))
    return provider, events


def test_0h_registered_in_separate_group(monkeypatch):
    provider, _ = _provider(monkeypatch, datetime(2026, 12, 1, 8, 59, 0))
    reg = provider._expected_registration()
    assert reg["grp_no"] == "2" and reg["data"] == [{"item": ["005930", "261780"], "type": ["0H"]}]
    assert provider._registration()["grp_no"] == "1"          # 운영 0B·00 구독은 그대로
    assert all("0H" not in d["type"] for d in provider._registration()["data"])
    provider._subscribed = set()
    assert provider._expected_registration() is None


def test_0h_keeps_latest_and_logs_throttled(monkeypatch):
    provider, events = _provider(monkeypatch, datetime(2026, 12, 1, 8, 59, 40))
    msg = {"trnm": "REAL", "data": [{"type": "0H", "item": "005930",
                                     "values": {"20": "085940", "10": "+172000", "15": "+120", "13": "5000"}}]}
    provider._dispatch_real(json.loads(json.dumps(msg)))
    provider._dispatch_real(msg)                               # 30초 안의 두 번째는 기록 안 함
    assert [e["event"] for e in events] == ["expected_0h"] and events[0]["count"] == 1
    snap = provider.expected_ws("005930")
    assert snap["price"] == 172_000 and snap["count"] == 2 and snap["fields"]["20"] == "085940"


def test_0h_outside_preopen_not_logged(monkeypatch):
    provider, events = _provider(monkeypatch, datetime(2026, 12, 1, 15, 25, 0))
    provider._dispatch_real({"data": [{"type": "0H", "item": "005930", "values": {"10": "+172000"}}]})
    assert events == [] and provider.expected_ws("005930")["price"] == 172_000


def test_reg_rejection_logged(monkeypatch):
    provider, events = _provider(monkeypatch, datetime(2026, 12, 1, 8, 59, 0))
    provider._on_reg_response({"trnm": "REG", "return_code": 0})
    provider._on_reg_response({"trnm": "REG", "return_code": 1, "return_msg": "등록 실패"})
    assert [e["event"] for e in events] == ["ws_reg_error"] and events[0]["return_msg"] == "등록 실패"


async def test_auction_logs_probe_without_changing_order(mock_hub):
    hub, mgr, clock = mock_hub
    stock = _monitor(hub)
    _stub(hub, expected=0.0)
    hub.data.expected_probe = lambda code: {"ka10007": {"exp_cntr_pric": "-0"}, "ws_0H": None}
    logged = []
    orig = hub._log
    hub._log = lambda text, **f: (logged.append(f), orig(text, **f))
    await hub._auction_order(stock)
    for task in list(hub._probe_tasks):
        await task
    events = [f.get("event") for f in logged]
    assert "auction_skip" in events                            # 주문 판단은 그대로(예상가 0 → 포기)
    probe = next(f for f in logged if f.get("event") == "auction_probe")
    assert probe["probe"]["ka10007"]["exp_cntr_pric"] == "-0"


def test_auction_expected_uses_fresh_0h_only(monkeypatch):
    """시가 단일가 1차 예상가 = 0H 최신값. 오래된 값(EXPECTED_FRESH_SEC 초과)·없는 종목은 None."""
    provider, _ = _provider(monkeypatch, datetime(2026, 12, 1, 8, 59, 40))
    assert provider.auction_expected("005930") is None
    clock = {"t": 1000.0}
    monkeypatch.setattr(kp.time, "monotonic", lambda: clock["t"])
    provider._dispatch_real({"data": [{"type": "0H", "item": "005930", "values": {"10": "+172000"}}]})
    assert provider.auction_expected("005930") == 172_000
    assert "at" not in provider.expected_ws("005930")
    clock["t"] += kp.EXPECTED_FRESH_SEC + 1
    assert provider.auction_expected("005930") is None
