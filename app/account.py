"""Личный кабинет поставщика: регистрация, вход, «Мои заявки» (/account/...).

Регистрация в два шага: форма → код из письма → аккаунт создан. Смена пароля
тоже по коду из письма. На занятую почту сайт отвечает так же, как на свободную
(«мы отправили код»), — по ответу нельзя узнать, зарегистрирован ли адрес.

Поставщик видит только свои заявки: каждый запрос к заявке проверяет владельца
(supplier_id), чужая заявка отвечает 404 — так нельзя даже узнать, что она есть.
Поставщику не отдаются внутренняя заметка, почты модераторов, найденные дубли.
Cookie поставщика отдельная (priisk_account) и в админ-панель не пускает.
"""
import asyncio
import logging
import re
import sqlite3
import time
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, field_validator

from .admin import json_only
from .auth import (ACCOUNT_COOKIE, DUMMY_HASH, check_new_password, code_hash, code_matches, hash_password,
                   new_code, new_session_token, token_hash, verify_password)
from .mailer import MailError, send_code
from .services import (client_ip, code_cooldown, code_email_limiter, code_ip_limiter, db, error, login_limiter,
                       register_limiter, run, settings, user_from_cookie)

log = logging.getLogger("priisk.account")
router = APIRouter()
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class SupplierRequired(Exception):
    """Нет сессии поставщика."""


async def optional_supplier(request: Request) -> dict | None:
    return await user_from_cookie(request, ACCOUNT_COOKIE, "supplier")


async def current_supplier(request: Request) -> dict:
    user = await optional_supplier(request)
    if user is None:
        raise SupplierRequired()
    return user


def install_account_handlers(app) -> None:
    @app.exception_handler(SupplierRequired)
    async def _need_login(request, exc):
        return error("Войдите в личный кабинет поставщика", 401)


# ------------------------------------------------------------------ страницы

@router.get("/account", include_in_schema=False)
async def account_page(user=Depends(optional_supplier)):
    if user is None:
        return RedirectResponse("/account/login", status_code=303)
    return FileResponse(STATIC_DIR / "account.html")


@router.get("/account/login", include_in_schema=False)
async def account_login_page(user=Depends(optional_supplier)):
    if user is not None:
        return RedirectResponse("/account", status_code=303)
    return FileResponse(STATIC_DIR / "account-login.html")


# ------------------------------------------------------------------ вход и регистрация

class EmailIn(BaseModel):
    email: str = Field(min_length=3, max_length=200)

    @field_validator("email")
    @classmethod
    def clean_email(cls, value: str) -> str:
        value = value.strip().lower()
        if not EMAIL_RE.match(value):
            raise ValueError("Некорректный e-mail")
        return value


class CredentialsIn(EmailIn):
    password: str = Field(min_length=1, max_length=200)


class RegisterIn(CredentialsIn):
    password2: str = Field(min_length=1, max_length=200)
    consent: bool = False


async def _start_session(user: dict, response: Response) -> None:
    token = new_session_token()
    ttl = settings.session_hours * 3600
    await run(db.create_session, token_hash(token), user["id"], ttl)
    response.set_cookie(ACCOUNT_COOKIE, token, max_age=ttl, httponly=True, samesite="lax",
                        secure=settings.cookie_secure, path="/")


MSG_CODE_SENT = "Мы отправили код на {email}. Проверьте почту, в том числе папку «Спам»."
MSG_MAIL_DOWN = "Не удалось отправить письмо. Попробуйте позже."


class CodeIn(EmailIn):
    code: str = Field(min_length=1, max_length=20)

    @field_validator("code")
    @classmethod
    def digits(cls, value: str) -> str:
        value = "".join(value.split())          # «123 456» → «123456»
        if not value.isdigit() or len(value) != 6:
            raise ValueError("Код — 6 цифр из письма")
        return value


class ResetIn(CodeIn):
    password: str = Field(min_length=1, max_length=200)
    password2: str = Field(min_length=1, max_length=200)


class ResendIn(EmailIn):
    purpose: str = Field(pattern="^(register|reset)$")


def _check_passwords(password: str, password2: str):
    if password != password2:
        return error("Пароли не совпадают", 400)
    problem = check_new_password(password)
    return error(problem, 400) if problem else None


def _send_limits(email: str, purpose: str):
    """Не чаще раза в минуту и не больше N писем в час на один адрес."""
    key = f"{purpose}:{email}"
    if not code_cooldown.allow(key):
        return error(f"Код уже отправлен. Повторить можно через {code_cooldown.retry_after(key)} с.", 429)
    if not code_email_limiter.allow(key):
        return error("Слишком много писем на этот адрес. Попробуйте через час.", 429)
    return None


def _in_background(coro, what: str) -> None:
    """Отправить письмо, не дожидаясь SMTP: иначе по времени ответа видно, есть ли аккаунт."""
    async def runner():
        try:
            await coro
        except Exception:
            log.exception("Не ушло письмо: %s", what)
    task = asyncio.create_task(runner())
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


_BACKGROUND: set = set()   # ссылки на задачи, чтобы их не удалил сборщик мусора


