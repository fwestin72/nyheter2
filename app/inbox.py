"""Läser brevlådan (POP3) och hanterar subscribe/unsubscribe med dubbel bekräftelse.

Flödet för en ny prenumerant:
1. Någon mejlar "subscribe". Adressen läggs i pending_subscribers med en slumpad kod,
   och ett bekräftelsemejl med koden i ämnesraden skickas till adressen.
2. Mottagaren svarar på bekräftelsemejlet. Svaret har kvar koden i ämnesraden.
3. När koden och avsändaren stämmer flyttas adressen till subscribers och ett välkomstmejl skickas.
   Har dagens körning redan gått skickas också dagens nyhetsmejl direkt (todays_run).

Prenumeranter och MAIL_TO kan ställa frågor om nyheterna: "fråga: ..." (se ask.py).

En prenumerant kan välja sektioner genom att mejla till exempel "sektioner sverige ekonomi"
(eller "sektioner alla"). Valet sparas i subscribers.sections och bekräftas med ett mejl.

Bara den som faktiskt läser brevlådan ser koden, så ingen kan prenumerera på någon annans adress.
"""
import datetime as dt
import email
import email.policy
import logging
import poplib
import re
import secrets
import ssl
import threading
from email.utils import parseaddr
from zoneinfo import ZoneInfo

from . import ask, config, db, mailer

log = logging.getLogger("nyhetsapp.inbox")
_lock = threading.Lock()
last_status = {"at": None, "text": "Inte kontrollerad än"}

UNSUB = re.compile(r"\b(unsubscribe|avsluta|avprenumerera|stopp?)\b", re.IGNORECASE)
SUB = re.compile(r"\b(subscribe|prenumerera|starta)\b", re.IGNORECASE)
SKIP_SENDERS = ("mailer-daemon", "postmaster", "noreply", "no-reply", "donotreply")
SECTIONS_CMD = re.compile(r"\b(?:sektioner|sektion|sections?)\b:?(.*)", re.IGNORECASE)
CODE = re.compile(r"\bkod:?\s*([0-9A-F]{6})\b", re.IGNORECASE)
# Frånvaromeddelanden citerar ämnesraden, och därmed koden. De får aldrig räknas som en bekräftelse.
AUTO_SUBJECT = re.compile(
    r"^\s*(automatic reply|automatiskt svar|autosvar|auto[- ]?reply|out of office|frånvaro|abwesenheit)", re.IGNORECASE
)


def enabled() -> bool:
    return bool(config.POP3_HOST and mailer.enabled())


def _connect():
    if config.POP3_SECURITY == "ssl":
        box = poplib.POP3_SSL(config.POP3_HOST, config.POP3_PORT, context=ssl.create_default_context(), timeout=60)
    else:
        box = poplib.POP3(config.POP3_HOST, config.POP3_PORT, timeout=60)
        if config.POP3_SECURITY == "starttls":
            box.stls(context=ssl.create_default_context())
    box.user(config.POP3_USER)
    box.pass_(config.POP3_PASSWORD)
    return box


def _command(msg):
    """Letar efter kommandot i ämnesraden och de första textraderna."""
    candidates = [str(msg.get("Subject", ""))]
    try:
        body = msg.get_body(preferencelist=("plain",))
        if body is not None:
            lines = [l.strip() for l in body.get_content().splitlines()]
            lines = [l for l in lines if l and not l.startswith(">")]
            candidates += [l for l in lines[:3] if len(l) <= 60]
    except Exception:  # noqa: BLE001
        pass
    for text in candidates:
        m = SECTIONS_CMD.search(text)
        if m:
            return "sections", m.group(1)
        if UNSUB.search(text):
            return "unsubscribe", None
        if SUB.search(text):
            return "subscribe", None
    return None, None


def _fold(word):
    return word.lower().replace("ä", "a").replace("å", "a").replace("ö", "o")


