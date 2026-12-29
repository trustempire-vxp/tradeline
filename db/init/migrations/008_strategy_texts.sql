-- 008: texts for the Strategies tab of the app. The descriptions no longer name the exchange and speak of signals, and
-- the new column `exit_note` says how a signal closes. Runs in the `trading` database as postgres, in one transaction
-- (db/init/01-init.sh on a fresh volume, bin/migrate on an existing server). The API also works without the column, so
-- it can be updated before or after this.

ALTER TABLE control.bots ADD COLUMN exit_note text;   -- one or two sentences: how a signal closes

UPDATE control.bots SET
  description =
    'Once a day it checks the ~100 most traded USDT perpetuals on daily candles with a No Nonsense Forex style '
    'system: a baseline (Kijun-sen 26) sets the direction, an Aroon cross triggers the signal, the directional '
    'index must agree and ADX must be above 20, so it stays out of flat, choppy markets. It enters only near the '
    'baseline. The stop-loss sits 1.5x daily ATR away; at 1 ATR of profit it closes a quarter and moves the stop to '
    'the entry price. The rest has no target: it rides the trend until a day closes back across the baseline. Each '
    'signal risks about 1% of the account, at 1x leverage. New signals pause around major economic releases, after '
    'sudden market moves and when the AI news analyst vetoes them.',
  exit_note =
    'At the take profit a quarter of the position closes and the stop-loss moves to the entry price. What is left '
    'closes when the trend ends or at the stop-loss.'
WHERE slug = 'nnfx';

UPDATE control.bots SET
  description =
    'It finds signals the same way as NNFX Trend, once a day on the ~100 most traded USDT perpetuals, but only for '
    'falling prices (short), and it closes them early. The whole signal closes at 1 daily ATR of profit, at a '
    'stop-loss 2 daily ATRs away, or after 10 days. The target is nearer than the stop, so it wins more often than it '
    'loses, but one full loss costs about two wins. It tends to lose while the market rises. Each signal risks about '
    '1% of the account, at 1x leverage. New signals pause around major economic releases, after sudden market moves '
    'and when the AI news analyst vetoes them.',
  exit_note =
    'The whole signal closes at the take profit or at the stop-loss. After 10 days it closes at the current price.'
WHERE slug = 'nnfx-quick';

UPDATE control.bots SET
  description =
    'Once a day (00:00 UTC) it ranks the ~100 most traded USDT perpetuals on their 7- and 30-day return against BTC. '
    'When BTC''s 30-day average is above its 90-day average it buys coins ranked 1 to 5 that are also above their own '
    '25-day average; otherwise it buys nothing. A signal closes when the coin drops out of the top 15, Bitcoin''s '
    'trend turns down, or its stop-loss hits (2.5x daily ATR, trailing after 3 ATR of profit). Each signal risks about '
    '1% of the account, at 1x leverage on 4h candles. New signals pause around major economic releases, after sudden '
    'market moves and when the AI news analyst vetoes them.',
  exit_note =
    'There is no fixed take profit. The signal closes when the coin is no longer among the strongest, when Bitcoin''s '
    'trend turns down, or at the stop-loss, which follows the price once the signal is well in profit.'
WHERE slug = 'momentum';

UPDATE control.bots SET
  description =
    'It follows only BTC, ETH, XRP, LINK, SOL and TRX, on 4h candles. When a coin in an uptrend (30-day average above '
    'its 90-day average) falls 2 daily ATRs below its 20-day average, it waits for the first candle that closes above '
    'the high of the one before and buys. The signal closes when the price is back at the 20-day average, at a '
    'stop-loss 2 daily ATRs away, or after 10 days. Signals are rare, about one or two a month, and often come in '
    'several coins at once because they fall together. Each signal risks about 1% of the account, at 1x leverage. New '
    'signals pause around major economic releases, after sudden market moves and when the AI news analyst vetoes them.',
  exit_note =
    'The whole signal closes when the price is back at its 20-day average, so the take profit changes with every '
    'candle. It also closes at the stop-loss or after 10 days.'
WHERE slug = 'reversal';
