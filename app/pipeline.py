import datetime as dt
import json
import logging
import re
import threading
from zoneinfo import ZoneInfo

import anthropic

from . import config, cost, db
from . import mailer
from .fetch import article_body, fetch_feeds, title_only

log = logging.getLogger("nyhetsapp.pipeline")
_lock = threading.Lock()

CLUSTER_SYSTEM = (
    "Du är nyhetsredaktör för en privat svensk nyhetssammanfattning. Du får en lista med "
    "artiklar från svenska och internationella medier från de senaste timmarna."
)

CLUSTER_PROMPT = """Gruppera artiklar som handlar om SAMMA händelse och välj ut de {n} viktigaste händelserna (färre bara om det verkligen inte finns {n} relevanta händelser).

Riktlinjer:
- Prioritera betydelse för en svensk läsare och hur många olika källor som rapporterar.
- Ta med Sverige, Europa och Världen om det finns viktiga nyheter där; Ekonomi vid stora ekonominyheter.
- Hoppa över sport, nöje, väder och småhändelser om de inte är av mycket stor betydelse.
- Viktiga svenska nyheter får tas med även om bara svenska källor rapporterar.
- Varje händelse: 1–8 artikel-id, och bara artiklar som verkligen handlar om just den händelsen.
- Artiklar märkta [bara rubrik] saknar text. Räkna dem som extra källor, men varje händelse måste också ha minst en artikel utan den märkningen.

En händelse = en specifik sak som hänt (t.ex. "Regeringen presenterar ny migrationslag" eller "Jordbävning i Japan"), INTE ett helt ämnesområde eller land. Flera händelser kan ha samma sektion.

Svara ENDAST med {n} rader, en per händelse, viktigast först, i formatet
Sektion | kort beskrivning av händelsen | id, id, id
där Sektion är Sverige, Europa, Världen eller Ekonomi. Ingen numrering, ingen annan text. Exempel:
Europa | EU-toppmöte enas om nytt Ukrainastöd | 12, 45, 101
Sverige | Riksbanken lämnar räntan oförändrad | 7, 33
Europa | Regeringskris i Frankrike | 88, 90, 140
Världen | Vapenvila i Gaza bryts | 201, 204, 230, 260
{previous}
Artiklar (id | källa (region) | rubrik — ingress):
{articles}"""

WRITE_SYSTEM = (
    "Du skriver nyhetstexter på svenska för en privat nyhetssammanfattning. Skriv alltid med "
    "egna ord i saklig ton. Återge aldrig källornas meningar ordagrant och spekulera inte."
)

WRITE_PROMPT = """Skriv en nyhet på svenska om händelsen som artiklarna nedan beskriver.

Krav:
- Rubrik: kort svensk rubrik (högst ca 10 ord).
- Text: 3–5 meningar, högst ca 90 ord. Det viktigaste först, sedan bakgrund. Ett stycke räcker oftast.
- Skriv flytande och utan upprepningar. Skriv INTE "Enligt X" i varje mening; källorna listas separat under nyheten.
- Nämn en källa vid namn bara när det verkligen behövs: när källorna motsäger varandra, eller när en viktig eller osäker uppgift bara kommer från en källa. Högst en eller två gånger per text.
- Hitta inte på något som inte står i artiklarna.
- En artikel där det står "(bara rubriken finns)" får bara användas för det rubriken säger.
{update}
Svara ENDAST i exakt detta format, utan annan text:
RUBRIK: <rubriken>
TEXT:
<texten>

{articles}"""

PREVIOUS_BLOCK = """
Läsarna har redan fått förra sammanfattningen. Den innehöll dessa händelser (nr | sektion | rubrik):
{items}

Undvik upprepningar:
- Ta INTE med en händelse från listan ovan om inget väsentligt nytt har hänt sedan dess, även om många källor fortfarande skriver om den. Välj hellre andra händelser.
- Har det hänt något väsentligt nytt (till exempel ett beslut, ett utfall eller en tydlig vändning) får händelsen tas med. Börja då beskrivningen med "(uppdatering av N)", där N är numret i listan ovan. Exempel:
Europa | (uppdatering av 3) EU-ländernas regeringschefer godkänner Ukrainastödet | 12, 45
"""

