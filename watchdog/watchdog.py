"""
Watchdog: trips and clears the kill switch by fixed rules. No AI, no Bybit key, no Freqtrade API.

Every 30 seconds, for each enabled bot in control.bots (each in its own transaction, so one bot's
failure never blocks another):
  1. marks itself alive (control.bot_state.watchdog_seen_at); that Freqtrade blocks entries if this goes stale
  2. computes daily P&L and drawdown from the bot's Freqtrade database + Bybit public prices
  3. counts Bybit/exchange errors in the bot's log (/logs/freqtrade-<slug>.log)
  4. trips or clears rules in control.trips; the bot's kill_switch = any active trip of that bot
Then it messages you on every change, and pings Healthchecks.io only if every bot is healthy.
"""
import logging
import os
import re
import sys
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import psycopg
import requests
from psycopg.conninfo import make_conninfo

sys.path.insert(0, "/app/common")
import tg  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("watchdog")

LOOP_SECONDS = 30
TRADING_DSN = os.environ["TRADING_DSN"]
FREQTRADE_DSN = os.environ["FREQTRADE_DSN"]   # credentials; the database name comes from each bot's row
LOG_DIR = os.environ.get("FREQTRADE_LOG_DIR", "/logs")

ERROR_RE = re.compile(r"ExchangeError|TemporaryError|DDosProtection|InvalidOrder|"
                      r"InsufficientFunds|OperationalException|RequestTimeout|NetworkError")
# Errors that say nothing about API health, only that one coin can't be traded on this account.
# 110126 = "You must sign the required agreement before trading this contract" (Bybit stock perps).
# Freqtrade retries these every few seconds, so counting them tripped the kill switch every 30 min.
IGNORE_RE = re.compile(r'"retCode"\s*:\s*110126')
HEARTBEAT_RE = re.compile(r"Bot heartbeat")
TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def now() -> datetime:
    return datetime.now(timezone.utc)


class LogTail:
    """Reads only new lines of Freqtrade's log; survives rotation/truncation."""

    def __init__(self, path: str):
        self.path, self.pos, self.inode = path, 0, None
        self.errors: deque[datetime] = deque()
        self.last_heartbeat: datetime | None = None
        self.first = True

    def poll(self) -> None:
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return
        if self.inode != st.st_ino or st.st_size < self.pos:
            self.inode, self.pos = st.st_ino, 0
        with open(self.path, "r", errors="replace") as f:
            if self.first:  # don't count errors from before we started; still find the last heartbeat
                f.seek(max(0, st.st_size - 200_000))
            else:
                f.seek(self.pos)
            for line in f:
                m = TS_RE.match(line)
                if not m:
                    continue
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                if HEARTBEAT_RE.search(line):
                    self.last_heartbeat = ts
                elif not self.first and ERROR_RE.search(line) and not IGNORE_RE.search(line):
                    self.errors.append(ts)
            self.pos = f.tell()
        self.first = False

    def errors_within(self, minutes: int) -> tuple[int, datetime | None]:
        cutoff = now() - timedelta(minutes=minutes)
        while self.errors and self.errors[0] < cutoff - timedelta(hours=1):
            self.errors.popleft()
        recent = [t for t in self.errors if t >= cutoff]
        return len(recent), (self.errors[-1] if self.errors else None)


def bybit_prices() -> dict[str, float]:
    r = requests.get("https://api.bybit.com/v5/market/tickers", params={"category": "linear"}, timeout=10)
    r.raise_for_status()
    return {t["symbol"]: float(t["lastPrice"]) for t in r.json()["result"]["list"]}


def symbol(pair: str) -> str:  # "BTC/USDT:USDT" -> "BTCUSDT"
    base, rest = pair.split("/")
    return base + rest.split(":")[0]


