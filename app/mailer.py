"""Формирование письма-заявки и отправка через SMTP.

Заявка бывает двух видов:
- implementation  — новая реализация в уже существующее ИИ-решение каталога;
- new_solution    — предложение нового ИИ-решения (продукт станет его первой реализацией).

В письме — читаемый текст и готовый фрагмент в формате каталога priisk.pro,
который модератор может вставить в массив tasks без перепечатывания.
"""
import json
import logging
import re
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from .catalog import type_label
from .config import Settings

log = logging.getLogger(__name__)


class MailError(Exception):
    """Не удалось отправить письмо."""


_TRANSLIT = dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s",
     "t", "u", "f", "h", "c", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"],
))


def slugify(text: str, max_len: int = 40) -> str:
    """«Контроль качества проката» -> 'kontrol-kachestva-prokata' (id для каталога)."""
    latin = "".join(_TRANSLIT.get(ch, ch) for ch in text.lower())
    slug = re.sub(r"[^a-z0-9]+", "-", latin).strip("-")
    return slug[:max_len].rstrip("-") or "new-solution"


def implementation_entry(impl: dict, link: str) -> dict:
    """Реализация в формате examples[] каталога."""
    return {
        "name": impl["name"],
        "vendor": impl.get("vendor", ""),
        "result": impl.get("result", ""),
        "link": link,
        "ugt": impl.get("ugt"),
    }


def solution_entry(sol: dict, impl: dict, link: str) -> dict:
    """Новое решение в формате элемента массива tasks каталога."""
    return {
        "id": slugify(sol["name"]),
        "name": sol["name"],
        "shortDesc": sol.get("short_desc", ""),
        "fullDesc": sol.get("full_desc", ""),
        "industry": sol.get("industry", ""),
        "direction": sol.get("direction", ""),
        "mainType": sol.get("main_type", "point"),
        "pointSub": sol.get("point_sub"),
        "commonUgt": sol.get("ugt"),
        "examples": [implementation_entry(impl, link)],
    }


def _line(label: str, value) -> str:
    return f"{label}: {value if value not in (None, '') else '—'}"


def format_submission(sub: dict) -> tuple[str, str]:
    """Возвращает (тема, текст письма)."""
    impl, url = sub["implementation"], sub["url"]
    impl_lines = [
        _line("Название продукта", impl["name"]),
        _line("Компания", impl.get("vendor")),
        _line("Результат / описание", impl.get("result")),
        _line("УГТ", impl.get("ugt")),
        _line("Ссылка", url),
        _line("Поставщик (e-mail)", sub.get("supplier_email")),
    ]

    if sub["mode"] == "implementation":
        sol = sub["solution"]
        subject = f"[Реализация] {impl['name']} → {sol['name']}"
        intro = ["Поставщик предлагает добавить реализацию в существующее ИИ-решение каталога.", ""]
        sol_lines = [
            "ИИ-решение в каталоге",
            "---------------------",
            _line("Название", sol["name"]),
            _line("id", sol["id"]),
            _line("Отрасль", sol.get("industry")),
            _line("Направление", sol.get("direction")),
            _line("Тип", sol.get("type_label")),
            _line("УГТ решения", sol.get("ugt")),
        ]
        if sub.get("score") is not None:
            sol_lines.append(_line("Совпадение по тексту сайта", f"{round(sub['score'] * 100)}%"))
        snippet_title = f"--- Добавить в examples решения «{sol['id']}» ---"
        snippet = implementation_entry(impl, url)
    else:
        sol = sub["solution"]
        subject = f"[Новое решение] {sol['name']}"
        intro = ["Поставщик предлагает новое ИИ-решение — подходящего в каталоге не нашлось.", ""]
        sol_lines = [
            "Новое ИИ-решение",
            "----------------",
            _line("Название", sol["name"]),
            _line("Краткое описание", sol.get("short_desc")),
            _line("Полное описание", sol.get("full_desc")),
            _line("Отрасль", sol.get("industry")),
            _line("Направление", sol.get("direction")),
            _line("Тип", type_label(sol.get("main_type"), sol.get("point_sub"))),
            _line("УГТ решения", sol.get("ugt")),
        ]
        snippet_title = "--- Добавить в массив tasks каталога ---"
        snippet = solution_entry(sol, impl, url)

    lines = [*intro, *sol_lines, "", "Реализация (продукт поставщика)", "-------------------------------",
             *impl_lines]
    if sub.get("admin_url"):
        lines = [f"Открыть заявку в админ-панели: {sub['admin_url']}", "", *lines]
    if sub.get("duplicates"):
        lines += ["", "ВНИМАНИЕ: похожие реализации уже есть в каталоге:"]
        lines += [f"  • {d['implementation']} — в решении «{d['solution_name']}» ({d['reason']})"
                  for d in sub["duplicates"]]
    lines += [
        "",
        f"Получено: {datetime.now().strftime('%d.%m.%Y %H:%M')}",
        "",
        snippet_title,
        json.dumps(snippet, ensure_ascii=False, indent=2),
    ]
    # Переводы строк в теме письма недопустимы (защита от подмены заголовков)
    subject = " ".join(subject.split())[:200]
    return subject, "\n".join(lines)


