"""
TradelineStrategy: trend-following on a dynamic universe of ~100 Bybit USDT perpetuals.

Universe (config.json pairlists): the top ~100 perps by 24h USDT volume, after age,
price, spread and "dead coin" filters. Ranking by volume rather than market cap means
coins that are suddenly "hot" (volume spike) enter the list by themselves.

Two styles, longs and shorts, all on 15m candles with 1h/4h/1d context:

  swing_long / swing_short   (a few per week, held hours to days)
      4h trend aligned, 1h close breaks the prior 48h high/low on high volume, ADX > 20.
      Stop 2.5x 1h-ATR; once 2 ATR in profit it trails at 3 ATR.
      Exit: 4h close back through the 4h EMA50, or the stop.

  day_long / day_short       (several per day, held minutes to hours)
      1h trend aligned, the coin is "hot" (24h volume >= 1.5x its 14-day average),
      15m RSI turns back up from a pullback (or down from a bounce for shorts).
      Exit: +2.5x 15m-ATR target, fixed 1.5x 15m-ATR stop, or 6 hours max.

Position size: each trade risks ~1% of the account at its initial stop (custom_stake_amount).

Market regime from BTC (daily): SMA30 > SMA90 = bull, otherwise bear.
  Longs only in bull, shorts only in bear (both styles). Day trades also need
  BTC's 1h close on the right side of its 1h EMA50.

Every entry still has to pass confirm_trade_entry (kill switch, watchdog, AI veto,
news blackout, price guard) and fails closed. Leverage stays 1x, stop sits on Bybit.

Safety parts are unchanged from the placeholder:
  - confirm_trade_entry(): kill switch, watchdog liveness, AI vetoes, event blackouts (fails closed)
  - bot_loop_start(): price guard for sudden moves
  - protections: CooldownPeriod, StoplossGuard, MaxDrawdown
  - leverage(): fixed low leverage
  - stop-loss held on Bybit (config: order_types.stoploss_on_exchange = true)
  - real-money guard: with dry_run false, entries are blocked unless exchange.demo_trading is true
    or TRADELINE_ALLOW_REAL_MONEY=yes is set in the container's environment
"""
import logging
import os
from datetime import datetime, timedelta, timezone

import psycopg
import talib.abstract as ta
from pandas import DataFrame

from freqtrade.enums import RunMode
from freqtrade.strategy import IStrategy, merge_informative_pair, stoploss_from_absolute

logger = logging.getLogger(__name__)