UPDATE_BLOCK = """
Det här är en UPPDATERING. Läsarna har redan fått följande nyhet om händelsen:
Rubrik: {headline}
Text: {body}

- Börja med det som är nytt sedan dess. Rubriken ska beskriva det nya.
- Upprepa inte det läsarna redan vet; högst en kort mening bakgrund.
"""


def _client():
    return anthropic.Anthropic()  # läser ANTHROPIC_API_KEY från miljön


def _error_info(ex):
    """Feltyp och felkod från API:ts felsvar (fungerar även med äldre SDK-versioner)."""
    err = (getattr(ex, "body", None) or {})
    if isinstance(err, dict):
        err = err.get("error", err)
    else:
        err = {}
    etype = getattr(ex, "type", None) or err.get("type")
    code = getattr(ex, "error_code", None) or (err.get("details") or {}).get("error_code")
    return etype, code


def billing_problem(ex):
    """Returnerar en förklaring om felet beror på slut på krediter eller nådd utgiftsgräns, annars None.

    Känns igen på statuskod, feltyp och felkod, aldrig på feltexten (den kan ändras).
    """
    if not isinstance(ex, anthropic.APIStatusError):
        return None
    etype, code = _error_info(ex)
    if code == "enforced_spend_limit_reached":
        return "Månadsgränsen för utgifter i Claude Console är nådd."
    if ex.status_code == 402 or etype == "billing_error":
        return "Krediterna på Claude-kontot är slut (eller så finns ett betalningsproblem)."
    return None


def _billing_alert(conn, run_id, reason, ex):
    """Mejlar MAIL_TO en gång per avbrott: inget nytt larm om förra körningen också stoppades av detta."""
    conn.execute("UPDATE runs SET billing_error=1 WHERE id=?", (run_id,))
    conn.commit()
    prev = conn.execute(
        "SELECT billing_error FROM runs WHERE id < ? AND status != 'running' ORDER BY id DESC LIMIT 1", (run_id,)
    ).fetchone()
    if prev and prev["billing_error"]:
        return "larm redan skickat"
    to = mailer.fixed_recipients()
    if not (mailer.enabled() and to):
        return "inget larm skickat (mejl är inte konfigurerat)"
    text = (
        f"Nyhetsappen kunde inte köra: {reason}\n\n"
        f"Felet från API:t: {str(ex)[:300]}\n\n"
        "Fyll på krediter eller höj gränsen i Claude Console (Settings → Billing / Limits) "
        "och klicka sedan på Uppdatera nu i appen.\n\n"
        "Nästa larm skickas först efter att en körning har lyckats igen."
    )
    try:
        for addr in to:
            mailer.send_simple(addr, "Nyhetsappen: Claude-krediterna är slut", text)
        return f"larm mejlat till {', '.join(to)}"
    except Exception as mail_ex:  # noqa: BLE001
        log.exception("Larmmejlet kunde inte skickas")
        return f"larmmejlet kunde inte skickas: {mail_ex}"


def _run_cost(usage):
    """Körningens kostnad i USD, eller None om något anrop gick till en modell med okänt pris."""
    return None if usage["unknown"] else round(usage["cost"], 6)


def month_start_utc(now=None):
    """Början av innevarande månad (lokal tid) som UTC-sträng, för jämförelse med runs.started_at."""
    now = now or dt.datetime.now(ZoneInfo(config.TZ))
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def _cost_alert(conn, run_id):
    """Mejlar MAIL_TO när månadens kostnad når COST_ALERT_USD. Högst ett larm per månad."""
    if config.COST_ALERT_USD <= 0:
        return None
    since = month_start_utc()
    total = conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM runs WHERE started_at >= ?", (since,)).fetchone()[0]
    total += conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM questions WHERE at >= ?", (since,)).fetchone()[0]
    if total < config.COST_ALERT_USD:
        return None
    if conn.execute("SELECT 1 FROM runs WHERE started_at >= ? AND cost_alert=1", (since,)).fetchone():
        return None  # redan larmat den här månaden
    to = mailer.fixed_recipients()
    if not (mailer.enabled() and to):
        return "inget kostnadslarm skickat (mejl är inte konfigurerat)"
    text = (
        f"Nyhetsappens kostnad den här månaden är {cost.money(total)}, vilket är över gränsen "
        f"{cost.money(config.COST_ALERT_USD)} (COST_ALERT_USD).\n\n"
        "Kostnaden per körning och månad syns på appens Status-sida. Inget mer larm skickas den här månaden."
    )
    try:
        for addr in to:
            mailer.send_simple(addr, "Nyhetsappen: månadens kostnad är över gränsen", text)
    except Exception as mail_ex:  # noqa: BLE001
        log.exception("Kostnadslarmet kunde inte skickas")
        return f"kostnadslarmet kunde inte skickas: {mail_ex}"
    conn.execute("UPDATE runs SET cost_alert=1 WHERE id=?", (run_id,))
    conn.commit()
    return f"kostnadslarm mejlat till {', '.join(to)}"


