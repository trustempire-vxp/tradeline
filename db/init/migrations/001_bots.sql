-- 001: bot registry. One row per trading bot; the API lists them and serves each bot's trades from
-- its own Freqtrade database. Runs in the `trading` database as postgres, in one transaction
-- (db/init/01-init.sh on a fresh volume, bin/migrate on an existing server).

CREATE TABLE control.bots (
  slug          text PRIMARY KEY CHECK (slug ~ '^[a-z][a-z0-9-]{1,30}$'),  -- in URLs and store products: never rename
  name          text NOT NULL,
  strategy      text NOT NULL,              -- Freqtrade strategy class
  summary       text NOT NULL,              -- one line for the bot list
  description   text NOT NULL,              -- how it trades, a short paragraph
  risk_note     text,
  freqtrade_db  text NOT NULL UNIQUE,       -- database holding this bot's Freqtrade tables
  exchange      text NOT NULL DEFAULT 'bybit',
  live          boolean NOT NULL DEFAULT false,  -- false: Freqtrade dry run (demo money)
  public        boolean NOT NULL DEFAULT true,   -- false: hidden from the app
  sort          integer NOT NULL DEFAULT 100,    -- list order, lowest first
  created_at    timestamptz NOT NULL DEFAULT now()
);

GRANT SELECT ON control.bots TO reporter;

-- Momentum Rotation. Its Freqtrade (service freqtrade-momentum) starts with an empty database,
-- `freqtrade_momentum`, which db/init/02-bots.sh creates. The Freqtrade that already ran (database `freqtrade`)
-- trades TradelineNNFX and becomes bot nnfx in 002.
INSERT INTO control.bots (slug, name, strategy, summary, description, risk_note, freqtrade_db, live, sort)
VALUES (
  'momentum',
  'Momentum Rotation',
  'TradelineStrategy',
  'Holds the 5 strongest coins long when Bitcoin trends up, and shorts the 5 weakest when it does not.',
  'Once a day (00:00 UTC) it ranks the top ~100 Bybit USDT perpetuals by 24h volume on their 7- and 30-day '
  'return against BTC. When BTC''s 30-day average is above its 90-day average it holds the 5 strongest coins '
  'long; otherwise it shorts the 5 weakest. A position closes when the coin drops out of the top 15, the trend '
  'flips, or its stop-loss hits (2.5x daily ATR, trailing after 3 ATR of profit). Each trade risks about 1% of '
  'the account, at 1x leverage on 4h candles. New entries pause around major economic releases, after sudden '
  'market moves and when the AI news analyst vetoes them.',
  'Past results do not guarantee future returns, and trading crypto futures can lose money. '
  'Trade Centar shows information, not financial advice.',
  'freqtrade_momentum',
  false,
  20
);
