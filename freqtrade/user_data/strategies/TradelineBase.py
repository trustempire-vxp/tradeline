"""
TradelineBase: what every Tradeline bot shares. It has no signals, so it can't trade by itself; each bot's
strategy is a subclass in this folder (see README.md here).

Safety, before every entry and on every loop:
  - confirm_trade_entry(): this bot's kill switch (TRADELINE_BOT), watchdog liveness, AI vetoes, event blackouts (fails closed),
    real-money guard (live without demo_trading is blocked unless TRADELINE_ALLOW_REAL_MONEY=yes)
  - bot_loop_start(): price guard for sudden moves (15% in 5 min) (BTC/ETH: all coins; other coins: that coin only)
  - protections: CooldownPeriod, StoplossGuard, MaxDrawdown
  - leverage(): fixed low leverage
  - custom_exit(): closes trades before big events, if EXIT_BEFORE_EVENTS is on
  - stop-loss order for every trade (config: order_types.stoploss_on_exchange = true). In a dry run Freqtrade simulates
    it, so it works only while Freqtrade runs

Sizing: each trade risks RISK_PER_TRADE of the account at its initial stop, STOP_ATR daily ATRs away. It reads
the column `atr_d` (daily ATR in price units), which every strategy must add in populate_indicators.

For the app: a strategy with a take-profit price returns it from take_profit(), and the base saves it on the trade.
"""
import logging
import os
from datetime import datetime, timedelta

import psycopg
from pandas import DataFrame

from freqtrade.enums import RunMode
from freqtrade.exchange import price_to_precision
from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy

logger = logging.getLogger(__name__)

GUARD_SQL = """
  select s.kill_switch,
         s.watchdog_seen_at > now() - interval '3 minutes',
         exists (select 1 from analyst.vetoes v
                 where v.pair in (%(pair)s, '*') and v.expires_at > now()),
         exists (select 1 from news.blackouts b
                 where now() between b.starts_at and b.ends_at)
  from control.bot_state s where s.bot = %(bot)s
"""
# Which kill switch this Freqtrade obeys: its slug in control.bots, set per service in compose.yaml.
# Unset or unknown means no row, which blocks every entry.
BOT = os.environ.get("TRADELINE_BOT", "")

# Events for which open trades are closed beforehand, if EXIT_BEFORE_EVENTS is on.
EXIT_EVENT_SQL = """
  select exists (select 1 from news.blackouts b join news.events e on e.id = b.event_id
                 where e.release_at <= now() + interval '10 minutes'
                   and b.ends_at > now()
                   and b.label ~* '(FOMC|CPI|Nonfarm|Employment Situation)')
"""