def _credit_alert(conn):
    """Mejlar MAIL_TO när det beräknade saldot är under CREDIT_ALERT_USD. Ett larm per angivet saldo."""
    if config.CREDIT_ALERT_USD <= 0:
        return None
    b = cost.balance(conn)
    if not b or b["alerted"] or b["left"] >= config.CREDIT_ALERT_USD:
        return None
    to = mailer.fixed_recipients()
    if not (mailer.enabled() and to):
        return "inget saldolarm skickat (mejl är inte konfigurerat)"
    daily = cost.per_day(conn)
    days = f" Det räcker ungefär {b['left'] / daily:.0f} dagar till." if daily else ""
    text = (
        f"Det beräknade saldot på Claude-kontot är {cost.money(b['left'])}, under gränsen "
        f"{cost.money(config.CREDIT_ALERT_USD)} (CREDIT_ALERT_USD).{days}\n\n"
        "Fyll på i Claude Console (Settings → Billing) och ange sedan det nya saldot på appens Status-sida. "
        "Saldot är en uppskattning: kontrollera det faktiska beloppet i Console."
    )
    try:
        for addr in to:
            mailer.send_simple(addr, "Nyhetsappen: saldot på Claude-kontot börjar ta slut", text)
    except Exception as mail_ex:  # noqa: BLE001
        log.exception("Saldolarmet kunde inte skickas")
        return f"saldolarmet kunde inte skickas: {mail_ex}"
    conn.execute("UPDATE credit SET alerted=1 WHERE id=?", (b["id"],))
    conn.commit()
    return f"saldolarm mejlat till {', '.join(to)}"


def _health_problems(conn, run_id, error):
    """Problemen i körningen: {"error": text} om den misslyckades, {"feeds": text} om många flöden gav fel."""
    problems = {}
    if error:
        problems["error"] = f"Körningen misslyckades: {error}"
    run = conn.execute("SELECT started_at FROM runs WHERE id=?", (run_id,)).fetchone()
    # Bara flöden som kontrollerades i den här körningen räknas
    feeds = conn.execute(
        "SELECT source, ok, error FROM feed_status WHERE last_checked >= ? ORDER BY source", (run["started_at"],)
    ).fetchall()
    failed = [f for f in feeds if not f["ok"]]
    if feeds and failed and len(failed) * 100 >= len(feeds) * config.FEED_ALERT_PERCENT:
        lines = "\n".join(f"- {f['source']}: {(f['error'] or '')[:150]}" for f in failed)
        problems["feeds"] = f"{len(failed)} av {len(feeds)} flöden gav fel:\n{lines}"
    return problems


def _health_alert(conn, run_id, error):
    """Mejlar MAIL_TO när en körning misslyckas eller många flöden ger fel.

    Ett larm per problem och avbrott: inget nytt larm om förra körningen hade samma problem.
    Slut på krediter har ett eget larm (_billing_alert) och räknas inte här.
    """
    problems = _health_problems(conn, run_id, error)
    conn.execute("UPDATE runs SET health=? WHERE id=?", (",".join(sorted(problems)) or None, run_id))
    conn.commit()
    if not problems:
        return None
    prev = conn.execute(
        "SELECT health FROM runs WHERE id < ? AND status != 'running' ORDER BY id DESC LIMIT 1", (run_id,)
    ).fetchone()
    already = set((prev["health"] or "").split(",")) if prev else set()
    if all(k in already for k in problems):
        return "hälsolarm redan skickat"
    to = mailer.fixed_recipients()
    if not (mailer.enabled() and to):
        return "inget hälsolarm skickat (mejl är inte konfigurerat)"
    text = (
        "Hälsokontrollen i nyhetsappen hittade problem:\n\n"
        + "\n\n".join(problems[k] for k in sorted(problems))
        + "\n\nMer information finns på appens Status-sida.\n\n"
        "Nästa larm om samma problem skickas först efter en körning där problemet är borta."
    )
    try:
        for addr in to:
            mailer.send_simple(addr, "Nyhetsappen: problem vid körningen", text)
        return f"hälsolarm mejlat till {', '.join(to)}"
    except Exception as mail_ex:  # noqa: BLE001
        log.exception("Hälsolarmet kunde inte skickas")
        return f"hälsolarmet kunde inte skickas: {mail_ex}"


