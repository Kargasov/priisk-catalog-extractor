"""FastAPI-приложение: форма, извлечение данных, подбор решения в каталоге, отправка заявки."""
import asyncio
import logging
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from .catalog import MAIN_TYPE_LABELS, POINT_SUB_LABELS, Catalog, CatalogError, CatalogService
from .config import Settings, get_settings
from .mailer import MailError, send_submission
from .matcher import Matcher, build_query, find_duplicates
from .parser import INDUSTRY_DEFAULT, FetchError, extract_card
from .ratelimit import RateLimiter

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("priisk")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

MSG_BAD_URL = "Введите корректный адрес, начинающийся с http:// или https://"
MSG_FETCH_FAILED = "Не удалось загрузить страницу по указанному URL"
MSG_MAIL_FAILED = "Не удалось отправить карточку. Попробуйте позже"
MSG_TOO_MANY = "Слишком много запросов. Попробуйте позже"
MSG_SENT = "Карточка отправлена на согласование"
MSG_CATALOG_DOWN = "Каталог priisk.pro сейчас недоступен"

app = FastAPI(title="Прииск: извлечение карточки ИИ-решения", version="2.0.0")

_settings = get_settings()
limiter = RateLimiter(_settings.rate_limit_requests, _settings.rate_limit_window_sec)
catalog_service = CatalogService(
    _settings.catalog_url, _settings.catalog_ttl_sec,
    _settings.catalog_cache_path, _settings.fetch_timeout_sec,
)
def get_matcher(catalog: Catalog) -> Matcher:
    """Matcher строится один раз на каждую загруженную версию каталога."""
    matcher = getattr(catalog, "_matcher", None)
    if matcher is None:
        matcher = Matcher(catalog.solutions)
        catalog._matcher = matcher
    return matcher


async def get_catalog() -> Catalog | None:
    try:
        return await catalog_service.get()
    except CatalogError as exc:
        log.warning("%s: %s", MSG_CATALOG_DOWN, exc)
        return None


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


class SubmitIn(UrlIn):
    # Без mode сервис сам разберёт сайт и выберет вариант (поведение из ТЗ)
    mode: Literal["implementation", "new_solution"] | None = None
    solution_id: str | None = Field(default=None, max_length=100)
    implementation: ImplementationIn | None = None
    solution: SolutionIn | None = None


FIELD_NAMES = {
    "url": "ссылка", "name": "название", "ugt": "УГТ", "industry": "отрасль",
    "main_type": "тип", "point_sub": "подтип", "vendor": "компания", "result": "описание",
    "short_desc": "краткое описание", "full_desc": "полное описание", "direction": "направление",
}


def error(message: str, status_code: int, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"status": "error", "message": message}, status_code=status_code, headers=headers)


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

def client_ip(request: Request, settings: Settings) -> str:
    if settings.trust_proxy:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def rate_limited(scope: str):
    """Зависимость FastAPI: возвращает None или готовый ответ 429."""
    def dependency(request: Request, settings: Settings = Depends(get_settings)):
        key = f"{scope}:{client_ip(request, settings)}"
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
    limited=Depends(rate_limited("extract")),
    settings: Settings = Depends(get_settings),
):
    """Шаг 1: скачать сайт, извлечь данные и подобрать похожие решения каталога."""
    if limited:
        return limited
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
    limited=Depends(rate_limited("submit")),
    settings: Settings = Depends(get_settings),
):
    """Шаг 2: отправить заявку на почту.

    {"url": "..."}  — разобрать сайт и отправить автоматически (как в ТЗ);
    {"url", "mode": "implementation", "solution_id", "implementation"}  — реализация в решение;
    {"url", "mode": "new_solution", "implementation", "solution"}       — новое решение.
    """
    if limited:
        return limited

    catalog = await get_catalog()
    submission = {"url": data.url}

    if data.mode is None:  # автоматический режим
        parsed = await _extract(data.url, settings)
        if isinstance(parsed, JSONResponse):
            return parsed
        card, page_text = parsed
        a = analyze(card, page_text, catalog, settings.match_threshold)
        impl = {k: a["implementation"][k] for k in ("name", "vendor", "result", "ugt")}
        submission.update(implementation=impl, duplicates=a["duplicates"])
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

    try:
        await asyncio.to_thread(send_submission, submission, settings)
    except MailError:
        return error(MSG_MAIL_FAILED, 502)

    return {"status": "ok", "message": MSG_SENT, "mode": submission["mode"]}
