"""Вход модераторов: хеширование паролей и сессии.

Пароли не хранятся в открытом виде: в базе лежит PBKDF2-SHA256 со случайной
«солью» и 200 000 повторений (стандартная библиотека Python, без зависимостей).
После входа браузер получает случайный токен в cookie (HttpOnly — недоступен
JavaScript), а в базе хранится только SHA-256 от этого токена: даже копия
базы не даёт войти под чужой сессией.
"""
import base64
import hashlib
import hmac
import secrets

ALGORITHM = "pbkdf2_sha256"
ITERATIONS = 200_000
SESSION_COOKIE = "priisk_session"     # модератор (админ-панель)
ACCOUNT_COOKIE = "priisk_account"     # поставщик (личный кабинет) — отдельная cookie,
                                      # чтобы можно было войти в оба раздела в одном браузере
MIN_PASSWORD_LEN = 8


def hash_password(password: str, iterations: int = ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    b64 = lambda b: base64.b64encode(b).decode("ascii")  # noqa: E731
    return f"{ALGORITHM}${iterations}${b64(salt)}${b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations, salt, digest = stored.split("$")
        if algorithm != ALGORITHM:
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                     base64.b64decode(salt), int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)  # сравнение без утечки по времени


# Хеш-«пустышка», чтобы при несуществующем логине проверка шла столько же времени
DUMMY_HASH = hash_password(secrets.token_hex(8))


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii", "ignore")).hexdigest()


def new_code() -> str:
    """Шестизначный код для письма (криптостойкий генератор, не random)."""
    return f"{secrets.randbelow(1_000_000):06d}"


def code_hash(email: str, purpose: str, code: str) -> str:
    """Хеш кода: в базе код не хранится в открытом виде."""
    return hashlib.sha256(f"{purpose}:{email.lower()}:{code}".encode()).hexdigest()


def code_matches(stored_hash: str, email: str, purpose: str, code: str) -> bool:
    return hmac.compare_digest(stored_hash, code_hash(email, purpose, code))


def check_new_password(password: str) -> str | None:
    """Текст ошибки или None, если пароль подходит."""
    if len(password) < MIN_PASSWORD_LEN:
        return f"Пароль должен быть не короче {MIN_PASSWORD_LEN} символов"
    return None
