"""FastAPI-приложение: форма, извлечение данных, подбор решения в каталоге, отправка заявки."""
import asyncio
import logging
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from .auth import hash_password
from .catalog import MAIN_TYPE_LABELS, POINT_SUB_LABELS, Catalog
from .config import Settings, get_settings
from .mailer import MailError, send_submission
from .matcher import build_query, find_duplicates
from .parser import INDUSTRY_DEFAULT, FetchError, extract_card
from .services import (MSG_CATALOG_DOWN, catalog_service, client_ip, db, error, get_catalog,  # noqa: F401
                       get_matcher, limiter, run)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("priisk")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

MSG_BAD_URL = "Введите корректный адрес, начинающийся с http:// или https://"
MSG_FETCH_FAILED = "Не удалось загрузить страницу по указанному URL"
MSG_TOO_MANY = "Слишком много запросов. Попробуйте позже"
MSG_SENT = "Карточка отправлена на согласование"
MSG_SAVE_FAILED = "Не удалось сохранить заявку. Попробуйте позже"

app = FastAPI(title="Прииск: извлечение карточки ИИ-решения", version="3.0.0")

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",            # браузер не «угадывает» тип файла
    "X-Frame-Options": "DENY",                       # страницы нельзя встроить в чужой сайт (кликджекинг)
    "Content-Security-Policy": "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'",
    "Referrer-Policy": "same-origin",                # адреса заявок не уходят на чужие сайты
}


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if request.url.path.startswith(("/admin", "/account")):
        response.headers["Cache-Control"] = "no-store"   # личные данные не оседают в кеше браузера
    return response


@app.on_event("startup")
def startup() -> None:
    """Создаёт таблицы базы и, если модераторов ещё нет, первого из настроек."""
    s = get_settings()
    db.init()
    if s.admin_email and s.admin_password and db.count_users() == 0:
        db.create_user(s.admin_email, hash_password(s.admin_password), "Администратор")
        log.info("Создан первый модератор %s (из настроек admin_email/admin_password)", s.admin_email)


# ------------------------------------------------------------------ модели

def _validate_url(value: str) -> str:
    value = value.strip()
    if not value.lower().startswith(("http://", "https://")) or len(value) < 11:
        raise ValueError(MSG_BAD_URL)
    return value


class UrlIn(BaseModel):
    url: str = Field(max_length=2048)

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str) -> str:
        return _validate_url(value)


class ImplementationIn(BaseModel):
    """Продукт поставщика — реализация в каталоге."""
    name: str = Field(min_length=1, max_length=300)
    vendor: str = Field(default="", max_length=200)
    result: str = Field(default="", max_length=1000)
    ugt: int = Field(ge=1, le=9)


class SolutionIn(BaseModel):
    """Новое ИИ-решение (класс задачи) — когда подходящего в каталоге нет."""
    name: str = Field(min_length=1, max_length=300)
    short_desc: str = Field(default="", max_length=300)
    full_desc: str = Field(default="", max_length=3000)
    industry: str = Field(min_length=1, max_length=100)
    direction: str = Field(default="", max_length=150)
    main_type: str                  # point | agent | platform
    point_sub: str | None = None    # только для точечных: analytical | perceptual | ...
    ugt: int = Field(ge=1, le=9)

    @field_validator("main_type")
    @classmethod
    def check_main_type(cls, value: str) -> str:
        if value not in MAIN_TYPE_LABELS:
            raise ValueError("Неизвестный тип решения")
        return value

    @model_validator(mode="after")
    def check_point_sub(self):
        if self.main_type == "point":
            if self.point_sub not in POINT_SUB_LABELS:
                raise ValueError("Для точечного решения выберите подтип")
        else:
            self.point_sub = None   # у агентов и платформ подтипа нет
        return self


class MatchIn(BaseModel):
    """Решение, которое форма показала поставщику (для модератора, справочно)."""
    id: str = Field(max_length=100)
    score: float = Field(ge=0, le=1)


class SubmitIn(UrlIn):
    # Без mode сервис сам разберёт сайт и выберет вариант (поведение из ТЗ)
    mode: Literal["implementation", "new_solution"] | None = None
    matches: list[MatchIn] = Field(default_factory=list, max_length=5)
    solution_id: str | None = Field(default=None, max_length=100)
    implementation: ImplementationIn | None = None
    solution: SolutionIn | None = None
    resubmit_of: int | None = Field(default=None, ge=1)   # исправленная отклонённая заявка


