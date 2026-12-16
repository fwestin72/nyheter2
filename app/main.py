import datetime as dt
import html
import json
import logging
import os
import re
import threading
from contextlib import asynccontextmanager
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse, RedirectResponse

from . import config, cost, db, inbox, mailer, pipeline
from .fetch import title_only

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
TZ = ZoneInfo(config.TZ)
scheduler = BackgroundScheduler(timezone=TZ)


def schedule_jobs(sched):
    """Lägger in körningarna (RUN_TIMES) och, om prenumeration är påslagen, läsningen av brevlådan."""
    for h, m in config.RUN_TIMES:
        sched.add_job(
            pipeline.run_once,
            CronTrigger(hour=h, minute=m, timezone=TZ),
            id=f"run-{h:02d}{m:02d}",
            misfire_grace_time=1800,
            coalesce=True,
        )
    if inbox.enabled():
        # Läs brevlådan med jämna mellanrum (POP3_CHECK_MINUTES), första gången en minut efter start
        sched.add_job(inbox.check, IntervalTrigger(minutes=config.POP3_CHECK_MINUTES, timezone=TZ),
                      id="inbox", next_run_time=dt.datetime.now(TZ) + dt.timedelta(minutes=1),
                      misfire_grace_time=600, coalesce=True, max_instances=1)


@asynccontextmanager
async def lifespan(_app):
    db.init()
    schedule_jobs(scheduler)
    scheduler.start()
    yield
    scheduler.shutdown(wait=False)


app = FastAPI(lifespan=lifespan, title="Nyheter")

DAYS = ["måndag", "tisdag", "onsdag", "torsdag", "fredag", "lördag", "söndag"]
MONTHS = ["januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti",
          "september", "oktober", "november", "december"]

CSS = """
:root{--bg:#f7f6f3;--fg:#1d1d1b;--muted:#6b6a66;--card:#fff;--line:#e4e2dc;--accent:#1f5fa8}
@media (prefers-color-scheme: dark){:root{--bg:#161615;--fg:#ecebe7;--muted:#9a9893;--card:#1f1f1d;--line:#2e2d2a;--accent:#7fb0ea}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:17px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
main{max-width:760px;margin:0 auto;padding:24px 18px 60px}
header{display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:8px;margin-bottom:8px}
h1{font-size:28px;margin:0}
.meta{color:var(--muted);font-size:14px}
nav a,.btn{color:var(--accent);text-decoration:none;font-size:14px;margin-left:12px}
.btn{background:none;border:1px solid var(--accent);border-radius:6px;padding:4px 10px;cursor:pointer}
h2{font-size:14px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin:36px 0 10px;border-bottom:1px solid var(--line);padding-bottom:6px}
article{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 18px;margin:12px 0}
article h3{margin:0 0 6px;font-size:20px;line-height:1.3}
article p{margin:0 0 10px}
.src{font-size:13px;color:var(--muted)}
.src a{color:var(--accent);text-decoration:none}
table{width:100%;border-collapse:collapse;font-size:14px}
td,th{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
.err{color:#c0392b}.ok{color:#2e8b57}
.upd{display:inline-block;font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:.06em;color:var(--accent);margin-bottom:4px}
select{font-size:14px}
"""


def _local(iso: str | None) -> dt.datetime | None:
    if not iso:
        return None
    return dt.datetime.fromisoformat(iso).astimezone(TZ)


def _fmt_long(iso):
    t = _local(iso)
    if not t:
        return ""
    return f"{DAYS[t.weekday()].capitalize()} {t.day} {MONTHS[t.month - 1]}, kl. {t:%H:%M}"


def _fmt_short(iso):
    t = _local(iso)
    return t.strftime("%Y-%m-%d %H:%M") if t else ""


def _page(title, body):
    return HTMLResponse(
        f"<!doctype html><html lang='sv'><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(title)}</title><style>{CSS}</style></head><body><main>{body}</main></body></html>"
    )


def _paragraphs(text):
    parts = [p.strip() for p in text.split("\n\n") if p.strip()]
    return "".join(f"<p>{html.escape(p)}</p>" for p in parts)


UPDATE_LABEL = "<div class='upd'>Uppdatering</div>"