async def _mail_code(email: str, purpose: str, password_hash: str | None = None) -> None:
    """Сохранить новый код и отправить письмо. Бросает MailError."""
    code = new_code()
    await run(db.save_code, email, purpose, code_hash(email, purpose, code), settings.code_ttl_min * 60,
              password_hash)
    await run(send_code, email, purpose, code, settings.code_ttl_min, settings)


async def _check_code(email: str, purpose: str, code: str):
    """(запись кода, None) или (None, ответ с ошибкой)."""
    row = await run(db.get_code, email, purpose)
    if row is None or row["expires_at"] < time.time():
        return None, error("Код устарел или не запрашивался — отправьте новый", 400)
    if not code_matches(row["code_hash"], email, purpose, code):
        attempts = await run(db.code_failed, email, purpose)
        left = settings.code_attempts - attempts
        if left <= 0:
            await run(db.expire_code, email, purpose)
            return None, error("Слишком много неверных попыток — отправьте новый код", 400)
        return None, error(f"Неверный код. Осталось попыток: {left}", 400)
    return row, None


@router.post("/account/api/register", dependencies=[Depends(json_only)])
async def register(data: RegisterIn, request: Request):
    """Шаг 1: проверить форму и отправить код на почту. Аккаунт пока не создаётся."""
    if settings.register_attempts > 0 and not register_limiter.allow(f"register:{client_ip(request)}"):
        return error("Слишком много регистраций с вашего адреса. Попробуйте через час.", 429)
    if not data.consent:
        return error("Нужно согласие на обработку персональных данных", 400)
    bad = _check_passwords(data.password, data.password2)
    if bad:
        return bad
    limited = _send_limits(data.email, "register")
    if limited:
        return limited

    existing = await run(db.get_user_by_email, data.email)
    # Хешируем пароль в обеих ветках, чтобы по времени ответа не было видно, занята ли почта
    password_hash = await run(hash_password, data.password)
    try:
        if existing:
            # Почта занята: отвечаем как обычно, а владельцу пишем «вы уже зарегистрированы»
            await run(send_code, data.email, "exists", "", 0, settings)
        else:
            await _mail_code(data.email, "register", password_hash)
    except MailError:
        return error(MSG_MAIL_DOWN, 503)
    return {"status": "ok", "step": "code", "email": data.email, "message": MSG_CODE_SENT.format(email=data.email)}


@router.post("/account/api/register/confirm", dependencies=[Depends(json_only)])
async def register_confirm(data: CodeIn, response: Response):
    """Шаг 2: верный код → аккаунт создан, поставщик сразу вошёл."""
    row, bad = await _check_code(data.email, "register", data.code)
    if bad:
        return bad
    if not row["password_hash"]:
        return error("Начните регистрацию заново", 400)
    try:
        user_id = await run(db.create_user, data.email, row["password_hash"], "", "supplier")
    except sqlite3.IntegrityError:
        await run(db.delete_code, data.email, "register")
        return error("Этот e-mail уже зарегистрирован — войдите", 409)
    await run(db.delete_code, data.email, "register")
    await _start_session({"id": user_id}, response)
    log.info("Зарегистрирован поставщик %s", data.email)
    return {"status": "ok", "user": {"email": data.email}}


@router.post("/account/api/code/resend", dependencies=[Depends(json_only)])
async def resend_code(data: ResendIn, request: Request):
    """Отправить код ещё раз. Ответ одинаковый, есть аккаунт или нет."""
    if not code_ip_limiter.allow(f"code:{client_ip(request)}"):
        return error("Слишком много запросов. Попробуйте через час.", 429)
    limited = _send_limits(data.email, data.purpose)
    if limited:
        return limited
    try:
        if data.purpose == "register":
            if await run(db.get_code, data.email, "register"):       # регистрация начата — новый код
                await _mail_code(data.email, "register")
            elif await run(db.get_user_by_email, data.email):
                await run(send_code, data.email, "exists", "", 0, settings)
        else:
            user = await run(db.get_user_by_email, data.email)
            if user and user["role"] == "supplier" and user["is_active"]:
                _in_background(_mail_code(data.email, "reset"), f"смена пароля {data.email}")
    except MailError:
        return error(MSG_MAIL_DOWN, 503)
    return {"status": "ok", "message": MSG_CODE_SENT.format(email=data.email)}


@router.post("/account/api/password/forgot", dependencies=[Depends(json_only)])
async def password_forgot(data: EmailIn, request: Request):
    """Забыли пароль: код придёт, только если такой поставщик есть, но ответ всегда одинаковый."""
    if not code_ip_limiter.allow(f"code:{client_ip(request)}"):
        return error("Слишком много запросов. Попробуйте через час.", 429)
    limited = _send_limits(data.email, "reset")
    if limited:
        return limited
    user = await run(db.get_user_by_email, data.email)
    if user and user["role"] == "supplier" and user["is_active"]:
        # В фоне и без ошибки в ответе: иначе по времени или ошибке видно, что аккаунт есть
        _in_background(_mail_code(data.email, "reset"), f"смена пароля {data.email}")
    return {"status": "ok", "step": "code", "email": data.email,
            "message": f"Если аккаунт с адресом {data.email} есть, мы отправили на него код."}


