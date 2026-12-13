"""Appens version: visas på statussidan och stämmer med versionshistoriken i UTVECKLING.md."""
import pathlib
import re

from app import config, main

DOCS = pathlib.Path(__file__).resolve().parent.parent / "UTVECKLING.md"


def test_version_visas_pa_statussidan(app):
    page = main.status().body.decode("utf-8")
    assert f"Appversion: <b>{config.VERSION}</b>" in page


def test_version_stammer_med_versionshistoriken():
    text = DOCS.read_text(encoding="utf-8")
    history = re.findall(r"^\| (\d+) \|", text, re.MULTILINE)
    assert history, "hittade ingen versionshistorik i UTVECKLING.md"
    assert history[-1] == config.VERSION, "lägg till en rad i versionshistoriken eller räkna upp VERSION"
    assert f"(version {config.VERSION})" in text, "uppdatera raden 'Senast uppdaterad' i UTVECKLING.md"
