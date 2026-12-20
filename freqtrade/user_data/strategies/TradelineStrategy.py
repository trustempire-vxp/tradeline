"""
TradelineStrategy: momentum rotation on the top ~100 Bybit USDT perps (dynamic pairlist).

Idea: coins that have been strongest against BTC over the last weeks tend to keep leading for a
while (cross-sectional momentum). Once a day the strategy ranks every coin in the whitelist and:
  - BTC bull regime (daily SMA30 > SMA90): holds LONG the top TOP_N coins by momentum score,
    if the coin is also above its own ~25-day EMA. A long is closed when it falls out of the
    top EXIT_RANK (hysteresis keeps turnover low) or the regime turns bear.
  - BTC bear regime: SHORTS the weakest TOP_N coins, mirror rules.
  Score = average of the 7-day and 30-day return minus BTC's return over the same period.

Rebalance check once a day (last 4h candle before 00:00 UTC). Expect a few trades a week,
held days to weeks. Each position risks ~1% of the account at its stop (2.5x daily ATR);
the stop trails at 3 ATR once the trade is 3 ATR in profit. Leverage 1x, stop held on Bybit.

Safety parts are unchanged:
  - confirm_trade_entry(): this bot's kill switch (TRADELINE_BOT), watchdog liveness, AI vetoes, event blackouts (fails closed),
    real-money guard (live without demo_trading is blocked unless TRADELINE_ALLOW_REAL_MONEY=yes)
  - bot_loop_start(): price guard for sudden moves (15% in 5 min) (BTC/ETH: all coins; other coins: that coin only)
  - protections: CooldownPeriod, StoplossGuard, MaxDrawdown (same durations as before, in minutes)
  - leverage(): fixed low leverage
  - stop-loss held on Bybit (config: order_types.stoploss_on_exchange = true)
"""
import logging
import math
import os
from datetime import datetime, timedelta, timezone

import pandas as pd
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



