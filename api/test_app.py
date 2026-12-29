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
REGISTRY, ORDERS_PAGE = api.registry, api.orders_page  # the real ones; the fixtures replace them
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
    shown: dict[str, frozenset[str]] = {}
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
    monkeypatch.setattr(api, "demo_trades_shown", lambda uid: shown.get(uid, frozenset()))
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
    c.entitlements, c.shown, c.calls, c.replies = entitlements, shown, calls, replies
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
        "strategies": [
            {"slug": "nnfx", "name": "NNFX Trend", "live": False, "trading": "off", "subscribed": True,
             "show_demo_trades": False},
            {"slug": "momentum", "name": "Momentum Rotation", "live": False, "trading": "off", "subscribed": True,
             "show_demo_trades": False},
        ],
    }
    assert client.get("/v1/me", headers=auth(SERVICE_TOKEN)).status_code == 403


def test_me_without_subscriptions(client):
    body = client.get("/v1/me", headers=auth(user_token())).json()["data"]
    assert body["entitled_bots"] == [] and body["subscriptions"] == []
    # Every listed strategy is there to subscribe to, but older apps draw each of `subscriptions` as subscribed.
    assert [(s["slug"], s["subscribed"]) for s in body["strategies"]] == [("nnfx", False), ("momentum", False)]


def test_me_when_the_registry_is_down(client, monkeypatch):
    def down():
        raise api.HTTPException(503, "registry down")

    monkeypatch.setattr(api, "registry", down)
    client.entitlements[USER] = frozenset({"nnfx"})
    body = client.get("/v1/me", headers=auth(user_token())).json()["data"]
    assert body["entitled_bots"] == ["nnfx"] and body["subscriptions"] is None and body["strategies"] is None


# ---------- the "Show demo trades" switch ----------

class SettingsPool:
    """The billing pool on a table with these subscriptions. It only knows how to update one."""
    def __init__(self, *slugs: str, error: Exception | None = None):
        self.shown, self.error = dict.fromkeys(slugs, False), error

    @contextmanager
    def connection(self):
        yield self

    def execute(self, sql, params):
        if self.error:
            raise self.error
        assert sql.startswith("update control.entitlements set show_demo_trades = %s where user_id = %s and bot_slug = %s")
        assert "expires_at > now()" in sql
        show, user, slug = params
        assert user == USER
        if slug not in self.shown:
            return SimpleNamespace(rowcount=0)
        self.shown[slug] = show
        return SimpleNamespace(rowcount=1)


def switch(client, slug: str, show=True, token: str | None = None):
    return client.post(f"/v1/me/strategies/{slug}/demo-trades", json={"show": show}, headers=auth(token or user_token()))


def test_the_demo_trades_switch_is_saved_for_a_subscriber(client, monkeypatch):
    table = SettingsPool("nnfx")
    monkeypatch.setattr(api, "billing_pool", table)
    r = switch(client, "nnfx")
    assert (r.status_code, r.content, table.shown) == (204, b"", {"nnfx": True})
    assert switch(client, "nnfx", False).status_code == 204 and table.shown == {"nnfx": False}


def test_without_a_subscription_the_switch_is_refused_and_no_row_is_made(client, monkeypatch):
    table = SettingsPool("nnfx")
    monkeypatch.setattr(api, "billing_pool", table)
    r = switch(client, "momentum")
    assert (r.status_code, r.json()["detail"]) == (403, "subscription_required")
    assert table.shown == {"nnfx": False}


def test_the_switch_needs_a_user_a_listed_strategy_and_a_bool(client, monkeypatch):
    table = SettingsPool("nnfx", "secret")
    monkeypatch.setattr(api, "billing_pool", table)
    assert client.post("/v1/me/strategies/nnfx/demo-trades", json={"show": True}).status_code == 401
    assert switch(client, "nnfx", token=SERVICE_TOKEN).status_code == 403
    assert switch(client, "secret").status_code == switch(client, "nope").status_code == 404
    assert switch(client, "nnfx", None).status_code == 422
    assert table.shown == {"nnfx": False, "secret": False}


def test_the_switch_is_off_without_the_role_or_the_column(client, monkeypatch):
    monkeypatch.setattr(api, "billing_pool", None)
    assert switch(client, "nnfx").status_code == 503
    monkeypatch.setattr(api, "billing_pool", SettingsPool(error=api.psycopg.errors.UndefinedColumn("no")))
    r = switch(client, "nnfx")
    assert r.status_code == 503 and "bin/migrate" in r.json()["detail"]


def test_the_switch_is_limited_per_user(client, monkeypatch):
    monkeypatch.setattr(api, "billing_pool", SettingsPool("nnfx"))
    assert [switch(client, "nnfx").status_code for _ in range(31)] == [204] * 30 + [429]


