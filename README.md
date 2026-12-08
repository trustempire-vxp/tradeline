# Tradeline

A Freqtrade bot for Bybit USDT perpetuals on a Hetzner CAX11 (ARM64, 4 GB), with an automatic kill
switch, a multi-source news collector, a veto-only AI analyst (Claude), and n8n for reports.

- Architecture: https://claude.ai/artifact/VgmShZAP51nHhJgMKmRSZR
- Build checklist (follow this): https://claude.ai/artifact/FM81KuHDQwGFQ37JxFw9sz

> **The strategy in `freqtrade/user_data/strategies/TradelineStrategy.py` is a first version**: trend
> following on 1h with a 4h trend filter, long and short, ATR trailing stop. Its numbers are starting
> values. Backtest it (below) and dry-run it before real money. Keep `confirm_trade_entry`,
> `bot_loop_start` and `custom_exit`: they are the safety checks.

## What runs

| Service | Does | Can it trade? |
|---|---|---|
| `freqtrade` | Strategy, orders, stop-losses on Bybit, Telegram commands, FreqUI on 127.0.0.1:8080 | Yes, the only one |
| `postgres` | Trades, kill switch, news, vetoes. Separate role per service | - |
| `watchdog` | Trips the kill switch on daily loss, drawdown, exchange errors, stale heartbeat | No |
| `news` | RSS, Finnhub, CryptoPanic, GDELT, Bybit announcements, economic calendar; dedup, urgency, blackouts | No |
| `analyst` | Claude Haiku tags news, Claude Sonnet may write a veto (block entries 15-240 min) | No |
| `n8n` + `runners` | Daily and weekly reports, read-only | No |

`cloudflared` runs on the host (not in compose). Nothing listens on a public port.

## Safety model

Freqtrade checks, before every entry, in `confirm_trade_entry` (fails closed if the database is unreachable):

1. kill switch off, and the watchdog was seen in the last 3 minutes
2. no active AI veto for the pair or `*`
3. no economic-calendar blackout (FOMC, CPI, NFP, ...)

Plus the price guard (3% range in 5 one-minute candles blocks entries for 30 minutes) and Freqtrade
protections (cooldown, stoploss guard, max drawdown). Open trades always keep their stop-loss on Bybit.

Kill switch limits live in `control.bot_state` (defaults: 3% daily loss, 10% drawdown, 5 errors in 10 minutes).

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

Change limits, for example a 2% daily loss:

```bash
docker compose exec postgres psql -U postgres -d trading -c "update control.bot_state set daily_loss_pct = 2"
```

## Backtesting

```bash
bin/backtest              # downloads Bybit 1h/4h history since 2023 and backtests (5-15 min the first time)
bin/backtest 20250101-    # a shorter or different range
```

Runs in a separate container; the live bot keeps running. Look at total profit, max drawdown, number of
trades, win rate and the monthly breakdown. Results include Bybit fees and funding but not slippage, so
treat them as optimistic. After changing the strategy: `docker compose restart freqtrade`.

## Setup

Follow the build checklist. In short:

```bash
cp .env.example .env && chmod 600 .env && bin/gen-secrets && nano .env
cp freqtrade/user_data/secrets.example.json freqtrade/user_data/secrets.json && chmod 600 freqtrade/user_data/secrets.json
nano freqtrade/user_data/secrets.json
docker compose up -d --build
bin/backup-init && bin/backup && bin/install-cron
```

`PAIRS` in `.env` must match `pair_whitelist` in `freqtrade/user_data/config.json`.
Edit `news/sources.yaml` to add or weight news sources; `docker compose restart news` applies it.
The FOMC dates in `sources.yaml` need a yearly update from federalreserve.gov.

Never commit `.env` or `secrets.json` (both are in `.gitignore`).
