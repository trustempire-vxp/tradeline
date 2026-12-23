"""
Tests for sign-in, access, the free tier and the webhook, without a database, Supabase or RevenueCat: the DB helpers, Supabase's public
keys and Supabase Auth are replaced by fakes. Run from the repo root:

    python3 -m venv /tmp/apivenv && /tmp/apivenv/bin/pip install -r api/requirements.txt httpx pytest
    /tmp/apivenv/bin/python -m pytest api
"""
import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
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
    "BILLING_DSN": "postgresql://billing:x@localhost:5432/trading",
    "REVENUECAT_WEBHOOK_TOKEN": "w" * 40,
    "REVENUECAT_SECRET_KEY": "sk_test",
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


# ---------- subscriptions (RevenueCat webhook) ----------

OTHER = "22222222-2222-2222-2222-222222222222"
HOOK = "/v1/webhooks/revenuecat"
HOOK_TOKEN = "w" * 40
NOW = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
FAR = "2999-01-01T00:00:00Z"


def rc(expires: str | None = "2027-01-22T12:00:00Z", grace: str | None = None, name: str = "bot_nnfx", **sub) -> dict:
    """A RevenueCat customer with one entitlement."""
    return {
        "entitlements": {name: {"expires_date": expires, "grace_period_expires_date": grace,
                                "product_identifier": "tc_nnfx_monthly"}},
        "subscriptions": {"tc_nnfx_monthly": {"is_sandbox": False, "refunded_at": None, **sub}},
    }


def paid(subscriber: dict) -> dict:
    return api.paid_bots(subscriber, allow_sandbox=False, now=NOW)


@pytest.fixture
def hook(client, monkeypatch):
    customers: dict[str, FakeResponse] = {}
    saved: dict[str, set] = {}

    def fake_get(url, headers=None, timeout=None):
        assert headers == {"Authorization": "Bearer sk_test"}
        user = url.removeprefix("https://api.revenuecat.com/v1/subscribers/")
        return customers.get(user) or FakeResponse(201, {"subscriber": {}})

    monkeypatch.setattr(api.requests, "get", fake_get)
    monkeypatch.setattr(api, "save_paid_bots", lambda user, bots: saved.__setitem__(user, set(bots)))
    client.customers, client.saved = customers, saved
    client.notify = lambda event, token=HOOK_TOKEN: client.post(HOOK, json={"event": event}, headers=auth(token))
    return client


def test_webhook_needs_its_own_secret(hook):
    event = {"type": "RENEWAL", "app_user_id": USER}
    assert hook.post(HOOK, json={"event": event}).status_code == 401
    assert hook.notify(event, token=SERVICE_TOKEN).status_code == 401
    assert hook.notify(event, token=user_token()).status_code == 401
    assert hook.saved == {}
    # RevenueCat sends the header as typed in its dashboard, with or without "Bearer".
    assert hook.post(HOOK, json={"event": event}, headers={"Authorization": HOOK_TOKEN}).status_code == 200


def test_webhook_is_off_without_keys(hook, monkeypatch):
    monkeypatch.setattr(api, "BILLING_ENABLED", False)
    assert hook.notify({"type": "RENEWAL", "app_user_id": USER}).status_code == 503


def test_purchase_saves_what_revenuecat_says_and_drops_the_cache(hook):
    hook.customers[USER] = FakeResponse(200, {"subscriber": rc(FAR)})
    api._entitlements[USER] = (time.monotonic(), frozenset())
    assert hook.notify({"type": "INITIAL_PURCHASE", "app_user_id": USER}).status_code == 200
    assert hook.saved == {USER: {"nnfx"}}
    assert USER not in api._entitlements


def test_transfer_updates_both_users(hook):
    hook.customers[OTHER] = FakeResponse(200, {"subscriber": rc(FAR)})
    event = {"type": "TRANSFER", "transferred_from": [USER, "$RCAnonymousID:abc"], "transferred_to": [OTHER]}
    assert hook.notify(event).status_code == 200
    assert hook.saved == {USER: set(), OTHER: {"nnfx"}}


def test_events_without_an_app_user_change_nothing(hook):
    assert hook.notify({"type": "TEST", "app_user_id": USER}).status_code == 200
    assert hook.notify({"type": "RENEWAL", "app_user_id": "$RCAnonymousID:abc", "aliases": None}).status_code == 200
    assert hook.saved == {}


