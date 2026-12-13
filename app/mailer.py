import datetime as dt
import html
import json
import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from zoneinfo import ZoneInfo

from . import config

log = logging.getLogger("nyhetsapp.mailer")
TZ = ZoneInfo(config.TZ)

DAYS = ["måndag", "tisdag", "onsdag", "torsdag", "fredag", "lördag", "söndag"]
MONTHS = ["januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti",
          "september", "oktober", "november", "december"]


def enabled() -> bool:
    return bool(config.SMTP_HOST)


def own_address() -> str:
    return parseaddr(config.MAIL_FROM or config.SMTP_USER)[1].lower()


def fixed_recipients():
    """Mottagare från MAIL_TO i .env (får alltid mejl)."""
    return [a.strip().lower() for a in config.MAIL_TO.split(",") if "@" in a]


def _when(iso):
    t = dt.datetime.fromisoformat(iso).astimezone(TZ)
    return f"{DAYS[t.weekday()]} {t.day} {MONTHS[t.month - 1]} kl. {t:%H:%M}"


def _group_sources(sources_json):
    groups = {}
    for src in json.loads(sources_json or "[]"):
        g = groups.setdefault(src["source"], [])
        if src["url"] not in [u for u, _ in g]:
            g.append((src["url"], src["title"]))
    return groups


A = "color:#1f5fa8;text-decoration:none"


def _build(run, stories):
    when = _when(run["finished_at"] or run["started_at"])
    subject = f"Nyheter – {when}"

    h = [
        "<div style='font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;max-width:680px;"
        "margin:0 auto;color:#1d1d1b;font-size:16px;line-height:1.55'>",
        f"<h1 style='font-size:24px;margin:0 0 4px'>Nyheter</h1>"
        f"<div style='color:#6b6a66;font-size:13px;margin-bottom:8px'>{html.escape(when.capitalize())}</div>",
    ]
    t = [f"NYHETER – {when.upper()}", ""]

    for section in config.SECTIONS:
        items = [s for s in stories if s["section"] == section]
        if not items:
            continue
        h.append(
            f"<h2 style='font-size:13px;text-transform:uppercase;letter-spacing:.08em;color:#6b6a66;"
            f"border-bottom:1px solid #e4e2dc;padding-bottom:4px;margin:28px 0 8px'>{section}</h2>"
        )
        t += [f"== {section.upper()} ==", ""]
        for s in items:
            paras = [p.strip() for p in s["body"].split("\n\n") if p.strip()]
            top = "18px"
            if s["update_of"]:
                h.append("<div style='font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:.06em;"
                         "color:#1f5fa8;margin:18px 0 2px'>Uppdatering</div>")
                top = "0"
            h.append(f"<h3 style='font-size:18px;line-height:1.3;margin:{top} 0 6px'>{html.escape(s['headline'])}</h3>")
            h += [f"<p style='margin:0 0 8px'>{html.escape(p)}</p>" for p in paras]
            parts, tparts = [], []
            for name, links in _group_sources(s["sources"]).items():
                if len(links) == 1:
                    parts.append(f"<a href='{html.escape(links[0][0])}' style='{A}'>{html.escape(name)}</a>")
                else:
                    nums = " ".join(
                        f"<a href='{html.escape(u)}' style='{A}'>{n}</a>" for n, (u, _) in enumerate(links, 1)
                    )
                    parts.append(f"{html.escape(name)} <sup>{nums}</sup>")
                tparts += [f"  {name}: {u}" for u, _ in links]
            h.append(f"<div style='font-size:13px;color:#6b6a66'>Källor: {' · '.join(parts)}</div>")
            t += [("[Uppdatering] " if s["update_of"] else "") + s["headline"], "", "\n\n".join(paras), "", "Källor:", *tparts, "", ""]

    footer = "Sammanfattat av Claude från svenska och internationella medier."
    if config.POP3_HOST and own_address():
        footer += (f" Avsluta prenumerationen genom att mejla <b>unsubscribe</b> till "
                   f"<a href='mailto:{own_address()}?subject=unsubscribe' style='{A}'>{own_address()}</a>.")
    if config.APP_URL:
        footer += f" <a href='{html.escape(config.APP_URL)}' style='{A}'>Öppna appen</a> (hemmanätet)."
    h.append(f"<p style='font-size:12px;color:#9a9893;margin-top:32px'>{footer}</p></div>")
    t.append("Sammanfattat av Claude från svenska och internationella medier.")
    if config.POP3_HOST and own_address():
        t.append(f"Avsluta prenumerationen: mejla 'unsubscribe' till {own_address()}.")
    return subject, "\n".join(t), "".join(h)


def _message(to, subject, text, body_html=None):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = config.MAIL_FROM or config.SMTP_USER
    msg["To"] = to
    msg["Date"] = formatdate(localtime=True)
    sender = own_address()
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1] if "@" in sender else "localhost")
    msg["Auto-Submitted"] = "auto-generated"
    if config.POP3_HOST and sender:
        msg["List-Unsubscribe"] = f"<mailto:{sender}?subject=unsubscribe>"
    msg.set_content(text)
    if body_html:
        msg.add_alternative(f"<!doctype html><html><body>{body_html}</body></html>", subtype="html")
    return msg


def _smtp():
    ctx = ssl.create_default_context()
    if config.SMTP_SECURITY == "ssl":
        server = smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, context=ctx, timeout=60)
    else:
        server = smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=60)
    server.ehlo()
    if config.SMTP_SECURITY == "starttls":
        server.starttls(context=ctx)
        server.ehlo()
    if config.SMTP_USER:
        server.login(config.SMTP_USER, config.SMTP_PASSWORD)
    return server


def send(run, stories, recipients):
    """Skickar ett separat mejl till varje mottagare, så att ingen ser andras adresser."""
    subject, text, body_html = _build(run, stories)
    failed = []
    with _smtp() as server:
        for to in recipients:
            try:
                server.send_message(_message(to, subject, text, body_html))
            except Exception as ex:  # noqa: BLE001
                log.warning("Kunde inte skicka till %s: %s", to, ex)
                failed.append(to)
    log.info("Mejl skickat till %d av %d mottagare", len(recipients) - len(failed), len(recipients))
    return failed


def send_simple(to, subject, text):
    with _smtp() as server:
        server.send_message(_message(to, subject, text))