@app.get("/", response_class=HTMLResponse)
def index(run: int | None = None):
    with db.connect() as conn:
        runs = conn.execute(
            "SELECT * FROM runs WHERE status='ok' ORDER BY id DESC LIMIT 30"
        ).fetchall()
        current = None
        if run:
            current = conn.execute("SELECT * FROM runs WHERE id=? AND status='ok'", (run,)).fetchone()
        if not current and runs:
            current = runs[0]
        stories = []
        if current:
            stories = conn.execute(
                "SELECT * FROM stories WHERE run_id=? ORDER BY rank", (current["id"],)
            ).fetchall()

    running = " · <em>uppdatering pågår …</em>" if pipeline.is_running() else ""
    times = ", ".join(f"{h:02d}:{m:02d}" for h, m in config.RUN_TIMES)
    options = "".join(
        f"<option value='{r['id']}'{' selected' if current and r['id'] == current['id'] else ''}>{_fmt_short(r['finished_at'])}</option>"
        for r in runs
    )
    out = [
        "<header><h1>Nyheter</h1><div>"
        "<form method='post' action='/run' style='display:inline'><button class='btn'>Uppdatera nu</button></form>"
        "<nav style='display:inline'><a href='/status'>Status</a><a href='/kallor'>Källor</a><a href='/installningar'>Inställningar</a></nav></div></header>",
        f"<div class='meta'>{_fmt_long(current['finished_at']) if current else 'Ingen sammanfattning ännu'}{running}"
        f" · uppdateras {times}</div>",
    ]
    if runs:
        out.append(
            "<form method='get' action='/' class='meta' style='margin-top:6px'>Tidigare: "
            f"<select name='run' onchange='this.form.submit()'>{options}</select></form>"
        )
    if not stories:
        out.append("<p style='margin-top:30px'>Inga nyheter ännu. Klicka på <b>Uppdatera nu</b> för att hämta den första sammanfattningen (tar några minuter).</p>")

    for section in config.SECTIONS:
        items = [s for s in stories if s["section"] == section]
        if not items:
            continue
        out.append(f"<h2>{section}</h2>")
        for s in items:
            groups = {}
            for src in json.loads(s["sources"] or "[]"):
                g = groups.setdefault(src["source"], [])
                if src["url"] not in [u for u, _ in g]:
                    g.append((src["url"], src["title"]))
            srcs = []
            for name, links in groups.items():
                if len(links) == 1:
                    url, title = links[0]
                    srcs.append(
                        f"<a href='{html.escape(url)}' target='_blank' rel='noopener' title='{html.escape(title)}'>{html.escape(name)}</a>"
                    )
                else:
                    nums = " ".join(
                        f"<a href='{html.escape(url)}' target='_blank' rel='noopener' title='{html.escape(title)}'>{n}</a>"
                        for n, (url, title) in enumerate(links, 1)
                    )
                    srcs.append(f"{html.escape(name)} <sup>{nums}</sup>")
            out.append(
                f"<article>{UPDATE_LABEL if s['update_of'] else ''}<h3>{html.escape(s['headline'])}</h3>{_paragraphs(s['body'])}"
                f"<div class='src'>Källor: {' · '.join(srcs)}</div></article>"
            )
    return _page("Nyheter", "".join(out))


@app.post("/run")
def run_now():
    if not pipeline.is_running():
        threading.Thread(target=pipeline.run_once, daemon=True).start()
    return RedirectResponse("/", status_code=303)


@app.post("/mail-test")
def mail_test():
    with db.connect() as conn:
        run = conn.execute("SELECT id FROM runs WHERE status='ok' ORDER BY id DESC LIMIT 1").fetchone()
        if not mailer.enabled() or not mailer.fixed_recipients():
            result = "Mejl är inte inställt (SMTP_HOST och MAIL_TO i .env)."
        elif not run:
            result = "Det finns ingen sammanfattning att skicka än."
        else:
            try:
                result = "Testmejl (bara till MAIL_TO): " + pipeline.send_run(conn, run["id"], mailer.fixed_recipients())
            except Exception as ex:  # noqa: BLE001
                result = f"Mejlet kunde inte skickas: {ex}"
    return _page("Testmejl", f"<p>{html.escape(result)}</p><p><a href='/status'>← Status</a></p>")


