-- 010: the app's "Show demo trades" switch, one per subscription. It only decides whether the app shows a strategy's
-- Trades tab while the owner trades it on Bybit with demo money. It never starts or stops trading (bin/bybit does).
-- It is part of the subscription's row, so a renewal keeps it and deleting the account deletes it. The API (role
-- `billing`) may already update this table and `reporter` may read it: their grants cover new columns. Runs in the
-- `trading` database as postgres, in one transaction (db/init/01-init.sh on a fresh volume, bin/migrate on an existing
-- server). The API also works without the new column: every switch is off then.

ALTER TABLE control.entitlements
  ADD COLUMN show_demo_trades boolean NOT NULL DEFAULT false;
