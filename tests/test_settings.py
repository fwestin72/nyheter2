"""Sidan Inställningar: alla inställningar, hur länge data sparas och inga hemligheter."""
import pytest

from app import config, main
from test_web import web  # noqa: F401 (fixture)


def test_sidan_visar_lagring_och_installningar(web, monkeypatch):
    monkeypatch.setattr(config, "KEEP_STORIES_DAYS", 730)
    page = web.get("/installningar").text
    assert "Utskickade nyheter sparas <b>730 dagar (2 år)</b>" in page
    assert "hämtade RSS-artiklar <b>7 dagar</b>" in page
    for name in ("RUN_TIMES", "HOURS_BACK", "MAX_STORIES", "MAX_ARTICLES", "CLUSTER_MODEL", "SMTP_HOST", "POP3_HOST"):
        assert f"<code>{name}</code>" in page
    assert "Databasen är" in page


def test_hemligheter_visas_aldrig(web, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-hemlig-nyckel")
    monkeypatch.setenv("SMTP_PASSWORD", "hemligt-losenord")
    page = web.get("/installningar").text
    assert "sk-hemlig-nyckel" not in page and "hemligt-losenord" not in page
    assert page.count("<span class='ok'>satt</span>") == 2


def test_saknad_nyckel_markeras(web, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert "<span class='err'>saknas</span>" in web.get("/installningar").text


@pytest.mark.parametrize("days, text", [(0, "för alltid"), (-1, "för alltid"), (365, "365 dagar (1 år)"), (30, "30 dagar")])
def test_dagar_som_text(days, text):
    assert main._days(days) == text


def test_lankar_fran_startsidan_och_status(web):
    assert "href='/installningar'" in web.get("/").text
    assert "href='/installningar'" in web.get("/status").text


def test_okand_databasstorlek(web, monkeypatch):
    monkeypatch.setattr(main.os.path, "getsize", lambda p: (_ for _ in ()).throw(OSError()))
    assert "Databasen är okänd" in web.get("/installningar").text
