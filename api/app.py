"""
Tradeline API: read-only JSON over HTTP for the mobile/web app.

Reads each bot's Freqtrade `trades` and `orders` tables (one database per bot, listed in
control.bots), the news collector's tables, the bot registry and the entitlements (database `trading`) with the
read-only `reporter` role. It cannot place, change or close a trade. It writes one table, the entitlements, with a role
that can write only that one: the RevenueCat webhook, a user's "Show demo trades" choice and account deletion.

Who may call what:
  - News and health: anyone.
  - Everything else: a signed-in user (`Authorization: Bearer <Supabase access token>`) or the service token
    (`Bearer <API_TOKEN>`, older app builds and ops), which sees everything.
  - A user sees every trade and order of the bots in their entitlements (control.entitlements). Of the other bots
    they see one trade in five (trade id divisible by 5) and its orders; the rest come back with `locked: true` and
    their details set to null, and filters that would reveal them (pair, side, purpose) answer 403.
  - Strategies are the same bots, slugs and entitlements, and a signal is one of their trades, so the same signals are
    readable. A strategy's statistics are the same for every signed-in user.
  - A strategy the owner also trades on Bybit (off by default) has a second row in control.bots, `<slug>-bybit`. No
    route knows that slug: its trades and orders are under the strategy, with the strategy's subscription.

Sign-in is a 6-digit email code. The API calls Supabase Auth for the app, so the app never needs Supabase keys.
The phone apps keep the refresh token themselves; the web app gets it as an HttpOnly cookie (tc_refresh).

Routes (interactive docs at /docs, schema at /openapi.json for client generation):
  GET  /v1/health                  no auth; 200 when the database answers
  POST /v1/auth/email/code         no auth; emails a sign-in code (creates the account on first use)
  POST /v1/auth/email/verify       no auth; checks the code, returns an access token (+ refresh token or cookie)
  POST /v1/auth/refresh            no auth; a new access token from the refresh token or cookie
  POST /v1/auth/logout             ends the session and clears the cookie
  GET  /v1/me                      the signed-in user, their subscriptions and every strategy they could subscribe to
  POST /v1/me/strategies/{slug}/demo-trades  show or hide a subscribed strategy's demo trades in the app
  POST /v1/webhooks/revenuecat     RevenueCat only (shared secret): re-reads a customer's subscriptions
  GET  /v1/bots                    the trading bots: strategy, description, live or demo, teaser numbers
  GET  /v1/bots/{slug}/trades              one bot's trades, filtered and paginated
  GET  /v1/bots/{slug}/trades/summary      counts and P&L for the same filters (no amounts without a subscription)
  GET  /v1/bots/{slug}/trades/{id}         one trade with its orders
  GET  /v1/bots/{slug}/orders              the bot's orders across all its trades, filtered and paginated
  GET  /v1/strategies              the same bots as strategies: description, exit rule, teaser numbers
  GET  /v1/strategies/{slug}/signals       one strategy's trades as signals, in percent only, filtered and paginated
  GET  /v1/strategies/{slug}/statistics    win rate and result, in total and for the last 12 weeks or months
  GET  /v1/strategies/{slug}/trades        its trades on Bybit, like signals; 404 `trading_off` while that is off
  GET  /v1/strategies/{slug}/trades/summary  the same trades in numbers
  GET  /v1/strategies/{slug}/orders        the orders of those trades, without amounts
  GET  /v1/guides                  educational guides (Markdown files in guides/), without their text
  GET  /v1/guides/{slug}           one guide with its Markdown text
  GET  /v1/news/stories            no auth; market stories, newest first, filtered and paginated
  GET  /v1/news/stories/{id}       no auth; one story with its source articles
  GET  /v1/news/events             no auth; economic calendar for a date range, with no-entry blackouts

Old paths, the original bot only (`nnfx`, database `freqtrade`), service token only: the same as
/v1/bots/nnfx/...; removed once no app build uses them:
  GET /v1/trades, /v1/trades/summary, /v1/trades/{id}, /v1/orders

Conventions: times are ISO 8601 in UTC with a trailing Z; money is in the stake currency (USDT);
percentages are plain numbers (1.5 means 1.5%).
"""
import logging
import os
import re
import secrets
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Callable, Literal
from urllib.parse import quote

import jwt
import psycopg
import requests
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ConfigDict, Field

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("api")

FREQTRADE_DSN = os.environ["FREQTRADE_DSN"]  # database `freqtrade` (bot nnfx); other bots differ only in dbname
TRADING_DSN = os.environ.get("TRADING_DSN", "").strip()  # news + bot registry; /v1/news/* and /v1/bots* need it
API_TOKEN = os.environ.get("API_TOKEN", "").strip()
CORS_ORIGINS = [o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()]
GUIDES_DIR = Path(os.environ.get("GUIDES_DIR", "/app/guides"))
PRICE_TTL = 15  # seconds a Bybit price snapshot is reused for open-trade P&L
REGISTRY_TTL = 30  # seconds the bot list from control.bots is reused
STATS_TTL = 60  # seconds a bot's teaser numbers are reused

# Sign-in (Supabase Auth). Without SUPABASE_URL and SUPABASE_ANON_KEY the /v1/auth/* routes answer 503 and user
# tokens are refused; news and the service token keep working, so the API can be updated before Supabase is set up.
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "").strip()  # anon or publishable key; stays on the server
# Only for a Supabase project still signing tokens with the legacy shared secret (HS256). Projects on the newer
# asymmetric signing keys are verified with the public keys from Supabase (JWKS) and leave this empty.
SUPABASE_JWT_SECRET = os.environ.get("SUPABASE_JWT_SECRET", "").strip()
AUTH_ENABLED = bool(SUPABASE_URL and SUPABASE_ANON_KEY)
# Secret key (`sb_secret_...`, or the legacy service_role key): used only to look up and delete an account. It can read
# and change every user, so it never leaves this server.
SUPABASE_SECRET_KEY = os.environ.get("SUPABASE_SECRET_KEY", "").strip()
# The web app's refresh-token cookie. Lax works when the web app is on the API's site (tradecentar.com and
# api.tradecentar.com); a dev server reached from http://localhost needs `none` (Chrome only, Safari drops it).
AUTH_COOKIE_SAMESITE = os.environ.get("AUTH_COOKIE_SAMESITE", "lax").strip().lower()
REFRESH_COOKIE = "tc_refresh"
REFRESH_COOKIE_PATH = "/v1/auth"
REFRESH_COOKIE_MAX_AGE = 30 * 24 * 3600  # seconds; Supabase refresh tokens don't expire on their own
# Rate limits (limit, window in seconds). Every call reaches Supabase from this server's one address, so its own
# per-address limits are shared by all users: these keep one client from using them up for everyone.
CODE_PER_EMAIL = (1, 60)  # one code per email per minute (the app shows the countdown)
CODE_PER_IP = (10, 3600)
VERIFY_FAILS_PER_EMAIL = (5, 600)  # wrong codes for one email before it has to wait
VERIFY_PER_IP = (30, 600)
REFRESH_PER_IP = (60, 600)
DELETE_PER_USER = (5, 600)
DEMO_TRADES_PER_USER = (30, 60)  # the "Show demo trades" switches
ENTITLEMENTS_TTL = 30  # seconds a user's entitlements are reused
# Subscriptions: RevenueCat calls /v1/webhooks/revenuecat, which re-reads the customer from RevenueCat and updates
# control.entitlements. Off (503) until all three are set.
BILLING_DSN = os.environ.get("BILLING_DSN", "").strip()  # role `billing`: may write control.entitlements only
REVENUECAT_WEBHOOK_TOKEN = os.environ.get("REVENUECAT_WEBHOOK_TOKEN", "").strip()
REVENUECAT_SECRET_KEY = os.environ.get("REVENUECAT_SECRET_KEY", "").strip()  # REST API v1 secret key
BILLING_ENABLED = bool(BILLING_DSN and REVENUECAT_WEBHOOK_TOKEN and REVENUECAT_SECRET_KEY)
# Deleting an account touches Supabase, RevenueCat and control.entitlements, so it is off (503) until all are set up.
ACCOUNT_DELETION_ENABLED = bool(AUTH_ENABLED and SUPABASE_SECRET_KEY and BILLING_ENABLED)
# Test purchases (Stripe test cards, store sandboxes) cost nothing, so they unlock bots only for these user ids.
REVENUECAT_SANDBOX_USERS = frozenset(
    u.strip().lower() for u in os.environ.get("REVENUECAT_SANDBOX_USERS", "").split(",") if u.strip())
# Kept on top of the paid period, so a renewal that is reported late doesn't lock a paying user out. A subscription
# that really ended is cut off at once by its EXPIRATION event.
RENEWAL_LEEWAY = timedelta(hours=1)
FREE_EVERY = 5  # without a subscription, one trade in FREE_EVERY (trade id divisible by it) is readable

if len(API_TOKEN) < 32:
    raise SystemExit("API_TOKEN is missing or shorter than 32 characters; run bin/gen-secrets")
if AUTH_COOKIE_SAMESITE not in ("lax", "strict", "none"):
    raise SystemExit("AUTH_COOKIE_SAMESITE must be lax, strict or none")
if REVENUECAT_WEBHOOK_TOKEN and len(REVENUECAT_WEBHOOK_TOKEN) < 32:
    raise SystemExit("REVENUECAT_WEBHOOK_TOKEN is shorter than 32 characters; run bin/gen-secrets")
if not AUTH_ENABLED:
    logging.getLogger("api").warning("SUPABASE_URL / SUPABASE_ANON_KEY not set: sign-in is off")


def read_only_pool(dsn: str) -> ConnectionPool:
    return ConnectionPool(
        dsn,
        min_size=1,
        max_size=4,
        timeout=10,  # seconds a request waits for a connection before it fails with 503
        open=False,
        kwargs={
            "connect_timeout": 5,
            "options": "-c statement_timeout=5000 -c default_transaction_read_only=on -c timezone=UTC",
            "row_factory": dict_row,
            "autocommit": True,
        },
    )


pool = read_only_pool(FREQTRADE_DSN)  # also serves the original single-bot routes (/v1/trades*, /v1/orders)
trading_pool = read_only_pool(TRADING_DSN) if TRADING_DSN else None
billing_pool = ConnectionPool(  # the only pool that can write
    BILLING_DSN, min_size=0, max_size=1, timeout=10, open=False,
    kwargs={"connect_timeout": 5, "options": "-c statement_timeout=5000 -c timezone=UTC"},
) if BILLING_ENABLED else None
DEFAULT_DB = conninfo_to_dict(FREQTRADE_DSN).get("dbname")
_bot_pools: dict[str, ConnectionPool] = {}
_bot_pools_lock = threading.Lock()


def bot_pool(db: str) -> ConnectionPool:
    """Read-only pool for one bot's Freqtrade database, created on first use. Same user and host as FREQTRADE_DSN."""
    if db == DEFAULT_DB:
        return pool
    with _bot_pools_lock:
        p = _bot_pools.get(db)
        if p is None:
            p = read_only_pool(make_conninfo(FREQTRADE_DSN, dbname=db))
            p.open(wait=False)
            _bot_pools[db] = p
        return p


@asynccontextmanager
async def lifespan(_: FastAPI):
    pool.open(wait=False)
    if trading_pool:
        trading_pool.open(wait=False)
    if billing_pool:
        billing_pool.open(wait=False)
    yield
    pool.close()
    if trading_pool:
        trading_pool.close()
    if billing_pool:
        billing_pool.close()
    for p in _bot_pools.values():
        p.close()


app = FastAPI(title="Tradeline API", version="1.0.0", lifespan=lifespan)
if CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,  # an explicit list: credentials (the refresh cookie) are never sent to "*"
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type"],
        allow_credentials=True,
        max_age=600,
    )


# ---------- auth ----------

bearer = HTTPBearer(auto_error=False, description="A Supabase access token from /v1/auth/*, or the API_TOKEN from .env")


@dataclass(frozen=True)
class Principal:
    """Who is calling. `service` is the shared API_TOKEN (older app builds, ops) and sees everything."""
    kind: Literal["service", "user"]
    user_id: str | None = None
    email: str | None = None
    name: str | None = None


SERVICE = Principal("service")
_jwks = jwt.PyJWKClient(f"{SUPABASE_URL}/auth/v1/.well-known/jwks.json", lifespan=600) if SUPABASE_URL else None
ASYMMETRIC_ALGS = ("ES256", "RS256", "EdDSA")


def unauthorized(detail: str = "missing or wrong bearer token") -> HTTPException:
    return HTTPException(401, detail, headers={"WWW-Authenticate": "Bearer"})


