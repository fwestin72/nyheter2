"""Vakten (app/watchdog.py) och /health som den läser."""
import datetime as dt
import json
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app import config, main, mailer, watchdog

from conftest import CLUSTER_OK, STORY_OK, ok

TZ = ZoneInfo("Europe/Stockholm")


def at(day, hhmm):
    """Svensk tid 14 december 2026 (måndag) + day dagar, som UTC."""
    h, m = (int(x) for x in hhmm.split(":"))
    return dt.datetime(2026, 12, 14 + day, h, m, tzinfo=TZ).astimezone(dt.timezone.utc)


def health(last_started=None, scheduler=True):
    return {
        "version": "20", "timezone": "Europe/Stockholm", "run_times": ["07:15", "17:15"],
        "scheduler_running": scheduler, "running": False,
        "last_run": {"started_at": last_started.isoformat(), "status": "ok"} if last_started else None,
    }


@pytest.fixture
def watch(monkeypatch):
    """Kör check_once med ett falskt /health-svar och samlar upp vaktens mejl."""
    sent = []
    monkeypatch.setattr(config, "WATCH_URL", "http://nas.invalid:8091")
    monkeypatch.setattr(mailer, "send_simple", lambda to, subject, text: sent.append((to, subject, text)))

    class Watch:
        state = {}
        mails = sent

        def check(self, now, h=None, error="URLError: timed out"):
            sent.clear()
            return watchdog.check_once(self.state, now=now, fetch=lambda url: (h, None if h else error))

    return Watch()


def subjects(watch):
    return [s for _, s, _ in watch.mails]


# --- Vilken körning borde ha startat ---

def test_senaste_korningen_som_borde_ha_startat():
    grace = dt.timedelta(minutes=45)
    times = ["07:15", "17:15"]
    assert watchdog.latest_due_run(times, TZ, at(0, "08:00"), grace) == at(0, "07:15")
    assert watchdog.latest_due_run(times, TZ, at(0, "07:59"), grace) == at(-1, "17:15")  # inom marginalen
    assert watchdog.latest_due_run(times, TZ, at(0, "23:00"), grace) == at(0, "17:15")
    assert watchdog.latest_due_run(times, TZ, at(0, "01:00"), grace) == at(-1, "17:15")  # över midnatt


# --- Larmen ---

def test_allt_ok_ger_inget_mejl(watch):
    assert watch.check(at(0, "12:00"), health(at(0, "07:15"))) == {}
    assert watch.mails == []


def test_korning_strax_efter_utsatt_tid_raknas(watch):
    assert watch.check(at(0, "12:00"), health(at(0, "07:14") + dt.timedelta(seconds=30))) == {}


def test_utebliven_korning_larmar(watch):
    p = watch.check(at(0, "08:01"), health(at(-1, "17:15")))
    assert set(p) == {"missed"}
    assert subjects(watch) == ["Nyhetsappen: vakten larmar"]
    assert "Körningen 2026-12-14 07:15 har inte startat" in watch.mails[0][2]
    assert watch.mails[0][0] == "admin@example.invalid"


def test_inget_nytt_larm_for_samma_problem(watch):
    watch.check(at(0, "08:01"), health(at(-1, "17:15")))
    watch.check(at(0, "08:11"), health(at(-1, "17:15")))
    assert watch.mails == []


def test_mejl_nar_allt_fungerar_igen(watch):
    watch.check(at(0, "08:01"), health(at(-1, "17:15")))
    watch.check(at(0, "09:00"), health(at(0, "08:55")))  # någon klickade på Uppdatera nu
    assert subjects(watch) == ["Nyhetsappen: fungerar igen"]
    assert watch.state["active"] == []


def test_appen_svarar_inte(watch, monkeypatch):
    monkeypatch.setattr(config, "WATCH_DOWN_MINUTES", 20)
    assert watch.check(at(0, "10:00")) == {}          # första missen: vänta
    assert watch.check(at(0, "10:10")) == {}
    p = watch.check(at(0, "10:20"))
    assert set(p) == {"down"}
    assert "inte svarat sedan 2026-12-14 10:00" in watch.mails[0][2] and "timed out" in watch.mails[0][2]
    watch.check(at(0, "10:30"))
    assert watch.mails == []                           # bara ett larm
    watch.check(at(0, "10:40"), health(at(0, "07:15")))
    assert subjects(watch) == ["Nyhetsappen: fungerar igen"]


