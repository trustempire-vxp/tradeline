-- 003: who may see which bot in full. One row per user and bot: the app shows every trade and order of a bot
-- to its subscribers; signed-in users without a row see only one in five (the API locks the rest). Runs in the
-- `trading` database as postgres, in one transaction (db/init/01-init.sh on a fresh volume, bin/migrate on an
-- existing server).
--
-- Until in-app purchases exist, grant access by hand (user_id is the Supabase user id, auth.users.id):
--   INSERT INTO control.entitlements (user_id, bot_slug, expires_at) VALUES ('<uuid>', 'nnfx', NULL);
-- NULL expires_at means no end. RevenueCat will later write here with source = 'revenuecat'.

CREATE TABLE control.entitlements (
  user_id     uuid NOT NULL,
  bot_slug    text NOT NULL REFERENCES control.bots (slug),
  expires_at  timestamptz,                         -- NULL: no end
  source      text NOT NULL DEFAULT 'manual',      -- manual | revenuecat
  note        text,
  created_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id, bot_slug)
);

-- The API reads it with the read-only role.
GRANT SELECT ON control.entitlements TO reporter;