def verify_user_token(token: str) -> dict:
    """The claims of a Supabase access token, or 401. Asymmetric tokens are checked against Supabase's public
    keys (fetched once and cached), legacy HS256 tokens against SUPABASE_JWT_SECRET."""
    if not AUTH_ENABLED or _jwks is None:
        raise unauthorized()
    try:
        alg = jwt.get_unverified_header(token).get("alg")
        if alg in ASYMMETRIC_ALGS:
            key: Any = _jwks.get_signing_key_from_jwt(token).key
        elif alg == "HS256" and SUPABASE_JWT_SECRET:
            key = SUPABASE_JWT_SECRET
        else:
            raise jwt.InvalidAlgorithmError(f"unsupported token algorithm {alg}")
        return jwt.decode(
            token, key, algorithms=[alg], audience="authenticated", issuer=f"{SUPABASE_URL}/auth/v1",
            options={"require": ["exp", "sub"]},
        )
    except jwt.PyJWKClientConnectionError as err:  # Supabase unreachable: not the caller's fault
        log.warning("Supabase signing keys unavailable: %s", err)
        raise HTTPException(503, "sign-in service unavailable")
    except jwt.ExpiredSignatureError:
        raise unauthorized("token expired")
    except jwt.PyJWTError:
        raise unauthorized()


def principal(creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> Principal:
    if creds is None:
        raise unauthorized()
    token = creds.credentials.strip()
    # The service token is checked first, so it never reaches the token decoder. Bytes: compare_digest refuses
    # non-ASCII str.
    if secrets.compare_digest(token.encode(), API_TOKEN.encode()):
        return SERVICE
    claims = verify_user_token(token)
    meta = claims.get("user_metadata") or {}
    return Principal("user", user_id=claims["sub"], email=claims.get("email"), name=meta.get("name"))


def require_service(p: Annotated[Principal, Depends(principal)]) -> Principal:
    if p.kind != "service":
        raise HTTPException(403, "this path is for older app builds; use /v1/bots/{slug}/...")
    return p


Auth = Depends(principal)  # anyone signed in, or the service token
ServiceOnly = Depends(require_service)
Caller = Annotated[Principal, Depends(principal)]


# ---------- entitlements ----------
# control.entitlements (trading db): the bots a user subscribes to. Filled by the RevenueCat webhook below
# (source 'revenuecat') and by hand (source 'manual').

_entitlements: dict[str, tuple[float, frozenset[str]]] = {}
_entitlements_lock = threading.Lock()


def entitled_bots(user_id: str) -> frozenset[str]:
    """Slugs of the bots this user is subscribed to right now. Cached for ENTITLEMENTS_TTL seconds."""
    with _entitlements_lock:
        cached = _entitlements.get(user_id)
        if cached and time.monotonic() - cached[0] < ENTITLEMENTS_TTL:
            return cached[1]
    if trading_pool is None:
        return frozenset()
    try:
        with trading_pool.connection() as conn:
            rows = conn.execute(
                "select bot_slug from control.entitlements "
                "where user_id = %s and (expires_at is null or expires_at > now())",
                [user_id],
            ).fetchall()
    except psycopg.errors.UndefinedTable:
        raise HTTPException(503, "the entitlements table does not exist yet; run bin/migrate on the server")
    bots = frozenset(r["bot_slug"] for r in rows)
    with _entitlements_lock:
        if len(_entitlements) > 10_000:  # bound the cache; entries are cheap to read again
            _entitlements.clear()
        _entitlements[user_id] = (time.monotonic(), bots)
    return bots


def demo_trades_shown(user_id: str) -> frozenset[str]:
    """Subscribed strategies whose demo trades this user wants to see. Not cached: the app reads /v1/me right after it
    saved the switch. Read through the row's JSON, so before migration 010 every switch is off instead of an error."""
    if trading_pool is None:
        return frozenset()
    with trading_pool.connection() as conn:
        rows = conn.execute(
            "select bot_slug from control.entitlements e where user_id = %s "
            "and (expires_at is null or expires_at > now()) and to_jsonb(e) ->> 'show_demo_trades' = 'true'",
            [user_id],
        ).fetchall()
    return frozenset(r["bot_slug"] for r in rows)


def sees_everything(p: Principal, slug: str) -> bool:
    return p.kind == "service" or (p.user_id is not None and slug in entitled_bots(p.user_id))


@app.exception_handler(psycopg.errors.UndefinedTable)
async def no_tables(_: Request, __: Exception) -> JSONResponse:
    # Freqtrade creates its tables on first start.
    return JSONResponse({"detail": "Freqtrade has not created its trades table yet"}, status_code=503)


@app.exception_handler(psycopg.OperationalError)
async def db_down(_: Request, err: Exception) -> JSONResponse:
    log.warning("database unavailable: %s", err)
    return JSONResponse({"detail": "database unavailable"}, status_code=503)


# ---------- prices for open trades ----------

_prices: dict[str, float] = {}
_prices_at = 0.0
_prices_lock = threading.Lock()


def bybit_prices() -> dict[str, float]:
    """Last prices of Bybit linear perps, cached for PRICE_TTL seconds. Empty dict on failure."""
    global _prices, _prices_at
    with _prices_lock:
        if time.monotonic() - _prices_at < PRICE_TTL:
            return _prices
        try:
            r = requests.get("https://api.bybit.com/v5/market/tickers", params={"category": "linear"}, timeout=5)
            r.raise_for_status()
            _prices = {t["symbol"]: float(t["lastPrice"]) for t in r.json()["result"]["list"]}
        except Exception as err:  # P&L of open trades becomes null; the rest still works
            log.warning("bybit price fetch failed: %s", err)
            _prices = {}
        _prices_at = time.monotonic()
        return _prices


def symbol(pair: str) -> str:  # "BTC/USDT:USDT" -> "BTCUSDT"
    base, _, rest = pair.partition("/")
    return base + rest.split(":")[0]


# ---------- serialisation ----------

def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:  # Freqtrade stores naive UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def num(v: Any, digits: int | None = None) -> float | None:
    if v is None:
        return None
    f = float(v)
    return round(f, digits) if digits is not None else f


TRADE_COLUMNS = """
  id, pair, base_currency, stake_currency, is_open, is_short, leverage, open_date, close_date,
  open_rate, close_rate, amount, stake_amount, stop_loss, stop_loss_pct, close_profit, close_profit_abs,
  realized_profit, exit_reason, enter_tag, strategy, timeframe, funding_fees, trading_mode
"""


def trade_json(r: dict, prices: dict[str, float]) -> dict:
    is_open = r["is_open"]
    pair = r["pair"]
    base, _, rest = pair.partition("/")
    leverage = num(r["leverage"]) or 1.0
    opened, closed = r["open_date"], r["close_date"]
    end = closed or datetime.now(timezone.utc).replace(tzinfo=None)

    current = None
    unreal_abs = unreal_pct = None
    if is_open:
        current = prices.get(symbol(pair))
        if current is not None and r["open_rate"] and r["amount"]:
            diff = (current - float(r["open_rate"])) * float(r["amount"])
            unreal_abs = -diff if r["is_short"] else diff
            margin = float(r["open_rate"]) * float(r["amount"]) / leverage
            unreal_pct = unreal_abs / margin * 100 if margin else None

    return {
        "id": r["id"],
        "pair": pair,
        "base": r["base_currency"] or base,
        "quote": r["stake_currency"] or rest.split(":")[0],
        "side": "short" if r["is_short"] else "long",
        "status": "active" if is_open else "closed",
        "leverage": leverage,
        "opened_at": iso(opened),
        "closed_at": iso(closed),
        "duration_seconds": int((end - opened).total_seconds()) if opened else None,
        "open_rate": num(r["open_rate"]),
        "close_rate": num(r["close_rate"]),
        "current_rate": current,
        "amount": num(r["amount"]),
        "stake_amount": num(r["stake_amount"], 4),
        "stop_loss": num(r["stop_loss"]),
        "stop_loss_pct": num(r["stop_loss_pct"] * 100, 2) if r["stop_loss_pct"] is not None else None,
        # Closed trades: final result after fees and funding, as Freqtrade booked it.
        "profit_abs": None if is_open else num(r["close_profit_abs"], 4),
        "profit_pct": None if is_open or r["close_profit"] is None else round(float(r["close_profit"]) * 100, 2),
        # Active trades: estimate from Bybit's last price, before fees and funding. Null if no price.
        "unrealized_profit_abs": num(unreal_abs, 4),
        "unrealized_profit_pct": num(unreal_pct, 2),
        # Profit already taken by partial exits of a trade that is still open.
        "realized_profit": num(r["realized_profit"], 4),
        "funding_fees": num(r["funding_fees"], 4),
        "exit_reason": r["exit_reason"],
        "enter_tag": r["enter_tag"],
        "strategy": r["strategy"],
        "timeframe_minutes": r["timeframe"],
    }


# ---------- filters ----------

class Status(str, Enum):
    active = "active"
    open = "open"  # alias of active
    closed = "closed"
    all = "all"


class DateBy(str, Enum):
    opened = "opened"
    closed = "closed"


class Side(str, Enum):
    long = "long"
    short = "short"


class Sort(str, Enum):
    newest = "newest"
    oldest = "oldest"


def to_utc_naive(raw: str, name: str, end_of_range: bool) -> datetime:
    """A date means the whole UTC day: `from=2026-12-01` starts at 00:00, `to=2026-12-31` includes that day.
    A datetime without an offset is read as UTC."""
    raw = raw.strip()
    try:
        if len(raw) == 10:
            d = datetime.combine(date.fromisoformat(raw), dtime.min)
            return d + timedelta(days=1) if end_of_range else d
        if "T" in raw:  # an unescaped "+01:00" in a URL arrives as " 01:00"
            raw = raw.replace(" ", "+")
        v = datetime.fromisoformat(raw)
    except ValueError:
        raise HTTPException(422, f"`{name}` must be an ISO date (2026-12-01) or datetime (2026-12-01T08:00:00Z)")
    return v.astimezone(timezone.utc).replace(tzinfo=None) if v.tzinfo else v


class Filters:
    def __init__(
        self,
        status: Annotated[Status, Query(description="active (alias: open), closed or all")] = Status.all,
        from_: Annotated[str | None, Query(
            alias="from", description="Start, inclusive. ISO date (2026-12-01) or datetime (2026-12-01T08:00:00Z)")] = None,
        to: Annotated[str | None, Query(
            description="End. A date includes that whole day; a datetime is exclusive")] = None,
        date_by: Annotated[DateBy | None, Query(
            description="Which date `from`/`to` apply to. Default: `closed` when status=closed, else `opened`. "
                        "`closed` never matches active trades")] = None,
        pair: Annotated[str | None, Query(
            max_length=40, description="Coin (BTC) or full pair (BTC/USDT:USDT), case-insensitive")] = None,
        side: Annotated[Side | None, Query(description="long or short")] = None,
    ):
        self.status = Status.active if status == Status.open else status
        self.from_ = to_utc_naive(from_, "from", False) if from_ is not None else None
        self.to = to_utc_naive(to, "to", True) if to is not None else None
        if self.from_ and self.to and self.from_ >= self.to:
            raise HTTPException(422, "`from` must be before `to`")
        self.date_by = date_by or (DateBy.closed if self.status == Status.closed else DateBy.opened)
        self.pair = pair.strip().upper() if pair else None
        self.side = side

    def where(self) -> tuple[str, list]:
        clauses, params = [], []
        if self.status == Status.active:
            clauses.append("is_open")
        elif self.status == Status.closed:
            clauses.append("not is_open")
        col = "close_date" if self.date_by == DateBy.closed else "open_date"
        if self.from_:
            clauses.append(f"{col} >= %s")
            params.append(self.from_)
        if self.to:
            clauses.append(f"{col} < %s")
            params.append(self.to)
        if self.pair:
            if "/" in self.pair:
                clauses.append("upper(pair) = %s")
            else:
                clauses.append("upper(split_part(pair, '/', 1)) = %s")
            params.append(self.pair)
        if self.side:
            clauses.append("is_short" if self.side == Side.short else "not is_short")
        return (" where " + " and ".join(clauses)) if clauses else "", params


# ---------- routes ----------

@app.get("/v1/health", tags=["meta"])
def health() -> dict:
    with pool.connection(timeout=5) as conn:
        conn.execute("select 1")
    return {"status": "ok", "time": iso(datetime.now(timezone.utc))}


# ---------- sign-in ----------
# A thin layer over Supabase Auth (GoTrue) so the app needs no Supabase keys. Email code only for now: the code
# step creates the account on first use, so sign-in and sign-up are one flow. The phone apps keep the refresh token
# in the device's secure store (`refresh: "body"`); the web app asks for `refresh: "cookie"` and never sees it.

EMAIL = r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$"
NO_STORE = {"Cache-Control": "no-store"}


class CodeRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)  # autofill often adds a space
    email: str = Field(max_length=254, pattern=EMAIL)
    name: str | None = Field(None, max_length=80, description="Saved on the account when it is created")
    terms_accepted: bool = Field(False, description="The user ticked Terms and Privacy (stored when the account is created)")


class VerifyRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    email: str = Field(max_length=254, pattern=EMAIL)
    code: str = Field(pattern=r"^[0-9]{6,10}$")
    refresh: Literal["body", "cookie"] = Field(
        "body", description="body: return the refresh token (phone apps); cookie: set it as an HttpOnly cookie (web)")


class RefreshRequest(BaseModel):
    refresh_token: str | None = Field(None, max_length=4096, description="Phone apps; the web app sends none (cookie)")


_hits: dict[tuple[str, str], list[float]] = {}  # (bucket, key) -> recent times
_rate_lock = threading.Lock()


def client_ip(request: Request) -> str:
    # The API is reached only through the Cloudflare tunnel, which sets CF-Connecting-IP.
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "unknown")


def check_limit(bucket: str, key: str, rule: tuple[int, int], record: bool = True) -> None:
    """429 `rate_limited` (with Retry-After) when `key` already has `limit` hits in the last `window` seconds;
    otherwise records this one (unless `record` is false: the caller records failures only)."""
    limit, window = rule
    now = time.monotonic()
    with _rate_lock:
        recent = [t for t in _hits.get((bucket, key), []) if now - t < window]
        if len(recent) >= limit:
            raise HTTPException(429, "rate_limited", headers={"Retry-After": str(int(window - (now - recent[0])) + 1)})
        if len(_hits) > 50_000:  # bound memory: drop keys with nothing recent
            for k in [k for k, ts in _hits.items() if not ts or now - ts[-1] >= 3600]:
                del _hits[k]
        _hits[(bucket, key)] = [*recent, now] if record else recent


def record_hit(bucket: str, key: str) -> None:
    with _rate_lock:
        _hits.setdefault((bucket, key), []).append(time.monotonic())


def forget_last_hit(bucket: str, key: str) -> None:
    with _rate_lock:
        if _hits.get((bucket, key)):
            _hits[(bucket, key)].pop()


def gotrue(path: str, body: dict | None = None, *, access_token: str | None = None,
           params: dict | None = None) -> requests.Response:
    """POST to Supabase Auth. Its rate limit becomes 429 `rate_limited`, its outages 503; 4xx are the caller's."""
    if not AUTH_ENABLED:
        raise HTTPException(503, "sign-in is not configured on this server")
    headers = {"apikey": SUPABASE_ANON_KEY}
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    try:
        r = requests.post(f"{SUPABASE_URL}/auth/v1{path}", json=body, params=params, headers=headers, timeout=10)
    except requests.RequestException as err:
        log.warning("Supabase Auth %s unreachable: %s", path, err)
        raise HTTPException(503, "sign-in service unavailable")
    if r.status_code == 429:
        raise HTTPException(429, "rate_limited")
    if r.status_code >= 500:
        log.warning("Supabase Auth %s answered %s: %s", path, r.status_code, r.text[:300])
        raise HTTPException(503, "sign-in service unavailable")
    return r


def set_refresh_cookie(resp: Response, token: str) -> None:
    resp.set_cookie(REFRESH_COOKIE, token, max_age=REFRESH_COOKIE_MAX_AGE, path=REFRESH_COOKIE_PATH,
                    secure=True, httponly=True, samesite=AUTH_COOKIE_SAMESITE)


def clear_refresh_cookie(resp: Response) -> None:
    resp.delete_cookie(REFRESH_COOKIE, path=REFRESH_COOKIE_PATH, secure=True, httponly=True,
                       samesite=AUTH_COOKIE_SAMESITE)


def session_response(s: dict, refresh: Literal["body", "cookie"]) -> JSONResponse:
    """The app's view of a Supabase session: access token, its expiry, the user; the refresh token in the body
    (phone apps) or in the cookie (web)."""
    if not s.get("access_token") or not s.get("refresh_token"):
        log.warning("Supabase Auth returned no session: %s", list(s))
        raise HTTPException(503, "sign-in service unavailable")
    user = s.get("user") or {}
    meta = user.get("user_metadata") or {}
    expires_at = s.get("expires_at") or int(time.time()) + int(s.get("expires_in") or 3600)
    data: dict[str, Any] = {
        "access_token": s["access_token"],
        "expires_at": iso(datetime.fromtimestamp(int(expires_at), timezone.utc)),
        "user": {"id": user.get("id"), "email": user.get("email"), "name": meta.get("name")},
    }
    if refresh == "body":
        data["refresh_token"] = s["refresh_token"]
    resp = JSONResponse({"data": data}, headers=NO_STORE)
    if refresh == "cookie":
        set_refresh_cookie(resp, s["refresh_token"])
    return resp


@app.post("/v1/auth/email/code", tags=["auth"], status_code=204, response_class=Response)
def send_code(body: CodeRequest, request: Request) -> Response:
    """Emails a sign-in code. A new email gets an account (with `name` and the terms consent). 429 `rate_limited`
    when asked again within a minute; 422 `invalid_email` when Supabase refuses the address."""
    email = body.email.strip().lower()
    check_limit("code-email", email, CODE_PER_EMAIL)
    try:
        check_limit("code-ip", client_ip(request), CODE_PER_IP)
    except HTTPException:
        forget_last_hit("code-email", email)
        raise
    data: dict[str, Any] = {}
    if body.name and body.name.strip():
        data["name"] = body.name.strip()
    if body.terms_accepted:
        data["terms_accepted_at"] = iso(datetime.now(timezone.utc))
    try:
        r = gotrue("/otp", {"email": email, "create_user": True, "data": data})
    except HTTPException:
        forget_last_hit("code-email", email)  # not sent: let the user try again at once
        raise
    if r.status_code >= 400:
        log.info("Supabase refused a code for an address: %s %s", r.status_code, r.text[:200])
        forget_last_hit("code-email", email)
        raise HTTPException(422, "invalid_email")
    return Response(status_code=204, headers=NO_STORE)


@app.post("/v1/auth/email/verify", tags=["auth"])
def verify_code(body: VerifyRequest, request: Request) -> JSONResponse:
    """Checks the emailed code and starts a session. 401 `invalid_code` when it is wrong or expired; 429
    `rate_limited` after 5 wrong codes for the email in 10 minutes (or too many tries from one address)."""
    email = body.email.strip().lower()
    check_limit("verify-fail", email, VERIFY_FAILS_PER_EMAIL, record=False)
    check_limit("verify-ip", client_ip(request), VERIFY_PER_IP)
    r = gotrue("/verify", {"type": "email", "email": email, "token": body.code})
    if r.status_code >= 400:
        record_hit("verify-fail", email)
        raise HTTPException(401, "invalid_code")
    return session_response(r.json(), body.refresh)


@app.post("/v1/auth/refresh", tags=["auth"])
def refresh_session(request: Request, body: RefreshRequest | None = None) -> JSONResponse:
    """A new access token. Phone apps send their refresh token; the web app sends none and the cookie is used (and
    replaced). 401 `no_session` without either, 401 `session_expired` when Supabase refuses it: only these sign the
    user out; 429 and 503 are temporary, keep the session and try again later."""
    check_limit("refresh-ip", client_ip(request), REFRESH_PER_IP)
    from_body = body.refresh_token if body and body.refresh_token else None
    token = from_body or request.cookies.get(REFRESH_COOKIE)
    mode: Literal["body", "cookie"] = "body" if from_body else "cookie"
    if not token:
        raise HTTPException(401, "no_session")
    r = gotrue("/token", {"refresh_token": token}, params={"grant_type": "refresh_token"})
    if r.status_code >= 400:
        resp = JSONResponse({"detail": "session_expired"}, status_code=401, headers=NO_STORE)
        if mode == "cookie":
            clear_refresh_cookie(resp)
        return resp
    return session_response(r.json(), mode)