def _thinking_off(m):
    """Stänger av modellens förtänkande så att hela utrymmet går till själva svaret."""
    if "haiku" in m or "sonnet-5-0" in m or m.endswith("sonnet-5"):
        return {"thinking": {"type": "disabled"}}
    if "sonnet-5-5" in m:
        return {"thinking": {"type": "between_tools"}}
    return {}


def _ask(client, model, system, prompt, max_tokens, usage, think=False):
    msg = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": prompt}],
        extra_body={} if think else _thinking_off(model),
    )
    usage["in"] += msg.usage.input_tokens
    usage["out"] += msg.usage.output_tokens
    c = cost.cost(model, msg.usage.input_tokens, msg.usage.output_tokens)
    if c is None:
        usage["unknown"] = True  # okänt pris: kostnaden för körningen blir okänd
    else:
        usage["cost"] += c
    text = "".join(b.text for b in msg.content if b.type == "text")
    if not text.strip():
        raise RuntimeError(f"Tomt svar från modellen (stop_reason={msg.stop_reason})")
    return text


def _parse_json(text):
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    start = text.find("{")
    end = text.rfind("}")
    return json.loads(text[start : end + 1], strict=False)


UPDATE_RE = re.compile(r"\(?\s*uppdatering\s+av\s+(?:nr\.?\s*)?(\d+)\s*\)?", re.IGNORECASE)
LINE_RE = re.compile(
    r"^[\s\d.):*#|\-]*\**(Sverige|Europa|Världen|Varlden|Ekonomi)\b(.*)$",
    re.MULTILINE | re.IGNORECASE,
)
SECTION_NAMES = {"sverige": "Sverige", "europa": "Europa", "världen": "Världen", "varlden": "Världen", "ekonomi": "Ekonomi"}


def _parse_clusters(text):
    clusters = []
    for m in LINE_RE.finditer(text):
        rest = m.group(2)
        upd = UPDATE_RE.search(rest)
        if upd:
            rest = rest[: upd.start()] + rest[upd.end():]  # numret får inte tolkas som artikel-id
        id_part = rest.rsplit("|", 1)[-1] if "|" in rest else rest
        ids = []
        for x in re.findall(r"\b\d+\b", id_part):
            if int(x) not in ids:
                ids.append(int(x))
        if ids:
            clusters.append({
                "section": SECTION_NAMES[m.group(1).lower()],
                "article_ids": ids[:8],
                "update_of_rank": int(upd.group(1)) if upd else None,
            })
    return clusters


def _parse_story(text):
    m = re.search(r"RUBRIK:\s*(.+?)\s*\n\s*TEXT:\s*\n?(.*)", text, re.DOTALL)
    if not m:
        raise ValueError("oväntat format")
    rubrik = m.group(1).strip(" \t*#\"'“”„«»")
    body = m.group(2).strip()
    if not rubrik or len(body) < 40:
        raise ValueError("rubrik eller text saknas")
    return {"rubrik": rubrik, "text": body}


def _previous_stories(conn, run_id):
    """Nyheterna i den senaste lyckade körningen före run_id, som {rank: rad}."""
    prev = conn.execute(
        "SELECT id FROM runs WHERE id < ? AND status='ok' ORDER BY id DESC LIMIT 1", (run_id,)
    ).fetchone()
    if not prev:
        return {}
    rows = conn.execute("SELECT * FROM stories WHERE run_id=? ORDER BY rank", (prev["id"],)).fetchall()
    return {r["rank"]: r for r in rows}