def pnl(ft: psycopg.Connection) -> tuple[float, float, float]:
    """Returns (realised_all_time, realised_today, unrealised). Zero if Freqtrade hasn't created tables yet."""
    try:
        realised_all, realised_today = ft.execute(
            "select coalesce(sum(close_profit_abs),0), "
            "coalesce(sum(close_profit_abs) filter (where close_date >= date_trunc('day', now() at time zone 'utc')),0) "
            "from trades where not is_open").fetchone()
        open_trades = ft.execute("select pair, open_rate, amount, is_short from trades where is_open").fetchall()
    except psycopg.errors.UndefinedTable:
        ft.rollback()
        return 0.0, 0.0, 0.0
    unrealised = 0.0
    if open_trades:
        try:
            prices = bybit_prices()
            for pair, open_rate, amount, is_short in open_trades:
                px = prices.get(symbol(pair))
                if px:
                    diff = (px - float(open_rate)) * float(amount)
                    unrealised += -diff if is_short else diff
        except Exception as err:
            log.warning("price fetch failed, using realised P&L only: %s", err)
    return float(realised_all), float(realised_today), unrealised


class Bot:
    """What the watchdog remembers about one bot between loops."""

    def __init__(self, slug: str, name: str, db: str, on_bybit: bool):
        self.slug, self.name, self.db = slug, name, db
        self.on_bybit = on_bybit   # its orders and stops are on Bybit; the others only simulate them
        self.dsn = make_conninfo(FREQTRADE_DSN, dbname=db)
        self.tail = LogTail(f"{LOG_DIR}/freqtrade-{slug}.log")
        self.known: dict[str, str] | None = None   # active trips last seen; None until the first loop


def enabled_bots() -> list[tuple[str, str, str, bool]]:
    """trades_for is read this way because migration 009 adds it: without it every bot is a simulation."""
    with psycopg.connect(TRADING_DSN, connect_timeout=5) as tr:
        return tr.execute("select slug, name, freqtrade_db, to_jsonb(b) ->> 'trades_for' is not null "
                          "from control.bots b where enabled order by sort, slug").fetchall()


def upsert_trip(tr, bot: str, rule: str, reason: str, clears_at: datetime | None, details: dict) -> None:
    existing = tr.execute("select 1 from control.trips where bot = %s and rule = %s", (bot, rule)).fetchone()
    if existing:
        tr.execute("update control.trips set reason = %s, clears_at = %s where bot = %s and rule = %s",
                   (reason, clears_at, bot, rule))
    else:
        tr.execute("insert into control.trips (bot, rule, reason, clears_at) values (%s, %s, %s, %s)",
                   (bot, rule, reason, clears_at))
        tr.execute("insert into control.kill_switch_log (bot, action, rule, reason, details) "
                   "values (%s, 'trip', %s, %s, %s)", (bot, rule, reason, psycopg.types.json.Jsonb(details)))


