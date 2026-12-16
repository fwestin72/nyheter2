import pytest
"""Gränsen för hur många artiklar som skickas till grupperingen (MAX_ARTICLES)."""
from conftest import CLUSTER_OK, STORY_OK, ok


def test_artikelgransen_syns_i_meddelandet(app, monkeypatch):
    from app import config
    monkeypatch.setattr(config, "MAX_ARTICLES", 8)  # den falska hämtningen ger 8 artiklar
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    r = app.run()
    assert r["status"] == "ok"
    assert "artikelgränsen (8) nådd" in r["message"]


def test_under_artikelgransen_ingen_markering(app):
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    assert "artikelgränsen" not in app.run()["message"]


def test_rensning_foljer_installningarna(app, monkeypatch):
    import datetime as dt
    from app import config, db
    now = dt.datetime.now(dt.timezone.utc)
    ago = lambda days: (now - dt.timedelta(days=days)).isoformat(timespec="seconds")  # noqa: E731
    with db.connect() as conn:
        for rid, days in ((1, 400), (2, 200)):
            conn.execute("INSERT INTO runs(id, started_at, status) VALUES (?,?,'ok')", (rid, ago(days)))
            conn.execute("INSERT INTO stories(run_id, rank, section, headline, body, sources) VALUES (?,1,'Sverige','R','T','[]')", (rid,))
        for aid, days in ((1, 10), (2, 3)):
            conn.execute("INSERT INTO articles(id, source, region, url, title, summary, published, fetched_at) VALUES (?,?,?,?,?,?,?,?)",
                         (aid, "K", "Sverige", f"https://example.invalid/a{aid}", "T", "", ago(days), ago(days)))
        db.cleanup(conn)
        assert [r[0] for r in conn.execute("SELECT id FROM runs")] == [2]          # 365 dagar som standard
        assert [r[0] for r in conn.execute("SELECT run_id FROM stories")] == [2]
        assert [r[0] for r in conn.execute("SELECT id FROM articles")] == [2]      # 7 dagar
        monkeypatch.setattr(config, "KEEP_STORIES_DAYS", 30)
        db.cleanup(conn)
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


@pytest.mark.parametrize("keep", [0, -1])
def test_noll_eller_minus_ett_raderar_aldrig_nyheter(app, monkeypatch, keep):
    import datetime as dt
    from app import config, db
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=5000)).isoformat(timespec="seconds")
    monkeypatch.setattr(config, "KEEP_STORIES_DAYS", keep)
    with db.connect() as conn:
        conn.execute("INSERT INTO runs(id, started_at, status) VALUES (1,?,'ok')", (old,))
        conn.execute("INSERT INTO stories(run_id, rank, section, headline, body, sources) VALUES (1,1,'Sverige','R','T','[]')")
        conn.execute("INSERT INTO articles(id, source, region, url, title, summary, published, fetched_at) VALUES (1,'K','Sverige','https://example.invalid/x','T','',?,?)", (old, old))
        db.cleanup(conn)
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM stories").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 0  # artiklarna rensas som vanligt


@pytest.mark.parametrize("days", [0, -1])
def test_artiklar_sparas_for_alltid(app, monkeypatch, days):
    from app import config, db
    monkeypatch.setattr(config, "KEEP_ARTICLES_DAYS", days)
    with db.connect() as conn:
        conn.execute("INSERT INTO articles(source, url, title, fetched_at) VALUES ('A', 'u', 'T', '2000-01-01T00:00:00+00:00')")
        conn.commit()
        db.cleanup(conn)
        assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 1
