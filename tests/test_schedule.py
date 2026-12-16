"""Schemat: körningar vid RUN_TIMES och läsning av brevlådan med jämna mellanrum."""
import datetime as dt

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app import config, inbox, main, pipeline


def jobs(monkeypatch, inbox_on):
    monkeypatch.setattr(inbox, "enabled", lambda: inbox_on)
    sched = BackgroundScheduler(timezone=main.TZ)
    main.schedule_jobs(sched)
    return {j.id: j for j in sched.get_jobs()}


def test_brevladan_lases_var_tionde_minut(monkeypatch):
    j = jobs(monkeypatch, True)
    job = j["inbox"]
    assert job.func is inbox.check
    assert isinstance(job.trigger, IntervalTrigger)
    assert job.trigger.interval == dt.timedelta(minutes=10)
    assert not [i for i in j if i.startswith("inbox-")]  # inga kontroller knutna till utskicken längre


def test_intervallet_gar_att_andra(monkeypatch):
    monkeypatch.setattr(config, "POP3_CHECK_MINUTES", 15)
    assert jobs(monkeypatch, True)["inbox"].trigger.interval == dt.timedelta(minutes=15)


def test_ingen_brevladekontroll_utan_pop3(monkeypatch):
    j = jobs(monkeypatch, False)
    assert "inbox" not in j
    assert {i for i in j} == {f"run-{h:02d}{m:02d}" for h, m in config.RUN_TIMES}
    assert all(job.func is pipeline.run_once for job in j.values())