def test_me_shows_the_switch_only_for_a_subscription(client):
    client.entitlements[USER], client.shown[USER] = frozenset({"nnfx"}), frozenset({"nnfx", "momentum"})
    body = client.get("/v1/me", headers=auth(user_token())).json()["data"]
    assert [(s["slug"], s["show_demo_trades"]) for s in body["strategies"]] == [("nnfx", True), ("momentum", False)]


def test_the_browser_may_save_the_switch(client):
    r = client.options("/v1/me/strategies/nnfx/demo-trades", headers={
        "Origin": "https://tradecentar.com", "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type"})
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "https://tradecentar.com"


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


# ---------- strategies ----------

SIGNALS_URL = "/v1/strategies/nnfx/signals"
STATISTICS_URL = "/v1/strategies/nnfx/statistics"


def day(d: int, hour: int = 0, month: int = 12, year: int = 2026) -> datetime:
    return datetime(year, month, d, hour)  # naive UTC, as Freqtrade stores it


def signal_row(i: int, **changes) -> dict:
    """A row of Freqtrade's trades table: 10 SOL bought at 100 on December 10, still open."""
    return {"id": i, "pair": "SOL/USDT:USDT", "base_currency": "SOL", "is_open": True, "is_short": False,
            "leverage": 1.0, "open_date": day(10, 8), "close_date": None, "open_rate": 100.0, "close_rate": None,
            "amount": 10.0, "max_stake_amount": 1000.0, "stop_loss": 90.0, "close_profit": None,
            "close_profit_abs": None, "realized_profit": 0.0, "exit_reason": None, "price_precision": 0.01, **changes}


def order_row(trade_id: int, side: str, at: datetime, rate: float, amount: float = 10.0, **changes) -> dict:
    """A row of its orders table. `side` is buy, sell or stoploss; a stop has no fill unless `changes` says so."""
    stop = side == "stoploss"
    return {"ft_trade_id": trade_id, "ft_order_side": side, "ft_order_tag": None, "ft_is_open": False,
            "ft_price": rate, "price": rate, "average": None if stop else rate, "stop_price": rate if stop else None,
            "filled": 0.0 if stop else amount, "order_date": at, "order_filled_date": None if stop else at, **changes}


class Rows(list):
    def fetchone(self):
        return self[0]

    def fetchall(self):
        return self


class FakeFreqtrade:
    """A bot's database: answers the signal queries from lists. Filters and order are Postgres's work, see `sql`."""
    def __init__(self):
        self.trades: list[dict] = []
        self.orders: list[dict] = []
        self.saved: dict[int, dict[str, str]] = {}  # trade_custom_data
        self.sql: list[str] = []

    @contextmanager
    def connection(self, timeout=None):
        yield self

    def execute(self, sql, params=None):
        self.sql.append(sql)
        if "from trade_custom_data" in sql:
            return Rows({"ft_trade_id": i, "cd_key": k, "cd_value": v}
                        for i, values in self.saved.items() for k, v in values.items())
        if "from orders o join trades t" in sql:
            return Rows([{"n": len(self.orders)}] if "count(*)" in sql else self.orders)
        if sql.startswith("select ft_trade_id"):
            return Rows(sorted(self.orders, key=lambda o: o["order_date"]))
        return Rows([{"n": len(self.trades)}] if "count(*)" in sql else self.trades)


@pytest.fixture
def strategy(client, monkeypatch):
    """The client with one strategy, `nnfx`: put rows in `db`, prices in `prices`."""
    db, prices = FakeFreqtrade(), {"SOLUSDT": 120.0}
    row = {"slug": "nnfx", "name": "NNFX Trend", "strategy": "TradelineNNFX", "summary": "One line.",
           "description": "How.", "exit_note": "How it closes.", "risk_note": None, "exchange": "bybit",
           "live": False, "public": True, "freqtrade_db": "freqtrade"}
    monkeypatch.setattr(api, "registry", lambda: {"nnfx": row, "secret": {**row, "slug": "secret", "public": False}})
    monkeypatch.setattr(api, "bot_pool", lambda name: db)
    monkeypatch.setattr(api, "bybit_prices", lambda: prices)
    monkeypatch.setattr(api, "starting_capital", lambda slug: 1000.0)
    api._history.clear()
    client.db, client.prices = db, prices
    client.signals = lambda query="", token=SERVICE_TOKEN: client.get(SIGNALS_URL + query, headers=auth(token))
    return client


def updates(signal: dict) -> list[tuple]:
    return [(u["type"], u["at"][:13], u["price"], u["share_pct"]) for u in signal["updates"]]


