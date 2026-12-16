import calendar
import datetime as dt
import html
import logging
import re
from urllib.parse import urlparse

import feedparser
import httpx
import trafilatura

from .db import now_utc

log = logging.getLogger("nyhetsapp.fetch")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "*/*",
    "Accept-Language": "sv,en;q=0.8",
}
MAX_ITEMS_PER_FEED = 30
# Flöden som bara ger rubriker, t.ex. Google News för AP och Reuters. Länkarna går via
# Google och leder till en samtyckessida, så artikeltexten går inte att hämta.
TITLE_ONLY_HOSTS = ("news.google.com",)


def title_only(url: str) -> bool:
    """Sant om artikeln bara har en rubrik (ingen ingress och ingen hämtbar text)."""
    return (urlparse(url or "").hostname or "") in TITLE_ONLY_HOSTS


def _clean(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _entry_time(entry):
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            ts = calendar.timegm(t)
            return dt.datetime.fromtimestamp(ts, dt.timezone.utc)
    return None


def fetch_feeds(conn, feeds, hours_back: int):
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours_back)
    # Glöm status för flöden som inte längre finns i feeds.txt
    current = [url for _, _, url in feeds]
    conn.execute(
        f"DELETE FROM feed_status WHERE url NOT IN ({','.join('?' * len(current))})", current
    )
    with httpx.Client(headers=HEADERS, timeout=20, follow_redirects=True) as client:
        for source, region, url in feeds:
            try:
                r = client.get(url)
                r.raise_for_status()
                parsed = feedparser.parse(r.content)
                count = 0
                for e in parsed.entries[:MAX_ITEMS_PER_FEED]:
                    link = e.get("link")
                    title = _clean(e.get("title", ""))
                    if not link or not title:
                        continue
                    pub = _entry_time(e)
                    if pub and pub < cutoff:
                        continue
                    published = (pub or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds")
                    summary = _clean(e.get("summary", ""))[:600]
                    if title_only(link):
                        # Google News: "Rubrik - AP News", och ingressen är bara rubriken igen
                        title = re.sub(r"\s+-\s+[^-]{1,40}$", "", title)
                        summary = ""
                    conn.execute(
                        "INSERT OR IGNORE INTO articles(source, region, url, title, summary, published, fetched_at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (source, region, link, title, summary, published, now_utc()),
                    )
                    count += 1
                conn.execute(
                    "INSERT OR REPLACE INTO feed_status(url, source, last_checked, ok, items, error) VALUES (?,?,?,?,?,?)",
                    (url, source, now_utc(), 1, count, None),
                )
            except Exception as ex:  # noqa: BLE001
                log.warning("Flöde misslyckades: %s (%s): %s", source, url, ex)
                conn.execute(
                    "INSERT OR REPLACE INTO feed_status(url, source, last_checked, ok, items, error) VALUES (?,?,?,?,?,?)",
                    (url, source, now_utc(), 0, 0, str(ex)[:300]),
                )
            conn.commit()


def article_body(conn, row) -> str:
    """Hämtar artikelns brödtext (cachas). Faller tillbaka på RSS-ingressen vid betalvägg/fel."""
    if row["body"]:
        return row["body"]
    body = ""
    if title_only(row["url"]):
        return ""
    try:
        r = httpx.get(row["url"], headers=HEADERS, timeout=20, follow_redirects=True)
        if r.status_code == 200:
            body = trafilatura.extract(r.text, include_comments=False, include_tables=False) or ""
    except Exception as ex:  # noqa: BLE001
        log.info("Kunde inte hämta artikel %s: %s", row["url"], ex)
    body = body.strip()[:4000]
    if len(body) < 200:
        body = row["summary"] or ""
    conn.execute("UPDATE articles SET body = ? WHERE id = ?", (body, row["id"]))
    conn.commit()
    return body
