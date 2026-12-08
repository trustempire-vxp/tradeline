"""
AI analyst: reads news stories, tags them with Claude Haiku, and asks Claude Sonnet whether
new entries should be blocked for a while. It can ONLY write vetoes (block new entries for
15-240 minutes). It never opens, closes or sizes trades; the database role enforces that.

Two paths:
  fast path  - every 20 s: any story with urgency >= 70 that nobody analysed yet goes straight to Sonnet.
  regular    - every 15 min: Haiku tags all new stories and writes per-pair tags; stories it rates
               impact >= 4 go to Sonnet for a veto decision.
"""
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import anthropic
import psycopg
from pydantic import BaseModel

sys.path.insert(0, "/app/common")
import tg  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("analyst")

DSN = os.environ["ANALYST_DSN"]
PAIRS = [p.strip() for p in os.environ.get("PAIRS", "BTC/USDT:USDT,ETH/USDT:USDT").split(",") if p.strip()]
TAG_MODEL = os.environ.get("TAG_MODEL", "claude-haiku-5-5")
REVIEW_MODEL = os.environ.get("REVIEW_MODEL", "claude-sonnet-5-5")
FAST_URGENCY = 70
REVIEW_IMPACT = 4
REGULAR_EVERY_S = 15 * 60
FAST_EVERY_S = 20
MAX_STORIES = 40
VETO_MIN, VETO_MAX = 15, 240

client = None  # created in main() once ANTHROPIC_API_KEY is known to be set


# ---------------- output shapes (validated by the SDK, then checked again below) ----------------
class StoryTag(BaseModel):
    story_id: int
    impact: int                 # 1 (noise) .. 5 (market-moving now)
    assets: list[str]           # e.g. ["BTC", "ETH", "USD", "RISK"]
    duplicate_of: int | None    # another story_id in this batch that is the same news


class PairTag(BaseModel):
    pair: str
    regime: str                 # risk_on | risk_off | neutral
    event_risk: str             # low | medium | high
    tags: list[str]
    summary: str


class TagBatch(BaseModel):
    stories: list[StoryTag]
    pairs: list[PairTag]


class Veto(BaseModel):
    scope: str                  # a pair from the list, or "*" for all pairs
    minutes: int
    reason: str
    story_id: int


class Review(BaseModel):
    vetoes: list[Veto]
    notes: str


TAG_SYSTEM = f"""You tag financial and political news for a small crypto futures bot that trades {", ".join(PAIRS)}.
For every story give:
- impact 1-5 for crypto prices in the next 4 hours (1 noise, 2 minor, 3 notable, 4 likely to move BTC/ETH by more than 1%, 5 likely to move them sharply right now).
- assets it affects (BTC, ETH, USD, RISK for broad risk sentiment, or other tickers).
- duplicate_of: the story_id of an earlier story in the batch that reports the same event, otherwise null.
Then for every pair give regime (risk_on, risk_off, neutral), event_risk (low, medium, high), up to 5 short tags and a one-sentence summary.
Old news, opinion pieces, price recaps and listicles are impact 1 or 2. Be calibrated: most stories are 1-2."""

REVIEW_SYSTEM = f"""You are the risk reviewer for a small crypto futures bot trading {", ".join(PAIRS)}.
The bot has its own strategy, stop-losses and an automatic kill switch. Your ONLY power is a veto:
blocking NEW entries on a pair (or "*" for all pairs) for {VETO_MIN}-{VETO_MAX} minutes. You cannot open, close or resize trades.
Veto only when a story makes the next hours unusually unpredictable for these pairs: surprise central bank action,
war or major escalation, exchange hacks or insolvency, major regulatory action, US government shock, stablecoin depeg.
Do not veto for ordinary news, scheduled data (the bot already blocks entries around scheduled releases), or price moves alone.
Most reviews should return no vetoes. Keep each reason under 200 characters and cite the story_id."""


# ---------------- database helpers ----------------
def start_run(conn, kind: str) -> int:
    return conn.execute("insert into analyst.runs (kind) values (%s) returning id", (kind,)).fetchone()[0]


