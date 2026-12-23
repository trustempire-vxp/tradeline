"""
TradelineNNFX: a No Nonsense Forex (NNFX) style 5-indicator system, adapted to crypto perps.

Inherits every safety part from TradelineStrategy (entry guard incl. kill switch, watchdog, AI
vetoes, news blackouts, real-money guard; price guard; protections; 1x leverage; event exit;
risk-based position size). Only the signals, timeframe and trade management differ.

Daily candles, top ~100 Bybit USDT perps (same pairlist), long and short.

  1. Baseline      Kijun-sen(26): only long above it, only short below it
  2. Confirmation 1 Aroon(14) cross: the usual trigger
  3. Confirmation 2 +DI/-DI(14): must agree with C1
  4. "Volume"      ADX(14) > 20: no entries in dead, choppy markets
  5. Exit          opposite Aroon cross, or price closing back across the baseline

Entries (NNFX rules):
  - nnfx_c1:   fresh C1 signal, price on the right side of the baseline, C2 + volume agree,
               price no more than 1 ATR from the baseline
  - nnfx_base: price crosses the baseline while C1 already points that way (C1 flipped within
               the last 7 candles: the "7-candle rule"), C2 + volume agree, within 1 ATR
  - nnfx_cont: continuation: after the trend is established, a fresh C1 signal in the same
               direction with price still on the right side (no volume / 1-ATR rule)

Money management (NNFX): stop 1.5 ATR (never wider than the 25% hard cap); at +1 ATR take half off and move the stop to breakeven;
the rest closes at +2 ATR (TP2), at breakeven, or on the exit indicator, whichever comes first. Risk ~1% of the account per
trade (NNFX uses 2%). TP2 replaced "run until the exit indicator": in a 2-year backtest the runner reached +3.6 ATR on
average and then gave most of it back before the daily exit fired; TP2 at +2 ATR raised profit from +36% to +65%.
"""
import logging

import talib.abstract as ta
from pandas import DataFrame

from freqtrade.strategy import stoploss_from_absolute

from TradelineStrategy import TradelineStrategy

logger = logging.getLogger(__name__)