@app.post("/v1/auth/logout", tags=["auth"], status_code=204, response_class=Response)
def logout(creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> Response:
    """Ends this device's session at Supabase (with the access token, when sent) and clears the web cookie.
    Always 204: the app signs out locally either way."""
    token = creds.credentials.strip() if creds else ""
    if token and AUTH_ENABLED and not secrets.compare_digest(token.encode(), API_TOKEN.encode()):
        try:
            gotrue("/logout", access_token=token, params={"scope": "local"})
        except HTTPException as err:
            log.info("Supabase logout failed (%s); clearing the cookie anyway", err.detail)
    resp = Response(status_code=204, headers=NO_STORE)
    clear_refresh_cookie(resp)
    return resp


@app.get("/v1/me", tags=["auth"])
def me(p: Caller) -> dict:
    """The signed-in user and the bots they are subscribed to (every trade and order readable).
    `entitled_bots` lists the slugs; `subscriptions` adds each listed bot's name and `live` flag for display,
    in list order. `strategies` is every listed strategy, in the same order: `subscribed`, `trading` as in
    /v1/strategies, and `show_demo_trades`, the user's switch for a subscribed one. `subscriptions` and `strategies`
    are null while the bot registry can't answer."""
    if p.kind != "user" or p.user_id is None:
        raise HTTPException(403, "the service token has no user")
    entitled = entitled_bots(p.user_id)
    try:
        listed = [b for b in registry().values() if b["public"]]
    except HTTPException as err:
        log.warning("/v1/me without bot names: %s", err.detail)
        subscriptions = strategies = None
    else:
        shown = demo_trades_shown(p.user_id) if entitled else frozenset()
        subscriptions = [{"slug": b["slug"], "name": b["name"], "live": b["live"]}
                         for b in listed if b["slug"] in entitled]
        strategies = [
            {
                "slug": b["slug"],
                "name": b["name"],
                "live": b["live"],
                "trading": trading(b),
                "subscribed": b["slug"] in entitled,
                "show_demo_trades": b["slug"] in entitled and b["slug"] in shown,
            }
            for b in listed
        ]
    return {
        "data": {
            "id": p.user_id,
            "email": p.email,
            "name": p.name,
            "entitled_bots": sorted(entitled),
            "subscriptions": subscriptions,
            "strategies": strategies,
        },
    }


# ---------- subscriptions (RevenueCat webhook) ----------
# RevenueCat talks to the App Store, Google Play and Stripe and POSTs an event here when something changes. Events
# can repeat, come late or out of order, and a TRANSFER names no bot, so an event only says WHO changed: the
# customer's current state is then read from RevenueCat and written as it is. That covers purchases, renewals,
# grace periods, refunds, expirations and transfers alike. The app's user id is the RevenueCat App User ID.

RC_ENTITLEMENT = "bot_"  # entitlement `bot_{slug}`
_billing_lock = threading.Lock()  # one sync at a time, so an older answer never overwrites a newer one


def event_users(event: dict) -> list[str]:
    """The app's user ids named by a webhook event: the customer, and both sides of a transfer. RevenueCat's own
    anonymous ids (`$RCAnonymousID:...`) are not users."""
    ids: list[Any] = [event.get("app_user_id"), event.get("original_app_user_id")]
    for key in ("aliases", "transferred_from", "transferred_to"):
        value = event.get(key)
        ids += value if isinstance(value, list) else []
    users = []
    for i in ids:
        try:
            user = str(uuid.UUID(i)) if isinstance(i, str) and len(i) == 36 else None
        except ValueError:
            user = None
        if user and user not in users:
            users.append(user)
    return users


def revenuecat_customer(user_id: str) -> dict:
    """The customer as RevenueCat sees them now. 503 on any failure: RevenueCat then sends the event again."""
    try:
        r = requests.get(f"https://api.revenuecat.com/v1/subscribers/{quote(user_id, safe='')}",
                         headers={"Authorization": f"Bearer {REVENUECAT_SECRET_KEY}"}, timeout=10)
    except requests.RequestException as err:
        log.warning("RevenueCat unreachable: %s", err)
        raise HTTPException(503, "RevenueCat unavailable")
    if r.status_code not in (200, 201):  # 201: it created the customer, who then has nothing
        log.error("RevenueCat answered %s for a customer: %s", r.status_code, r.text[:200])
        raise HTTPException(503, "RevenueCat unavailable")
    return r.json().get("subscriber") or {}


def rc_time(raw: str | None) -> datetime | None:
    return datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else None


def paid_bots(subscriber: dict, *, allow_sandbox: bool, now: datetime) -> dict[str, datetime | None]:
    """Bot slug -> end of access (None: no end) for the subscriptions that are active right now. A billing grace
    period counts; a refunded one doesn't, and a test purchase only with `allow_sandbox`."""
    subscriptions = subscriber.get("subscriptions") or {}
    bots: dict[str, datetime | None] = {}
    for name, ent in (subscriber.get("entitlements") or {}).items():
        slug = name.removeprefix(RC_ENTITLEMENT)
        if slug == name or not slug:
            continue
        product = ent.get("product_identifier") or ""
        sub = subscriptions.get(product)
        if sub is None:  # Google Play products may be listed as `product:base-plan`
            sub = next((s for p, s in subscriptions.items() if p.split(":")[0] == product.split(":")[0]), None)
        if sub is None:
            log.error("RevenueCat entitlement %s has no matching subscription (%s): not granted", name, product)
            continue
        if sub.get("refunded_at") or (sub.get("is_sandbox") and not allow_sandbox):
            continue
        ends = rc_time(ent.get("expires_date"))
        if ends is not None:
            ends = max(ends, rc_time(ent.get("grace_period_expires_date")) or ends)
            if ends <= now:
                continue
            ends += RENEWAL_LEEWAY
        bots[slug] = ends
    return bots


def save_paid_bots(user_id: str, bots: dict[str, datetime | None]) -> None:
    """Makes the user's `revenuecat` rows match `bots`. Access given by hand is only replaced by a purchase that
    lasts longer, and never ended here."""
    assert billing_pool is not None
    with billing_pool.connection() as conn:  # one transaction
        for slug, ends in bots.items():
            known = conn.execute("select 1 from control.bots where slug = %s", [slug]).fetchone()
            if known is None or slug.endswith(BYBIT_SUFFIX):  # nobody subscribes to a strategy's Bybit row
                log.error("RevenueCat entitlement %s%s matches no bot in control.bots", RC_ENTITLEMENT, slug)
                continue
            conn.execute(
                "insert into control.entitlements as e (user_id, bot_slug, expires_at, source) "
                "values (%s, %s, %s, 'revenuecat') "
                "on conflict (user_id, bot_slug) do update set expires_at = excluded.expires_at, source = 'revenuecat' "
                "where e.source = 'revenuecat' or (e.expires_at is not null "
                "and (excluded.expires_at is null or excluded.expires_at > e.expires_at))",
                [user_id, slug, ends],
            )
        conn.execute(
            "update control.entitlements set expires_at = now() where user_id = %s and source = 'revenuecat' "
            "and (expires_at is null or expires_at > now()) and not (bot_slug = any(%s::text[]))",
            [user_id, list(bots)],
        )


def sync_subscriptions(user_id: str) -> None:
    # Asking RevenueCat creates a customer it doesn't have, so a late event would bring a deleted user back.
    if SUPABASE_SECRET_KEY and account_status(user_id) == "missing":
        log.info("RevenueCat event for a deleted account: skipped")
        return
    subscriber = revenuecat_customer(user_id)
    bots = paid_bots(subscriber, allow_sandbox=user_id in REVENUECAT_SANDBOX_USERS, now=datetime.now(timezone.utc))
    save_paid_bots(user_id, bots)
    with _entitlements_lock:  # the app polls /v1/me right after a purchase: don't answer from the cache
        _entitlements.pop(user_id, None)
    log.info("subscriptions of %s: %s", user_id, ", ".join(sorted(bots)) or "none")


@app.post("/v1/webhooks/revenuecat", include_in_schema=False)
def revenuecat_webhook(body: dict[str, Any], request: Request) -> dict:
    """Called by RevenueCat, never by the app. Anything but 200 makes RevenueCat send the event again (5 times over
    about 80 minutes)."""
    if not BILLING_ENABLED:
        raise HTTPException(503, "subscriptions are not configured on this server")
    sent = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not secrets.compare_digest(sent.encode(), REVENUECAT_WEBHOOK_TOKEN.encode()):
        raise HTTPException(401, "wrong webhook secret")
    event = body.get("event")
    if not isinstance(event, dict):
        raise HTTPException(422, "no event")
    log.info("RevenueCat event %s %s", event.get("type"), event.get("id"))
    if event.get("type") == "TEST":  # the dashboard's "send test event"
        return {"status": "ok"}
    # Bounded wait: a slow RevenueCat must not tie up every worker thread the app's own requests need.
    if not _billing_lock.acquire(timeout=5):
        raise HTTPException(503, "busy")
    try:
        for user_id in event_users(event):
            sync_subscriptions(user_id)
    finally:
        _billing_lock.release()
    return {"status": "ok"}


# ---------- account deletion ----------

def supabase_admin(method: Literal["GET", "DELETE"], user_id: str) -> requests.Response:
    """One user in Supabase Auth, with the secret key. Outages and its rate limit become 503."""
    headers = {"apikey": SUPABASE_SECRET_KEY}
    if SUPABASE_SECRET_KEY.startswith("eyJ"):  # legacy service_role key (a JWT); a new secret key is refused here
        headers["Authorization"] = f"Bearer {SUPABASE_SECRET_KEY}"
    try:
        r = requests.request(method, f"{SUPABASE_URL}/auth/v1/admin/users/{quote(user_id, safe='')}",
                             headers=headers, timeout=10)
    except requests.RequestException as err:
        log.warning("Supabase admin unreachable: %s", err)
        raise HTTPException(503, "sign-in service unavailable")
    if r.status_code == 429 or r.status_code >= 500:
        log.warning("Supabase admin answered %s: %s", r.status_code, r.text[:200])
        raise HTTPException(503, "sign-in service unavailable")
    return r


def user_not_found(r: requests.Response) -> bool:
    """Supabase says this user doesn't exist. Any other 404 (a wrong SUPABASE_URL) must not count as deleted."""
    if r.status_code != 404:
        return False
    try:
        body = r.json()
    except ValueError:
        return False
    return isinstance(body, dict) and "user_not_found" in (body.get("error_code"), body.get("code"))


def account_status(user_id: str) -> Literal["exists", "missing", "unknown"]:
    """`unknown`: Supabase refused the question (a wrong key). The webhook then carries on, so a configuration
    mistake never keeps a paying user locked out."""
    r = supabase_admin("GET", user_id)
    if r.status_code == 200:
        return "exists"
    if user_not_found(r):
        return "missing"
    log.error("Supabase admin refused the user lookup (%s): check SUPABASE_SECRET_KEY", r.status_code)
    return "unknown"


def delete_revenuecat_customer(user_id: str) -> None:
    """Removes the customer and their purchase history. Their App Store / Google Play subscription goes on: only the
    user can cancel it."""
    try:
        r = requests.delete(f"https://api.revenuecat.com/v1/subscribers/{quote(user_id, safe='')}",
                            headers={"Authorization": f"Bearer {REVENUECAT_SECRET_KEY}"}, timeout=10)
    except requests.RequestException as err:
        log.warning("RevenueCat unreachable: %s", err)
        raise HTTPException(503, "RevenueCat unavailable")
    if r.status_code not in (200, 204, 404):  # 404: never a customer, or deleted by an earlier try
        log.error("RevenueCat answered %s when deleting a customer: %s", r.status_code, r.text[:200])
        raise HTTPException(503, "RevenueCat unavailable")


def delete_subscriptions(user_id: str) -> None:
    """The user's rows here (also access given by hand) and the RevenueCat customer. One transaction: when RevenueCat
    fails the rows stay, and when the database refuses, RevenueCat isn't touched."""
    assert billing_pool is not None
    try:
        with billing_pool.connection() as conn:
            conn.execute("delete from control.entitlements where user_id = %s", [user_id])
            delete_revenuecat_customer(user_id)
    except psycopg.errors.InsufficientPrivilege:
        log.error("the billing role may not delete from control.entitlements: run bin/migrate")
        raise HTTPException(503, "account deletion is not configured on this server")


def delete_supabase_user(user_id: str) -> None:
    """Removes the account; Supabase ends all its sessions with it."""
    r = supabase_admin("DELETE", user_id)
    if r.status_code not in (200, 204) and not user_not_found(r):
        log.error("Supabase admin answered %s when deleting a user: %s", r.status_code, r.text[:200])
        raise HTTPException(503, "sign-in service unavailable")


@app.post("/v1/auth/account/delete", tags=["auth"], status_code=204, response_class=Response)
def delete_account(p: Caller) -> Response:
    """Deletes the signed-in user's account for good: the RevenueCat customer, the subscriptions stored here and the
    Supabase user, in that order. The account goes last, so after a 503 the user is still signed in and can try again;
    what is already gone counts as done. Also clears the web cookie. Store subscriptions are not cancelled. An access
    token issued before stays valid until it expires (free tier only)."""
    if p.kind != "user" or p.user_id is None:
        raise HTTPException(403, "the service token has no user")
    if not ACCOUNT_DELETION_ENABLED:
        raise HTTPException(503, "account deletion is not configured on this server")
    check_limit("delete-user", p.user_id, DELETE_PER_USER)
    # The webhook's lock: an event handled in between would write the rows again.
    if not _billing_lock.acquire(timeout=5):
        raise HTTPException(503, "busy")
    try:
        if account_status(p.user_id) == "unknown":  # the last step would fail: stop before deleting anything
            raise HTTPException(503, "sign-in service unavailable")
        delete_subscriptions(p.user_id)
        delete_supabase_user(p.user_id)
    finally:
        _billing_lock.release()
        with _entitlements_lock:
            _entitlements.pop(p.user_id, None)
    log.info("an account was deleted")
    resp = Response(status_code=204, headers=NO_STORE)
    clear_refresh_cookie(resp)
    return resp


# Helpers that answer for one bot's database. The routes at the end of this section call them for the
# original bot (original paths) or for the bot named in /v1/bots/{slug}/...

def trades_page(db: ConnectionPool, f: Filters, limit: int, offset: int, sort: Sort) -> dict:
    where, params = f.where()
    col = "close_date" if f.date_by == DateBy.closed else "open_date"
    direction = "desc" if sort == Sort.newest else "asc"
    with db.connection() as conn:
        total = conn.execute(f"select count(*) as n from trades{where}", params).fetchone()["n"]
        rows = conn.execute(
            f"select {TRADE_COLUMNS} from trades{where} "
            f"order by {col} {direction} nulls first, id {direction} limit %s offset %s",
            [*params, limit, offset],
        ).fetchall()
    prices = bybit_prices() if any(r["is_open"] for r in rows) else {}
    nxt = offset + len(rows)
    return {
        "data": [trade_json(r, prices) for r in rows],
        "pagination": {"limit": limit, "offset": offset, "total": total, "next_offset": nxt if nxt < total else None},
    }


def trades_summary(db: ConnectionPool, f: Filters) -> dict:
    where, params = f.where()
    with db.connection() as conn:
        s = conn.execute(
            f"""select
                  count(*)                                              as trades,
                  count(*) filter (where is_open)                       as active,
                  count(*) filter (where not is_open)                   as closed,
                  count(*) filter (where not is_open and close_profit_abs > 0)  as wins,
                  count(*) filter (where not is_open and close_profit_abs <= 0) as losses,
                  coalesce(sum(close_profit_abs) filter (where not is_open), 0) as profit_abs,
                  avg(close_profit) filter (where not is_open)          as avg_profit,
                  max(close_profit) filter (where not is_open)          as best_profit,
                  min(close_profit) filter (where not is_open)          as worst_profit
                from trades{where}""",
            params,
        ).fetchone()
    pct = lambda v: round(float(v) * 100, 2) if v is not None else None  # noqa: E731
    return {
        "trades": s["trades"],
        "active": s["active"],
        "closed": s["closed"],
        "wins": s["wins"],
        "losses": s["losses"],
        "win_rate_pct": round(s["wins"] / s["closed"] * 100, 2) if s["closed"] else None,
        "profit_abs": round(float(s["profit_abs"]), 4),
        "avg_profit_pct": pct(s["avg_profit"]),
        "best_profit_pct": pct(s["best_profit"]),
        "worst_profit_pct": pct(s["worst_profit"]),
        "filters": {
            "status": f.status.value,
            "from": iso(f.from_),
            "to": iso(f.to),
            "date_by": f.date_by.value,
            "pair": f.pair,
            "side": f.side.value if f.side else None,
        },
    }


ORDER_COLUMNS = """
  o.id, o.ft_trade_id, o.ft_order_side, o.order_type, o.status, o.side, o.price, o.average, o.amount,
  o.filled, o.cost, o.order_date, o.order_filled_date, o.ft_order_tag, o.ft_is_open, o.ft_price, o.ft_amount,
  o.stop_price
"""


def order_json(o: dict) -> dict:
    return {
        "id": o["id"],
        "purpose": o["ft_order_side"],  # "buy", "sell", or "stoploss" for the exchange stop order
        "side": o["side"],
        "type": o["order_type"],
        "status": o["status"],
        "price": num(o["price"]),
        "average": num(o["average"]),
        "amount": num(o["amount"]),
        "filled": num(o["filled"]),
        "cost": num(o["cost"], 4),
        "created_at": iso(o["order_date"]),
        "filled_at": iso(o["order_filled_date"]),
        "tag": o["ft_order_tag"],
    }


def trade_detail(db: ConnectionPool, trade_id: int) -> dict:
    with db.connection() as conn:
        r = conn.execute(f"select {TRADE_COLUMNS} from trades where id = %s", [trade_id]).fetchone()
        if r is None:
            raise HTTPException(404, "trade not found")
        orders = conn.execute(
            f"select {ORDER_COLUMNS} from orders o where o.ft_trade_id = %s order by o.order_date, o.id",
            [trade_id],
        ).fetchall()
    trade = trade_json(r, bybit_prices() if r["is_open"] else {})
    trade["orders"] = [order_json(o) for o in orders]
    return {"data": trade}


# ---------- orders ----------

class OrderStatus(str, Enum):
    open = "open"          # still on the exchange: pending entries, exits and stop losses
    filled = "filled"      # done; includes orders filled in part and then closed
    canceled = "canceled"  # canceled, expired or rejected without a fill
    all = "all"


class Purpose(str, Enum):
    buy = "buy"
    sell = "sell"
    stoploss = "stoploss"


CANCELED = ("canceled", "cancelled", "expired", "rejected")


class OrderFilters:
    def __init__(
        self,
        status: Annotated[OrderStatus, Query(description="open, filled, canceled or all")] = OrderStatus.all,
        purpose: Annotated[Purpose | None, Query(
            description="buy (entry or add), sell (exit or partial exit) or stoploss")] = None,
        trade_id: Annotated[int | None, Query(description="Only the orders of this trade")] = None,
        from_: Annotated[str | None, Query(
            alias="from", description="Created at or after. ISO date (2026-12-01) or datetime (2026-12-01T08:00:00Z)")] = None,
        to: Annotated[str | None, Query(
            description="Created before. A date includes that whole day; a datetime is exclusive")] = None,
        pair: Annotated[str | None, Query(
            max_length=40, description="Coin (BTC) or full pair (BTC/USDT:USDT), case-insensitive")] = None,
        side: Annotated[Side | None, Query(description="Side of the trade the order belongs to: long or short")] = None,
    ):
        self.status = status
        self.purpose = purpose
        self.trade_id = trade_id
        self.from_ = to_utc_naive(from_, "from", False) if from_ is not None else None
        self.to = to_utc_naive(to, "to", True) if to is not None else None
        if self.from_ and self.to and self.from_ >= self.to:
            raise HTTPException(422, "`from` must be before `to`")
        self.pair = pair.strip().upper() if pair else None
        self.side = side

    def where(self) -> tuple[str, list]:
        clauses, params = [], []
        if self.status == OrderStatus.open:
            clauses.append("o.ft_is_open")
        elif self.status == OrderStatus.filled:
            clauses.append("not o.ft_is_open and coalesce(o.filled, 0) > 0")
        elif self.status == OrderStatus.canceled:
            clauses.append("not o.ft_is_open and coalesce(o.filled, 0) = 0 and lower(o.status) = any(%s)")
            params.append(list(CANCELED))
        if self.purpose:
            clauses.append("o.ft_order_side = %s")
            params.append(self.purpose.value)
        if self.trade_id is not None:
            clauses.append("o.ft_trade_id = %s")
            params.append(self.trade_id)
        if self.from_:
            clauses.append("o.order_date >= %s")
            params.append(self.from_)
        if self.to:
            clauses.append("o.order_date < %s")
            params.append(self.to)
        if self.pair:
            if "/" in self.pair:
                clauses.append("upper(t.pair) = %s")
            else:
                clauses.append("upper(split_part(t.pair, '/', 1)) = %s")
            params.append(self.pair)
        if self.side:
            clauses.append("t.is_short" if self.side == Side.short else "not t.is_short")
        return (" where " + " and ".join(clauses)) if clauses else "", params


def order_with_trade(r: dict) -> dict:
    return {
        **order_json(r),
        "trade_id": r["ft_trade_id"],
        "pair": r["pair"],
        "trade_side": "short" if r["is_short"] else "long",
        "leverage": num(r["leverage"]) or 1.0,
    }


def orders_page(db: ConnectionPool, f: "OrderFilters | StrategyOrderFilters", limit: int, offset: int, sort: Sort,
                to_json: Callable[[dict], dict] = order_with_trade) -> dict:
    """Orders across all trades. Each carries its trade's id, pair, side and leverage."""
    where, params = f.where()
    direction = "desc" if sort == Sort.newest else "asc"
    source = "from orders o join trades t on t.id = o.ft_trade_id"
    with db.connection() as conn:
        total = conn.execute(f"select count(*) as n {source}{where}", params).fetchone()["n"]
        rows = conn.execute(
            f"select {ORDER_COLUMNS}, t.pair, t.is_short, t.leverage {source}{where} "
            f"order by o.order_date {direction} nulls first, o.id {direction} limit %s offset %s",
            [*params, limit, offset],
        ).fetchall()
    nxt = offset + len(rows)
    return {
        "data": [to_json(r) for r in rows],
        "pagination": {"limit": limit, "offset": offset, "total": total, "next_offset": nxt if nxt < total else None},
    }


# ---------- free tier ----------
# Without a subscription to a bot, a signed-in user sees one of its trades in FREE_EVERY: the ones whose id is
# divisible by it, with their orders. The same trade is always free, whatever the filter, sort or page, so
# re-filtering can't unlock more. The other rows keep only what the list needs to lay them out; the rest is null.

TRADE_KEPT_WHEN_LOCKED = ("id", "status", "opened_at", "closed_at")
# Not `purpose`: Freqtrade names a short's entry "sell", so it would give the direction away.
ORDER_KEPT_WHEN_LOCKED = ("id", "trade_id", "status", "created_at", "filled_at")


def is_free(trade_id: int) -> bool:
    return trade_id % FREE_EVERY == 0


def with_lock(item: dict, trade_id: int, full: bool, kept: tuple[str, ...]) -> dict:
    if full or is_free(trade_id):
        return {**item, "locked": False}
    return {**{k: (v if k in kept else None) for k, v in item.items()}, "locked": True}


def subscription_required() -> HTTPException:
    return HTTPException(403, "subscription_required")


def refuse_revealing_filters(full: bool, pair: str | None, side: Any, purpose: Any = None) -> None:
    """Pair, side and purpose filters would reveal what the locked rows hide (which coin, which direction)."""
    if not full and (pair or side or purpose):
        raise subscription_required()


# ---------- bots ----------
# One row per trading bot in control.bots (trading db, written by db/init/migrations). Each bot runs its own
# Freqtrade with its own database (`freqtrade_db`); the API reads it with the same read-only role.

BOT_SLUG = r"^[a-z][a-z0-9-]{1,30}$"
BYBIT_SUFFIX = "-bybit"  # slug of the row that trades a strategy on Bybit; control.bots checks it (migration 009)
# exit_note and trades_for are read this way because migrations 008 and 009 add them: before that they are null and the
# bot routes still work.
BOT_COLUMNS = ("slug, name, strategy, summary, description, risk_note, freqtrade_db, exchange, live, public, enabled, "
               "sort, to_jsonb(b) ->> 'exit_note' as exit_note, to_jsonb(b) ->> 'trades_for' as trades_for")
_registry: dict[str, dict] = {}
_registry_at = 0.0
_registry_lock = threading.Lock()


def registry() -> dict[str, dict]:
    """All bots by slug, in list order (sort, slug), cached for REGISTRY_TTL seconds. A row that trades a strategy on
    Bybit isn't in here by its own slug, so no route can serve or list it: it hangs on its strategy as `bybit`."""
    global _registry, _registry_at
    with _registry_lock:
        if _registry_at and time.monotonic() - _registry_at < REGISTRY_TTL:
            return _registry
        if trading_pool is None:
            raise HTTPException(503, "the bot registry is not configured on this server (TRADING_DSN)")
        try:
            with trading_pool.connection() as conn:
                rows = conn.execute(f"select {BOT_COLUMNS} from control.bots b order by sort, slug").fetchall()
        except psycopg.errors.UndefinedTable:
            raise HTTPException(503, "the bot registry does not exist yet; run bin/migrate on the server")
        bybit = {r["trades_for"]: r for r in rows if r["trades_for"]}
        _registry = {r["slug"]: {**r, "bybit": bybit.get(r["slug"])} for r in rows if not r["trades_for"]}
        _registry_at = time.monotonic()
        return _registry


@dataclass(frozen=True)
class BotAccess:
    slug: str
    db: ConnectionPool
    full: bool  # subscribed (or the service token): every row readable


def bot_access(p: Caller,
               slug: Annotated[str, PathParam(pattern=BOT_SLUG, description="Bot id from /v1/bots, e.g. momentum")],
               ) -> BotAccess:
    bot = registry().get(slug)
    if bot is None or not bot["public"]:
        raise HTTPException(404, "bot not found")
    return BotAccess(slug, bot_pool(bot["freqtrade_db"]), sees_everything(p, slug))


Bot = Annotated[BotAccess, Depends(bot_access)]


class DemoTradesRequest(BaseModel):
    show: bool


@app.post("/v1/me/strategies/{slug}/demo-trades", tags=["auth"], status_code=204, response_class=Response)
def show_demo_trades(bot: Bot, body: DemoTradesRequest, p: Caller) -> Response:
    """The user's "Show demo trades" switch for one strategy they subscribe to: whether the app shows its Trades tab
    while the owner trades it with demo money. It only saves the choice; trading isn't touched."""
    if p.kind != "user" or p.user_id is None:
        raise HTTPException(403, "the service token has no user")
    if billing_pool is None:
        raise HTTPException(503, "subscriptions are not configured on this server")
    check_limit("demo-trades", p.user_id, DEMO_TRADES_PER_USER)
    try:
        with billing_pool.connection() as conn:
            # Only ever an update: a row in this table is a subscription, so an insert would give one away.
            saved = conn.execute(
                "update control.entitlements set show_demo_trades = %s "
                "where user_id = %s and bot_slug = %s and (expires_at is null or expires_at > now())",
                [body.show, p.user_id, bot.slug],
            ).rowcount
    except psycopg.errors.UndefinedColumn:
        log.error("control.entitlements has no show_demo_trades: run bin/migrate")
        raise HTTPException(503, "not available yet; run bin/migrate on the server")
    if not saved:
        raise subscription_required()
    return Response(status_code=204, headers=NO_STORE)


_stats: dict[str, tuple[float, dict | None]] = {}


def bot_stats(bot: dict) -> dict | None:
    """Teaser numbers for the bot list: rates and counts only, no amounts. None if the bot's database
    can't answer (Freqtrade not started yet, database missing or down). Cached for STATS_TTL seconds,
    failures too, so one unreachable bot doesn't slow every list request."""
    cached = _stats.get(bot["slug"])
    if cached and time.monotonic() - cached[0] < STATS_TTL:
        return cached[1]
    stats = read_bot_stats(bot)
    _stats[bot["slug"]] = (time.monotonic(), stats)
    return stats


def read_bot_stats(bot: dict) -> dict | None:
    try:
        with bot_pool(bot["freqtrade_db"]).connection(timeout=5) as conn:
            s = conn.execute(
                """select count(*) filter (where not is_open)                          as closed,
                          count(*) filter (where not is_open and close_profit_abs > 0) as wins,
                          avg(close_profit) filter (where not is_open)                 as avg_profit,
                          count(*) filter (where is_open)                              as active,
                          min(open_date)                                               as first_trade_at
                   from trades""",
            ).fetchone()
    except psycopg.Error as err:
        log.warning("stats for bot %s unavailable: %s", bot["slug"], err)
        return None
    return {
        "closed_trades": s["closed"],
        "win_rate_pct": round(s["wins"] / s["closed"] * 100, 2) if s["closed"] else None,
        "avg_profit_pct": round(float(s["avg_profit"]) * 100, 2) if s["avg_profit"] is not None else None,
        "active_trades": s["active"],
        "first_trade_at": iso(s["first_trade_at"]),
    }


@app.get("/v1/bots", tags=["bots"], dependencies=[Auth])
def list_bots() -> dict:
    """Every listed bot with its strategy description and teaser numbers. `live` false means the bot trades
    with demo money (Freqtrade dry run). `stats` is null while the bot has no database to read."""
    return {
        "data": [
            {
                "slug": b["slug"],
                "name": b["name"],
                "strategy": b["strategy"],
                "summary": b["summary"],
                "description": b["description"],
                "risk_note": b["risk_note"],
                "exchange": b["exchange"],
                "live": b["live"],
                "stats": bot_stats(b),
            }
            for b in registry().values()
            if b["public"]
        ],
    }


# ---------- trade and order routes ----------
# /v1/bots/{slug}/... serve any listed bot. The original paths (/v1/trades*, /v1/orders) serve the original bot
# (nnfx), whose database is FREQTRADE_DSN's (`freqtrade`), and stay until every app build uses the per-bot paths.

Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0)]
TradeSort = Annotated[Sort, Query(description="By the `date_by` date; ties broken by id")]
OrderSort = Annotated[Sort, Query(description="By creation time; ties broken by id")]
TradeId = Annotated[int, PathParam(ge=1, le=2_147_483_647)]


