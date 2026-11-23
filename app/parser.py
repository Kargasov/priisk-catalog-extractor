"""Скачивание страницы и извлечение данных о ИИ-решении."""
import asyncio
import ipaddress
import re
import socket
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

NOT_FOUND_NAME = "Название не найдено"
NOT_FOUND_DESCRIPTION = "Описание не найдено"
DESCRIPTION_MAX_LEN = 300
MAX_REDIRECTS = 5

USER_AGENT = (
    "Mozilla/5.0 (compatible; PriiskCatalogBot/1.0; +https://priisk.pro)"
)

# Словари для определения отрасли и типа. Используются основы слов,
# чтобы находить разные формы: «месторождения», «металлургической» и т.п.
# Отрасли — те же, что в каталоге priisk.pro (+ «Медицина» из ТЗ).
INDUSTRY_RULES: list[tuple[str, list[str]]] = [
    ("Горная добыча", [r"горнодобыч", r"горн\w* добыч", r"карьер", r"месторожден", r"рудник",
                       r"обогатит", r"mining", r"quarr"]),
    ("Металлургия", [r"металлург", r"плавк", r"стал(?:ь|и|ью|ей|ями?|ях)\b", r"прокат",
                     r"metallurg", r"steel"]),
    ("Строительство", [r"строительств", r"bim\b", r"смет(?:а|ы|е|у|ой|ам|ах|ами|н)",
                       r"стройплощад", r"construction"]),
    ("Машиностроение", [r"машиностро", r"станк\w*", r"чпу\b", r"металлообраб", r"manufactur"]),
    ("Медицина", [r"медицин", r"врач", r"диагностик", r"healthcare", r"medical"]),
]
INDUSTRY_DEFAULT = "Не определена"

# Тип решения — как в каталоге: агент, платформа или точечное с подтипом.
AGENT_PATTERNS = [r"агент(?!ств)", r"автономн", r"самостоятельн", r"autonomous", r"ai agent"]
PLATFORM_PATTERNS = [r"платформ", r"экосистем", r"platform", r"ecosystem"]
POINT_SUB_RULES: list[tuple[str, list[str]]] = [
    ("perceptual", [r"компьютерн\w* зрени", r"машинн\w* зрени", r"видеоаналит", r"распозна",
                          r"камер", r"изображени", r"computer vision", r"video analytic"]),
    ("generative", [r"генератив", r"llm\b", r"языков\w* модел", r"чат-?бот", r"gpt",
                          r"ассистент", r"rag\b", r"nlp\b", r"generative", r"chatbot", r"assistant"]),
    ("recommendation", [r"рекоменд", r"советчик", r"подсказ", r"оптимизац", r"recommend"]),
    ("analytical", [r"прогноз", r"аналитик", r"предикт", r"анализ данных", r"forecast",
                          r"predict", r"analytics"]),
]

# Подсказки для УГТ (уровня готовности технологии): от более зрелых к менее.
UGT_RULES: list[tuple[int, list[str]]] = [
    (8, [r"промышленн\w* эксплуатац", r"внедрен", r"серийн", r"тираж", r"наши клиенты",
         r"кейс", r"реестр\w* (?:российского|отечественного) по", r"customers", r"case stud"]),
    (5, [r"пилот", r"опытн\w* эксплуатац", r"тестировани", r"апробац", r"бета(?:-верс|\b)", r"beta\b", r"pilot"]),
    (3, [r"концепци", r"прототип", r"исследовани", r"ниокр", r"mvp\b", r"prototype", r"research"]),
]


class FetchError(Exception):
    """Страницу не удалось загрузить (404, таймаут, DNS, запрещённый адрес)."""


# ---------------------------------------------------------------- скачивание

def _check_public_host(url: str) -> None:
    """Защита от SSRF: не даём серверу ходить во внутреннюю сеть
    (localhost, 192.168.x.x, 10.x.x.x, облачные метаданные и т.п.)."""
    host = urlparse(url).hostname
    if not host:
        raise FetchError("В URL нет имени хоста")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise FetchError(f"Домен {host} не найден") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise FetchError(f"Адрес {ip} недоступен для загрузки")


async def fetch_html(url: str, timeout: float = 30.0, max_bytes: int = 5 * 1024 * 1024) -> bytes:
    """Скачивает HTML по URL. Редиректы проходит вручную, проверяя каждый адрес."""
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"}
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, headers=headers) as client:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            await asyncio.to_thread(_check_public_host, current)
            try:
                async with client.stream("GET", current) as resp:
                    if resp.is_redirect:
                        location = resp.headers.get("location")
                        if not location:
                            raise FetchError("Пустой редирект")
                        current = urljoin(str(resp.url), location)
                        continue
                    if resp.status_code >= 400:
                        raise FetchError(f"Сервер ответил кодом {resp.status_code}")
                    body = bytearray()
                    async for chunk in resp.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > max_bytes:
                            break  # берём только начало слишком большой страницы
                    return bytes(body)
            except httpx.TimeoutException as exc:
                raise FetchError("Превышено время ожидания") from exc
            except httpx.HTTPError as exc:
                raise FetchError(f"Ошибка соединения: {exc}") from exc
        raise FetchError("Слишком много перенаправлений")


# ---------------------------------------------------------------- парсинг

def _clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _truncate(text: str, limit: int = DESCRIPTION_MAX_LEN) -> str:
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,.;:—-") + "…"


def _meta(soup: BeautifulSoup, *, name: str | None = None, prop: str | None = None) -> str:
    if name:
        tag = soup.find("meta", attrs={"name": re.compile(f"^{name}$", re.I)})
    else:
        tag = soup.find("meta", attrs={"property": re.compile(f"^{prop}$", re.I)})
    return _clean(tag.get("content")) if tag else ""