def test_strategies_need_a_token(strategy):
    for url in ("/v1/strategies", SIGNALS_URL, STATISTICS_URL):
        assert strategy.get(url).status_code == 401
    assert strategy.get("/v1/strategies/secret/signals", headers=auth(user_token())).status_code == 404


def test_strategy_list(strategy):
    strategy.db.trades = [signal_row(1), closed_row(day(12), 5.0), closed_row(day(13), -2.0)]
    body = strategy.get("/v1/strategies", headers=auth(user_token())).json()["data"]
    assert body == [{  # no hidden strategy, and neither the exchange nor the Freqtrade class
        "slug": "nnfx", "name": "NNFX Trend", "trading": "off", "summary": "One line.", "description": "How.",
        "exit_note": "How it closes.", "risk_note": None, "live": False,
        "stats": {"open_signals": 1, "closed_signals": 2, "win_rate_pct": 50.0, "avg_result_pct": 1.5,
                  "first_signal_at": "2026-12-01T00:00:00Z"},
    }]


def test_strategy_list_when_a_database_is_down(strategy, monkeypatch):
    calls = []

    def down(sql, params=None):
        calls.append(sql)
        raise api.psycopg.OperationalError("down")

    monkeypatch.setattr(strategy.db, "execute", down)
    for _ in range(2):
        body = strategy.get("/v1/strategies", headers=auth(user_token())).json()["data"]
        assert body[0]["stats"] is None
    assert len(calls) == 1  # the failure is remembered for the list
    assert strategy.get(STATISTICS_URL, headers=auth(user_token())).status_code == 503


def test_locked_and_free_signals(strategy):
    strategy.db.trades = [signal_row(4), signal_row(5), closed_row(day(12), 5.0, id=6, open_date=day(10, 8))]
    strategy.db.orders = [order_row(i, "buy", day(10, 8), 100.0) for i in (4, 5, 6)]
    strategy.db.saved = {4: {"take_profit": "110.0", "take_profit_share": "25.0"}}
    rows = strategy.signals(token=user_token()).json()["data"]
    assert [s["id"] for s in rows if not s["locked"]] == [5]  # an open one is readable too
    assert rows[0] == {**dict.fromkeys(rows[1]), "id": 4, "locked": True, "status": "open",
                       "opened_at": "2026-12-10T08:00:00Z", "updates": []}
    assert rows[2]["closed_at"] == "2026-12-12T00:00:00Z" and rows[2]["result_pct"] is None
    strategy.entitlements[USER] = frozenset({"nnfx"})
    assert all(not s["locked"] and s["coin"] == "SOL" for s in strategy.signals(token=user_token()).json()["data"])


def test_signal_filters(strategy):
    r = strategy.signals("?side=short", user_token())
    assert (r.status_code, r.json()["detail"]) == (403, "subscription_required")
    assert strategy.db.sql == []
    assert strategy.signals("?status=active").status_code == 422
    strategy.signals("?side=short&status=closed&sort=oldest")
    count, rows = strategy.db.sql[:2]
    assert count.endswith(" and not is_open and is_short")
    assert " and not is_open and is_short order by close_date asc" in rows
    strategy.signals("?status=open", user_token())
    assert " and is_open order by open_date desc" in strategy.db.sql[-3]


def test_an_unfilled_entry_is_no_signal(strategy):
    """The rule is in the SQL, so check that the list, its total and the statistics all read through it."""
    assert "o.filled > 0" in api.SIGNALS and "when t.is_short then 'sell' else 'buy'" in api.SIGNALS
    strategy.signals()
    # The total, the rows, then the orders and the saved prices of those rows.
    assert [api.SIGNALS in q for q in strategy.db.sql] == [True, True, False, False]
    strategy.db.sql.clear()
    strategy.get("/v1/strategies", headers=auth(user_token()))
    strategy.get(STATISTICS_URL, headers=auth(user_token()))
    assert len(strategy.db.sql) == 1 and api.SIGNALS in strategy.db.sql[0]  # one cached read for both


