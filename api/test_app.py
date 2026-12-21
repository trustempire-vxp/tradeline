"""
Tests for sign-in, access and the free tier, without a database or Supabase: the DB helpers, Supabase's public
keys and Supabase Auth are replaced by fakes. Run from the repo root:

    python3 -m venv /tmp/apivenv && /tmp/apivenv/bin/pip install -r api/requirements.txt httpx pytest
    /tmp/apivenv/bin/python -m pytest api
"""
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec

SUPABASE = "https://example.supabase.co"
SERVICE_TOKEN = "s" * 40
os.environ.update({
    "FREQTRADE_DSN": "postgresql://reporter:x@localhost:5432/freqtrade",
    "API_TOKEN": SERVICE_TOKEN,
    "SUPABASE_URL": SUPABASE,
    "SUPABASE_ANON_KEY": "anon-key",
    "CORS_ORIGINS": "https://tradecentar.com,http://localhost:8080",
})
sys.path.insert(0, str(Path(__file__).parent))
import app as api  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

KEY = ec.generate_private_key(ec.SECP256R1())
USER = "11111111-1111-1111-1111-111111111111"


def user_token(sub: str = USER, **overrides) -> str:
    claims = {
        "sub": sub, "email": "ana@example.com", "aud": "authenticated", "iss": f"{SUPABASE}/auth/v1",
        "exp": int(time.time()) + 600, "user_metadata": {"name": "Ana"},
    }
    claims.update(overrides)
    return jwt.encode(claims, KEY, algorithm="ES256", headers={"kid": "k1"})


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def trade(i: int) -> dict:
    return {"id": i, "pair": "BTC/USDT:USDT", "base": "BTC", "quote": "USDT", "side": "long", "status": "closed",
            "leverage": 1.0, "opened_at": "2026-12-10T08:00:00Z", "closed_at": "2026-12-11T08:00:00Z",
            "open_rate": 100.0, "profit_abs": 1.5, "profit_pct": 1.5}


def order(i: int, trade_id: int) -> dict:
    return {"id": i, "purpose": "sell", "side": "sell", "type": "market", "status": "closed", "price": 100.0,
            "created_at": "2026-12-10T08:00:00Z", "filled_at": "2026-12-10T08:00:01Z", "trade_id": trade_id,
            "pair": "BTC/USDT:USDT", "trade_side": "short", "leverage": 1.0}


class FakeResponse:
    def __init__(self, status: int, body: dict | None = None):
        self.status_code = status
        self._body = body or {}
        self.text = str(self._body)

    def json(self) -> dict:
        return self._body


SESSION = {
    "access_token": "access-1", "refresh_token": "refresh-1", "expires_in": 3600, "expires_at": 1_800_000_000,
    "user": {"id": USER, "email": "ana@example.com", "user_metadata": {"name": "Ana"}},
}


@pytest.fixture
def client(monkeypatch):
    entitlements: dict[str, frozenset[str]] = {}
    calls: list[tuple[str, dict | None, dict]] = []
    replies: dict[str, FakeResponse] = {}

    monkeypatch.setattr(api, "_jwks", SimpleNamespace(
        get_signing_key_from_jwt=lambda _t: SimpleNamespace(key=KEY.public_key())))
    monkeypatch.setattr(api, "registry", lambda: {
        "nnfx": {"slug": "nnfx", "name": "NNFX Trend", "live": False, "public": True, "freqtrade_db": "freqtrade"},
        "momentum": {"slug": "momentum", "name": "Momentum Rotation", "live": False, "public": True,
                     "freqtrade_db": "freqtrade_momentum"},
        "secret": {"slug": "secret", "name": "Hidden", "live": True, "public": False, "freqtrade_db": "x"},
    })
    monkeypatch.setattr(api, "bot_pool", lambda db: db)
    monkeypatch.setattr(api, "entitled_bots", lambda uid: entitlements.get(uid, frozenset()))
    monkeypatch.setattr(api, "trades_page", lambda db, f, limit, offset, sort: {
        "data": [trade(i) for i in range(1, 11)], "pagination": {}})
    monkeypatch.setattr(api, "orders_page", lambda db, f, limit, offset, sort: {
        "data": [order(100 + i, i) for i in range(1, 11)], "pagination": {}})
    monkeypatch.setattr(api, "trades_summary", lambda db, f: {"trades": 10, "profit_abs": 12.5, "win_rate_pct": 60.0})
    monkeypatch.setattr(api, "trade_detail", lambda db, tid: {"data": {**trade(tid), "orders": [order(1, tid)]}})

    def fake_post(url, json=None, params=None, headers=None, timeout=None):
        path = url.removeprefix(f"{SUPABASE}/auth/v1")
        calls.append((path, json, headers or {}))
        return replies.get(path, FakeResponse(200, SESSION))

    monkeypatch.setattr(api.requests, "post", fake_post)
    api._hits.clear()
    c = TestClient(api.app)
    c.entitlements, c.calls, c.replies = entitlements, calls, replies
    return c


