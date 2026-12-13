"""Webbsidorna och knapparna (main.py), via FastAPI:s testklient utan schemaläggaren."""
import pytest
from fastapi.testclient import TestClient

from app import config, db, inbox, main

from conftest import CLUSTER_OK, STORY_OK, ok


class SyncThread:
    """Kör knapparnas bakgrundsjobb direkt, så att testet kan se resultatet."""

    def __init__(self, target, daemon=None):
        self.target = target

    def start(self):
        self.target()


@pytest.fixture
def web(app, monkeypatch):
    monkeypatch.setattr(main.threading, "Thread", SyncThread)
    return TestClient(main.app)  # utan "with": lifespan och schemaläggaren startas inte


def sql(query, *args):
    with db.connect() as conn:
        rows = conn.execute(query, args).fetchall()
        conn.commit()
        return rows


# --- Startsidan ---

def test_startsidan_utan_nyheter(web):
    r = web.get("/")
    assert r.status_code == 200
    assert "Inga nyheter ännu" in r.text


def test_startsidan_visar_senaste_korningen(web, app):
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.run()
    r = web.get("/")
    assert r.text.count("<article>") == 3
    assert "En rubrik" in r.text
    assert "https://example.invalid/1" in r.text  # källänk
    assert r.text.index("<h2>Sverige</h2>") < r.text.index("<h2>Europa</h2>") < r.text.index("<h2>Världen</h2>")


def test_tidigare_korning_kan_valjas(web, app):
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    first = app.run()
    app.api(ok("Ekonomi | Annan | 7, 8"), ok(STORY_OK))
    app.run()
    assert "<h2>Ekonomi</h2>" in web.get("/").text
    old = web.get(f"/?run={first['id']}").text
    assert "<h2>Ekonomi</h2>" not in old and "<h2>Sverige</h2>" in old
    assert "<h2>Ekonomi</h2>" in web.get("/?run=9999").text  # okänd körning ger den senaste


def test_flera_artiklar_fran_samma_kalla_slas_ihop(web, app, monkeypatch):
    from app import pipeline
    orig = pipeline.fetch_feeds

    def fetch(conn, feeds, hours):
        orig(conn, feeds, hours)
        conn.execute("UPDATE articles SET source='SVT' WHERE id IN (1, 2)")
        conn.commit()

    monkeypatch.setattr(pipeline, "fetch_feeds", fetch)
    app.api(ok("Sverige | A | 1, 2"), ok(STORY_OK))
    app.run()
    r = web.get("/").text
    assert "SVT <sup>" in r  # "SVT ¹ ²"


def test_text_fran_claude_escapas(web, app):
    app.api(ok(CLUSTER_OK), ok("RUBRIK: <script>alert(1)</script>\nTEXT:\nEn tillräckligt lång text med <b>taggar</b> i som inte ska tolkas."))
    app.run()
    r = web.get("/").text
    assert "<script>alert(1)</script>" not in r and "&lt;script&gt;" in r


# --- Statussidan ---

def test_statussidan_med_allt_ifyllt(web, app, monkeypatch):
    monkeypatch.setattr(inbox, "enabled", lambda: True)
    app.feeds(2, 1)
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.run()
    now = db.now_utc()
    sql("INSERT INTO subscribers(email, subscribed_at) VALUES ('anna@example.invalid', ?)", now)
    sql("INSERT INTO pending_subscribers(email, code, requested_at) VALUES ('bo@example.invalid', 'k', ?)", now)
    sql("INSERT INTO inbox_log(at, sender, action) VALUES (?, 'anna@example.invalid', 'subscribe')", now)
    r = web.get("/status")
    assert r.status_code == 200
    t = r.text
    assert f"Appversion: <b>{config.VERSION}</b>" in t
    assert "3 nyheter från 8 artiklar" in t  # körningens meddelande
    assert "Prenumeranter (1)" in t and "anna@example.invalid" in t
    assert "Väntar på bekräftelse (1)" in t and "bo@example.invalid" in t
    assert "Senaste händelser i brevlådan" in t
    assert "Fel: 403 Forbidden" in t and t.count("class='ok'>OK<") == 2
    assert "Claudes grupperingssvar" in t


def test_statussidan_utan_prenumeration(web, monkeypatch):
    monkeypatch.setattr(inbox, "enabled", lambda: False)
    t = web.get("/status").text
    assert "Prenumeranter" not in t
    assert "<h2>Flöden</h2>" in t


def test_statussidan_escapar_flodesfel(web, app):
    sql("INSERT INTO feed_status(url, source, last_checked, ok, items, error) VALUES "
        "('https://example.invalid/x', 'X', ?, 0, 0, '<img src=x onerror=alert(1)>')", db.now_utc())
    t = web.get("/status").text
    assert "<img src=x" not in t and "&lt;img" in t


# --- Knapparna ---

def test_uppdatera_nu_startar_en_korning(web, app):
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    r = web.post("/run", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert sql("SELECT status FROM runs")[0]["status"] == "ok"
    assert len([s for s in app.sent if s[1].startswith("Nyheter")]) == 1


def test_testmejl_utan_sammanfattning(web, app):
    assert "ingen sammanfattning" in web.post("/mail-test").text


def test_testmejl_bara_till_fasta_mottagare(web, app):
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.run()
    sql("INSERT INTO subscribers(email, subscribed_at) VALUES ('anna@example.invalid', ?)", db.now_utc())
    app.sent.clear()
    r = web.post("/mail-test")
    assert "Testmejl (bara till MAIL_TO): mejl skickat till 1" in r.text
    assert [to for to, _ in app.sent] == ["admin@example.invalid"]


def test_testmejl_utan_smtp(web, monkeypatch):
    monkeypatch.setattr(config, "SMTP_HOST", "")
    assert "Mejl är inte inställt" in web.post("/mail-test").text


def test_ta_bort_prenumerant(web):
    now = db.now_utc()
    sql("INSERT INTO subscribers(email, subscribed_at) VALUES ('anna@example.invalid', ?)", now)
    sql("INSERT INTO pending_subscribers(email, code, requested_at) VALUES ('anna@example.invalid', 'k', ?)", now)
    r = web.post("/unsubscribe", data={"email": "Anna@Example.invalid"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/status"
    assert sql("SELECT * FROM subscribers") == [] and sql("SELECT * FROM pending_subscribers") == []
    assert sql("SELECT action FROM inbox_log")[0]["action"] == "borttagen manuellt"


def test_kontrollera_brevladan_nu(web, monkeypatch):
    calls = []
    monkeypatch.setattr(inbox, "check", lambda: calls.append(1))
    r = web.post("/inbox-check", follow_redirects=False)
    assert r.status_code == 303 and calls == [1]
