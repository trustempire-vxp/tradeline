# Strategies

One file per strategy. Everything the bots share (safety checks, protections, position size) is in one base class.
A file whose name ends in `Base` holds shared parts and is never run by a bot.

| File | Bot | Holds |
|---|---|---|
| `TradelineBase.py` | none | kill switch, vetoes, blackouts, real-money guard, price guard, protections, leverage, position size |
| `TradelineNNFXBase.py` | none | the NNFX entry signals (five indicators, daily candles), shared by the two below |
| `TradelineNNFX.py` | `nnfx` | NNFX that rides big trends: many small losses, a few big wins |
| `TradelineNNFXQuick.py` | `nnfx-quick` | NNFX that takes profit early: more wins than losses, short only |
| `TradelineMomentum.py` | `momentum` | momentum rotation, long only, 4h candles |
| `TradelineReversal.py` | `reversal` | buys deep dips in an uptrend on BTC, ETH, XRP, LINK, SOL and TRX, 4h candles |

A change in `TradelineBase.py` affects every bot, one in `TradelineNNFXBase.py` both NNFX bots, one in another file only
its own bot. Restart what you changed:
`docker compose restart freqtrade` (nnfx) or `freqtrade-<slug>`; every bot that uses it after a change in a base.

Keep the files flat in this folder: Freqtrade puts only a strategy's own folder on the import path, so one in a
subfolder can't import `TradelineBase`. Don't rename a class that has run: its name is in `compose.yaml`, in
`control.bots` and on its trades. (`TradelineMomentum` was `TradelineStrategy` until it was renamed in all three.)

## Rules for a strategy

`freqtrade/test_strategies.py` checks these.

1. The file is named after its class, and the class extends `TradelineBase`, directly or through one shared `*Base`
   class.
2. It sets `timeframe`, `startup_candle_count`, `stoploss` (the hard cap, held on Bybit) and `STOP_ATR` (the initial
   stop in daily ATRs).
3. `populate_indicators` adds `atr_d`, the daily ATR in price units. Position size and stops read it. If it or
   `STOP_ATR` is missing, Freqtrade only logs an error and trades its default stake (the account divided by
   `max_open_trades`), so the trade no longer risks 1%.
4. It never defines `confirm_trade_entry`, `bot_loop_start`, `leverage`, `protections` or `custom_stake_amount`.
5. If it defines `custom_exit` or `informative_pairs`, that calls `super()` and keeps the result.

## Add a strategy

1. Create `TradelineExample.py` (your name instead of `Example`):

   ```python
   """TradelineExample: the idea in a few lines. Bot `example`. Safety and sizing come from TradelineBase."""
   import talib.abstract as ta
   from pandas import DataFrame

   from freqtrade.strategy import stoploss_from_absolute

   from TradelineBase import TradelineBase


   class TradelineExample(TradelineBase):
       timeframe = "1d"
       startup_candle_count = 120
       stoploss = -0.20
       STOP_ATR = 2.0

       def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
           dataframe["atr_d"] = ta.ATR(dataframe, timeperiod=14)   # daily candles; scale it on other timeframes
           return dataframe

       def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
           return dataframe   # set enter_long / enter_short and enter_tag

       def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
           return dataframe   # set exit_long / exit_short and exit_tag

       def custom_stoploss(self, pair, trade, current_time, current_rate, current_profit,
                           after_fill, **kwargs) -> float | None:
           atr = self._entry_atr(trade)
           if atr is None:
               return None
           sign = -1 if trade.is_short else 1
           stop = trade.open_rate - sign * self._stop_dist(trade.open_rate, atr, trade.leverage)
           return stoploss_from_absolute(stop, current_rate, is_short=trade.is_short, leverage=trade.leverage)
   ```

2. Run the rules check from the repo root: `python3 -m pytest freqtrade` (needs only `pytest`).
3. Backtest it on the server: `STRATEGY=TradelineExample bin/backtest`.
4. Give it a bot: "To add another bot" in the main [README](../../../README.md).

## What we tested

December 2026, Freqtrade 2026.11, 1x leverage, no limit on open trades, 94 coins (six for reversal). Rules were chosen
on data up to 2025-08, and each new version then ran once on 2025-09 to 2026-12 ("unseen"). The old rules had been run
on that period before, on 30 coins with 5 slots, and `nnfx` has now had seven new versions on it, so a good result there
may be partly luck. Don't tune on it: a new idea needs new data, so test it on demo money.

