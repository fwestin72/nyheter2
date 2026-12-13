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
