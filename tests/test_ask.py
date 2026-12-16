"""Frågor via mejl som Claude besvarar utifrån de utskickade nyheterna (ask.py)."""
import datetime as dt
import json

import pytest
from conftest import ok
from test_inbox import box, mail  # noqa: F401 (fixture)

from app import ask, config, db

ADMIN = "admin@example.invalid"  # MAIL_TO i testmiljön
SUB = "anna@example.invalid"
ANSWER = "Vapenvilan bröts den 10 december och ett nytt avtal slöts en vecka senare."


def add_subscriber(email=SUB):
    with db.connect() as conn:
        conn.execute("INSERT INTO subscribers(email, subscribed_at) VALUES (?, ?)", (email, db.now_utc()))
        conn.commit()


def add_story(headline, body, days_ago=1, section="Världen"):
    started = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)).isoformat(timespec="seconds")
    with db.connect() as conn:
        run = conn.execute("INSERT INTO runs(started_at, status) VALUES (?, 'ok')", (started,)).lastrowid
        conn.execute("INSERT INTO stories(run_id, rank, section, headline, body, sources) VALUES (?,1,?,?,?,?)",
                     (run, section, headline, body,
                      json.dumps([{"source": "BBC", "url": f"https://bbc.invalid/{run}", "title": headline}])))
        conn.commit()


class Sent(list):
    """Mejlen som skickats (till, ämne, text). api() styr vad API:t svarar: först sökorden, sedan svaret."""

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.replies = []

    def api(self, terms="gaza vapenvila eldupphör", answer=ANSWER):
        replies = iter([terms, answer])
        self.app.api(ok("oanvänt"), lambda: ok(next(replies))())


@pytest.fixture
def answers(app, monkeypatch):
    sent = Sent(app)
    def send(to, subject, text, in_reply_to=None):
        sent.append((to, subject, text))
        sent.replies.append(in_reply_to)
        return f"<svar{len(sent)}@example.invalid>"
    monkeypatch.setattr(ask.mailer, "send_simple", send)
    monkeypatch.setattr(config, "CLUSTER_MODEL", "claude-haiku-5-5")
    monkeypatch.setattr(config, "WRITE_MODEL", "claude-sonnet-5-5")
    return sent


def questions():
    with db.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM questions ORDER BY id")]


def test_fragan_tolkas_fran_amne_och_text():
    assert ask.parse(mail(SUB, "fråga: vad hände i Gaza?")) == "vad hände i Gaza?"
    assert ask.parse(mail(SUB, "Re: Fråga vad hände i Gaza?")) == "vad hände i Gaza?"
    assert ask.parse(mail(SUB, "fråga", "Vad hände i Gaza?\n\n--\nAnna")) == "Vad hände i Gaza?"
    assert ask.parse(mail(SUB, "hej", "fråga: vad hände\ni Gaza?\n> citat")) == "vad hände\ni Gaza?"
    assert ask.parse(mail(SUB, "fraga", "")) == ""
    assert ask.parse(mail(SUB, "subscribe")) is None
    assert len(ask.parse(mail(SUB, "fråga: " + "x" * 900))) == ask.MAX_QUESTION


def test_sokning_rangordnar_rubrik_forst(app):
    add_story("Vapenvila i Gaza bryts", "Striderna har börjat igen.", days_ago=5)
    add_story("Riksbanken sänker räntan", "Inget om Mellanöstern.", days_ago=1)
    add_story("Nytt utspel", "Samtal om vapenvila i Gaza och Ukraina pågår.", days_ago=2)
    with db.connect() as conn:
        hits = ask.search(conn, ["gaza", "vapenvila", "ab"], 10)
        assert [h["headline"] for h in hits] == ["Vapenvila i Gaza bryts", "Nytt utspel"]
        assert ask.search(conn, ["ab", "c"], 10) == []
        assert ask.search(conn, ["ukrain"], 10)[0]["headline"] == "Nytt utspel"  # ordbörjan


def test_prenumerant_far_svar_med_kallor(box, answers):
    add_subscriber()
    add_story("Vapenvila i Gaza bryts", "Striderna har börjat igen.")
    add_story("Nytt avtal om vapenvila", "Parterna enades om eldupphör i Gaza.")
    answers.api()
    box(mail(SUB, "fråga: vad har hänt med vapenvilan i Gaza?"))
    to, subject, text = answers[-1]
    assert to == SUB and subject == "Svar: vad har hänt med vapenvilan i Gaza?"
    assert text == ANSWER + "\n\nDu kan ställa 2 frågor till det närmaste dygnet.\n"  # bara svaret, inga källor
    q = questions()[0]
    assert q["status"] == "ok" and q["sender"] == SUB and q["cost_usd"] > 0 and not q["unlimited"]