@app.get("/v1/bots/{slug}/trades", tags=["bots"])
def list_bot_trades(bot: Bot, f: Annotated[Filters, Depends()], limit: Limit = 50, offset: Offset = 0,
                    sort: TradeSort = Sort.newest) -> dict:
    """One bot's trades, filtered and paginated. Every trade has `locked`: without a subscription to the bot, only
    trades whose id is divisible by 5 are readable; the others carry only id, status and dates. The `pair` and
    `side` filters need a subscription (403 `subscription_required`)."""
    refuse_revealing_filters(bot.full, f.pair, f.side)
    page = trades_page(bot.db, f, limit, offset, sort)
    page["data"] = [with_lock(t, t["id"], bot.full, TRADE_KEPT_WHEN_LOCKED) for t in page["data"]]
    return page


@app.get("/v1/bots/{slug}/trades/summary", tags=["bots"])
def bot_trades_summary(bot: Bot, f: Annotated[Filters, Depends()]) -> dict:
    """Counts and P&L of one bot's trades for the same filters as its list. Without a subscription: the whole
    history only (no `pair`, `side`, `from` or `to`: a narrow range would give away one locked trade's result) and
    counts and percentages only (`profit_abs` null)."""
    refuse_revealing_filters(bot.full, f.pair, f.side)
    if not bot.full and (f.from_ or f.to):
        raise subscription_required()
    summary = trades_summary(bot.db, f)
    if not bot.full:
        summary["profit_abs"] = None
    return summary


