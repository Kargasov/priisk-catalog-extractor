"""Общие объекты приложения: настройки, база, каталог, ограничители запросов.

Их используют и публичная часть (main.py), и админ-панель (admin.py).
"""
import asyncio
import functools
import logging

from fastapi.responses import JSONResponse

from .auth import token_hash
from .catalog import Catalog, CatalogError, CatalogService
from .config import get_settings
from .db import Database
from .matcher import Matcher
from .ratelimit import RateLimiter

log = logging.getLogger("priisk")

MSG_CATALOG_DOWN = "Каталог priisk.pro сейчас недоступен"

settings = get_settings()
limiter = RateLimiter(settings.rate_limit_requests, settings.rate_limit_window_sec)
# Попытки входа в админку с одного IP (login_attempts = 0 — без ограничения)
login_limiter = RateLimiter(settings.login_attempts, settings.login_window_sec)
register_limiter = RateLimiter(settings.register_attempts, 3600)
code_ip_limiter = RateLimiter(10, 3600)                                  # запросов кода с одного IP в час
code_cooldown = RateLimiter(1, settings.code_resend_sec)                 # одно письмо на адрес раз в минуту
code_email_limiter = RateLimiter(settings.codes_per_hour, 3600)          # и не больше N писем на адрес в час
catalog_service = CatalogService(
    settings.catalog_url, settings.catalog_ttl_sec,
    settings.catalog_cache_path, settings.fetch_timeout_sec,
)
db = Database(settings.db_path)


def error(message: str, status_code: int, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"status": "error", "message": message}, status_code=status_code, headers=headers)


async def run(func, *args, **kwargs):
    """Вызов синхронной функции (например, базы) в отдельном потоке, чтобы не тормозить сервер."""
    return await asyncio.to_thread(functools.partial(func, *args, **kwargs))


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


async def user_from_cookie(request, cookie: str, role: str) -> dict | None:
    """Пользователь по cookie сессии — только если у него нужная роль."""
    token = request.cookies.get(cookie)
    if not token:
        return None
    user = await run(db.session_user, token_hash(token))
    return user if user and user["role"] == role else None


def client_ip(request) -> str:
    if settings.trust_proxy:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"