def test_open_long_that_sold_a_part(strategy):
    # 2.5 of 10 SOL sold at 110: 25 of profit. The other 7.5 at 120: 150. Together 17.5% of the 1,000 stake.
    strategy.db.trades = [signal_row(1, amount=7.5, realized_profit=25.0, stop_loss=100.01, exit_reason="nnfx_tp1",
                                     close_profit=0.025, close_profit_abs=25.0)]
    strategy.db.orders = [
        order_row(1, "buy", day(10, 8), 100.0),
        order_row(1, "stoploss", day(10, 9), 90.0),
        order_row(1, "sell", day(12, 9), 110.0, 2.5, ft_order_tag="nnfx_tp1"),
        order_row(1, "stoploss", day(12, 10), 90.0),   # the same stop again, for the smaller position
        order_row(1, "stoploss", day(12, 11), 100.0),  # moved to the entry price
        order_row(1, "stoploss", day(13, 1), 100.01),  # Freqtrade rounded it by one price step
        order_row(1, "sell", day(13, 2), 130.0, 1.0, ft_order_tag="nnfx_exit"),  # a timed-out exit isn't a take profit
    ]
    strategy.db.saved = {1: {"take_profit": "110.0", "take_profit_share": "25.0"}}
    s = strategy.signals().json()["data"][0]
    assert s["status"] == "open" and s["result_pct"] == 17.5 and s["current_price"] == 120.0
    assert s["take_profit"] == 110.0 and s["take_profit_share_pct"] == 25.0
    # Freqtrade already fills these for the part it sold; the signal isn't closed.
    assert s["close_reason"] is None and s["close_price"] is None and s["closed_at"] is None
    assert updates(s) == [
        ("stop_moved", "2026-12-12T11", 100.0, None),
        ("take_profit", "2026-12-12T09", 110.0, 25.0),
        ("opened", "2026-12-10T08", 100.0, None),
    ]


def test_open_short_without_a_take_profit_or_max_stake(strategy):
    strategy.db.trades = [signal_row(1, is_short=True, leverage=2.0, max_stake_amount=None, stop_loss=110.0)]
    strategy.db.orders = [order_row(1, "sell", day(10, 8), 100.0)]
    s = strategy.signals().json()["data"][0]
    assert s["side"] == "short" and s["take_profit"] is None and s["take_profit_share_pct"] is None
    assert s["result_pct"] == -40.0  # 20% up against a short, at 2x
    strategy.prices.clear()  # Bybit doesn't answer
    s = strategy.signals().json()["data"][0]
    assert s["result_pct"] is None and s["current_price"] is None and s["entry_price"] == 100.0


def test_closed_signal(strategy):
    # Closed by the last sale. Freqtrade's own result, also when a part was sold before.
    strategy.db.trades = [closed_row(day(14, 6), 30.0, close_profit=0.03, close_rate=104.0, realized_profit=30.0,
                                     exit_reason="trailing_stop_loss")]
    strategy.db.orders = [order_row(1, "buy", day(10, 8), 100.0),
                          order_row(1, "sell", day(12, 9), 110.0, 5.0, ft_order_tag="nnfx_tp1"),
                          order_row(1, "sell", day(14, 6), 104.0, 5.0, ft_order_tag="trailing_stop_loss")]
    s = strategy.signals().json()["data"][0]
    assert s["status"] == "closed" and s["result_pct"] == 3.0 and s["close_price"] == 104.0
    assert s["close_reason"] == "stop_loss" and s["current_price"] is None
    assert updates(s) == [("closed", "2026-12-14T06", 104.0, None), ("take_profit", "2026-12-12T09", 110.0, 50.0),
                          ("opened", "2026-12-10T08", 100.0, None)]
    # Closed whole at its target: only `closed`, there is no part.
    strategy.db.trades = [closed_row(day(14, 6), 30.0, exit_reason="roi", close_rate=110.0)]
    strategy.db.orders = [order_row(1, "buy", day(10, 8), 100.0),
                          order_row(1, "sell", day(14, 6), 110.0, ft_order_tag="roi")]
    s = strategy.signals().json()["data"][0]
    assert s["close_reason"] == "target" and [u["type"] for u in s["updates"]] == ["closed", "opened"]


def test_stop_moves_once_a_day(strategy):
    strategy.db.trades = [signal_row(1)]
    strategy.db.orders = [order_row(1, "buy", day(10), 100.0)] + [
        order_row(1, "stoploss", day(d, h), price) for d, h, price in
        ((10, 1, 90.0), (11, 1, 95.0), (11, 9, 97.0), (11, 23, 97.0), (12, 0, 97.0), (12, 1, 99.0))]
    # Demo-exchange rows without a stop price: the last one was hit, so its `price` is the fill.
    strategy.db.orders[-1].update(stop_price=None, price=None)
    strategy.db.orders.append(order_row(1, "stoploss", day(13), 99.0, stop_price=None, price=98.2, filled=10.0))
    moves = [u for u in updates(strategy.signals().json()["data"][0]) if u[0] == "stop_moved"]
    assert moves == [("stop_moved", "2026-12-12T01", 99.0, None), ("stop_moved", "2026-12-11T09", 97.0, None)]


def test_close_reasons(strategy):
    known = {"stop_loss": "stop_loss", "stoploss_on_exchange": "stop_loss", "trailing_stop_loss": "stop_loss",
             "emergency_exit": "stop_loss", "roi": "target", "target": "target", "nnfx_exit": "strategy_exit",
             "rank_exit": "strategy_exit", "exit_signal": "strategy_exit", "time_limit": "time_limit",
             "force_exit": "manual", "liquidation": "other", "sold_on_exchange": "other", None: "other"}
    strategy.db.trades = [closed_row(day(12), 1.0, id=i, exit_reason=r) for i, r in enumerate(known, 1)]
    assert [s["close_reason"] for s in strategy.signals().json()["data"]] == list(known.values())