# ---------- who may call ----------

def test_bot_routes_need_a_token(client):
    assert client.get("/v1/bots/nnfx/trades").status_code == 401
    assert client.get("/v1/bots/nnfx/trades", headers=auth("nonsense")).status_code == 401


def test_expired_wrong_audience_and_hs256_tokens_are_refused(client):
    assert client.get("/v1/me", headers=auth(user_token(exp=int(time.time()) - 5))).json()["detail"] == "token expired"
    assert client.get("/v1/me", headers=auth(user_token(aud="anon"))).status_code == 401
    assert client.get("/v1/me", headers=auth(user_token(iss="https://evil.example/auth/v1"))).status_code == 401
    hs = jwt.encode({"sub": USER, "aud": "authenticated", "iss": f"{SUPABASE}/auth/v1", "exp": int(time.time()) + 60},
                    "guess", algorithm="HS256")
    assert client.get("/v1/me", headers=auth(hs)).status_code == 401  # no SUPABASE_JWT_SECRET configured


def test_legacy_paths_are_service_only(client):
    assert client.get("/v1/trades", headers=auth(user_token())).status_code == 403
    assert client.get("/v1/trades", headers=auth(SERVICE_TOKEN)).status_code == 200


def test_me(client):
    client.entitlements[USER] = frozenset({"momentum", "nnfx", "secret"})
    body = client.get("/v1/me", headers=auth(user_token())).json()["data"]
    assert body == {
        "id": USER, "email": "ana@example.com", "name": "Ana",
        "entitled_bots": ["momentum", "nnfx", "secret"],
        "subscriptions": [  # list order; hidden bots left out
            {"slug": "nnfx", "name": "NNFX Trend", "live": False},
            {"slug": "momentum", "name": "Momentum Rotation", "live": False},
        ],
    }
    assert client.get("/v1/me", headers=auth(SERVICE_TOKEN)).status_code == 403


def test_me_without_subscriptions(client):
    body = client.get("/v1/me", headers=auth(user_token())).json()["data"]
    assert body["entitled_bots"] == [] and body["subscriptions"] == []


def test_me_when_the_registry_is_down(client, monkeypatch):
    def down():
        raise api.HTTPException(503, "registry down")

    monkeypatch.setattr(api, "registry", down)
    client.entitlements[USER] = frozenset({"nnfx"})
    body = client.get("/v1/me", headers=auth(user_token())).json()["data"]
    assert body["entitled_bots"] == ["nnfx"] and body["subscriptions"] is None


# ---------- free tier ----------

def test_without_subscription_one_trade_in_five_is_readable(client):
    rows = client.get("/v1/bots/momentum/trades", headers=auth(user_token())).json()["data"]
    assert [t["id"] for t in rows if not t["locked"]] == [5, 10]
    locked = next(t for t in rows if t["id"] == 7)
    assert locked["locked"] and locked["pair"] is None and locked["side"] is None and locked["profit_abs"] is None
    assert locked["status"] == "closed" and locked["opened_at"] == "2026-12-10T08:00:00Z"
    assert next(t for t in rows if t["id"] == 10)["pair"] == "BTC/USDT:USDT"


def test_subscribers_and_service_see_everything(client):
    client.entitlements[USER] = frozenset({"momentum"})
    for token in (user_token(), SERVICE_TOKEN):
        rows = client.get("/v1/bots/momentum/trades", headers=auth(token)).json()["data"]
        assert all(not t["locked"] for t in rows) and all(t["pair"] for t in rows)


