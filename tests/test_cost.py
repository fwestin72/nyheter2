"""Kostnad per körning, översikt på Status och kostnadslarm."""
import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from conftest import CLUSTER_OK, STORY_OK, ok

from app import config, cost, db, main, pipeline
from test_web import web  # noqa: F401 (fixture)


def test_pris_per_modell(monkeypatch):
    monkeypatch.setattr(config, "MODEL_PRICES", "")
    assert cost.cost("claude-sonnet-5-5", 1_000_000, 100_000) == pytest.approx(2.0 + 1.0)
    assert cost.cost("claude-haiku-5-5", 100_000, 10_000) == pytest.approx(0.01 + 0.005)
    assert cost.cost("claude-haiku-5-5", 100_001, 10_000) == pytest.approx(100_001 * 0.5 / 1e6 + 0.025)  # långt prompt
    assert cost.cost("okand-modell", 1, 1) is None


def test_egna_priser(monkeypatch):
    monkeypatch.setattr(config, "MODEL_PRICES", "egen=1/2, trasig, claude-sonnet-5-5=3/4")
    assert cost.cost("egen", 1_000_000, 1_000_000) == pytest.approx(3.0)
    assert cost.cost("claude-sonnet-5-5", 1_000_000, 0) == pytest.approx(3.0)


def test_pengar(monkeypatch):
    monkeypatch.setattr(config, "USD_SEK", 0)
    assert cost.money(1.234) == "$1.23" and cost.money(None) == "–"
    monkeypatch.setattr(config, "USD_SEK", 10)
    assert cost.money(1.5) == "$1.50 (15 kr)"


def test_korningen_sparar_kostnad(app, monkeypatch):
    monkeypatch.setattr(config, "CLUSTER_MODEL", "claude-haiku-5-5")
    monkeypatch.setattr(config, "WRITE_MODEL", "claude-sonnet-5-5")
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    run = app.run()
    # 1 gruppering (Haiku) och 3 skrivningar (Sonnet), varje anrop 100 in / 20 ut
    expected = (100 * 0.10 + 20 * 0.50) / 1e6 + 3 * (100 * 2 + 20 * 10) / 1e6
    assert run["cost_usd"] == pytest.approx(expected)


def test_okand_modell_ger_okand_kostnad(app, monkeypatch):
    monkeypatch.setattr(config, "WRITE_MODEL", "hemlig-modell")
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    assert app.run()["cost_usd"] is None


def add_run(started, cost_usd, alert=0):
    with db.connect() as conn:
        conn.execute("INSERT INTO runs(started_at, status, message, input_tokens, output_tokens, cost_usd, cost_alert) "
                     "VALUES (?, 'ok', 'x', 1000, 100, ?, ?)", (started, cost_usd, alert))
        conn.commit()


def test_kostnadslarm_en_gang_per_manad(app, monkeypatch):
    monkeypatch.setattr(config, "COST_ALERT_USD", 0.5)
    monkeypatch.setattr(config, "CLUSTER_MODEL", "claude-sonnet-5-5")
    monkeypatch.setattr(config, "WRITE_MODEL", "claude-sonnet-5-5")
    add_run(db.now_utc(), 0.6)
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    run = app.run()
    assert "kostnadslarm mejlat" in run["message"]
    assert ("admin@example.invalid", "Nyhetsappen: månadens kostnad är över gränsen") in app.sent
    run = app.run()
    assert "kostnadslarm" not in run["message"]
    assert not any("kostnad" in s for _, s in app.sent)


def test_inget_larm_under_gransen_eller_avstangt(app, monkeypatch):
    add_run(db.now_utc(), 0.6)
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    monkeypatch.setattr(config, "COST_ALERT_USD", 0)
    assert "kostnadslarm" not in app.run()["message"]
    monkeypatch.setattr(config, "COST_ALERT_USD", 100)
    assert "kostnadslarm" not in app.run()["message"]


def test_larm_utan_mejl(app, monkeypatch):
    monkeypatch.setattr(config, "COST_ALERT_USD", 0.1)
    monkeypatch.setattr(pipeline.mailer, "enabled", lambda: False)
    add_run(db.now_utc(), 1.0)
    with db.connect() as conn:
        assert "inte konfigurerat" in pipeline._cost_alert(conn, 1)


def test_larm_mejlfel(app, monkeypatch):
    monkeypatch.setattr(config, "COST_ALERT_USD", 0.1)
    add_run(db.now_utc(), 1.0)

    def boom(*a):
        raise OSError("SMTP nere")
    monkeypatch.setattr(pipeline.mailer, "send_simple", boom)
    with db.connect() as conn:
        assert "kunde inte skickas" in pipeline._cost_alert(conn, 1)
        assert conn.execute("SELECT cost_alert FROM runs").fetchone()[0] == 0  # nytt försök nästa körning


def test_statussidan_visar_kostnad(web, monkeypatch):
    monkeypatch.setattr(config, "COST_ALERT_USD", 25)
    monkeypatch.setattr(config, "USD_SEK", 0)
    now = dt.datetime.now(dt.timezone.utc)
    add_run(now.isoformat(timespec="seconds"), 0.40)
    add_run((now - dt.timedelta(days=400)).isoformat(timespec="seconds"), None)
    page = web.get("/status").text
    assert "<h2>Kostnad</h2>" in page
    assert "Denna månad: <b>$0.40</b>" in page
    assert "snitt per körning $0.40" in page
    assert "Kostnadslarm: $25.00 per månad" in page
    assert "<td>$0.40</td>" in page and "<td>–</td>" in page  # körningstabellen
    assert "okänd" in page  # månaden med bara gamla körningar


def test_kostnadsavsnitt_prognos_och_forra_manaden():
    tz = ZoneInfo(config.TZ)
    now = dt.datetime(2026, 3, 11, 12, 0, tzinfo=tz)

    def r(day, month, c):
        t = dt.datetime(2026, month, day, 7, 30, tzinfo=tz).astimezone(dt.timezone.utc)
        return {"started_at": t.isoformat(timespec="seconds"), "input_tokens": 1, "output_tokens": 1, "cost_usd": c}
    html = "".join(main._cost_section([r(1, 3, 1.0), r(5, 3, 1.0), r(20, 2, 3.0), r(21, 2, None)], now))
    assert "Denna månad: <b>$2.00</b>" in html
    assert "prognos för hela månaden $5.90" in html  # 2 dollar på 10,5 dagar, 31 dagar i mars
    assert "förra månaden minst $3.00" in html
    jan = "".join(main._cost_section([], dt.datetime(2026, 1, 15, tzinfo=tz)))
    assert "Denna månad: <b>$0.00</b>" in jan and "förra månaden $0.00" in jan


def test_installningar_visar_priser(web, monkeypatch):
    monkeypatch.setattr(config, "CLUSTER_MODEL", "claude-haiku-5-5")
    monkeypatch.setattr(config, "WRITE_MODEL", "claude-sonnet-5-5")
    page = web.get("/installningar").text
    assert "<code>COST_ALERT_USD</code>" in page
    assert "Pris claude-haiku-5-5" in page and "$0.1 / $0.5 (över 100 000 tokens in: $0.5 / $2.5)" in page
    assert "Pris claude-sonnet-5-5" in page and "$2 / $10" in page
