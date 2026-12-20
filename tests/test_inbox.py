"""Prenumeration via mejl med dubbel bekräftelse (double opt-in)."""
import datetime as dt
import re
from email.message import EmailMessage

import pytest

from app import config, db, inbox

OWN = "nyheter@example.invalid"


class FakePOP3:
    """En brevlåda med färdiga mejl. Raderade mejl försvinner efter quit()."""

    def __init__(self, messages):
        self.messages = [m.as_bytes() for m in messages]

    def list(self):
        return (b"+OK", [f"{i} 100".encode() for i in range(1, len(self.messages) + 1)], 0)

    def retr(self, i):
        return (b"+OK", self.messages[i - 1].split(b"\n"), 0)

    def dele(self, i):
        pass

    def quit(self):
        pass


def mail(sender, subject, body="", **headers):
    m = EmailMessage()
    m["From"] = sender
    m["To"] = OWN
    m["Subject"] = subject
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content(body)
    return m


@pytest.fixture
def box(app, monkeypatch):
    """Kör inbox.check() mot de mejl som skickas in och returnerar de mejl appen skickade."""
    monkeypatch.setattr(config, "POP3_HOST", "pop.invalid")

    def check(*messages):
        app.sent.clear()
        monkeypatch.setattr(inbox, "_connect", lambda: FakePOP3(messages))
        inbox.check()
        return list(app.sent)

    return check


def subscribers():
    with db.connect() as conn:
        return [r["email"] for r in conn.execute("SELECT email FROM subscribers")]


def pending():
    with db.connect() as conn:
        return {r["email"]: r["code"] for r in conn.execute("SELECT email, code FROM pending_subscribers")}


def last_log():
    with db.connect() as conn:
        return conn.execute("SELECT action FROM inbox_log ORDER BY id DESC LIMIT 1").fetchone()["action"]


def code_from(subject):
    return re.search(r"kod ([0-9A-F]{6})", subject).group(1)


def test_subscribe_skickar_bekraftelse_men_lagger_inte_till(box):
    sent = box(mail("anna@example.invalid", "subscribe"))
    assert subscribers() == []
    assert list(pending()) == ["anna@example.invalid"]
    assert len(sent) == 1 and sent[0][0] == "anna@example.invalid"
    assert code_from(sent[0][1]) == pending()["anna@example.invalid"]


def test_svar_med_ratt_kod_bekraftar(box):
    subject = box(mail("anna@example.invalid", "subscribe"))[0][1]
    sent = box(mail("anna@example.invalid", "Re: " + subject))
    assert subscribers() == ["anna@example.invalid"]
    assert pending() == {}
    assert sent == [("anna@example.invalid", "Välkommen till Nyheter")]


def test_fel_kod_bekraftar_inte(box):
    box(mail("anna@example.invalid", "subscribe"))
    sent = box(mail("anna@example.invalid", "Re: Bekräfta att du vill få Nyheter (kod 000000)"))
    assert subscribers() == []
    assert sent == []
    assert "fel eller utgången kod" in last_log()


def test_ratt_kod_fran_annan_adress_bekraftar_inte(box):
    subject = box(mail("anna@example.invalid", "subscribe"))[0][1]
    sent = box(mail("angripare@example.invalid", "Re: " + subject))
    assert subscribers() == []
    assert sent == []


def test_franvaromeddelande_bekraftar_inte(box):
    subject = box(mail("anna@example.invalid", "subscribe"))[0][1]
    sent = box(
        mail("anna@example.invalid", "Automatiskt svar: " + subject),
        mail("anna@example.invalid", "Out of Office: " + subject),
        mail("anna@example.invalid", "Re: " + subject, Auto_Submitted="auto-replied"),
    )
    assert subscribers() == []
    assert sent == []


def test_utgangen_kod_bekraftar_inte(box):
    subject = box(mail("anna@example.invalid", "subscribe"))[0][1]
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=config.CONFIRM_DAYS + 1)).isoformat(timespec="seconds")
    with db.connect() as conn:
        conn.execute("UPDATE pending_subscribers SET requested_at=?", (old,))
    box(mail("anna@example.invalid", "Re: " + subject))
    assert subscribers() == []


def test_upprepad_subscribe_ger_bara_ett_bekraftelsemejl(box):
    first = box(mail("offer@example.invalid", "subscribe"))
    again = box(mail("offer@example.invalid", "subscribe"), mail("offer@example.invalid", "prenumerera"))
    assert len(first) == 1
    assert again == []


def test_redan_prenumerant_far_inget_nytt_mejl(box):
    subject = box(mail("anna@example.invalid", "subscribe"))[0][1]
    box(mail("anna@example.invalid", "Re: " + subject))
    assert box(mail("anna@example.invalid", "subscribe")) == []
    assert subscribers() == ["anna@example.invalid"]


def test_max_obekraftade(box, monkeypatch):
    monkeypatch.setattr(config, "MAX_PENDING", 2)
    sent = box(*(mail(f"p{i}@example.invalid", "subscribe") for i in range(4)))
    assert len(sent) == 2
    assert len(pending()) == 2