@app.post("/unsubscribe")
def admin_unsubscribe(email: str = Form(...)):
    with db.connect() as conn:
        conn.execute("DELETE FROM subscribers WHERE email=?", (email.lower(),))
        conn.execute("DELETE FROM pending_subscribers WHERE email=?", (email.lower(),))
        conn.execute("INSERT INTO inbox_log(at, sender, action) VALUES (?,?,?)", (db.now_utc(), email.lower(), "borttagen manuellt"))
    return RedirectResponse("/status", status_code=303)


@app.post("/inbox-check")
def inbox_check():
    threading.Thread(target=inbox.check, daemon=True).start()
    return RedirectResponse("/status", status_code=303)


@app.get("/health")
def health():
    """Maskinläsbar status för vakten (app/watchdog.py)."""
    with db.connect() as conn:
        last = conn.execute("SELECT id, started_at, finished_at, status FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    return {
        "version": config.VERSION,
        "timezone": config.TZ,
        "run_times": [f"{h:02d}:{m:02d}" for h, m in config.RUN_TIMES],
        "scheduler_running": scheduler.running,
        "running": pipeline.is_running(),
        "last_run": dict(last) if last else None,
    }


def _balance_section(b, daily):
    """Beräknat saldo på Claude-kontot och ett formulär för att ange saldot efter påfyllning."""
    out = ["<h2>Saldo</h2>"]
    if b:
        left = cost.money(b["left"])
        cls = "err" if config.CREDIT_ALERT_USD > 0 and b["left"] < config.CREDIT_ALERT_USD else "ok"
        days = f" Räcker ungefär <b>{max(b['left'], 0) / daily:.0f} dagar</b> till." if daily else ""
        unknown = f" {b['unknown']} körningar har okänd kostnad och är inte avdragna." if b["unknown"] else ""
        out.append(
            f"<p>Beräknat saldo: <b class='{cls}'>{left}</b>.{days}</p>"
            f"<p class='meta'>Angivet {cost.money(b['amount'])} den {_fmt_short(b['set_at'])}, "
            f"därefter {cost.money(b['spent'])} i kostnad.{unknown}</p>"
        )
    else:
        out.append("<p class='meta'>Inget saldo angivet. Skriv in saldot som Claude Console visar.</p>")
    alert = cost.money(config.CREDIT_ALERT_USD) if config.CREDIT_ALERT_USD > 0 else "av"
    out.append(
        "<form method='post' action='/saldo' class='meta'>Saldo i Console nu (USD): "
        "<input name='amount' size='8' placeholder='18.57'> <button class='btn'>Spara</button></form>"
        f"<p class='meta'>Saldolarm under {html.escape(alert)} (<code>CREDIT_ALERT_USD</code>). Saldot är en uppskattning "
        "från listpris och räknar bara den här appen: kontrollera det faktiska beloppet i Console och ange det igen "
        "efter varje påfyllning.</p>"
    )
    return out


@app.post("/saldo")
def set_balance(amount: str = Form(...)):
    try:
        value = cost.parse_amount(amount)
    except ValueError:
        page = _page("Fel – Nyheter", f"<p>Ogiltigt belopp: {html.escape(amount)}</p>"
                                      "<p><a href='/status'>← Tillbaka</a></p>")
        page.status_code = 400
        return page
    with db.connect() as conn:
        cost.set_balance(conn, value)
    return RedirectResponse("/status", status_code=303)


