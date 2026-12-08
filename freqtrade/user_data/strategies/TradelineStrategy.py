"""
TradelineStrategy: a PLACEHOLDER strategy that proves the plumbing in dry run.

Replace the entry/exit logic (populate_* methods) with your own before going live.
Keep the safety parts untouched:
  - confirm_trade_entry(): kill switch, watchdog liveness, AI vetoes, event blackouts (fails closed)
  - bot_loop_start(): price guard for sudden moves
  - protections: CooldownPeriod, StoplossGuard, MaxDrawdown
  - leverage(): fixed low leverage
  - stop-loss held on Bybit (config: order_types.stoploss_on_exchange = true)
"""
import logging
import os
from datetime import datetime, timedelta, timezone

import psycopg
from pandas import DataFrame

from freqtrade.strategy import IStrategy

logger = logging.getLogger(__name__)

GUARD_SQL = """
  select s.kill_switch,
         s.watchdog_seen_at > now() - interval '3 minutes',
         exists (select 1 from analyst.vetoes v
                 where v.pair in (%(pair)s, '*') and v.expires_at > now()),
         exists (select 1 from news.blackouts b
                 where now() between b.starts_at and b.ends_at)
  from control.bot_state s where s.id = 1
"""

# Events for which open trades are closed beforehand, if EXIT_BEFORE_EVENTS is on.
EXIT_EVENT_SQL = """
  select exists (select 1 from news.blackouts b join news.events e on e.id = b.event_id
                 where e.release_at <= now() + interval '10 minutes'
                   and b.ends_at > now()
                   and b.label ~* '(FOMC|CPI|Nonfarm|Employment Situation)')
"""


class TradelineStrategy(IStrategy):
    INTERFACE_VERSION = 3

    timeframe = "15m"
    can_short = False                 # placeholder is long-only
    startup_candle_count = 60
    process_only_new_candles = True

    minimal_roi = {"0": 0.04}
    stoploss = -0.03                  # placed on Bybit as a stop order
    trailing_stop = False
    use_exit_signal = True

    # --- safety settings (starting values, tune in dry run) ---
    LEVERAGE = 1.0
    PRICE_GUARD_PCT = 0.03            # 3% range within 5 minutes
    PRICE_GUARD_LOCK_MIN = 30
    EXIT_BEFORE_EVENTS = False        # close trades before FOMC/CPI/NFP blackouts

    _guard_until: datetime | None = None

    @property
    def protections(self):
        return [
            {"method": "CooldownPeriod", "stop_duration_candles": 2},
            {"method": "StoplossGuard", "lookback_period_candles": 24,
             "trade_limit": 3, "stop_duration_candles": 24, "only_per_pair": False},
            {"method": "MaxDrawdown", "lookback_period_candles": 96, "trade_limit": 5,
             "stop_duration_candles": 96, "max_allowed_drawdown": 0.08},
        ]

    def informative_pairs(self):
        pairs = set(self.dp.current_whitelist()) | {"BTC/USDT:USDT"}
        return [(p, "1m") for p in pairs]

    # ---------- placeholder signals: replace with your strategy ----------
    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["ema_fast"] = dataframe["close"].ewm(span=20, adjust=False).mean()
        dataframe["ema_slow"] = dataframe["close"].ewm(span=50, adjust=False).mean()
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        cross_up = (dataframe["ema_fast"] > dataframe["ema_slow"]) & (
            dataframe["ema_fast"].shift(1) <= dataframe["ema_slow"].shift(1))
        dataframe.loc[cross_up & (dataframe["volume"] > 0), ["enter_long", "enter_tag"]] = (1, "ema_cross")
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        cross_down = (dataframe["ema_fast"] < dataframe["ema_slow"]) & (
            dataframe["ema_fast"].shift(1) >= dataframe["ema_slow"].shift(1))
        dataframe.loc[cross_down, "exit_long"] = 1
        return dataframe

    # ---------- safety: do not remove ----------
    def leverage(self, pair, current_time, current_rate, proposed_leverage, max_leverage,
                 entry_tag, side, **kwargs) -> float:
        return min(self.LEVERAGE, max_leverage)

    def bot_loop_start(self, current_time: datetime, **kwargs) -> None:
        """Price guard: lock all new entries after a sudden move in BTC or any traded pair."""
        if self.dp is None:
            return
        pairs = set(self.dp.current_whitelist()) | {"BTC/USDT:USDT"}
        for pair in pairs:
            try:
                df = self.dp.get_pair_dataframe(pair, "1m")
            except Exception:
                continue
            if df is None or len(df) < 5:
                continue
            last = df.tail(5)
            move = last["high"].max() / last["low"].min() - 1
            if move >= self.PRICE_GUARD_PCT:
                until = current_time + timedelta(minutes=self.PRICE_GUARD_LOCK_MIN)
                if self._guard_until is None or until > self._guard_until + timedelta(minutes=5):
                    self.dp.send_msg(
                        f"Price guard: {pair} moved {move:.1%} in 5 min. "
                        f"No new entries until {until:%H:%M} UTC.")
                    logger.warning(f"price guard tripped by {pair}: {move:.2%}")
                self._guard_until = until
                break

    def confirm_trade_entry(self, pair, order_type, amount, rate, time_in_force,
                            current_time, entry_tag, side, **kwargs) -> bool:
        if self._guard_until and current_time < self._guard_until:
            logger.info(f"entry blocked on {pair}: price guard until {self._guard_until}")
            return False
        try:
            with psycopg.connect(os.environ["PG_GUARD_DSN"], connect_timeout=2) as conn:
                conn.execute("set statement_timeout = 1000")
                row = conn.execute(GUARD_SQL, {"pair": pair}).fetchone()
        except Exception as err:
            logger.warning(f"guard check failed, blocking {pair}: {err}")
            return False                      # database down or slow: no trade
        if row is None:
            return False                      # missing row counts as killed
        killed, watchdog_alive, vetoed, blackout = row
        if killed is not False or not watchdog_alive or vetoed or blackout:
            logger.info(f"entry blocked on {pair}: kill={killed} watchdog_alive={watchdog_alive} "
                        f"veto={vetoed} blackout={blackout}")
            return False
        return True

    def custom_exit(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        if not self.EXIT_BEFORE_EVENTS:
            return None
        try:
            with psycopg.connect(os.environ["PG_GUARD_DSN"], connect_timeout=2) as conn:
                conn.execute("set statement_timeout = 1000")
                (soon,) = conn.execute(EXIT_EVENT_SQL).fetchone()
        except Exception:
            return None                       # never force an exit because the DB is down
        return "exit_before_event" if soon else None