def test_unsubscribe_tar_bort_och_bekraftar(box):
    subject = box(mail("anna@example.invalid", "subscribe"))[0][1]
    box(mail("anna@example.invalid", "Re: " + subject))
    sent = box(mail("anna@example.invalid", "unsubscribe"))
    assert subscribers() == []
    assert sent == [("anna@example.invalid", "Prenumerationen är avslutad")]


def test_unsubscribe_fran_okand_adress_ger_inget_mejl(box):
    box(mail("anna@example.invalid", "subscribe"))
    sent = box(mail("anna@example.invalid", "avsluta"), mail("okand@example.invalid", "unsubscribe"))
    assert sent == []
    assert pending() == {}


def test_egna_och_automatiska_avsandare_ignoreras(box):
    sent = box(
        mail(OWN, "subscribe"),
        mail("mailer-daemon@example.invalid", "subscribe"),
        mail("lista@example.invalid", "subscribe", Precedence="bulk"),
    )
    assert sent == []
    assert pending() == {}


def test_okant_kommando_ignoreras(box):
    assert box(mail("anna@example.invalid", "Hej, en fråga")) == []
    assert last_log() == "okänt kommando, ignorerat"


# --- Uppkopplingen mot POP3-servern och felhantering ---

class RecordingPOP3:
    def __init__(self, log, kind, host, port, **kw):
        self.log = log
        log.append((kind, host, port))

    def stls(self, context=None):
        self.log.append("stls")

    def user(self, u):
        self.log.append(("user", u))

    def pass_(self, p):
        self.log.append("pass")


@pytest.mark.parametrize("security,kind,stls", [("starttls", "POP3", True), ("ssl", "POP3_SSL", False), ("none", "POP3", False)])
def test_pop3_uppkoppling(monkeypatch, security, kind, stls):
    log = []
    monkeypatch.setattr(inbox.poplib, "POP3", lambda h, p, **kw: RecordingPOP3(log, "POP3", h, p))
    monkeypatch.setattr(inbox.poplib, "POP3_SSL", lambda h, p, **kw: RecordingPOP3(log, "POP3_SSL", h, p))
    monkeypatch.setattr(config, "POP3_HOST", "pop.example.invalid")
    monkeypatch.setattr(config, "POP3_PORT", 995)
    monkeypatch.setattr(config, "POP3_SECURITY", security)
    monkeypatch.setattr(config, "POP3_USER", "nyheter@example.invalid")
    inbox._connect()
    assert log[0] == (kind, "pop.example.invalid", 995)
    assert ("stls" in log) == stls
    assert log[-2:] == [("user", "nyheter@example.invalid"), "pass"]


def test_brevladan_gar_inte_att_na(app, monkeypatch):
    monkeypatch.setattr(config, "POP3_HOST", "pop.invalid")

    def down():
        raise OSError("Connection refused")

    monkeypatch.setattr(inbox, "_connect", down)
    inbox.check()  # får inte krascha
    assert inbox.last_status["text"].startswith("Fel: Connection refused")


def test_mejl_som_inte_gar_att_hantera_loggas_och_raderas(box, monkeypatch):
    deleted = []
    monkeypatch.setattr(FakePOP3, "dele", lambda self, i: deleted.append(i))

    def broken(conn, msg):
        raise RuntimeError("trasigt")

    monkeypatch.setattr(inbox, "_handle", broken)
    box(mail("anna@example.invalid", "subscribe"))
    assert last_log().startswith("fel: trasigt")
    assert deleted == [1]  # annars skulle samma mejl ge fel vid varje kontroll


def add_run(started_at, status="ok", stories=1):
    with db.connect() as conn:
        run_id = conn.execute("INSERT INTO runs(started_at, finished_at, status) VALUES (?,?,?)",
                              (started_at, started_at, status)).lastrowid
        for i in range(stories):
            conn.execute(
                "INSERT INTO stories(run_id, rank, section, headline, body, sources) "
                "VALUES (?,?,?,?,?,?)",
                (run_id, i + 1, config.SECTIONS[0], f"Rubrik {i}", "Text.", "[]"))
        conn.commit()
    return run_id


def confirm(box, who="anna@example.invalid"):
    subject = box(mail(who, "subscribe"))[0][1]
    return box(mail(who, "Re: " + subject))


def test_ny_prenumerant_far_dagens_nyheter(box):
    add_run(db.now_utc())
    sent = confirm(box)
    assert sent[0] == ("anna@example.invalid", "Välkommen till Nyheter")
    assert len(sent) == 2 and sent[1][0] == "anna@example.invalid" and sent[1][1] != "Välkommen till Nyheter"
    assert last_log() == "subscribe bekräftad, dagens nyheter: mejl skickat till 1"


def test_ingen_dagens_korning_bara_valkomst(box):
    yesterday = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)).isoformat(timespec="seconds")
    add_run(yesterday)                    # gammal körning
    add_run(db.now_utc(), status="error")  # misslyckad i dag
    add_run(db.now_utc(), stories=0)       # i dag men utan nyheter
    sent = confirm(box)
    assert sent == [("anna@example.invalid", "Välkommen till Nyheter")]
    assert last_log() == "subscribe bekräftad"