def parse_sections(text):
    """Tolkar "sverige ekonomi" eller "alla". Returnerar (lista eller None för alla, okända ord)."""
    known = {_fold(s): s for s in config.SECTIONS}
    chosen, unknown, everything = [], [], False
    for word in re.findall(r"[^\W\d_]+", text or ""):
        w = _fold(word)
        if w in ("alla", "all", "allt"):
            everything = True
        elif w in known:
            if known[w] not in chosen:
                chosen.append(known[w])
        elif w not in ("och", "and", "re", "sv", "fw", "fwd"):
            unknown.append(word)
    if everything or len(chosen) == len(config.SECTIONS):
        return None, unknown
    return [s for s in config.SECTIONS if s in chosen], unknown


def sections_of(value):
    """subscribers.sections -> lista över sektioner (alla om inget val är sparat)."""
    if not value:
        return list(config.SECTIONS)
    return [s for s in config.SECTIONS if s in value.split(",")]


def sections_help():
    own = mailer.own_address()
    names = ", ".join(s.lower() for s in config.SECTIONS)
    return (
        f"Välj vilka sektioner du vill få genom att mejla till {own} med ordet sektioner följt av de "
        f"sektioner du vill ha, till exempel \"sektioner sverige ekonomi\". Sektionerna är {names}. "
        "Skriv \"sektioner alla\" för att få allt igen. Längst ner i varje nyhetsmejl finns också "
        "länkar som skapar mejlet åt dig."
    )


def _is_automatic(msg, sender):
    if not sender or "@" not in sender or sender == mailer.own_address():
        return True
    if sender.split("@")[0] in SKIP_SENDERS:
        return True
    if str(msg.get("Auto-Submitted", "no")).lower() != "no":
        return True
    if str(msg.get("Precedence", "")).lower() in ("bulk", "junk", "list", "auto_reply"):
        return True
    if msg.get("X-Autoreply") or msg.get("X-Autorespond"):
        return True
    if AUTO_SUBJECT.search(str(msg.get("Subject", ""))):
        return True
    return False


def _cutoff():
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=config.CONFIRM_DAYS)).isoformat(timespec="seconds")


def _count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608 (fast tabellnamn)


def _confirm(conn, sender, code):
    row = conn.execute(
        "SELECT 1 FROM pending_subscribers WHERE email=? AND code=? AND requested_at >= ?",
        (sender, code.upper(), _cutoff()),
    ).fetchone()
    if not row:
        return (sender, "bekräftelse med fel eller utgången kod, ignorerad")
    if _count(conn, "subscribers") >= config.MAX_SUBSCRIBERS:
        log.warning("Max antal prenumeranter nått, kan inte bekräfta %s", sender)
        return (sender, "bekräftelse (max nått, ignorerad)")
    conn.execute("DELETE FROM pending_subscribers WHERE email=?", (sender,))
    conn.execute("INSERT OR IGNORE INTO subscribers(email, subscribed_at) VALUES (?, ?)", (sender, db.now_utc()))
    conn.commit()
    times = " och ".join(f"{h:02d}:{m:02d}" for h, m in config.RUN_TIMES)
    today = todays_run(conn)
    first = ("Dagens nyheter kommer i ett eget mejl strax." if today
             else "Du får de första nyheterna vid nästa utskick.")
    mailer.send_simple(
        sender, "Välkommen till Nyheter",
        f"Hej!\n\nDu prenumererar nu på Nyheter, en sammanfattning på svenska av de viktigaste "
        f"nyheterna från Sverige, Europa och världen. Den skickas varje dag kl. {times}. {first}\n\n"
        f"Du får alla sektioner: {', '.join(config.SECTIONS)}.\n\n"
        f"{sections_help()}\n\n"
        f"{ask.help_text()}\n\n"
        f"Vill du sluta få mejlen? Skicka ett mejl med ordet unsubscribe till {mailer.own_address()}.\n",
    )
    if not today:
        return (sender, "subscribe bekräftad")
    from .pipeline import send_run
    result = send_run(conn, today, [sender])
    return (sender, f"subscribe bekräftad, dagens nyheter: {result}")


