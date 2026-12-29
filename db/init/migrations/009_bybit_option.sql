-- 009: the option to trade a strategy on Bybit too, switched off. Each strategy gets a second row in control.bots,
-- `<slug>-bybit`: the same rules in a second Freqtrade with the owner's Bybit key and its own database. The first row
-- stays a simulation, and signals and statistics come only from it. `bin/bybit` switches a row on and off. Runs in the
-- `trading` database as postgres, in one transaction (db/init/01-init.sh on a fresh volume, bin/migrate on an existing
-- server). db/init/02-bots.sh then creates the four empty databases. The API also works without the new column.

ALTER TABLE control.bots
  ADD COLUMN trades_for text REFERENCES control.bots (slug),   -- the strategy this row trades on Bybit; NULL: a strategy
  -- The API and bin/bybit rely on the name, and such a row is never a strategy of its own in the app.
  ADD CONSTRAINT bots_bybit_slug_check CHECK ((trades_for IS NULL) = (slug !~ '-bybit$') AND slug = trades_for || '-bybit'),
  ADD CONSTRAINT bots_bybit_hidden_check CHECK (trades_for IS NULL OR NOT public);

-- A subscription is always to the strategy, so it can't name one of these rows.
ALTER TABLE control.entitlements
  ADD CONSTRAINT entitlements_no_bybit_check CHECK (bot_slug !~ '-bybit$');

INSERT INTO control.bots (slug, name, strategy, summary, description, freqtrade_db, live, public, enabled, sort, trades_for)
SELECT slug || '-bybit', name || ' on Bybit', strategy,
       'Trades ' || name || ' on the owner''s Bybit account.',
       'Not shown in the app. Its trades and orders appear under the strategy while it is switched on (bin/bybit).',
       'freqtrade_' || replace(slug, '-', '_') || '_bybit', false, false, false, sort + 100, slug
FROM control.bots
WHERE slug IN ('nnfx', 'nnfx-quick', 'momentum', 'reversal');
