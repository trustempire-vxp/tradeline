-- 002: a kill switch per bot, and the bot nnfx (TradelineNNFX). nnfx is the Freqtrade that already ran: database
-- `freqtrade`, its trades and its kill-switch state (peak equity, trips, history) move to it. Runs in the `trading`
-- database as postgres, in one transaction. db/init/02-bots.sh then creates momentum's new database and
-- kill-switch row (bin/migrate runs it after the migrations; a fresh volume runs it after 01-init.sh).
--
-- Until freqtrade and watchdog are rebuilt with the matching code, their old queries (`where id = 1`) fail.
-- Both fail closed: Freqtrade blocks new entries, the watchdog stops pinging Healthchecks.

-- ---------- registry ----------
ALTER TABLE control.bots
  ADD COLUMN enabled boolean NOT NULL DEFAULT true,  -- its Freqtrade runs on this server; the watchdog watches it
  ADD CONSTRAINT bots_freqtrade_db_check CHECK (freqtrade_db ~ '^[a-z][a-z0-9_]{1,62}$');

-- ---------- nnfx: the Freqtrade that already runs ----------
INSERT INTO control.bots (slug, name, strategy, summary, description, risk_note, freqtrade_db, live, sort)
VALUES (
  'nnfx',
  'NNFX Trend',
  'TradelineNNFX',
  'Follows daily trends on the top 100 coins with a five-indicator system, long and short.',
  'Once a day it checks the top ~100 Bybit USDT perpetuals on daily candles with a No Nonsense Forex style '
  'system: a baseline (Kijun-sen 26) sets the direction, an Aroon cross triggers the trade, the directional '
  'index must agree and ADX must be above 20, so it stays out of flat, choppy markets. It enters only near the '
  'baseline. The stop-loss sits 1.5x daily ATR away; at 1 ATR of profit it takes half off and moves the stop to '
  'break-even, and the rest runs until the trend signal flips. Each trade risks about 1% of the account, at 1x '
  'leverage. New entries pause around major economic releases, after sudden market moves and when the AI news '
  'analyst vetoes them.',
  'Past results do not guarantee future returns, and trading crypto futures can lose money. '
  'Trade Centar shows information, not financial advice.',
  'freqtrade',
  false,
  10
);

-- ---------- kill switch: one row per bot (was a single row with id = 1) ----------
ALTER TABLE control.bot_state ADD COLUMN bot text REFERENCES control.bots (slug);
UPDATE control.bot_state SET bot = 'nnfx';
ALTER TABLE control.bot_state
  DROP CONSTRAINT bot_state_pkey,
  DROP COLUMN id,
  ALTER COLUMN bot SET NOT NULL,
  ADD PRIMARY KEY (bot);

-- trips: a rule is active per bot
ALTER TABLE control.trips ADD COLUMN bot text REFERENCES control.bots (slug);
UPDATE control.trips SET bot = 'nnfx';
ALTER TABLE control.trips
  DROP CONSTRAINT trips_pkey,
  ALTER COLUMN bot SET NOT NULL,
  ADD PRIMARY KEY (bot, rule);

ALTER TABLE control.kill_switch_log ADD COLUMN bot text REFERENCES control.bots (slug);
UPDATE control.kill_switch_log SET bot = 'nnfx';
ALTER TABLE control.kill_switch_log ALTER COLUMN bot SET NOT NULL;

-- the watchdog loops over the registry
GRANT SELECT ON control.bots TO watchdog;
