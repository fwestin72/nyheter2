"""Larmet när Claude-krediterna är slut eller utgiftsgränsen är nådd."""
from app import config, db

from conftest import BAD_REQUEST, BILLING, CLUSTER_OK, SPEND_LIMIT, STORY_OK, ok

ALERT = ("admin@example.invalid", "Nyhetsappen: Claude-krediterna är slut")


def test_lyckad_korning(app):
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    r = app.run()
    assert r["status"] == "ok", r["message"]
    assert r["billing_error"] == 0
    assert len(app.sent) == 1 and app.sent[0][1].startswith("Nyheter")


def test_slut_pa_krediter_ger_ett_larm(app):
    app.api(BILLING, ok(STORY_OK))
    r = app.run()
    assert r["status"] == "error"
    assert r["billing_error"] == 1
    assert app.sent == [ALERT]
    assert "Krediterna" in r["message"] and "larm mejlat" in r["message"]


def test_inget_nytt_larm_vid_upprepat_fel(app):
    app.api(BILLING, ok(STORY_OK))
    app.run()
    r = app.run()
    assert app.sent == []
    assert "larm redan skickat" in r["message"]


def test_nytt_larm_efter_lyckad_korning(app):
    app.api(BILLING, ok(STORY_OK))
    app.run()
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    assert app.run()["status"] == "ok"
    app.api(BILLING, ok(STORY_OK))
    app.run()
    assert app.sent == [ALERT]


def test_utgiftsgrans_i_skrivsteget_avbryter_direkt(app):
    app.api(ok(CLUSTER_OK), SPEND_LIMIT)
    r = app.run()
    assert r["status"] == "error"
    assert app.calls == ["cluster", "write"]
    assert app.sent == [ALERT]
    assert "Månadsgränsen" in r["message"]


def test_vanligt_api_fel_ger_inget_kreditlarm(app):
    app.api(ok(CLUSTER_OK), BAD_REQUEST)
    r = app.run()
    assert r["status"] == "error"
    assert r["billing_error"] == 0
    assert ALERT not in app.sent  # men ett hälsolarm, se test_health.py
    assert app.calls.count("write") == 3  # nyheterna hoppas över en i taget som förut
    assert "Inga nyheter kunde skrivas" in r["message"]


def test_gammal_databas_uppgraderas(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "gammal.db"))
    with db.connect() as conn:
        conn.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, started_at TEXT, finished_at TEXT, status TEXT, "
                     "message TEXT, input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0)")
        conn.execute("INSERT INTO runs(status, message) VALUES ('ok', 'gammal')")
    db.init()
    with db.connect() as conn:
        row = conn.execute("SELECT debug, billing_error, health FROM runs WHERE id=1").fetchone()
    assert row["billing_error"] == 0
    assert row["health"] is None