def test_kort_avbrott_ger_inget_larm(watch):
    watch.check(at(0, "10:00"))
    watch.check(at(0, "10:10"), health(at(0, "07:15")))
    assert watch.check(at(0, "10:20")) == {}           # nytt avbrott, räknas från början
    assert watch.mails == []


def test_stoppad_schemalaggare_larmar(watch):
    p = watch.check(at(0, "12:00"), health(at(0, "07:15"), scheduler=False))
    assert set(p) == {"scheduler"}


def test_aldrig_kort_larmar(watch):
    p = watch.check(at(0, "12:00"), health(None))
    assert "aldrig gjort någon körning" in p["missed"]


def test_nytt_problem_under_pagaende_larm(watch, monkeypatch):
    monkeypatch.setattr(config, "WATCH_DOWN_MINUTES", 0)
    watch.check(at(0, "07:00"))                                   # nere
    watch.check(at(0, "08:10"), health(at(-1, "17:15")))          # uppe igen men 07:15 uteblev
    assert subjects(watch) == ["Nyhetsappen: vakten larmar"]
    assert "07:15 har inte startat" in watch.mails[0][2]


def test_misslyckat_mejl_forsoks_igen(watch, monkeypatch):
    def fail(*a):
        raise OSError("smtp nere")
    monkeypatch.setattr(mailer, "send_simple", fail)
    watch.check(at(0, "08:01"), health(at(-1, "17:15")))
    assert watch.state["active"] == []                            # inte markerat som larmat
    monkeypatch.setattr(mailer, "send_simple", lambda to, s, t: watch.mails.append((to, s, t)))
    watch.check(at(0, "08:11"), health(at(-1, "17:15")))
    assert subjects(watch) == ["Nyhetsappen: vakten larmar"]


def test_utan_smtp_skickas_inget(watch, monkeypatch):
    monkeypatch.setattr(config, "SMTP_HOST", "")
    watch.check(at(0, "08:01"), health(at(-1, "17:15")))
    assert watch.mails == [] and watch.state["active"] == []


# --- Tillståndet sparas mellan omstarter ---

def test_tillstandet_sparas_och_lases(tmp_path):
    path = str(tmp_path / "watchdog.json")
    assert watchdog.load_state(path) == {}
    watchdog.save_state(path, {"active": ["down"], "down_since": "2026-12-14T10:00:00+00:00"})
    assert watchdog.load_state(path)["active"] == ["down"]
    (tmp_path / "trasig.json").write_text("{inte json")
    assert watchdog.load_state(str(tmp_path / "trasig.json")) == {}


# --- Hämtningen av /health ---

def test_fetch_health_mot_riktig_url(monkeypatch):
    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"version": "20"}).encode()

    urls = []
    monkeypatch.setattr(watchdog.urllib.request, "urlopen", lambda url, timeout: urls.append(url) or Resp())
    assert watchdog.fetch_health("http://nas.invalid:8091/") == ({"version": "20"}, None)
    assert urls == ["http://nas.invalid:8091/health"]


def test_fetch_health_vid_fel(monkeypatch):
    def down(url, timeout):
        raise OSError("Connection refused")
    monkeypatch.setattr(watchdog.urllib.request, "urlopen", down)
    h, err = watchdog.fetch_health("http://nas.invalid:8091")
    assert h is None and "Connection refused" in err


# --- /health i appen ---

def test_health_endpoint(app):
    web = TestClient(main.app)
    h = web.get("/health").json()
    assert h["version"] == config.VERSION and h["last_run"] is None
    assert h["run_times"] == [f"{hh:02d}:{mm:02d}" for hh, mm in config.RUN_TIMES]
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.run()
    h = web.get("/health").json()
    assert h["last_run"]["status"] == "ok" and h["last_run"]["started_at"]
    assert "scheduler_running" in h and h["running"] is False


def test_vakten_med_appens_riktiga_health(app, watch):
    """Hela vägen: appens /health → vaktens bedömning."""
    web = TestClient(main.app)
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.run()
    h = web.get("/health").json()
    h["scheduler_running"] = True  # schemaläggaren startas inte i testklienten
    started = dt.datetime.fromisoformat(h["last_run"]["started_at"])
    assert watch.check(started + dt.timedelta(minutes=10), h) == {}