def _cost_section(runs, now=None, questions=()):
    """Kostnad: denna månad med prognos, snitt per körning och en tabell per månad (senaste 12)."""
    now = now or dt.datetime.now(TZ)
    months = {}
    recent = []
    for r in runs:
        t = _local(r["started_at"])
        m = months.setdefault((t.year, t.month), {"runs": 0, "in": 0, "out": 0, "cost": 0.0, "unknown": 0})
        m["runs"] += 1
        m["in"] += r["input_tokens"] or 0
        m["out"] += r["output_tokens"] or 0
        if r["cost_usd"] is None:
            m["unknown"] += 1
        else:
            m["cost"] += r["cost_usd"]
            if (now - t).days < 30:
                recent.append(r["cost_usd"])
    for q in questions:
        t = _local(q["at"])
        m = months.setdefault((t.year, t.month), {"runs": 0, "in": 0, "out": 0, "cost": 0.0, "unknown": 0})
        m["cost"] += q["cost_usd"]
        m["questions"] = m.get("questions", 0) + 1
    this = months.get((now.year, now.month))
    prev_key = (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
    prev = months.get(prev_key)

    def total(m):
        if not m:
            return cost.money(0)
        if m["unknown"] == m["runs"]:
            return "okänd"
        text = cost.money(m["cost"])
        return f"minst {text}" if m["unknown"] else text

    lines = [f"Denna månad: <b>{total(this)}</b>"]
    if this and this["cost"] and not this["unknown"]:
        days_in_month = ((now.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)).day
        elapsed = (now - now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)).total_seconds() / 86400
        if elapsed >= 1:
            lines.append(f"prognos för hela månaden {cost.money(this['cost'] / elapsed * days_in_month)}")
    lines.append(f"förra månaden {total(prev)}")
    if recent:
        lines.append(f"snitt per körning {cost.money(sum(recent) / len(recent))} (senaste 30 dagarna)")
    alert = cost.money(config.COST_ALERT_USD) + " per månad" if config.COST_ALERT_USD > 0 else "av"
    out = [
        "<h2>Kostnad</h2>",
        f"<p>{' · '.join(lines)}.</p>",
        f"<p class='meta'>Kostnadslarm: {html.escape(alert)} (<code>COST_ALERT_USD</code>). Räknat från tokens och "
        "listpris per modell (se Inställningar). Körningar före version 28 saknar kostnad.</p>",
        "<details><summary class='meta'>Per månad</summary><table><tr><th>Månad</th><th>Körningar</th>"
        "<th>Tokens in/ut</th><th>Frågor</th><th>Kostnad</th></tr>",
    ]
    for (y, mo), m in sorted(months.items(), reverse=True)[:12]:
        out.append(f"<tr><td>{y}-{mo:02d}</td><td>{m['runs']}</td><td>{m['in']:,} / {m['out']:,}".replace(",", " ")
                   + f"</td><td>{m.get('questions', 0)}</td><td>{total(m)}</td></tr>")
    out.append("</table></details>")
    return out


