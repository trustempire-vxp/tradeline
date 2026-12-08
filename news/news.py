"""
News collector: polls news sources and the economic calendar, merges duplicates into stories,
gives each story a rule-based urgency score, and builds no-entry blackout windows.
No AI and no access to trading: it only writes to the `news` schema.
"""
import html
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import feedparser
import psycopg
import requests
import yaml
from rapidfuzz import fuzz

sys.path.insert(0, "/app/common")
import tg  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("news")

DSN = os.environ["NEWS_DSN"]
CONFIG = yaml.safe_load(open(os.environ.get("SOURCES_FILE", "/app/sources.yaml")))
HTTP = requests.Session()
HTTP.headers["User-Agent"] = "tradeline-news/1.0"
TIMEOUT = 15
MATCH_THRESHOLD = 85            # rapidfuzz token_sort_ratio for "same headline"
MATCH_WINDOW_H = 6


def now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------- helpers ----------------
TRACKING = re.compile(r"^(utm_|amp$|ref$|cmpid$|guccounter$|fbclid$|gclid$)")


def clean_url(url: str) -> str:
    p = urlsplit(url.strip())
    q = [(k, v) for k, v in parse_qsl(p.query) if not TRACKING.match(k)]
    host = p.netloc.lower().removeprefix("www.")
    path = re.sub(r"/amp/?$", "/", p.path).rstrip("/") or "/"
    return urlunsplit(("https", host, path, urlencode(q), ""))


def norm_title(title: str) -> str:
    t = html.unescape(title).lower()
    t = re.sub(r"\s[-|–]\s[^-|–]{2,40}$", "", t)    # drop " - Source Name" suffixes
    t = re.sub(r"[^a-z0-9$% ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def strip_html(text: str | None, limit: int = 400) -> str | None:
    if not text:
        return None
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(text))).strip()[:limit] or None


def kw_regex(words: list[str]) -> re.Pattern:
    return re.compile(r"\b(" + "|".join(re.escape(w) for w in words) + r")\b", re.I)


KW_HIGH = kw_regex(CONFIG["keywords"]["high"])
KW_MED = kw_regex(CONFIG["keywords"]["medium"])
KW_ASSET = kw_regex(CONFIG["keywords"]["assets"])


def urgency(title: str, summary: str | None, weight: float, n_sources: int, published: datetime | None) -> int:
    text = f"{title} {summary or ''}"
    high = len(set(m.lower() for m in KW_HIGH.findall(text)))
    med = len(set(m.lower() for m in KW_MED.findall(text)))
    score = min(50, 30 * (high > 0) + 10 * max(0, high - 1)) + min(20, 10 * med)
    score += 10 if KW_ASSET.search(text) else 0
    score *= weight
    score += 10 if weight >= 1.5 else 0                      # official source bonus
    score += min(45, 15 * max(0, n_sources - 1))             # corroboration
    if published:
        age_min = (now() - published).total_seconds() / 60
        if age_min > 10:
            score *= 0.5 ** ((age_min - 10) / 30)            # freshness decay
    return int(max(0, min(100, score)))


# ---------------- fetchers: each returns a list of dicts (url, title, summary, published) ----------------
ETAGS: dict[str, dict] = {}


def fetch_rss(src) -> list[dict]:
    headers = {}
    cache = ETAGS.get(src["name"], {})
    if cache.get("etag"):
        headers["If-None-Match"] = cache["etag"]
    if cache.get("modified"):
        headers["If-Modified-Since"] = cache["modified"]
    r = HTTP.get(src["url"], headers=headers, timeout=TIMEOUT)
    if r.status_code == 304:
        return []
    r.raise_for_status()
    ETAGS[src["name"]] = {"etag": r.headers.get("ETag"), "modified": r.headers.get("Last-Modified")}
    feed = feedparser.parse(r.content)
    out = []
    for e in feed.entries[:50]:
        if not e.get("link") or not e.get("title"):
            continue
        t = e.get("published_parsed") or e.get("updated_parsed")
        out.append({"url": e.link, "title": e.title, "summary": strip_html(e.get("summary")),
                    "published": datetime(*t[:6], tzinfo=timezone.utc) if t else None})
    return out


