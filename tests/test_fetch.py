"""Hämtningen: RSS-tolkning, tidsgräns, flödesstatus och artikeltext (fetch.py) mot en falsk webbserver."""
import datetime as dt
from email.utils import format_datetime

import pytest

from app import db, fetch

httpx = fetch.httpx  # samma httpx som fetch.py använder (inte httpx2 som Anthropic-SDK:t)
FEED = "https://example.invalid/rss"


def rss(*items):
    """Ett RSS-flöde. Varje post är en dict med title, link, summary och age (timmar, None = inget datum)."""
    now = dt.datetime.now(dt.timezone.utc)
    xml = []
    for it in items:
        date = "" if it.get("age") is None else f"<pubDate>{format_datetime(now - dt.timedelta(hours=it['age']))}</pubDate>"
        link = f"<link>{it['link']}</link>" if it.get("link") else ""
        xml.append(f"<item><title>{it.get('title', '')}</title>{link}"
                   f"<description>{it.get('summary', '')}</description>{date}</item>")
    return ("<?xml version='1.0' encoding='utf-8'?><rss version='2.0'><channel><title>T</title>"
            + "".join(xml) + "</channel></rss>").encode("utf-8")


def item(n, age=1, **kw):
    return {"title": f"Rubrik {n}", "link": f"https://example.invalid/a/{n}", "summary": f"Ingress {n}", "age": age, **kw}


@pytest.fixture
def web(app, monkeypatch):
    """Falsk webb: routes[url] = (status, innehåll). Sparar alla anrop i web.requests."""
    class Web:
        routes = {}
        requests = []

    def handler(request):
        Web.requests.append(request)
        status, body = Web.routes.get(str(request.url), (404, b""))
        return httpx.Response(status, content=body if isinstance(body, bytes) else body.encode("utf-8"))

    real_client = httpx.Client
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(fetch.httpx, "Client", lambda **kw: real_client(transport=transport, **kw))
    monkeypatch.setattr(fetch.httpx, "get", lambda url, **kw: real_client(transport=transport, **kw).get(url))
    return Web


def articles():
    with db.connect() as conn:
        return conn.execute("SELECT * FROM articles ORDER BY url").fetchall()


def feed_status():
    with db.connect() as conn:
        return {r["source"]: r for r in conn.execute("SELECT * FROM feed_status")}


def fetch_all(feeds, hours=12):
    with db.connect() as conn:
        fetch.fetch_feeds(conn, feeds, hours)


def test_poster_sparas_med_kalla_och_region(web):
    web.routes[FEED] = (200, rss(item(1), item(2)))
    fetch_all([("Testkälla", "Sverige", FEED)])
    a = articles()
    assert [r["title"] for r in a] == ["Rubrik 1", "Rubrik 2"]
    assert {r["source"] for r in a} == {"Testkälla"} and {r["region"] for r in a} == {"Sverige"}
    assert a[0]["summary"] == "Ingress 1"
    assert feed_status()["Testkälla"]["ok"] == 1 and feed_status()["Testkälla"]["items"] == 2


def test_html_och_entiteter_tas_bort(web):
    web.routes[FEED] = (200, rss(item(1, title="Fr&#229;n &lt;b&gt;Bryssel&lt;/b&gt;", summary="&lt;p&gt;Text   med\n mellanrum&lt;/p&gt;")))
    fetch_all([("T", "EU", FEED)])
    a = articles()[0]
    assert a["title"] == "Från Bryssel"
    assert a["summary"] == "Text med mellanrum"


def test_gamla_poster_hoppas_over_men_poster_utan_datum_behalls(web):
    web.routes[FEED] = (200, rss(item(1, age=2), item(2, age=20), item(3, age=None)))
    fetch_all([("T", "EU", FEED)], hours=12)
    assert [r["title"] for r in articles()] == ["Rubrik 1", "Rubrik 3"]


def test_poster_utan_lank_eller_rubrik_hoppas_over(web):
    web.routes[FEED] = (200, rss(item(1), item(2, link=None), item(3, title="")))
    fetch_all([("T", "EU", FEED)])
    assert [r["title"] for r in articles()] == ["Rubrik 1"]


def test_hogst_30_poster_per_flode(web):
    web.routes[FEED] = (200, rss(*[item(n) for n in range(40)]))
    fetch_all([("T", "EU", FEED)])
    assert len(articles()) == fetch.MAX_ITEMS_PER_FEED == 30


def test_samma_artikel_sparas_bara_en_gang(web):
    web.routes[FEED] = (200, rss(item(1)))
    fetch_all([("T", "EU", FEED)])
    fetch_all([("T", "EU", FEED)])
    assert len(articles()) == 1