@router.post("/account/api/password/reset", dependencies=[Depends(json_only)])
async def password_reset(data: ResetIn, response: Response):
    """Код из письма + новый пароль. Все старые входы закрываются, поставщик входит заново."""
    bad = _check_passwords(data.password, data.password2)
    if bad:
        return bad
    row, bad = await _check_code(data.email, "reset", data.code)
    if bad:
        return bad
    user = await run(db.get_user_by_email, data.email)
    if not user or user["role"] != "supplier" or not user["is_active"]:
        return error("Код устарел или не запрашивался — отправьте новый", 400)
    await run(db.set_password, data.email, await run(hash_password, data.password))   # сбрасывает все сессии
    await run(db.delete_code, data.email, "reset")
    await _start_session(user, response)
    log.info("Поставщик %s сменил пароль по коду из письма", data.email)
    return {"status": "ok", "user": {"email": data.email}}


@router.post("/account/api/login", dependencies=[Depends(json_only)])
async def login(data: CredentialsIn, request: Request, response: Response):
    key = f"account-login:{client_ip(request)}"
    if settings.login_attempts > 0 and not login_limiter.allow(key):
        minutes = max(1, settings.login_window_sec // 60)
        return error(f"Слишком много попыток входа. Попробуйте через {minutes} мин.", 429)

    user = await run(db.get_user_by_email, data.email)
    ok = await run(verify_password, data.password, user["password_hash"] if user else DUMMY_HASH)
    if not user or not ok or not user["is_active"] or user["role"] != "supplier":
        return error("Неверный e-mail или пароль", 401)
    await _start_session(user, response)
    return {"status": "ok", "user": {"email": user["email"]}}


@router.post("/account/api/logout", dependencies=[Depends(json_only)])
async def logout(request: Request, response: Response):
    token = request.cookies.get(ACCOUNT_COOKIE)
    if token:
        await run(db.delete_session, token_hash(token))
    response.delete_cookie(ACCOUNT_COOKIE, path="/")
    return {"status": "ok"}


@router.get("/account/api/me")
async def me(user=Depends(current_supplier)):
    return {"status": "ok", "user": {"email": user["email"]}}


# ------------------------------------------------------------------ мои заявки

def _target(r: dict) -> str:
    return r["solution_name"] if r["mode"] == "implementation" else (r["new_solution"] or {}).get("name", "")


def _public(r: dict) -> dict:
    """Заявка глазами поставщика — без внутренней заметки, дублей и данных модераторов."""
    return {
        "id": r["id"], "created_at": r["created_at"], "updated_at": r["updated_at"],
        "status": r["status"], "mode": r["mode"], "url": r["url"],
        "product": r["product"], "vendor": r["vendor"], "result": r["result"], "ugt": r["ugt"],
        "target": _target(r), "solution_id": r["solution_id"], "new_solution": r["new_solution"],
        "reply": r["reply"], "review_at": r.get("review_at"), "decided_at": r["decided_at"],
        "resubmit_of": r.get("resubmit_of"),
    }


async def own_request(request_id: int, user: dict) -> dict | None:
    """Заявка, только если она принадлежит этому поставщику (защита от перебора чужих номеров)."""
    r = await run(db.get_request, request_id)
    if r is None or r.get("supplier_id") != user["id"]:
        return None
    return r


@router.get("/account/api/requests")
async def my_requests(user=Depends(current_supplier)):
    rows = await run(db.list_requests, None, None, user["id"])
    counts = await run(db.counts, user["id"])
    # Какие отклонённые уже отправлены повторно — чтобы не предлагать «исправить» дважды
    resubmitted = {r.get("resubmit_of") for r in rows if r.get("resubmit_of")}
    items = []
    for r in rows:
        item = _public(r)
        item["resubmitted"] = r["id"] in resubmitted
        items.append(item)
    return {"status": "ok", "requests": items, "counts": counts}


@router.get("/account/api/requests/{request_id}")
async def my_request(request_id: int, user=Depends(current_supplier)):
    r = await own_request(request_id, user)
    if r is None:
        return error("Заявка не найдена", 404)
    events = await run(db.events, request_id, True)
    history = [{"action": e["action"], "details": e["details"], "created_at": e["created_at"],
                # кто именно из модераторов — поставщику не показываем
                "by": "Вы" if e["user_role"] == "supplier" else ("Модератор" if e["user_role"] else "")}
               for e in events]
    return {"status": "ok", "request": _public(r), "history": history}


@router.post("/account/api/requests/{request_id}/withdraw", dependencies=[Depends(json_only)])
async def withdraw(request_id: int, user=Depends(current_supplier)):
    r = await own_request(request_id, user)
    if r is None:
        return error("Заявка не найдена", 404)
    if r["status"] == "withdrawn":
        return error("Заявка уже отозвана", 409)
    if not await run(db.withdraw, request_id, user["id"]):
        return error("Отозвать можно только новую заявку — модератор уже начал её проверку", 409)
    return {"status": "ok", "request": _public(await run(db.get_request, request_id))}
