"""Vakten: övervakar nyhetsappen utifrån och mejlar MAIL_TO om den slutar fungera.

Körs på en ANNAN maskin än appen (en vakt på samma NAS stannar samtidigt som appen):
    python -m app.watchdog

Var WATCH_INTERVAL_MINUTES:e minut läses WATCH_URL/health. Larm skickas när
- appen inte har svarat på WATCH_DOWN_MINUTES minuter (containern eller NAS:en har stannat),
- en schemalagd körning inte har startat WATCH_GRACE_MINUTES minuter efter utsatt tid,
- appens schemaläggare är stoppad.
Ett larm per problem och avbrott, och ett mejl när allt fungerar igen. Tillståndet sparas i
WATCH_STATE_FILE så att en omstart av vakten inte ger dubbla larm.
"""
import datetime as dt
import json
import logging
import os
import time
import urllib.request
from zoneinfo import ZoneInfo

from . import config, mailer

log = logging.getLogger("nyhetsapp.watchdog")


def fetch_health(url, timeout=20):
    """Returnerar (health, None) eller (None, felbeskrivning)."""
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8")), None
    except Exception as ex:  # noqa: BLE001
        return None, f"{type(ex).__name__}: {ex}"[:200]


def latest_due_run(run_times, tz, now, grace):
    """Den senaste schemalagda körningen som borde ha startat (utsatt tid + grace har passerats)."""
    local = now.astimezone(tz)
    due = []
    for days_back in (0, 1):
        day = (local - dt.timedelta(days=days_back)).date()
        for t in run_times:
            h, m = (int(x) for x in t.split(":"))
            at = dt.datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
            if at + grace <= now:
                due.append(at)
    return max(due) if due else None


def _fmt(t, tz):
    return t.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def evaluate(health, error, now, state):
    """Returnerar {problemnyckel: text} för det som är fel just nu. Uppdaterar state["down_since"]."""
    if health is None:
        since = dt.datetime.fromisoformat(state.setdefault("down_since", now.isoformat()))
        if now - since >= dt.timedelta(minutes=config.WATCH_DOWN_MINUTES):
            tz = ZoneInfo(config.TZ)
            return {"down": f"Nyhetsappen har inte svarat sedan {_fmt(since, tz)}. Senaste felet: {error}"}
        return {}
    state.pop("down_since", None)

    tz = ZoneInfo(health.get("timezone") or config.TZ)
    problems = {}
    if not health.get("scheduler_running", True):
        problems["scheduler"] = "Schemaläggaren i nyhetsappen är stoppad. Inga körningar kommer att starta."
    due = latest_due_run(health.get("run_times", []), tz, now, dt.timedelta(minutes=config.WATCH_GRACE_MINUTES))
    if due:
        last = health.get("last_run") or {}
        started = dt.datetime.fromisoformat(last["started_at"]) if last.get("started_at") else None
        if started is None or started < due - dt.timedelta(minutes=1):
            prev = f"Senaste körningen startade {_fmt(started, tz)}." if started else "Appen har aldrig gjort någon körning."
            problems["missed"] = f"Körningen {_fmt(due, tz)} har inte startat. {prev}"
    return problems


def _send(subject, text):
    to = mailer.fixed_recipients()
    if not (mailer.enabled() and to):
        log.error("Kan inte mejla (SMTP_HOST och MAIL_TO saknas): %s", subject)
        return False
    try:
        for addr in to:
            mailer.send_simple(addr, subject, text)
        return True
    except Exception:  # noqa: BLE001
        log.exception("Vaktens mejl kunde inte skickas")
        return False


def check_once(state, now=None, fetch=fetch_health):
    """En kontroll: läser /health, larmar om nya problem och meddelar när allt är bra igen."""
    now = now or dt.datetime.now(dt.timezone.utc)
    health, error = fetch(config.WATCH_URL)
    problems = evaluate(health, error, now, state)
    active = set(state.get("active", []))
    new = [k for k in problems if k not in active]
    if new:
        text = ("Vakten har hittat problem med nyhetsappen:\n\n"
                + "\n\n".join(f"- {problems[k]}" for k in sorted(problems))
                + f"\n\nAppen: {config.WATCH_URL}\n\n"
                "Du får ett nytt mejl när allt fungerar igen.")
        if _send("Nyhetsappen: vakten larmar", text):
            active |= set(new)
    elif active and not problems:
        text = ("Nyhetsappen fungerar igen: den svarar och körningarna startar som de ska.\n\n"
                f"Appen: {config.WATCH_URL}")
        if _send("Nyhetsappen: fungerar igen", text):
            active = set()
    state["active"] = sorted(active)
    state["last_check"] = now.isoformat()
    log.info("Kontroll: %s", ", ".join(sorted(problems)) or "allt OK")
    return problems


def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def main():  # pragma: no cover - oändlig loop, delarna testas var för sig
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not config.WATCH_URL:
        raise SystemExit("WATCH_URL saknas i .env")
    log.info("Vakten startar: %s var %d:e minut", config.WATCH_URL, config.WATCH_INTERVAL_MINUTES)
    while True:
        state = load_state(config.WATCH_STATE_FILE)
        try:
            check_once(state)
        except Exception:  # noqa: BLE001
            log.exception("Kontrollen misslyckades")
        save_state(config.WATCH_STATE_FILE, state)
        time.sleep(config.WATCH_INTERVAL_MINUTES * 60)


if __name__ == "__main__":  # pragma: no cover
    main()
