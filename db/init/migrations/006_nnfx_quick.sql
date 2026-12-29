-- 006: the bot nnfx-quick (TradelineNNFXQuick), and the drawdown limit of the bots on 100 coins.
-- Runs in the `trading` database as postgres, in one transaction (db/init/01-init.sh on a fresh volume, bin/migrate on
-- an existing server). db/init/02-bots.sh then creates its database, `freqtrade_nnfx_quick`.

-- Hidden from the app until it has results of its own: UPDATE control.bots SET public = true WHERE slug = 'nnfx-quick'.
INSERT INTO control.bots (slug, name, strategy, summary, description, risk_note, freqtrade_db, live, public, sort)
VALUES (
  'nnfx-quick',
  'NNFX Quick',
  'TradelineNNFXQuick',
  'Shorts daily downtrends on the top 100 coins and takes profit early.',
  'It finds trades the same way as NNFX Trend, once a day on the top ~100 Bybit USDT perpetuals, but only trades '
  'falling prices (short) and closes early. The whole trade closes at 1 daily ATR of profit, at a stop-loss 2 daily '
  'ATRs away, or after 10 days. The target is nearer than the stop, so it wins more often than it loses, but one '
  'full loss costs about two wins. It tends to lose while the market rises. Each trade risks about 1% of the '
  'account, at 1x leverage. New entries pause around major economic releases, after sudden market moves and when '
  'the AI news analyst vetoes them.',
  'Past results do not guarantee future returns, and trading crypto futures can lose money. '
  'Trade Centar shows information, not financial advice.',
  'freqtrade_nnfx_quick',
  false,
  false,
  15
);

-- These bots stop at a 25% drawdown instead of 10%: in backtests they fell 10% to 28%, so 10% would stop them often,
-- and each stop needs a manual reset. 25% would have stopped nnfx in one of three periods (2023-04). Demo money only:
-- choose the limit again before live = true.
UPDATE control.bot_state SET max_drawdown_pct = 25 WHERE bot IN ('nnfx', 'momentum');

-- 02-bots.sh would create a missing row with the default 10%, so the rows are made here, with the startup trip it
-- gives a new bot and momentum's capital (nnfx's on a fresh volume, where momentum has no row yet either).
WITH new AS (
  INSERT INTO control.bot_state (bot, capital_usdt, max_drawdown_pct)
  SELECT b.slug, (SELECT capital_usdt FROM control.bot_state WHERE bot IN ('momentum', 'nnfx') ORDER BY bot LIMIT 1), 25
  FROM control.bots b
  WHERE b.slug IN ('momentum', 'nnfx-quick') AND NOT EXISTS (SELECT 1 FROM control.bot_state s WHERE s.bot = b.slug)
  RETURNING bot
)
INSERT INTO control.trips (bot, rule, reason, clears_at)
SELECT bot, 'startup', 'new bot, waiting for first healthy watchdog run', now() FROM new;