def todays_run(conn):
    """Id för dagens senaste lyckade körning med nyheter (svensk tid), annars None."""
    today = dt.datetime.now(ZoneInfo(config.TZ)).date()
    for run in conn.execute("SELECT id, started_at FROM runs WHERE status='ok' ORDER BY id DESC LIMIT 5"):
        if dt.datetime.fromisoformat(run["started_at"]).astimezone(ZoneInfo(config.TZ)).date() != today:
            continue
        if conn.execute("SELECT 1 FROM stories WHERE run_id=?", (run["id"],)).fetchone():
            return run["id"]
    return None


def _request(conn, sender):
    if conn.execute("SELECT 1 FROM subscribers WHERE email=?", (sender,)).fetchone():
        return (sender, "subscribe (redan prenumerant, inget mejl)")
    if conn.execute(
        "SELECT 1 FROM pending_subscribers WHERE email=? AND requested_at >= ?", (sender, _cutoff())
    ).fetchone():
        # Skicka inte fler bekräftelsemejl: annars kan någon fylla en främlings brevlåda
        return (sender, "subscribe (bekräftelse redan skickad, inget nytt mejl)")
    conn.execute("DELETE FROM pending_subscribers WHERE requested_at < ?", (_cutoff(),))
    if _count(conn, "subscribers") >= config.MAX_SUBSCRIBERS:
        log.warning("Max antal prenumeranter nått, ignorerar %s", sender)
        return (sender, "subscribe (max nått, ignorerad)")
    if _count(conn, "pending_subscribers") >= config.MAX_PENDING:
        log.warning("Max antal obekräftade nått, ignorerar %s", sender)
        return (sender, "subscribe (för många obekräftade, ignorerad)")
    code = secrets.token_hex(3).upper()
    conn.execute(
        "INSERT OR REPLACE INTO pending_subscribers(email, code, requested_at) VALUES (?,?,?)",
        (sender, code, db.now_utc()),
    )
    conn.commit()
    mailer.send_simple(
        sender, f"Bekräfta att du vill få Nyheter (kod {code})",
        "Hej!\n\nNågon, förhoppningsvis du, har bett om att få Nyheter till den här adressen. "
        "Nyheter är en sammanfattning på svenska av dagens viktigaste nyheter.\n\n"
        "Svara på det här mejlet för att bekräfta. Du behöver inte skriva något, men låt ämnesraden vara kvar.\n\n"
        f"Har du inte bett om detta gör du ingenting. Då händer inget mer och koden slutar gälla om {config.CONFIRM_DAYS} dagar.\n",
    )
    return (sender, "subscribe (väntar på bekräftelse)")


def _unsubscribe(conn, sender):
    was_subscriber = conn.execute("SELECT 1 FROM subscribers WHERE email=?", (sender,)).fetchone()
    conn.execute("DELETE FROM subscribers WHERE email=?", (sender,))
    conn.execute("DELETE FROM pending_subscribers WHERE email=?", (sender,))
    conn.commit()
    if not was_subscriber:
        return (sender, "unsubscribe (var inte prenumerant, inget mejl)")
    mailer.send_simple(
        sender, "Prenumerationen är avslutad",
        f"Hej!\n\nDu får inte längre Nyheter. Vill du börja igen skickar du ordet subscribe "
        f"till {mailer.own_address()}.\n",
    )
    return (sender, "unsubscribe")


