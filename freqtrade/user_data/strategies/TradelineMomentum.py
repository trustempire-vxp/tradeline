"""
TradelineMomentum: momentum rotation on the top ~100 Bybit USDT perps (dynamic pairlist). Bot `momentum`.

Idea: coins that have been strongest against BTC over the last weeks tend to keep leading for a
while (cross-sectional momentum). Once a day the strategy ranks every coin in the whitelist and:
  - BTC bull regime (daily SMA30 > SMA90): holds LONG the top TOP_N coins by momentum score,
    if the coin is also above its own ~25-day EMA. A long is closed when it falls out of the
    top EXIT_RANK (hysteresis keeps turnover low) or the regime turns bear.
  - BTC bear regime: opens nothing and waits in cash. Shorting the weakest coins (mirror rules, the first
    version of this bot) lost money in backtests of 2023-07 to 2025-08 and again in 2025-09 to 2026-12, so it is
    off; SHORTS turns it back on.
  Score = average of the 7-day and 30-day return minus BTC's return over the same period.

TOP_N decides which coins are good enough, it isn't a limit on open trades: a coin stays until it falls out of
the top EXIT_RANK, so there can be about EXIT_RANK trades at once (12 at most in the backtest). A wider TOP_N
earned slightly more there, but the worst fall grew from 31% (top 5) to 45% (top 10) and 51% (top 20), because
all coins fall together.

Rebalance check once a day (last 4h candle before 00:00 UTC). Expect a few trades a week,
held days to weeks. Each position risks ~1% of the account at its stop (2.5x daily ATR);
the stop trails at 3 ATR once the trade is 3 ATR in profit. Leverage 1x, stop held on Bybit.

Safety checks, protections, leverage and position size come from TradelineBase.
"""
import math

import pandas as pd
import talib.abstract as ta
from pandas import DataFrame

from freqtrade.strategy import merge_informative_pair, stoploss_from_absolute

from TradelineBase import TradelineBase

BTC = "BTC/USDT:USDT"


class TradelineMomentum(TradelineBase):
    timeframe = "4h"
    startup_candle_count = 300        # 4h: 50 days (30-day score + EMA150 warm-up); BTC 1d: 300 days
    stoploss = -0.20                  # hard cap, placed on Bybit; tightened by custom_stoploss

    # --- strategy settings (chosen up front, not fitted) ---
    TOP_N = 5                         # enter: rank 1..TOP_N
    EXIT_RANK = 15                    # exit: rank worse than this
    SHORTS = False                    # True: short the weakest TOP_N coins while BTC is in its bear regime
    MIN_COINS = 20                    # need at least this many ranked coins to trade
    LOOKBACK_SHORT = 7 * 6            # 7 days in 4h candles
    LOOKBACK_LONG = 30 * 6            # 30 days
    STOP_ATR = 2.5                    # initial stop, in daily ATRs at entry
    TRAIL_AFTER_ATR = 3.0             # trail once this far in profit
    TRAIL_ATR = 3.0                   # trailing distance

    _rank_cache: tuple | None = None  # (key, DataFrame of ranks)

    def informative_pairs(self):
        return super().informative_pairs() + [(BTC, "1d")]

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
        go_short = self.SHORTS & ok & bear & (d["rank_dn"] <= self.TOP_N) & (d["score"] < 0) & (d["close"] < d["ema150"])
        d.loc[go_long, ["enter_long", "enter_tag"]] = (1, "mom_long")
        d.loc[go_short, ["enter_short", "enter_tag"]] = (1, "mom_short")
        return d

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        d = dataframe
        reb = d["rebalance"] == 1
        # short exits stay active with SHORTS off, so a short that is still open gets closed
        # unranked (NaN) counts as "fell out"; a regime flip closes the wrong side
        out_long = reb & ((d["rank_up"].fillna(1e9) > self.EXIT_RANK) | (d["btc_bull_1d"] == 0))
        out_short = reb & ((d["rank_dn"].fillna(1e9) > self.EXIT_RANK) | (d["btc_bull_1d"] == 1))
        d.loc[out_long, ["exit_long", "exit_tag"]] = (1, "rank_exit")
        d.loc[out_short, ["exit_short", "exit_tag"]] = (1, "rank_exit")
        return d

    # ---------- trade management ----------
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