def closed_row(at: datetime, profit: float, **changes) -> dict:
    """A closed signal with a profit in USDT on a stake of 100, opened on December 1."""
    return signal_row(1, **{"is_open": False, "open_date": day(1), "close_date": at, "close_rate": 100.0,
                            "close_profit": profit / 100, "close_profit_abs": profit, **changes})


def statistics(rows: list[dict], period: str, now: datetime) -> dict:
    return api.statistics_json(rows, 1000.0, api.Period(period), now.replace(tzinfo=timezone.utc))


def test_weeks_start_on_monday_utc():
    # December 20 is a Sunday, December 28 a Monday.
    rows = [closed_row(datetime(2026, 12, 20, 23, 59, 59), 10.0), closed_row(day(21), -5.0), closed_row(day(28), 20.0)]
    s = statistics(rows, "week", day(29, 12))
    assert s["period"] == "week" and len(s["periods"]) == 12
    assert [p["start"] for p in s["periods"]][:2] == ["2026-10-12", "2026-10-19"]
    empty = {"start": "2026-12-07", "closed": 0, "wins": 0, "losses": 0, "win_rate_pct": None, "result_pct": None}
    assert s["periods"][-4:] == [  # each result in percent of the account at the start of the week
        empty,
        {"start": "2026-12-14", "closed": 1, "wins": 1, "losses": 0, "win_rate_pct": 100.0, "result_pct": 1.0},
        {"start": "2026-12-21", "closed": 1, "wins": 0, "losses": 1, "win_rate_pct": 0.0, "result_pct": -0.5},
        {"start": "2026-12-28", "closed": 1, "wins": 1, "losses": 0, "win_rate_pct": 100.0, "result_pct": 1.99},
    ]


def test_months_across_a_new_year_and_a_losing_month():
    rows = [closed_row(day(5, month=1, year=2026), 1000.0),  # before the 12 months: only makes the account bigger
            closed_row(datetime(2026, 12, 31, 23, 59), -300.0), closed_row(day(30), 100.0),
            closed_row(day(1, month=1, year=2027), 90.0)]
    s = statistics(rows, "month", day(2, month=1, year=2027))
    assert [p["start"] for p in s["periods"]] == [f"2026-{m:02}-01" for m in range(2, 13)] + ["2027-01-01"]
    december, january = s["periods"][-2:]
    assert (december["closed"], december["win_rate_pct"], december["result_pct"]) == (2, 50.0, -10.0)  # -200 of 2,000
    assert (january["closed"], january["result_pct"]) == (1, 5.0)  # 90 of 1,800
    assert s["totals"]["closed"] == 4 and s["totals"]["result_pct"] == 89.0  # 890 of the 1,000 it started with


def test_statistics_are_the_same_for_every_user(strategy):
    strategy.db.trades = [signal_row(2), closed_row(day(12), 5.0), closed_row(day(13), -2.0)]
    free = strategy.get(f"{STATISTICS_URL}?period=month", headers=auth(user_token())).json()["data"]
    assert free["totals"] == {
        "open": 1, "closed": 2, "wins": 1, "losses": 1, "win_rate_pct": 50.0, "avg_result_pct": 1.5,
        "best_result_pct": 5.0, "worst_result_pct": -2.0, "result_pct": 0.3, "first_signal_at": "2026-12-01T00:00:00Z"}
    assert set(free) == {"period", "totals", "periods"}
    assert free == strategy.get(f"{STATISTICS_URL}?period=month", headers=auth(SERVICE_TOKEN)).json()["data"]
    assert strategy.get(f"{STATISTICS_URL}?period=year", headers=auth(user_token())).status_code == 422


def test_statistics_without_signals_or_money():
    s = statistics([], "week", day(29))
    assert s["totals"]["closed"] == 0 and s["totals"]["win_rate_pct"] is None and s["totals"]["result_pct"] == 0.0
    assert s["totals"]["best_result_pct"] is None and s["totals"]["first_signal_at"] is None
    broke = statistics([closed_row(day(15), -1000.0), closed_row(day(22), 5.0)], "week", day(29))
    assert [p["result_pct"] for p in broke["periods"][-3:]] == [-100.0, None, None]  # nothing left to divide by


# ---------- a strategy's trades on Bybit ----------

TRADES_URL, ORDERS_URL = "/v1/strategies/nnfx/trades", "/v1/strategies/nnfx/orders"
TRADING_URLS = (TRADES_URL, f"{TRADES_URL}/summary", ORDERS_URL)


