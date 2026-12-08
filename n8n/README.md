# n8n: reports only

n8n never trades and never changes anything. It reads the databases with the read-only `reporter`
role and sends summaries to Telegram. If n8n is down, trading and all safety checks carry on.

The daily report is ready to import: open `daily-report.json`, copy all of it, and paste it onto an empty
workflow canvas (Ctrl/Cmd+V). Then pick the credentials in each node and set the Telegram chat id.
The weekly report below you build by hand the same way.

## 1. Credentials (Settings > Credentials)

| Name | Type | Values |
|---|---|---|
| `tradeline-reporter-trading` | Postgres | Host `postgres`, Database `trading`, User `reporter`, Password = `PG_REPORTER_PASSWORD` from `.env`, Port 5432, SSL disable |
| `tradeline-reporter-freqtrade` | Postgres | Same, but Database `freqtrade` |
| `tradeline-telegram` | Telegram API | Access token = `TELEGRAM_TOKEN` |

Use only **Telegram > Send Message** nodes. Never add a **Telegram Trigger**: it would take the bot's
updates away from Freqtrade and your `/status`, `/stopentry` and `/forceexit` commands would stop working.

## 2. Daily report (21:00 UTC)

Schedule Trigger (every day, 21:00) → Postgres `freqtrade` (Query 1) → Postgres `trading` (Query 2)
→ Code (format text) → Telegram Send Message (chat id = `TELEGRAM_CHAT_ID`).

**Query 1, trades today** (credential `tradeline-reporter-freqtrade`):

```sql
select
  count(*) filter (where not is_open and close_date >= date_trunc('day', now() at time zone 'utc')) as closed_today,
  coalesce(sum(close_profit_abs) filter (where not is_open and close_date >= date_trunc('day', now() at time zone 'utc')), 0) as pnl_today,
  count(*) filter (where not is_open and close_profit_abs > 0 and close_date >= date_trunc('day', now() at time zone 'utc')) as wins_today,
  count(*) filter (where is_open) as open_now,
  coalesce(sum(close_profit_abs) filter (where not is_open), 0) as pnl_all_time
from trades;
```

**Query 2, safety and news** (credential `tradeline-reporter-trading`):

```sql
select
  (select kill_switch from control.bot_state) as kill_switch,
  (select reason from control.bot_state) as kill_reason,
  (select round(peak_equity, 2) from control.bot_state) as peak_equity,
  (select count(*) from control.kill_switch_log where action = 'trip' and ts > now() - interval '24 hours') as trips_24h,
  (select count(*) from analyst.vetoes where created_at > now() - interval '24 hours') as vetoes_24h,
  (select string_agg(pair || ': ' || reason, E'\n') from analyst.vetoes where created_at > now() - interval '24 hours') as veto_list,
  (select count(*) from news.items where fetched_at > now() - interval '24 hours') as news_items_24h,
  (select string_agg(source, ', ') from news.source_status where last_ok_at < now() - interval '1 hour' or last_ok_at is null) as stale_sources,
  (select string_agg(label || ' ' || to_char(starts_at, 'Dy HH24:MI'), E'\n' order by starts_at)
     from news.blackouts where starts_at between now() and now() + interval '24 hours') as blackouts_next_24h,
  (select coalesce(sum(input_tokens), 0) || ' in / ' || coalesce(sum(output_tokens), 0) || ' out'
     from analyst.runs where started_at > now() - interval '24 hours') as ai_tokens_24h;
```

**Code node** (JavaScript, "Run once for all items"):

```js
const t = $('Trades today').first().json;      // rename to match your node names
const s = $input.first().json;
const lines = [
  `Tradeline daily report`,
  `Closed today: ${t.closed_today} (${t.wins_today} wins), P&L ${Number(t.pnl_today).toFixed(2)} USDT`,
  `Open now: ${t.open_now}. All-time P&L ${Number(t.pnl_all_time).toFixed(2)} USDT`,
  `Kill switch: ${s.kill_switch ? 'ON (' + s.kill_reason + ')' : 'off'}. Trips in 24h: ${s.trips_24h}`,
  `AI vetoes in 24h: ${s.vetoes_24h}` + (s.veto_list ? `\n${s.veto_list}` : ''),
  `News items in 24h: ${s.news_items_24h}` + (s.stale_sources ? `. Stale sources: ${s.stale_sources}` : ''),
  `Blackouts next 24h:` + (s.blackouts_next_24h ? `\n${s.blackouts_next_24h}` : ' none'),
  `AI tokens 24h: ${s.ai_tokens_24h}`,
];
return [{ json: { text: lines.join('\n') } }];
```

## 3. Weekly report (Sunday 18:00 UTC)

Same shape. Query (credential `tradeline-reporter-freqtrade`):

```sql
select pair,
       count(*) as trades,
       count(*) filter (where close_profit_abs > 0) as wins,
       round(sum(close_profit_abs)::numeric, 2) as pnl,
       round(avg(close_profit * 100)::numeric, 2) as avg_pct,
       string_agg(distinct exit_reason, ', ') as exit_reasons
from trades
where not is_open and close_date > now() - interval '7 days'
group by pair order by pnl desc;
```

Add a second query for vetoes that were followed by big moves, so you can judge whether the AI helps:

```sql
select v.created_at, v.pair, v.reason, s.title
from analyst.vetoes v left join news.stories s on s.id = v.story_id
where v.created_at > now() - interval '7 days' order by v.created_at;
```

## 4. Export for backups

`bin/backup` dumps the whole `n8n` database, so workflows and (encrypted) credentials are included.
Restoring needs the same `N8N_ENCRYPTION_KEY`, which is in the backed-up `.env`.