@app.get("/status", response_class=HTMLResponse)
def status():
    with db.connect() as conn:
        runs = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 20").fetchall()
        feeds = conn.execute("SELECT * FROM feed_status ORDER BY ok, source").fetchall()
        all_runs = conn.execute(
            "SELECT started_at, input_tokens, output_tokens, cost_usd FROM runs WHERE started_at IS NOT NULL"
        ).fetchall()
        questions = conn.execute("SELECT at, cost_usd FROM questions WHERE cost_usd IS NOT NULL").fetchall()
        credit = cost.balance(conn)
        daily = cost.per_day(conn)

    out = [
        "<header><h1>Status</h1><nav><a href='/'>← Nyheter</a><a href='/kallor'>Källor</a><a href='/installningar'>Inställningar</a></nav></header>",
        f"<p class='meta'>Appversion: <b>{html.escape(config.VERSION)}</b></p>",
        f"<p class='meta'>Gruppering: {html.escape(config.CLUSTER_MODEL)} · Skrivande: {html.escape(config.WRITE_MODEL)}</p>",
        f"<p class='meta'>Fasta mottagare: {html.escape(config.MAIL_TO) if mailer.enabled() and config.MAIL_TO else 'inga'} "
        "<form method='post' action='/mail-test' style='display:inline'><button class='btn'>Skicka testmejl</button></form></p>",
    ]
    out += _balance_section(credit, daily)
    out += _cost_section(all_runs, questions=questions)
    out.append("<h2>Körningar</h2><table><tr><th>Start</th><th>Status</th><th>Info</th><th>Tokens in/ut</th><th>Kostnad</th></tr>")
    for r in runs:
        cls = "ok" if r["status"] == "ok" else ("err" if r["status"] == "error" else "")
        out.append(
            f"<tr><td>{_fmt_short(r['started_at'])}</td><td class='{cls}'>{html.escape(r['status'] or '')}</td>"
            f"<td>{html.escape(r['message'] or '')}</td><td>{r['input_tokens']} / {r['output_tokens']}</td>"
            f"<td>{cost.money(r['cost_usd'])}</td></tr>"
        )
    out.append("</table>")
    last = next((r for r in runs if r["debug"]), None)
    if last:
        out.append(
            f"<details style='margin-top:12px'><summary class='meta'>Claudes grupperingssvar ({_fmt_short(last['started_at'])})</summary>"
            f"<pre style='white-space:pre-wrap;font-size:13px'>{html.escape(last['debug'])}</pre></details>"
        )
    if inbox.enabled():
        with db.connect() as conn:
            subs = conn.execute("SELECT * FROM subscribers ORDER BY subscribed_at").fetchall()
            pending = conn.execute("SELECT * FROM pending_subscribers ORDER BY requested_at").fetchall()
            logs = conn.execute("SELECT * FROM inbox_log ORDER BY id DESC LIMIT 15").fetchall()
        out.append(
            f"<h2>Prenumeranter ({len(subs)})</h2>"
            f"<p class='meta'>Brevlådan: {html.escape(inbox.last_status['text'])}"
            f"{' (' + _fmt_short(inbox.last_status['at']) + ')' if inbox.last_status['at'] else ''} "
            "<form method='post' action='/inbox-check' style='display:inline'><button class='btn'>Kontrollera nu</button></form></p>"
            "<table><tr><th>Adress</th><th>Sedan</th><th>Sektioner</th><th></th></tr>"
        )
        for sub in subs:
            out.append(
                f"<tr><td>{html.escape(sub['email'])}</td><td>{_fmt_short(sub['subscribed_at'])}</td>"
                f"<td>{html.escape(', '.join(inbox.sections_of(sub['sections'])) if sub['sections'] else 'alla')}</td>"
                f"<td><form method='post' action='/unsubscribe' style='margin:0'>"
                f"<input type='hidden' name='email' value='{html.escape(sub['email'])}'>"
                f"<button class='btn'>Ta bort</button></form></td></tr>"
            )
        out.append("</table>")
        if pending:
            out.append(
                f"<details style='margin-top:8px'><summary class='meta'>Väntar på bekräftelse ({len(pending)})</summary>"
                "<table><tr><th>Adress</th><th>Bekräftelse skickad</th></tr>"
            )
            for p in pending:
                out.append(f"<tr><td>{html.escape(p['email'])}</td><td>{_fmt_short(p['requested_at'])}</td></tr>")
            out.append(f"</table><p class='meta'>Obekräftade tas bort efter {config.CONFIRM_DAYS} dagar.</p></details>")
        if logs:
            out.append("<details style='margin-top:8px'><summary class='meta'>Senaste händelser i brevlådan</summary><table>")
            for l in logs:
                out.append(f"<tr><td>{_fmt_short(l['at'])}</td><td>{html.escape(l['sender'] or '')}</td><td>{html.escape(l['action'] or '')}</td></tr>")
            out.append("</table></details>")
    out.append("<h2>Flöden</h2><table><tr><th>Källa</th><th>Status</th><th>Artiklar</th><th>Kontrollerad</th></tr>")
    for f in feeds:
        st = "<span class='ok'>OK</span>" if f["ok"] else f"<span class='err'>Fel: {html.escape(f['error'] or '')}</span>"
        out.append(
            f"<tr><td><a href='{html.escape(f['url'])}' target='_blank'>{html.escape(f['source'])}</a></td>"
            f"<td>{st}</td><td>{f['items']}</td><td>{_fmt_short(f['last_checked'])}</td></tr>"
        )
    out.append("</table>")
    return _page("Status – Nyheter", "".join(out))


def _days(n):
    """730 -> '730 dagar (2 år)', 0 eller lägre -> 'för alltid'."""
    if n <= 0:
        return "för alltid"
    if n % 365 == 0:
        years = n // 365
        return f"{n} dagar ({years} år)"
    return f"{n} dagar"


def _price(p):
    text = f"${p[0]:g} / ${p[1]:g}"
    if len(p) == 5:
        text += f" (över {p[2]:,} tokens in: ${p[3]:g} / ${p[4]:g})".replace(",", " ")
    return text


