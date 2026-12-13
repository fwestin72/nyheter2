"""Hälsokontrollen: larm till MAIL_TO när en körning misslyckas eller många flöden ger fel."""
from conftest import BAD_REQUEST, BILLING, CLUSTER_OK, STORY_OK, ok

HEALTH = ("admin@example.invalid", "Nyhetsappen: problem vid körningen")
BILLING_ALERT = ("admin@example.invalid", "Nyhetsappen: Claude-krediterna är slut")


def newsletters(sent):
    return [s for s in sent if s[1].startswith("Nyheter")]


def test_lyckad_korning_ger_inget_halsolarm(app):
    app.feeds(10, 2)  # 20 % fel, under gränsen på 30 %
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    r = app.run()
    assert r["status"] == "ok"
    assert HEALTH not in app.sent
    assert r["health"] is None


def test_misslyckad_korning_ger_halsolarm(app):
    app.api(ok(CLUSTER_OK), BAD_REQUEST)
    r = app.run()
    assert r["status"] == "error"
    assert app.sent == [HEALTH]
    assert r["health"] == "error"
    assert "hälsolarm mejlat" in r["message"]


def test_inget_nytt_halsolarm_vid_upprepat_fel(app):
    app.api(ok(CLUSTER_OK), BAD_REQUEST)
    app.run()
    r = app.run()
    assert app.sent == []
    assert "hälsolarm redan skickat" in r["message"]


def test_nytt_halsolarm_efter_lyckad_korning(app):
    app.api(ok(CLUSTER_OK), BAD_REQUEST)
    app.run()
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    assert app.run()["status"] == "ok"
    app.api(ok(CLUSTER_OK), BAD_REQUEST)
    app.run()
    assert app.sent == [HEALTH]


def test_slut_pa_krediter_ger_bara_kreditlarmet(app):
    app.api(BILLING, ok(STORY_OK))
    r = app.run()
    assert app.sent == [BILLING_ALERT]
    assert r["health"] is None


def test_manga_trasiga_floden_ger_halsolarm(app):
    app.feeds(7, 3)  # 30 %, precis på gränsen
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    r = app.run()
    assert r["status"] == "ok"
    assert len(newsletters(app.sent)) == 1  # nyhetsbrevet går ut som vanligt
    assert HEALTH in app.sent
    assert r["health"] == "feeds"


def test_trasiga_floden_larmar_en_gang_per_avbrott(app):
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.feeds(5, 5)
    app.run()
    app.feeds(5, 5)
    app.run()
    assert HEALTH not in app.sent
    app.feeds(10, 0)
    app.run()
    app.feeds(5, 5)
    app.run()
    assert HEALTH in app.sent


def test_nytt_problem_ger_larm_trots_tidigare_problem(app):
    app.feeds(5, 5)
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.run()
    app.feeds(5, 5)
    app.api(ok(CLUSTER_OK), BAD_REQUEST)
    r = app.run()
    assert app.sent == [HEALTH]  # felet är nytt, även om flödesproblemet redan är larmat
    assert set(r["health"].split(",")) == {"error", "feeds"}


def test_halsolarmet_listar_trasiga_floden(app, monkeypatch):
    from app import mailer
    texts = []
    monkeypatch.setattr(mailer, "send_simple", lambda to, subject, text: texts.append(text))
    app.feeds(1, 3)
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.run()
    assert len(texts) == 1
    assert "3 av 4 flöden gav fel" in texts[0]
    assert "Flöde1: 403 Forbidden" in texts[0]
