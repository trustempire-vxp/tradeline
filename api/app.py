"""
Tradeline API: read-only JSON over HTTP for the mobile/web app.

Reads each bot's Freqtrade `trades` and `orders` tables (one database per bot, listed in
control.bots), the news collector's tables and the bot registry (database `trading`) with the read-only
`reporter` role. It cannot place, change or close a trade. Every route except /v1/health and
/v1/news/* needs `Authorization: Bearer <API_TOKEN>`.

Routes (interactive docs at /docs, schema at /openapi.json for client generation):
  GET /v1/health                  no auth; 200 when the database answers
  GET /v1/bots                    the trading bots: strategy, description, live or demo, teaser numbers
  GET /v1/bots/{slug}/trades              one bot's trades, filtered and paginated
  GET /v1/bots/{slug}/trades/summary      counts and P&L for the same filters
  GET /v1/bots/{slug}/trades/{id}         one trade with its orders
  GET /v1/bots/{slug}/orders              the bot's orders across all its trades, filtered and paginated
  GET /v1/guides                  educational guides (Markdown files in guides/), without their text
  GET /v1/guides/{slug}           one guide with its Markdown text
  GET /v1/news/stories            no auth; market stories, newest first, filtered and paginated
  GET /v1/news/stories/{id}       no auth; one story with its source articles
  GET /v1/news/events             no auth; economic calendar for a date range, with no-entry blackouts

Old paths, the original bot only (`nnfx`, database `freqtrade`): the same as /v1/bots/nnfx/...; removed once
the app uses /v1/bots/{slug}:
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
from contextlib import asynccontextmanager
from datetime import date, datetime, time as dtime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Annotated, Any

import psycopg
import requests
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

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

if len(API_TOKEN) < 32:
    raise SystemExit("API_TOKEN is missing or shorter than 32 characters; run bin/gen-secrets")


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
    yield
    pool.close()
    if trading_pool:
        trading_pool.close()
    for p in _bot_pools.values():
        p.close()


app = FastAPI(title="Tradeline API", version="1.0.0", lifespan=lifespan)
if CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_methods=["GET"],
        allow_headers=["Authorization"],
        max_age=600,
    )


# ---------- auth ----------

bearer = HTTPBearer(auto_error=False, description="The API_TOKEN from .env")


def require_token(creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> None:
    if creds is None or not secrets.compare_digest(creds.credentials.strip(), API_TOKEN):
        raise HTTPException(401, "missing or wrong bearer token", headers={"WWW-Authenticate": "Bearer"})


Auth = Depends(require_token)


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
  o.filled, o.cost, o.order_date, o.order_filled_date, o.ft_order_tag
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


def orders_page(db: ConnectionPool, f: OrderFilters, limit: int, offset: int, sort: Sort) -> dict:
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
        "data": [
            {
                **order_json(r),
                "trade_id": r["ft_trade_id"],
                "pair": r["pair"],
                "trade_side": "short" if r["is_short"] else "long",
                "leverage": num(r["leverage"]) or 1.0,
            }
            for r in rows
        ],
        "pagination": {"limit": limit, "offset": offset, "total": total, "next_offset": nxt if nxt < total else None},
    }


# ---------- bots ----------
# One row per trading bot in control.bots (trading db, written by db/init/migrations). Each bot runs its own
# Freqtrade with its own database (`freqtrade_db`); the API reads it with the same read-only role.

BOT_SLUG = r"^[a-z][a-z0-9-]{1,30}$"
BOT_COLUMNS = "slug, name, strategy, summary, description, risk_note, freqtrade_db, exchange, live, public, sort"
_registry: dict[str, dict] = {}
_registry_at = 0.0
_registry_lock = threading.Lock()


def registry() -> dict[str, dict]:
    """All bots by slug, in list order (sort, slug), cached for REGISTRY_TTL seconds."""
    global _registry, _registry_at
    with _registry_lock:
        if _registry_at and time.monotonic() - _registry_at < REGISTRY_TTL:
            return _registry
        if trading_pool is None:
            raise HTTPException(503, "the bot registry is not configured on this server (TRADING_DSN)")
        try:
            with trading_pool.connection() as conn:
                rows = conn.execute(f"select {BOT_COLUMNS} from control.bots order by sort, slug").fetchall()
        except psycopg.errors.UndefinedTable:
            raise HTTPException(503, "the bot registry does not exist yet; run bin/migrate on the server")
        _registry = {r["slug"]: r for r in rows}
        _registry_at = time.monotonic()
        return _registry


def bot_db(slug: Annotated[str, PathParam(pattern=BOT_SLUG, description="Bot id from /v1/bots, e.g. momentum")],
           ) -> ConnectionPool:
    bot = registry().get(slug)
    if bot is None or not bot["public"]:
        raise HTTPException(404, "bot not found")
    return bot_pool(bot["freqtrade_db"])


BotDb = Annotated[ConnectionPool, Depends(bot_db)]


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


@app.get("/v1/bots/{slug}/trades", tags=["bots"], dependencies=[Auth])
def list_bot_trades(db: BotDb, f: Annotated[Filters, Depends()], limit: Limit = 50, offset: Offset = 0,
                    sort: TradeSort = Sort.newest) -> dict:
    """One bot's trades, filtered and paginated."""
    return trades_page(db, f, limit, offset, sort)


@app.get("/v1/bots/{slug}/trades/summary", tags=["bots"], dependencies=[Auth])
def bot_trades_summary(db: BotDb, f: Annotated[Filters, Depends()]) -> dict:
    """Counts and P&L of one bot's trades for the same filters as its list."""
    return trades_summary(db, f)


@app.get("/v1/bots/{slug}/trades/{trade_id}", tags=["bots"], dependencies=[Auth])
def get_bot_trade(db: BotDb, trade_id: TradeId) -> dict:
    """One trade of the bot, with its orders."""
    return trade_detail(db, trade_id)


@app.get("/v1/bots/{slug}/orders", tags=["bots"], dependencies=[Auth])
def list_bot_orders(db: BotDb, f: Annotated[OrderFilters, Depends()], limit: Limit = 50, offset: Offset = 0,
                    sort: OrderSort = Sort.newest) -> dict:
    """One bot's orders across all its trades, filtered and paginated."""
    return orders_page(db, f, limit, offset, sort)


@app.get("/v1/trades", tags=["trades"], dependencies=[Auth])
def list_trades(f: Annotated[Filters, Depends()], limit: Limit = 50, offset: Offset = 0,
                sort: TradeSort = Sort.newest) -> dict:
    """The original bot's trades; same as /v1/bots/{slug}/trades for it."""
    return trades_page(pool, f, limit, offset, sort)


@app.get("/v1/trades/summary", tags=["trades"], dependencies=[Auth])
def first_bot_trades_summary(f: Annotated[Filters, Depends()]) -> dict:
    """The original bot's summary; same as /v1/bots/{slug}/trades/summary for it."""
    return trades_summary(pool, f)


@app.get("/v1/trades/{trade_id}", tags=["trades"], dependencies=[Auth])
def get_trade(trade_id: TradeId) -> dict:
    """One of the original bot's trades; same as /v1/bots/{slug}/trades/{trade_id} for it."""
    return trade_detail(pool, trade_id)


@app.get("/v1/orders", tags=["orders"], dependencies=[Auth])
def list_orders(f: Annotated[OrderFilters, Depends()], limit: Limit = 50, offset: Offset = 0,
                sort: OrderSort = Sort.newest) -> dict:
    """The original bot's orders; same as /v1/bots/{slug}/orders for it."""
    return orders_page(pool, f, limit, offset, sort)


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
