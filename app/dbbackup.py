"""Säkerhetskopia av databasen till en annan maskin, t.ex. den som kör vakten.

Körs en gång per dygn (systemd-timer eller cron): python -m app.dbbackup

1. Hämtar en kopia via SSH. På appens maskin ska nyckeln vara låst till ett tvingat kommando
   som skriver en konsekvent kopia av databasen till stdout (sqlite3:s backup-funktion).
2. Kontrollerar kopian (PRAGMA integrity_check och att tabellen stories finns).
3. Sparar den komprimerad som BACKUP_DIR/nyheter-ÅÅÅÅ-MM-DD.db.gz.
4. Behåller de senaste BACKUP_KEEP_DAYS dagarna och den första kopian i var och en av
   de senaste BACKUP_KEEP_MONTHS månaderna.

Misslyckas något får MAIL_TO ett mejl. Behöver bara Pythons standardbibliotek.
"""
import datetime as dt
import gzip
import logging
import os
import re
import shutil
import subprocess
import sqlite3
import sys

from . import config
from .watchdog import _send

log = logging.getLogger("nyhetsapp.dbbackup")
NAME = re.compile(r"^nyheter-(\d{4}-\d{2}-\d{2})\.db\.gz$")


def fetch(target, key, timeout=600):
    """Hämtar databasen via SSH. Det tvingade kommandot på andra sidan bestämmer vad som körs."""
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30"]
    if key:
        cmd += ["-i", key]
    cmd += [target, "db-dump"]
    r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"ssh avslutades med {r.returncode}: {r.stderr.decode(errors='replace').strip()[:300]}")
    return r.stdout


def check(path):
    """Returnerar antalet nyheter i kopian, eller kastar ett fel om den är trasig."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError(f"integritetskontrollen misslyckades: {result}")
        return conn.execute("SELECT COUNT(*) FROM stories").fetchone()[0]
    finally:
        conn.close()


def save(data, folder, day):
    """Kontrollerar och sparar kopian. Returnerar (sökväg, antal nyheter)."""
    if not data:
        raise RuntimeError("tomt svar, ingen databas mottogs")
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, ".mottagen.db")
    with open(tmp, "wb") as f:
        f.write(data)
    try:
        stories = check(tmp)
        path = os.path.join(folder, f"nyheter-{day.isoformat()}.db.gz")
        with open(tmp, "rb") as src, gzip.open(path + ".tmp", "wb") as dst:
            dst.write(src.read())
        os.replace(path + ".tmp", path)
        return path, stories
    finally:
        os.remove(tmp)


def prune(folder, today, keep_days, keep_months):
    """Tar bort gamla kopior. Returnerar namnen på de borttagna."""
    days = {}
    for name in os.listdir(folder):
        m = NAME.match(name)
        if m:
            days[dt.date.fromisoformat(m.group(1))] = name
    keep = {d for d in days if (today - d).days < keep_days}
    first_of_month = {}
    for d in sorted(days):
        first_of_month.setdefault((d.year, d.month), d)
    keep.update(sorted(first_of_month.values())[-keep_months:] if keep_months > 0 else [])
    removed = []
    for d, name in sorted(days.items()):
        if d not in keep:
            os.remove(os.path.join(folder, name))
            removed.append(name)
    return removed


def check_space(folder, latest_size):
    """Mejlar MAIL_TO när disken har mindre än BACKUP_MIN_FREE_PERCENT ledigt. Returnerar True om det larmade."""
    usage = shutil.disk_usage(folder)
    free = 100 * usage.free / usage.total
    if free >= config.BACKUP_MIN_FREE_PERCENT:
        return False
    total = sum(os.path.getsize(os.path.join(folder, n)) for n in os.listdir(folder) if NAME.match(n))
    _send("Nyhetsappen: disken för säkerhetskopiorna börjar bli full",
          f"Bara {free:.0f} % ({usage.free / 1e9:.1f} GB) är ledigt på disken med säkerhetskopiorna i {folder}.\n\n"
          f"Kopiorna tar {total / 1e9:.1f} GB, den senaste {latest_size / 1e6:.0f} MB. Minska BACKUP_KEEP_DAYS "
          "eller BACKUP_KEEP_MONTHS, eller byt till ett större minneskort.")
    return True


def run(today=None, fetcher=fetch):
    """En säkerhetskopiering. Returnerar True om den lyckades."""
    today = today or dt.date.today()
    try:
        if not config.BACKUP_TARGET:
            raise RuntimeError("BACKUP_TARGET saknas")
        data = fetcher(config.BACKUP_TARGET, config.BACKUP_KEY)
        path, stories = save(data, config.BACKUP_DIR, today)
        removed = prune(config.BACKUP_DIR, today, config.BACKUP_KEEP_DAYS, config.BACKUP_KEEP_MONTHS)
        log.info("Sparade %s (%d nyheter, %.1f MB). Borttagna: %s", path, stories,
                 os.path.getsize(path) / 1e6, ", ".join(removed) or "inga")
        check_space(config.BACKUP_DIR, os.path.getsize(path))
        return True
    except Exception as ex:  # noqa: BLE001
        log.exception("Säkerhetskopian misslyckades")
        _send("Nyhetsappen: säkerhetskopian av databasen misslyckades",
              f"Säkerhetskopian {today.isoformat()} misslyckades:\n\n{ex}\n\n"
              f"Tidigare kopior finns kvar i {config.BACKUP_DIR}.")
        return False


def main():  # pragma: no cover - startpunkt
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(0 if run() else 1)


if __name__ == "__main__":  # pragma: no cover
    main()
