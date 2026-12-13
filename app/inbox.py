"""Läser brevlådan (POP3) och hanterar subscribe/unsubscribe med dubbel bekräftelse.

Flödet för en ny prenumerant:
1. Någon mejlar "subscribe". Adressen läggs i pending_subscribers med en slumpad kod,
   och ett bekräftelsemejl med koden i ämnesraden skickas till adressen.
2. Mottagaren svarar på bekräftelsemejlet. Svaret har kvar koden i ämnesraden.
3. När koden och avsändaren stämmer flyttas adressen till subscribers och ett välkomstmejl skickas.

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

from . import config, db, mailer

log = logging.getLogger("nyhetsapp.inbox")
_lock = threading.Lock()
last_status = {"at": None, "text": "Inte kontrollerad än"}

UNSUB = re.compile(r"\b(unsubscribe|avsluta|avprenumerera|stopp?)\b", re.IGNORECASE)
SUB = re.compile(r"\b(subscribe|prenumerera|starta)\b", re.IGNORECASE)
SKIP_SENDERS = ("mailer-daemon", "postmaster", "noreply", "no-reply", "donotreply")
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
        if UNSUB.search(text):
            return "unsubscribe"
        if SUB.search(text):
            return "subscribe"
    return None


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
    mailer.send_simple(
        sender, "Välkommen till Nyheter",
        f"Hej!\n\nDu prenumererar nu på Nyheter, en sammanfattning på svenska av de viktigaste "
        f"nyheterna från Sverige, Europa och världen. Den skickas varje dag kl. {times}.\n\n"
        f"Vill du sluta få mejlen? Skicka ett mejl med ordet unsubscribe till {mailer.own_address()}.\n",
    )
    return (sender, "subscribe bekräftad")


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


def _handle(conn, msg):
    sender = parseaddr(str(msg.get("Reply-To") or msg.get("From", "")))[1].lower()
    if _is_automatic(msg, sender):
        return None
    code = CODE.search(str(msg.get("Subject", "")))
    if code:
        return _confirm(conn, sender, code.group(1))
    action = _command(msg)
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


def recipients(conn):
    subs = [r["email"] for r in conn.execute("SELECT email FROM subscribers ORDER BY subscribed_at")]
    out = []
    for a in mailer.fixed_recipients() + subs:
        if a not in out:
            out.append(a)
    return out
