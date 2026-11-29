"""계좌 TR 19개는 TR별 초당 1회(2026-11-12 키움 공지) — 같은 TR·같은 토큰끼리 간격을 둔다."""
import time

from app.providers import kiwoom_api as kw


class _Resp:
    def __init__(self, body, status=200):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def _fast_gate(monkeypatch, tr_interval=0.2):
    monkeypatch.setattr(kw, "MIN_REST_INTERVAL", 0.01)
    monkeypatch.setattr(kw, "ACCOUNT_TR_INTERVAL", tr_interval)
    monkeypatch.setattr(kw, "_next_allowed", 0.0)
    monkeypatch.setattr(kw, "_orders_waiting", 0)
    monkeypatch.setattr(kw, "_tr_next", {})


def _send(monkeypatch, api, token="T", bodies=None):
    sent = []
    queue = list(bodies or [])

    def post(url, headers, json, timeout):
        sent.append((headers["api-id"], time.monotonic()))
        return _Resp(queue.pop(0) if queue else {"return_code": 0})
    monkeypatch.setattr(kw.requests, "post", post)
    kw._post("u", {"api-id": api, "authorization": f"Bearer {token}"}, {}, timeout=1)
    return sent


def test_same_account_tr_waits_interval(monkeypatch):
    _fast_gate(monkeypatch)
    t0 = time.monotonic()
    _send(monkeypatch, "kt00018")
    _send(monkeypatch, "kt00018")
    assert time.monotonic() - t0 >= 0.19


def test_other_tr_token_and_non_account_api_do_not_wait(monkeypatch):
    _fast_gate(monkeypatch, tr_interval=5.0)
    t0 = time.monotonic()
    _send(monkeypatch, "kt00018")
    _send(monkeypatch, "kt00001")            # 다른 계좌 TR
    _send(monkeypatch, "kt00018", token="U")  # 다른 계좌(앱키)
    _send(monkeypatch, "ka10080")            # 계좌 TR 아님
    assert time.monotonic() - t0 < 1.0


def test_rate_limit_body_is_retried(monkeypatch):
    _fast_gate(monkeypatch, tr_interval=0.05)
    monkeypatch.setattr(kw, "_penalize", lambda s: None)
    sent = _send(monkeypatch, "kt00018", bodies=[
        {"return_code": 5, "return_msg": "허용된 API 요청 개수를 초과하였습니다[1700:유량=1, API ID=kt00018]"},
        {"return_code": 0}])
    assert [a for a, _ in sent] == ["kt00018", "kt00018"]
    assert sent[1][1] - sent[0][1] >= 0.045


def test_rate_limit_detection():
    assert kw.is_rate_limited({"return_code": 1700})
    assert kw.is_rate_limited({"return_code": 5, "return_msg": "[1702:허용된 그룹 요청 개수를 초과]"})
    assert not kw.is_rate_limited({"return_code": 0, "return_msg": "정상"})
    assert not kw.is_rate_limited({"return_code": 5, "return_msg": "가격 17000원"})


def test_rate_limit_logged_with_code_only(monkeypatch):
    _fast_gate(monkeypatch, tr_interval=0.01)
    monkeypatch.setattr(kw, "_penalize", lambda s: None)
    events = []
    monkeypatch.setattr(kw, "record_event", lambda text, **f: events.append(f))
    _send(monkeypatch, "kt00001", bodies=[
        {"return_code": 5, "return_msg": "허용된 그룹 요청 개수를 초과하였습니다[1702:총유량=1, API_ID=kt00001]"},
        {"return_code": 0}])
    assert events == [{"event": "rest_rate_limited", "api": "kt00001", "http": 200, "code": "1702",
                       "attempt": 1, "account_tr": True}]