FIELD_NAMES = {
    "url": "ссылка", "name": "название", "ugt": "УГТ", "industry": "отрасль",
    "main_type": "тип", "point_sub": "подтип", "vendor": "компания", "result": "описание",
    "short_desc": "краткое описание", "full_desc": "полное описание", "direction": "направление",
}


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    errors = exc.errors()
    fields = {str(e["loc"][-1]) for e in errors}
    if fields == {"url"}:
        return error(MSG_BAD_URL, 400)
    # Наши собственные проверки (например, «выберите подтип») — показываем их текст
    for e in errors:
        if e.get("type") == "value_error" and e["loc"][-1] in ("solution", "main_type"):
            return error(str(e["msg"]).removeprefix("Value error, "), 400)
    names = sorted(FIELD_NAMES.get(f, f) for f in fields)
    return error("Проверьте заполнение полей: " + ", ".join(names), 400)


# ------------------------------------------------------------------ rate limit

def rate_limited(scope: str):
    """Зависимость FastAPI: возвращает None или готовый ответ 429."""
    def dependency(request: Request):
        key = f"{scope}:{client_ip(request)}"
        if limiter.allow(key):
            return None
        log.warning("Rate limit: %s", key)
        return error(MSG_TOO_MANY, 429, {"Retry-After": str(limiter.retry_after(key))})
    return dependency


# ------------------------------------------------------------------ логика

async def _extract(url: str, settings: Settings):
    try:
        return await extract_card(url, settings.fetch_timeout_sec, settings.max_page_bytes)
    except FetchError as exc:
        log.info("Не удалось загрузить %s: %s", url, exc)
        return error(MSG_FETCH_FAILED, 422)
    except Exception:
        log.exception("Ошибка разбора %s", url)
        return error("Не удалось извлечь данные со страницы", 422)


def analyze(card: dict, page_text: str, catalog: Catalog | None, threshold: float) -> dict:
    """Сопоставляет продукт с каталогом и готовит черновики полей для формы."""
    detected_industry = None if card["industry"] == INDUSTRY_DEFAULT else card["industry"]
    matches, duplicates = [], []
    if catalog is not None:
        matches = get_matcher(catalog).match(build_query(card, page_text), detected_industry)
        duplicates = find_duplicates(catalog.solutions, card["source_url"], card["name"])
    for m in matches:
        m["recommended"] = m["score"] >= threshold
    best = matches[0] if matches and matches[0]["recommended"] else None

    industry = card["industry"]
    if industry == INDUSTRY_DEFAULT and best:
        industry = best["industry"].split(",")[0].strip()

    return {
        "implementation": {
            "name": card["name"],
            "vendor": card["vendor"],
            "result": card["description"],
            "link": card["source_url"],
            "ugt": card["ugt"],
            "ugt_reason": card["ugt_reason"],
        },
        "solution_draft": {
            "name": card["name"],
            "short_desc": card["description"],
            "full_desc": card["full_description"],
            "industry": industry,
            "direction": best["direction"] if best else "",
            "main_type": card["main_type"],
            "point_sub": card["point_sub"],
            "ugt": card["ugt"],
        },
        "matches": matches,
        "duplicates": duplicates,
        "suggestion": {"mode": "implementation", "solution_id": best["id"]} if best
        else {"mode": "new_solution", "solution_id": None},
        "keywords": card["keywords"],
    }


def _solution_public(s: dict) -> dict:
    return {k: s[k] for k in ("id", "name", "industry", "direction", "type_label", "ugt")}


# ------------------------------------------------------------------ эндпоинты

@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/catalog")
async def catalog_info():
    """Сводка каталога: отрасли, направления, типы (для формы и отладки)."""
    catalog = await get_catalog()
    if catalog is None:
        return error(MSG_CATALOG_DOWN, 503)
    return {"status": "ok", "catalog": catalog.summary()}


@app.post("/extract")
async def extract(
    data: UrlIn,
    request: Request,
    limited=Depends(rate_limited("extract")),
    settings: Settings = Depends(get_settings),
):
    """Шаг 1: скачать сайт, извлечь данные и подобрать похожие решения каталога."""
    if limited:
        return limited
    # Скачивать чужие сайты сервис будет только для вошедшего поставщика
    if await optional_supplier(request) is None:
        return error("Войдите в личный кабинет поставщика", 401)
    parsed, catalog = await asyncio.gather(_extract(data.url, settings), get_catalog())
    if isinstance(parsed, JSONResponse):
        return parsed
    card, page_text = parsed

    result = analyze(card, page_text, catalog, settings.match_threshold)
    result["status"] = "ok"
    if catalog is None:
        result["catalog"] = {"available": False}
        result["warning"] = MSG_CATALOG_DOWN + " — можно предложить только новое ИИ-решение"
    else:
        result["catalog"] = catalog.summary()
    return result


