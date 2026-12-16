import datetime as dt
import html
import json
import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from urllib.parse import quote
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


def _mailto(subject):
    return f"mailto:{own_address()}?subject={quote(subject)}"


def _settings_footer(sections):
    """Länkar för att välja sektioner (HTML) och motsvarande text. Bara när brevlådan läses."""
    if not (config.POP3_HOST and own_address()):
        return "", []
    everything = list(sections) == list(config.SECTIONS)
    now = "alla sektioner" if everything else ", ".join(sections)
    choices = [(s, f"sektioner {s.lower()}") for s in config.SECTIONS]
    choices.append(("Alla", "sektioner alla"))
    links = " · ".join(f"<a href='{html.escape(_mailto(cmd))}' style='{A}'>{html.escape(name)}</a>" for name, cmd in choices)
    h = (f"<p style='font-size:12px;color:#9a9893;margin-top:32px;border-top:1px solid #e4e2dc;padding-top:12px'>"
         f"Du får {html.escape(now)}. Välj sektioner: {links}. "
         f"Vill du ha flera, mejla till exempel <b>sektioner sverige ekonomi</b> till {html.escape(own_address())}. "
         f"<a href='{html.escape(_mailto('fråga: '))}' style='{A}'>Ställ en fråga om nyheterna</a>, "
         f"till exempel <b>fråga: vad har hänt med vapenvilan i Gaza?</b></p>")
    t = [f"Du får {now}. Välj sektioner genom att mejla till exempel 'sektioner sverige ekonomi' "
         f"eller 'sektioner alla' till {own_address()}.",
         f"Ställ en fråga om nyheterna genom att mejla 'fråga: ...' till {own_address()}."]
    return h, t


def _build(run, stories, sections=None):
    sections = sections or list(config.SECTIONS)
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

    settings_html, settings_text = _settings_footer(sections)
    h.append(settings_html)
    footer = "Sammanfattat av Claude från svenska och internationella medier."
    if config.POP3_HOST and own_address():
        footer += (f" Avsluta prenumerationen genom att mejla <b>unsubscribe</b> till "
                   f"<a href='mailto:{own_address()}?subject=unsubscribe' style='{A}'>{own_address()}</a>.")
    if config.APP_URL:
        footer += f" <a href='{html.escape(config.APP_URL)}' style='{A}'>Öppna appen</a> (hemmanätet)."
    h.append(f"<p style='font-size:12px;color:#9a9893;margin-top:{'8px' if settings_html else '32px'}'>{footer}</p></div>")
    t += settings_text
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


def send(run, stories, recipients, chosen=None):
    """Skickar ett separat mejl till varje mottagare, så att ingen ser andras adresser.

    chosen är {adress: [sektioner]} för den som valt sektioner; övriga får allt. Den som inte har
    några nyheter i sina sektioner får inget mejl. Returnerar (misslyckade, hoppade över).
    """
    chosen = chosen or {}
    built, failed, skipped = {}, [], []
    with _smtp() as server:
        for to in recipients:
            sections = tuple(chosen.get(to) or config.SECTIONS)
            if sections not in built:
                mine = [s for s in stories if s["section"] in sections]
                built[sections] = _build(run, mine, list(sections)) if mine else None
            if built[sections] is None:
                skipped.append(to)
                continue
            subject, text, body_html = built[sections]
            try:
                server.send_message(_message(to, subject, text, body_html))
            except Exception as ex:  # noqa: BLE001
                log.warning("Kunde inte skicka till %s: %s", to, ex)
                failed.append(to)
    log.info("Mejl skickat till %d av %d mottagare (%d utan nyheter i sina sektioner)",
             len(recipients) - len(failed) - len(skipped), len(recipients), len(skipped))
    return failed, skipped


def send_simple(to, subject, text, in_reply_to=None):
    """Skickar ett textmejl. Returnerar dess Message-ID. in_reply_to gör det till ett svar i samma tråd."""
    msg = _message(to, subject, text)
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    with _smtp() as server:
        server.send_message(msg)
    return msg["Message-ID"]
