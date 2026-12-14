"""Sektioner per prenumerant: val via mejl, filtrering av utskicket och länkar i mejlet."""
import pytest

from app import config, db, inbox, mailer, pipeline
from conftest import CLUSTER_OK, STORY_OK, ok
from test_inbox import box, mail  # noqa: F401 (fixture)
from test_web import web  # noqa: F401 (fixture)

ANNA = "anna@example.invalid"


def add_subscriber(email, sections=None):
    with db.connect() as conn:
        conn.execute("INSERT INTO subscribers(email, subscribed_at, sections) VALUES (?,?,?)",
                     (email, db.now_utc(), sections))


def saved(email):
    with db.connect() as conn:
        return conn.execute("SELECT sections FROM subscribers WHERE email=?", (email,)).fetchone()["sections"]


@pytest.mark.parametrize("text, chosen, unknown", [
    ("sverige ekonomi", ["Sverige", "Ekonomi"], []),
    ("Ekonomi, SVERIGE", ["Sverige", "Ekonomi"], []),          # ordningen följer config.SECTIONS
    ("varlden och europa", ["Europa", "Världen"], []),         # utan prickar
    ("alla", None, []),
    ("sverige europa världen ekonomi", None, []),              # alla fyra = allt
    ("sverige sport", ["Sverige"], ["sport"]),
    ("", [], []),
    ("sport", [], ["sport"]),
])
def test_tolka_sektioner(text, chosen, unknown):
    assert inbox.parse_sections(text) == (chosen, unknown)


def test_sections_of():
    assert inbox.sections_of(None) == config.SECTIONS
    assert inbox.sections_of("Ekonomi,Sverige") == ["Sverige", "Ekonomi"]


def test_prenumerant_valjer_sektioner(box):
    add_subscriber(ANNA)
    sent = box(mail(ANNA, "sektioner sverige ekonomi"))
    assert saved(ANNA) == "Sverige,Ekonomi"
    assert sent == [(ANNA, "Nyheter: ditt val är sparat")]
    with db.connect() as conn:
        assert conn.execute("SELECT action FROM inbox_log").fetchone()["action"] == "sektioner: Sverige, Ekonomi"


def test_kommandot_i_mejltexten_och_med_svarsprefix(box):
    add_subscriber(ANNA)
    box(mail(ANNA, "Re: sektioner europa"))
    assert saved(ANNA) == "Europa"
    box(mail(ANNA, "", "Sektioner: världen\n\nHälsningar Anna"))
    assert saved(ANNA) == "Världen"


def test_alla_tar_bort_valet(box):
    add_subscriber(ANNA, "Sverige")
    box(mail(ANNA, "sektioner alla"))
    assert saved(ANNA) is None


def test_otolkbart_val_andrar_inget(box):
    add_subscriber(ANNA, "Sverige")
    sent = box(mail(ANNA, "sektioner sport"))
    assert saved(ANNA) == "Sverige"
    assert sent == [(ANNA, "Nyheter: valet kunde inte tolkas")]


def test_den_som_inte_prenumererar_far_inget_mejl(box):
    sent = box(mail(ANNA, "sektioner sverige"))
    assert sent == []
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM subscribers").fetchone()[0] == 0


def test_valkomstmejlet_beskriver_sektionerna(box, monkeypatch):
    texts = []
    monkeypatch.setattr(mailer, "send_simple", lambda to, subject, text: texts.append((subject, text)))
    box(mail(ANNA, "subscribe"))
    code = texts[-1][0].split("kod ")[1].rstrip(")")
    box(mail(ANNA, f"Re: Bekräfta att du vill få Nyheter (kod {code})"))
    subject, text = texts[-1]
    assert subject == "Välkommen till Nyheter"
    assert "sektioner sverige ekonomi" in text and "sektioner alla" in text
    for s in config.SECTIONS:
        assert s in text


def stories():
    return [{"section": sec, "headline": f"Nyhet om {sec}", "body": "Text.", "update_of": None,
             "sources": '[{"source": "SVT", "url": "https://example.invalid/1", "title": "t"}]'}
            for sec in ("Sverige", "Europa", "Ekonomi")]


RUN = {"finished_at": "2026-12-14T06:16:00+00:00", "started_at": "2026-12-14T06:15:00+00:00"}


class Capture:
    def __init__(self):
        self.msgs = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def send_message(self, msg):
        self.msgs.append(msg)


def text_of(msg):
    return msg.get_body(preferencelist=("plain",)).get_content()


def html_of(msg):
    return msg.get_body(preferencelist=("html",)).get_content()


def test_utskicket_filtreras_per_mottagare(monkeypatch):
    cap = Capture()
    monkeypatch.setattr(mailer, "_smtp", lambda: cap)
    chosen = {"a@example.invalid": ["Sverige"], "c@example.invalid": ["Världen"]}
    failed, skipped = mailer.send(RUN, stories(), ["a@example.invalid", "b@example.invalid", "c@example.invalid"], chosen)
    assert failed == [] and skipped == ["c@example.invalid"]  # inga nyheter i Världen
    a, b = cap.msgs
    assert "Nyhet om Sverige" in text_of(a) and "Nyhet om Europa" not in text_of(a)
    assert all(f"Nyhet om {s}" in text_of(b) for s in ("Sverige", "Europa", "Ekonomi"))


def test_lankar_for_att_valja_sektioner(monkeypatch):
    monkeypatch.setattr(config, "POP3_HOST", "pop.invalid")
    cap = Capture()
    monkeypatch.setattr(mailer, "_smtp", lambda: cap)
    mailer.send(RUN, stories(), ["a@example.invalid", "b@example.invalid"], {"a@example.invalid": ["Sverige", "Ekonomi"]})
    a, b = cap.msgs
    assert "Du får Sverige, Ekonomi" in html_of(a) and "Du får alla sektioner" in html_of(b)
    assert "mailto:nyheter@example.invalid?subject=sektioner%20sverige" in html_of(a)
    assert "mailto:nyheter@example.invalid?subject=sektioner%20v%C3%A4rlden" in html_of(a)
    assert "subject=sektioner%20alla" in html_of(a)
    assert "sektioner alla" in text_of(a)


def test_inga_lankar_utan_brevlada(monkeypatch):
    monkeypatch.setattr(config, "POP3_HOST", "")
    _, text, body = mailer._build(RUN, stories())
    assert "sektioner" not in body.lower() and "sektioner" not in text.lower()


def test_send_run_anvander_valen(app, monkeypatch):
    monkeypatch.setattr(config, "POP3_HOST", "pop.invalid")
    add_subscriber("s@example.invalid", "Ekonomi")   # Ekonomi saknas i körningen
    add_subscriber("e@example.invalid", "Europa")
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    run = app.run()
    assert sorted(to for to, _ in app.sent) == ["admin@example.invalid", "e@example.invalid"]
    with db.connect() as conn:
        result = pipeline.send_run(conn, run["id"])
    assert result == "mejl skickat till 2, 1 utan nyheter i sina sektioner"


def test_statussidan_visar_valen(web, monkeypatch):
    monkeypatch.setattr(config, "POP3_HOST", "pop.invalid")
    add_subscriber(ANNA, "Sverige,Ekonomi")
    add_subscriber("b@example.invalid")
    page = web.get("/status").text
    assert "Sverige, Ekonomi" in page and "<td>alla</td>" in page
