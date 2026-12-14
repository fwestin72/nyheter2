"""Uppkopplingen mot SMTP-servern och utskicket (mailer.py)."""
import pytest

from app import config, mailer


class FakeServer:
    """Spelar in vad mailer gör mot SMTP-servern."""

    def __init__(self, log, kind, host, port, **kw):
        self.log = log
        self.log.append((kind, host, port))

    def ehlo(self):
        self.log.append("ehlo")

    def starttls(self, context=None):
        self.log.append("starttls")

    def login(self, user, password):
        self.log.append(("login", user))

    def send_message(self, msg):
        self.log.append(("send", msg["To"]))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.log.append("quit")


@pytest.fixture
def smtp(monkeypatch):
    log = []
    servers = []

    def make(kind):
        def factory(host, port, **kw):
            s = FakeServer(log, kind, host, port, **kw)
            servers.append(s)
            return s
        return factory

    monkeypatch.setattr(mailer.smtplib, "SMTP", make("SMTP"))
    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", make("SMTP_SSL"))
    monkeypatch.setattr(config, "SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setattr(config, "SMTP_USER", "nyheter@example.invalid")
    monkeypatch.setattr(config, "SMTP_PASSWORD", "hemligt")
    return log, servers


def test_starttls(smtp, monkeypatch):
    log, _ = smtp
    monkeypatch.setattr(config, "SMTP_SECURITY", "starttls")
    monkeypatch.setattr(config, "SMTP_PORT", 587)
    mailer.send_simple("a@example.invalid", "Ämne", "Text")
    assert log == [("SMTP", "smtp.example.invalid", 587), "ehlo", "starttls", "ehlo",
                   ("login", "nyheter@example.invalid"), ("send", "a@example.invalid"), "quit"]


def test_ssl(smtp, monkeypatch):
    log, _ = smtp
    monkeypatch.setattr(config, "SMTP_SECURITY", "ssl")
    monkeypatch.setattr(config, "SMTP_PORT", 465)
    mailer.send_simple("a@example.invalid", "Ämne", "Text")
    assert log[0] == ("SMTP_SSL", "smtp.example.invalid", 465)
    assert "starttls" not in log and ("login", "nyheter@example.invalid") in log


def test_okrypterat_utan_inloggning(smtp, monkeypatch):
    log, _ = smtp
    monkeypatch.setattr(config, "SMTP_SECURITY", "none")
    monkeypatch.setattr(config, "SMTP_USER", "")
    mailer.send_simple("a@example.invalid", "Ämne", "Text")
    assert log[0][0] == "SMTP" and "starttls" not in log
    assert not [x for x in log if isinstance(x, tuple) and x[0] == "login"]


def run_row():
    return {"finished_at": "2026-12-14T06:16:00+00:00", "started_at": "2026-12-14T06:15:00+00:00"}


def story(n):
    return {"section": "Sverige", "headline": f"Rubrik {n}", "body": "Text.", "update_of": None,
            "sources": '[{"source": "SVT", "url": "https://example.invalid/1", "title": "t"}]'}


def test_ett_mejl_per_mottagare_och_fel_rapporteras(smtp, monkeypatch):
    log, servers = smtp
    monkeypatch.setattr(config, "SMTP_SECURITY", "starttls")
    orig_send = FakeServer.send_message

    def send(self, msg):
        if msg["To"] == "b@example.invalid":
            raise OSError("avvisad")
        orig_send(self, msg)

    monkeypatch.setattr(FakeServer, "send_message", send)
    failed, skipped = mailer.send(run_row(), [story(1)], ["a@example.invalid", "b@example.invalid", "c@example.invalid"])
    assert failed == ["b@example.invalid"] and skipped == []
    assert [x for x in log if isinstance(x, tuple) and x[0] == "send"] == [("send", "a@example.invalid"), ("send", "c@example.invalid")]
    assert len(servers) == 1  # en anslutning för alla mottagare


def test_mejlet_har_ratt_rubriker(monkeypatch):
    monkeypatch.setattr(config, "POP3_HOST", "pop.example.invalid")
    subject, text, body = mailer._build(run_row(), [story(1)])
    msg = mailer._message("a@example.invalid", subject, text, body)
    assert msg["To"] == "a@example.invalid"  # bara mottagaren själv, ingen annans adress
    assert msg["Auto-Submitted"] == "auto-generated"
    assert "unsubscribe" in msg["List-Unsubscribe"]
    assert subject.startswith("Nyheter – ")
    assert "Rubrik 1" in text and "Rubrik 1" in body