def _set_sections(conn, sender, text):
    if not conn.execute("SELECT 1 FROM subscribers WHERE email=?", (sender,)).fetchone():
        return (sender, "sektioner (inte prenumerant, inget mejl)")
    chosen, unknown = parse_sections(text)
    if chosen == []:
        mailer.send_simple(
            sender, "Nyheter: valet kunde inte tolkas",
            f"Hej!\n\nJag förstod inte vilka sektioner du ville ha"
            f"{' (okända ord: ' + ', '.join(unknown) + ')' if unknown else ''}. Inget har ändrats.\n\n"
            f"{sections_help()}\n",
        )
        return (sender, "sektioner (kunde inte tolkas)")
    conn.execute("UPDATE subscribers SET sections=? WHERE email=?",
                 (",".join(chosen) if chosen else None, sender))
    conn.commit()
    names = ", ".join(sections_of(",".join(chosen) if chosen else None))
    note = f"\n\nDe här orden kände jag inte igen och hoppade över: {', '.join(unknown)}." if unknown else ""
    mailer.send_simple(
        sender, "Nyheter: ditt val är sparat",
        f"Hej!\n\nFrån och med nästa utskick får du: {names}.{note}\n\n"
        "Om en sektion saknar nyheter vid något utskick får du inget mejl den gången.\n\n"
        f"{sections_help()}\n",
    )
    return (sender, f"sektioner: {names}")


def _handle(conn, msg):
    sender = parseaddr(str(msg.get("Reply-To") or msg.get("From", "")))[1].lower()
    if _is_automatic(msg, sender):
        return None
    code = CODE.search(str(msg.get("Subject", "")))
    if code:
        return _confirm(conn, sender, code.group(1))
    parent = ask.find_parent(conn, msg, sender)
    if parent is not None:
        question = ask.follow_up(msg)
        if question is not None:
            return ask.handle(conn, sender, question, parent=parent, reply_to=str(msg.get("Message-ID", "")) or None)
    question = ask.parse(msg)
    if question is not None:
        result = ask.handle(conn, sender, question)
        if question == "":  # för felsökning: vilka delar hade mejlet?
            parts = " ".join(p.get_content_type() for p in msg.walk() if not p.is_multipart())
            result = (result[0], f"{result[1]} [{parts}]"[:200])
        return result
    action, arg = _command(msg)
    if action == "sections":
        return _set_sections(conn, sender, arg)
    if action == "subscribe":
        return _request(conn, sender)
    if action == "unsubscribe":
        return _unsubscribe(conn, sender)
    return (sender, "okänt kommando, ignorerat")


def check():
    if not enabled() or not _lock.acquire(blocking=False):
        return
    conn = db.connect()
    handled = 0
    try:
        box = _connect()
        try:
            count = len(box.list()[1])
            for i in range(1, count + 1):
                raw = b"\r\n".join(box.retr(i)[1])
                msg = email.message_from_bytes(raw, policy=email.policy.default)
                try:
                    result = _handle(conn, msg)
                    if result:
                        conn.execute("INSERT INTO inbox_log(at, sender, action) VALUES (?,?,?)", (db.now_utc(), *result))
                        conn.commit()
                        handled += 1
                except Exception as ex:  # noqa: BLE001
                    log.exception("Kunde inte hantera ett mejl")
                    conn.execute("INSERT INTO inbox_log(at, sender, action) VALUES (?,?,?)",
                                 (db.now_utc(), str(msg.get("From", ""))[:100], f"fel: {ex}"[:200]))
                    conn.commit()
                box.dele(i)
        finally:
            box.quit()
        last_status.update(at=db.now_utc(), text=f"OK, {count} mejl lästa")
    except Exception as ex:  # noqa: BLE001
        log.warning("Kunde inte läsa brevlådan: %s", ex)
        last_status.update(at=db.now_utc(), text=f"Fel: {ex}"[:300])
    finally:
        conn.close()
        _lock.release()


def chosen_sections(conn):
    """Prenumeranternas val: {adress: [sektioner]}. Den som inte valt något saknas och får allt."""
    return {r["email"]: sections_of(r["sections"])
            for r in conn.execute("SELECT email, sections FROM subscribers WHERE sections IS NOT NULL")}


def recipients(conn):
    subs = [r["email"] for r in conn.execute("SELECT email FROM subscribers ORDER BY subscribed_at")]
    out = []
    for a in mailer.fixed_recipients() + subs:
        if a not in out:
            out.append(a)
    return out