class TradelineNNFX(TradelineStrategy):
    timeframe = "1d"
    startup_candle_count = 120       # ADX(14) needs ~100 daily candles to settle
    stoploss = -0.25                  # hard cap; the real stop comes from custom_stoploss
    position_adjustment_enable = True
    max_entry_position_adjustment = 0  # never add to a position, only take partial profit

    KIJUN = 26
    AROON = 14
    DMI = 14
    ADX_MIN = 20
    STOP_ATR = 1.5                    # used by custom_stake_amount too (risk sizing)
    TP1_ATR = 1.0
    TP2_ATR = 2.0                     # close the runner here
    SEVEN = 7                         # 7-candle rule
    MAX_DIST_ATR = 1.0                # 1-ATR rule

    def informative_pairs(self):
        pairs = set(self.dp.current_whitelist()) | set(self.MARKET_GUARD_PAIRS)
        return [] if self._simulating() else [(p, "1m") for p in pairs]   # price guard only

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        d = dataframe
        hh = d["high"].rolling(self.KIJUN).max()
        ll = d["low"].rolling(self.KIJUN).min()
        d["base"] = (hh + ll) / 2
        aroon = ta.AROON(d, timeperiod=self.AROON)
        d["aroon_up"], d["aroon_dn"] = aroon["aroonup"], aroon["aroondown"]
        d["pdi"] = ta.PLUS_DI(d, timeperiod=self.DMI)
        d["mdi"] = ta.MINUS_DI(d, timeperiod=self.DMI)
        d["adx"] = ta.ADX(d, timeperiod=self.DMI)
        d["atr_d"] = ta.ATR(d, timeperiod=14)          # name shared with the parent's sizing code

        up = d["aroon_up"] > d["aroon_dn"]
        d["c1_up"] = up & ~up.shift(1, fill_value=False)           # fresh bullish cross
        d["c1_dn"] = ~up & up.shift(1, fill_value=True)            # fresh bearish cross
        d["c1_long"] = up
        # candles since C1 last flipped (0 = flipped on this candle)
        flip = (d["c1_up"] | d["c1_dn"]).astype(int)
        grp = flip.cumsum()
        d["c1_age"] = d.groupby(grp).cumcount()
        above = d["close"] > d["base"]
        d["base_up"] = above & ~above.shift(1, fill_value=False)
        d["base_dn"] = ~above & above.shift(1, fill_value=True)
        return d

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        d = dataframe
        live = d["volume"] > 0
        vol_ok = d["adx"] > self.ADX_MIN
        near = (d["close"] - d["base"]).abs() <= self.MAX_DIST_ATR * d["atr_d"]
        above = d["close"] > d["base"]
        below = d["close"] < d["base"]
        c2_long = d["pdi"] > d["mdi"]
        c2_short = d["pdi"] < d["mdi"]

        c1_long = live & d["c1_up"] & above & c2_long & vol_ok & near
        c1_short = live & d["c1_dn"] & below & c2_short & vol_ok & near
        base_long = live & d["base_up"] & d["c1_long"] & (d["c1_age"] < self.SEVEN) & c2_long & vol_ok & near
        base_short = live & d["base_dn"] & ~d["c1_long"] & (d["c1_age"] < self.SEVEN) & c2_short & vol_ok & near
        # continuation: price has stayed on one side of the baseline for 7+ candles, fresh C1 again
        side_up = above.rolling(self.SEVEN).sum() == self.SEVEN
        side_dn = below.rolling(self.SEVEN).sum() == self.SEVEN
        cont_long = live & d["c1_up"] & side_up & c2_long
        cont_short = live & d["c1_dn"] & side_dn & c2_short

        d.loc[cont_long, ["enter_long", "enter_tag"]] = (1, "nnfx_cont")
        d.loc[base_long, ["enter_long", "enter_tag"]] = (1, "nnfx_base")
        d.loc[c1_long, ["enter_long", "enter_tag"]] = (1, "nnfx_c1")
        d.loc[cont_short, ["enter_short", "enter_tag"]] = (1, "nnfx_cont")
        d.loc[base_short, ["enter_short", "enter_tag"]] = (1, "nnfx_base")
        d.loc[c1_short, ["enter_short", "enter_tag"]] = (1, "nnfx_c1")
        return d

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        d = dataframe
        d.loc[d["c1_dn"] | d["base_dn"], ["exit_long", "exit_tag"]] = (1, "nnfx_exit")
        d.loc[d["c1_up"] | d["base_up"], ["exit_short", "exit_tag"]] = (1, "nnfx_exit")
        return d

    # ---------- trade management ----------
    def custom_stoploss(self, pair, trade, current_time, current_rate, current_profit,
                        after_fill, **kwargs) -> float | None:
        atr = self._entry_atr(trade)
        if atr is None:
            return None
        sign = -1 if trade.is_short else 1
        if trade.nr_of_successful_exits > 0:
            stop = trade.open_rate                                   # breakeven after TP1
        else:
            stop = trade.open_rate - sign * self._stop_dist(trade.open_rate, atr, trade.leverage)
        return stoploss_from_absolute(stop, current_rate, is_short=trade.is_short,
                                      leverage=trade.leverage)

    def adjust_trade_position(self, trade, current_time, current_rate, current_profit,
                              min_stake, max_stake, current_entry_rate, current_exit_rate,
                              current_entry_profit, current_exit_profit, **kwargs):
        """Take half off at +1 ATR (NNFX TP1). Never adds to a position."""
        if trade.nr_of_successful_exits > 0 or trade.has_open_orders:
            return None
        atr = self._entry_atr(trade)
        if atr is None:
            return None
        sign = -1 if trade.is_short else 1
        if sign * (current_exit_rate - trade.open_rate) >= self.TP1_ATR * atr:
            return -(trade.stake_amount / 2), "nnfx_tp1"
        return None

    def custom_exit(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        """Close the runner at +2 ATR (NNFX TP2), once TP1 has been taken."""
        reason = super().custom_exit(pair, trade, current_time, current_rate, current_profit, **kwargs)
        if reason:
            return reason
        if trade.nr_of_successful_exits == 0:
            return None
        atr = self._entry_atr(trade)
        if atr is None:
            return None
        sign = -1 if trade.is_short else 1
        if sign * (current_rate - trade.open_rate) >= self.TP2_ATR * atr:
            return "nnfx_tp2"
        return None