def test_frageprompten_innehaller_nyheterna(box, answers, app):
    add_subscriber()
    add_story("Vapenvila i Gaza bryts", "Striderna har börjat igen.")
    answers.api()
    box(mail(SUB, "fråga: Gaza?"))
    prompt = app.prompts[-1][1]
    assert "<fråga>\nGaza?\n</fråga>" in prompt and "Vapenvila i Gaza bryts" in prompt
    assert "Hänvisa inte till nyheterna" in prompt


def test_inga_traffar(box, answers):
    add_subscriber()
    add_story("Riksbanken sänker räntan", "Text.")
    answers.api(terms="mars rymdfärja")
    box(mail(SUB, "fråga: när landar rymdfärjan på Mars?"))
    assert "Jag hittade inga nyheter om det" in answers[-1][2]
    assert questions()[0]["status"] == "inga träffar"


def test_okand_avsandare_ignoreras(box, answers):
    box(mail("okand@example.invalid", "fråga: något?"))
    assert answers == [] and questions() == []


def test_tom_fraga_ger_hjalp(box, answers):
    add_subscriber()
    box(mail(SUB, "fråga"))
    assert answers[-1][1] == "Nyheter: ingen fråga hittades" and "fråga:" in answers[-1][2]


def test_grans_per_prenumerant_och_bara_ett_gransmejl(box, answers, monkeypatch):
    monkeypatch.setattr(config, "ASK_PER_USER_DAY", 2)
    add_subscriber()
    add_story("Vapenvila i Gaza bryts", "Text.")
    for _ in range(2):
        answers.api()
        box(mail(SUB, "fråga: Gaza?"))
    box(mail(SUB, "fråga: Gaza igen?"))
    assert "Du har ställt 2 frågor" in answers[-1][2]
    n = len(answers)
    box(mail(SUB, "fråga: Gaza en gång till?"))
    assert len(answers) == n  # inget nytt mejl om gränsen
    assert [q["status"] for q in questions()] == ["ok", "ok", "gräns", "gräns"]


def test_grans_for_alla_prenumeranter(box, answers, monkeypatch):
    monkeypatch.setattr(config, "ASK_MAX_PER_DAY", 1)
    add_subscriber()
    add_subscriber("bo@example.invalid")
    add_story("Vapenvila i Gaza bryts", "Text.")
    answers.api()
    box(mail(SUB, "fråga: Gaza?"))
    box(mail("bo@example.invalid", "fråga: Gaza?"))
    assert "många frågor" in answers[-1][2]


def test_mail_to_har_ingen_grans(box, answers, monkeypatch):
    monkeypatch.setattr(config, "ASK_PER_USER_DAY", 1)
    monkeypatch.setattr(config, "ASK_MAX_PER_DAY", 1)
    add_story("Vapenvila i Gaza bryts", "Text.")
    for _ in range(3):
        answers.api()
        box(mail(ADMIN, "fråga: Gaza?"))
    assert all(t == ANSWER + "\n" for _, _, t in answers)  # MAIL_TO får bara svaret
    assert [q["unlimited"] for q in questions()] == [1, 1, 1]
    add_subscriber()
    answers.api()
    box(mail(SUB, "fråga: Gaza?"))  # MAIL_TO:s frågor räknas inte mot den gemensamma gränsen
    assert answers[-1][2].startswith(ANSWER)


def test_api_fel_raknas_inte(box, answers, app):
    from conftest import BILLING
    add_subscriber()
    add_story("Vapenvila i Gaza bryts", "Text.")
    app.api(BILLING, BILLING)
    box(mail(SUB, "fråga: Gaza?"))
    assert "Något gick fel" in answers[-1][2]
    assert questions()[0]["status"] == "fel"
    with db.connect() as conn:
        assert ask._used(conn, SUB) == 0


def test_fragornas_kostnad_dras_fran_saldot_och_syns_pa_status(box, answers, app):
    from app import cost
    from fastapi.testclient import TestClient
    from app import main
    add_subscriber()
    add_story("Vapenvila i Gaza bryts", "Text.")
    with db.connect() as conn:
        cost.set_balance(conn, 10.0, "2000-01-01T00:00:00+00:00")
    answers.api()
    box(mail(SUB, "fråga: Gaza?"))
    spent = questions()[0]["cost_usd"]
    with db.connect() as conn:
        assert cost.balance(conn)["left"] == pytest.approx(10.0 - spent)
    page = TestClient(main.app).get("/status").text
    assert "<th>Frågor</th>" in page


