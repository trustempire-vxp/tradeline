-- 007: the bot reversal (TradelineReversal), six major coins. Runs in the `trading` database as postgres, in one
-- transaction (db/init/01-init.sh on a fresh volume, bin/migrate on an existing server). db/init/02-bots.sh then
-- creates its database, `freqtrade_reversal`, and its kill-switch row with the default limits.

-- Hidden from the app until it has results of its own: UPDATE control.bots SET public = true WHERE slug = 'reversal'.
INSERT INTO control.bots (slug, name, strategy, summary, description, risk_note, freqtrade_db, live, public, sort)
VALUES (
  'reversal',
  'Major Coins Reversal',
  'TradelineReversal',
  'Buys deep dips in an uptrend on six major coins and sells when the price is back at its average.',
  'It trades only BTC, ETH, XRP, LINK, SOL and TRX, on 4h candles. When a coin in an uptrend (30-day average above '
  'its 90-day average) falls 2 daily ATRs below its 20-day average, it waits for the first candle that closes above '
  'the high of the one before and buys. The trade closes when the price is back at the 20-day average, at a stop-loss 2 '
  'daily ATRs away, or after 10 days. It trades rarely, about one or two trades a month, and often in several coins at '
  'once because they fall together. Each trade risks about 1% of the account, at 1x leverage. New entries pause around '
  'major economic releases, after sudden market moves and when the AI news analyst vetoes them.',
  'Past results do not guarantee future returns, and trading crypto futures can lose money. '
  'Trade Centar shows information, not financial advice.',
  'freqtrade_reversal',
  false,
  false,
  30
);