def finish_run(conn, run_id: int, status: str, usage: list) -> None:
    tin = sum(getattr(u, "input_tokens", 0) or 0 for u in usage)
    tout = sum(getattr(u, "output_tokens", 0) or 0 for u in usage)
    conn.execute("update analyst.runs set finished_at = now(), status = %s, input_tokens = %s, output_tokens = %s "
                 "where id = %s", (status[:200], tin, tout, run_id))


def reject(conn, run_id: int | None, raw, error: str) -> None:
    conn.execute("insert into analyst.rejected_outputs (run_id, raw, error) values (%s, %s, %s)",
                 (run_id, json.dumps(raw, default=str), error[:1000]))
    log.warning("rejected output: %s", error)


def load_stories(conn, where: str, params: tuple) -> list[dict]:
    rows = conn.execute(
        "select s.id, s.title, s.category, s.urgency, s.sources, s.first_seen_at, "
        "  (select string_agg(coalesce(i.summary, ''), ' | ') from (select summary from news.items "
        "     where story_id = s.id and summary is not null limit 2) i) "
        "from news.stories s where s.merged_into is null and s.analysed_at is null and " + where +
        " order by s.urgency desc, s.first_seen_at desc limit %s", params + (MAX_STORIES,)).fetchall()
    return [{"story_id": r[0], "title": r[1], "category": r[2], "urgency": r[3], "sources": r[4],
             "seen": r[5].strftime("%Y-%m-%d %H:%M UTC"), "summary": (r[6] or "")[:400]} for r in rows]


def context_block(conn) -> str:
    events = conn.execute("select title, release_at from news.events where release_at between now() and "
                          "now() + interval '24 hours' and impact = 'high' order by release_at limit 10").fetchall()
    active = conn.execute("select pair, reason, expires_at from analyst.vetoes where expires_at > now()").fetchall()
    lines = [f"Now: {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC"]
    lines += [f"Scheduled high-impact: {t} at {r:%Y-%m-%d %H:%M} UTC" for t, r in events] or ["No high-impact events in the next 24h."]
    lines += [f"Active veto: {p} until {e:%H:%M} UTC ({r})" for p, r, e in active] or ["No active vetoes."]
    return "\n".join(lines)


# ---------------- model calls ----------------
def call(model: str, system: str, user: str, shape, effort: str):
    resp = client.messages.parse(
        model=model,
        max_tokens=4000,
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": user}],
        output_format=shape,
        output_config={"effort": effort},
    )
    if resp.stop_reason == "refusal":
        raise ValueError(f"model refused ({model})")
    if resp.stop_reason == "max_tokens":
        raise ValueError(f"output cut off at max_tokens ({model})")
    if resp.parsed_output is None:
        raise ValueError(f"no parsed output ({model})")
    return resp.parsed_output, resp.usage


def tag(conn, run_id: int, stories: list[dict], usage: list) -> list[dict]:
    ids = {s["story_id"] for s in stories}
    out, u = call(TAG_MODEL, TAG_SYSTEM, context_block(conn) + "\n\nStories:\n" + json.dumps(stories), TagBatch, "low")
    usage.append(u)
    important = []
    by_id = {s["story_id"]: s for s in stories}
    for t in out.stories:
        if t.story_id not in ids:
            reject(conn, run_id, t.model_dump(), "unknown story_id from tagger")
            continue
        impact = max(1, min(5, t.impact))
        dup = t.duplicate_of if t.duplicate_of in ids and t.duplicate_of != t.story_id else None
        conn.execute("update news.stories set analysed_at = now(), impact = %s, assets = %s, merged_into = %s "
                     "where id = %s", (impact, [a[:20] for a in t.assets[:8]], dup, t.story_id))
        if impact >= REVIEW_IMPACT and dup is None:
            important.append(by_id[t.story_id])
    for p in out.pairs:
        if p.pair not in PAIRS:
            reject(conn, run_id, p.model_dump(), "pair tag for a pair not in the whitelist")
            continue
        conn.execute("insert into analyst.tags (run_id, pair, regime, event_risk, tags, summary) "
                     "values (%s, %s, %s, %s, %s, %s)",
                     (run_id, p.pair, p.regime[:20], p.event_risk[:20], [x[:40] for x in p.tags[:5]], p.summary[:500]))
    # stories the tagger skipped: mark analysed so they don't loop forever
    conn.execute("update news.stories set analysed_at = now() where id = any(%s) and analysed_at is null", (list(ids),))
    return important


