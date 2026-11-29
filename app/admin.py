"""Админ-панель модератора: страницы и API (/admin/...).

Все запросы к /admin/api, кроме входа, требуют сессии модератора.
Изменяющие запросы принимаются только с Content-Type: application/json —
вместе с cookie SameSite=Lax это защищает от подделки запросов с чужих сайтов (CSRF):
обычная HTML-форма на чужом сайте не может отправить JSON.
"""
import logging
from datetime import datetime
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from .auth import DUMMY_HASH, SESSION_COOKIE, new_session_token, token_hash, verify_password
from .catalog import type_label
from .export import apply_requests, build_catalog_js, build_preview, snippet_for
from .services import (MSG_CATALOG_DOWN, catalog_service, client_ip, db, error, get_catalog,
                       login_limiter, run, settings, user_from_cookie)

log = logging.getLogger("priisk.admin")
router = APIRouter()
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class AuthRequired(Exception):
    """Нет сессии или она истекла."""


# ------------------------------------------------------------------ вход

async def optional_user(request: Request) -> dict | None:
    """Модератор по cookie. Поставщик с такой cookie сюда не пройдёт."""
    return await user_from_cookie(request, SESSION_COOKIE, "moderator")


async def current_user(request: Request) -> dict:
    user = await optional_user(request)
    if user is None:
        raise AuthRequired()
    return user


def json_only(request: Request) -> None:
    """Изменяющие запросы — только JSON (защита от CSRF через HTML-формы)."""
    if not request.headers.get("content-type", "").startswith("application/json"):
        raise WrongContentType()


class WrongContentType(Exception):
    pass


def install_handlers(app) -> None:
    @app.exception_handler(AuthRequired)
    async def _auth(request, exc):
        return error("Войдите в админ-панель", 401)

    @app.exception_handler(WrongContentType)
    async def _ctype(request, exc):
        return error("Ожидался JSON", 415)