def loop_once(bot: Bot) -> bool:
    """One check of one bot. Returns True if its Freqtrade wrote a heartbeat in the last 3 minutes."""
    slug, tail = bot.slug, bot.tail
    with psycopg.connect(TRADING_DSN, connect_timeout=5, autocommit=False) as tr, \
         psycopg.connect(bot.dsn, connect_timeout=5) as ft:
        tr.execute("set statement_timeout = 5000")
        if bot.known is None:   # first loop for this bot: don't re-announce trips that were already on
            bot.known = dict(tr.execute("select rule, reason from control.trips where bot = %s", (slug,)).fetchall())
        state = tr.execute(
            "update control.bot_state set watchdog_seen_at = now() where bot = %s "
            "returning capital_usdt, peak_equity, daily_loss_pct, max_drawdown_pct, error_limit, "
            "error_window_min, error_quiet_min", (slug,)).fetchone()
        if state is None:
            raise RuntimeError(f"no control.bot_state row for bot {slug}; run bin/migrate")
        (capital, peak, daily_pct, dd_pct, err_limit, err_window, err_quiet) = state
        capital = float(capital)

        realised_all, realised_today, unrealised = pnl(ft)
        equity = capital + realised_all + unrealised
        peak = max(float(peak) if peak is not None else equity, equity)
        tr.execute("update control.bot_state set peak_equity = %s where bot = %s", (peak, slug))

        day_pnl = realised_today + unrealised
        day_loss_pct = max(0.0, -day_pnl / capital * 100) if capital else 0.0
        drawdown_pct = (peak - equity) / peak * 100 if peak > 0 else 0.0
        details = {"equity": round(equity, 2), "peak": round(peak, 2), "day_pnl": round(day_pnl, 2)}

        if day_loss_pct >= float(daily_pct):
            midnight = (now() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            upsert_trip(tr, slug, "daily_loss", f"daily loss {day_loss_pct:.1f}% (limit {daily_pct}%)", midnight, details)

        if drawdown_pct >= float(dd_pct):
            upsert_trip(tr, slug, "max_drawdown",
                        f"drawdown {drawdown_pct:.1f}% from peak (limit {dd_pct}%); "
                        f"reset with bin/killswitch reset {slug}",
                        None, details)

        tail.poll()
        n_err, last_err = tail.errors_within(int(err_window))
        active = {r for (r,) in tr.execute("select rule from control.trips where bot = %s", (slug,)).fetchall()}
        if n_err >= int(err_limit) or "exchange_errors" in active:
            # stays on until err_quiet minutes pass with no new error
            clears = (last_err or now()) + timedelta(minutes=int(err_quiet))
            upsert_trip(tr, slug, "exchange_errors",
                        f"{n_err} exchange/API errors in the last {err_window} min (limit {err_limit})",
                        clears, {"errors": n_err})

        # clear expired trips
        for rule, reason in tr.execute(
                "delete from control.trips where bot = %s and clears_at is not null and clears_at <= now() "
                "returning rule, reason", (slug,)).fetchall():
            tr.execute("insert into control.kill_switch_log (bot, action, rule, reason) values (%s, 'clear', %s, %s)",
                       (slug, rule, reason))

        trips = dict(tr.execute("select rule, reason from control.trips where bot = %s", (slug,)).fetchall())
        kill = bool(trips)
        reason = "; ".join(f"{r}: {t}" for r, t in trips.items()) or "all clear"
        tr.execute("update control.bot_state set kill_switch = %s, reason = %s, updated_at = now() "
                   "where bot = %s and (kill_switch is distinct from %s or reason is distinct from %s)",
                   (kill, reason, slug, kill, reason))
        tr.commit()

    # notify on changes (after commit)
    known = bot.known
    for rule, text in trips.items():
        if rule not in known:
            stops = "on Bybit" if bot.on_bybit else "while Freqtrade runs"
            tg.send(f"{bot.name}: kill switch ON: {text}. No new entries; open trades keep their stops {stops}.")
    for rule in known:
        if rule not in trips:
            tg.send(f"{bot.name}: kill switch rule cleared: {rule}." + ("" if trips else " Trading resumes."))
    bot.known = trips

    hb_ok = tail.last_heartbeat is not None and now() - tail.last_heartbeat < timedelta(minutes=3)
    if not hb_ok:
        log.warning("%s: no recent Freqtrade heartbeat in %s (last: %s)", slug, tail.path, tail.last_heartbeat)
    return hb_ok


def check_all(bots: dict[str, Bot]) -> bool:
    """Checks every enabled bot. True only if the registry was read and every bot is healthy."""
    try:
        rows = enabled_bots()
    except Exception as err:
        log.exception("reading control.bots failed: %s", err)
        return False
    for slug, name, db, on_bybit in rows:
        if slug not in bots or bots[slug].db != db:
            bots[slug] = Bot(slug, name, db, on_bybit)
        bots[slug].name = name
    for slug in set(bots) - {r[0] for r in rows}:
        del bots[slug]            # disabled or removed: no longer watched (its Freqtrade blocks itself)
    healthy = bool(rows)
    for bot in list(bots.values()):
        try:
            healthy = loop_once(bot) and healthy
        except Exception as err:
            log.exception("%s: watchdog check failed: %s", bot.slug, err)  # its entries block when seen_at ages
            healthy = False
    return healthy


def main() -> None:
    bots: dict[str, Bot] = {}
    last_ping = 0.0
    while True:
        started = time.monotonic()
        if check_all(bots) and time.monotonic() - last_ping >= 55:
            tg.ping("HC_SERVER_URL")        # no ping -> Healthchecks alerts you
            last_ping = time.monotonic()
        time.sleep(max(1.0, LOOP_SECONDS - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