def test_trasigt_flode_markeras_och_ovriga_hamtas_anda(web):
    other = "https://example.invalid/annat"
    web.routes[FEED] = (403, "Forbidden")
    web.routes[other] = (200, rss(item(1)))
    fetch_all([("Trasig", "UK", FEED), ("Hel", "EU", other)])
    st = feed_status()
    assert st["Trasig"]["ok"] == 0 and "403" in st["Trasig"]["error"]
    assert st["Hel"]["ok"] == 1
    assert len(articles()) == 1


def test_borttagna_floden_glomms_i_statusen(web):
    web.routes[FEED] = (200, rss(item(1)))
    web.routes["https://example.invalid/gammal"] = (200, rss(item(2)))
    fetch_all([("Kvar", "EU", FEED), ("Gammal", "EU", "https://example.invalid/gammal")])
    fetch_all([("Kvar", "EU", FEED)])
    assert set(feed_status()) == {"Kvar"}


def test_webblasarlika_headers_skickas(web):
    web.routes[FEED] = (200, rss(item(1)))
    fetch_all([("T", "EU", FEED)])
    h = web.requests[0].headers
    assert "Mozilla" in h["user-agent"]
    assert h["accept"] == "*/*"  # Euronews krävde detta


# --- article_body ---

def saved_article(body=None):
    with db.connect() as conn:
        conn.execute("INSERT INTO articles(id, source, region, url, title, summary, published, fetched_at, body) "
                     "VALUES (1, 'T', 'EU', 'https://example.invalid/a/1', 'Rubrik', 'Ingressen', '', '', ?)", (body,))
        conn.commit()


def body_of():
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM articles WHERE id=1").fetchone()
        return fetch.article_body(conn, row), conn.execute("SELECT body FROM articles WHERE id=1").fetchone()[0]


def page(paragraph, n):
    return f"<html><body><article><h1>Rubrik</h1>{''.join(f'<p>{paragraph} {i}.</p>' for i in range(n))}</article></body></html>"


def test_artikeltext_hamtas_och_sparas(web, monkeypatch):
    web.routes["https://example.invalid/a/1"] = (200, page("Det här är en mening i brödtexten om händelsen", 20))
    saved_article()
    text, stored = body_of()
    assert "brödtexten" in text and len(text) > 200
    assert stored == text  # cachas i databasen


def test_artikeltext_kortas_till_4000_tecken(web):
    web.routes["https://example.invalid/a/1"] = (200, page("En lång mening som upprepas många gånger i texten", 200))
    saved_article()
    assert len(body_of()[0]) == 4000


def test_cachad_text_hamtas_inte_igen(web):
    saved_article(body="Redan sparad text")
    assert body_of()[0] == "Redan sparad text"
    assert web.requests == []


@pytest.mark.parametrize("status,html_page", [
    (200, page("Kort", 1)),   # betalvägg: för lite text
    (403, "Forbidden"),        # blockerad
    (404, ""),
])
def test_ingressen_anvands_nar_texten_saknas(web, status, html_page):
    web.routes["https://example.invalid/a/1"] = (status, html_page)
    saved_article()
    assert body_of() == ("Ingressen", "Ingressen")


def test_natverksfel_ger_ingressen(app, monkeypatch):
    def boom(url, **kw):
        raise fetch.httpx.ConnectError("nere")
    monkeypatch.setattr(fetch.httpx, "get", boom)
    saved_article()
    assert body_of()[0] == "Ingressen"


GN = "https://news.google.com/rss/articles/CBMiabc"


def test_google_news_ger_bara_rubrik(web):
    web.routes[FEED] = (200, rss(item(1, title="Stor händelse i Washington - AP News",
                                       link=GN, summary="Stor händelse i Washington AP News")))
    fetch_all([("AP", "USA", FEED)])
    a = articles()[0]
    assert a["title"] == "Stor händelse i Washington"
    assert a["summary"] == ""
    assert fetch.title_only(a["url"]) and not fetch.title_only("https://example.invalid/a/1")


def test_google_news_lankar_hamtas_inte(web, app):
    with db.connect() as conn:
        conn.execute("INSERT INTO articles(id, source, region, url, title, summary, published, fetched_at) "
                     "VALUES (1,'AP','USA',?,'R','', '2026-01-01', '2026-01-01')", (GN,))
        row = conn.execute("SELECT * FROM articles WHERE id=1").fetchone()
        assert fetch.article_body(conn, row) == ""
    assert web.requests == []
