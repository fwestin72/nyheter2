"""Anropen till Claude och tolkningen av svaren (pipeline.py). Se lärdomarna i UTVECKLING.md, avsnitt 6."""
import pytest

from app import config, db, pipeline

from conftest import CLUSTER_OK, STORY_OK, ok


# --- Tänkandet: fel inställning gav tomma svar eller fel 400 ---

@pytest.mark.parametrize("model,expected", [
    ("claude-haiku-5-5", {"thinking": {"type": "disabled"}}),
    ("claude-sonnet-5-5", {"thinking": {"type": "between_tools"}}),  # Sonnet 5.5 avvisar "disabled"
    ("claude-sonnet-5", {"thinking": {"type": "disabled"}}),
    ("claude-sonnet-5-0", {"thinking": {"type": "disabled"}}),
    ("claude-opus-5-5", {}),  # går inte att stänga av
])
def test_thinking_off_per_modell(model, expected):
    assert pipeline._thinking_off(model) == expected


def test_grupperingen_tanker_och_skrivandet_inte(app, monkeypatch):
    monkeypatch.setattr(config, "CLUSTER_MODEL", "claude-haiku-5-5")
    monkeypatch.setattr(config, "WRITE_MODEL", "claude-sonnet-5-5")
    app.api(ok(CLUSTER_OK), ok(STORY_OK))
    app.run()
    cluster = [b for k, b in app.bodies if k == "cluster"][0]
    write = [b for k, b in app.bodies if k == "write"][0]
    assert cluster["model"] == "claude-haiku-5-5" and "thinking" not in cluster
    assert cluster["max_tokens"] == 16000
    assert write["model"] == "claude-sonnet-5-5" and write["thinking"] == {"type": "between_tools"}
    assert write["max_tokens"] == 2500


def test_tomt_svar_ger_tydligt_fel(app):
    app.api(ok(""), ok(STORY_OK))
    r = app.run()
    assert r["status"] == "error"
    assert "Tomt svar" in r["message"]


# --- Tolkningen av grupperingen: medvetet förlåtande ---

@pytest.mark.parametrize("line,section,ids", [
    ("Sverige | Händelse | 1, 2, 3", "Sverige", [1, 2, 3]),
    ("1. Europa | Numrerad rad | 4, 5", "Europa", [4, 5]),
    ("**Världen** | Fetstil | 6", "Världen", [6]),
    ("- Ekonomi | Punktlista | 7", "Ekonomi", [7]),
    ("Varlden | Utan prickar | 8", "Världen", [8]),
    ("sverige | Gemener | 9", "Sverige", [9]),
    ("Europa | 27 länder enas om 2030-mål | 10, 11", "Europa", [10, 11]),  # siffror i beskrivningen är inte id
    ("Sverige: kolon i stället för streck: 12 13", "Sverige", [12, 13]),
    ("Sverige | Dubbletter | 14, 14, 15", "Sverige", [14, 15]),
    ("Världen | Många id | 1, 2, 3, 4, 5, 6, 7, 8, 9, 10", "Världen", [1, 2, 3, 4, 5, 6, 7, 8]),
])
def test_tolkning_av_grupperingsrader(line, section, ids):
    c = pipeline._parse_clusters(line)
    assert len(c) == 1
    assert c[0]["section"] == section and c[0]["article_ids"] == ids


def test_tolkning_hoppar_over_brus_och_avklippt_rad():
    text = ("Här är händelserna:\n\nSverige | A | 1, 2\nSport | Fotboll | 3\nEuropa | B | 4\nVärlden | C utan id |\nEkonomi | D | 5, 6, 7\nVärl")
    c = pipeline._parse_clusters(text)
    assert [(x["section"], x["article_ids"]) for x in c] == [("Sverige", [1, 2]), ("Europa", [4]), ("Ekonomi", [5, 6, 7])]


def test_okanda_artikel_id_ignoreras(app):
    app.api(ok("Sverige | A | 1, 999\nEuropa | B | 998\nVärlden | C | 5"), ok(STORY_OK))
    r = app.run()
    assert r["status"] == "ok"
    with db.connect() as conn:
        rows = conn.execute("SELECT sources FROM stories WHERE run_id=? ORDER BY rank", (r["id"],)).fetchall()
    assert len(rows) == 2  # B hade bara okända id och hoppas över
    assert "999" not in rows[0]["sources"]


# --- Tolkningen av en skriven nyhet ---

def test_tolkning_av_nyhet():
    s = pipeline._parse_story("RUBRIK: Riksbanken sänker räntan\nTEXT:\nRiksbanken sänker styrräntan med en kvarts procentenhet.\n\nAndra stycket.")
    assert s["rubrik"] == "Riksbanken sänker räntan"
    assert s["text"].startswith("Riksbanken sänker styrräntan") and "\n\nAndra stycket." in s["text"]


@pytest.mark.parametrize("raw", ['**RUBRIK:** "Ny regering i Nederländerna"', "RUBRIK: “Ny regering i Nederländerna”",
                                 "## RUBRIK: Ny regering i Nederländerna", "RUBRIK: «Ny regering i Nederländerna» "])
def test_tolkning_tal_markdown_och_citattecken(raw):
    s = pipeline._parse_story(raw + "\nTEXT:\nEn tillräckligt lång text om regeringsbildningen i landet.")
    assert s["rubrik"] == "Ny regering i Nederländerna"


@pytest.mark.parametrize("text", [
    "Bara lite text utan format",
    "RUBRIK: Rubrik\nTEXT:\nFör kort.",
    "RUBRIK: \nTEXT:\nEn tillräckligt lång text men rubriken saknas helt och hållet här.",
])
def test_felaktig_nyhet_avvisas(text):
    with pytest.raises(ValueError):
        pipeline._parse_story(text)


def test_nyhet_som_inte_gar_att_tolka_hoppas_over(app):
    answers = iter([STORY_OK, "Trasigt svar", STORY_OK])
    app.api(ok(CLUSTER_OK), lambda: ok(next(answers))())
    r = app.run()
    assert r["status"] == "ok"
    with db.connect() as conn:
        ranks = [x["rank"] for x in conn.execute("SELECT rank FROM stories WHERE run_id=? ORDER BY rank", (r["id"],))]
    assert ranks == [1, 2]  # luckan fylls, numreringen fortsätter
    assert r["message"].startswith("2 nyheter")


def test_olika_kallor_valjs_forst(app, monkeypatch):
    monkeypatch.setattr(config, "MAX_ARTICLES_PER_STORY", 2)
    app.api(ok("Sverige | A | 1, 2, 3"), ok(STORY_OK))

    orig = pipeline.fetch_feeds

    def fetch(conn, feeds, hours):
        orig(conn, feeds, hours)
        conn.execute("UPDATE articles SET source='SVT' WHERE id IN (1, 2)")
        conn.commit()

    monkeypatch.setattr(pipeline, "fetch_feeds", fetch)
    app.run()
    write = [p for k, p in app.prompts if k == "write"][0]
    assert "Artikel 1: SVT" in write and "Artikel 2: Källa3" in write  # id 2 (samma källa) väljs bort