def _secret(name):
    return "<span class='ok'>satt</span>" if os.getenv(name) else "<span class='err'>saknas</span>"


def _settings():
    """(grupp, [(namn, värde som HTML, beskrivning)]). Hemligheter visas bara som satt/saknas."""
    times = ", ".join(f"{h:02d}:{m:02d}" for h, m in config.RUN_TIMES)
    e = html.escape
    return [
        ("Lagring", [
            ("KEEP_STORIES_DAYS", e(_days(config.KEEP_STORIES_DAYS)), "Så länge sparas körningar och utskickade nyheter. 0 eller -1 = för alltid."),
            ("KEEP_ARTICLES_DAYS", e(_days(config.KEEP_ARTICLES_DAYS)), "Så länge sparas hämtade RSS-artiklar (råmaterialet)."),
        ]),
        ("Körningar och urval", [
            ("RUN_TIMES", e(times), "Klockslag för körning och utskick."),
            ("HOURS_BACK", f"{config.HOURS_BACK} timmar", "Så långt bakåt artiklar räknas vid en körning."),
            ("MAX_STORIES", str(config.MAX_STORIES), "Högst så många nyheter per utskick."),
            ("MAX_ARTICLES", str(config.MAX_ARTICLES), "Högst så många artiklar, de nyaste, skickas till grupperingen."),
            ("MAX_ARTICLES_PER_STORY", str(config.MAX_ARTICLES_PER_STORY), "Så många artiklar läses i sin helhet per nyhet."),
            ("CLUSTER_MODEL", e(config.CLUSTER_MODEL), "Modell för gruppering och urval."),
            ("WRITE_MODEL", e(config.WRITE_MODEL), "Modell för att skriva nyheterna."),
            ("ANTHROPIC_API_KEY", _secret("ANTHROPIC_API_KEY"), "API-nyckeln."),
            ("FEED_ALERT_PERCENT", f"{config.FEED_ALERT_PERCENT} %", "Larm när minst så stor andel av flödena ger fel."),
        ]),
        ("Kostnad", [
            ("COST_ALERT_USD", e(cost.money(config.COST_ALERT_USD) if config.COST_ALERT_USD > 0 else "– (av)"),
             "Larm till MAIL_TO när månadens kostnad når så här mycket. Högst ett larm per månad."),
            ("CREDIT_ALERT_USD", e(cost.money(config.CREDIT_ALERT_USD) if config.CREDIT_ALERT_USD > 0 else "– (av)"),
             "Larm när det beräknade saldot (anges på Status) är under så här mycket. Ett larm per angivet saldo."),
            ("USD_SEK", e(str(config.USD_SEK) if config.USD_SEK > 0 else "– (bara dollar)"), "Växelkurs för att också visa kronor."),
            ("MODEL_PRICES", e(config.MODEL_PRICES or "– (inbyggda)"), "Egna priser, modell=in/ut i USD per miljon tokens."),
        ] + [(f"Pris {m}", e(_price(p)), "USD per miljon tokens in / ut.") for m, p in cost.prices().items()
             if m in (config.CLUSTER_MODEL, config.WRITE_MODEL)]),
        ("Mejl", [
            ("SMTP_HOST", e(config.SMTP_HOST or "– (mejl avstängt)"), "Server för utskick."),
            ("SMTP_PORT / SMTP_SECURITY", e(f"{config.SMTP_PORT} / {config.SMTP_SECURITY}"), ""),
            ("SMTP_USER", e(config.SMTP_USER or "–"), ""),
            ("SMTP_PASSWORD", _secret("SMTP_PASSWORD"), ""),
            ("MAIL_FROM", e(config.MAIL_FROM or "–"), "Avsändare."),
            ("MAIL_TO", e(config.MAIL_TO or "–"), "Fasta mottagare. Får alltid utskicket och alla larm."),
            ("APP_URL", e(config.APP_URL or "–"), "Länk till appen i mejlen."),
        ]),
        ("Prenumeration", [
            ("POP3_HOST", e(config.POP3_HOST or "– (prenumeration avstängd)"), "Brevlådan som läses för subscribe, unsubscribe, sektionsval och frågor."),
            ("POP3_PORT / POP3_SECURITY", e(f"{config.POP3_PORT} / {config.POP3_SECURITY}"), ""),
            ("POP3_CHECK_MINUTES", f"{config.POP3_CHECK_MINUTES} minuter", "Så ofta brevlådan läses."),
            ("MAX_SUBSCRIBERS", str(config.MAX_SUBSCRIBERS), "Högst så många prenumeranter."),
            ("ASK_PER_USER_DAY", str(config.ASK_PER_USER_DAY), "Frågor per prenumerant och dygn (\"fråga: ...\"). MAIL_TO har ingen gräns."),
            ("ASK_MAX_PER_DAY", str(config.ASK_MAX_PER_DAY), "Frågor per dygn från alla prenumeranter tillsammans."),
            ("ASK_MAX_STORIES", str(config.ASK_MAX_STORIES), "Så många nyheter får Claude läsa för att besvara en fråga."),
            ("CONFIRM_DAYS", e(_days(config.CONFIRM_DAYS)), "Så länge en bekräftelsekod gäller."),
            ("MAX_PENDING", str(config.MAX_PENDING), "Högst så många obekräftade prenumerationer samtidigt."),
        ]),
    ]