class RowsPool:
    """A connection pool whose connections answer every query with `execute`."""
    def __init__(self, execute):
        self.execute = execute

    @contextmanager
    def connection(self, timeout=None):
        yield self


def bot_row(slug: str, **changes) -> dict:
    """A row of control.bots as registry() selects it."""
    return {"slug": slug, "name": slug.upper(), "strategy": "TradelineNNFX", "summary": "One line.",
            "description": "How.", "exit_note": None, "risk_note": None, "exchange": "bybit", "live": False,
            "public": True, "enabled": True, "sort": 10, "freqtrade_db": f"db_{slug}", "trades_for": None, **changes}


@pytest.fixture
def bybit(client, monkeypatch):
    """The client on the real registry() with `rows` as its table: two strategies, nnfx's Bybit row switched off.
    `db` is that row's database; `simulation` the strategy's own."""
    db, simulation = FakeFreqtrade(), FakeFreqtrade()
    simulation.trades = [signal_row(1)]
    row = bot_row("nnfx-bybit", public=False, enabled=False, trades_for="nnfx", freqtrade_db="freqtrade_nnfx_bybit")
    rows = [bot_row("nnfx"), bot_row("momentum"), row]
    monkeypatch.setattr(api, "registry", REGISTRY)
    monkeypatch.setattr(api, "trading_pool", RowsPool(lambda sql, params=None: Rows(rows)))
    monkeypatch.setattr(api, "REGISTRY_TTL", 0)
    monkeypatch.setattr(api, "bot_pool", lambda name: db if name == row["freqtrade_db"] else simulation)
    monkeypatch.setattr(api, "orders_page", ORDERS_PAGE)
    monkeypatch.setattr(api, "read_bot_stats", lambda bot: None)
    monkeypatch.setattr(api, "bybit_prices", lambda: {"SOLUSDT": 120.0})
    monkeypatch.setattr(api, "starting_capital", lambda slug: 1000.0)
    api._history.clear()
    api._stats.clear()
    db.trades = [signal_row(4), signal_row(5, stop_loss=91.0), closed_row(day(12), 5.0, id=6)]
    db.orders = [exchange_order(i, i, "buy") for i in (4, 5, 6)]
    client.db, client.row, client.rows = db, row, rows
    client.switch = lambda live=False: row.update(enabled=True, live=live)
    client.ask = lambda url, token=None: client.get(url, headers=auth(token or user_token()))
    return client


def exchange_order(i: int, trade_id: int, side: str, short: bool = False, **changes) -> dict:
    """A row of the orders list: 10 SOL at 100, filled. Joined with its trade, as orders_page selects it."""
    return {**order_row(trade_id, side, day(10, 8), 100.0), "id": i, "order_type": "limit", "side": side,
            "status": "closed", "amount": 10.0, "ft_amount": 10.0, "cost": 1000.0, "pair": "SOL/USDT:USDT",
            "is_short": short, "leverage": 1.0, **changes}


def names_in(body) -> set[str]:
    """Every key anywhere in a JSON answer."""
    if isinstance(body, dict):
        return set(body).union(*map(names_in, body.values()))
    return set().union(*map(names_in, body)) if isinstance(body, list) else set()


def numbers_in(body) -> list[float]:
    if isinstance(body, (dict, list)):
        return [n for v in (body.values() if isinstance(body, dict) else body) for n in numbers_in(v)]
    return [body] if isinstance(body, (int, float)) and not isinstance(body, bool) else []


def test_trading_is_off_by_default(bybit):
    listed = bybit.ask("/v1/strategies").json()["data"]
    assert [(s["slug"], s["trading"]) for s in listed] == [("nnfx", "off"), ("momentum", "off")]
    bybit.entitlements[USER] = frozenset({"nnfx"})
    for url in (*TRADING_URLS, f"{TRADES_URL}?side=long", "/v1/strategies/momentum/trades"):
        for token in (user_token(), SERVICE_TOKEN):
            r = bybit.ask(url, token)
            assert (r.status_code, r.json()["detail"]) == (404, "trading_off"), url
    assert bybit.ask("/v1/strategies/nope/trades").json()["detail"] == "bot not found"
    assert bybit.get(TRADES_URL).status_code == 401
    assert bybit.db.sql == []


def test_trading_is_demo_or_real(bybit):
    for live, name in ((False, "demo"), (True, "real")):
        bybit.switch(live)
        assert [s["trading"] for s in bybit.ask("/v1/strategies").json()["data"]] == [name, "off"]
        assert [s["trading"] for s in bybit.ask("/v1/me").json()["data"]["strategies"]] == [name, "off"]
        assert all(bybit.ask(url).status_code == 200 for url in TRADING_URLS)


