import json
import smtplib

import pytest

from app.config import Settings
from app.mailer import MailError, build_message, format_submission, send_submission, slugify

IMPL = {"name": "Керн\r\nBcc: evil@x.ru", "vendor": "КернТех", "result": "Анализ керна", "ugt": 7}
SETTINGS = Settings(smtp_user="bot@priisk.pro", smtp_password="pw", recipient_email="catalog@priisk.pro")

IMPL_SUB = {
    "mode": "implementation", "url": "https://kern.ru", "implementation": IMPL, "score": 0.42,
    "solution": {"id": "geo-prognoz", "name": "Прогнозирование месторождений", "industry": "Горная добыча",
                 "direction": "Геологоразведка", "type_label": "Аналитическое", "ugt": 7},
}
NEW_SUB = {
    "mode": "new_solution", "url": "https://kern.ru", "implementation": IMPL,
    "solution": {"name": "Анализ керна с помощью CV", "short_desc": "Кратко", "full_desc": "Полно",
                 "industry": "Горная добыча", "direction": "Геологоразведка",
                 "main_type": "point", "point_sub": "perceptual", "ugt": 6},
}


def _snippet(body: str) -> dict:
    return json.loads(body[body.index("{"):])


def test_implementation_email():
    subject, body = format_submission(IMPL_SUB)
    assert subject.startswith("[Реализация]") and "Прогнозирование месторождений" in subject
    assert "geo-prognoz" in body and "42%" in body
    snippet = _snippet(body)
    assert snippet == {"name": IMPL["name"], "vendor": "КернТех", "result": "Анализ керна",
                       "link": "https://kern.ru", "ugt": 7}


def test_new_solution_email_has_catalog_entry():
    subject, body = format_submission(NEW_SUB)
    assert subject.startswith("[Новое решение]")
    entry = _snippet(body)
    assert entry["id"] == "analiz-kerna-s-pomoschyu-cv"
    assert entry["mainType"] == "point" and entry["pointSub"] == "perceptual"
    assert entry["commonUgt"] == 6 and len(entry["examples"]) == 1
    assert "Точечное · Перцептивное" in body


def test_slugify():
    assert slugify("Контроль СИЗ и опасных зон") == "kontrol-siz-i-opasnyh-zon"
    assert slugify("!!!") == "new-solution"


def test_subject_has_no_header_injection():
    msg = build_message(IMPL_SUB, SETTINGS)
    assert "\n" not in msg["Subject"] and "\r" not in msg["Subject"]
    assert msg["Bcc"] is None
    assert msg["To"] == "catalog@priisk.pro"


def test_smtp_failure_raises_mailerror(monkeypatch):
    class Broken:
        def __init__(self, *a, **kw):
            raise ConnectionRefusedError("smtp down")
    monkeypatch.setattr(smtplib, "SMTP_SSL", Broken)
    with pytest.raises(MailError):
        send_submission(IMPL_SUB, SETTINGS)


def test_smtp_success(monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, u, p): sent.append(("login", u))
        def send_message(self, msg): sent.append(("send", msg["To"]))
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    send_submission(NEW_SUB, SETTINGS)
    assert sent == [("login", "bot@priisk.pro"), ("send", "catalog@priisk.pro")]


def test_dry_run_does_not_touch_smtp(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP_SSL", None)
    send_submission(IMPL_SUB, Settings(mail_dry_run=True))