def _previous_block(previous):
    if not previous:
        return ""
    items = "\n".join(f"{rank} | {r['section']} | {r['headline']}" for rank, r in previous.items())
    return PREVIOUS_BLOCK.format(items=items)


def _recent_articles(conn):
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=config.HOURS_BACK)).isoformat(timespec="seconds")
    rows = conn.execute(
        "SELECT * FROM articles WHERE published >= ? ORDER BY published DESC LIMIT ?", (cutoff, config.MAX_ARTICLES)
    ).fetchall()
    return {r["id"]: r for r in rows}


def send_run(conn, run_id, recipients=None):
    from .inbox import chosen_sections, recipients as all_recipients

    run = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    stories = conn.execute("SELECT * FROM stories WHERE run_id=? ORDER BY rank", (run_id,)).fetchall()
    to = recipients if recipients is not None else all_recipients(conn)
    if not to:
        return "inga mottagare"
    failed, skipped = mailer.send(run, stories, to, chosen_sections(conn))
    sent = len(to) - len(failed) - len(skipped)
    note = f", {len(skipped)} utan nyheter i sina sektioner" if skipped else ""
    if failed:
        return f"mejl till {sent} av {len(to)}{note} (fel: {', '.join(failed)})"
    return f"mejl skickat till {sent}{note}"


def is_running() -> bool:
    return _lock.locked()


