"""Тесты HTTP-эндпоинтов (нужны fastapi и httpx: pip install -r requirements-dev.txt)."""
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from app import account, main, services  # noqa: E402
from app.auth import hash_password  # noqa: E402
from app.catalog import Catalog, CatalogError, extract_tasks  # noqa: E402
from app.mailer import MailError  # noqa: E402
from app.parser import FetchError, parse_page  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "priisk_catalog.html"
CATALOG = Catalog.from_raw(extract_tasks(FIXTURE.read_text(encoding="utf-8")), 0)

SITE = """<html><head><meta property="og:site_name" content="Qmonitoring"></head><body>
<h1>Qmonitoring</h1><p>Платформа видеоаналитики для стройплощадок: контроль СИЗ, простои спецтехники,
прогресс строительства по BIM-модели. Внедрено на десятках объектов.</p></body></html>"""


@pytest.fixture
def client(monkeypatch, tmp_path):
    main.limiter.reset()
    services.login_limiter.reset()
    services.register_limiter.reset()
    for lim in ("register_limiter", "code_cooldown", "code_email_limiter", "code_ip_limiter"):
        monkeypatch.setattr(getattr(account, lim, None) or getattr(services, lim), "allow", lambda key: True)
    CODES.clear()   # письма с кодами не уходят — коды складываем сюда
    monkeypatch.setattr(account, "send_code",
                        lambda email, purpose, code, minutes, s: CODES.__setitem__((email, purpose), code))
    monkeypatch.setattr(main.db, "path", tmp_path / "test.db")   # отдельная база на каждый тест
    main.db.init()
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
    _register(c, "supplier@example.com")   # заявки принимаются только от вошедшего поставщика
    return c


def _register(c, email, password="supplier-pass"):
    """Регистрация в два шага: форма → код из письма."""
    r = c.post("/account/api/register", json={"email": email, "password": password,
                                              "password2": password, "consent": True})
    assert r.json()["step"] == "code", r.text
    r = c.post("/account/api/register/confirm", json={"email": email, "code": CODES[(email, "register")]})
    assert r.json()["status"] == "ok", r.text
    assert "priisk_account" in r.cookies


CODES: dict = {}
IMPL = {"name": "Qmonitoring", "vendor": "Qmonitoring", "result": "Видеоаналитика", "ugt": 8}


def test_index(client):
    r = client.get("/")
    assert r.status_code == 200 and "Заполнить" in r.text


def test_admin_pages(client):
    assert "Заявки поставщиков" in client.get("/admin").text
    assert "Вход только для модераторов" in client.get("/admin/login").text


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
    data = r.json()
    assert data["status"] == "ok" and data["mode"] == "implementation" and data["request_id"] == 1
    assert client.sent[0]["solution"]["id"] == "video-monitor"
    assert client.sent[0]["admin_url"].endswith("/admin#request-1")
    assert main.db.get_request(1)["solution_id"] == "video-monitor"     # заявка в базе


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


def test_smtp_down_request_still_saved(client, monkeypatch):
    def boom(sub, s):
        raise MailError("down")
    monkeypatch.setattr(main, "send_submission", boom)
    r = client.post("/submit", json={"url": "https://q.ru", "mode": "implementation",
                                      "solution_id": "video-monitor", "implementation": IMPL})
    assert r.json()["status"] == "ok"                  # почта — только уведомление
    assert main.db.counts()["new"] == 1


def test_rate_limit(client):
    for _ in range(10):
        assert client.post("/extract", json={"url": "https://q.ru"}).status_code == 200
    r = client.post("/extract", json={"url": "https://q.ru"})
    assert r.status_code == 429
    assert r.json()["message"] == "Слишком много запросов. Попробуйте позже"


# ------------------------------------------------------------------ админ-панель

def _login(client):
    main.db.create_user("mod@priisk.pro", hash_password("password123"))
    r = client.post("/admin/api/login", json={"email": "mod@priisk.pro", "password": "password123"})
    assert r.json()["status"] == "ok"
    assert "priisk_session" in r.cookies


