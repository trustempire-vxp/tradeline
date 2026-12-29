#!/bin/sh
# Sets up every bot in control.bots that isn't set up yet. Safe to run again.
#   - its Freqtrade database (owner freqtrade), readable by watchdog (P&L) and reporter (API)
#   - its kill-switch row in control.bot_state, ON with a startup trip until the watchdog's first healthy run. A row that
#     is not enabled gets none: a bot without this row can't open trades, and an unused bot shows up in no report
# Runs inside the postgres container: on a fresh volume right after 01-init.sh (the image runs
# /docker-entrypoint-initdb.d/*.sh in name order), and from bin/migrate on an existing server.
set -eu
q() { psql -X -q -v ON_ERROR_STOP=1 -U postgres "$@"; }

# control.bots checks freqtrade_db against ^[a-z][a-z0-9_]{1,62}$, so quoting it as "$db" is safe.
for db in $(q -d trading -At -c "SELECT freqtrade_db FROM control.bots ORDER BY sort, slug"); do
  if [ -z "$(q -d postgres -At -c "SELECT 1 FROM pg_database WHERE datname = '$db'")" ]; then
    q -d postgres -c "CREATE DATABASE \"$db\" OWNER freqtrade"
    echo "created database $db"
  fi
  q -d postgres \
    -c "REVOKE ALL ON DATABASE \"$db\" FROM PUBLIC" \
    -c "GRANT CONNECT ON DATABASE \"$db\" TO freqtrade, watchdog, reporter"
  # Freqtrade creates its own tables on first start: read access to future tables, and to any made already.
  q -d "$db" \
    -c "REVOKE CREATE ON SCHEMA public FROM PUBLIC" \
    -c "GRANT USAGE ON SCHEMA public TO watchdog, reporter" \
    -c "ALTER DEFAULT PRIVILEGES FOR ROLE freqtrade IN SCHEMA public GRANT SELECT ON TABLES TO watchdog, reporter" \
    -c "GRANT SELECT ON ALL TABLES IN SCHEMA public TO watchdog, reporter"
done

q -d trading -v capital="${CAPITAL_USDT:-1000}" <<'SQL'
WITH new AS (
  INSERT INTO control.bot_state (bot, capital_usdt)
  SELECT b.slug, :'capital'::numeric FROM control.bots b
  WHERE b.enabled AND NOT EXISTS (SELECT 1 FROM control.bot_state s WHERE s.bot = b.slug)
  RETURNING bot
)
INSERT INTO control.trips (bot, rule, reason, clears_at)
SELECT bot, 'startup', 'new bot, waiting for first healthy watchdog run', now() FROM new;
SQL