def run_once():
    if not _lock.acquire(blocking=False):
        log.info("En körning pågår redan.")
        return
    conn = db.connect()
    usage = {"in": 0, "out": 0, "cost": 0.0, "unknown": False}
    run_id = conn.execute(
        "INSERT INTO runs(started_at, status) VALUES (?, 'running')", (db.now_utc(),)
    ).lastrowid
    conn.commit()
    health_error = None  # felet som hälsokontrollen ska larma om (inte kreditfel, de har eget larm)
    try:
        feeds = config.load_feeds()
        log.info("Hämtar %d flöden", len(feeds))
        fetch_feeds(conn, feeds, config.HOURS_BACK)

        articles = _recent_articles(conn)
        if len(articles) < 5:
            raise RuntimeError(f"För få artiklar hittades ({len(articles)}). Se Status-sidan.")

        client = _client()
        previous = _previous_stories(conn, run_id)
        listing = "\n".join(
            f"{a['id']} | {a['source']} ({a['region']}) | {a['title']} [bara rubrik]" if title_only(a["url"])
            else f"{a['id']} | {a['source']} ({a['region']}) | {a['title']} — {(a['summary'] or '')[:200]}"
            for a in articles.values()
        )
        cluster_text = _ask(client, config.CLUSTER_MODEL, CLUSTER_SYSTEM, CLUSTER_PROMPT.format(n=config.MAX_STORIES, previous=_previous_block(previous), articles=listing), 16000, usage, think=True)
        conn.execute("UPDATE runs SET debug=? WHERE id=?", (cluster_text[:8000], run_id))
        conn.commit()
        clusters = _parse_clusters(cluster_text)
        if not clusters:
            raise RuntimeError(f"Kunde inte tolka grupperingen. Svar: {cluster_text[:300]}")

        rank = 0
        headlines_only = 0
        first_error = None
        for c in clusters[: config.MAX_STORIES]:
            ids = [i for i in c.get("article_ids", []) if i in articles]
            if not ids:
                continue
            # Välj artiklar från olika källor i första hand
            chosen_ids, seen = [], set()
            for i in ids:
                if articles[i]["source"] not in seen:
                    chosen_ids.append(i)
                    seen.add(articles[i]["source"])
            for i in ids:
                if i not in chosen_ids:
                    chosen_ids.append(i)
            # Artiklar med bara rubrik sist, så att de med text kommer med
            chosen_ids.sort(key=lambda i: title_only(articles[i]["url"]))
            chosen = [articles[i] for i in chosen_ids[: config.MAX_ARTICLES_PER_STORY]]
            if all(title_only(a["url"]) for a in chosen):
                headlines_only += 1  # skulle skrivas enbart utifrån rubriker
                continue

            parts = []
            for n, a in enumerate(chosen, 1):
                body = article_body(conn, a) or "(bara rubriken finns)"
                parts.append(
                    f"--- Artikel {n}: {a['source']} ({a['region']})\nRubrik: {a['title']}\nText: {body}"
                )
            prev_story = previous.get(c.get("update_of_rank"))
            update = UPDATE_BLOCK.format(headline=prev_story["headline"], body=prev_story["body"]) if prev_story else ""
            raw = ""
            try:
                prompt = WRITE_PROMPT.format(update=update, articles="\n\n".join(parts))
                raw = _ask(client, config.WRITE_MODEL, WRITE_SYSTEM, prompt, 2500, usage)
                story = _parse_story(raw)
            except Exception as ex:  # noqa: BLE001
                if billing_problem(ex):
                    raise  # ingen idé att fortsätta med nästa nyhet
                log.warning("Kunde inte skriva nyhet: %s | svar: %s", ex, raw[:300])
                first_error = first_error or f"{ex} | svar: {raw[:200]}"
                continue

            section = c.get("section") if c.get("section") in config.SECTIONS else "Världen"
            sources = [{"source": articles[i]["source"], "url": articles[i]["url"], "title": articles[i]["title"]} for i in ids]
            rank += 1
            conn.execute(
                "INSERT INTO stories(run_id, rank, section, headline, body, sources, update_of, article_ids) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (run_id, rank, section, story.get("rubrik", "").strip(), story.get("text", "").strip(),
                 json.dumps(sources, ensure_ascii=False), prev_story["id"] if prev_story else None, json.dumps(ids)),
            )
            conn.commit()

        if rank == 0:
            raise RuntimeError(f"Inga nyheter kunde skrivas. Första felet: {first_error or 'bara rubriker'}")
        message = f"{rank} nyheter från {len(articles)} artiklar ({len(clusters)} händelser i grupperingen)"
        if headlines_only:
            message += f" · {headlines_only} händelser hoppades över (bara rubriker)"
        if len(articles) >= config.MAX_ARTICLES:
            message += f" · artikelgränsen ({config.MAX_ARTICLES}) nådd, äldre artiklar kom inte med"
        conn.execute(
            "UPDATE runs SET finished_at=?, status='ok', message=?, input_tokens=?, output_tokens=?, cost_usd=? WHERE id=?",
            (db.now_utc(), message, usage["in"], usage["out"], _run_cost(usage), run_id),
        )
        conn.commit()
        if mailer.enabled():
            try:
                message += " · " + send_run(conn, run_id)
            except Exception as ex:  # noqa: BLE001
                log.exception("Mejlet kunde inte skickas")
                message += f" · MEJLFEL: {ex}"[:300]
            conn.execute("UPDATE runs SET message=? WHERE id=?", (message, run_id))
        db.cleanup(conn)
    except Exception as ex:  # noqa: BLE001
        log.exception("Körningen misslyckades")
        message = str(ex)[:500]
        reason = billing_problem(ex)
        if reason:
            message = f"{reason} · {_billing_alert(conn, run_id, reason, ex)} · {message}"[:800]
        else:
            health_error = str(ex)[:300]
        conn.execute(
            "UPDATE runs SET finished_at=?, status='error', message=?, input_tokens=?, output_tokens=?, cost_usd=? WHERE id=?",
            (db.now_utc(), message, usage["in"], usage["out"], _run_cost(usage), run_id),
        )
    finally:
        try:
            note = _health_alert(conn, run_id, health_error)
            if note:
                conn.execute("UPDATE runs SET message = COALESCE(message, '') || ? WHERE id=?", (f" · {note}", run_id))
        except Exception:  # noqa: BLE001
            log.exception("Hälsokontrollen misslyckades")
        try:
            note = _credit_alert(conn)
            if note:
                conn.execute("UPDATE runs SET message = COALESCE(message, '') || ? WHERE id=?", (f" · {note}", run_id))
        except Exception:  # noqa: BLE001
            log.exception("Saldokontrollen misslyckades")
        try:
            note = _cost_alert(conn, run_id)
            if note:
                conn.execute("UPDATE runs SET message = COALESCE(message, '') || ? WHERE id=?", (f" · {note}", run_id))
        except Exception:  # noqa: BLE001
            log.exception("Kostnadskontrollen misslyckades")
        conn.commit()
        conn.close()
        _lock.release()