def test_locked_orders_hide_purpose_and_side(client):
    rows = client.get("/v1/bots/momentum/orders", headers=auth(user_token())).json()["data"]
    assert [o["trade_id"] for o in rows if not o["locked"]] == [5, 10]
    locked = next(o for o in rows if o["trade_id"] == 3)
    assert locked["purpose"] is None and locked["trade_side"] is None and locked["pair"] is None
    assert locked["trade_id"] == 3 and locked["created_at"]


def test_revealing_filters_need_a_subscription(client):
    h = auth(user_token())
    for url in ("/v1/bots/momentum/trades?pair=BTC", "/v1/bots/momentum/trades?side=long",
                "/v1/bots/momentum/trades/summary?pair=BTC", "/v1/bots/momentum/orders?purpose=sell",
                "/v1/bots/momentum/trades/summary?from=2026-12-10T08:00:00Z&to=2026-12-10T08:00:01Z"):
        r = client.get(url, headers=h)
        assert (r.status_code, r.json()["detail"]) == (403, "subscription_required"), url
    assert client.get("/v1/bots/momentum/trades?status=closed", headers=h).status_code == 200
    assert client.get("/v1/bots/momentum/trades?from=2026-12-01", headers=h).status_code == 200  # dates are shown anyway
    client.entitlements[USER] = frozenset({"momentum"})
    assert client.get("/v1/bots/momentum/trades?pair=BTC", headers=h).status_code == 200


def test_trade_detail_and_summary(client):
    h = auth(user_token())
    assert client.get("/v1/bots/momentum/trades/7", headers=h).json()["detail"] == "subscription_required"
    detail = client.get("/v1/bots/momentum/trades/10", headers=h).json()["data"]
    assert detail["locked"] is False and detail["orders"][0]["locked"] is False
    assert client.get("/v1/bots/momentum/trades/summary", headers=h).json()["profit_abs"] is None
    assert client.get("/v1/bots/momentum/trades/summary", headers=auth(SERVICE_TOKEN)).json()["profit_abs"] == 12.5


def test_unknown_bot(client):
    assert client.get("/v1/bots/nope/trades", headers=auth(user_token())).status_code == 404


# ---------- sign-in ----------

def test_send_code_creates_the_account_with_name_and_consent(client):
    r = client.post("/v1/auth/email/code", json={"email": " Ana@Example.com", "name": "Ana", "terms_accepted": True})
    assert r.status_code == 204
    path, body, headers = client.calls[-1]
    assert path == "/otp" and body["email"] == "ana@example.com" and body["create_user"] is True
    assert body["data"]["name"] == "Ana" and body["data"]["terms_accepted_at"]
    assert headers["apikey"] == "anon-key" and "Authorization" not in headers


def test_send_code_cooldown_and_refused_address(client):
    assert client.post("/v1/auth/email/code", json={"email": "a@example.com"}).status_code == 204
    again = client.post("/v1/auth/email/code", json={"email": "a@example.com"})
    assert again.status_code == 429 and again.json()["detail"] == "rate_limited" and again.headers["retry-after"]
    client.replies["/otp"] = FakeResponse(400, {"msg": "invalid"})
    assert client.post("/v1/auth/email/code", json={"email": "b@example.com"}).json()["detail"] == "invalid_email"
    client.replies.pop("/otp")
    assert client.post("/v1/auth/email/code", json={"email": "b@example.com"}).status_code == 204  # no cooldown
    assert client.post("/v1/auth/email/code", json={"email": "not-an-email"}).status_code == 422


def test_verify_for_phone_returns_the_refresh_token(client):
    r = client.post("/v1/auth/email/verify", json={"email": "ana@example.com", "code": "123456"})
    data = r.json()["data"]
    assert data["access_token"] == "access-1" and data["refresh_token"] == "refresh-1"
    assert data["user"] == {"id": USER, "email": "ana@example.com", "name": "Ana"}
    assert data["expires_at"].endswith("Z") and "set-cookie" not in r.headers


