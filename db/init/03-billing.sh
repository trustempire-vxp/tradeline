#!/bin/sh
# The `billing` role: the API's RevenueCat webhook and account deletion write control.entitlements with it, and it can do nothing else
# (the API's other queries keep the read-only `reporter` role). Safe to run again; also sets a changed password.
# bin/migrate runs it with PG_BILLING_PASSWORD from .env. The postgres service doesn't get that variable, so adding
# it never restarts the database the bots trade on: a fresh volume skips this until bin/migrate runs.
set -eu
if [ -z "${PG_BILLING_PASSWORD:-}" ]; then
  echo "billing role skipped: run bin/gen-secrets, then bin/migrate (only needed for subscriptions)"
  exit 0
fi
psql -X -q -v ON_ERROR_STOP=1 -U postgres -d trading -v pw="$PG_BILLING_PASSWORD" <<'SQL'
SELECT 'CREATE ROLE billing LOGIN' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'billing') \gexec
ALTER ROLE billing PASSWORD :'pw';
GRANT CONNECT ON DATABASE trading TO billing;
GRANT USAGE ON SCHEMA control TO billing;
GRANT SELECT (slug) ON control.bots TO billing;
GRANT SELECT, INSERT, UPDATE, DELETE ON control.entitlements TO billing;
SQL