@app.get("/installningar", response_class=HTMLResponse)
def settings_page():
    with db.connect() as conn:
        oldest = conn.execute("SELECT MIN(started_at) FROM runs WHERE status='ok'").fetchone()[0]
        stories = conn.execute("SELECT COUNT(*) FROM stories").fetchone()[0]
        articles = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    try:
        size = f"{os.path.getsize(config.DB_PATH) / 1_000_000:.1f} MB"
    except OSError:
        size = "okänd"
    out = [
        "<header><h1>Inställningar</h1><nav><a href='/'>← Nyheter</a><a href='/status'>Status</a><a href='/kallor'>Källor</a></nav></header>",
        f"<p class='meta'>Appversion {html.escape(config.VERSION)}. Inställningarna ändras i <code>.env</code> "
        "på servern och gäller efter att containern startats om.</p>",
        "<article><h3>Så länge sparas data</h3>"
        f"<p>Utskickade nyheter sparas <b>{html.escape(_days(config.KEEP_STORIES_DAYS))}</b>, "
        f"hämtade RSS-artiklar <b>{html.escape(_days(config.KEEP_ARTICLES_DAYS))}</b>.</p>"
        f"<p class='meta'>Just nu: {stories} nyheter (äldsta från {_fmt_short(oldest) or '–'}), "
        f"{articles} RSS-artiklar. Databasen är {size}.</p></article>",
    ]
    for group, rows in _settings():
        out.append(f"<h2>{html.escape(group)}</h2><table>")
        for name, value, desc in rows:
            out.append(f"<tr><td><code>{html.escape(name)}</code></td><td>{value}</td>"
                       f"<td class='meta'>{html.escape(desc)}</td></tr>")
        out.append("</table>")
    out.append("<p class='meta' style='margin-top:24px'>Vaktens och säkerhetskopians inställningar (<code>WATCH_*</code>, "
               "<code>BACKUP_*</code>) gäller maskinen där vakten körs och visas inte här.</p>")
    return _page("Inställningar – Nyheter", "".join(out))


PERIODS = [(7, "7 dagar"), (30, "30 dagar"), (90, "90 dagar"), (365, "1 år"), (0, "allt")]
SKIPPED = re.compile(r"(\d+) händelser hoppades över \(bara rubriker\)")


