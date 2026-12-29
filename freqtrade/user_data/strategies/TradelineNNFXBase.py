"""
TradelineNNFXBase: the entry signals both NNFX bots share, a No Nonsense Forex (NNFX) style 5-indicator system adapted
to crypto perps. It doesn't close trades, so no bot runs it. Its strategies differ only in the close:
  - TradelineNNFX       rides big trends: many small losses, a few big wins
  - TradelineNNFXQuick  takes profit early: many small wins, a few bigger losses

Daily candles, top ~100 Bybit USDT perps. Safety and position size come from TradelineBase.

  1. Baseline       Kijun-sen(26): only long above it, only short below it
  2. Confirmation 1 Aroon(14) cross: the usual trigger
  3. Confirmation 2 +DI/-DI(14): must agree with C1
  4. "Volume"       ADX(14) > 20: no entries in dead, choppy markets

Entries (NNFX rules):
  - nnfx_c1:   fresh C1 signal, price on the right side of the baseline, C2 + volume agree,
               price no more than 1 ATR from the baseline
  - nnfx_base: price crosses the baseline while C1 already points that way (C1 flipped within
               the last 7 candles: the "7-candle rule"), C2 + volume agree, within 1 ATR
  - nnfx_cont: continuation: after the trend is established, a fresh C1 signal in the same
               direction with price still on the right side (no volume / 1-ATR rule)
"""
import talib.abstract as ta
from pandas import DataFrame

from TradelineBase import TradelineBase


class TradelineNNFXBase(TradelineBase):
    timeframe = "1d"
    startup_candle_count = 120       # ADX(14) needs ~100 daily candles to settle
    stoploss = -0.25                  # hard cap; the real stop comes from custom_stoploss

    KIJUN = 26
    AROON = 14
    DMI = 14
    ADX_MIN = 20
    SEVEN = 7                         # 7-candle rule
    MAX_DIST_ATR = 1.0                # 1-ATR rule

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
        d["atr_d"] = ta.ATR(d, timeperiod=14)          # read by TradelineBase's sizing code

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
