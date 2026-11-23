"""Загрузка конфигурации.

Порядок: значения по умолчанию -> config.json -> переменные окружения.
Переменные окружения имеют наивысший приоритет (удобно для Docker).
"""
import json
import logging
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    smtp_host: str = "smtp.yandex.ru"
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_password: str = ""
    recipient_email: str = "catalog@priisk.pro"
    # Если true — письмо не отправляется, а пишется в лог (для отладки без почты)
    mail_dry_run: bool = False
    # Ограничение частоты запросов
    rate_limit_requests: int = 10
    rate_limit_window_sec: int = 3600
    # Брать IP клиента из X-Forwarded-For (включать только за доверенным прокси)
    trust_proxy: bool = False
    # Параметры скачивания страниц
    fetch_timeout_sec: float = 30.0
    max_page_bytes: int = 5 * 1024 * 1024
    # Каталог priisk.pro: откуда читать, как часто обновлять, где хранить копию
    catalog_url: str = "https://priisk.pro"
    catalog_ttl_sec: int = 600
    catalog_cache_path: str = str(BASE_DIR / "data" / "catalog_cache.json")
    # С какого сходства решение каталога считается подходящим (0..1)
    match_threshold: float = 0.18


# Имя поля -> имя переменной окружения
_ENV_MAP = {
    "smtp_host": "SMTP_HOST",
    "smtp_port": "SMTP_PORT",
    "smtp_user": "SMTP_USER",
    "smtp_password": "SMTP_PASSWORD",
    "recipient_email": "RECIPIENT_EMAIL",
    "mail_dry_run": "MAIL_DRY_RUN",
    "rate_limit_requests": "RATE_LIMIT_REQUESTS",
    "rate_limit_window_sec": "RATE_LIMIT_WINDOW_SEC",
    "trust_proxy": "TRUST_PROXY",
    "fetch_timeout_sec": "FETCH_TIMEOUT_SEC",
    "max_page_bytes": "MAX_PAGE_BYTES",
    "catalog_url": "CATALOG_URL",
    "catalog_ttl_sec": "CATALOG_TTL_SEC",
    "catalog_cache_path": "CATALOG_CACHE_PATH",
    "match_threshold": "MATCH_THRESHOLD",
}


def _cast(field: str, value):
    """Приводит значение к типу поля Settings."""
    default = getattr(Settings, field)
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if isinstance(default, int):
        return int(value)
    if isinstance(default, float):
        return float(value)
    return str(value)


def load_settings(config_path: str | None = None) -> Settings:
    values: dict = {}

    path = Path(config_path or os.getenv("CONFIG_PATH", BASE_DIR / "config.json"))
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            values.update({k: v for k, v in data.items() if k in _ENV_MAP})
        except (OSError, json.JSONDecodeError) as exc:
            log.error("Не удалось прочитать %s: %s", path, exc)
    else:
        log.info("Файл конфигурации %s не найден, используются переменные окружения", path)

    for field, env_name in _ENV_MAP.items():
        env_value = os.getenv(env_name)
        if env_value not in (None, ""):
            values[field] = env_value

    return Settings(**{k: _cast(k, v) for k, v in values.items()})


@lru_cache
def get_settings() -> Settings:
    return load_settings()
