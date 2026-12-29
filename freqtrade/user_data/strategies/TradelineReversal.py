"""
TradelineReversal: buys deep dips in an uptrend on six major coins. Bot `reversal`, demo money only.

Idea: when a coin that is in a multi-month uptrend falls unusually far below its recent average, the
selling is often overdone and price returns to that average. The bot doesn't guess the bottom: it waits
for the first candle that turns back up. 4h candles; BTC, ETH, XRP, LINK, SOL and TRX only, whatever the
bot's pair list says.

  1. Uptrend   the coin's 30-day average is above its 90-day average
  2. Stretch   within the last day a 4h candle closed 2+ daily ATRs below the 20-day average
  3. Turn      a 4h candle closes above the previous candle's high, still below the 20-day average
  One entry per dip: no second try on that coin until price has been back at the 20-day average.

Exits, whichever comes first:
  - target:     a 4h candle closes at or above the 20-day average (the average moves, so this can be a
                small loss)
  - stop:       2 daily ATRs from entry (never wider than the 20% hard cap), held on Bybit, never moved
  - time_limit: 10 days after entry, so a failed reversal doesn't linger

Each position risks ~1% of the account at its stop. It never adds to a position. Expect one or two trades a
month in total, often several coins at once because these coins fall together.

Status: not proven. It made 21.8% on the data it was built on (2022-01 to 2025-08, 74 trades) and lost 3.0% on data it
had not seen (2025-09 to 2026-12, 24 trades). The shorts (selling rallies in a downtrend) lost money in both, so
SHORTS is off. The same rules on all coins lost 6.9% on 2022-03 to 2023-06 (README.md, "What we tested"). Demo money
only.

Safety checks, protections, leverage and position size come from TradelineBase.
"""
import math
from datetime import timedelta

import talib.abstract as ta
from pandas import DataFrame

from freqtrade.strategy import stoploss_from_absolute

from TradelineBase import TradelineBase


class TradelineReversal(TradelineBase):
    timeframe = "4h"
    startup_candle_count = 560        # 93 days: the 90-day average plus the one-day look-back
    stoploss = -0.20                  # hard cap, placed on Bybit; tightened by custom_stoploss

    SHORTS = False                    # switched off after the backtests; True also sells rallies in a downtrend

    # --- strategy settings (numbers set before testing; this rule was picked from 9 tested ideas) ---
    COINS = ("BTC/USDT:USDT", "ETH/USDT:USDT", "XRP/USDT:USDT",
             "LINK/USDT:USDT", "SOL/USDT:USDT", "TRX/USDT:USDT")
    DAY = 6                           # 4h candles in a day
    MEAN = 20 * DAY                   # the average price should return to
    TREND_FAST = 30 * DAY
    TREND_SLOW = 90 * DAY
    STRETCH_ATR = 2.0                 # how far from the average counts as overdone, in daily ATRs
    STOP_ATR = 2.0                    # initial stop, in daily ATRs at entry
    MAX_DAYS = 10                     # time limit

    # ---------- indicators ----------
    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        d = dataframe
        # daily ATR estimated from 4h ranges: 7-day ATR on 4h candles, scaled by sqrt(6)
        d["atr_d"] = ta.ATR(d, timeperiod=7 * self.DAY) * math.sqrt(self.DAY)
        d["mean"] = d["close"].rolling(self.MEAN).mean()
        d["trend_fast"] = d["close"].rolling(self.TREND_FAST).mean()
        d["trend_slow"] = d["close"].rolling(self.TREND_SLOW).mean()
        d["stretch"] = (d["close"] - d["mean"]) / d["atr_d"]
        return d

    # ---------- signals ----------
    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        d = dataframe
        if metadata["pair"] not in self.COINS:
            return d
        live = d["volume"] > 0
        below = d["close"] < d["mean"]
        above = d["close"] > d["mean"]
        go_long = (live & below & (d["trend_fast"] > d["trend_slow"])
                   & (d["stretch"].rolling(self.DAY).min() <= -self.STRETCH_ATR)
                   & (d["close"] > d["high"].shift(1)))
        d.loc[self._first_per_stretch(go_long, above), ["enter_long", "enter_tag"]] = (1, "dip_long")
        if self.SHORTS:
            go_short = (live & above & (d["trend_fast"] < d["trend_slow"])
                        & (d["stretch"].rolling(self.DAY).max() >= self.STRETCH_ATR)
                        & (d["close"] < d["low"].shift(1)))
            d.loc[self._first_per_stretch(go_short, above), ["enter_short", "enter_tag"]] = (1, "rally_short")
        return d

    @staticmethod
    def _first_per_stretch(signal, above):
        """Keep only the first signal since price last crossed the average."""
        stretch_no = (above != above.shift(1)).cumsum()
        return signal & (signal.astype("int").groupby(stretch_no).cumsum() == 1)

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        d = dataframe
        d.loc[d["close"] >= d["mean"], ["exit_long", "exit_tag"]] = (1, "target")
        if self.SHORTS:
            d.loc[d["close"] <= d["mean"], ["exit_short", "exit_tag"]] = (1, "target")
        return d

    # ---------- trade management ----------
    def custom_exit(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        reason = super().custom_exit(pair, trade, current_time, current_rate, current_profit, **kwargs)
        if reason:
            return reason
        if current_time - trade.open_date_utc >= timedelta(days=self.MAX_DAYS):
            return "time_limit"
        return None

    def custom_stoploss(self, pair, trade, current_time, current_rate, current_profit,
                        after_fill, **kwargs) -> float | None:
        atr = self._entry_atr(trade)
        if atr is None:
            return None                                      # keep the current stop
        sign = -1 if trade.is_short else 1
        stop = trade.open_rate - sign * self._stop_dist(trade.open_rate, atr, trade.leverage)
        return stoploss_from_absolute(stop, current_rate, is_short=trade.is_short,
                                      leverage=trade.leverage)

    def take_profit(self, trade) -> tuple[float, float] | None:
        """For the app: the 20-day average at the last closed candle. It moves with every candle."""
        row = self._last_row(trade.pair)
        return None if row is None else (row["mean"], 1.0)
