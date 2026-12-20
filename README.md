# Tradeline

A Freqtrade bot for Bybit USDT perpetuals on a Hetzner CAX11 (ARM64, 4 GB), with an automatic kill
switch, a multi-source news collector, a veto-only AI analyst (Claude), and n8n for reports.

- Architecture: https://claude.ai/artifact/VgmShZAP51nHhJgMKmRSZR
- Build checklist (follow this): https://claude.ai/artifact/FM81KuHDQwGFQ37JxFw9sz

> **Strategy** (`freqtrade/user_data/strategies/TradelineStrategy.py`): momentum rotation on the top ~100
> Bybit USDT perps by 24h volume. Once a day (00:00 UTC) it ranks every coin by its 7- and 30-day return
> against BTC. When BTC's daily SMA30 > SMA90 it holds the 5 strongest coins long; otherwise it shorts the
> 5 weakest. A position closes when the coin drops out of the top 15, the regime flips, or its stop hits
> (2.5x daily ATR, trailing after 3 ATR profit). Each trade risks ~1% of the account. 4h candles, 1x leverage.
> Backtest it (below) and keep it on demo before real money.
> An alternative, `TradelineNNFX.py` (No Nonsense Forex style: Kijun baseline, Aroon, DI, ADX, exit; daily
> candles; half off at +1 ATR), inherits all safety checks; test it with `STRATEGY=TradelineNNFX bin/backtest`.
> Keep `confirm_trade_entry`, `bot_loop_start` and `custom_exit`'s event exit: they are the safety checks.

## What runs

| Service | Does | Can it trade? |
|---|---|---|
| `freqtrade` | Strategy, orders, stop-losses on Bybit, Telegram commands, FreqUI on 127.0.0.1:8080 | Yes, the only one |
| `postgres` | Trades, kill switch, news, vetoes. Separate role per service | - |
| `watchdog` | Trips the kill switch on daily loss, drawdown, exchange errors, stale heartbeat | No |
| `news` | RSS, Finnhub, CryptoPanic, GDELT, Bybit announcements, economic calendar; dedup, urgency, blackouts | No |
| `analyst` | Claude Haiku tags news, Claude Sonnet may write a veto (block entries 15-240 min) | No |
| `n8n` + `runners` | Daily and weekly reports, read-only | No |
| `api` | Read-only JSON API of trades for the app, on 127.0.0.1:8082 | No |

`cloudflared` runs on the host (not in compose). Nothing listens on a public port.

`landing` serves a one-page "this is a private project" notice from `site/` on 127.0.0.1:8081. Point the
tunnel's public hostnames `tradecentar.com` and `www.tradecentar.com` at `http://localhost:8081`. It exists so the
bare domain has honest content instead of only login screens, which Google Safe Browsing tends to flag as
phishing. `trade.` and `n8n.` stay behind Cloudflare Access.

## Trades API (for the app)

`api` serves Freqtrade's trades and the collected market news as JSON. It reads the `freqtrade` and
`trading` databases with the read-only `reporter` role, so it can't place, change or close anything.
Every route except `/v1/health` and `/v1/news/*` needs the header `Authorization: Bearer <API_TOKEN>`
(`bin/gen-secrets` generates `API_TOKEN` in `.env`). News is public because it is free in the app.

Expose it with a tunnel public hostname such as `api.tradecentar.com` -> `http://localhost:8082`. Keep it
**out** of Cloudflare Access: the phone apps can't pass an Access login, the bearer token protects it instead.
For the web app, add a line `API_CORS_ORIGINS=https://app.yourdomain.com` (comma separated) to `.env`; the phone apps
don't need it.

| Route | Returns |
|---|---|
| `GET /v1/trades` | trades, newest first, with `pagination.total` and `next_offset` |
| `GET /v1/trades/summary` | counts, win rate, P&L for the same filters |
| `GET /v1/trades/{id}` | one trade with its orders |
| `GET /v1/guides`, `/v1/guides/{slug}` | educational guides from the Markdown files in `guides/` (see `guides/README.md`) |
| `GET /v1/orders` | orders across all trades, newest first, each with its trade's `trade_id`, `pair`, `trade_side`, `leverage` |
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

