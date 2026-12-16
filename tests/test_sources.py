"""Sidan Källor: hur ofta varje källa kommer med i nyheterna."""
import datetime as dt
import json

from app import config, db
from test_web import web  # noqa: F401 (fixture)


def ago(days):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat(timespec="seconds")


def setup_data(tmp_path, monkeypatch):
    feeds = tmp_path / "feeds.txt"
    feeds.write_text(
        "# kommentar\nSVT | Sverige | https://svt.invalid/rss\nBBC | Storbritannien | https://bbc.invalid/rss\n"
        "AP | USA | https://news.google.com/rss/search?q=site:apnews.com\nTyst | Asien | https://tyst.invalid/rss\n",
        encoding="utf-8")
    monkeypatch.setattr(config, "FEEDS_FILE", str(feeds))

    def src(*names):
        return json.dumps([{"source": n, "url": f"https://{n.lower()}.invalid/a{i}", "title": "T"}
                           for i, n in enumerate(names)])
    with db.connect() as conn:
        conn.execute("INSERT INTO runs(id, started_at, status, message) VALUES (1, ?, 'ok', "
                     "'2 nyheter · 3 händelser hoppades över (bara rubriker)')", (ago(2),))
        conn.execute("INSERT INTO runs(id, started_at, status, message) VALUES (2, ?, 'ok', 'x')", (ago(60),))
        conn.execute("INSERT INTO stories(run_id, rank, section, headline, body, sources) VALUES (1,1,'Sverige','A','',?)",
                     (src("SVT", "BBC", "BBC"),))
        conn.execute("INSERT INTO stories(run_id, rank, section, headline, body, sources) VALUES (1,2,'Världen','B','',?)",
                     (src("BBC", "AP"),))
        conn.execute("INSERT INTO stories(run_id, rank, section, headline, body, sources) VALUES (2,1,'Världen','C','',?)",
                     (src("Gammal",),))
        for i, (s, url) in enumerate([("BBC", "https://bbc.invalid/a0"), ("BBC", "https://bbc.invalid/x"),
                                      ("SVT", "https://svt.invalid/a0"), ("Tyst", "https://tyst.invalid/1")]):
            conn.execute("INSERT INTO articles(id, source, region, url, title) VALUES (?,?,?,?, 'T')", (i + 1, s, "R", url))
        conn.execute("INSERT INTO feed_status(url, source, ok) VALUES ('https://svt.invalid/rss','SVT',1)")
        conn.execute("INSERT INTO feed_status(url, source, ok) VALUES ('https://tyst.invalid/rss','Tyst',0)")
        conn.commit()


def row(page, name):
    start = page.index(f"<td>{name}")
    return page[start:page.index("</tr>", start)]


def test_nyheter_per_kalla_under_perioden(web, tmp_path, monkeypatch):
    setup_data(tmp_path, monkeypatch)
    page = web.get("/kallor").text
    assert "2 nyheter under perioden (30 dagar)" in page
    bbc = row(page, "BBC")
    assert "<td>2</td><td>100 %</td>" in bbc  # två källor i samma nyhet räknas en gång
    assert "<td>2</td><td>1 (50 %)</td>" in bbc  # hämtade och kom med
    assert "<td>1</td><td>50 %</td>" in row(page, "SVT")
    assert "(bara rubrik)" in row(page, "AP")
    assert "Inte med i någon nyhet under perioden: Tyst." in page
    assert "<span class='err'>Fel</span>" in row(page, "Tyst")
    assert "3 händelser hoppades över" in page
    assert "Gammal" not in page  # utanför perioden
    assert page.index("<td>BBC") < page.index("<td>SVT") < page.index("<td>Tyst")


def test_hela_tiden_och_borttagna_kallor(web, tmp_path, monkeypatch):
    setup_data(tmp_path, monkeypatch)
    page = web.get("/kallor?dagar=0").text
    assert "3 nyheter under perioden (allt)" in page
    assert "<b>allt</b>" in page and "href='/kallor?dagar=30'" in page
    assert "(inte längre i feeds.txt)" in row(page, "Gammal")


def test_tom_databas(web):
    page = web.get("/kallor?dagar=7").text
    assert "0 nyheter under perioden (7 dagar)" in page
    assert "hoppades över" not in page


def test_lankar_till_kallor(web):
    for url in ("/", "/status", "/installningar"):
        assert "href='/kallor'" in web.get(url).text


def test_saknad_feeds_txt(web, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FEEDS_FILE", str(tmp_path / "finns-inte.txt"))
    assert web.get("/kallor").status_code == 200
