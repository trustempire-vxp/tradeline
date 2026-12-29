# Tradeline

Freqtrade bots that simulate trades (dry run) on Bybit's public USDT perpetual prices, without a Bybit account or key.
Each strategy can also trade on the owner's Bybit account. That is an option, switched off (see "Trading on Bybit").
They run on a Hetzner CAX21 (ARM64, 8 GB), each with its own strategy, database and automatic kill switch, plus a
multi-source news collector, a veto-only AI analyst (Claude), and n8n for reports.

- Architecture: https://claude.ai/artifact/VgmShZAP51nHhJgMKmRSZR
- Build checklist (follow this): https://claude.ai/artifact/FM81KuHDQwGFQ37JxFw9sz

> **Strategy** (`freqtrade/user_data/strategies/TradelineMomentum.py`): momentum rotation on the top ~100
> Bybit USDT perps by 24h volume. Once a day (00:00 UTC) it ranks every coin by its 7- and 30-day return
> against BTC. When BTC's daily SMA30 > SMA90 it buys coins ranked 1 to 5; otherwise it buys nothing (it no longer
> shorts). A position closes when the coin drops out of the top 15, the regime flips, or its stop hits
> (2.5x daily ATR, trailing after 3 ATR profit). Each trade risks ~1% of the account. 4h candles, 1x leverage.
> Backtest it (below) and keep it as a simulation before real money. It is bot `momentum`.
> Bot `nnfx` runs `TradelineNNFX.py` (No Nonsense Forex style: Kijun baseline, Aroon, DI, ADX, exit; daily
> candles; sells 25% at +1 ATR, the rest rides the trend). It inherits all safety checks; backtest it with
> `STRATEGY=TradelineNNFX bin/backtest`. Bot `nnfx-quick` runs `TradelineNNFXQuick.py`: the
> same entries, short only, and it takes profit early. Bot `reversal` runs `TradelineReversal.py`: it buys deep dips in
> an uptrend on six major coins.
> The safety checks (`confirm_trade_entry`, `bot_loop_start`, `custom_exit`'s event exit) and the position size are in
> `TradelineBase.py`, which every strategy extends. Rules and how to add one: `freqtrade/user_data/strategies/README.md`.

## What runs

| Service | Does | Can it trade? |
|---|---|---|
| `freqtrade` | Bot `nnfx`: strategy, simulated orders and stop-losses, Telegram commands, FreqUI on 127.0.0.1:8080 | Simulated |
| `freqtrade-nnfx-quick` | Bot `nnfx-quick`, the same with `TradelineNNFXQuick`, its own Telegram bot, FreqUI on 127.0.0.1:8084 | Simulated |
| `freqtrade-momentum` | Bot `momentum`, the same with `TradelineMomentum`, FreqUI on 127.0.0.1:8083 | Simulated |
| `freqtrade-reversal` | Bot `reversal`, the same with `TradelineReversal` and only six coins, FreqUI on 127.0.0.1:8085 | Simulated |
| `freqtrade-<slug>-bybit` | Off until `bin/bybit on <slug>`: the same strategy on the owner's Bybit account, FreqUI on 127.0.0.1:8086 to 8089 | On Bybit: demo money or real money |
| `postgres` | Trades, kill switch, news, vetoes. Separate role per service | - |
| `watchdog` | Trips each bot's kill switch on daily loss, drawdown, exchange errors, stale heartbeat | No |
| `news` | RSS, Finnhub, CryptoPanic, GDELT, economic calendar; dedup, urgency, blackouts | No |
| `analyst` | Claude Haiku tags news, Claude Sonnet may write a veto (block entries 15-240 min) | No |
| `n8n` + `runners` | Daily and weekly reports, read-only | No |
| `api` | Read-only JSON API of trades for the app, on 127.0.0.1:8082 | No |

`cloudflared` runs on the host (not in compose). Nothing listens on a public port.

`landing` serves a one-page "this is a private project" notice from `site/` on 127.0.0.1:8081. Point the
tunnel's public hostnames `tradecentar.com` and `www.tradecentar.com` at `http://localhost:8081`. It exists so the
bare domain has honest content instead of only login screens, which Google Safe Browsing tends to flag as
phishing. `trade.` and `n8n.` stay behind Cloudflare Access.

It also serves `/terms` and `/privacy`, which the apps' Terms and Privacy links open. They are drafts while
`grep "<mark" site/*.html` finds anything. After changing a file in `site/`, run
`docker compose up -d --force-recreate landing`: each file is mounted on its own, so a `git pull` alone keeps the old one.

## Trades API (for the app)

`api` serves Freqtrade's trades and the collected market news as JSON. It reads the `freqtrade` and
`trading` databases with the read-only `reporter` role, so it can't place, change or close anything. Its only write is
`control.entitlements`, with a role of its own: the RevenueCat webhook (see "Subscriptions"), a user's "Show demo trades"
switch and account deletion.

Who may call what:

- `/v1/health` and `/v1/news/*`: anyone. News is free in the app.
- Everything else: a signed-in app user (`Authorization: Bearer <access token from /v1/auth/*>`) or the shared
  `API_TOKEN` (`bin/gen-secrets` puts it in `.env`; older app builds and your own curl calls), which sees everything.
- A user sees every trade and order of the bots they subscribe to (`control.entitlements`, see "Subscriptions"
  below). Of the other bots they see one trade in five (the trade id is divisible by 5) and its orders. The rest
  come back with `locked: true` and only id, status and dates; the `pair`, `side` and `purpose` filters, a locked
  trade's detail, the summary's `from`/`to` range and its `profit_abs` need a subscription (403
  `subscription_required`; a narrow range would give away one locked trade's result).
- The old paths without `/bots/{slug}` (`/v1/trades*`, `/v1/orders`) take only `API_TOKEN`.

Expose it with a tunnel public hostname such as `api.tradecentar.com` -> `http://localhost:8082`. Keep it
**out** of Cloudflare Access: the phone apps can't pass an Access login, the bearer token protects it instead.
For the web app, add a line `API_CORS_ORIGINS=https://tradecentar.com` (comma separated; add
`http://localhost:8080` for local development) to `.env`; the phone apps don't need it.

### Sign-in (Supabase Auth)

Users sign in with a 6-digit code sent to their email; the first sign-in creates the account. The API talks to
Supabase for the app, so the Supabase keys stay on the server. Set up once:

1. Create a Supabase project. In Authentication: keep the Email provider on, turn "Confirm email" off, set the
   email OTP length to 6, and change both the **Magic Link** and the **Confirm signup** email templates to show
   the code, `{{ .Token }}`, instead of a link (a brand-new address may get the signup one). Test with an address
   that has never signed in, too.
2. Add a custom SMTP sender (Authentication -> Emails). Supabase's built-in sender only mails the project's own
   team and allows very few emails per hour, so real users would get no code.
3. Check Authentication -> Rate Limits: every request reaches Supabase from this server's one address, so raise
   the limits for token verifications and refreshes (the API applies its own per-user limits in front).
4. Add to `.env`, then `bin/migrate && docker compose up -d --build api` (the first time: the image must be rebuilt
   for the new code; later env-only changes need just `docker compose up -d api`):
   ```
   SUPABASE_URL=https://<project>.supabase.co
   SUPABASE_ANON_KEY=<anon or publishable key>
   ```
   If the project still signs tokens with the legacy JWT secret (Settings -> JWT Keys shows no signing keys),
   also add `SUPABASE_JWT_SECRET=<that secret>`. Without `SUPABASE_URL`/`SUPABASE_ANON_KEY` sign-in answers 503
   and everything else keeps working.
5. So users can delete their account (Apple and Google require it): in Supabase, Settings -> API Keys, create a
   **secret** key and add it to `.env` as `SUPABASE_SECRET_KEY=sb_secret_...`. It can read and change every user, so it
   must never go into an app. Then `bin/migrate && docker compose up -d --build api` (`bin/migrate` lets the `billing`
   role delete rows). The route also needs the subscription settings (see "Subscriptions"); until all are there it
   answers 503 and deletes nothing.

| Route | Does |
|---|---|
| `POST /v1/auth/email/code` `{"email", "name"?, "terms_accepted"?}` | emails a code (204). One per email per minute, 10 per address per hour (429 `rate_limited`) |
| `POST /v1/auth/email/verify` `{"email", "code", "refresh": "body"\|"cookie"}` | `{"data": {"access_token", "expires_at", "user", "refresh_token"?}}`; wrong or expired code: 401 `invalid_code`; after 5 wrong codes for an email in 10 minutes, or 30 tries from one address: 429 |
| `POST /v1/auth/refresh` `{"refresh_token"?}` | a new access token from the refresh token, or from the cookie when none is sent; 401 `no_session` / `session_expired`; 60 per address per 10 minutes |
| `POST /v1/auth/logout` | ends the session (send the access token as Bearer) and clears the cookie (204) |
| `POST /v1/auth/account/delete` | deletes the signed-in user (send the access token as Bearer): the RevenueCat customer, their `control.entitlements` rows, then the Supabase user; clears the cookie (204). 503: nothing or only a part was deleted and the account still exists, so call it again. App Store and Google Play subscriptions go on until the user cancels them |
| `GET /v1/me` | `{"data": {"id", "email", "name", "entitled_bots": [slug], "subscriptions": [{"slug", "name", "live"}], "strategies": [{"slug", "name", "live", "trading", "subscribed", "show_demo_trades"}]}}`; `strategies` is every listed one, subscribed or not. `subscriptions` and `strategies` are null while the bot registry is unavailable |
| `POST /v1/me/strategies/{slug}/demo-trades` `{"show": bool}` | saves the user's "Show demo trades" switch for a strategy they subscribe to (204; 403 `subscription_required` otherwise; 30 per user per minute). It only shows or hides the Trades tab in the app while `trading` is `demo`; `bin/bybit` starts and stops the trading |

The phone apps keep the refresh token in the device's secure store (`"refresh": "body"`). The web app asks for
`"refresh": "cookie"`: the API puts it in the `tc_refresh` cookie (HttpOnly, Secure, `SameSite=Lax`, path
`/v1/auth`), which page scripts can't read. A Lax cookie only works when the web app is on the API's site
(`tradecentar.com` and `api.tradecentar.com`). For a web app served from `http://localhost` against a dev API, set
`AUTH_COOKIE_SAMESITE=none` there (Chrome accepts it, Safari doesn't); never on the production API.

### Subscriptions

`control.entitlements` (database `trading`) lists who subscribes to which bot. Two sources fill it:

- **RevenueCat** (`source = 'revenuecat'`): `POST /v1/webhooks/revenuecat`. RevenueCat handles the App Store, Google
  Play and Stripe and calls this route when something changes. The API then asks RevenueCat for that customer's current
  subscriptions and stores them, so renewals, refunds, grace periods and transfers need no special handling.
- **By hand** (`source = 'manual'`), for testers and gifts. The webhook never ends these; a purchase that lasts longer
  replaces one with an end date.

Turn the webhook on (it answers 503 until then):

1. On the server: `git pull && bin/gen-secrets && bin/migrate`. This adds two generated values to `.env` and creates the
   `billing` database role, which can write `control.entitlements` and nothing else. Postgres isn't restarted.
2. In RevenueCat, create a **secret** API key (REST API **v1**) and add it to `.env` as `REVENUECAT_SECRET_KEY=sk_...`.
   It must never go into an app.
3. `docker compose up -d --build api`
4. In RevenueCat, Integrations -> Webhooks (part of their Pro plan, free below $2,500 tracked revenue a month): URL `https://api.tradecentar.com/v1/webhooks/revenuecat`,
   authorization header = the value of `REVENUECAT_WEBHOOK_TOKEN` from `.env`, production and sandbox events. "Send test
   event" must answer 200.

Test purchases cost nothing, so they unlock a bot only for the user ids in `REVENUECAT_SANDBOX_USERS` (comma separated,
in `.env`; then `docker compose up -d api`). `docker compose logs api | grep -i revenuecat` shows the events and problems.

To add rows by hand: the user id is shown in Supabase (Authentication -> Users) and by `GET /v1/me`:

```bash
docker compose exec postgres psql -U postgres -d trading -c \
  "insert into control.entitlements (user_id, bot_slug, note) values ('<user uuid>', 'nnfx', 'tester')"
# with an end date: ..., expires_at) values (..., '2027-01-31')
docker compose exec postgres psql -U postgres -d trading -c \
  "delete from control.entitlements where user_id = '<user uuid>' and bot_slug = 'nnfx'"
```

The API rereads a user's entitlements every 30 seconds.

| Route | Returns |
|---|---|
| `GET /v1/trades` | trades, newest first, with `pagination.total` and `next_offset` |
| `GET /v1/trades/summary` | counts, win rate, P&L for the same filters |
| `GET /v1/trades/{id}` | one trade with its orders |
| `GET /v1/guides`, `/v1/guides/{slug}` | educational guides from the Markdown files in `guides/` (see `guides/README.md`) |
| `GET /v1/orders` | orders across all trades, newest first, each with its trade's `trade_id`, `pair`, `trade_side`, `leverage` |
| `GET /v1/bots` | the trading bots from `control.bots`: name, strategy, summary, description, risk note, `live` (false = dry run) and teaser `stats` (closed and active trades, win rate, average profit %, first trade; no amounts) |
| `GET /v1/bots/{slug}/trades`, `/trades/summary`, `/trades/{id}`, `/orders` | the same as the routes above, for one bot, with `locked` on every trade and order (see "Who may call what"). The routes without `/bots/{slug}` serve the original bot (`nnfx`, database `freqtrade`), take only `API_TOKEN` and stay until no app build uses them |
| `GET /v1/news/stories` | market stories, newest first, duplicates left out; `category` = `crypto`, `economy`, `geopolitics` or `us_politics`; `limit` (1-200, default 20), `offset` (no token) |
| `GET /v1/news/stories/{id}` | one story with its source articles (`items`), including those of merged duplicates (no token) |
| `GET /v1/news/events?from=&to=` | economic calendar for UTC days `from`..`to` (inclusive, at most 31 days), each event with its no-entry `blackout`, plus the `active_blackout` right now (no token) |
| `GET /v1/health` | `{"status":"ok"}` when the database answers (no token) |
| `GET /docs`, `/openapi.json` | interactive docs and the schema (generate the Kotlin client from it) |

Filters for `/v1/trades` and `/v1/trades/summary`:

- `status` = `active` (alias `open`), `closed` or `all` (default)
- `from`, `to` = ISO date `2026-12-01` or datetime `2026-12-01T08:00:00Z`, in UTC. A date `to` includes that whole day.
- `date_by` = `opened` or `closed`: which date the range applies to. Default `closed` for `status=closed`, else `opened`.
- `pair` = `BTC` or `BTC/USDT:USDT`; `side` = `long` or `short`
- `limit` (1-200, default 50), `offset`, `sort` = `newest` or `oldest` (list only)

Filters for `/v1/orders`:

- `status` = `open` (still on the exchange), `filled`, `canceled` (canceled, expired or rejected without a fill) or `all` (default)
- `purpose` = `buy`, `sell` or `stoploss`; `trade_id` = one trade's orders
- `from`, `to` = on the order's creation time, same format as above
- `pair`, `side` (of the trade), `limit`, `offset`, `sort` as for `/v1/trades`

```bash
TOKEN=$(grep ^API_TOKEN= .env | cut -d= -f2)
curl -s -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:8082/v1/trades?status=active"
curl -s -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:8082/v1/trades?status=closed&from=2026-12-01&to=2026-12-31"
curl -s "http://127.0.0.1:8082/v1/news/stories?category=crypto&limit=5"
```

Closed trades carry `profit_abs`/`profit_pct` as Freqtrade booked them (after fees and funding). Active trades
carry `current_rate` and `unrealized_profit_abs`/`unrealized_profit_pct`, estimated from Bybit's last price
before fees (null if Bybit doesn't answer). Times are UTC with a `Z`; percentages are plain numbers (1.5 = 1.5%).

On an existing server: `git pull`, run `bin/gen-secrets` (it adds `API_TOKEN` and keeps everything else),
then `bin/migrate && docker compose up -d --build` (applies new database changes from `db/init/migrations/`
and rebuilds what reads them).

Tests for sign-in, access and the webhook (no database or Supabase needed), from the repo root:

```bash
python3 -m venv /tmp/apivenv && /tmp/apivenv/bin/pip install -r api/requirements.txt httpx pytest
/tmp/apivenv/bin/python -m pytest api
```

### Strategies and signals

The app's Strategies tab. A strategy is a row of `control.bots` (same slugs, order and subscriptions as `/v1/bots`), and
a signal is one trade of its Freqtrade. A trade that sells a part stays one signal. A trade counts once its entry order
is filled. Results are percentages, never USDT.

| Route | Returns |
|---|---|
| `GET /v1/strategies` | the strategies: name, `trading` (`off`, `demo` or `real`: also traded on Bybit), summary, description, `exit_note` (how a signal closes), risk note, `live` (false = simulated) and teaser `stats` |
| `GET /v1/strategies/{slug}/signals` | signals with entry, stop loss, take profit, result and `updates` (opened, stop moved, part sold, closed); `status` = `open`, `closed` or `all` (default), `side` = `long` or `short`, `limit` (1-200, default 50), `offset`, `sort` = `newest` or `oldest` |
| `GET /v1/strategies/{slug}/statistics?period=week` (or `month`) | totals and the last 12 weeks (from Monday) or months, in UTC: win rate, and profit in percent of the account at the start of the period |
| `GET /v1/strategies/{slug}/trades` | its trades on Bybit: the same fields, filters and paging as signals |
| `GET /v1/strategies/{slug}/trades/summary` | all of them in numbers: open, closed, wins, losses, win rate, average, best and worst result |
| `GET /v1/strategies/{slug}/orders` | their orders: `purpose` = `entry`, `exit` or `stop_loss`, `status` = `open`, `filled`, `canceled` or `all` (default), `side`, `limit`, `offset`, `sort` |

- Without a subscription one signal in five is readable, as for trades, and `side` answers 403. Every signed-in user gets
  the same statistics.
- The last three answer `404 trading_off` while the strategy isn't traded on Bybit. They follow the strategy's
  subscription (`purpose` answers 403 too), and none of them has an amount, so nobody sees the size of the account.
- The take-profit price comes from the strategy: its `take_profit()` says it, `TradelineBase` saves it on the open trade
  (in Freqtrade's `trade_custom_data`). It is only shown; no exit reads it. Closed trades from before this change have
  none.
- The account at the start is `capital_usdt` of the strategy's `control.bot_state` row plus the profit closed before.
- The texts come from migration `008`. The API also runs before it, with `exit_note` null.

```bash
git pull && bin/migrate && docker compose up -d --build
# `up` doesn't reload changed strategies, and TradelineBase.py is part of all four:
docker compose restart freqtrade freqtrade-nnfx-quick freqtrade-momentum freqtrade-reversal
```

### Bots

Each trading bot is a row in `control.bots` (slug, name, strategy, texts for the app, its Freqtrade database,
`live`, `public`, `enabled`, `sort`) and a Freqtrade service in `compose.yaml`. Four run today,
all as simulations (`dry_run: true`): public Bybit prices, no account, no API key.

| Slug | Strategy | Database | Service | FreqUI | Config |
|---|---|---|---|---|---|
| `nnfx` | `TradelineNNFX` | `freqtrade` | `freqtrade` | 127.0.0.1:8080 | `config.json` + `secrets.json` + `bots/nnfx/config.json` (last, so it keeps `nnfx` a simulation) |
| `nnfx-quick` | `TradelineNNFXQuick` | `freqtrade_nnfx_quick` | `freqtrade-nnfx-quick` | 127.0.0.1:8084 | `config.json` + `bots/nnfx-quick/config.json` + `bots/nnfx-quick/secrets.json` |
| `momentum` | `TradelineMomentum` | `freqtrade_momentum` | `freqtrade-momentum` | 127.0.0.1:8083 | `config.json` + `bots/momentum/config.json` + `bots/momentum/secrets.json` |
| `reversal` | `TradelineReversal` | `freqtrade_reversal` | `freqtrade-reversal` | 127.0.0.1:8085 | `config.json` + `bots/reversal/config.json` (its six coins) + `bots/reversal/secrets.json` |

`nnfx` is the original Freqtrade: it ran `TradelineNNFX` through `FT_STRATEGY` in `.env`, which compose no
longer reads (delete the line). Its trades, including two early `TradelineStrategy` trades from 2026-12-08 (that
class is `TradelineMomentum` now), and its kill-switch state stayed with it. `momentum` started on 2026-12-20 with an
empty database.

Moving an existing server from two bots to four (once). Do it in this order, because four bots don't fit in 4 GB:

1. `bin/backup`, then `sudo poweroff`.
2. In the Hetzner console rescale the server to a CAX21, "CPU and RAM only" (it keeps the disk size, so you can go back),
   and start it. The services start by themselves; `free -m` must show about 7,700 MB in total.
3. Update. Momentum's open demo trades can stay open:

```bash
git pull && bin/gen-secrets && bin/migrate && docker compose up -d --build
docker compose restart freqtrade      # nnfx: `up` doesn't reload a changed strategy or config.json
docker compose ps                     # all four freqtrade services: healthy
```

`nnfx-quick` and `reversal` start as dry runs and are hidden from the app. Both lost money in at least one backtest
period, so show them (`public = true`) only once their closed demo trades make a profit: for `nnfx-quick` at least 50
trades, some of them while Bitcoin was rising, with 60% winners. `reversal` makes only one or two trades a month, so it
needs much longer. That is a minimum, not proof.

Every bot has its own Telegram bot, kill switch (`TRADELINE_BOT` in its service tells the
strategy which one) and log file (`freqtrade/user_data/logs/freqtrade-<slug>.log`). AI vetoes and news
blackouts apply to all bots. Each Freqtrade gets 700 MB (`FT_MEM_LIMIT` in `.env`). With four bots the
compose limits add up to 5,396 MB, which needs a server with 8 GB. Check `docker stats --no-stream`, `free -m` and
`journalctl -k | grep -i oom` after deploying.

The slug is in URLs and, later, in store subscriptions: never rename it. Change texts or flags with SQL; the
API picks them up within 30 seconds:

```bash
docker compose exec postgres psql -U postgres -d trading -c "update control.bots set live = true where slug = 'nnfx'"
```

There is no limit on open trades: `max_open_trades` is 200 in `config.json`, more than the coins in the list
(Freqtrade refuses -1 together with a stake of `unlimited`). The account's cash is the limit: later signals get what is
left. In backtests `nnfx` had about 11 trades open on average and 28 at most, nearly all in the same direction, so one
market move can hit the daily-loss or drawdown limit of the kill switch. Freqtrade holds one trade per coin.

Set `live = true` only when that bot trades real money (`dry_run: false`): the app labels the others as demo.
`public = false` hides a bot from the app. `enabled = false` stops the watchdog watching it (for a bot you
retire: stop its service too; its entries stay blocked).

To give `nnfx-quick` its own Telegram bot (the same for `momentum` and `reversal`, in their own folders): create one
with @BotFather (two Freqtrades can't share one token). Put its token, your chat id and your user id in
`freqtrade/user_data/bots/nnfx-quick/secrets.json`, set `telegram.enabled` to `true` there, then
`docker compose restart freqtrade-nnfx-quick`. Until then it runs with Telegram off.

To add another bot: its strategy (`freqtrade/user_data/strategies/README.md`), a migration that inserts its
`control.bots` row, a `freqtrade-<slug>` service in `compose.yaml` (copy `freqtrade-nnfx-quick`: new strategy, database,
log file, port, `TRADELINE_BOT`), and `freqtrade/user_data/bots/<slug>/config.json` + `secrets.json`. On the server:
`git pull`, `bin/gen-secrets`, `bin/migrate` (creates the database and the kill-switch row), fill in its Telegram token,
`docker compose up -d --build`.

Moving an existing server to two bots (once): `git pull`, `bin/gen-secrets` (protects and fills the new
secrets file), then `bin/migrate && docker compose up -d --build` in one go. Between the two, the
old Freqtrade and watchdog can't read the new kill-switch tables; both fail closed (no new entries, no
Healthchecks ping) for that minute. Re-import `n8n/daily-report.json` in n8n afterwards: the old report
query expects a single kill-switch row.

### Moving `nnfx` from Bybit demo to a simulation (once)

`nnfx` was the only bot that traded on Bybit (demo money). `freqtrade/user_data/bots/nnfx/config.json` makes it a
simulation like the others. Its closed trades stay as history, and Freqtrade adds their profit to the 50,000 USDT it
starts with. Do this in order, on the server:

1. Merge the pull request, but don't run `git pull` yet.
2. Stop new trades. The watchdog needs up to 30 seconds, so the command waits. Then `nnfx` must show `kill_switch` = `t`:

   ```bash
   bin/killswitch on nnfx "move to simulation" && sleep 40 && bin/killswitch status
   ```
3. Close its open trades: send `/forceexit all` to the `nnfx` Telegram bot. The app shows them as closed that day.
4. Check that nothing is left. **Don't continue before all three are true**, because the simulation can't manage trades
   on Bybit:
   - `/status` in Telegram answers "no active trade"
   - Bybit demo trading shows no position, no stop order and no unfilled order (close or cancel what is left there by hand)
   - this shows 0 rows:

   ```bash
   docker compose exec postgres psql -U postgres -d freqtrade -c "select id, pair, open_date from trades where is_open"
   ```
5. Update:

   ```bash
   git pull && docker compose up -d --build
   ```
6. Check the switch. The log must say "Instance is running with dry_run enabled" (if nothing shows, wait a minute and
   run it again), and `nnfx` must show 50000 as `capital_usdt`:

   ```bash
   docker compose logs freqtrade 2>&1 | grep "dry_run enabled" && bin/killswitch status
   ```

   If `capital_usdt` is another number, correct it, or the kill switch measures losses against the wrong account size:

   ```bash
   docker compose exec postgres psql -U postgres -d trading -c "update control.bot_state set capital_usdt = 50000 where bot = 'nnfx'"
   ```

   If the old number was higher than 50000, also run `bin/killswitch reset nnfx`. Otherwise the old peak counts as a loss
   and blocks new trades.
7. Allow new trades. Then delete the API key in Bybit and empty `key` and `secret` (`""`) in `secrets.json`. Leave the
   rest of that file as it is: it holds the Telegram token. The last command prints "ok" when the file is still valid:

   ```bash
   bin/killswitch off nnfx
   nano freqtrade/user_data/secrets.json
   python3 -m json.tool freqtrade/user_data/secrets.json > /dev/null && echo ok
   ```

Closing five or more trades at once can start the `MaxDrawdown` pause, so `nnfx` may open nothing for up to 24 hours.

### Trading on Bybit (option, switched off)

Each strategy can also trade on your own Bybit account, with demo money or real money. A second Freqtrade does that, next
to the simulation. The app's signals and statistics keep coming from the simulation. While it is on, the strategy gets a
Trades tab in the app, which never shows amounts. With real money everyone sees the tab; with demo money only subscribers
who switched on "Show demo trades" for that strategy on their Account page (off at the start).

```bash
bin/bybit status                  # what is on
bin/bybit on nnfx                 # demo money
bin/bybit on nnfx --real-money    # real money
bin/bybit off nnfx                # stop
```

Before you switch one on:

1. **Memory.** Each one needs about 400 MB (limit 700 MB), and the server has 4 GB. `free -m` must show at least 700 MB as
   `available`. If it doesn't, rescale the server to 8 GB first.
2. **Its own Bybit sub-account.** Every strategy needs one, with its own key. Two strategies in one account would close each
   other's trades. Put USDT in its Unified Trading account and don't trade there yourself.
3. **The API key.** Read-Write, and under Contract: Orders and Positions. **Never Withdrawal.** Bind it to the server's IP
   address: a key without one expires after 90 days. A key for demo money is made inside Bybit's Demo Trading.
4. **Demo first**, for some weeks. For real money the Terms in `site/` must change before you start: they say that no real
   trades are placed.

`on` asks for the key and secret (you won't see them), checks them with Bybit, starts the Freqtrade and prints what to look
at. It refuses a key that can withdraw or can't trade, a key or account that another strategy uses, and an account without
USDT or with open trades. For real money it also asks for a daily loss limit and a drawdown limit, and you type a sentence
to confirm. If a step fails, it switches everything off again. For a strategy that is already on, `on` replaces its key.

`off` stops new trades at once, then waits until the open ones are closed. That can take days: press Ctrl-C and run it again
later, its Freqtrade keeps managing them. Then it stops the Freqtrade and removes the key from the server. Delete the key in
Bybit too.

While it is on:

- It is a bot of its own, `nnfx-bybit`, with its own kill switch: `bin/killswitch on nnfx-bybit "reason"`. `all` includes it.
- Its loss limits count from the balance at the start. After you move USDT in or out, run `off` and `on` again.
- After changing a strategy restart it too: `docker compose restart freqtrade-nnfx-bybit`.
- Demo trades are in the database `freqtrade_nnfx_bybit`, real ones in `freqtrade_nnfx_bybit_real`. `off` deletes neither.

It works through a hidden row in `control.bots` (`trades_for` = the strategy), a service behind a compose profile, and lines
in `.env` (`COMPOSE_PROFILES`, `BYBIT_REAL_<STRATEGY>`). Let `bin/bybit` write all three.

## Safety model

Freqtrade checks, before every entry, in `confirm_trade_entry` (fails closed if the database is unreachable):

1. its own bot's kill switch off, and the watchdog was seen in the last 3 minutes
2. no active AI veto for the pair or `*`
3. no economic-calendar blackout (FOMC, CPI, NFP, ...)

Plus the price guard (a 15% range in 5 one-minute candles blocks entries for 30 minutes: on every coin when
it's BTC or ETH, with a Telegram message; only on that coin otherwise, logged) and Freqtrade
protections (cooldown, stoploss guard, max drawdown). A tripped kill switch doesn't touch open trades: they keep their
stop-loss. The stops are simulated, so they work only while that bot's Freqtrade runs. If the price passes a stop while it
is down, the trade stays open until Freqtrade runs again. Only a strategy that trades on Bybit has its stops there: they
work without the server too. Real money needs `BYBIT_REAL_<STRATEGY>=yes`, or every entry is blocked.

Kill switch limits live in `control.bot_state`, one row per bot (defaults: 5% daily loss, 10% drawdown, 5 errors
in 10 minutes; `capital_usdt` from `CAPITAL_USDT` in `.env` when the bot was added). `nnfx`, `nnfx-quick` and `momentum` have a
25% drawdown limit, for demo money only: choose it again before real money.

## Day-to-day commands

```bash
bin/killswitch status               # every bot's state, active trips, history
bin/killswitch on nnfx "reason"     # manual stop of new entries for one bot (or: all)
bin/killswitch off nnfx             # remove the manual stop (or: all)
bin/killswitch reset nnfx           # after a max-drawdown trip, once you've reviewed what happened
bin/news-status              # source health, upcoming blackouts, active vetoes, AI runs
bin/backup --list            # backup snapshots
bin/migrate --status         # database changes applied and pending (bin/migrate applies them)
docker compose logs -f --tail 100 freqtrade        # nnfx; freqtrade-<slug> for the others
```

Telegram (each bot's own Telegram bot): `/status`, `/profit`, `/stopentry` (pause new entries), `/forceexit all` (flatten).

Change limits, for example a 4% daily loss:

```bash
docker compose exec postgres psql -U postgres -d trading -c "update control.bot_state set daily_loss_pct = 4 where bot = 'nnfx'"
```

## Backtesting

```bash
bin/backtest                # today's top-100 list, 2 years of Bybit 4h data, 4 half-year backtests,
                            # then a lookahead check (first run downloads data: 10+ min)
bin/backtest --no-download  # rerun on the data you already have
STRATEGY=TradelineNNFX bin/backtest   # test the NNFX-style 5-indicator strategy instead
```

Each bot's strategy is fixed in its service in `compose.yaml` and in its `control.bots` row.

Runs in separate containers; the live bot keeps running. The summary lands in
`freqtrade/user_data/backtest_results/summary-*.txt`. Look at total profit, max drawdown, number of
trades, win rate, the monthly breakdown and the per-tag table (one row per entry signal).
Results include Bybit fees and funding but not slippage, and use today's top-100 list (coins that
died are missing), so treat them as optimistic. Backtests get 1.2 GB (`BT_MEM_LIMIT`). After changing a
strategy: `docker compose restart freqtrade freqtrade-nnfx-quick freqtrade-momentum freqtrade-reversal` (just the
changed bot's service if you didn't touch `TradelineBase.py`, or the two NNFX ones for `TradelineNNFXBase.py`).

## Setup

Follow the build checklist. In short:

```bash
bin/gen-secrets                       # run FIRST: protects your keys from git, generates passwords
nano .env                             # fill the FILL keys
nano freqtrade/user_data/secrets.json # nnfx: Telegram token, chat id, your user id (no Bybit key)
nano freqtrade/user_data/bots/nnfx-quick/secrets.json # nnfx-quick: the same, with its own Telegram bot
                                      # the same for bots/momentum and bots/reversal
docker compose up -d --build
bin/backup-init && bin/backup && bin/install-cron
```

The traded pairs are chosen live by the pairlist in `freqtrade/user_data/config.json` (`VolumePairList`, top 100).
`PAIRS` in `.env` only tells the AI analyst which pairs it may veto one by one; keep a handful of majors
there (for example BTC, ETH, SOL, XRP, DOGE). A market-wide veto (`*`) still covers every pair.
Edit `news/sources.yaml` to add or weight news sources; `docker compose restart news` applies it.
The FOMC dates in `sources.yaml` need a yearly update from federalreserve.gov.

`.env` and every `secrets.json` under `freqtrade/user_data/` are in the repo with **empty values only**.
`bin/gen-secrets` marks them as skip-worktree (git ignores your local edits, so `git add -A` can't pick up keys) and turns on
`.githooks/pre-commit`, which refuses any commit with a filled-in key. Run it once on every fresh clone
before typing a key. If a template change upstream ever makes `git pull` complain about these files:
`git update-index --no-skip-worktree .env $(git ls-files 'freqtrade/user_data/*secrets.json') && git stash && git pull && git stash pop`,
then run `bin/gen-secrets` again.
