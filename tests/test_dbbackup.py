"""Säkerhetskopian av databasen till en annan maskin (dbbackup.py)."""
import datetime as dt
import gzip
import os
import sqlite3
import subprocess

import pytest

from app import config, dbbackup

DAY = dt.date(2026, 12, 17)


def make_db(path, stories=3):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE stories(id INTEGER PRIMARY KEY, headline TEXT)")
    conn.executemany("INSERT INTO stories(headline) VALUES (?)", [(f"N{i}",) for i in range(stories)])
    conn.commit()
    conn.close()
    with open(path, "rb") as f:
        return f.read()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BACKUP_TARGET", "admin@nas.invalid")
    monkeypatch.setattr(config, "BACKUP_KEY", "/nyckel")
    monkeypatch.setattr(config, "BACKUP_DIR", str(tmp_path / "backup"))
    monkeypatch.setattr(config, "BACKUP_KEEP_DAYS", 14)
    monkeypatch.setattr(config, "BACKUP_KEEP_MONTHS", 12)
    mails = []
    monkeypatch.setattr(dbbackup, "_send", lambda subject, text: mails.append((subject, text)) or True)
    return tmp_path, mails


def test_kopian_sparas_komprimerad_och_kontrollerad(setup):
    tmp, mails = setup
    data = make_db(tmp / "src.db", stories=5)
    assert dbbackup.run(DAY, fetcher=lambda target, key: data)
    path = tmp / "backup" / "nyheter-2026-12-17.db.gz"
    assert gzip.decompress(path.read_bytes()) == data
    assert os.listdir(tmp / "backup") == ["nyheter-2026-12-17.db.gz"]  # ingen kvarglömd temporär fil
    assert mails == []


def test_ssh_anropas_med_nyckel_och_mal(setup):
    def fetcher(target, key):
        assert (target, key) == ("admin@nas.invalid", "/nyckel")
        return make_db(setup[0] / "src.db")
    assert dbbackup.run(DAY, fetcher=fetcher)


@pytest.mark.parametrize("data, why", [
    (b"", "tomt svar"),
    (b"det har ar ingen databas" * 100, "not a database"),
])
def test_trasig_kopia_ger_larm_och_sparas_inte(setup, data, why):
    tmp, mails = setup
    assert not dbbackup.run(DAY, fetcher=lambda target, key: data)
    assert len(mails) == 1 and "misslyckades" in mails[0][0] and why in mails[0][1]
    assert not any(n.endswith(".gz") for n in os.listdir(tmp / "backup")) if (tmp / "backup").exists() else True


def test_databas_utan_stories_godkanns_inte(setup):
    tmp, mails = setup
    conn = sqlite3.connect(tmp / "x.db")
    conn.execute("CREATE TABLE annat(x)")
    conn.commit()
    conn.close()
    assert not dbbackup.run(DAY, fetcher=lambda t, k: (tmp / "x.db").read_bytes())
    assert "stories" in mails[0][1]


def test_integritetsfel_upptacks(tmp_path, monkeypatch):
    class Conn:
        def execute(self, sql):
            return type("C", (), {"fetchone": lambda self: ["*** in database main *** Page 3 is never used"]})()

        def close(self):
            pass
    monkeypatch.setattr(dbbackup.sqlite3, "connect", lambda *a, **kw: Conn())
    with pytest.raises(RuntimeError, match="integritetskontrollen"):
        dbbackup.check(str(tmp_path / "x.db"))


def test_saknat_mal_ger_larm(setup, monkeypatch):
    monkeypatch.setattr(config, "BACKUP_TARGET", "")
    assert not dbbackup.run(DAY, fetcher=lambda t, k: b"")
    assert "BACKUP_TARGET" in setup[1][0][1]


def test_gallring_behaller_dagar_och_manader(tmp_path):
    folder = tmp_path
    start = dt.date(2025, 1, 1)
    days = [start + dt.timedelta(days=i) for i in range(0, 720, 3)]
    for d in days:
        (folder / f"nyheter-{d.isoformat()}.db.gz").write_bytes(b"x")
    (folder / "annan-fil.txt").write_bytes(b"x")
    today = days[-1]
    dbbackup.prune(str(folder), today, keep_days=14, keep_months=12)
    kept = sorted(dt.date.fromisoformat(n[8:18]) for n in os.listdir(folder) if n.startswith("nyheter-"))
    recent = [d for d in kept if (today - d).days < 14]
    monthly = [d for d in kept if (today - d).days >= 14]
    assert recent == [d for d in days if (today - d).days < 14]
    assert len(monthly) <= 12 and all(d.day <= 3 for d in monthly)  # första kopian i månaden
    assert len({(d.year, d.month) for d in monthly}) == len(monthly)
    assert (folder / "annan-fil.txt").exists()


def test_gallring_utan_manadskopior(tmp_path):
    for d in ["2026-10-01", "2026-12-16"]:
        (tmp_path / f"nyheter-{d}.db.gz").write_bytes(b"x")
    removed = dbbackup.prune(str(tmp_path), DAY, keep_days=7, keep_months=0)
    assert removed == ["nyheter-2026-10-01.db.gz"]


def test_fetch_kor_ssh(monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"DATA", stderr=b"")
    monkeypatch.setattr(dbbackup.subprocess, "run", fake_run)
    assert dbbackup.fetch("admin@nas", "/k") == b"DATA"
    assert calls[0][0] == "ssh" and calls[0][-2:] == ["admin@nas", "db-dump"] and "-i" in calls[0]
    assert dbbackup.fetch("admin@nas", "") == b"DATA" and "-i" not in calls[1]


def test_fetch_ssh_fel(monkeypatch):
    monkeypatch.setattr(dbbackup.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 255, stdout=b"", stderr=b"Permission denied"))
    with pytest.raises(RuntimeError, match="Permission denied"):
        dbbackup.fetch("admin@nas", "/k")


def test_larm_nar_disken_borjar_bli_full(setup, monkeypatch):
    tmp, mails = setup
    data = make_db(tmp / "src.db")
    Usage = type("U", (), {})
    full = Usage(); full.total, full.free = 100, 5
    monkeypatch.setattr(dbbackup.shutil, "disk_usage", lambda p: full)
    assert dbbackup.run(DAY, fetcher=lambda t, k: data)  # kopian sparas ändå
    assert len(mails) == 1 and "börjar bli full" in mails[0][0] and "5 %" in mails[0][1]
    full.free = 50
    assert dbbackup.check_space(str(tmp / "backup"), 1) is False
