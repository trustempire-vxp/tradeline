-- 005: NNFX Trend sells 25% at the first target and lets the rest ride the trend, so its description in the app
-- changes. Runs in the `trading` database as postgres, in one transaction (db/init/01-init.sh on a fresh volume,
-- bin/migrate on an existing server). Apply it together with the restart of freqtrade that loads the new TradelineNNFX.

UPDATE control.bots SET
  description =
    'Once a day it checks the top ~100 Bybit USDT perpetuals on daily candles with a No Nonsense Forex style '
    'system: a baseline (Kijun-sen 26) sets the direction, an Aroon cross triggers the trade, the directional '
    'index must agree and ADX must be above 20, so it stays out of flat, choppy markets. It enters only near the '
    'baseline. The stop-loss sits 1.5x daily ATR away; at 1 ATR of profit it sells a quarter and moves the stop to '
    'the entry price. The rest has no target: it rides the trend until a day closes back across the baseline. Each '
    'trade risks about 1% of the account, at 1x leverage. New entries pause around major economic releases, after '
    'sudden market moves and when the AI news analyst vetoes them.'
WHERE slug = 'nnfx';