def test_revenuecat_failure_asks_for_a_retry_and_changes_nothing(hook):
    hook.customers[USER] = FakeResponse(500)
    assert hook.notify({"type": "EXPIRATION", "app_user_id": USER}).status_code == 503
    assert hook.saved == {}
    assert not api._billing_lock.locked()


def test_test_purchases_count_only_for_listed_users(hook, monkeypatch):
    hook.customers[USER] = FakeResponse(200, {"subscriber": rc(FAR, is_sandbox=True)})
    event = {"type": "INITIAL_PURCHASE", "app_user_id": USER, "environment": "SANDBOX"}
    hook.notify(event)
    assert hook.saved == {USER: set()}
    monkeypatch.setattr(api, "REVENUECAT_SANDBOX_USERS", frozenset({USER}))
    hook.notify(event)
    assert hook.saved == {USER: {"nnfx"}}


def test_paid_bots_periods():
    assert paid(rc()) == {"nnfx": datetime(2027, 1, 22, 12, tzinfo=timezone.utc) + api.RENEWAL_LEEWAY}
    assert paid(rc(None)) == {"nnfx": None}
    assert paid(rc("2026-12-22T11:59:59Z")) == {}  # ended: no leeway
    in_grace = rc("2026-12-21T12:00:00Z", "2026-12-30T12:00:00Z")
    assert paid(in_grace) == {"nnfx": NOW + timedelta(days=8) + api.RENEWAL_LEEWAY}


def test_paid_bots_leaves_out_refunds_other_entitlements_and_unknown_products():
    assert paid(rc(refunded_at="2026-12-22T10:00:00Z")) == {}
    assert paid(rc(name="premium")) == {}
    assert paid({**rc(), "subscriptions": {}}) == {}
    play = rc()
    play["subscriptions"] = {"tc_nnfx_monthly:monthly": {"is_sandbox": False}}
    assert list(paid(play)) == ["nnfx"]


def test_events_of_a_deleted_account_are_skipped(hook, monkeypatch):
    monkeypatch.setattr(api, "SUPABASE_SECRET_KEY", "sb_secret_x")
    hook.customers[USER] = FakeResponse(200, {"subscriber": rc(FAR)})
    event = {"type": "RENEWAL", "app_user_id": USER}
    lookup = {"reply": NOT_FOUND}
    monkeypatch.setattr(api.requests, "request", lambda *_a, **_k: lookup["reply"])
    asked = []
    get = api.requests.get
    monkeypatch.setattr(api.requests, "get", lambda url, **k: asked.append(url) or get(url, **k))
    assert hook.notify(event).status_code == 200
    assert (hook.saved, asked) == ({}, [])  # asking RevenueCat would create the customer again
    lookup["reply"] = FakeResponse(503)
    assert hook.notify(event).status_code == 503  # can't tell: RevenueCat sends it again
    assert hook.saved == {}
    for reply in (FakeResponse(401), FakeResponse(404, {"msg": "no route"}), FakeResponse(200, {"id": USER})):
        hook.saved.clear()
        lookup["reply"] = reply  # a wrong key or URL never keeps a paying user locked out
        assert hook.notify(event).status_code == 200
        assert hook.saved == {USER: {"nnfx"}}


# ---------- account deletion ----------

DELETE = "/v1/auth/account/delete"
NOT_FOUND = FakeResponse(404, {"code": 404, "error_code": "user_not_found", "msg": "User not found"})


class FakePool:
    """Records the delete once its transaction commits, like the database would."""
    def __init__(self, steps: list[str], error: Exception | None = None):
        self.steps, self.error = steps, error

    @contextmanager
    def connection(self):
        pending = []

        def execute(sql, params):
            if self.error:
                raise self.error
            assert sql == "delete from control.entitlements where user_id = %s"
            pending.append(f"entitlements {params[0]}")

        yield SimpleNamespace(execute=execute)
        self.steps += pending


@pytest.fixture
def deletion(client, monkeypatch):
    """`steps` records what was deleted, in order; `answers` scripts each service."""
    steps: list[str] = []
    answers = {"lookup": FakeResponse(200, {"id": USER}), "supabase": FakeResponse(200), "revenuecat": FakeResponse(200)}

    def supabase(method, url, headers=None, timeout=None):
        assert url == f"{SUPABASE}/auth/v1/admin/users/{USER}"
        assert headers == {"apikey": "sb_secret_x"}  # a secret key in Authorization is refused by Supabase
        if method == "GET":
            return answers["lookup"]
        steps.append("supabase")
        return answers["supabase"]

    def revenuecat(url, headers=None, timeout=None):
        assert url == f"https://api.revenuecat.com/v1/subscribers/{USER}"
        assert headers == {"Authorization": "Bearer sk_test"}
        steps.append("revenuecat")
        return answers["revenuecat"]

    monkeypatch.setattr(api, "SUPABASE_SECRET_KEY", "sb_secret_x")
    monkeypatch.setattr(api, "ACCOUNT_DELETION_ENABLED", True)
    monkeypatch.setattr(api.requests, "request", supabase)
    monkeypatch.setattr(api.requests, "delete", revenuecat)
    monkeypatch.setattr(api, "billing_pool", FakePool(steps))
    client.steps, client.answers = steps, answers
    client.delete_account = lambda token=None: client.post(DELETE, headers=auth(token or user_token()))
    return client