On an existing server: `git pull`, run `bin/gen-secrets` (it adds `API_TOKEN` and keeps everything else), then
`docker compose up -d --build api`.

## Safety model

Freqtrade checks, before every entry, in `confirm_trade_entry` (fails closed if the database is unreachable):

1. kill switch off, and the watchdog was seen in the last 3 minutes
2. no active AI veto for the pair or `*`
3. no economic-calendar blackout (FOMC, CPI, NFP, ...)

Plus the price guard (a 15% range in 5 one-minute candles blocks entries for 30 minutes: on every coin when
it's BTC or ETH, with a Telegram message; only on that coin otherwise, logged) and Freqtrade
protections (cooldown, stoploss guard, max drawdown). Open trades always keep their stop-loss on Bybit.

Kill switch limits live in `control.bot_state` (defaults: 5% daily loss, 10% drawdown, 5 errors in 10 minutes).

## Day-to-day commands

```bash
bin/killswitch status        # state, active trips, history
bin/killswitch on "reason"   # manual stop of new entries
bin/killswitch off           # remove the manual stop
bin/killswitch reset         # after a max-drawdown trip, once you've reviewed what happened
bin/news-status              # source health, upcoming blackouts, active vetoes, AI runs
bin/backup --list            # backup snapshots
docker compose logs -f --tail 100 freqtrade
```

Telegram (Freqtrade's bot): `/status`, `/profit`, `/stopentry` (pause new entries), `/forceexit all` (flatten).

Change limits, for example a 4% daily loss:

```bash
docker compose exec postgres psql -U postgres -d trading -c "update control.bot_state set daily_loss_pct = 4"
```

## Backtesting

```bash
bin/backtest                # today's top-100 list, 2 years of Bybit 4h data, 4 half-year backtests,
                            # then a lookahead check (first run downloads data: 10+ min)
bin/backtest --no-download  # rerun on the data you already have
STRATEGY=TradelineNNFX bin/backtest   # test the NNFX-style 5-indicator strategy instead
```

To make the bot trade a different strategy, add the line `FT_STRATEGY=TradelineNNFX` to `.env` and run
`docker compose up -d freqtrade` (without the line it runs `TradelineStrategy`).

Runs in separate containers; the live bot keeps running. The summary lands in
`freqtrade/user_data/backtest_results/summary-*.txt`. Look at total profit, max drawdown, number of
trades, win rate, the monthly breakdown and the per-tag table (mom_long vs mom_short).
Results include Bybit fees and funding but not slippage, and use today's top-100 list (coins that
died are missing), so treat them as optimistic. After changing the strategy: `docker compose restart freqtrade`.

## Setup

Follow the build checklist. In short:

```bash
bin/gen-secrets                       # run FIRST: protects your keys from git, generates passwords
nano .env                             # fill the FILL keys
nano freqtrade/user_data/secrets.json # Bybit key/secret, Telegram token, chat id, your user id
docker compose up -d --build
bin/backup-init && bin/backup && bin/install-cron
```

The traded pairs are chosen live by the pairlist in `freqtrade/user_data/config.json` (`VolumePairList`, top 100).
`PAIRS` in `.env` only tells the AI analyst which pairs it may veto one by one; keep a handful of majors
there (for example BTC, ETH, SOL, XRP, DOGE). A market-wide veto (`*`) still covers every pair.
Edit `news/sources.yaml` to add or weight news sources; `docker compose restart news` applies it.
The FOMC dates in `sources.yaml` need a yearly update from federalreserve.gov.

`.env` and `freqtrade/user_data/secrets.json` are in the repo with **empty values only**. `bin/gen-secrets`
marks both as skip-worktree (git ignores your local edits, so `git add -A` can't pick up keys) and turns on
`.githooks/pre-commit`, which refuses any commit with a filled-in key. Run it once on every fresh clone
before typing a key. If a template change upstream ever makes `git pull` complain about these files:
`git update-index --no-skip-worktree .env freqtrade/user_data/secrets.json && git stash && git pull && git stash pop`,
then run `bin/gen-secrets` again.