def test_admin_requires_login(client):
    r = client.get("/admin", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin/login"
    assert client.get("/admin/api/requests").status_code == 401


def test_login_wrong_password_and_limit(client):
    main.db.create_user("mod@priisk.pro", hash_password("password123"))
    for _ in range(5):
        assert client.post("/admin/api/login", json={"email": "mod@priisk.pro", "password": "bad"}).status_code == 401
    assert client.post("/admin/api/login", json={"email": "mod@priisk.pro", "password": "password123"}).status_code == 429


def test_form_post_rejected(client):
    _login(client)
    r = client.post("/admin/api/requests/1/status", data={"status": "approved"})
    assert r.status_code == 415                        # обычная HTML-форма (CSRF) не проходит


def test_admin_flow(client):
    client.post("/submit", json={"url": "https://q.ru", "mode": "implementation", "solution_id": "video-monitor",
                                 "implementation": IMPL, "matches": [{"id": "video-monitor", "score": 0.23}]})
    _login(client)
    assert "Заявки поставщиков" in client.get("/admin").text

    data = client.get("/admin/api/requests").json()
    assert data["counts"]["new"] == 1 and data["requests"][0]["target"] == "Видеомониторинг стройплощадок с помощью ИИ"

    r = client.patch("/admin/api/requests/1", json={"product": "Q Cloud", "vendor": "Q", "result": "x", "ugt": 8,
                                                     "solution_id": "qmonitoring-ai"})
    assert r.json()["request"]["solution_name"] == "ИИ-мониторинг строительных площадок"

    assert client.post("/admin/api/requests/1/status", json={"status": "rejected"}).status_code == 400  # без ответа
    r = client.post("/admin/api/requests/1/status", json={"status": "approved"}).json()
    assert r["request"]["status"] == "approved" and "qmonitoring-ai" in r["request"]["snippet"]
    # у решённой заявки меняется только внутренняя заметка
    r = client.patch("/admin/api/requests/1", json={"product": "X", "vendor": "Q", "result": "x", "ugt": 8,
                                                     "internal_note": "проверено"}).json()
    assert r["request"]["product"] == "Q Cloud" and r["request"]["internal_note"] == "проверено"

    summary = client.get("/admin/api/export/summary").json()
    assert summary["export"]["implementations"] == summary["site"]["implementations"] + 1
    file = client.get("/admin/api/export/catalog.js")
    assert "attachment" in file.headers["content-disposition"] and '"Q Cloud"' in file.text

    client.post("/admin/api/logout", json={})
    assert client.get("/admin/api/me").status_code == 401


# ------------------------------------------------------------------ кабинет поставщика

def _submit(c, url="https://q.ru"):
    r = c.post("/submit", json={"url": url, "mode": "implementation", "solution_id": "video-monitor",
                                "implementation": IMPL})
    assert r.json()["status"] == "ok", r.text
    return r.json()["request_id"]


def test_submit_requires_supplier_login(client):
    anon = TestClient(main.app)
    r = anon.post("/submit", json={"url": "https://q.ru", "mode": "implementation", "solution_id": "video-monitor",
                                   "implementation": IMPL})
    assert r.status_code == 401
    assert main.db.counts()["new"] == 0


def test_register_checks(client):
    other = TestClient(main.app)
    body = {"email": "new@example.com", "password": "12345678", "password2": "12345678", "consent": True}
    assert other.post("/account/api/register", json={**body, "consent": False}).status_code == 400
    assert other.post("/account/api/register", json={**body, "password2": "x2345678"}).status_code == 400
    assert other.post("/account/api/register", json={**body, "password": "123", "password2": "123"}).status_code == 400
    assert other.post("/account/api/register", data=body).status_code == 415     # только JSON (CSRF)
    # занятая почта: ответ такой же, как для свободной, владельцу уходит письмо «вы уже зарегистрированы»
    busy = other.post("/account/api/register", json={**body, "email": "SUPPLIER@example.com"}).json()
    free = other.post("/account/api/register", json=body).json()
    assert busy["message"].replace("supplier", "new") == free["message"]
    assert ("supplier@example.com", "exists") in CODES
    # до ввода кода аккаунта нет
    assert other.post("/account/api/login", json={"email": "new@example.com", "password": "12345678"}).status_code == 401


def test_account_pages(client):
    assert "Мои заявки" in client.get("/account").text
    anon = TestClient(main.app)
    r = anon.get("/account", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/account/login"
    assert anon.get("/account/api/requests").status_code == 401


def test_supplier_sees_only_own_requests(client):
    rid = _submit(client)
    mine = client.get("/account/api/requests").json()
    assert [x["id"] for x in mine["requests"]] == [rid] and mine["counts"]["new"] == 1

    other = TestClient(main.app)
    _register(other, "other@example.com")
    assert other.get("/account/api/requests").json()["requests"] == []
    assert other.get(f"/account/api/requests/{rid}").status_code == 404          # чужая — «не найдена»
    assert other.post(f"/account/api/requests/{rid}/withdraw", json={}).status_code == 404
    r = other.post("/submit", json={"url": "https://q.ru", "mode": "implementation", "solution_id": "video-monitor",
                                    "implementation": IMPL, "resubmit_of": rid})
    assert r.status_code == 404


def test_roles_are_separate(client):
    # поставщик не входит в админку, модератор — в кабинет поставщика
    r = client.post("/account/api/login", json={"email": "supplier@example.com", "password": "supplier-pass"})
    assert r.status_code == 200
    assert client.post("/admin/api/login", json={"email": "supplier@example.com",
                                                 "password": "supplier-pass"}).status_code == 401
    assert client.get("/admin/api/requests").status_code == 401
    assert client.get("/admin", follow_redirects=False).status_code == 303
    main.db.create_user("mod@priisk.pro", hash_password("password123"))
    other = TestClient(main.app)
    assert other.post("/account/api/login", json={"email": "mod@priisk.pro",
                                                  "password": "password123"}).status_code == 401
    # cookie модератора не открывает кабинет поставщика
    other.post("/admin/api/login", json={"email": "mod@priisk.pro", "password": "password123"})
    assert other.get("/account/api/me").status_code == 401


def test_withdraw_only_new(client):
    rid = _submit(client)
    r = client.post(f"/account/api/requests/{rid}/withdraw", json={}).json()
    assert r["request"]["status"] == "withdrawn"
    assert client.post(f"/account/api/requests/{rid}/withdraw", json={}).status_code == 409
    rid2 = _submit(client)
    main.db.set_status(rid2, "review", "", None)
    assert client.post(f"/account/api/requests/{rid2}/withdraw", json={}).status_code == 409


def test_reject_reply_and_resubmit(client):
    rid = _submit(client)
    mod = TestClient(main.app)
    main.db.create_user("mod@priisk.pro", hash_password("password123"))
    mod.post("/admin/api/login", json={"email": "mod@priisk.pro", "password": "password123"})
    assert mod.get(f"/admin/api/requests/{rid}").json()["request"]["supplier_email"] == "supplier@example.com"
    mod.patch(f"/admin/api/requests/{rid}", json={"product": "Qmonitoring", "vendor": "Q", "result": "x", "ugt": 8,
                                                 "internal_note": "секрет модератора"})
    r = mod.post(f"/admin/api/requests/{rid}/status", json={"status": "rejected", "reply": "Подайте как реализацию"})
    assert r.json()["request"]["status"] == "rejected"

    d = client.get(f"/account/api/requests/{rid}").json()
    assert d["request"]["reply"] == "Подайте как реализацию"
    assert "секрет" not in str(d) and "mod@priisk.pro" not in str(d)            # внутреннее не утекает

    r = client.post("/submit", json={"url": "https://q.ru", "mode": "implementation", "solution_id": "video-monitor",
                                     "implementation": IMPL, "resubmit_of": rid}).json()
    new_id = r["request_id"]
    items = {x["id"]: x for x in client.get("/account/api/requests").json()["requests"]}
    assert items[new_id]["resubmit_of"] == rid and items[rid]["resubmitted"] is True
    # повторно — только к отклонённой
    r = client.post("/submit", json={"url": "https://q.ru", "mode": "implementation", "solution_id": "video-monitor",
                                     "implementation": IMPL, "resubmit_of": new_id})
    assert r.status_code == 409
    # отозванную модератор не трогает
    client.post(f"/account/api/requests/{new_id}/withdraw", json={})
    assert mod.post(f"/admin/api/requests/{new_id}/status", json={"status": "review"}).status_code == 409


# ------------------------------------------------------------------ коды из письма

def test_register_wrong_code_and_attempts(client):
    other = TestClient(main.app)
    other.post("/account/api/register", json={"email": "c@example.com", "password": "12345678",
                                              "password2": "12345678", "consent": True})
    good = CODES[("c@example.com", "register")]
    bad = "000000" if good != "000000" else "111111"
    r = other.post("/account/api/register/confirm", json={"email": "c@example.com", "code": bad})
    assert r.status_code == 400 and "Осталось попыток: 4" in r.json()["message"]
    for _ in range(4):
        r = other.post("/account/api/register/confirm", json={"email": "c@example.com", "code": bad})
    assert "Слишком много" in r.json()["message"]
    # после лимита даже верный код не подходит — нужен новый
    assert other.post("/account/api/register/confirm", json={"email": "c@example.com", "code": good}).status_code == 400
    other.post("/account/api/code/resend", json={"email": "c@example.com", "purpose": "register"})
    new = CODES[("c@example.com", "register")]
    r = other.post("/account/api/register/confirm", json={"email": "c@example.com", "code": new})
    assert r.json()["status"] == "ok"
    assert other.get("/account/api/me").json()["user"]["email"] == "c@example.com"


def test_password_reset_by_code(client):
    other = TestClient(main.app)
    r = other.post("/account/api/password/forgot", json={"email": "supplier@example.com"}).json()
    nobody = other.post("/account/api/password/forgot", json={"email": "nobody@example.com"}).json()
    assert r["message"].replace("supplier", "nobody") == nobody["message"]       # не выдаём, есть ли аккаунт
    assert ("nobody@example.com", "reset") not in CODES
    code = _wait_code("supplier@example.com", "reset")     # письмо уходит в фоне
    body = {"email": "supplier@example.com", "code": code, "password": "brand-new-1", "password2": "brand-new-1"}
    assert other.post("/account/api/password/reset", json={**body, "password2": "x"}).status_code == 400
    assert other.post("/account/api/password/reset", json=body).json()["status"] == "ok"
    assert client.get("/account/api/me").status_code == 401                    # старые входы закрыты
    assert other.post("/account/api/password/reset", json=body).status_code == 400   # код одноразовый
    assert other.post("/account/api/login", json={"email": "supplier@example.com",
                                                  "password": "brand-new-1"}).status_code == 200


def _wait_code(email, purpose):
    for _ in range(100):
        if (email, purpose) in CODES:
            return CODES[(email, purpose)]
        time.sleep(0.02)
    raise AssertionError("код не отправлен")


def test_security_headers(client):
    r = client.get("/account")
    assert r.headers["x-frame-options"] == "DENY" and "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"


def test_extract_works_without_login(client):
    # попробовать сервис можно до регистрации, вход нужен только для отправки
    anon = TestClient(main.app)
    assert anon.post("/extract", json={"url": "https://q.ru"}).json()["status"] == "ok"
    assert anon.post("/submit", json={"url": "https://q.ru", "mode": "implementation", "solution_id": "video-monitor",
                                      "implementation": IMPL}).status_code == 401


def test_moderator_cannot_reset_through_account(client):
    main.db.create_user("mod@priisk.pro", hash_password("password123"))
    TestClient(main.app).post("/account/api/password/forgot", json={"email": "mod@priisk.pro"})
    assert ("mod@priisk.pro", "reset") not in CODES