class LoginIn(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    password: str = Field(min_length=1, max_length=200)


@router.get("/admin", include_in_schema=False)
async def admin_page(user=Depends(optional_user)):
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    return FileResponse(STATIC_DIR / "admin.html")


@router.get("/admin/login", include_in_schema=False)
async def admin_login_page(user=Depends(optional_user)):
    if user is not None:
        return RedirectResponse("/admin", status_code=303)
    return FileResponse(STATIC_DIR / "admin-login.html")


@router.post("/admin/api/login", dependencies=[Depends(json_only)])
async def login(data: LoginIn, request: Request, response: Response):
    key = f"admin-login:{client_ip(request)}"
    if settings.login_attempts > 0 and not login_limiter.allow(key):
        minutes = max(1, settings.login_window_sec // 60)
        return error(f"Слишком много попыток входа. Попробуйте через {minutes} мин.", 429)

    user = await run(db.get_user_by_email, data.email)
    # Проверяем пароль даже для несуществующего логина — чтобы по времени ответа
    # нельзя было узнать, есть ли такой модератор
    ok = await run(verify_password, data.password, user["password_hash"] if user else DUMMY_HASH)
    if not user or not ok or not user["is_active"] or user["role"] != "moderator":
        log.warning("Неудачный вход: %s с %s", data.email, client_ip(request))
        return error("Неверный логин или пароль", 401)

    token = new_session_token()
    ttl = settings.session_hours * 3600
    await run(db.create_session, token_hash(token), user["id"], ttl)
    resp = {"status": "ok", "user": {"email": user["email"], "name": user["name"]}}
    response.set_cookie(SESSION_COOKIE, token, max_age=ttl, httponly=True, samesite="lax",
                        secure=settings.cookie_secure, path="/")
    log.info("Вход модератора %s", user["email"])
    return resp


@router.post("/admin/api/logout", dependencies=[Depends(json_only)])
async def logout(request: Request, response: Response):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        await run(db.delete_session, token_hash(token))
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"status": "ok"}


@router.get("/admin/api/me")
async def me(user=Depends(current_user)):
    return {"status": "ok", "user": user}


# ------------------------------------------------------------------ заявки

def _light(r: dict) -> dict:
    """Строка для таблицы заявок."""
    new = r["new_solution"] or {}
    return {
        "id": r["id"], "created_at": r["created_at"], "mode": r["mode"], "status": r["status"],
        "product": r["product"], "vendor": r["vendor"], "supplier_email": r.get("supplier_email"),
        "target": r["solution_name"] if r["mode"] == "implementation" else new.get("name", ""),
        "score": r["score"], "duplicate": bool(r["duplicates"]),
    }


@router.get("/admin/api/requests")
async def list_requests(status: str | None = None, q: str | None = None, user=Depends(current_user)):
    if status not in (None, "", "new", "review", "approved", "rejected", "withdrawn"):
        return error("Неизвестный статус", 400)
    rows = await run(db.list_requests, status or None, (q or "").strip()[:100] or None)
    counts = await run(db.counts)
    return {"status": "ok", "requests": [_light(r) for r in rows], "counts": counts}


async def _detail(request_id: int) -> dict | None:
    r = await run(db.get_request, request_id)
    if r is None:
        return None
    r["events"] = await run(db.events, request_id)
    if r["new_solution"]:
        ns = r["new_solution"]
        r["new_solution"]["type_label"] = type_label(ns.get("main_type"), ns.get("point_sub"))
    r["snippet"] = snippet_for(r) if r["status"] == "approved" else None
    return r


@router.get("/admin/api/requests/{request_id}")
async def get_request(request_id: int, user=Depends(current_user)):
    r = await _detail(request_id)
    if r is None:
        return error("Заявка не найдена", 404)
    return {"status": "ok", "request": r}


@router.get("/admin/api/solutions")
async def solutions(user=Depends(current_user)):
    """Все решения каталога — чтобы модератор мог перенести продукт в любое."""
    catalog = await get_catalog()
    if catalog is None:
        return error(MSG_CATALOG_DOWN, 503)
    items = [{"id": s["id"], "name": s["name"], "industry": s["industry"], "direction": s["direction"],
              "type_label": s["type_label"], "ugt": s["ugt"]} for s in catalog.solutions]
    summary = catalog.summary()
    return {"status": "ok", "solutions": items, "industries": summary["industries"],
            "directions": summary["directions"]}


class NewSolutionEdit(BaseModel):
    name: str = Field(min_length=1, max_length=300)
    short_desc: str = Field(default="", max_length=300)
    full_desc: str = Field(default="", max_length=3000)
    industry: str = Field(min_length=1, max_length=100)
    direction: str = Field(default="", max_length=150)
    main_type: Literal["point", "agent", "platform"]
    point_sub: Literal["analytical", "perceptual", "generative", "recommendation"] | None = None
    ugt: int = Field(ge=1, le=9)


class RequestEdit(BaseModel):
    product: str = Field(min_length=1, max_length=300)
    vendor: str = Field(default="", max_length=200)
    result: str = Field(default="", max_length=1000)
    ugt: int = Field(ge=1, le=9)
    internal_note: str = Field(default="", max_length=2000)        # видят только модераторы
    solution_id: str | None = Field(default=None, max_length=100)   # для реализации
    new_solution: NewSolutionEdit | None = None                     # для нового решения


@router.patch("/admin/api/requests/{request_id}", dependencies=[Depends(json_only)])
async def edit_request(request_id: int, data: RequestEdit, user=Depends(current_user)):
    r = await run(db.get_request, request_id)
    if r is None:
        return error("Заявка не найдена", 404)
    if r["status"] == "withdrawn":
        return error("Поставщик отозвал заявку — менять её нельзя", 409)
    if r["status"] not in ("new", "review"):
        # у решённой заявки можно поправить только внутреннюю заметку
        await run(db.update_request, request_id, {"internal_note": data.internal_note}, user["id"])
        return {"status": "ok", "request": await _detail(request_id)}

    fields = data.model_dump(include={"product", "vendor", "result", "ugt", "internal_note"})
    if r["mode"] == "implementation":
        if data.solution_id and data.solution_id != r["solution_id"]:
            catalog = await get_catalog()
            if catalog is None:
                return error(MSG_CATALOG_DOWN, 503)
            sol = catalog.by_id.get(data.solution_id)
            if sol is None:
                return error("Такого решения нет в каталоге", 400)
            fields.update(solution_id=sol["id"], solution_name=sol["name"])
    elif data.new_solution is not None:
        ns = data.new_solution.model_dump()
        if ns["main_type"] == "point" and not ns["point_sub"]:
            return error("Для точечного решения выберите подтип", 400)
        if ns["main_type"] != "point":
            ns["point_sub"] = None
        fields["new_solution"] = ns

    await run(db.update_request, request_id, fields, user["id"])
    return {"status": "ok", "request": await _detail(request_id)}


class StatusIn(BaseModel):
    status: Literal["new", "review", "approved", "rejected"]
    reply: str = Field(default="", max_length=1000)   # ответ поставщику — он его увидит


@router.post("/admin/api/requests/{request_id}/status", dependencies=[Depends(json_only)])
async def change_status(request_id: int, data: StatusIn, user=Depends(current_user)):
    r = await run(db.get_request, request_id)
    if r is None:
        return error("Заявка не найдена", 404)
    if r["status"] == "withdrawn":
        return error("Поставщик отозвал заявку — менять её статус нельзя", 409)
    reply = data.reply.strip()
    if data.status == "rejected" and not reply:
        return error("Укажите причину отказа — поставщик её увидит", 400)
    if data.status == "approved":
        if r["mode"] == "implementation" and not r["solution_id"]:
            return error("Выберите решение каталога для реализации", 400)
        if r["mode"] == "new_solution" and not r["new_solution"]:
            return error("Заполните данные нового решения", 400)
    await run(db.set_status, request_id, data.status, reply, user["id"])
    log.info("Заявка %s: %s (%s)", request_id, data.status, user["email"])
    return {"status": "ok", "request": await _detail(request_id)}


# ------------------------------------------------------------------ выгрузка (вариант Б)

def _fmt_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M") if ts else "—"


async def _export_data():
    catalog = await get_catalog()
    if catalog is None or not catalog.raw:
        return None, None
    approved = await run(db.approved_requests)
    return catalog, approved


@router.get("/admin/api/export/summary")
async def export_summary(user=Depends(current_user)):
    catalog, approved = await _export_data()
    if catalog is None:
        return error(MSG_CATALOG_DOWN + " — выгрузка невозможна", 503)
    _, changes = apply_requests(catalog.raw, approved)
    added_solutions = sum(1 for c in changes if c["ok"] and c["kind"] == "new_solution")
    added_impls = sum(1 for c in changes if c["ok"])
    return {
        "status": "ok",
        "site": {"solutions": len(catalog.solutions),
                 "implementations": sum(len(s["examples"]) for s in catalog.solutions),
                 "read_at": _fmt_ts(catalog.fetched_at), "source": catalog.source},
        "export": {"solutions": len(catalog.solutions) + added_solutions,
                   "implementations": sum(len(s["examples"]) for s in catalog.solutions) + added_impls},
        "changes": changes,
        "preview": build_preview(catalog.raw, approved),
    }


@router.get("/admin/api/export/catalog.js")
async def export_file(user=Depends(current_user)):
    catalog, approved = await _export_data()
    if catalog is None:
        return error(MSG_CATALOG_DOWN + " — выгрузка невозможна", 503)
    note = "" if catalog.source == "live" else " (копия каталога: сайт был недоступен)"
    text = build_catalog_js(catalog.raw, approved, note)
    return Response(text, media_type="text/javascript; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="catalog.js"'})


@router.post("/admin/api/catalog/refresh", dependencies=[Depends(json_only)])
async def refresh_catalog(user=Depends(current_user)):
    try:
        await catalog_service.refresh()
    except Exception as exc:  # сайт недоступен и копии нет
        log.warning("Обновление каталога не удалось: %s", exc)
        return error(MSG_CATALOG_DOWN, 503)
    return await export_summary(user)