def fetch_finnhub(src) -> list[dict]:
    r = HTTP.get("https://finnhub.io/api/v1/news",
                 params={"category": src["finnhub_category"], "token": os.environ["FINNHUB_KEY"]}, timeout=TIMEOUT)
    r.raise_for_status()
    return [{"url": a["url"], "title": a["headline"], "summary": strip_html(a.get("summary")),
             "published": datetime.fromtimestamp(a["datetime"], timezone.utc)}
            for a in r.json()[:50] if a.get("url") and a.get("headline")]


def fetch_cryptopanic(src) -> list[dict]:
    params = {"auth_token": os.environ["CRYPTOPANIC_KEY"], "public": "true"}
    if src.get("filter"):
        params["filter"] = src["filter"]
    r = HTTP.get(src["url"], params=params, timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for p in r.json().get("results", [])[:50]:
        url = p.get("original_url") or p.get("url") or f"https://cryptopanic.com/news/{p.get('id')}/{p.get('slug', '')}"
        pub = p.get("published_at")
        out.append({"url": url, "title": p.get("title", ""), "summary": strip_html(p.get("description")),
                    "published": datetime.fromisoformat(pub.replace("Z", "+00:00")) if pub else None})
    return [o for o in out if o["title"]]


def fetch_gdelt(src) -> list[dict]:
    r = HTTP.get("https://api.gdeltproject.org/api/v2/doc/doc",
                 params={"query": src["query"], "mode": "ArtList", "format": "json",
                         "maxrecords": 75, "timespan": "30min", "sort": "DateDesc"}, timeout=30)
    r.raise_for_status()
    if not r.text.strip().startswith("{"):
        return []      # GDELT returns plain text for empty results or bad queries
    out = []
    for a in r.json().get("articles", []):
        seen = a.get("seendate")
        out.append({"url": a["url"], "title": a.get("title", ""), "summary": None,
                    "published": datetime.strptime(seen, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc) if seen else None})
    return [o for o in out if o["title"]]


def fetch_bybit(src) -> list[dict]:
    r = HTTP.get("https://api.bybit.com/v5/announcements/index",
                 params={"locale": "en-US", "limit": 20}, timeout=TIMEOUT)
    r.raise_for_status()
    return [{"url": a["url"], "title": f"Bybit: {a['title']}", "summary": strip_html(a.get("description")),
             "published": datetime.fromtimestamp(int(a.get("publishTime") or a["dateTimestamp"]) / 1000, timezone.utc)}
            for a in r.json()["result"]["list"]]


FETCHERS = {"rss": fetch_rss, "finnhub": fetch_finnhub, "cryptopanic": fetch_cryptopanic,
            "gdelt": fetch_gdelt, "bybit": fetch_bybit}


# ---------------- storing items and merging stories ----------------
def store_items(conn, src, items: list[dict]) -> int:
    new = 0
    for it in items:
        url = clean_url(it["url"])
        if conn.execute("select 1 from news.items where url = %s", (url,)).fetchone():
            continue                                             # step 1: same link
        nt = norm_title(it["title"])
        story = None
        if len(nt.split()) >= 4:                                 # step 2: same headline
            for sid, other, sources in conn.execute(
                    "select id, norm_title, sources from news.stories where merged_into is null "
                    "and first_seen_at > now() - make_interval(hours => %s)", (MATCH_WINDOW_H,)).fetchall():
                if fuzz.token_sort_ratio(nt, other) >= MATCH_THRESHOLD:
                    story = (sid, sources)
                    break
        if story:
            sid, sources = story
            sources = sorted(set(sources) | {src["name"]})
        else:
            sid, sources = None, [src["name"]]
        score = urgency(it["title"], it["summary"], float(src["weight"]), len(sources), it["published"])
        if sid:
            conn.execute("update news.stories set sources = %s, urgency = greatest(urgency, %s), updated_at = now() "
                         "where id = %s", (sources, score, sid))
        else:
            sid = conn.execute("insert into news.stories (title, norm_title, category, sources, urgency) "
                               "values (%s, %s, %s, %s, %s) returning id",
                               (it["title"][:500], nt, src["category"], sources, score)).fetchone()[0]
        conn.execute("insert into news.items (url, source, category, title, summary, published_at, story_id) "
                     "values (%s, %s, %s, %s, %s, %s, %s) on conflict (url) do nothing",
                     (url, src["name"], src["category"], it["title"][:500], it["summary"], it["published"], sid))
        new += 1
    return new


# ---------------- calendar and blackouts ----------------
def fetch_calendar(conn, src) -> int:
    r = HTTP.get(src["url"], headers={"X-API-Key": os.environ["FINANCE_CALENDAR_KEY"]},
                 params={"currency": src.get("currency", "USD"), "limit": 200}, timeout=TIMEOUT)
    r.raise_for_status()
    body = r.json()
    rows = body if isinstance(body, list) else body.get("data") or body.get("events") or body.get("items") or []
    n = 0
    for e in rows:
        when = e.get("release_at_utc") or e.get("datetime_utc") or e.get("date_utc")
        title = e.get("title") or e.get("event") or e.get("name")
        if not when or not title:
            continue
        upsert_event(conn, src["name"], title, e.get("country") or e.get("currency"),
                     str(e.get("impact", "")).lower() or None,
                     datetime.fromisoformat(str(when).replace("Z", "+00:00")),
                     e.get("forecast"), e.get("previous") or e.get("prior"), e.get("actual"))
        n += 1
    if n == 0:
        log.warning("calendar returned no usable events; check field names in fetch_calendar(): %s", str(body)[:300])
    return n


def upsert_event(conn, source, title, country, impact, release_at, forecast=None, previous=None, actual=None):
    conn.execute(
        "insert into news.events (source, title, country, impact, release_at, forecast, previous, actual) "
        "values (%s,%s,%s,%s,%s,%s,%s,%s) on conflict (source, title, release_at) do update set "
        "impact = excluded.impact, forecast = excluded.forecast, previous = excluded.previous, actual = excluded.actual",
        (source, title[:300], country, impact, release_at,
         None if forecast is None else str(forecast), None if previous is None else str(previous),
         None if actual is None else str(actual)))


def load_manual_events(conn) -> None:
    for m in CONFIG.get("manual_events", []):
        local = datetime.strptime(m["local_time"], "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(m["tz"]))
        upsert_event(conn, "manual", m["title"], "US", m.get("impact", "high"), local.astimezone(timezone.utc))


def build_blackouts(conn) -> None:
    rules = [(re.compile(b["pattern"], re.I), b) for b in CONFIG["blackouts"]]
    for eid, title, impact, country, release in conn.execute(
            "select id, title, impact, country, release_at from news.events "
            "where release_at between now() - interval '3 hours' and now() + interval '8 days'").fetchall():
        if country and country.upper() not in ("US", "USA", "USD", "UNITED STATES"):
            continue
        for rx, b in rules:
            if not rx.search(title):
                continue
            if b.get("impact") and (impact or "") != b["impact"]:
                continue
            if b["pattern"] != ".*" and impact not in (None, "", "high", "medium"):
                continue
            starts, ends = release - timedelta(minutes=b["before"]), release + timedelta(minutes=b["after"])
            conn.execute("insert into news.blackouts (event_id, label, starts_at, ends_at) values (%s,%s,%s,%s) "
                         "on conflict (event_id) do update set label = excluded.label, "
                         "starts_at = excluded.starts_at, ends_at = excluded.ends_at",
                         (eid, title, starts, ends))
            break


def notify_blackouts(conn) -> None:
    for bid, label, starts, ends in conn.execute(
            "select id, label, starts_at, ends_at from news.blackouts "
            "where not notified and starts_at <= now() and ends_at > now()").fetchall():
        tg.send(f"No new entries {starts:%H:%M} to {ends:%H:%M} UTC: {label}. Open trades keep their stops.")
        conn.execute("update news.blackouts set notified = true where id = %s", (bid,))


# ---------------- main loop ----------------
def mark(conn, name: str, ok: bool, err: str | None = None) -> None:
    if ok:
        conn.execute("insert into news.source_status (source, last_ok_at, fail_count) values (%s, now(), 0) "
                     "on conflict (source) do update set last_ok_at = now(), fail_count = 0, last_error = null", (name,))
    else:
        conn.execute("insert into news.source_status (source, last_error, fail_count) values (%s, %s, 1) "
                     "on conflict (source) do update set last_error = excluded.last_error, "
                     "fail_count = news.source_status.fail_count + 1", (name, (err or "")[:500]))


def cleanup(conn) -> None:
    conn.execute("delete from news.items where fetched_at < now() - interval '90 days'")
    conn.execute("delete from news.stories s where first_seen_at < now() - interval '90 days' "
                 "and not exists (select 1 from news.items i where i.story_id = s.id) "
                 "and not exists (select 1 from news.stories m where m.merged_into = s.id)")
    conn.execute("delete from news.events where release_at < now() - interval '90 days'")


KEY_FOR_TYPE = {"finnhub": "FINNHUB_KEY", "cryptopanic": "CRYPTOPANIC_KEY", "calendar": "FINANCE_CALENDAR_KEY"}


def active_sources() -> list[dict]:
    """Sources whose API key is empty in .env are skipped, so an optional paid source can be left out."""
    out = []
    for s in CONFIG["sources"]:
        key = KEY_FOR_TYPE.get(s["type"])
        if key and not os.environ.get(key, "").strip():
            log.info("skipping %s: %s is empty", s["name"], key)
            continue
        out.append(s)
    return out


def main() -> None:
    sources = active_sources()
    next_due = {s["name"]: 0.0 for s in sources}
    fails = {s["name"]: 0 for s in sources}
    ok_recent: dict[str, float] = {}
    last_ping = last_clean = last_manual = 0.0
    while True:
        try:
            with psycopg.connect(DSN, connect_timeout=5, autocommit=True) as conn:
                t = time.monotonic()
                if t - last_manual > 3600:
                    load_manual_events(conn)
                    last_manual = t
                for src in sources:
                    if time.monotonic() < next_due[src["name"]]:
                        continue
                    interval = int(src["interval"]) if fails[src["name"]] < 5 else 900   # back off after 5 failures
                    next_due[src["name"]] = time.monotonic() + interval
                    try:
                        if src["type"] == "calendar":
                            n = fetch_calendar(conn, src)
                        else:
                            n = store_items(conn, src, FETCHERS[src["type"]](src))
                        fails[src["name"]] = 0
                        ok_recent[src["name"]] = time.monotonic()
                        mark(conn, src["name"], True)
                        if n:
                            log.info("%s: %d new", src["name"], n)
                    except Exception as err:
                        fails[src["name"]] += 1
                        mark(conn, src["name"], False, repr(err))
                        log.warning("%s failed (%d in a row): %s", src["name"], fails[src["name"]], err)
                build_blackouts(conn)
                notify_blackouts(conn)
                if time.monotonic() - last_clean > 86400:
                    cleanup(conn)
                    last_clean = time.monotonic()
                healthy = sum(1 for s in sources if time.monotonic() - ok_recent.get(s["name"], -1e9)
                              < 3 * int(s["interval"]) + 60)
                if healthy * 2 >= len(sources) and time.monotonic() - last_ping > 110:
                    tg.ping("HC_NEWS_URL")
                    last_ping = time.monotonic()
        except Exception as err:
            log.exception("news loop failed: %s", err)
        time.sleep(10)


if __name__ == "__main__":
    main()
