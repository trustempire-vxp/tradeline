-- 004: Momentum Rotation no longer shorts, so its texts in the app change. Its strategy class is now called
-- TradelineMomentum (was TradelineStrategy). Runs in the `trading` database as postgres,
-- in one transaction (db/init/01-init.sh on a fresh volume, bin/migrate on an existing server). Apply it together with
-- the restart of freqtrade-momentum that loads the new TradelineMomentum.

UPDATE control.bots SET
  strategy = 'TradelineMomentum',
  summary = 'Buys the strongest coins while Bitcoin trends up, and waits in cash when it does not.',
  description =
    'Once a day (00:00 UTC) it ranks the top ~100 Bybit USDT perpetuals by 24h volume on their 7- and 30-day '
    'return against BTC. When BTC''s 30-day average is above its 90-day average it buys coins ranked 1 to 5 that are '
    'also above their own 25-day average; otherwise it buys nothing. A position closes when the coin drops out of the '
    'top 15, Bitcoin''s trend turns down, or its stop-loss hits (2.5x daily ATR, trailing after 3 ATR of profit). '
    'Each trade risks about 1% of the account, at 1x leverage on 4h candles. New entries pause around major economic '
    'releases, after sudden market moves and when the AI news analyst vetoes them.'
WHERE slug = 'momentum';