def test_before_migration_009_trading_is_off(bybit):
    """The column is read through the row's JSON, so it is null instead of an error while it is missing."""
    assert "to_jsonb(b) ->> 'trades_for'" in api.BOT_COLUMNS
    del bybit.rows[-1]
    assert [s["trading"] for s in bybit.ask("/v1/strategies").json()["data"]] == ["off", "off"]
    assert bybit.ask(TRADES_URL).json()["detail"] == "trading_off"


def test_the_bybit_row_is_never_a_bot_of_its_own(bybit):
    bybit.switch()
    bybit.row["public"] = True  # the database refuses this; the API doesn't show it either way
    bybit.entitlements[USER] = frozenset({"nnfx"})
    for url in ("/v1/bots", "/v1/strategies"):
        assert [b["slug"] for b in bybit.ask(url).json()["data"]] == ["nnfx", "momentum"]
    assert [b["slug"] for b in bybit.ask("/v1/me").json()["data"]["subscriptions"]] == ["nnfx"]
    assert [b["slug"] for b in bybit.ask("/v1/me").json()["data"]["strategies"]] == ["nnfx", "momentum"]
    for path in ("bots/nnfx-bybit/trades", "bots/nnfx-bybit/trades/5", "bots/nnfx-bybit/trades/summary",
                 "bots/nnfx-bybit/orders", "strategies/nnfx-bybit/signals", "strategies/nnfx-bybit/statistics",
                 "strategies/nnfx-bybit/trades"):
        for token in (user_token(), SERVICE_TOKEN):
            r = bybit.ask(f"/v1/{path}", token)
            assert (r.status_code, r.json()["detail"]) == (404, "bot not found"), path


def test_a_subscription_to_the_bybit_row_is_not_saved(client, monkeypatch):
    saved = []
    monkeypatch.setattr(api, "billing_pool", RowsPool(lambda sql, params: saved.append(params) or Rows([{"n": 1}])))
    api.save_paid_bots(USER, {"nnfx-bybit": None, "nnfx": None})
    assert saved == [["nnfx-bybit"], ["nnfx"], [USER, "nnfx", None], [USER, ["nnfx-bybit", "nnfx"]]]


def test_trades_look_like_signals(bybit):
    bybit.switch()
    rows = bybit.ask(TRADES_URL).json()["data"]
    assert [t["id"] for t in rows if not t["locked"]] == [5]
    assert rows[0] == {**dict.fromkeys(rows[1]), "id": 4, "locked": True, "status": "open",
                       "opened_at": "2026-12-10T08:00:00Z", "updates": []}
    assert rows[1]["stop_loss"] == 91.0 and rows[1]["result_pct"] == 20.0 and rows[1]["updates"][0]["type"] == "opened"
    assert set(rows[1]) == set(bybit.ask(SIGNALS_URL, SERVICE_TOKEN).json()["data"][0])
    bybit.entitlements[USER] = frozenset({"momentum"})  # another strategy's subscription doesn't count
    assert any(t["locked"] for t in bybit.ask(TRADES_URL).json()["data"])
    bybit.entitlements[USER] = frozenset({"nnfx"})
    assert not any(t["locked"] for t in bybit.ask(TRADES_URL).json()["data"])


def test_trades_summary_is_the_same_for_everyone(bybit):
    bybit.switch()
    free = bybit.ask(f"{TRADES_URL}/summary").json()
    assert free == {"data": {"open": 2, "closed": 1, "wins": 1, "losses": 0, "win_rate_pct": 100.0, "avg_result_pct": 5.0,
                             "best_result_pct": 5.0, "worst_result_pct": 5.0, "first_trade_at": "2026-12-01T00:00:00Z"}}
    assert free == bybit.ask(f"{TRADES_URL}/summary", SERVICE_TOKEN).json()
    # Real trades are in another database: the demo numbers must not be shown for them from the cache.
    bybit.db.trades = []
    bybit.row["freqtrade_db"] = "freqtrade_nnfx_bybit_real"
    bybit.switch(live=True)
    assert bybit.ask(f"{TRADES_URL}/summary").json()["data"]["closed"] == 0


def test_signals_and_statistics_stay_the_simulations(bybit):
    urls = (SIGNALS_URL, STATISTICS_URL, "/v1/bots/nnfx/trades/summary")
    before = [bybit.ask(url, SERVICE_TOKEN).json() for url in urls]
    stats = bybit.ask("/v1/strategies").json()["data"][0]["stats"]
    bybit.switch()
    assert bybit.ask(f"{TRADES_URL}/summary").json()["data"]["closed"] == 1
    assert [bybit.ask(url, SERVICE_TOKEN).json() for url in urls] == before
    assert bybit.ask("/v1/strategies").json()["data"][0]["stats"] == stats