class TradelineStrategy(IStrategy):
    INTERFACE_VERSION = 3

    timeframe = "4h"
    can_short = True
    startup_candle_count = 300        # 4h: 50 days (30-day score + EMA150 warm-up); BTC 1d: 300 days
    process_only_new_candles = True

    minimal_roi = {"0": 10}           # no ROI table: exits come from the ranking and the stop
    stoploss = -0.20                  # hard cap, placed on Bybit; tightened by custom_stoploss
    use_custom_stoploss = True
    trailing_stop = False
    use_exit_signal = True
    exit_profit_only = False

    # --- strategy settings (chosen up front, not fitted) ---
    TOP_N = 5                         # enter: rank 1..TOP_N
    EXIT_RANK = 15                    # exit: rank worse than this
    MIN_COINS = 20                    # need at least this many ranked coins to trade
    LOOKBACK_SHORT = 7 * 6            # 7 days in 4h candles
    LOOKBACK_LONG = 30 * 6            # 30 days
    STOP_ATR = 2.5                    # initial stop, in daily ATRs at entry
    TRAIL_AFTER_ATR = 3.0             # trail once this far in profit
    TRAIL_ATR = 3.0                   # trailing distance
    RISK_PER_TRADE = 0.01             # ~1% of the account lost at the initial stop

    # --- safety settings (starting values, tune in dry run) ---
    LEVERAGE = 1.0
    PRICE_GUARD_PCT = 0.15            # 15% range within 5 minutes
    PRICE_GUARD_LOCK_MIN = 30         # counted from the spike, not from "now"
    PRICE_GUARD_STALE_MIN = 3         # skip a coin whose newest 1m candle is older than this
    EXIT_BEFORE_EVENTS = False        # close trades before FOMC/CPI/NFP blackouts

    _guard_until: datetime | None = None
    _rank_cache: tuple | None = None  # (key, DataFrame of ranks)

    def _simulating(self) -> bool:
        """True outside dry-run/live (backtest, hyperopt, lookahead/recursive analysis): there is no
        guard database or live 1m feed there. Never true in dry-run or live."""
        return self.dp is not None and self.dp.runmode not in (RunMode.LIVE, RunMode.DRY_RUN)

    @property
    def protections(self):
        # Same durations as the original 15m settings, written in minutes so the 4h timeframe
        # doesn't stretch them: cooldown 30 min; 3 stop-outs in 6h -> pause 6h; 8% drawdown in 24h -> pause 24h.
        return [
            {"method": "CooldownPeriod", "stop_duration": 30},
            {"method": "StoplossGuard", "lookback_period": 360,
             "trade_limit": 3, "stop_duration": 360, "only_per_pair": False},
            {"method": "MaxDrawdown", "lookback_period": 1440, "trade_limit": 5,
             "stop_duration": 1440, "max_allowed_drawdown": 0.08},
        ]

    def informative_pairs(self):
        pairs = set(self.dp.current_whitelist()) | {BTC}
        pairs |= set(self.MARKET_GUARD_PAIRS)
        out = [] if self._simulating() else [(p, "1m") for p in pairs]   # price guard
        out += [(BTC, "1d")]
        return out

    # ---------- cross-sectional ranking ----------
    def _ranks(self) -> DataFrame | None:
        """Momentum ranks for every whitelisted pair at every 4h candle (1 = strongest).
        Uses only data up to each timestamp, so no lookahead. Cached per latest candle."""
        pairs = sorted(set(self.dp.current_whitelist()) | {BTC})
        btc = self.dp.get_pair_dataframe(BTC, self.timeframe)
        if btc is None or btc.empty:
            return None
        key = (tuple(pairs), btc["date"].iloc[-1], len(btc))
        if self._rank_cache and self._rank_cache[0] == key:
            return self._rank_cache[1]
        closes = {}
        for p in pairs:
            df = self.dp.get_pair_dataframe(p, self.timeframe)
            if df is not None and not df.empty:
                closes[p] = df.set_index("date")["close"]
        panel = pd.DataFrame(closes).sort_index()
        r_s = panel / panel.shift(self.LOOKBACK_SHORT) - 1
        r_l = panel / panel.shift(self.LOOKBACK_LONG) - 1
        score = 0.5 * (r_s.sub(r_s[BTC], axis=0)) + 0.5 * (r_l.sub(r_l[BTC], axis=0))
        score = score.drop(columns=[BTC])
        # a coin needs a full 30-day history at that moment to be ranked
        score = score.where(panel.drop(columns=[BTC]).shift(self.LOOKBACK_LONG).notna())
        ranks = {"rank_up": score.rank(axis=1, ascending=False),
                 "rank_dn": score.rank(axis=1, ascending=True),
                 "score": score}
        n_ranked = score.notna().sum(axis=1)
        self._rank_cache = (key, (ranks, n_ranked))
        return self._rank_cache[1]

    # ---------- indicators ----------
    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        pair = metadata["pair"]
        dataframe["ema150"] = ta.EMA(dataframe, timeperiod=150)          # ~25 days
        # daily ATR estimated from 4h ranges: 7-day ATR on 4h candles, scaled by sqrt(6)
        dataframe["atr_d"] = ta.ATR(dataframe, timeperiod=42) * math.sqrt(6)

        btc_d = self.dp.get_pair_dataframe(BTC, "1d").copy()
        btc_d["sma30"] = btc_d["close"].rolling(30).mean()
        btc_d["sma90"] = btc_d["close"].rolling(90).mean()
        btc_d["btc_bull"] = (btc_d["sma30"] > btc_d["sma90"]).astype("float")
        btc_d.loc[btc_d["sma90"].isna(), "btc_bull"] = float("nan")
        dataframe = merge_informative_pair(dataframe, btc_d[["date", "btc_bull"]],
                                           self.timeframe, "1d", ffill=True)

        dataframe["rank_up"] = float("nan")
        dataframe["rank_dn"] = float("nan")
        dataframe["score"] = float("nan")
        dataframe["n_ranked"] = 0.0
        res = self._ranks()
        if res is not None and pair != BTC:
            ranks, n_ranked = res
            idx = dataframe["date"]
            for col in ("rank_up", "rank_dn", "score"):
                if pair in ranks[col].columns:
                    dataframe[col] = ranks[col][pair].reindex(idx).to_numpy()
            dataframe["n_ranked"] = n_ranked.reindex(idx).fillna(0).to_numpy()
        # rebalance once a day: the 4h candle opening at 20:00 UTC closes at 00:00
        dataframe["rebalance"] = (dataframe["date"].dt.hour == 20).astype("int")
        return dataframe

    # ---------- signals ----------
    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        d = dataframe
        ok = (d["rebalance"] == 1) & (d["n_ranked"] >= self.MIN_COINS) & (d["volume"] > 0)
        bull = d["btc_bull_1d"] == 1
        bear = d["btc_bull_1d"] == 0
        go_long = ok & bull & (d["rank_up"] <= self.TOP_N) & (d["score"] > 0) & (d["close"] > d["ema150"])
        go_short = ok & bear & (d["rank_dn"] <= self.TOP_N) & (d["score"] < 0) & (d["close"] < d["ema150"])
        d.loc[go_long, ["enter_long", "enter_tag"]] = (1, "mom_long")
        d.loc[go_short, ["enter_short", "enter_tag"]] = (1, "mom_short")
        return d

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        d = dataframe
        reb = d["rebalance"] == 1
        # unranked (NaN) counts as "fell out"; a regime flip closes the wrong side
        out_long = reb & ((d["rank_up"].fillna(1e9) > self.EXIT_RANK) | (d["btc_bull_1d"] == 0))
        out_short = reb & ((d["rank_dn"].fillna(1e9) > self.EXIT_RANK) | (d["btc_bull_1d"] == 1))
        d.loc[out_long, ["exit_long", "exit_tag"]] = (1, "rank_exit")
        d.loc[out_short, ["exit_short", "exit_tag"]] = (1, "rank_exit")
        return d

    # ---------- stops and sizing ----------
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

    def custom_stoploss(self, pair, trade, current_time, current_rate, current_profit,
                        after_fill, **kwargs) -> float | None:
        atr = self._entry_atr(trade)
        if atr is None:
            return None                                      # keep the current stop
        sign = -1 if trade.is_short else 1
        best = trade.min_rate if trade.is_short else trade.max_rate
        moved = sign * ((best or trade.open_rate) - trade.open_rate)
        if moved >= self.TRAIL_AFTER_ATR * atr:
            stop = current_rate - sign * self.TRAIL_ATR * atr
        else:
            stop = trade.open_rate - sign * self._stop_dist(trade.open_rate, atr, trade.leverage)
        # Freqtrade never loosens a stop, so the trail only ratchets in the trade's favour.
        return stoploss_from_absolute(stop, current_rate, is_short=trade.is_short,
                                      leverage=trade.leverage)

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
        spike cannot keep extending it. Stale 1m data (feed stuck) is skipped with a warning."""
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
