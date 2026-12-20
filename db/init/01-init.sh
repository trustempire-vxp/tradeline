#!/bin/sh
# Runs once, on the first start of an empty Postgres volume.
# Creates one role per service, three databases, the trading schema and all grants. 02-bots.sh then adds
# the Freqtrade database of every further bot in control.bots.
set -eu

psql -v ON_ERROR_STOP=1 -U postgres \
  -v ft="$PG_FREQTRADE_PASSWORD" -v guard="$PG_GUARD_PASSWORD" \
  -v wd="$PG_WATCHDOG_PASSWORD" -v news="$PG_NEWS_PASSWORD" \
  -v an="$PG_ANALYST_PASSWORD" -v rep="$PG_REPORTER_PASSWORD" \
  -v n8n="$PG_N8N_PASSWORD" <<'SQL'
CREATE ROLE freqtrade LOGIN PASSWORD :'ft';
CREATE ROLE guard     LOGIN PASSWORD :'guard';
CREATE ROLE watchdog  LOGIN PASSWORD :'wd';
CREATE ROLE news      LOGIN PASSWORD :'news';
CREATE ROLE analyst   LOGIN PASSWORD :'an';
CREATE ROLE reporter  LOGIN PASSWORD :'rep';
CREATE ROLE n8n       LOGIN PASSWORD :'n8n';

CREATE DATABASE freqtrade OWNER freqtrade;
CREATE DATABASE trading   OWNER postgres;
CREATE DATABASE n8n       OWNER n8n;

REVOKE ALL ON DATABASE freqtrade FROM PUBLIC;
REVOKE ALL ON DATABASE trading   FROM PUBLIC;
REVOKE ALL ON DATABASE n8n       FROM PUBLIC;
GRANT CONNECT ON DATABASE freqtrade TO freqtrade, watchdog, reporter;
GRANT CONNECT ON DATABASE trading   TO guard, watchdog, news, analyst, reporter;
GRANT CONNECT ON DATABASE n8n       TO n8n;
SQL

# Freqtrade creates its own tables on first start; give read access to future tables.
psql -v ON_ERROR_STOP=1 -U postgres -d freqtrade <<'SQL'
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO watchdog, reporter;
ALTER DEFAULT PRIVILEGES FOR ROLE freqtrade IN SCHEMA public GRANT SELECT ON TABLES TO watchdog, reporter;
SQL

psql -v ON_ERROR_STOP=1 -U postgres -d trading \
  -v capital="${CAPITAL_USDT:-1000}" \
  -f /docker-entrypoint-initdb.d/sql/trading.sql

# Schema changes made after the first release, in order, each in one transaction. bin/migrate applies the
# same files on an existing server; control.schema_migrations records which ones a database has.
psql -v ON_ERROR_STOP=1 -U postgres -d trading -c \
  "CREATE TABLE IF NOT EXISTS control.schema_migrations (version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
for f in /docker-entrypoint-initdb.d/migrations/*.sql; do
  [ -e "$f" ] || continue
  v=$(basename "$f" .sql)
  psql -v ON_ERROR_STOP=1 -U postgres -d trading -1 -f "$f" \
    -c "INSERT INTO control.schema_migrations (version) VALUES ('$v')"
done