def review(conn, run_id: int, stories: list[dict], usage: list) -> int:
    ids = {s["story_id"] for s in stories}
    out, u = call(REVIEW_MODEL, REVIEW_SYSTEM, context_block(conn) + "\n\nStories to review:\n" + json.dumps(stories),
                  Review, "medium")
    usage.append(u)
    n = 0
    for v in out.vetoes:
        scope = v.scope.strip()
        reason = " ".join(v.reason.split())[:300]
        if scope != "*" and scope not in PAIRS:
            reject(conn, run_id, v.model_dump(), f"veto scope {scope!r} is not '*' or a whitelisted pair")
            continue
        if v.story_id not in ids:
            reject(conn, run_id, v.model_dump(), "veto cites a story that was not in the input")
            continue
        if not reason:
            reject(conn, run_id, v.model_dump(), "empty veto reason")
            continue
        minutes = max(VETO_MIN, min(VETO_MAX, int(v.minutes)))
        expires = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        conn.execute("insert into analyst.vetoes (run_id, story_id, pair, reason, model, expires_at) "
                     "values (%s, %s, %s, %s, %s, %s)", (run_id, v.story_id, scope, reason, REVIEW_MODEL, expires))
        n += 1
        tg.send(f"AI veto: no new entries on {'all pairs' if scope == '*' else scope} for {minutes} min "
                f"(until {expires:%H:%M} UTC). {reason}")
    for s in stories:
        conn.execute("update news.stories set analysed_at = coalesce(analysed_at, now()) where id = %s", (s["story_id"],))
    return n


# ---------------- runs ----------------
def run(conn, kind: str) -> None:
    if kind == "fast":
        stories = load_stories(conn, "s.urgency >= %s and s.first_seen_at > now() - interval '2 hours'", (FAST_URGENCY,))
    else:
        stories = load_stories(conn, "s.first_seen_at > now() - interval '6 hours'", ())
    if not stories:
        if kind == "regular":
            tg.ping("HC_ANALYST_URL")
        return
    run_id, usage = start_run(conn, kind), []
    try:
        if kind == "fast":
            n = review(conn, run_id, stories, usage)
        else:
            important = tag(conn, run_id, stories, usage)
            n = review(conn, run_id, important, usage) if important else 0
        finish_run(conn, run_id, f"ok: {len(stories)} stories, {n} vetoes", usage)
        log.info("%s run: %d stories, %d vetoes", kind, len(stories), n)
        if kind == "regular":
            tg.ping("HC_ANALYST_URL")
    except Exception as err:
        # Failing to analyse never unblocks anything: the deterministic guards keep working.
        finish_run(conn, run_id, f"error: {err!r}", usage)
        reject(conn, run_id, None, repr(err))
        if kind == "regular":
            tg.ping("HC_ANALYST_URL", fail=True)


def main() -> None:
    global client
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        # Optional: without a key there are no AI vetoes; the kill switch, blackouts and price guard still work.
        log.warning("ANTHROPIC_API_KEY is empty: analyst is idle. Add the key to .env and restart to enable it.")
        while True:
            time.sleep(3600)
    client = anthropic.Anthropic(max_retries=3, timeout=90)
    last_regular = 0.0
    while True:
        try:
            with psycopg.connect(DSN, connect_timeout=5, autocommit=True) as conn:
                run(conn, "fast")
                if time.monotonic() - last_regular >= REGULAR_EVERY_S:
                    last_regular = time.monotonic()
                    run(conn, "regular")
        except Exception as err:
            log.exception("analyst loop failed: %s", err)
        time.sleep(FAST_EVERY_S)


if __name__ == "__main__":
    main()