BTC = "BTC/USDT:USDT"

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
    can_short = True                  # shorts only in BTC bear regime (see populate_entry_trend)
    startup_candle_count = 800        # per timeframe in backtests; EMA200 on 4h needs this to settle
    process_only_new_candles = True

    minimal_roi = {"0": 10}           # no ROI table: exits come from signals, targets and stops
    stoploss = -0.10                  # hard cap, placed on Bybit; tightened by custom_stoploss
    use_custom_stoploss = True
    trailing_stop = False
    use_exit_signal = True
    exit_profit_only = False

    # --- strategy settings (starting values, tune with backtests) ---
    SWING_STOP_ATR = 2.5              # initial stop, in 1h ATRs at entry
    SWING_TRAIL_AFTER_ATR = 2.0       # start trailing once price moved this far in our favour
    SWING_ATR_MULT = 3.0              # trailing distance, in 1h ATRs at entry
    DAY_STOP_ATR = 1.5                # fixed stop, in 15m ATRs at entry
    DAY_ATR_MULT = 2.5                # take-profit target, in 15m ATRs at entry
    RISK_PER_TRADE = 0.01             # lose ~1% of the account when an initial stop is hit
    DAY_MAX_HOURS = 6
    HOT_RVOL = 1.5                    # 24h volume vs 14-day average for "hot"
    BREAKOUT_VOL = 1.5                # breakout 1h volume vs 24h average
    MIN_ADX = 20

    # --- safety settings (starting values, tune in dry run) ---
    LEVERAGE = 1.0
    PRICE_GUARD_PCT = 0.03            # 3% range within 5 minutes
    PRICE_GUARD_LOCK_MIN = 30
    EXIT_BEFORE_EVENTS = False        # close trades before FOMC/CPI/NFP blackouts

    _guard_until: datetime | None = None

    def _simulating(self) -> bool:
        """True outside dry-run/live (backtest, hyperopt, lookahead/recursive analysis): there is no guard database or live 1m feed there.
        Never true in dry-run or live, so the guards below always run when trading."""
        return self.dp is not None and self.dp.runmode not in (RunMode.LIVE, RunMode.DRY_RUN)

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
        pairs = set(self.dp.current_whitelist()) | {BTC}
        out = [] if self._simulating() else [(p, "1m") for p in pairs]   # price guard
        out += [(p, tf) for p in pairs for tf in ("1h", "4h")]
        out += [(BTC, "1d")]
        return out

    # ---------- indicators ----------
    @staticmethod
    def _inf_1h(df: DataFrame) -> DataFrame:
        df["ema50"] = ta.EMA(df, timeperiod=50)
        df["ema200"] = ta.EMA(df, timeperiod=200)
        df["adx"] = ta.ADX(df, timeperiod=14)
        df["atr"] = ta.ATR(df, timeperiod=14)
        df["hh48"] = df["high"].rolling(48).max().shift(1)   # prior 48h, excludes current candle
        df["ll48"] = df["low"].rolling(48).min().shift(1)
        df["vol24"] = df["volume"].rolling(24).mean().shift(1)
        # "hot": last 24h volume vs the 14-day daily average (well above 1 = attention spike)
        df["rvol"] = df["volume"].rolling(24).sum() / (df["volume"].rolling(24 * 14).sum() / 14)
        return df[["date", "close", "volume", "ema50", "ema200", "adx", "atr",
                   "hh48", "ll48", "vol24", "rvol"]]

    @staticmethod
    def _inf_4h(df: DataFrame) -> DataFrame:
        df["ema50"] = ta.EMA(df, timeperiod=50)
        df["ema200"] = ta.EMA(df, timeperiod=200)
        return df[["date", "close", "ema50", "ema200"]]

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        pair = metadata["pair"]

        h1 = self._inf_1h(self.dp.get_pair_dataframe(pair, "1h").copy())
        dataframe = merge_informative_pair(dataframe, h1, self.timeframe, "1h", ffill=True)
        h4 = self._inf_4h(self.dp.get_pair_dataframe(pair, "4h").copy())
        dataframe = merge_informative_pair(dataframe, h4, self.timeframe, "4h", ffill=True)

        # BTC regime: daily SMA30 vs SMA90, plus 1h trend for day trades
        btc_d = self.dp.get_pair_dataframe(BTC, "1d").copy()
        btc_d["sma30"] = btc_d["close"].rolling(30).mean()
        btc_d["sma90"] = btc_d["close"].rolling(90).mean()
        btc_d["bull"] = (btc_d["sma30"] > btc_d["sma90"]).astype("float")
        btc_d.loc[btc_d["sma90"].isna(), "bull"] = float("nan")
        btc_d = btc_d[["date", "bull"]].rename(columns={"bull": "btc_bull"})
        dataframe = merge_informative_pair(dataframe, btc_d, self.timeframe, "1d", ffill=True)

        btc_h = self.dp.get_pair_dataframe(BTC, "1h").copy()
        btc_h["btc_ema50"] = ta.EMA(btc_h, timeperiod=50)
        btc_h = btc_h[["date", "close", "btc_ema50"]].rename(columns={"close": "btc_close"})
        dataframe = merge_informative_pair(dataframe, btc_h, self.timeframe, "1h", ffill=True)

        # 15m
        dataframe["rsi"] = ta.RSI(dataframe, timeperiod=14)
        dataframe["ema20"] = ta.EMA(dataframe, timeperiod=20)
        dataframe["atr"] = ta.ATR(dataframe, timeperiod=14)
        return dataframe

    # ---------- signals ----------
    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        d = dataframe
        bull = d["btc_bull_1d"] == 1
        bear = d["btc_bull_1d"] == 0
        live = d["volume"] > 0

        up_4h = (d["close_4h"] > d["ema200_4h"]) & (d["ema50_4h"] > d["ema200_4h"])
        dn_4h = (d["close_4h"] < d["ema200_4h"]) & (d["ema50_4h"] < d["ema200_4h"])
        up_1h = (d["close_1h"] > d["ema50_1h"]) & (d["ema50_1h"] > d["ema200_1h"])
        dn_1h = (d["close_1h"] < d["ema50_1h"]) & (d["ema50_1h"] < d["ema200_1h"])
        vol_ok_1h = d["volume_1h"] > self.BREAKOUT_VOL * d["vol24_1h"]
        trending = d["adx_1h"] > self.MIN_ADX
        hot = d["rvol_1h"] > self.HOT_RVOL
        btc_up_1h = d["btc_close_1h"] > d["btc_ema50_1h"]
        btc_dn_1h = d["btc_close_1h"] < d["btc_ema50_1h"]

        # Swing: fresh 1h breakout (only on the first 15m candle after it, so we don't chase)
        brk_up = (d["close_1h"] > d["hh48_1h"]) & (d["close_1h"].shift(1) <= d["hh48_1h"].shift(1))
        brk_dn = (d["close_1h"] < d["ll48_1h"]) & (d["close_1h"].shift(1) >= d["ll48_1h"].shift(1))
        swing_long = bull & up_4h & brk_up & vol_ok_1h & trending & live
        swing_short = bear & dn_4h & brk_dn & vol_ok_1h & trending & live

        # Day: hot coin, pullback in the 1h trend, 15m RSI turns
        rsi_up = (d["rsi"] > 40) & (d["rsi"].shift(1) <= 40) & (d["close"] > d["ema20"])
        rsi_dn = (d["rsi"] < 60) & (d["rsi"].shift(1) >= 60) & (d["close"] < d["ema20"])
        day_long = bull & btc_up_1h & up_1h & hot & rsi_up & live
        day_short = bear & btc_dn_1h & dn_1h & hot & rsi_dn & live

        # swing takes priority when both fire
        d.loc[day_long, ["enter_long", "enter_tag"]] = (1, "day_long")
        d.loc[swing_long, ["enter_long", "enter_tag"]] = (1, "swing_long")
        d.loc[day_short, ["enter_short", "enter_tag"]] = (1, "day_short")
        d.loc[swing_short, ["enter_short", "enter_tag"]] = (1, "swing_short")
        return d

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        # Applies to swing trades only (day trades ignore exit signals, see custom_exit/confirm_trade_exit).
        d = dataframe
        d.loc[d["close_4h"] < d["ema50_4h"], ["exit_long", "exit_tag"]] = (1, "swing_trend_end")
        d.loc[d["close_4h"] > d["ema50_4h"], ["exit_short", "exit_tag"]] = (1, "swing_trend_end")
        return d

    def confirm_trade_exit(self, pair, trade, order_type, amount, rate, time_in_force,
                           exit_reason, current_time, **kwargs) -> bool:
        # 4h trend exit signal is for swing trades; day trades have their own exits.
        if exit_reason == "swing_trend_end" and (trade.enter_tag or "").startswith("day"):
            return False
        return True

    # ---------- stops and exits ----------
    def _last_row(self, pair):
        df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        if df is None or df.empty:
            return None
        return df.iloc[-1]

    def _entry_atr(self, trade) -> float | None:
        """ATR in price units, frozen at the first check after entry (15m ATR for day, 1h for swing)."""
        atr = trade.get_custom_data("entry_atr")
        if atr:
            return atr
        row = self._last_row(trade.pair)
        if row is None:
            return None
        atr = row["atr"] if (trade.enter_tag or "").startswith("day") else row["atr_1h"]
        if not atr or atr != atr:
            return None
        trade.set_custom_data("entry_atr", float(atr))
        return float(atr)

    def custom_stoploss(self, pair, trade, current_time, current_rate, current_profit,
                        after_fill, **kwargs) -> float | None:
        atr = self._entry_atr(trade)
        if atr is None:
            return None                                      # keep the current stop
        sign = -1 if trade.is_short else 1
        if (trade.enter_tag or "").startswith("day"):
            stop = trade.open_rate - sign * self.DAY_STOP_ATR * atr          # fixed, no trailing
        else:
            best = trade.min_rate if trade.is_short else trade.max_rate
            moved = sign * ((best or trade.open_rate) - trade.open_rate)
            if moved >= self.SWING_TRAIL_AFTER_ATR * atr:
                stop = current_rate - sign * self.SWING_ATR_MULT * atr      # trail once in profit
            else:
                stop = trade.open_rate - sign * self.SWING_STOP_ATR * atr   # fixed initial stop
        # Freqtrade never loosens a stop, so the trail only ratchets in the trade's favour.
        return stoploss_from_absolute(stop, current_rate, is_short=trade.is_short,
                                      leverage=trade.leverage)

    def custom_stake_amount(self, pair, current_time, current_rate, proposed_stake, min_stake,
                            max_stake, leverage, entry_tag, side, **kwargs) -> float:
        """Size every trade so hitting its initial stop loses about RISK_PER_TRADE of the account.
        Volatile coins get small positions, calm ones bigger (never above max_stake)."""
        row = self._last_row(pair)
        if row is None:
            return proposed_stake
        if (entry_tag or "").startswith("day"):
            dist = self.DAY_STOP_ATR * row["atr"]
        else:
            dist = self.SWING_STOP_ATR * row["atr_1h"]
        if not dist or dist != dist or not current_rate:
            return proposed_stake
        equity = self.wallets.get_total_stake_amount() if self.wallets else proposed_stake
        stake = equity * self.RISK_PER_TRADE / (dist / current_rate) / leverage
        return max(min(stake, max_stake), min_stake or 0)

    # ---------- safety: do not remove ----------
    def leverage(self, pair, current_time, current_rate, proposed_leverage, max_leverage,
                 entry_tag, side, **kwargs) -> float:
        return min(self.LEVERAGE, max_leverage)

    def bot_loop_start(self, current_time: datetime, **kwargs) -> None:
        """Price guard: lock all new entries after a sudden move in BTC or any traded pair."""
        if self.dp is None or self._simulating():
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
        if self.EXIT_BEFORE_EVENTS and self._event_soon():
            return "exit_before_event"
        if (trade.enter_tag or "").startswith("day"):
            if current_time - trade.open_date_utc >= timedelta(hours=self.DAY_MAX_HOURS):
                return "day_time_limit"
            atr = self._entry_atr(trade)
            if atr and current_profit >= self.DAY_ATR_MULT * atr / trade.open_rate:
                return "day_target"
        return None

    def _event_soon(self) -> bool:
        try:
            with psycopg.connect(os.environ["PG_GUARD_DSN"], connect_timeout=2) as conn:
                conn.execute("set statement_timeout = 1000")
                (soon,) = conn.execute(EXIT_EVENT_SQL).fetchone()
        except Exception:
            return False                      # never force an exit because the DB is down
        return bool(soon)