@app.get("/v1/bots/{slug}/trades/{trade_id}", tags=["bots"])
def get_bot_trade(bot: Bot, trade_id: TradeId) -> dict:
    """One trade of the bot, with its orders. A locked trade answers 403 `subscription_required`."""
    if not bot.full and not is_free(trade_id):
        raise subscription_required()
    detail = trade_detail(bot.db, trade_id)
    detail["data"]["locked"] = False
    for o in detail["data"]["orders"]:
        o["locked"] = False
    return detail


@app.get("/v1/bots/{slug}/orders", tags=["bots"])
def list_bot_orders(bot: Bot, f: Annotated[OrderFilters, Depends()], limit: Limit = 50, offset: Offset = 0,
                    sort: OrderSort = Sort.newest) -> dict:
    """One bot's orders across all its trades, filtered and paginated. Every order has `locked`: without a
    subscription, only the orders of free trades (id divisible by 5) are readable. The `pair`, `side` and
    `purpose` filters need a subscription (403 `subscription_required`)."""
    refuse_revealing_filters(bot.full, f.pair, f.side, f.purpose)
    page = orders_page(bot.db, f, limit, offset, sort)
    page["data"] = [with_lock(o, o["trade_id"], bot.full, ORDER_KEPT_WHEN_LOCKED) for o in page["data"]]
    return page


@app.get("/v1/trades", tags=["trades"], dependencies=[ServiceOnly])
def list_trades(f: Annotated[Filters, Depends()], limit: Limit = 50, offset: Offset = 0,
                sort: TradeSort = Sort.newest) -> dict:
    """The original bot's trades; same as /v1/bots/{slug}/trades for it."""
    return trades_page(pool, f, limit, offset, sort)


@app.get("/v1/trades/summary", tags=["trades"], dependencies=[ServiceOnly])
def first_bot_trades_summary(f: Annotated[Filters, Depends()]) -> dict:
    """The original bot's summary; same as /v1/bots/{slug}/trades/summary for it."""
    return trades_summary(pool, f)


@app.get("/v1/trades/{trade_id}", tags=["trades"], dependencies=[ServiceOnly])
def get_trade(trade_id: TradeId) -> dict:
    """One of the original bot's trades; same as /v1/bots/{slug}/trades/{trade_id} for it."""
    return trade_detail(pool, trade_id)


@app.get("/v1/orders", tags=["orders"], dependencies=[ServiceOnly])
def list_orders(f: Annotated[OrderFilters, Depends()], limit: Limit = 50, offset: Offset = 0,
                sort: OrderSort = Sort.newest) -> dict:
    """The original bot's orders; same as /v1/bots/{slug}/orders for it."""
    return orders_page(pool, f, limit, offset, sort)


# ---------- strategies ----------
# The app's Strategies tab. A strategy is a row of control.bots, a signal is one trade of its Freqtrade. A trade that
# sells a part stays one signal; its `updates` say what happened. No amounts in USDT: results are percentages.

# A signal exists once its entry order is filled, at least in part. Every query on signals reads from here, so the
# list, its total and the statistics count the same ones.
SIGNALS = """trades t where exists (
  select 1 from orders o where o.ft_trade_id = t.id and o.filled > 0
    and o.ft_order_side = case when t.is_short then 'sell' else 'buy' end)"""
SIGNAL_COLUMNS = """
  id, pair, base_currency, is_open, is_short, leverage, open_date, close_date, open_rate, close_rate, amount,
  max_stake_amount, stop_loss, close_profit, realized_profit, exit_reason, price_precision
"""
# Freqtrade's exit reasons and the strategies' own exit tags, in the words the app translates. Anything else is `other`.
CLOSE_REASONS = {
    # emergency_exit: the price was already past the stop when Freqtrade placed the stop order
    **dict.fromkeys(("stop_loss", "trailing_stop_loss", "stoploss_on_exchange", "emergency_exit"), "stop_loss"),
    # roi: the target of TradelineNNFXQuick; day_target and the other two old tags: the first strategy, 2026-12-08
    **dict.fromkeys(("target", "roi", "nnfx_tp1", "partial_exit", "day_target"), "target"),
    **dict.fromkeys(("nnfx_exit", "rank_exit", "exit_signal", "custom_exit", "exit_before_event", "swing_trend_end"),
                    "strategy_exit"),
    **dict.fromkeys(("time_limit", "day_time_limit"), "time_limit"),
    "force_exit": "manual",
}
PERIODS = 12  # weeks or months in the statistics


class SignalStatus(str, Enum):
    open = "open"
    closed = "closed"
    all = "all"


class Period(str, Enum):
    week = "week"
    month = "month"


def pct(ratio: Any) -> float | None:  # 0.015 -> 1.5
    return None if ratio is None else round(float(ratio) * 100, 2) + 0.0  # + 0.0: a tiny loss is 0.0, not -0.0


def fill_price(o: dict) -> float | None:
    return num(o["average"] or o["price"] or o["ft_price"])


def position_size(r: dict, orders: list[dict]) -> float:
    """Amount bought (or sold short) at entry. Freqtrade's own `amount` shrinks when a part is sold."""
    entry_side = "sell" if r["is_short"] else "buy"
    return sum(float(o["filled"] or 0) for o in orders if o["ft_order_side"] == entry_side)


def signal_updates(r: dict, orders: list[dict]) -> list[dict]:
    """What happened to a signal, newest first. `orders` are the trade's, oldest first."""
    entry_side = "sell" if r["is_short"] else "buy"
    filled_at = lambda o: o["order_filled_date"] or o["order_date"]  # noqa: E731
    events: list[tuple[datetime, str, float | None, float | None]] = []  # time, type, price, share sold

    entry = next((o for o in orders if o["ft_order_side"] == entry_side and o["filled"]), None)
    if entry:
        events.append((filled_at(entry), "opened", fill_price(entry), None))

    # Parts sold at the target. The order that closed the trade is `closed`, not a part.
    size = position_size(r, orders)
    exits = sorted((o for o in orders if o["ft_order_side"] != entry_side and o["filled"] and not o["ft_is_open"]),
                   key=filled_at)
    for o in exits if r["is_open"] else exits[:-1]:
        if CLOSE_REASONS.get(o["ft_order_tag"]) == "target":
            events.append((filled_at(o), "take_profit", fill_price(o), round(float(o["filled"]) / size * 100, 1)))

    # Real moves of the stop. Freqtrade also places the same stop again (after a partial sale or a canceled exit), and
    # rounding can shift a fixed stop by one price step. ft_price is the stop Freqtrade asked for, in case the exchange
    # didn't return its own; `price` can be the fill of a stop that was hit, so it comes last.
    step = 1.5 * float(r["price_precision"] or 0)
    stops: list[tuple[datetime, float]] = []
    for o in orders:
        price = num(o["stop_price"] or o["ft_price"] or o["price"]) if o["ft_order_side"] == "stoploss" else None
        if price and (not stops or abs(price - stops[-1][1]) > max(step, price * 1e-6)):
            stops.append((o["order_date"], price))
    last_of_day = {at.date(): (at, price) for at, price in stops[1:]}  # the first stop isn't a move
    events += [(at, "stop_moved", price, None) for at, price in last_of_day.values()]

    if not r["is_open"] and r["close_date"]:
        events.append((r["close_date"], "closed", num(r["close_rate"]), None))
    events.sort(key=lambda e: e[0])
    return [{"type": kind, "at": iso(at), "price": price, "share_pct": share}
            for at, kind, price, share in reversed(events)]


def open_result_pct(r: dict, orders: list[dict], current: float | None) -> float | None:
    """An open signal so far, in percent of its whole stake: the profit already taken by a partial sale (after fees)
    plus the rest at the current price (before fees). Null without a price."""
    open_rate, amount = num(r["open_rate"]), num(r["amount"])
    # stake_amount shrinks with a partial sale, max_stake_amount doesn't. Old rows can lack it.
    stake = num(r["max_stake_amount"]) or position_size(r, orders) * (open_rate or 0) / (num(r["leverage"]) or 1.0)
    if current is None or not open_rate or not amount or not stake:
        return None
    diff = (current - open_rate) * amount
    return pct(((num(r["realized_profit"]) or 0.0) + (-diff if r["is_short"] else diff)) / stake)


def signal_json(r: dict, orders: list[dict], saved: dict[str, str], prices: dict[str, float]) -> dict:
    """`saved` holds what the strategy stored on the trade (TradelineBase._save_take_profits)."""
    is_open = r["is_open"]
    current = prices.get(symbol(r["pair"])) if is_open else None
    take_profit = num(saved.get("take_profit"))
    return {
        "id": r["id"],
        "status": "open" if is_open else "closed",
        "pair": r["pair"],
        "coin": r["base_currency"] or r["pair"].partition("/")[0],
        "side": "short" if r["is_short"] else "long",
        "leverage": num(r["leverage"]) or 1.0,
        "opened_at": iso(r["open_date"]),
        "closed_at": None if is_open else iso(r["close_date"]),
        "entry_price": num(r["open_rate"]),
        "stop_loss": num(r["stop_loss"]) or None,
        "take_profit": take_profit,
        "take_profit_share_pct": num(saved.get("take_profit_share")) if take_profit is not None else None,
        "current_price": current,
        "close_price": None if is_open else num(r["close_rate"]),
        # After a partial sale Freqtrade fills exit_reason, close_rate and close_profit of a trade that is still open.
        "result_pct": open_result_pct(r, orders, current) if is_open else pct(r["close_profit"]),
        "close_reason": None if is_open else CLOSE_REASONS.get(r["exit_reason"], "other"),
        "updates": signal_updates(r, orders),
    }


