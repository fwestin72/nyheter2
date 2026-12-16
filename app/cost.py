"""Kostnad för API-anropen i dollar, räknad från tokens och modellens pris.

Priserna är Anthropics listpriser i USD per miljon tokens (december 2026). De kan ändras
eller kompletteras med MODEL_PRICES i .env, t.ex. "claude-haiku-5-5=0.10/0.50,claude-sonnet-5-5=2/10".
"""
import datetime as dt
import logging

from . import config

log = logging.getLogger("nyhetsapp.cost")

# modell: (in, ut) eller (in, ut, gräns, in över gränsen, ut över gränsen)
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50, 100_000, 0.50, 2.50),
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5": (5.00, 25.00),
}


def prices():
    """Inbyggda priser, med MODEL_PRICES ovanpå."""
    table = dict(PRICES)
    for part in (config.MODEL_PRICES or "").split(","):
        if not part.strip():
            continue
        try:
            model, rates = part.split("=")
            p_in, p_out = rates.split("/")
            table[model.strip()] = (float(p_in), float(p_out))
        except ValueError:
            log.warning("Ogiltigt pris i MODEL_PRICES: %s", part)
    return table


def cost(model, input_tokens, output_tokens):
    """Kostnaden i USD för ett anrop, eller None om modellens pris är okänt."""
    p = prices().get(model)
    if not p:
        return None
    p_in, p_out = p[0], p[1]
    if len(p) == 5 and input_tokens > p[2]:
        p_in, p_out = p[3], p[4]
    return (input_tokens * p_in + output_tokens * p_out) / 1_000_000


def set_balance(conn, amount, at=None):
    """Sparar saldot på Claude-kontot (det som står i Console just nu)."""
    conn.execute("INSERT INTO credit(set_at, amount_usd) VALUES (?, ?)",
                 (at or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), amount))
    conn.commit()


def balance(conn):
    """Beräknat saldo: senast angivna belopp minus kostnaden för körningarna efter det. None om inget angetts."""
    row = conn.execute("SELECT * FROM credit ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None
    spent = conn.execute(
        "SELECT COALESCE(SUM(cost_usd), 0) s, COUNT(*) - COUNT(cost_usd) u FROM runs WHERE started_at >= ?",
        (row["set_at"],),
    ).fetchone()
    asked = conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM questions WHERE at >= ?", (row["set_at"],)).fetchone()[0]
    total = spent["s"] + asked
    return {"id": row["id"], "set_at": row["set_at"], "amount": row["amount_usd"], "spent": total,
            "unknown": spent["u"], "left": row["amount_usd"] - total, "alerted": bool(row["alerted"])}


def per_day(conn, now=None):
    """Snittkostnad per dag: snitt per körning de senaste 30 dagarna gånger antalet körningar per dag."""
    now = now or dt.datetime.now(dt.timezone.utc)
    since = (now - dt.timedelta(days=30)).isoformat(timespec="seconds")
    avg = conn.execute("SELECT AVG(cost_usd) FROM runs WHERE cost_usd IS NOT NULL AND started_at >= ?",
                       (since,)).fetchone()[0]
    return avg * len(config.RUN_TIMES) if avg is not None else None


def parse_amount(text):
    """'18,57', '18.57' eller '$18.57' till 18.57. ValueError om det inte är ett belopp ≥ 0."""
    value = float(text.strip().lstrip("$").replace(" ", "").replace(",", "."))
    if not value >= 0 or value > 1_000_000:
        raise ValueError(text)
    return value


def money(usd):
    """'$1.23', med kronor efter om USD_SEK är satt."""
    if usd is None:
        return "–"
    text = f"${usd:.2f}"
    if config.USD_SEK > 0:
        text += f" ({usd * config.USD_SEK:.0f} kr)"
    return text
