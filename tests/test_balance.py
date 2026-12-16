"""Beräknat saldo på Claude-kontot: anges på Status, minskas med körningarnas kostnad, larm när det tar slut."""
import datetime as dt

import pytest
from conftest import CLUSTER_OK, STORY_OK, ok

from app import config, cost, db, pipeline
from test_web import web  # noqa: F401 (fixture)


def iso(days_ago=0):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)).isoformat(timespec="seconds")


def add_run(started, cost_usd):
    with db.connect() as conn:
        conn.execute("INSERT INTO runs(started_at, status, input_tokens, output_tokens, cost_usd) "
                     "VALUES (?, 'ok', 1, 1, ?)", (started, cost_usd))
        conn.commit()


@pytest.mark.parametrize("text, value", [("18.57", 18.57), ("18,57", 18.57), (" $18.57 ", 18.57), ("0", 0.0)])
def test_belopp_tolkas(text, value):
    assert cost.parse_amount(text) == value


@pytest.mark.parametrize("text", ["", "abc", "-5", "nan", "inf"])
def test_ogiltigt_belopp(text):
    with pytest.raises(ValueError):
        cost.parse_amount(text)


def test_saldo_minskas_med_senare_korningar(app):
    add_run(iso(10), 5.0)  # före saldot, räknas inte
    with db.connect() as conn:
        assert cost.balance(conn) is None
        cost.set_balance(conn, 18.57, iso(5))
    add_run(iso(4), 0.20)
    add_run(iso(3), None)
    add_run(iso(2), 0.30)
    with db.connect() as conn:
        b = cost.balance(conn)
    assert b["amount"] == 18.57 and b["spent"] == pytest.approx(0.5) and b["left"] == pytest.approx(18.07)
    assert b["unknown"] == 1 and not b["alerted"]


def test_kostnad_per_dag(app, monkeypatch):
    monkeypatch.setattr(config, "RUN_TIMES", [(7, 30), (18, 30)])
    with db.connect() as conn:
        assert cost.per_day(conn) is None
    add_run(iso(40), 9.0)  # för gammal
    add_run(iso(2), 0.10)
    add_run(iso(1), 0.30)
    with db.connect() as conn:
        assert cost.per_day(conn) == pytest.approx(0.40)


def test_ange_saldo_pa_statussidan(web, monkeypatch):
    monkeypatch.setattr(config, "CREDIT_ALERT_USD", 2)
    monkeypatch.setattr(config, "RUN_TIMES", [(7, 30)])
    page = web.get("/status").text
    assert "Inget saldo angivet" in page and "action='/saldo'" in page
    r = web.post("/saldo", data={"amount": "18,57"}, follow_redirects=False)
    assert r.status_code == 303
    add_run(iso(0), 0.57)
    page = web.get("/status").text
    assert "Beräknat saldo: <b class='ok'>$18.00</b>" in page
    assert "Räcker ungefär <b>32 dagar</b>" in page
    assert "Angivet $18.57" in page and "därefter $0.57 i kostnad" in page
    assert "Saldolarm under $2.00" in page


def test_lagt_saldo_markeras_och_okanda_korningar(web, monkeypatch):
    monkeypatch.setattr(config, "CREDIT_ALERT_USD", 2)
    web.post("/saldo", data={"amount": "1"})
    add_run(iso(0), None)
    page = web.get("/status").text
    assert "<b class='err'>$1.00</b>" in page
    assert "1 körningar har okänd kostnad" in page
    assert "Räcker ungefär" not in page


def test_ogiltigt_saldo_ger_fel(web):
    r = web.post("/saldo", data={"amount": "mycket"})
    assert r.status_code == 400 and "Ogiltigt belopp" in r.text


def test_saldolarm_en_gang_per_angivet_saldo(app, monkeypatch):
    monkeypatch.setattr(config, "CREDIT_ALERT_USD", 2)
    monkeypatch.setattr(config, "CLUSTER_MODEL", "claude-sonnet-5-5")
    monkeypatch.setattr(config, "WRITE_MODEL", "claude-sonnet-5-5")
    with db.connect() as conn:
        cost.set_balance(conn, 1.5, iso(1))
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    run = app.run()
    assert "saldolarm mejlat" in run["message"]
    assert ("admin@example.invalid", "Nyhetsappen: saldot på Claude-kontot börjar ta slut") in app.sent
    assert "saldolarm" not in app.run()["message"]
    with db.connect() as conn:
        cost.set_balance(conn, 1.0)  # nytt saldo, nytt larm
    assert "saldolarm mejlat" in app.run()["message"]


def test_inget_saldolarm(app, monkeypatch):
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    monkeypatch.setattr(config, "CREDIT_ALERT_USD", 2)
    assert "saldolarm" not in app.run()["message"]  # inget saldo angivet
    with db.connect() as conn:
        cost.set_balance(conn, 50)
    assert "saldolarm" not in app.run()["message"]  # över gränsen
    with db.connect() as conn:
        cost.set_balance(conn, 0.5)
    monkeypatch.setattr(config, "CREDIT_ALERT_USD", 0)
    assert "saldolarm" not in app.run()["message"]  # avstängt


def test_saldolarm_utan_mejl_och_mejlfel(app, monkeypatch):
    monkeypatch.setattr(config, "CREDIT_ALERT_USD", 2)
    add_run(iso(1), 0.5)
    with db.connect() as conn:
        cost.set_balance(conn, 1.0, iso(2))
        monkeypatch.setattr(pipeline.mailer, "enabled", lambda: False)
        assert "inte konfigurerat" in pipeline._credit_alert(conn)
        monkeypatch.setattr(pipeline.mailer, "enabled", lambda: True)
        sent = []
        monkeypatch.setattr(pipeline.mailer, "send_simple", lambda to, subject, text: sent.append(text))
        assert "saldolarm mejlat" in pipeline._credit_alert(conn)
        assert "räcker ungefär" in sent[0].lower()
        cost.set_balance(conn, 0.1)

        def boom(*a):
            raise OSError("SMTP nere")
        monkeypatch.setattr(pipeline.mailer, "send_simple", boom)
        assert "kunde inte skickas" in pipeline._credit_alert(conn)
        assert not cost.balance(conn)["alerted"]  # nytt försök vid nästa körning
