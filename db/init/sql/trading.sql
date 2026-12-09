-- Schema for the `trading` database: control (kill switch), news, analyst.
-- Run by 01-init.sh with psql variable :capital.

CREATE SCHEMA control;
CREATE SCHEMA news;
CREATE SCHEMA analyst;

-- ---------- control ----------
CREATE TABLE control.bot_state (
  id                integer PRIMARY KEY CHECK (id = 1),
  kill_switch       boolean NOT NULL DEFAULT true,
  reason            text    NOT NULL DEFAULT 'fresh install',
  updated_at        timestamptz NOT NULL DEFAULT now(),
  watchdog_seen_at  timestamptz,
  peak_equity       numeric,
  capital_usdt      numeric NOT NULL,
  daily_loss_pct    numeric NOT NULL DEFAULT 5,
  max_drawdown_pct  numeric NOT NULL DEFAULT 10,
  error_limit       integer NOT NULL DEFAULT 5,
  error_window_min  integer NOT NULL DEFAULT 10,
  error_quiet_min   integer NOT NULL DEFAULT 30
);
INSERT INTO control.bot_state (id, capital_usdt) VALUES (1, :capital);

-- One row per active trip. kill_switch = (any row exists). clears_at NULL = only a person clears it.
CREATE TABLE control.trips (
  rule        text PRIMARY KEY,
  reason      text NOT NULL,
  tripped_at  timestamptz NOT NULL DEFAULT now(),
  clears_at   timestamptz
);
INSERT INTO control.trips (rule, reason, clears_at) VALUES ('startup', 'fresh install, waiting for first healthy watchdog run', now());

CREATE TABLE control.kill_switch_log (
  id      bigserial PRIMARY KEY,
  ts      timestamptz NOT NULL DEFAULT now(),
  action  text NOT NULL,          -- trip | clear
  rule    text NOT NULL,
  reason  text NOT NULL,
  details jsonb
);

-- ---------- news ----------
CREATE TABLE news.stories (
  id             bigserial PRIMARY KEY,
  title          text NOT NULL,
  norm_title     text NOT NULL,
  category       text NOT NULL,          -- us_politics | geopolitics | economy | crypto
  first_seen_at  timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  sources        text[] NOT NULL DEFAULT '{}',
  urgency        integer NOT NULL DEFAULT 0,
  analysed_at    timestamptz,
  impact         integer,                -- set by analyst (1-5)
  assets         text[],
  merged_into    bigint REFERENCES news.stories(id)
);
CREATE INDEX ON news.stories (first_seen_at DESC);
CREATE INDEX ON news.stories (urgency, analysed_at);

CREATE TABLE news.items (
  id            bigserial PRIMARY KEY,
  url           text NOT NULL UNIQUE,     -- cleaned link
  source        text NOT NULL,
  category      text NOT NULL,
  title         text NOT NULL,
  summary       text,
  published_at  timestamptz,
  fetched_at    timestamptz NOT NULL DEFAULT now(),
  story_id      bigint REFERENCES news.stories(id)
);
CREATE INDEX ON news.items (fetched_at DESC);

CREATE TABLE news.events (
  id           bigserial PRIMARY KEY,
  source       text NOT NULL,
  title        text NOT NULL,
  country      text,
  impact       text,                      -- high | medium | low
  release_at   timestamptz NOT NULL,
  forecast     text,
  previous     text,
  actual       text,
  UNIQUE (source, title, release_at)
);
CREATE INDEX ON news.events (release_at);

CREATE TABLE news.blackouts (
  id         bigserial PRIMARY KEY,
  event_id   bigint REFERENCES news.events(id) ON DELETE CASCADE,
  label      text NOT NULL,
  starts_at  timestamptz NOT NULL,
  ends_at    timestamptz NOT NULL,
  notified   boolean NOT NULL DEFAULT false,
  UNIQUE (event_id)
);
CREATE INDEX ON news.blackouts (starts_at, ends_at);

CREATE TABLE news.source_status (
  source       text PRIMARY KEY,
  last_ok_at   timestamptz,
  last_error   text,
  fail_count   integer NOT NULL DEFAULT 0
);

-- ---------- analyst ----------
CREATE TABLE analyst.runs (
  id             bigserial PRIMARY KEY,
  kind           text NOT NULL,          -- fast | regular
  started_at     timestamptz NOT NULL DEFAULT now(),
  finished_at    timestamptz,
  status         text,
  input_tokens   integer DEFAULT 0,
  output_tokens  integer DEFAULT 0
);

CREATE TABLE analyst.tags (
  id          bigserial PRIMARY KEY,
  run_id      bigint REFERENCES analyst.runs(id),
  pair        text NOT NULL,
  regime      text,
  event_risk  text,
  tags        text[],
  summary     text,
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE analyst.vetoes (
  id          bigserial PRIMARY KEY,
  run_id      bigint REFERENCES analyst.runs(id),
  story_id    bigint,
  pair        text NOT NULL,             -- a whitelisted pair, or '*' for all pairs
  reason      text NOT NULL CHECK (length(reason) BETWEEN 1 AND 300),
  model       text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  expires_at  timestamptz NOT NULL CHECK (expires_at <= created_at + interval '4 hours')
);
CREATE INDEX ON analyst.vetoes (pair, expires_at);

CREATE TABLE analyst.rejected_outputs (
  id          bigserial PRIMARY KEY,
  run_id      bigint,
  raw         jsonb,
  error       text,
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- ---------- grants ----------
GRANT USAGE ON SCHEMA control, news, analyst TO reporter;
GRANT SELECT ON ALL TABLES IN SCHEMA control, news, analyst TO reporter;

GRANT USAGE ON SCHEMA control, news, analyst TO guard;
GRANT SELECT ON control.bot_state, analyst.vetoes, news.blackouts, news.events TO guard;

GRANT USAGE ON SCHEMA control TO watchdog;
GRANT SELECT, UPDATE ON control.bot_state TO watchdog;
GRANT SELECT, INSERT, UPDATE, DELETE ON control.trips TO watchdog;
GRANT INSERT, SELECT ON control.kill_switch_log TO watchdog;
GRANT USAGE ON SEQUENCE control.kill_switch_log_id_seq TO watchdog;

GRANT USAGE ON SCHEMA news TO news;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA news TO news;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA news TO news;

GRANT USAGE ON SCHEMA news, analyst TO analyst;
GRANT SELECT ON ALL TABLES IN SCHEMA news TO analyst;
GRANT UPDATE (analysed_at, impact, assets, merged_into) ON news.stories TO analyst;
GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA analyst TO analyst;
GRANT UPDATE (finished_at, status, input_tokens, output_tokens) ON analyst.runs TO analyst;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA analyst TO analyst;