def test_valkomstmejl_och_nyhetsmejl_beskriver_fragor(monkeypatch):
    from app import mailer
    monkeypatch.setattr(config, "POP3_HOST", "pop.invalid")
    h, t = mailer._settings_footer(list(config.SECTIONS))
    assert "Ställ en fråga" in h and "subject=fr%C3%A5ga%3A%20" in h
    assert any("fråga" in line for line in t)
    assert "fråga:" in ask.help_text() and str(config.ASK_PER_USER_DAY) in ask.help_text()


def test_gamla_fragor_rensas(app, monkeypatch):
    monkeypatch.setattr(config, "KEEP_STORIES_DAYS", 30)
    with db.connect() as conn:
        conn.execute("INSERT INTO questions(at, sender, status) VALUES ('2000-01-01T00:00:00+00:00', 'x', 'ok')")
        conn.commit()
        db.cleanup(conn)
        assert conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 0


def html_mail(subject, html_body, plain=None):
    from email.message import EmailMessage
    m = EmailMessage()
    m["From"] = SUB
    m["To"] = "nyheter@example.invalid"
    m["Subject"] = subject
    if plain is not None:
        m.set_content(plain)
        m.add_alternative(html_body, subtype="html")
    else:
        m.set_content(html_body, subtype="html")
    return m


def test_fraga_i_html_mejl_utan_textdel():
    m = html_mail("Fråga", "<html><head><style>p{}</style></head><body><div>Vad h&auml;nde i Gaza?</div>"
                           "<div><br></div><blockquote>gammalt svar</blockquote></body></html>")
    assert ask.parse(m) == "Vad hände i Gaza?"


def test_tom_textdel_men_html_med_fraga():
    m = html_mail("fråga", "<p>Hur går det för Ukraina?</p>", plain="\n")
    assert ask.parse(m) == "Hur går det för Ukraina?"


@pytest.mark.parametrize("quote", [
    "Den 16 dec. 2026 kl. 23:43 skrev Nyheter <nyheter@example.invalid>:",
    "On Wed, Dec 16, 2026 at 11:43 PM Nyheter wrote:",
    "-----Original Message-----",
    "Från: Nyheter",
    "-- ",
])
def test_citat_och_signatur_tas_bort(quote):
    m = mail(SUB, "Re: fråga", f"Och vad hände sedan?\n\n{quote}\nGammal text")
    assert ask.parse(m) == "Och vad hände sedan?"


def test_trasig_teckenkodning():
    import email
    import email.policy
    raw = (b"From: anna@example.invalid\r\nSubject: fraga\r\nContent-Type: text/plain; charset=okand-kodning\r\n"
           b"Content-Transfer-Encoding: 8bit\r\n\r\nVad h\xe4nde?\r\n")
    m = email.message_from_bytes(raw, policy=email.policy.default)
    assert ask.parse(m).startswith("Vad h")


def test_tom_fraga_loggar_mejlets_delar(box, answers):
    add_subscriber()
    box(html_mail("fråga", "<p></p>"))
    with db.connect() as conn:
        action = conn.execute("SELECT action FROM inbox_log ORDER BY id DESC LIMIT 1").fetchone()["action"]
    assert action == "fråga (tom) [text/html]"


def add_article(title, summary="", body=None, source="BBC", days_ago=1):
    published = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)).isoformat(timespec="seconds")
    with db.connect() as conn:
        aid = conn.execute(
            "INSERT INTO articles(source, region, url, title, summary, body, published, fetched_at) VALUES (?,?,?,?,?,?,?,?)",
            (source, "R", f"https://x.invalid/{title}", title, summary, body, published, published),
        ).lastrowid
        conn.commit()
        return aid