| Strategy | Chosen on: profit, max drawdown | Unseen: profit, max drawdown |
|---|---|---|
| `nnfx`, sells 50%, Aroon or baseline exit (old) | +53.1%, 22.2% | +43.2%, 21.0% |
| `nnfx`, sells 25%, then only the baseline exit (new) | +89.4%, 19.3% | +52.8%, 13.3% |
| `nnfx`, old, shorts close the second half at +2 ATR | +86.1%, 21.1% | +42.8%, 21.9% |
| `nnfx`, new close, only `nnfx_base` entries (rejected) | +140.9%, 10.0% | +20.9%, 20.3% |
| NNFX quick, short only (new) | +43.4%, 18.1% | +41.2%, 16.2% |
| `momentum`, with shorts (old) | -4.6%, 34.6% | -17.9%, 32.9% |
| `momentum`, long only (new) | +9.8%, 26.4% | +3.9%, 13.2% |
| `reversal` | +21.8%, 3.3% | -3.0%, 6.9% |

The new `nnfx` close had more losing months than the old one (13 of 26, then 9 of 16; old 10 and 8), but smaller ones.
Its profit still comes from a few big trades: without the best two, the first period loses 16% (old: 21%).

Keep all three `nnfx` entries. `nnfx_cont` lost money in the first period (282 trades, -240 USDT) but was the best entry
in the unseen one (208 trades, +246 USDT, 58% winners), so removing it only fitted the past.

NNFX quick won 69% of its trades in the first period and 67% in the unseen one, but 57% on the older prices below, where
it lost money. In the first period it doesn't lean on a few big trades: without the best ten it still makes 37%. Longs
lost money with every early target (0.5 to 1.5 ATR, stops 1.5 to 3 ATR); with longs added it made -6.1%. It depends on
falling prices: over both periods it lost 0.9% in an average month when Bitcoin rose and made 5.2% when it fell.
Backtest both NNFX bots with `--timeframe-detail 4h` (`bin/backtest` does), because one daily candle can touch both
the target and the stop.

### Older prices

The current rules, run once on the 40 coins that already traded then, after all choices were made. Momentum is from
2022-01 and the average of its six possible rebalance hours, the others are from 2022-03; all end 2023-06.

| Strategy | Profit, max drawdown | Trades, winners |
|---|---|---|
| `nnfx` | +4.0%, 26.3% | 310, 44% |
| NNFX quick | -3.6%, 9.8% | 221, 57% |
| `momentum` | -14.4%, 18.5% | 110, 35% |
| `reversal`, on all coins | -6.9%, 13.4% | 100, 46% |

- NNFX quick failed the test set before the run (at least 60% winners and a profit). It made only 0.3% in an average
  month when Bitcoin fell, so falling prices alone aren't enough. Keep it hidden until its demo trades pass that test.
- `nnfx` only about broke even: four trades still open on the last day made 173 USDT, all the others together lost 132.
  7 of 16 months lost money, the worst 11.9%.
- `nnfx` reached a 27.9% drawdown with open trades counted, so its 25% limit would have stopped it on 2023-04-07.
- `momentum` lost at all six hours.
- `reversal` was built on six coins. On 88 others in 2023-07 to 2025-08 it made 17.7% (212 trades, 59% winners) and beat
  random entries in the same uptrends. On the older prices it was no better than random. It runs on demo
  money to collect new results; that isn't a sign it works.

### Rejected

On 2023-07 to 2025-08, before the unseen run:

- `nnfx`: a trailing stop, a Heiken Ashi exit, and closing the second half at +2 ATR on both sides all lost money.
  Selling 75% or 100% at the first target, or 60% with the stop left in place, made less than 50%. Selling nothing until
  the price doubled, then taking the stake out, made less than selling 25%. Never selling a part made more, but leaned
  the most on two trades.
- `nnfx` entries, without `nnfx_cont`: ADX above 25, ADX rising, volume above its 20-day average, or trading only in
  Bitcoin's direction. Fewer trades, but 42% to 47% winners (now 43%) and less profit.
- `momentum`: ranks 1 to 10, 15 or 20 and other Bitcoin filters had deeper drawdowns; other look-backs didn't hold up
  across years or with slightly different values. Selling 25% at +1 ATR, and then also riding until the coin's own
  25-day average, beat today's rules at only 3 of the 6 rebalance hours. Shorts closed like NNFX quick lost at all six.

All backtests ran with the protections in `TradelineBase`. The `MaxDrawdown` pause adds up the results of the trades
closed in a day, not the account's loss, so with many trades open it pauses new entries more often than its 8% suggests:
34 times for `nnfx` in the first period, 10 for NNFX quick. Counting the account's loss instead made less for `nnfx`
(+67.9%, 21.5% drawdown) and slightly more for quick (+47.9%, 17.5%).

These backtests leave out the kill switch, news blackouts, vetoes and slippage. The kill switch counts open trades too:
with the default 10% drawdown limit it would have stopped the new `nnfx` on 2025-11-11 in the unseen period. The coin
list is today's most traded coins, so coins that died are missing and the results are too good.