class TradelineBase(IStrategy):
    INTERFACE_VERSION = 3

    can_short = True
    process_only_new_candles = True

    minimal_roi = {"0": 10}           # no ROI table: exits come from the strategy and the stop
    use_custom_stoploss = True
    trailing_stop = False
    use_exit_signal = True
    exit_profit_only = False

    # --- sizing: each strategy sets STOP_ATR (and its hard cap, `stoploss`) ---
    STOP_ATR: float                   # initial stop, in daily ATRs at entry
    RISK_PER_TRADE = 0.01             # ~1% of the account lost at the initial stop

    # --- safety settings (starting values, tune in dry run) ---
    LEVERAGE = 1.0
    PRICE_GUARD_PCT = 0.15            # 15% range within 5 minutes
    PRICE_GUARD_LOCK_MIN = 30         # counted from the spike, not from "now"
    PRICE_GUARD_STALE_MIN = 3         # skip a coin whose newest 1m candle is older than this
    EXIT_BEFORE_EVENTS = False        # close trades before FOMC/CPI/NFP blackouts

    _guard_until: datetime | None = None

    def _simulating(self) -> bool:
        """True outside dry-run/live (backtest, hyperopt, lookahead/recursive analysis): there is no
        guard database or live 1m feed there. Never true in dry-run or live."""
        return self.dp is not None and self.dp.runmode not in (RunMode.LIVE, RunMode.DRY_RUN)

    @property
    def protections(self):
        # Same durations as the original 15m settings, written in minutes so the 4h timeframe
        # doesn't stretch them: cooldown 30 min; 3 stop-outs in 6h -> pause 6h.
        # MaxDrawdown: at least 5 trades closed in 24h and their own results, added up, fall more than 8% -> pause 24h.
        # That isn't 8% of the account: two stops of 5% are enough. All backtests ran with it.
        return [
            {"method": "CooldownPeriod", "stop_duration": 30},
            {"method": "StoplossGuard", "lookback_period": 360,
             "trade_limit": 3, "stop_duration": 360, "only_per_pair": False},
            {"method": "MaxDrawdown", "lookback_period": 1440, "trade_limit": 5,
             "stop_duration": 1440, "max_allowed_drawdown": 0.08},
        ]

    def informative_pairs(self):
        """1m candles for the price guard. A strategy that needs more pairs adds them to super()'s list."""
        pairs = set(self.dp.current_whitelist()) | set(self.MARKET_GUARD_PAIRS)
        return [] if self._simulating() else [(p, "1m") for p in pairs]

    # ---------- sizing ----------
    def _last_row(self, pair):
        df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        if df is None or df.empty:
            return None
        return df.iloc[-1]

    def _entry_atr(self, trade) -> float | None:
        """Daily ATR in price units, frozen at the first check after entry."""
        atr = trade.get_custom_data("entry_atr")
        if atr:
            return atr
        row = self._last_row(trade.pair)
        if row is None or not row["atr_d"] or row["atr_d"] != row["atr_d"]:
            return None
        trade.set_custom_data("entry_atr", float(row["atr_d"]))
        return float(row["atr_d"])

    def _stop_dist(self, price: float, atr: float, leverage: float | None = 1.0) -> float:
        """Initial stop distance in price units: STOP_ATR daily ATRs, but never wider than the hard
        cap in `stoploss`. Needed because Freqtrade lets custom_stoploss widen the stop right after
        a fill (after_fill), which would otherwise put a very volatile coin's stop past the cap."""
        cap = abs(self.stoploss) / (leverage or 1.0) * price
        return min(self.STOP_ATR * atr, cap)

    def custom_stake_amount(self, pair, current_time, current_rate, proposed_stake, min_stake,
                            max_stake, leverage, entry_tag, side, **kwargs) -> float:
        """Size each trade so its initial stop costs ~RISK_PER_TRADE of the account."""
        row = self._last_row(pair)
        if row is None or not current_rate:
            return proposed_stake
        atr = row["atr_d"]
        if not atr or atr != atr:
            return proposed_stake
        dist = self._stop_dist(current_rate, atr, leverage)
        if not dist:
            return proposed_stake
        equity = self.wallets.get_total_stake_amount() if self.wallets else proposed_stake
        stake = equity * self.RISK_PER_TRADE / (dist / current_rate) / leverage
        return max(min(stake, max_stake), min_stake or 0)

    # ---------- take-profit price, for the app ----------
    def take_profit(self, trade) -> tuple[float, float] | None:
        """The price where the strategy takes profit and the part of the trade it sells there (1.0 = all), or None: no
        such price, or not known yet. Only for display: the strategy's own exit rules decide when to sell."""
        return None

    def _save_take_profits(self) -> None:
        """Keeps take_profit() on every open trade as `take_profit` (price) and `take_profit_share` (percent), which
        api/app.py reads. Writes only when the price changed. A failure is logged and changes nothing else."""
        try:
            for trade in Trade.get_open_trades():
                target = self.take_profit(trade)
                if target is None:
                    continue
                price = price_to_precision(float(target[0]), trade.price_precision, trade.precision_mode_price)
                if price != price or price == trade.get_custom_data("take_profit"):
                    continue                  # not a number yet, or already saved
                trade.set_custom_data("take_profit_share", target[1] * 100)
                trade.set_custom_data("take_profit", price)
        except Exception as err:
            Trade.rollback()
            logger.warning(f"take-profit prices not saved: {err}")

    # ---------- safety: do not remove ----------
    def leverage(self, pair, current_time, current_rate, proposed_leverage, max_leverage,
                 entry_tag, side, **kwargs) -> float:
        return min(self.LEVERAGE, max_leverage)

    MARKET_GUARD_PAIRS = ("BTC/USDT:USDT", "ETH/USDT:USDT")

    def bot_loop_start(self, current_time: datetime, **kwargs) -> None:
        """Price guard for sudden moves (PRICE_GUARD_PCT range within 5 one-minute candles):
        - BTC or ETH: lock ALL new entries and notify on Telegram.
        - any other traded coin: lock new entries on THAT coin only, logged without a message.
        The lock runs PRICE_GUARD_LOCK_MIN from the candle where the move happened, so the same
        spike cannot keep extending it. Stale 1m data (feed stuck) is skipped with a warning.
        It also saves the take-profit prices for the app (_save_take_profits)."""
        if self.dp is None or self._simulating():
            return
        if getattr(self, "_pair_guard_until", None) is None:
            self._pair_guard_until = {}
        if getattr(self, "_stale_warned", None) is None:
            self._stale_warned = {}
        pairs = set(self.dp.current_whitelist()) | set(self.MARKET_GUARD_PAIRS)
        for pair in pairs:
            try:
                df = self.dp.get_pair_dataframe(pair, "1m")
            except Exception:
                continue
            if df is None or len(df) < 5:
                continue
            last = df.tail(5)
            newest = last["date"].iloc[-1].to_pydatetime()
            if current_time - newest > timedelta(minutes=self.PRICE_GUARD_STALE_MIN + 1):
                warned = self._stale_warned.get(pair)
                if warned is None or current_time - warned > timedelta(minutes=30):
                    logger.warning(f"price guard: 1m data for {pair} is stale (newest candle "
                                   f"{newest:%H:%M} UTC), skipping it")
                    self._stale_warned[pair] = current_time
                continue
            move = last["high"].max() / last["low"].min() - 1
            if move < self.PRICE_GUARD_PCT:
                continue
            # lock from the newest candle that set the 5-min high or low, not from now
            spike_at = max(last.loc[last["high"].idxmax(), "date"],
                           last.loc[last["low"].idxmin(), "date"]).to_pydatetime()
            until = spike_at + timedelta(minutes=1 + self.PRICE_GUARD_LOCK_MIN)
            if until <= current_time:
                continue
            if pair in self.MARKET_GUARD_PAIRS:
                if self._guard_until is None or until > self._guard_until + timedelta(minutes=5):
                    self.dp.send_msg(
                        f"Price guard: {pair} moved {move:.1%} in 5 min. "
                        f"No new entries on any coin until {until:%H:%M} UTC.")
                    logger.warning(f"market price guard tripped by {pair}: {move:.2%}, until {until:%H:%M} UTC")
                if self._guard_until is None or until > self._guard_until:
                    self._guard_until = until
            else:
                prev = self._pair_guard_until.get(pair)
                if prev is None or until > prev + timedelta(minutes=5):
                    logger.warning(f"price guard: {pair} moved {move:.2%} in 5 min, "
                                   f"no new entries on {pair} until {until:%H:%M} UTC")
                if prev is None or until > prev:
                    self._pair_guard_until[pair] = until
        self._save_take_profits()             # last, so it can never get in the way of the price guard

    def confirm_trade_entry(self, pair, order_type, amount, rate, time_in_force,
                            current_time, entry_tag, side, **kwargs) -> bool:
        if self._simulating():
            return True                       # backtests only; dry-run/live always check below
        if (self.dp.runmode == RunMode.LIVE
                and not self.config["exchange"].get("demo_trading", False)
                and os.environ.get("TRADELINE_ALLOW_REAL_MONEY") != "yes"):
            logger.warning(f"entry blocked on {pair}: live mode without Bybit demo_trading "
                           "(set TRADELINE_ALLOW_REAL_MONEY=yes only when you mean real money)")
            return False                      # real-money guard: demo or dry-run unless explicitly allowed
        if self._guard_until and current_time < self._guard_until:
            logger.info(f"entry blocked on {pair}: price guard until {self._guard_until}")
            return False
        pair_until = (getattr(self, "_pair_guard_until", None) or {}).get(pair)
        if pair_until and current_time < pair_until:
            logger.info(f"entry blocked on {pair}: coin price guard until {pair_until}")
            return False
        try:
            with psycopg.connect(os.environ["PG_GUARD_DSN"], connect_timeout=2) as conn:
                conn.execute("set statement_timeout = 1000")
                row = conn.execute(GUARD_SQL, {"pair": pair, "bot": BOT}).fetchone()
        except Exception as err:
            logger.warning(f"guard check failed, blocking {pair}: {err}")
            return False                      # database down or slow: no trade
        if row is None:
            logger.warning(f"entry blocked on {pair}: no kill-switch row for bot '{BOT}' (TRADELINE_BOT)")
            return False                      # missing row counts as killed
        killed, watchdog_alive, vetoed, blackout = row
        if killed is not False or not watchdog_alive or vetoed or blackout:
            logger.info(f"entry blocked on {pair}: kill={killed} watchdog_alive={watchdog_alive} "
                        f"veto={vetoed} blackout={blackout}")
            return False
        return True

    def custom_exit(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        if self.EXIT_BEFORE_EVENTS and self._event_soon():
            return "exit_before_event"
        return None

    def _event_soon(self) -> bool:
        try:
            with psycopg.connect(os.environ["PG_GUARD_DSN"], connect_timeout=2) as conn:
                conn.execute("set statement_timeout = 1000")
                (soon,) = conn.execute(EXIT_EVENT_SQL).fetchone()
        except Exception:
            return False                      # never force an exit because the DB is down
        return bool(soon)