def signals_page(db: ConnectionPool, status: SignalStatus, side: Side | None, limit: int, offset: int,
                 sort: Sort) -> dict:
    where = {SignalStatus.open: " and is_open", SignalStatus.closed: " and not is_open"}.get(status, "")
    if side:
        where += " and is_short" if side == Side.short else " and not is_short"
    col = "close_date" if status == SignalStatus.closed else "open_date"
    direction = "desc" if sort == Sort.newest else "asc"
    with db.connection() as conn:
        total = conn.execute(f"select count(*) as n from {SIGNALS}{where}").fetchone()["n"]
        rows = conn.execute(
            f"select {SIGNAL_COLUMNS} from {SIGNALS}{where} "
            f"order by {col} {direction} nulls first, id {direction} limit %s offset %s",
            [limit, offset],
        ).fetchall()
        ids = [r["id"] for r in rows]
        orders: dict[int, list[dict]] = {i: [] for i in ids}
        for o in conn.execute(
            "select ft_trade_id, ft_order_side, ft_order_tag, ft_is_open, ft_price, price, average, stop_price, "
            "filled, order_date, order_filled_date from orders where ft_trade_id = any(%s) order by order_date, id",
            [ids],
        ):
            orders[o["ft_trade_id"]].append(o)
        saved: dict[int, dict[str, str]] = {i: {} for i in ids}
        for c in conn.execute(
            "select ft_trade_id, cd_key, cd_value from trade_custom_data "
            "where ft_trade_id = any(%s) and cd_key in ('take_profit', 'take_profit_share')",
            [ids],
        ):
            saved[c["ft_trade_id"]][c["cd_key"]] = c["cd_value"]
    prices = bybit_prices() if any(r["is_open"] for r in rows) else {}
    nxt = offset + len(rows)
    return {
        "data": [signal_json(r, orders[r["id"]], saved[r["id"]], prices) for r in rows],
        "pagination": {"limit": limit, "offset": offset, "total": total, "next_offset": nxt if nxt < total else None},
    }


def lock_signal(signal: dict, full: bool) -> dict:
    signal = with_lock(signal, signal["id"], full, TRADE_KEPT_WHEN_LOCKED)
    return {**signal, "updates": []} if signal["locked"] else signal


_history: dict[str, tuple[float, list[dict] | None]] = {}


def signal_history(key: str, db: ConnectionPool) -> list[dict]:
    """Every signal of a strategy, with only what the numbers below need. Cached under `key` for STATS_TTL seconds, for the
    list and the statistics alike, so they agree. `key` is the strategy's slug, or the database of its Bybit trades."""
    at, rows = _history.get(key, (0.0, None))
    if rows is not None and time.monotonic() - at < STATS_TTL:
        return rows
    try:
        with db.connection(timeout=5) as conn:
            rows = conn.execute(
                f"select is_open, open_date, close_date, close_profit, close_profit_abs from {SIGNALS}").fetchall()
    except psycopg.Error:
        _history[key] = (time.monotonic(), None)
        raise
    _history[key] = (time.monotonic(), rows)
    return rows


def signal_totals(rows: list[dict]) -> dict:
    closed = [r for r in rows if not r["is_open"]]
    wins = sum(1 for r in closed if (r["close_profit_abs"] or 0) > 0)
    results = [float(r["close_profit"]) for r in closed if r["close_profit"] is not None]
    return {
        "open": len(rows) - len(closed),
        "closed": len(closed),
        "wins": wins,
        "losses": len(closed) - wins,
        "win_rate_pct": round(wins / len(closed) * 100, 2) if closed else None,
        "avg_result_pct": pct(sum(results) / len(results)) if results else None,
        "best_result_pct": pct(max(results, default=None)),
        "worst_result_pct": pct(min(results, default=None)),
        "first_signal_at": iso(min((r["open_date"] for r in rows), default=None)),
    }


def strategy_stats(bot: dict) -> dict | None:
    """Teaser numbers for the strategy list. None if the strategy's database can't answer; that is remembered for
    STATS_TTL seconds too, so one unreachable database doesn't slow every list request."""
    at, rows = _history.get(bot["slug"], (None, None))
    if at is not None and rows is None and time.monotonic() - at < STATS_TTL:
        return None
    try:
        t = signal_totals(signal_history(bot["slug"], bot_pool(bot["freqtrade_db"])))
    except psycopg.Error as err:
        log.warning("stats for strategy %s unavailable: %s", bot["slug"], err)
        return None
    return {
        "open_signals": t["open"],
        "closed_signals": t["closed"],
        "win_rate_pct": t["win_rate_pct"],
        "avg_result_pct": t["avg_result_pct"],
        "first_signal_at": t["first_signal_at"],
    }