def build_message(sub: dict, settings: Settings) -> EmailMessage:
    subject, body = format_submission(sub)
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.smtp_user or settings.recipient_email
    msg["To"] = settings.recipient_email
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="priisk.pro")
    msg.set_content(body)
    return msg


def smtp_account(settings: Settings, kind: str = "main") -> tuple[str, int, str, str]:
    """(сервер, порт, логин, пароль). kind="codes" — почта для кодов, если она задана."""
    if kind == "codes" and settings.codes_smtp_user:
        return (settings.codes_smtp_host or settings.smtp_host, settings.codes_smtp_port or settings.smtp_port,
                settings.codes_smtp_user, settings.codes_smtp_password)
    return settings.smtp_host, settings.smtp_port, settings.smtp_user, settings.smtp_password


def _send(msg: EmailMessage, settings: Settings, what: str, kind: str = "main") -> None:
    """Отправить готовое письмо через SMTP. Бросает MailError."""
    if settings.mail_dry_run:
        log.info("MAIL_DRY_RUN: письмо не отправлено\n%s", msg)
        return

    host, port, user, password = smtp_account(settings, kind)
    if not user or not password:
        log.error("SMTP не настроен: нет логина или пароля (%s)", "codes_smtp_*" if kind == "codes" else "smtp_*")
        raise MailError("SMTP не настроен")

    context = ssl.create_default_context()
    try:
        if port == 465:  # SSL сразу (Yandex, Mail.ru, Gmail)
            with smtplib.SMTP_SSL(host, port, timeout=20, context=context) as smtp:
                smtp.login(user, password)
                smtp.send_message(msg)
        else:  # 587 / 25 — обычное соединение + STARTTLS
            with smtplib.SMTP(host, port, timeout=20) as smtp:
                smtp.starttls(context=context)
                smtp.login(user, password)
                smtp.send_message(msg)
    except (smtplib.SMTPException, OSError) as exc:
        log.exception("Ошибка SMTP при отправке: %s", what)
        raise MailError(str(exc)) from exc
    log.info("Письмо отправлено (%s) на %s", what, msg["To"])


def send_submission(sub: dict, settings: Settings) -> None:
    """Синхронная отправка заявки модератору (вызывается из потока). Бросает MailError."""
    msg = build_message(sub, settings)
    _send(msg, settings, f"заявка «{msg['Subject']}»")


# ------------------------------------------------------------------ коды подтверждения

CODE_TEXTS = {
    "register": (
        "Код подтверждения регистрации — прИИск",
        "Здравствуйте!\n\nВаш код для регистрации в кабинете поставщика прИИск: {code}\n\n"
        "Код действует {minutes} минут. Введите его на странице регистрации.\n\n"
        "Если вы не регистрировались — просто удалите это письмо.",
    ),
    "reset": (
        "Код для смены пароля — прИИск",
        "Здравствуйте!\n\nВаш код для смены пароля в кабинете поставщика прИИск: {code}\n\n"
        "Код действует {minutes} минут.\n\n"
        "Если вы не просили сменить пароль — удалите письмо, пароль останется прежним.",
    ),
    # Регистрация на уже занятую почту: сайт отвечает как обычно, а владельцу почты приходит это
    "exists": (
        "Вы уже зарегистрированы — прИИск",
        "Здравствуйте!\n\nКто-то (возможно, вы) пытался зарегистрироваться в кабинете поставщика прИИск "
        "с этой почтой, но аккаунт с ней уже есть.\n\n"
        "Войдите со своим паролем. Если забыли его — нажмите «Забыли пароль?» на странице входа.",
    ),
}


def build_code_message(email: str, purpose: str, code: str, minutes: int, settings: Settings) -> EmailMessage:
    subject, body = CODE_TEXTS[purpose]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = smtp_account(settings, "codes")[2] or settings.recipient_email
    msg["To"] = email
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="priisk.pro")
    msg.set_content(body.format(code=code, minutes=minutes))
    return msg


def send_code(email: str, purpose: str, code: str, minutes: int, settings: Settings) -> None:
    """Письмо с кодом поставщику. Бросает MailError."""
    if settings.mail_dry_run and code:
        # Текст письма в логе закодирован, поэтому сам код пишем отдельной строкой
        log.info("MAIL_DRY_RUN: код для %s (%s): %s", email, purpose, code)
    _send(build_code_message(email, purpose, code, minutes, settings), settings, f"код ({purpose})", "codes")
