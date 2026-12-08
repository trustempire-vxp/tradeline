"""
TradelineStrategy: trend following on BTC and ETH perpetuals, long and short.

Idea: trade only in the direction of the 4h trend, enter on a 1h breakout, let winners run
with an ATR trailing stop, and cut losers at a fixed ATR distance.
  - 4h regime: EMA50 above EMA200 and price above EMA50 = long only; the reverse = short only.
  - 1h entry: close breaks the previous 20-candle high (low for shorts), with ADX > 20.
  - Exit: close back through the 10-candle low (high for shorts), or the stop.
  - Stop: 2.5 x ATR at entry, trailing at 3 x ATR once in profit; hard cap 8%. Held on Bybit.
  - No take-profit: trends pay for the many small losses.
Starting values only. Backtest before trusting them (see README, "Backtesting").

Safety parts, do not remove:
  - confirm_trade_entry(): kill switch, watchdog liveness, AI vetoes, event blackouts (fails closed)
  - bot_loop_start(): price guard for sudden moves
  - protections: CooldownPeriod, StoplossGuard, MaxDrawdown
  - leverage(): fixed low leverage
  - stop-loss held on Bybit (config: order_types.stoploss_on_exchange = true)
These live checks are skipped in backtesting, where there is no live database or news.
"""
import logging
import os
from datetime import datetime, timedelta, timezone

import psycopg
import talib.abstract as ta
from pandas import DataFrame

from freqtrade.enums import RunMode
from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy, informative, stoploss_from_absolute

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

    timeframe = "1h"
    can_short = True
    startup_candle_count = 900        # warm-up so the 4h EMA200 is ready (200 x 4h = 800h)
    process_only_new_candles = True

    minimal_roi = {"0": 100}          # no take-profit: exits come from the trailing stop or exit signal
    stoploss = -0.08                  # hard cap; the ATR stop below is usually tighter
    use_custom_stoploss = True
    trailing_stop = False
    use_exit_signal = True

    # --- strategy parameters (starting values) ---
    BREAKOUT_LEN = 20
    EXIT_LEN = 10
    ADX_MIN = 20
    ATR_STOP = 2.5
    ATR_TRAIL = 3.0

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
            {"method": "StoplossGuard", "lookback_period_candles": 48,
             "trade_limit": 4, "stop_duration_candles": 12, "only_per_pair": False},
            {"method": "MaxDrawdown", "lookback_period_candles": 168, "trade_limit": 5,
             "stop_duration_candles": 24, "max_allowed_drawdown": 0.08},
        ]

    def _live(self) -> bool:
        return self.dp is not None and self.dp.runmode in (RunMode.LIVE, RunMode.DRY_RUN)

    def informative_pairs(self):
        if not self._live():
            return []                 # 1m data is only for the live price guard
        pairs = set(self.dp.current_whitelist()) | {"BTC/USDT:USDT"}
        return [(p, "1m") for p in pairs]

    # ---------- signals ----------
    @informative("4h")
    def populate_indicators_4h(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["ema50"] = ta.EMA(dataframe, timeperiod=50)
        dataframe["ema200"] = ta.EMA(dataframe, timeperiod=200)
        return dataframe

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["atr"] = ta.ATR(dataframe, timeperiod=14)
        dataframe["adx"] = ta.ADX(dataframe, timeperiod=14)
        dataframe["hh"] = dataframe["high"].rolling(self.BREAKOUT_LEN).max().shift(1)
        dataframe["ll"] = dataframe["low"].rolling(self.BREAKOUT_LEN).min().shift(1)
        dataframe["exit_low"] = dataframe["low"].rolling(self.EXIT_LEN).min().shift(1)
        dataframe["exit_high"] = dataframe["high"].rolling(self.EXIT_LEN).max().shift(1)
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        up = (dataframe["ema50_4h"] > dataframe["ema200_4h"]) & (dataframe["close"] > dataframe["ema50_4h"])
        down = (dataframe["ema50_4h"] < dataframe["ema200_4h"]) & (dataframe["close"] < dataframe["ema50_4h"])
        strong = dataframe["adx"] > self.ADX_MIN
        live = dataframe["volume"] > 0
        dataframe.loc[up & strong & live & (dataframe["close"] > dataframe["hh"]),
                      ["enter_long", "enter_tag"]] = (1, "breakout_long")
        dataframe.loc[down & strong & live & (dataframe["close"] < dataframe["ll"]),
                      ["enter_short", "enter_tag"]] = (1, "breakout_short")
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[dataframe["close"] < dataframe["exit_low"], "exit_long"] = 1
        dataframe.loc[dataframe["close"] > dataframe["exit_high"], "exit_short"] = 1
        return dataframe

    def custom_stoploss(self, pair: str, trade: Trade, current_time: datetime, current_rate: float,
                        current_profit: float, after_fill: bool, **kwargs) -> float | None:
        df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        if df is None or df.empty:
            return None
        atr = df["atr"].iat[-1]
        if not atr or atr != atr:          # missing or NaN
            return None
        if trade.is_short:
            best = trade.min_rate or trade.open_rate
            stop = min(trade.open_rate + self.ATR_STOP * atr, best + self.ATR_TRAIL * atr)
        else:
            best = trade.max_rate or trade.open_rate
            stop = max(trade.open_rate - self.ATR_STOP * atr, best - self.ATR_TRAIL * atr)
        return stoploss_from_absolute(stop, current_rate, is_short=trade.is_short,
                                      leverage=trade.leverage)

    # ---------- safety: do not remove ----------
    def leverage(self, pair, current_time, current_rate, proposed_leverage, max_leverage,
                 entry_tag, side, **kwargs) -> float:
        return min(self.LEVERAGE, max_leverage)

    def bot_loop_start(self, current_time: datetime, **kwargs) -> None:
        """Price guard: lock all new entries after a sudden move in BTC or any traded pair."""
        if not self._live():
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
        if not self._live():
            return True                       # backtest: no live database, kill switch or news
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
        if not self.EXIT_BEFORE_EVENTS or not self._live():
            return None
        try:
            with psycopg.connect(os.environ["PG_GUARD_DSN"], connect_timeout=2) as conn:
                conn.execute("set statement_timeout = 1000")
                (soon,) = conn.execute(EXIT_EVENT_SQL).fetchone()
        except Exception:
            return None                       # never force an exit because the DB is down
        return "exit_before_event" if soon else None