def test_verify_for_web_sets_an_httponly_cookie(client):
    r = client.post("/v1/auth/email/verify", json={"email": "ana@example.com", "code": "123456", "refresh": "cookie"})
    assert "refresh_token" not in r.json()["data"]
    cookie = r.headers["set-cookie"]
    assert "tc_refresh=refresh-1" in cookie and "HttpOnly" in cookie and "Secure" in cookie
    assert "Path=/v1/auth" in cookie and "SameSite=lax" in cookie


def test_wrong_code(client):
    client.replies["/verify"] = FakeResponse(403, {"msg": "Token has expired or is invalid"})
    r = client.post("/v1/auth/email/verify", json={"email": "ana@example.com", "code": "000000"})
    assert (r.status_code, r.json()["detail"]) == (401, "invalid_code")


def test_wrong_codes_are_limited_per_email(client):
    client.replies["/verify"] = FakeResponse(400, {"msg": "Token has expired or is invalid"})
    for _ in range(5):
        assert client.post("/v1/auth/email/verify", json={"email": "ana@example.com", "code": "000000"}).status_code == 401
    r = client.post("/v1/auth/email/verify", json={"email": "ana@example.com", "code": "000000"})
    assert (r.status_code, r.json()["detail"]) == (429, "rate_limited") and r.headers["retry-after"]
    client.replies.pop("/verify")
    assert client.post("/v1/auth/email/verify", json={"email": "bo@example.com", "code": "123456"}).status_code == 200


def test_refresh_is_limited_per_address(client):
    for _ in range(60):
        assert client.post("/v1/auth/refresh", json={"refresh_token": "t"}).status_code == 200
    assert client.post("/v1/auth/refresh", json={"refresh_token": "t"}).status_code == 429


def test_refresh_from_body_and_cookie(client):
    r = client.post("/v1/auth/refresh", json={"refresh_token": "old"})
    assert r.json()["data"]["refresh_token"] == "refresh-1" and client.calls[-1][1] == {"refresh_token": "old"}
    client.cookies.set("tc_refresh", "cookie-old", domain="testserver.local", path="/v1/auth")
    r = client.post("/v1/auth/refresh")
    assert client.calls[-1][1] == {"refresh_token": "cookie-old"}
    assert "refresh_token" not in r.json()["data"] and "tc_refresh=refresh-1" in r.headers["set-cookie"]


def test_refresh_without_session_or_refused(client):
    assert client.post("/v1/auth/refresh").json()["detail"] == "no_session"
    client.replies["/token"] = FakeResponse(400, {"msg": "Invalid Refresh Token"})
    client.cookies.set("tc_refresh", "gone", domain="testserver.local", path="/v1/auth")
    r = client.post("/v1/auth/refresh")
    assert (r.status_code, r.json()["detail"]) == (401, "session_expired")
    assert 'tc_refresh=""' in r.headers["set-cookie"] or "Max-Age=0" in r.headers["set-cookie"]


def test_logout_revokes_with_the_access_token_and_clears_the_cookie(client):
    r = client.post("/v1/auth/logout", headers=auth("access-1"))
    assert r.status_code == 204 and "tc_refresh" in r.headers["set-cookie"]
    path, _, headers = client.calls[-1]
    assert path == "/logout" and headers["Authorization"] == "Bearer access-1"
    client.replies["/logout"] = FakeResponse(503)
    assert client.post("/v1/auth/logout", headers=auth("access-1")).status_code == 204


def test_auth_off_without_supabase(client, monkeypatch):
    monkeypatch.setattr(api, "AUTH_ENABLED", False)
    assert client.post("/v1/auth/email/code", json={"email": "a@example.com"}).status_code == 503
    assert client.get("/v1/me", headers=auth(user_token())).status_code == 401
    assert client.get("/v1/bots/nnfx/trades", headers=auth(SERVICE_TOKEN)).status_code == 200


def test_cors_allows_credentials_for_listed_origins(client):
    r = client.options("/v1/auth/refresh", headers={
        "Origin": "https://tradecentar.com", "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type"})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "https://tradecentar.com"
    assert r.headers["access-control-allow-credentials"] == "true"
    r = client.options("/v1/auth/refresh", headers={
        "Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in r.headers