def test_artikelsokning_med_fulltextindex(app):
    a = add_article("Vapenvila i Gaza", "Israel och Hamas enades.")
    b = add_article("Börsen stiger", "Inget om Mellanöstern.")
    c = add_article("Nytt", "Samtal om vapenvilan pågår i Kairo.")
    d = add_article("Räntebesked", body="Riksbanken lämnar räntan oförändrad. " * 10)
    with db.connect() as conn:
        assert [r["id"] for r in ask.search_articles(conn, ["vapenvila"], 10)] == [a, c]  # rubrik först, ordbörjan
        assert [r["id"] for r in ask.search_articles(conn, ["vapenvila"], 10, exclude=[a])] == [c]
        assert [r["id"] for r in ask.search_articles(conn, ["riksbank"], 10)] == [d]  # även i hela texten
        assert [r["id"] for r in ask.search_articles(conn, ["räntan"], 10)] == [d]  # å, ä och ö
        assert ask.search_articles(conn, ["ab", "\"*"], 10) == [] and ask.search_articles(conn, ["gaza"], 0) == []
        conn.execute("DELETE FROM articles WHERE id=?", (a,))
        conn.execute("UPDATE articles SET title='Vapenvila på börsen' WHERE id=?", (b,))
        conn.commit()
        assert [r["id"] for r in ask.search_articles(conn, ["vapenvila"], 10)] == [b, c]  # indexet följer tabellen


def test_index_byggs_for_befintliga_artiklar(app):
    with db.connect() as conn:
        conn.executescript("DROP TRIGGER articles_fts_ins; DROP TRIGGER articles_fts_del; "
                           "DROP TRIGGER articles_fts_upd; DROP TABLE articles_fts;")
    add_article("Vapenvila i Gaza")
    db.init()
    with db.connect() as conn:
        assert len(ask.search_articles(conn, ["gaza"], 5)) == 1


def test_svar_fran_artiklar_som_aldrig_skickades_ut(box, answers, app):
    add_subscriber()
    add_article("Jordbävning i Chile", "Ett skalv med magnituden 6 drabbade norra Chile.", source="El País")
    answers.api(terms="jordbävning chile skalv")
    box(mail(SUB, "fråga: har det varit jordbävning i Chile?"))
    assert answers[-1][2].startswith(ANSWER)
    prompt = app.prompts[-1][1]
    assert "Andra artiklar från nyhetsflödena" in prompt and "| El País | Jordbävning i Chile — Ett skalv" in prompt
    assert "Utskickade nyheter" not in prompt


def test_utdrag_ur_kallartiklarna_for_de_basta_nyheterna(app, monkeypatch):
    monkeypatch.setattr(config, "ASK_DEEP_STORIES", 1)
    long_body = "Detaljerad bakgrund om förhandlingarna i Kairo. " * 10
    a1 = add_article("Källa 1", body=long_body, source="Al Jazeera")
    a2 = add_article("Källa 2", body="kort")  # för kort för att räknas som text
    add_story("Vapenvila i Gaza", "Sammanfattning.", days_ago=1)
    add_story("Gaza igen", "Mer.", days_ago=2)
    with db.connect() as conn:
        conn.execute("UPDATE stories SET article_ids=?", (json.dumps([a1, a2]),))
        conn.commit()
        stories = ask.search(conn, ["gaza"], 10)
        text = ask.material(conn, stories, [])
        assert text.count("Utdrag ur Al Jazeera: Detaljerad bakgrund") == 1  # bara den första nyheten
        assert "kort" not in text
        assert ask.source_texts(conn, {"article_ids": "inte json"}) == []
        assert ask.source_texts(conn, {"article_ids": None}) == []


def test_korningen_sparar_artiklarnas_id(app):
    from conftest import CLUSTER_OK, STORY_OK
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.run()
    with db.connect() as conn:
        ids = [json.loads(r["article_ids"]) for r in conn.execute("SELECT article_ids FROM stories ORDER BY rank")]
    assert ids == [[1, 2], [3, 4], [5, 6]]


def reply(subject, body, in_reply_to=None, sender=SUB):
    m = mail(sender, subject, body)
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
        m["References"] = f"<annat@x.invalid> {in_reply_to}"
    m["Message-ID"] = "<fran-anna@example.invalid>"
    return m


def test_foljdfraga_far_samtalet_med(box, answers, app):
    add_subscriber()
    add_story("Vapenvila i Gaza bryts", "Striderna har börjat igen.")
    answers.api()
    box(mail(SUB, "fråga: vad har hänt med vapenvilan i Gaza?"))
    first_id = "<svar1@example.invalid>"
    answers.api(answer="Sedan dess har samtal förts i Kairo.")
    box(reply("Re: Svar: vad har hänt med vapenvilan i Gaza?",
              "Och vad hände sedan?\n\nDen tors 17 dec. 2026 skrev Nyheter <n@x>:\n> gammalt svar", first_id))
    to, subject, text = answers[-1]
    assert subject == "Re: Svar: vad har hänt med vapenvilan i Gaza?" and text.startswith("Sedan dess")
    assert answers.replies[-1] == "<fran-anna@example.invalid>"  # samma tråd i mejlprogrammet
    terms_prompt, answer_prompt = app.prompts[-2][1], app.prompts[-1][1]
    for prompt in (terms_prompt, answer_prompt):
        assert "Det här är en följdfråga" in prompt
        assert "Fråga: vad har hänt med vapenvilan i Gaza?\nSvar: " + ANSWER in prompt
    assert "<fråga>\nOch vad hände sedan?\n</fråga>" in answer_prompt
    q = questions()
    assert q[1]["parent_id"] == q[0]["id"] and q[1]["message_id"] == "<svar2@example.invalid>"
    with db.connect() as conn:
        last = conn.execute("SELECT action FROM inbox_log ORDER BY id DESC LIMIT 1").fetchone()["action"]
    assert last.startswith("följdfråga besvarad")