ALL_STEPS = ["revenuecat", f"entitlements {USER}", "supabase"]


def test_delete_removes_everything_the_account_last_and_clears_the_cookie(deletion):
    api._entitlements[USER] = (time.monotonic(), frozenset({"nnfx"}))
    r = deletion.delete_account()
    assert r.status_code == 204
    assert deletion.steps == ALL_STEPS
    assert "tc_refresh" in r.headers["set-cookie"] and "Max-Age=0" in r.headers["set-cookie"]
    assert USER not in api._entitlements
    assert not api._billing_lock.locked()


def test_delete_needs_a_signed_in_user(deletion):
    assert deletion.post(DELETE).status_code == 401
    assert deletion.delete_account(user_token(exp=int(time.time()) - 5)).status_code == 401
    assert deletion.delete_account(SERVICE_TOKEN).status_code == 403
    assert deletion.get(DELETE).status_code == 405
    assert deletion.steps == []


def test_delete_is_off_without_keys(deletion, monkeypatch):
    monkeypatch.setattr(api, "ACCOUNT_DELETION_ENABLED", False)
    assert deletion.delete_account().status_code == 503
    assert deletion.steps == []


def test_a_wrong_supabase_key_deletes_nothing(deletion):
    for reply in (FakeResponse(401), FakeResponse(403), FakeResponse(404, {"msg": "no route"}), FakeResponse(500)):
        deletion.answers["lookup"] = reply
        api._hits.clear()
        assert deletion.delete_account().status_code == 503
    assert deletion.steps == []
    assert not api._billing_lock.locked()


def test_a_failed_step_keeps_the_account_and_can_be_repeated(deletion):
    deletion.answers["revenuecat"] = FakeResponse(500)
    r = deletion.delete_account()
    assert r.status_code == 503 and "set-cookie" not in r.headers
    assert deletion.steps == ["revenuecat"]
    # The first try got as far as Supabase; the second finds RevenueCat already empty.
    deletion.steps.clear()
    deletion.answers.update(revenuecat=FakeResponse(200), supabase=FakeResponse(503))
    assert deletion.delete_account().status_code == 503
    deletion.steps.clear()
    deletion.answers.update(revenuecat=FakeResponse(404), supabase=FakeResponse(200))
    assert deletion.delete_account().status_code == 204
    assert deletion.steps == ALL_STEPS


def test_delete_without_the_database_permission_touches_nothing(deletion, monkeypatch):
    monkeypatch.setattr(api, "billing_pool", FakePool(deletion.steps, api.psycopg.errors.InsufficientPrivilege("no")))
    assert deletion.delete_account().status_code == 503
    assert deletion.steps == []


def test_delete_again_after_a_lost_answer_is_fine(deletion):
    deletion.answers.update(lookup=NOT_FOUND, supabase=NOT_FOUND, revenuecat=FakeResponse(404))
    assert deletion.delete_account().status_code == 204


def test_delete_waits_for_a_webhook_in_progress(deletion, monkeypatch):
    monkeypatch.setattr(api, "_billing_lock", SimpleNamespace(acquire=lambda timeout: False))
    assert deletion.delete_account().status_code == 503
    assert deletion.steps == []


def test_delete_is_limited_per_user(deletion):
    codes = [deletion.delete_account().status_code for _ in range(6)]
    assert codes == [204] * 5 + [429]


def test_legacy_service_role_key_goes_in_both_headers(monkeypatch):
    seen = {}
    monkeypatch.setattr(api, "SUPABASE_SECRET_KEY", "eyJlegacy")
    monkeypatch.setattr(api.requests, "request", lambda *_a, headers, **_k: seen.update(headers) or FakeResponse(200))
    assert api.account_status(USER) == "exists"
    assert seen == {"apikey": "eyJlegacy", "Authorization": "Bearer eyJlegacy"}