def test_strategy_orders(bybit):
    bybit.switch()
    bybit.db.orders = [
        exchange_order(1, 5, "buy", filled=2.5, ft_is_open=True, status="open", order_filled_date=None),
        exchange_order(2, 5, "stoploss", order_type="market", stop_price=90.0, price=89.7, ft_is_open=True),
        exchange_order(3, 5, "sell", order_type="market", price=None, average=110.0),
        exchange_order(4, 5, "sell", short=True),
        exchange_order(5, 5, "stoploss", short=True, stop_price=None, ft_price=108.0, filled=10.0, status="closed"),
        exchange_order(6, 5, "buy", filled=None, status=None, order_type=None, amount=None, average=None),
    ]
    rows = bybit.ask(ORDERS_URL).json()["data"]
    assert rows[0] == {
        "id": 1, "trade_id": 5, "locked": False, "status": "open", "purpose": "entry", "type": "limit",
        "order_side": "buy", "pair": "SOL/USDT:USDT", "coin": "SOL", "side": "long", "leverage": 1.0, "price": 100.0, "average_price": 100.0,
        "filled_pct": 25.0, "created_at": "2026-12-10T08:00:00Z", "filled_at": None}
    keys = ("purpose", "order_side", "side", "price", "status", "type", "filled_pct")
    assert [tuple(o[k] for k in keys) for o in rows[1:]] == [
        ("stop_loss", "sell", "long", 90.0, "open", "market", 0.0),   # its trigger price
        ("exit", "sell", "long", 100.0, "filled", "market", 100.0),
        ("entry", "sell", "short", 100.0, "filled", "limit", 100.0),
        ("stop_loss", "buy", "short", 108.0, "filled", "limit", 100.0),
        ("entry", "buy", "long", 100.0, "canceled", "unknown", 0.0),
    ]


def test_locked_strategy_orders(bybit):
    bybit.switch()
    rows = bybit.ask(ORDERS_URL).json()["data"]
    assert [(o["trade_id"], o["locked"]) for o in rows] == [(4, True), (5, False), (6, True)]
    assert rows[0] == {**dict.fromkeys(rows[1]), "id": 4, "trade_id": 4, "locked": True, "status": "filled",
                       "created_at": "2026-12-10T08:00:00Z", "filled_at": "2026-12-10T08:00:00Z"}
    bybit.entitlements[USER] = frozenset({"nnfx"})
    assert not any(o["locked"] for o in bybit.ask(ORDERS_URL).json()["data"])


def test_strategy_order_filters(bybit):
    bybit.switch()
    for query in ("?side=short", "?purpose=entry"):
        r = bybit.ask(ORDERS_URL + query)
        assert (r.status_code, r.json()["detail"]) == (403, "subscription_required")
    r = bybit.ask(f"{TRADES_URL}?side=short")
    assert (r.status_code, r.json()["detail"]) == (403, "subscription_required")
    assert bybit.db.sql == []
    for bad in ("?purpose=buy", "?status=closed", "?limit=201"):
        assert bybit.ask(ORDERS_URL + bad).status_code == 422
    bybit.ask(f"{ORDERS_URL}?status=canceled&purpose=exit&side=short&sort=oldest", SERVICE_TOKEN)
    count, rows = bybit.db.sql
    where = (" where not o.ft_is_open and coalesce(o.filled, 0) = 0 and o.ft_order_side not in ('stoploss', "
             "case when t.is_short then 'sell' else 'buy' end) and t.is_short")
    assert count.endswith(where) and f"{where} order by o.order_date asc" in rows


def test_no_amount_in_any_answer(bybit):
    """Nobody may see how much money the owner has: no field for it, and none of the stored amounts as a value."""
    secret = {"amount": 7.7, "max_stake_amount": 777.7, "realized_profit": 0.77, "close_profit_abs": 7.07}
    bybit.db.trades = [signal_row(5, **secret), closed_row(day(12), 5.0, id=10, **secret)]
    bybit.db.orders = [exchange_order(1, 5, side, filled=7.7, amount=7.7, ft_amount=7.7, cost=777.7)
                       for side in ("buy", "sell", "stoploss")]
    for live in (False, True):
        bybit.switch(live)
        for token in (user_token(), SERVICE_TOKEN):
            for url in ("/v1/strategies", *TRADING_URLS):
                body = bybit.ask(url, token).json()
                words = "|".join(names_in(body))
                for word in ("amount", "stake", "_abs", "cost", "qty", "quantity", "balance", "capital", "usdt", "size"):
                    assert word not in words, (url, word)
                assert not {7.7, 777.7, 0.77, 7.07} & set(numbers_in(body)), url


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
