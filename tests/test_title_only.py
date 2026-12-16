"""Källor med bara rubriker (AP och Reuters via Google News) i grupperingen och skrivandet."""
from conftest import STORY_OK, ok

from app import db

GN = "https://news.google.com/rss/articles/CBMi{}"




def rubriker_only_fetch(app, monkeypatch, ids):
    """Kör den vanliga falska hämtningen och gör sedan artiklarna ids till rubrik-artiklar."""
    from app import pipeline
    real = pipeline.fetch_feeds

    def fetch(conn, feeds, hours):
        real(conn, feeds, hours)
        for i in ids:
            conn.execute("UPDATE articles SET url=?, summary='' WHERE id=?", (GN.format(i), i))
        conn.commit()

    monkeypatch.setattr(pipeline, "fetch_feeds", fetch)


def test_rubrik_artiklar_marks_i_grupperingen(app, monkeypatch):
    rubriker_only_fetch(app, monkeypatch, [2])
    app.api(ok("Sverige | A | 1, 2"), ok(STORY_OK))
    app.run()
    cluster = next(p for t, p in app.prompts if t == "cluster")
    assert "2 | Källa2 (Sverige) | Rubrik 2 [bara rubrik]" in cluster
    assert "1 | Källa1 (Sverige) | Rubrik 1 — Ingress" in cluster


def test_handelse_med_bara_rubriker_hoppas_over(app, monkeypatch):
    rubriker_only_fetch(app, monkeypatch, [3, 4])
    app.api(ok("Sverige | A | 1, 2\nVärlden | B | 3, 4"), ok(STORY_OK))
    run = app.run()
    assert run["status"] == "ok"
    assert "1 händelser hoppades över (bara rubriker)" in run["message"]
    assert app.calls.count("write") == 1


def test_rubrik_artiklar_hamnar_sist(app, monkeypatch):
    from app import config, pipeline
    monkeypatch.setattr(config, "MAX_ARTICLES_PER_STORY", 2)
    monkeypatch.setattr(pipeline, "article_body",
                        lambda conn, a: "" if "google" in a["url"] else "Brödtext om händelsen. " * 5)
    rubriker_only_fetch(app, monkeypatch, [1, 2])
    app.api(ok("Sverige | A | 1, 2, 3"), ok(STORY_OK))
    app.run()
    write = next(p for t, p in app.prompts if t == "write")
    assert "Artikel 1: Källa3" in write and "Artikel 2: Källa1" in write
    assert "Text: (bara rubriken finns)" in write
    with db.connect() as conn:
        sources = conn.execute("SELECT sources FROM stories").fetchone()["sources"]
    assert "Källa1" in sources and "Källa2" in sources  # alla källor listas ändå


def test_bara_rubriker_overallt_ger_fel(app, monkeypatch):
    rubriker_only_fetch(app, monkeypatch, range(1, 9))
    app.api(ok("Sverige | A | 1, 2"), ok(STORY_OK))
    run = app.run()
    assert run["status"] == "error" and "bara rubriker" in run["message"]