def period_starts(period: Period, today: date) -> list[date]:
    """First days of the last PERIODS weeks (from Monday) or months, oldest first; the last one contains `today`."""
    if period == Period.week:
        monday = today - timedelta(days=today.weekday())
        return [monday - timedelta(weeks=n) for n in reversed(range(PERIODS))]
    month = today.year * 12 + today.month - 1  # months since year 0
    return [date((month - n) // 12, (month - n) % 12 + 1, 1) for n in reversed(range(PERIODS))]


def statistics_json(rows: list[dict], capital: float, period: Period, now: datetime) -> dict:
    """Totals and the last PERIODS weeks or months (UTC). A signal counts where it closed. A period's result is the
    profit of its signals in percent of the account when it started: the capital plus all profit closed before."""
    closed = [r for r in rows if not r["is_open"] and r["close_date"]]
    profit = lambda some: sum(float(r["close_profit_abs"] or 0) for r in some)  # noqa: E731
    starts = period_starts(period, now.astimezone(timezone.utc).date())
    account = capital + profit(r for r in closed if r["close_date"].date() < starts[0])
    periods = []
    for start, end in zip(starts, [*starts[1:], date.max]):
        group = [r for r in closed if start <= r["close_date"].date() < end]
        totals, gained = signal_totals(group), profit(group)
        periods.append({
            "start": start.isoformat(),
            "closed": totals["closed"],
            "wins": totals["wins"],
            "losses": totals["losses"],
            "win_rate_pct": totals["win_rate_pct"],
            "result_pct": pct(gained / account) if group and account > 0 else None,
        })
        account += gained
    return {
        "period": period.value,
        "totals": {**signal_totals(rows), "result_pct": pct(profit(closed) / capital)},
        "periods": periods,
    }


def starting_capital(slug: str) -> float:
    """The account a strategy started with, from its kill-switch row."""
    assert trading_pool is not None  # registry() has answered, so it is there
    with trading_pool.connection() as conn:
        row = conn.execute("select capital_usdt from control.bot_state where bot = %s", [slug]).fetchone()
    if row is None or row["capital_usdt"] <= 0:
        raise HTTPException(503, "this strategy has no starting capital yet; run bin/migrate on the server")
    return float(row["capital_usdt"])


def trading(bot: dict) -> Literal["off", "demo", "real"]:
    """Whether the owner also trades this strategy on Bybit, from the row that `bin/bybit` switches."""
    row = bot.get("bybit")
    if not row or not row["enabled"]:
        return "off"
    return "real" if row["live"] else "demo"


@app.get("/v1/strategies", tags=["strategies"], dependencies=[Auth])
def list_strategies() -> dict:
    """Every listed strategy with its texts and teaser numbers. `trading` says whether the owner also trades it on Bybit:
    off, demo or real. `live` false means its signals are simulated. `stats` is null while its database can't answer."""
    return {
        "data": [
            {
                "slug": b["slug"],
                "name": b["name"],
                "trading": trading(b),
                "summary": b["summary"],
                "description": b["description"],
                "exit_note": b["exit_note"],
                "risk_note": b["risk_note"],
                "live": b["live"],
                "stats": strategy_stats(b),
            }
            for b in registry().values()
            if b["public"]
        ],
    }


@app.get("/v1/strategies/{slug}/signals", tags=["strategies"])
def list_signals(
    bot: Bot,
    status: Annotated[SignalStatus, Query(description="open, closed or all")] = SignalStatus.all,
    side: Annotated[Side | None, Query(description="long or short; needs a subscription")] = None,
    limit: Limit = 50,
    offset: Offset = 0,
    sort: Annotated[Sort, Query(description="By closing time with status=closed, else by opening time")] = Sort.newest,
) -> dict:
    """One strategy's signals, filtered and paginated. `result_pct` is the whole signal, including a part already sold.
    Every signal has `locked`: without a subscription, only signals whose id is divisible by 5 are readable; the others
    carry only id, status and dates, and the `side` filter answers 403 `subscription_required`."""
    refuse_revealing_filters(bot.full, None, side)
    page = signals_page(bot.db, status, side, limit, offset, sort)
    page["data"] = [lock_signal(s, bot.full) for s in page["data"]]
    return page


@app.get("/v1/strategies/{slug}/statistics", tags=["strategies"])
def strategy_statistics(
    bot: Bot,
    period: Annotated[Period, Query(description="week (from Monday) or month, in UTC")] = Period.week,
) -> dict:
    """Closed signals in numbers: totals, and the last 12 weeks or months. The same for every signed-in user, because
    it names no coin and no signal. A period without a closed signal has `closed` 0 and null percentages."""
    capital = starting_capital(bot.slug)
    return {"data": statistics_json(signal_history(bot.slug, bot.db), capital, period, datetime.now(timezone.utc))}


# ---------- a strategy's trades on Bybit ----------
# Off by default. While `bin/bybit` has it on, a second Freqtrade trades the strategy on the owner's Bybit account. These
# routes read that Freqtrade's database; signals and statistics never do. No amounts, quantities or balance in any answer:
# they would tell every user how much money the owner has.

def bybit_access(bot: Bot) -> BotAccess:
    """The Bybit row of the strategy named in the path. `full` follows the strategy's subscription. It goes by its
    database's name: demo and real trades are in different databases, so their cached numbers never mix."""
    strategy = registry().get(bot.slug, {})
    if trading(strategy) == "off":
        raise HTTPException(404, "trading_off")
    db = strategy["bybit"]["freqtrade_db"]
    return BotAccess(db, bot_pool(db), bot.full)


BybitBot = Annotated[BotAccess, Depends(bybit_access)]


class StrategyPurpose(str, Enum):
    entry = "entry"
    exit = "exit"
    stop_loss = "stop_loss"


ENTRY_SIDE = "case when t.is_short then 'sell' else 'buy' end"  # Freqtrade names an order after its side


class StrategyOrderFilters:
    def __init__(
        self,
        status: Annotated[OrderStatus, Query(description="open, filled, canceled or all")] = OrderStatus.all,
        purpose: Annotated[StrategyPurpose | None, Query(
            description="entry, exit or stop_loss; needs a subscription")] = None,
        side: Annotated[Side | None, Query(description="The trade's side: long or short; needs a subscription")] = None,
    ):
        self.status, self.purpose, self.side = status, purpose, side

    def where(self) -> tuple[str, list]:
        """The same three states and purposes as strategy_order_json: every order has exactly one of each."""
        clauses = {
            OrderStatus.open: ["o.ft_is_open"],
            OrderStatus.filled: ["not o.ft_is_open", "coalesce(o.filled, 0) > 0"],
            OrderStatus.canceled: ["not o.ft_is_open", "coalesce(o.filled, 0) = 0"],
        }.get(self.status, [])
        if self.purpose:
            clauses.append({
                StrategyPurpose.entry: f"o.ft_order_side = {ENTRY_SIDE}",
                StrategyPurpose.exit: f"o.ft_order_side not in ('stoploss', {ENTRY_SIDE})",
                StrategyPurpose.stop_loss: "o.ft_order_side = 'stoploss'",
            }[self.purpose])
        if self.side:
            clauses.append("t.is_short" if self.side == Side.short else "not t.is_short")
        return (" where " + " and ".join(clauses)) if clauses else "", []


def strategy_order_json(r: dict) -> dict:
    entry_side, exit_side = ("sell", "buy") if r["is_short"] else ("buy", "sell")
    stop = r["ft_order_side"] == "stoploss"
    filled, amount = num(r["filled"]) or 0.0, num(r["amount"] or r["ft_amount"])
    return {
        "id": r["id"],
        "trade_id": r["ft_trade_id"],
        "status": "open" if r["ft_is_open"] else "filled" if filled else "canceled",
        "purpose": "stop_loss" if stop else "entry" if r["ft_order_side"] == entry_side else "exit",
        "type": r["order_type"] or "unknown",
        "order_side": exit_side if stop else r["ft_order_side"],
        "pair": r["pair"],
        "coin": r["pair"].partition("/")[0],
        "side": "short" if r["is_short"] else "long",
        "leverage": num(r["leverage"]) or 1.0,
        # A stop loss: its trigger, as in signal_updates. Freqtrade's own ft_price when Bybit returned none.
        "price": num((r["stop_price"] or r["ft_price"] or r["price"]) if stop else (r["price"] or r["ft_price"])),
        "average_price": num(r["average"]),
        "filled_pct": min(round(filled / amount * 100, 1), 100.0) if amount else 0.0,
        "created_at": iso(r["order_date"]),
        "filled_at": iso(r["order_filled_date"]),
    }


@app.get("/v1/strategies/{slug}/trades", tags=["strategies"])
def list_strategy_trades(
    bot: BybitBot,
    status: Annotated[SignalStatus, Query(description="open, closed or all")] = SignalStatus.all,
    side: Annotated[Side | None, Query(description="long or short; needs a subscription")] = None,
    limit: Limit = 50,
    offset: Offset = 0,
    sort: Annotated[Sort, Query(description="By closing time with status=closed, else by opening time")] = Sort.newest,
) -> dict:
    """The strategy's trades on Bybit, with the fields, filters and locks of its signals. Ids and prices are the trades'
    own: they don't match the signals'. 404 `trading_off` while the strategy isn't traded on Bybit."""
    return list_signals(bot, status, side, limit, offset, sort)


@app.get("/v1/strategies/{slug}/trades/summary", tags=["strategies"])
def strategy_trades_summary(bot: BybitBot) -> dict:
    """All its trades on Bybit in numbers, the same for every signed-in user. 404 `trading_off` while it is off."""
    totals = signal_totals(signal_history(bot.slug, bot.db))
    totals["first_trade_at"] = totals.pop("first_signal_at")
    return {"data": totals}


@app.get("/v1/strategies/{slug}/orders", tags=["strategies"])
def list_strategy_orders(bot: BybitBot, f: Annotated[StrategyOrderFilters, Depends()], limit: Limit = 50,
                         offset: Offset = 0, sort: OrderSort = Sort.newest) -> dict:
    """The orders of its trades on Bybit. `filled_pct` is the filled part of the order; there is no amount. Without a
    subscription only the orders of free trades (id divisible by 5) are readable, and the `side` and `purpose` filters
    answer 403 `subscription_required`. 404 `trading_off` while the strategy isn't traded on Bybit."""
    refuse_revealing_filters(bot.full, None, f.side, f.purpose)
    page = orders_page(bot.db, f, limit, offset, sort, strategy_order_json)
    page["data"] = [with_lock(o, o["trade_id"], bot.full, ORDER_KEPT_WHEN_LOCKED) for o in page["data"]]
    return page


# ---------- guides ----------
# One Markdown file per guide in GUIDES_DIR, named <slug>.md, starting with a front matter block:
#   ---
#   title: The Bitcoin halving cycle: four stages explained
#   topic: bitcoin            (free text; the app groups guides by it)
#   level: beginner           (beginner | intermediate | advanced)
#   summary: One or two sentences for the list.
#   updated: 2026-12-15
#   featured: true            (optional)
#   order: 10                 (optional; lower comes first)
#   ---
# Files are read on every request, so a new or edited guide is live as soon as it is on the server.

SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}$")
WORDS_PER_MINUTE = 200


def read_guide(path: Path) -> dict | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as err:
        log.warning("guide %s unreadable: %s", path.name, err)
        return None
    meta: dict[str, str] = {}
    body = text
    if text.startswith("---"):
        head, sep, rest = text[3:].partition("\n---")
        if sep:
            body = rest.lstrip("-").lstrip("\n")
            for line in head.splitlines():
                key, colon, value = line.partition(":")
                if colon and key.strip():
                    meta[key.strip().lower()] = value.strip().strip('"')
    if not meta.get("title"):
        log.warning("guide %s has no title; skipped", path.name)
        return None
    try:
        order = int(meta.get("order", "1000"))
    except ValueError:
        order = 1000
    return {
        "slug": path.stem,
        "title": meta["title"],
        "topic": meta.get("topic") or None,
        "level": (meta.get("level") or "").lower() or None,
        "summary": meta.get("summary") or None,
        "updated_at": meta.get("updated") or None,
        "featured": meta.get("featured", "").lower() in ("true", "yes", "1"),
        "order": order,
        "read_minutes": max(1, round(len(body.split()) / WORDS_PER_MINUTE)),
        "body_markdown": body.strip() + "\n",
    }


def all_guides() -> list[dict]:
    if not GUIDES_DIR.is_dir():
        return []
    guides = [g for p in GUIDES_DIR.glob("*.md") if SLUG.match(p.stem) and (g := read_guide(p))]
    guides.sort(key=lambda g: (not g["featured"], g["order"], g["title"].lower()))
    return guides


def guide_summary(g: dict) -> dict:
    return {k: v for k, v in g.items() if k not in ("body_markdown", "order")}


@app.get("/v1/guides", tags=["guides"], dependencies=[Auth])
def list_guides(
    topic: Annotated[str | None, Query(max_length=40, description="Only this topic, case-insensitive")] = None,
    q: Annotated[str | None, Query(max_length=80, description="Search in title and summary")] = None,
) -> dict:
    """All guides, featured first, without their text. Topics lists every topic for filter chips."""
    guides = all_guides()
    topics = sorted({g["topic"] for g in guides if g["topic"]}, key=str.lower)
    if topic:
        guides = [g for g in guides if (g["topic"] or "").lower() == topic.strip().lower()]
    if q:
        needle = q.strip().lower()
        guides = [g for g in guides if needle in g["title"].lower() or needle in (g["summary"] or "").lower()]
    return {"data": [guide_summary(g) for g in guides], "topics": topics}


@app.get("/v1/guides/{slug}", tags=["guides"], dependencies=[Auth])
def get_guide(slug: str) -> dict:
    if not SLUG.match(slug):
        raise HTTPException(404, "guide not found")
    path = GUIDES_DIR / f"{slug}.md"
    g = read_guide(path) if path.is_file() else None
    if g is None:
        raise HTTPException(404, "guide not found")
    data = guide_summary(g)
    data["body_markdown"] = g["body_markdown"]
    return {"data": data}


# ---------- news ----------
# The `news` service writes stories (one per event, grouped across sources), their source articles
# (`news.items`) and the economic calendar with its no-entry blackouts. The analyst marks a duplicate
# story with `merged_into`: lists leave duplicates out, and a story's detail adds their articles and
# sources. These routes need no token: market news is free in the app.

class NewsCategory(str, Enum):
    crypto = "crypto"
    economy = "economy"
    geopolitics = "geopolitics"
    us_politics = "us_politics"


MAX_EVENT_DAYS = 31
MAX_STORY_ITEMS = 50
BIGINT_MAX = 9_223_372_036_854_775_807

# The summary is the first non-empty summary among the story's own articles, earliest published first.
STORY_COLUMNS = """
  s.id, s.title, s.category, s.first_seen_at, s.updated_at, s.sources, s.urgency, s.impact, s.assets,
  s.merged_into,
  (select i.summary from news.items i
    where i.story_id = s.id and coalesce(i.summary, '') <> ''
    order by i.published_at nulls last, i.id limit 1) as summary
"""


def news_db() -> ConnectionPool:
    if trading_pool is None:
        raise HTTPException(503, "news is not configured on this server (TRADING_DSN)")
    return trading_pool


def story_json(r: dict) -> dict:
    return {
        "id": r["id"],
        "title": r["title"],
        "category": r["category"],
        "first_seen_at": iso(r["first_seen_at"]),
        "updated_at": iso(r["updated_at"]),
        "sources": list(r["sources"] or []),
        "urgency": r["urgency"],
        "impact": r["impact"],  # 1-5 from the analyst; null until analysed
        "assets": list(r["assets"] or []),
        "summary": r["summary"],
    }


def blackout_json(label: str, starts_at, ends_at, event_title: str | None, event_release_at) -> dict:
    return {
        "label": label,
        "starts_at": iso(starts_at),
        "ends_at": iso(ends_at),
        "event_title": event_title,
        "event_release_at": iso(event_release_at),
    }


@app.get("/v1/news/stories", tags=["news"])
def list_stories(
    category: Annotated[NewsCategory | None, Query(
        description="crypto, economy, geopolitics or us_politics; omitted = all")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """Market stories, newest first (by when the first source reported them). Duplicates are left out."""
    where, params = " where s.merged_into is null", []
    if category:
        where += " and s.category = %s"
        params.append(category.value)
    with news_db().connection() as conn:
        total = conn.execute(f"select count(*) as n from news.stories s{where}", params).fetchone()["n"]
        rows = conn.execute(
            f"select {STORY_COLUMNS} from news.stories s{where} "
            "order by s.first_seen_at desc, s.id desc limit %s offset %s",
            [*params, limit, offset],
        ).fetchall()
    nxt = offset + len(rows)
    return {
        "data": [story_json(r) for r in rows],
        "pagination": {"limit": limit, "offset": offset, "total": total, "next_offset": nxt if nxt < total else None},
    }


@app.get("/v1/news/stories/{story_id}", tags=["news"])
def get_story(story_id: Annotated[int, PathParam(ge=1, le=BIGINT_MAX)]) -> dict:
    """One story with its source articles, newest first, including those of duplicates merged into it.
    The id of a duplicate returns the story it was merged into."""
    with news_db().connection() as conn:
        r = None
        for _ in range(5):  # follow merged_into; duplicates point at the story that lists show
            r = conn.execute(f"select {STORY_COLUMNS} from news.stories s where s.id = %s", [story_id]).fetchone()
            if r is None:
                raise HTTPException(404, "story not found")
            if r["merged_into"] is None:
                break
            story_id = r["merged_into"]
        dups = conn.execute("select id, sources from news.stories where merged_into = %s", [story_id]).fetchall()
        items = conn.execute(
            "select id, source, title, summary, url, published_at from news.items where story_id = any(%s) "
            "order by published_at desc nulls last, id desc limit %s",
            [[story_id, *(d["id"] for d in dups)], MAX_STORY_ITEMS],
        ).fetchall()
    data = story_json(r)
    for d in dups:
        data["sources"] += [s for s in d["sources"] or [] if s not in data["sources"]]
    data["items"] = [
        {
            "id": i["id"],
            "source": i["source"],
            "title": i["title"],
            "summary": i["summary"],
            "url": i["url"],
            "published_at": iso(i["published_at"]),
        }
        for i in items
    ]
    return {"data": data}


@app.get("/v1/news/events", tags=["news"])
def list_events(
    from_: Annotated[str, Query(alias="from", description="First UTC day, inclusive. ISO date (2026-12-17)")],
    to: Annotated[str, Query(description=f"Last UTC day, inclusive. ISO date (2026-12-24); at most {MAX_EVENT_DAYS} days")],
) -> dict:
    """Economic calendar releases in a range of UTC days, earliest first, each with its no-entry blackout
    if it has one. `active_blackout` is the blackout in force right now, whatever the range."""
    start = to_utc_naive(from_, "from", False)
    end = to_utc_naive(to, "to", True)
    if start >= end:
        raise HTTPException(422, "`from` must be before `to`")
    if end - start > timedelta(days=MAX_EVENT_DAYS):
        raise HTTPException(422, f"the range is limited to {MAX_EVENT_DAYS} days")
    with news_db().connection() as conn:
        rows = conn.execute(
            "select e.id, e.title, e.country, e.impact, e.release_at, e.forecast, e.previous, e.actual, "
            "       b.label, b.starts_at, b.ends_at "
            "from news.events e left join news.blackouts b on b.event_id = e.id "
            "where e.release_at >= %s and e.release_at < %s order by e.release_at, e.id",
            [start, end],
        ).fetchall()
        active = conn.execute(
            "select b.label, b.starts_at, b.ends_at, e.title, e.release_at "
            "from news.blackouts b left join news.events e on e.id = b.event_id "
            "where b.starts_at <= now() and now() < b.ends_at order by b.ends_at desc limit 1",
        ).fetchone()
    return {
        "data": [
            {
                "id": r["id"],
                "title": r["title"],
                "country": r["country"],
                "impact": (r["impact"] or "").lower() or None,  # high | medium | low
                "release_at": iso(r["release_at"]),
                "forecast": r["forecast"],
                "previous": r["previous"],
                "actual": r["actual"],
                "blackout": blackout_json(r["label"], r["starts_at"], r["ends_at"], r["title"], r["release_at"])
                if r["label"] is not None else None,
            }
            for r in rows
        ],
        "active_blackout": blackout_json(
            active["label"], active["starts_at"], active["ends_at"], active["title"], active["release_at"],
        ) if active else None,
    }
