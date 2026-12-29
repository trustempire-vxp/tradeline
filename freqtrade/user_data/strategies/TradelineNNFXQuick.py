"""
TradelineNNFXQuick: takes profit early and wins often. Short only. Entries come from TradelineNNFXBase.

Close, whichever comes first:
  1. Target: the whole trade closes at +1 ATR.
  2. Stop: 2 ATR from the entry (never wider than the 25% hard cap). It never moves.
  3. After 10 days the trade closes at the current price.
The target is nearer than the stop, so more trades win than lose (57% to 69% in backtests), and one full stop costs
about two wins.

Short only: falls are fast, so shorts reach the target often enough. Longs lost money with every early target we tried
(README.md, "What we tested"). In a rising market this bot loses, and it also lost 3.6% on 2022-03 to 2023-06, prices it
wasn't built on. Demo money only. Risk ~1% of the account per trade.
"""
from datetime import timedelta

from pandas import DataFrame

from freqtrade.strategy import stoploss_from_absolute

from TradelineNNFXBase import TradelineNNFXBase


class TradelineNNFXQuick(TradelineNNFXBase):
    use_custom_roi = True             # the target

    STOP_ATR = 2.0                    # used by custom_stake_amount too (risk sizing)
    TARGET_ATR = 1.0
    MAX_DAYS = 10

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        d = super().populate_entry_trend(dataframe, metadata)
        d["enter_long"] = 0
        return d

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        return dataframe              # no signal exit: target, stop and time limit are below

    # ---------- trade management ----------
    def custom_roi(self, pair, trade, current_time, trade_duration, entry_tag, side, **kwargs) -> float | None:
        """The target as a profit ratio. Freqtrade counts profit after fees, so they come off."""
        atr = self._entry_atr(trade)
        if atr is None:
            return None
        return self.TARGET_ATR * atr / trade.open_rate - trade.fee_open - trade.fee_close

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
            return None
        sign = -1 if trade.is_short else 1
        stop = trade.open_rate - sign * self._stop_dist(trade.open_rate, atr, trade.leverage)
        return stoploss_from_absolute(stop, current_rate, is_short=trade.is_short, leverage=trade.leverage)

    def take_profit(self, trade) -> tuple[float, float] | None:
        """For the app: the target of custom_roi as a price."""
        atr = trade.get_custom_data("entry_atr")  # read only: _entry_atr() decides when it is set
        if not atr:
            return None
        sign = -1 if trade.is_short else 1
        return trade.open_rate + sign * self.TARGET_ATR * atr, 1.0
