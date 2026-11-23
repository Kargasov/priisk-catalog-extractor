import json
from pathlib import Path

import pytest

from app.catalog import Catalog, CatalogError, extract_tasks, parse_js_literal, type_label

FIXTURE = Path(__file__).parent / "fixtures" / "priisk_catalog.html"


def test_js_literal_quirks():
    src = """[
        // комментарий со ссылкой https://x.ru
        { id: "a", 'name': 'Одинарные', link: "http://issart.ru", n: 7, x: null, ok: true, },
        /* блок */ { id: `b`, arr: ["Общая", "Металлургия",], esc: "\\"кавычки\\" \\u00ab" },
    ]"""
    data = parse_js_literal(src)
    assert data[0] == {"id": "a", "name": "Одинарные", "link": "http://issart.ru", "n": 7, "x": None, "ok": True}
    assert data[1]["arr"] == ["Общая", "Металлургия"]
    assert data[1]["esc"] == '"кавычки" «'


def test_real_priisk_page():
    tasks = extract_tasks(FIXTURE.read_text(encoding="utf-8"))
    catalog = Catalog.from_raw(tasks, 0)
    assert len(catalog.solutions) == 57
    assert sum(len(s["examples"]) for s in catalog.solutions) == 89
    assert catalog.industries == ["Горная добыча", "Металлургия", "Строительство", "Общая", "Машиностроение"]
    siz = catalog.by_id["siz-control"]           # отрасль строкой через запятую
    assert siz["industries"] == ["Горная добыча", "Металлургия"]
    qualex = catalog.by_id["vmx-qualex"]         # отрасль массивом
    assert qualex["industries"] == ["Общая", "Металлургия"]
    agent = catalog.by_id["avtonomnye-samosvaly"]
    assert (agent["main_type"], agent["point_sub"], agent["type_label"]) == ("agent", None, "Автономный агент")
    geo = catalog.by_id["geo-prognoz"]
    assert (geo["main_type"], geo["point_sub"]) == ("point", "analytical")
    assert geo["type_label"] == "Точечное · Аналитическое"
    assert "Геологоразведка" in catalog.directions_by_industry()["Горная добыча"]


def test_page_without_catalog():
    with pytest.raises(CatalogError):
        extract_tasks("<html><body>Нет каталога</body></html>")


def test_type_labels():
    assert type_label("point", "perceptual") == "Точечное · Перцептивное"
    assert type_label("point", None) == "Точечное решение"
    assert type_label("platform", None) == "Комплексная платформа"
