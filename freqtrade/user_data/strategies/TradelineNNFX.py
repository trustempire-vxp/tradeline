"""
TradelineNNFX: rides big trends. Bot `nnfx`, long and short. Entries come from TradelineNNFXBase.

Close: the first sale makes the trade safe, the rest catches the whole trend.
  1. Stop 1.5 ATR from the entry (never wider than the 25% hard cap).
  2. At +1 ATR sell 25% and move the stop to the entry price. The stop also moves when 25% is below the minimum order.
  3. The rest has no target: it closes when a daily candle closes back across the baseline, or at the stop.
  4. Until +1 ATR is reached, an opposite Aroon cross also closes the trade.
Risk ~1% of the account per trade (NNFX uses 2%). NNFX itself sells half and also exits the rest on the Aroon cross;
README.md, "What we tested", has the comparison.
"""
from pandas import DataFrame

from freqtrade.strategy import stoploss_from_absolute

from TradelineNNFXBase import TradelineNNFXBase


class TradelineNNFX(TradelineNNFXBase):
    position_adjustment_enable = True
    max_entry_position_adjustment = 0  # never add to a position, only take partial profit

    STOP_ATR = 1.5                    # used by custom_stake_amount too (risk sizing)
    TP1_ATR = 1.0
    TP1_SHARE = 0.25                  # part sold at the first target

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """The baseline exit. The Aroon exit depends on the trade, so it is in custom_exit."""
        d = dataframe
        d.loc[d["base_dn"], ["exit_long", "exit_tag"]] = (1, "nnfx_exit")
        d.loc[d["base_up"], ["exit_short", "exit_tag"]] = (1, "nnfx_exit")
        return d

    # ---------- trade management ----------
    def _tp1_reached(self, trade) -> bool:
        """+1 ATR was reached, also when the trade was too small to sell a part of it."""
        return trade.nr_of_successful_exits > 0 or bool(trade.get_custom_data("tp1_reached"))

    def custom_exit(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        """Until the first target, an opposite Aroon cross closes the trade. After it, only the baseline or the stop."""
        reason = super().custom_exit(pair, trade, current_time, current_rate, current_profit, **kwargs)
        if reason:
            return reason
        if trade.has_open_orders or self._tp1_reached(trade):
            return None
        row = self._last_row(pair)
        if row is not None and row["c1_up" if trade.is_short else "c1_dn"]:
            return "nnfx_exit"
        return None

    def custom_stoploss(self, pair, trade, current_time, current_rate, current_profit,
                        after_fill, **kwargs) -> float | None:
        atr = self._entry_atr(trade)
        if atr is None:
            return None
        sign = -1 if trade.is_short else 1
        if self._tp1_reached(trade):
            stop = trade.open_rate                                   # breakeven after TP1
        else:
            stop = trade.open_rate - sign * self._stop_dist(trade.open_rate, atr, trade.leverage)
        return stoploss_from_absolute(stop, current_rate, is_short=trade.is_short,
                                      leverage=trade.leverage)

    def adjust_trade_position(self, trade, current_time, current_rate, current_profit,
                              min_stake, max_stake, current_entry_rate, current_exit_rate,
                              current_entry_profit, current_exit_profit, **kwargs):
        """Sell TP1_SHARE at +1 ATR. Never adds to a position."""
        if trade.nr_of_successful_exits > 0 or trade.has_open_orders:
            return None
        atr = self._entry_atr(trade)
        if atr is None:
            return None
        sign = -1 if trade.is_short else 1
        if sign * (current_exit_rate - trade.open_rate) >= self.TP1_ATR * atr:
            if not self._tp1_reached(trade):
                trade.set_custom_data("tp1_reached", True)
            return -(trade.stake_amount * self.TP1_SHARE), "nnfx_tp1"
        return None

    def take_profit(self, trade) -> tuple[float, float] | None:
        """For the app: the price adjust_trade_position waits for."""
        atr = trade.get_custom_data("entry_atr")                     # read only: _entry_atr() decides when it is set
        if not atr:
            return None
        sign = -1 if trade.is_short else 1
        return trade.open_rate + sign * self.TP1_ATR * atr, self.TP1_SHARE
