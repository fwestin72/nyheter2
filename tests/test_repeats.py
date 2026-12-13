"""Undvika upprepningar: förra utskickets nyheter skickas med, och uppdateringar märks."""
from app import config, db, mailer, main, pipeline

from conftest import BAD_REQUEST, CLUSTER_OK, STORY_OK, ok

CLUSTER_UPDATE = "Sverige | (uppdatering av 1) Händelse A, nu med beslut | 1, 2\nEuropa | Händelse D | 3, 4\nVärlden | Händelse E | 5, 6"
STORY_NEW = "RUBRIK: Ny rubrik om beslutet\nTEXT:\nDet här är en tillräckligt lång text om det som är nytt i händelsen i dag."


def prompt(app, kind, n=0):
    return [p for k, p in app.prompts if k == kind][n]


def stories(run_id):
    with db.connect() as conn:
        return conn.execute("SELECT * FROM stories WHERE run_id=? ORDER BY rank", (run_id,)).fetchall()


def test_forsta_korningen_har_ingen_lista(app):
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.run()
    assert "Läsarna har redan fått" not in prompt(app, "cluster")
    assert "UPPDATERING" not in prompt(app, "write")


def test_forra_utskickets_rubriker_skickas_med(app):
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.run()
    app.run()
    p = prompt(app, "cluster")
    assert "Läsarna har redan fått" in p
    assert "1 | Sverige | En rubrik" in p
    assert "3 | Världen | En rubrik" in p


def test_misslyckad_korning_raknas_inte_som_forra(app):
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.run()
    app.api(ok(CLUSTER_OK), BAD_REQUEST)
    app.run()
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.run()
    assert "1 | Sverige | En rubrik" in prompt(app, "cluster")


def test_uppdatering_far_tidigare_text_och_marks(app):
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    first = app.run()
    app.api(ok(CLUSTER_UPDATE), ok(STORY_NEW))
    second = app.run()
    assert second["status"] == "ok"
    old, new = stories(first["id"]), stories(second["id"])
    assert new[0]["update_of"] == old[0]["id"]
    assert new[1]["update_of"] is None and new[2]["update_of"] is None
    w = prompt(app, "write", 0)
    assert "UPPDATERING" in w and old[0]["body"] in w
    assert "UPPDATERING" not in prompt(app, "write", 1)


def test_uppdatering_syns_i_mejl_och_pa_webben(app):
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.run()
    app.api(ok(CLUSTER_UPDATE), ok(STORY_NEW))
    r = app.run()
    with db.connect() as conn:
        run = conn.execute("SELECT * FROM runs WHERE id=?", (r["id"],)).fetchone()
    _, text, body = mailer._build(run, stories(r["id"]))
    assert text.count("[Uppdatering] ") == 1
    assert body.count(">Uppdatering</div>") == 1
    assert main.index().body.decode("utf-8").count(main.UPDATE_LABEL) == 1


def test_okant_nummer_ger_vanlig_nyhet(app):
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.run()
    app.api(ok(CLUSTER_UPDATE.replace("av 1)", "av 99)")), ok(STORY_NEW))
    r = app.run()
    assert stories(r["id"])[0]["update_of"] is None
    assert "UPPDATERING" not in prompt(app, "write", 0)


def test_tolkning_av_markeringen():
    c = pipeline._parse_clusters(
        "Sverige | (uppdatering av 2) Något | 7, 8\n"
        "Europa | Uppdatering av nr 3: Annat | 9\n"
        "Världen | Helt ny händelse | 10, 11\n"
        "Ekonomi (uppdatering av 4) Utan avgränsare 12 13"
    )
    assert [x["update_of_rank"] for x in c] == [2, 3, None, 4]
    assert [x["article_ids"] for x in c] == [[7, 8], [9], [10, 11], [12, 13]]  # numret blir inte ett artikel-id


def test_gammal_databas_far_kolumnen(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "gammal.db"))
    with db.connect() as conn:
        conn.execute("CREATE TABLE stories (id INTEGER PRIMARY KEY, run_id INTEGER, rank INTEGER, section TEXT, "
                     "headline TEXT, body TEXT, sources TEXT)")
        conn.execute("INSERT INTO stories(run_id, rank, headline) VALUES (1, 1, 'gammal')")
    db.init()
    with db.connect() as conn:
        assert conn.execute("SELECT update_of FROM stories WHERE id=1").fetchone()["update_of"] is None
