"""Тесты HTTP-эндпоинтов (нужны fastapi и httpx: pip install -r requirements-dev.txt)."""
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402
from app.catalog import Catalog, CatalogError, extract_tasks  # noqa: E402
from app.mailer import MailError  # noqa: E402
from app.parser import FetchError, parse_page  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "priisk_catalog.html"
CATALOG = Catalog.from_raw(extract_tasks(FIXTURE.read_text(encoding="utf-8")), 0)

SITE = """<html><head><meta property="og:site_name" content="Qmonitoring"></head><body>
<h1>Qmonitoring</h1><p>Платформа видеоаналитики для стройплощадок: контроль СИЗ, простои спецтехники,
прогресс строительства по BIM-модели. Внедрено на десятках объектов.</p></body></html>"""


@pytest.fixture
def client(monkeypatch):
    main.limiter.reset()
    sent = []

    async def fake_extract(url, *a, **kw):
        if "bad" in url:
            raise FetchError("404")
        return parse_page(SITE, url)

    async def fake_catalog():
        return CATALOG

    monkeypatch.setattr(main, "extract_card", fake_extract)
    monkeypatch.setattr(main.catalog_service, "get", fake_catalog)
    monkeypatch.setattr(main, "send_submission", lambda sub, s: sent.append(sub))
    c = TestClient(main.app)
    c.sent = sent
    return c


IMPL = {"name": "Qmonitoring", "vendor": "Qmonitoring", "result": "Видеоаналитика", "ugt": 8}


def test_index(client):
    r = client.get("/")
    assert r.status_code == 200 and "Заполнить" in r.text


def test_catalog_endpoint(client):
    data = client.get("/catalog").json()
    assert data["catalog"]["total"] == 57


def test_bad_url(client):
    r = client.post("/extract", json={"url": "ftp://x.ru"})
    assert r.status_code == 400 and r.json()["status"] == "error"


def test_extract_matches_catalog(client):
    data = client.post("/extract", json={"url": "https://qmonitoring.ru/"}).json()
    assert data["status"] == "ok"
    assert data["implementation"]["vendor"] == "Qmonitoring"
    assert data["implementation"]["ugt"] == 8
    assert data["matches"][0]["id"] == "qmonitoring-ai"
    assert data["suggestion"] == {"mode": "implementation", "solution_id": "qmonitoring-ai"}
    assert data["duplicates"]                       # такая реализация уже есть
    assert data["catalog"]["available"] is True


def test_extract_works_without_catalog(client, monkeypatch):
    async def down():
        raise CatalogError("site down")
    monkeypatch.setattr(main.catalog_service, "get", down)
    data = client.post("/extract", json={"url": "https://qmonitoring.ru/"}).json()
    assert data["status"] == "ok" and data["matches"] == []
    assert data["suggestion"]["mode"] == "new_solution"
    assert "недоступен" in data["warning"]


def test_unreachable(client):
    r = client.post("/extract", json={"url": "https://bad.ru"})
    assert r.json()["message"] == "Не удалось загрузить страницу по указанному URL"


def test_submit_implementation(client):
    r = client.post("/submit", json={"url": "https://q.ru", "mode": "implementation",
                                      "solution_id": "video-monitor", "implementation": IMPL})
    assert r.json() == {"status": "ok", "message": "Карточка отправлена на согласование",
                        "mode": "implementation"}
    assert client.sent[0]["solution"]["id"] == "video-monitor"


def test_submit_unknown_solution(client):
    r = client.post("/submit", json={"url": "https://q.ru", "mode": "implementation",
                                      "solution_id": "nope", "implementation": IMPL})
    assert r.status_code == 400


def test_submit_new_solution(client):
    sol = {"name": "Новое", "industry": "Строительство", "main_type": "platform",
           "point_sub": "analytical", "ugt": 7}
    r = client.post("/submit", json={"url": "https://q.ru", "mode": "new_solution",
                                      "implementation": IMPL, "solution": sol})
    assert r.json()["mode"] == "new_solution"
    assert client.sent[0]["solution"]["name"] == "Новое"
    assert client.sent[0]["solution"]["point_sub"] is None   # у платформы подтипа нет


def test_submit_point_needs_subtype(client):
    sol = {"name": "Новое", "industry": "Строительство", "main_type": "point", "ugt": 7}
    r = client.post("/submit", json={"url": "https://q.ru", "mode": "new_solution",
                                      "implementation": IMPL, "solution": sol})
    assert r.status_code == 400
    assert r.json()["message"] == "Для точечного решения выберите подтип"


def test_submit_bad_type(client):
    sol = {"name": "Новое", "industry": "Строительство", "main_type": "magic", "ugt": 7}
    r = client.post("/submit", json={"url": "https://q.ru", "mode": "new_solution",
                                      "implementation": IMPL, "solution": sol})
    assert r.status_code == 400


def test_submit_url_only_is_automatic(client):
    r = client.post("/submit", json={"url": "https://qmonitoring.ru/"})
    assert r.json()["status"] == "ok"
    assert client.sent[0]["mode"] == "implementation"


def test_smtp_down(client, monkeypatch):
    def boom(sub, s):
        raise MailError("down")
    monkeypatch.setattr(main, "send_submission", boom)
    r = client.post("/submit", json={"url": "https://q.ru", "mode": "implementation",
                                      "solution_id": "video-monitor", "implementation": IMPL})
    assert r.json() == {"status": "error", "message": "Не удалось отправить карточку. Попробуйте позже"}


def test_rate_limit(client):
    for _ in range(10):
        assert client.post("/extract", json={"url": "https://q.ru"}).status_code == 200
    r = client.post("/extract", json={"url": "https://q.ru"})
    assert r.status_code == 429
    assert r.json()["message"] == "Слишком много запросов. Попробуйте позже"
