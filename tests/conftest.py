from pathlib import Path

import pytest

from app.catalog import Catalog, extract_tasks
from app.db import Database

FIXTURE = Path(__file__).parent / "fixtures" / "priisk_catalog.html"


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "test.db")
    database.init()
    return database


@pytest.fixture(scope="session")
def catalog():
    return Catalog.from_raw(extract_tasks(FIXTURE.read_text(encoding="utf-8")), 0)


IMPL_SUB = {
    "mode": "implementation", "url": "https://qmonitoring.ru/",
    "implementation": {"name": "Qmonitoring", "vendor": "Qmonitoring", "result": "Видеоаналитика стройки", "ugt": 8},
    "solution": {"id": "qmonitoring-ai", "name": "ИИ-мониторинг строительных площадок"},
    "score": 0.37, "matches": [{"id": "qmonitoring-ai", "name": "ИИ-мониторинг строительных площадок", "score": 0.37}],
    "duplicates": [],
}
NEW_SUB = {
    "mode": "new_solution", "url": "https://cognitivepilot.com/",
    "implementation": {"name": "Cognitive Agro Pilot", "vendor": "Cognitive Pilot", "result": "Автопилот", "ugt": 8},
    "solution": {"name": "Автопилот для сельхозтехники", "short_desc": "", "full_desc": "",
                 "industry": "Общая", "direction": "Автономная техника",
                 "main_type": "agent", "point_sub": None, "ugt": 8},
}