def _count_hits(text: str, patterns: list[str]) -> int:
    return sum(len(re.findall(r"\b" + p, text)) for p in patterns)


def _classify(text: str, rules: list[tuple], default):
    """Выбирает категорию с наибольшим числом совпадений.
    При равенстве побеждает та, что стоит выше в списке правил."""
    best, best_hits = default, 0
    for label, patterns in rules:
        hits = _count_hits(text, patterns)
        if hits > best_hits:
            best, best_hits = label, hits
    return best


def detect_industry(text: str) -> str:
    return _classify(text.lower(), INDUSTRY_RULES, INDUSTRY_DEFAULT)


def detect_type(text: str) -> tuple[str, str | None]:
    """Тип как в каталоге: (масштаб, подтип).
    ('agent', None), ('platform', None), ('point', 'perceptual'), ('point', None) — подтип не ясен."""
    text = text.lower()
    agent = _count_hits(text, AGENT_PATTERNS)
    platform = _count_hits(text, PLATFORM_PATTERNS)
    if agent or platform:
        return ("agent" if agent >= platform else "platform"), None
    return "point", _classify(text, POINT_SUB_RULES, None)


def guess_ugt(text: str) -> tuple[int | None, str]:
    """Предположение об УГТ по словам на сайте. Возвращает (уровень, пояснение)."""
    text = text.lower()
    best, best_hits, words = None, 0, []
    for level, patterns in UGT_RULES:
        found = [m.group(0) for p in patterns for m in re.finditer(r"\b" + p + r"\w*", text)]
        if len(found) > best_hits:
            best, best_hits, words = level, len(found), found
    if best is None:
        return None, "На сайте нет явных признаков стадии готовности — выберите УГТ сами"
    sample = ", ".join(dict.fromkeys(words[:12]).keys())
    return best, f"Найдены слова: {sample}"


def _vendor(soup: BeautifulSoup, page_text: str, source_url: str) -> str:
    """Компания-разработчик: og:site_name -> application-name -> © в подвале -> домен."""
    for value in (_meta(soup, prop="og:site_name"), _meta(soup, name="application-name")):
        if value:
            return value[:200]
    m = re.search(r"©\s*(?:\d{4}\s*[-–—]?\s*(?:\d{4})?\s*)?([^©|\n]{2,80}?)(?:[.|,]|\s{2,}|$)",
                  page_text)
    if m:
        vendor = _clean(m.group(1)).strip(" «»\"'")
        if len(vendor) >= 2 and not re.match(r"(?i)все права|all rights", vendor):
            return vendor[:200]
    host = urlparse(source_url).hostname or ""
    return host[4:] if host.startswith("www.") else host


def _full_description(soup: BeautifulSoup, meta_desc: str, limit: int = 1000) -> str:
    parts = [meta_desc] if meta_desc else []
    for p in soup.find_all("p"):
        text = _clean(p.get_text(" "))
        if len(text) >= 40 and text not in parts:
            parts.append(text)
        if sum(len(x) for x in parts) >= limit:
            break
    return _truncate(" ".join(parts), limit)


def parse_page(html: bytes | str, source_url: str) -> tuple[dict, str]:
    """Извлекает поля карточки из HTML. Возвращает (карточка, видимый текст страницы).
    Никогда не падает на «пустой» странице."""
    soup = BeautifulSoup(html, "html.parser")  # сам определит кодировку (utf-8, cp1251…)

    for tag in soup(["script", "style", "noscript", "template", "svg"]):
        tag.decompose()

    # Название: <h1> -> <title>
    name = ""
    h1 = soup.find("h1")
    if h1:
        name = _clean(h1.get_text(" "))
    if not name and soup.title:
        name = _clean(soup.title.get_text(" "))
    name = name[:300] or NOT_FOUND_NAME

    # Описание: meta description -> og:description -> первый непустой <p>
    meta_desc = _meta(soup, name="description") or _meta(soup, prop="og:description")
    description = meta_desc
    if not description:
        for p in soup.find_all("p"):
            text = _clean(p.get_text(" "))
            if len(text) >= 20:  # пропускаем «Войти», «©» и прочие обрывки
                description = text
                break
    description = _truncate(description) if description else NOT_FOUND_DESCRIPTION

    keywords = _meta(soup, name="keywords")
    body_text = _clean(soup.get_text(" "))

    # Текст для поиска отрасли/типа/УГТ: заголовки + мета + видимый текст
    page_text = " ".join([name, description, keywords, body_text])
    ugt, ugt_reason = guess_ugt(page_text)
    main_type, point_sub = detect_type(page_text)

    card = {
        "name": name,
        "vendor": _vendor(soup, body_text, source_url),
        "description": description,
        "full_description": _full_description(soup, meta_desc),
        "keywords": keywords,
        "industry": detect_industry(page_text),
        "main_type": main_type,
        "point_sub": point_sub,
        "ugt": ugt,
        "ugt_reason": ugt_reason,
        "source_url": source_url,
    }
    return card, page_text


def parse_html(html: bytes | str, source_url: str) -> dict:
    return parse_page(html, source_url)[0]


async def extract_card(url: str, timeout: float = 30.0,
                       max_bytes: int = 5 * 1024 * 1024) -> tuple[dict, str]:
    html = await fetch_html(url, timeout=timeout, max_bytes=max_bytes)
    # BeautifulSoup — синхронный и может работать заметно долго, уводим в поток
    return await asyncio.to_thread(parse_page, html, url)