def source_stats(days):
    """Statistik per källa: hur ofta källan finns bland nyheternas källor under perioden,
    och hur stor del av de hämtade artiklarna (som sparas KEEP_ARTICLES_DAYS dagar) som kom med."""
    since = None
    if days > 0:
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat(timespec="seconds")
    with db.connect() as conn:
        where = " WHERE r.started_at >= ?" if since else ""
        stories = conn.execute(
            "SELECT s.sources, r.started_at FROM stories s JOIN runs r ON r.id = s.run_id" + where,
            (since,) if since else (),
        ).fetchall()
        all_urls = set()
        for row in conn.execute("SELECT sources FROM stories"):
            all_urls.update(x.get("url") for x in json.loads(row["sources"] or "[]"))
        articles = conn.execute("SELECT source, url FROM articles").fetchall()
        status = {}
        for f in conn.execute("SELECT source, ok FROM feed_status"):
            status[f["source"]] = status.get(f["source"], True) and bool(f["ok"])
        messages = conn.execute(
            "SELECT message FROM runs r" + where, (since,) if since else ()
        ).fetchall()

    stats = {}
    try:
        feeds = config.load_feeds()
    except OSError:
        feeds = []
    for source, region, url in feeds:
        st = stats.setdefault(source, {"source": source, "region": region, "stories": 0, "last": None,
                                       "fetched": 0, "used": 0, "in_feeds": True, "title_only": False})
        st["title_only"] = st["title_only"] or title_only(url)
        st["ok"] = status.get(source)

    def entry(source):
        return stats.setdefault(source, {"source": source, "region": "–", "stories": 0, "last": None, "fetched": 0,
                                         "used": 0, "in_feeds": False, "title_only": False, "ok": None})

    for row in stories:
        for name in {x.get("source") for x in json.loads(row["sources"] or "[]")}:
            st = entry(name)
            st["stories"] += 1
            st["last"] = max(st["last"] or "", row["started_at"])
    for a in articles:
        st = entry(a["source"])
        st["fetched"] += 1
        st["used"] += a["url"] in all_urls
    skipped = sum(int(m) for r in messages for m in SKIPPED.findall(r["message"] or ""))
    rows = sorted(stats.values(), key=lambda st: (-st["stories"], st["source"].lower()))
    return rows, len(stories), skipped


@app.get("/kallor", response_class=HTMLResponse)
def sources_page(dagar: int = 30):
    rows, total, skipped = source_stats(dagar)
    e = html.escape
    periods = " · ".join(
        f"<b>{label}</b>" if d == dagar else f"<a href='/kallor?dagar={d}'>{label}</a>" for d, label in PERIODS
    )
    period = next((label for d, label in PERIODS if d == dagar), f"{dagar} dagar")
    never = [r["source"] for r in rows if r["stories"] == 0 and r["in_feeds"]]
    out = [
        "<header><h1>Källor</h1><nav><a href='/'>← Nyheter</a><a href='/status'>Status</a>"
        "<a href='/installningar'>Inställningar</a></nav></header>",
        f"<p class='meta'>Period: {periods}</p>",
        f"<p>{total} nyheter under perioden ({e(period)}). <b>Nyheter</b> är hur många av dem som källan "
        "fanns med i. <b>Hämtade</b> och <b>Kom med</b> gäller artiklarna som finns sparade just nu "
        f"(de senaste {config.KEEP_ARTICLES_DAYS} dagarna), oavsett period.</p>",
    ]
    if never:
        out.append(f"<p class='meta'>Inte med i någon nyhet under perioden: {e(', '.join(never))}.</p>")
    if skipped:
        out.append(f"<p class='meta'>{skipped} händelser hoppades över under perioden eftersom de bara hade "
                   "källor med enbart rubriker.</p>")
    out.append("<table><tr><th>Källa</th><th>Region</th><th>Nyheter</th><th>Andel</th><th>Senast med</th>"
               "<th>Hämtade</th><th>Kom med</th><th>Flöde</th></tr>")
    for r in rows:
        name = e(r["source"])
        if r["title_only"]:
            name += " <span class='meta'>(bara rubrik)</span>"
        if not r["in_feeds"]:
            name += " <span class='meta'>(inte längre i feeds.txt)</span>"
        share = f"{100 * r['stories'] / total:.0f} %" if total else "–"
        hit = f"{r['used']} ({100 * r['used'] / r['fetched']:.0f} %)" if r["fetched"] else "–"
        flow = {True: "<span class='ok'>OK</span>", False: "<span class='err'>Fel</span>"}.get(r["ok"], "–")
        cls = " class='meta'" if r["stories"] == 0 else ""
        out.append(f"<tr{cls}><td>{name}</td><td>{e(r['region'])}</td><td>{r['stories']}</td><td>{share}</td>"
                   f"<td>{_fmt_short(r['last']) if r['last'] else '–'}</td><td>{r['fetched']}</td>"
                   f"<td>{hit}</td><td>{flow}</td></tr>")
    out.append("</table>")
    return _page("Källor – Nyheter", "".join(out))