def test_tredje_frågan_far_hela_traden(box, answers, app):
    add_subscriber()
    add_story("Vapenvila i Gaza bryts", "Text.")
    answers.api(answer="Svar ett.")
    box(mail(SUB, "fråga: Gaza?"))
    answers.api(answer="Svar två.")
    box(reply("Re: Svar: Gaza?", "Och sedan?", "<svar1@example.invalid>"))
    answers.api(answer="Svar tre.")
    box(reply("Re: Svar: Gaza?", "Och nu?", "<svar2@example.invalid>"))
    prompt = app.prompts[-1][1]
    assert prompt.index("Fråga: Gaza?\nSvar: Svar ett.") < prompt.index("Fråga: Och sedan?\nSvar: Svar två.")


def test_svar_kanns_igen_pa_amnesraden(box, answers, app):
    add_subscriber()
    add_story("Vapenvila i Gaza bryts", "Text.")
    answers.api()
    box(mail(SUB, "fråga: Gaza?"))
    answers.api(answer="Mer.")
    box(reply("Sv: Svar: Gaza?", "Och sedan?"))  # inga svarshuvuden
    assert questions()[-1]["parent_id"] == questions()[0]["id"]


def test_inte_foljdfraga(box, answers, app):
    add_subscriber()
    add_story("Vapenvila i Gaza bryts", "Text.")
    answers.api()
    box(mail(SUB, "fråga: Gaza?"))
    # okänt Message-ID och ingen "Svar:"-rubrik: vanligt mejl, inget kommando, ignoreras
    box(reply("Hej", "Och sedan?", "<okant@x.invalid>"))
    assert len(questions()) == 1
    # någon annans svar räknas inte
    add_subscriber("bo@example.invalid")
    box(reply("Re: Svar: Gaza?", "Och sedan?", "<svar1@example.invalid>", sender="bo@example.invalid"))
    assert len(questions()) == 1


def test_unsubscribe_som_svar_pa_ett_svar(box, answers):
    from test_inbox import subscribers
    add_subscriber()
    add_story("Vapenvila i Gaza bryts", "Text.")
    answers.api()
    box(mail(SUB, "fråga: Gaza?"))
    box(reply("Re: Svar: Gaza?", "unsubscribe", "<svar1@example.invalid>"))
    assert subscribers() == [] and len(questions()) == 1


def test_fragetexten_raderas_efter_en_vecka(app, monkeypatch):
    monkeypatch.setattr(config, "ASK_CONTEXT_DAYS", 7)
    with db.connect() as conn:
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=8)).isoformat(timespec="seconds")
        conn.execute("INSERT INTO questions(at, sender, status, question, answer) VALUES (?, 'a', 'ok', 'F', 'S')", (old,))
        conn.execute("INSERT INTO questions(at, sender, status, question, answer) VALUES (?, 'a', 'ok', 'F', 'S')",
                     (db.now_utc(),))
        conn.commit()
        db.cleanup(conn)
        rows = conn.execute("SELECT question, answer FROM questions ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [(None, None), ("F", "S")]


def test_svar_skickas_i_samma_trad(monkeypatch):
    from app import mailer
    sent = []

    class S:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def send_message(self, msg): sent.append(msg)
    monkeypatch.setattr(mailer, "_smtp", lambda: S())
    mid = mailer.send_simple("a@x.invalid", "Ämne", "Text", in_reply_to="<fraga@x.invalid>")
    assert sent[0]["In-Reply-To"] == "<fraga@x.invalid>" and sent[0]["References"] == "<fraga@x.invalid>"
    assert mid == sent[0]["Message-ID"]
    mailer.send_simple("a@x.invalid", "Ämne", "Text")
    assert sent[1]["In-Reply-To"] is None