@app.post("/submit")
async def submit(
    data: SubmitIn,
    request: Request,
    limited=Depends(rate_limited("submit")),
    settings: Settings = Depends(get_settings),
):
    """Шаг 2: сохранить заявку в базу и уведомить модератора письмом.

    {"url": "..."}  — разобрать сайт и отправить автоматически (как в ТЗ);
    {"url", "mode": "implementation", "solution_id", "implementation"}  — реализация в решение;
    {"url", "mode": "new_solution", "implementation", "solution"}       — новое решение.
    """
    if limited:
        return limited
    # Заявки принимаются только от вошедшего поставщика — чтобы он видел их статус в кабинете
    supplier = await optional_supplier(request)
    if supplier is None:
        return error("Войдите в личный кабинет поставщика, чтобы отправить заявку", 401)
    if data.resubmit_of is not None:
        old = await own_request(data.resubmit_of, supplier)
        if old is None:
            return error("Исходная заявка не найдена", 404)
        if old["status"] != "rejected":
            return error("Повторно отправить можно только отклонённую заявку", 409)

    catalog = await get_catalog()
    submission = {"url": data.url, "supplier_email": supplier["email"]}

    if data.mode is None:  # автоматический режим
        parsed = await _extract(data.url, settings)
        if isinstance(parsed, JSONResponse):
            return parsed
        card, page_text = parsed
        a = analyze(card, page_text, catalog, settings.match_threshold)
        impl = {k: a["implementation"][k] for k in ("name", "vendor", "result", "ugt")}
        submission.update(implementation=impl, duplicates=a["duplicates"],
                          matches=[{k: m[k] for k in ("id", "name", "score")} for m in a["matches"]])
        if a["suggestion"]["mode"] == "implementation":
            sol = catalog.by_id[a["suggestion"]["solution_id"]]
            submission.update(mode="implementation", solution=_solution_public(sol),
                              score=a["matches"][0]["score"])
        else:
            submission.update(mode="new_solution", solution=a["solution_draft"])
    else:
        if data.implementation is None:
            return error("Не заполнены данные о продукте", 400)
        submission["implementation"] = data.implementation.model_dump()
        submission["mode"] = data.mode
        if data.mode == "implementation":
            if catalog is None:
                return error(MSG_CATALOG_DOWN + ". Попробуйте позже", 503)
            sol = catalog.by_id.get(data.solution_id or "")
            if sol is None:
                return error("Выбранное ИИ-решение не найдено в каталоге", 400)
            submission["solution"] = _solution_public(sol)
        else:
            if data.solution is None:
                return error("Не заполнены данные нового ИИ-решения", 400)
            submission["solution"] = data.solution.model_dump()
        if catalog is not None:
            submission["duplicates"] = find_duplicates(
                catalog.solutions, data.url, data.implementation.name)
            # Какие решения форма показала поставщику — модератору для справки
            submission["matches"] = [
                {"id": m.id, "name": catalog.by_id[m.id]["name"], "score": round(m.score, 3)}
                for m in data.matches if m.id in catalog.by_id
            ]
            if data.mode == "implementation":
                chosen = [m for m in submission["matches"] if m["id"] == data.solution_id]
                submission["score"] = chosen[0]["score"] if chosen else None

    # 1. Заявка сохраняется в базу — с этого момента она не потеряется
    try:
        request_id = await run(db.add_request, submission, supplier["id"], data.resubmit_of)
    except Exception:
        log.exception("Не удалось сохранить заявку %s", data.url)
        return error(MSG_SAVE_FAILED, 500)

    # 2. Письмо — уведомление модератору. Если почта не работает, заявка всё равно в админке.
    submission["admin_url"] = f"{settings.admin_base_url.rstrip('/')}/admin#request-{request_id}"
    try:
        await asyncio.to_thread(send_submission, submission, settings)
    except MailError:
        log.warning("Заявка %s сохранена, но письмо модератору не ушло", request_id)

    return {"status": "ok", "message": MSG_SENT, "mode": submission["mode"], "request_id": request_id}


# Админ-панель — в отдельном модуле
from .admin import install_handlers, router as admin_router  # noqa: E402
from .account import install_account_handlers, own_request, optional_supplier  # noqa: E402
from .account import router as account_router  # noqa: E402

app.include_router(admin_router)
app.include_router(account_router)
install_handlers(app)
install_account_handlers(app)
