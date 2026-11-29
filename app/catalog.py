"""Каталог ИИ-решений, который читается прямо с priisk.pro.

На сайте каталог не лежит в базе: он записан в коде страницы как
JavaScript-массив `const tasks = [ ... ]`. Это не JSON: там есть комментарии,
ключи без кавычек и лишние запятые в конце списков. Поэтому здесь свой
маленький разборщик JS-литералов (без выполнения кода — это безопасно).

Каталог кешируется в памяти (TTL) и на диске — если сайт временно
недоступен, сервис работает на последней удачной копии.
"""
import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from .parser import FetchError, fetch_html

log = logging.getLogger(__name__)

# Типы решений как на сайте: сначала масштаб (mainType), у точечных — подтип (pointSub)
MAIN_TYPES: list[tuple[str, str]] = [
    ("point", "Точечное решение"),
    ("agent", "Автономный агент"),
    ("platform", "Комплексная платформа"),
]
POINT_SUBS: list[tuple[str, str]] = [
    ("analytical", "Аналитическое"),
    ("perceptual", "Перцептивное"),
    ("generative", "Генеративное"),
    ("recommendation", "Рекомендательное"),
]
MAIN_TYPE_LABELS = dict(MAIN_TYPES)
POINT_SUB_LABELS = dict(POINT_SUBS)


def type_label(main_type: str | None, point_sub: str | None) -> str:
    """'point' + 'perceptual' -> 'Точечное · Перцептивное'; 'agent' -> 'Автономный агент'."""
    if main_type == "point" and point_sub in POINT_SUB_LABELS:
        return f"Точечное · {POINT_SUB_LABELS[point_sub]}"
    return MAIN_TYPE_LABELS.get(main_type or "point", "Точечное решение")


class CatalogError(Exception):
    """Каталог не удалось получить ни с сайта, ни из кеша."""


# ------------------------------------------------------- разбор JS-литерала

class JSLiteralError(ValueError):
    pass


class _JSLiteralParser:
    """Разбирает JS-литерал: объекты, массивы, строки, числа, true/false/null.

    Поддерживает то, что встречается на сайте: // и /* */ комментарии,
    ключи без кавычек, строки в ' " `, лишние запятые в конце.
    """

    _ident = re.compile(r"[A-Za-z_$][\w$]*")
    _number = re.compile(r"-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
    _escapes = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}

    def __init__(self, src: str, pos: int = 0):
        self.s = src
        self.i = pos

    def error(self, msg: str):
        line = self.s.count("\n", 0, self.i) + 1
        raise JSLiteralError(f"{msg} (строка {line})")

    def skip(self):
        s = self.s
        while self.i < len(s):
            c = s[self.i]
            if c.isspace():
                self.i += 1
            elif s.startswith("//", self.i):
                nl = s.find("\n", self.i)
                self.i = len(s) if nl == -1 else nl + 1
            elif s.startswith("/*", self.i):
                end = s.find("*/", self.i + 2)
                if end == -1:
                    self.error("Незакрытый комментарий")
                self.i = end + 2
            else:
                break

    def value(self):
        self.skip()
        if self.i >= len(self.s):
            self.error("Неожиданный конец данных")
        c = self.s[self.i]
        if c == "{":
            return self.obj()
        if c == "[":
            return self.arr()
        if c in "\"'`":
            return self.string()
        m = self._number.match(self.s, self.i)
        if m:
            self.i = m.end()
            text = m.group()
            return float(text) if any(ch in text for ch in ".eE") else int(text)
        m = self._ident.match(self.s, self.i)
        if m:
            word = m.group()
            consts = {"true": True, "false": False, "null": None, "undefined": None}
            if word in consts:
                self.i = m.end()
                return consts[word]
        self.error(f"Неожиданный символ {c!r}")

    def string(self) -> str:
        quote = self.s[self.i]
        self.i += 1
        out = []
        s = self.s
        while self.i < len(s):
            c = s[self.i]
            if c == quote:
                self.i += 1
                return "".join(out)
            if c == "\\":
                self.i += 1
                e = s[self.i]
                if e == "u":
                    if s[self.i + 1] == "{":
                        end = s.index("}", self.i)
                        out.append(chr(int(s[self.i + 2:end], 16)))
                        self.i = end + 1
                    else:
                        out.append(chr(int(s[self.i + 1:self.i + 5], 16)))
                        self.i += 5
                    continue
                if e == "x":
                    out.append(chr(int(s[self.i + 1:self.i + 3], 16)))
                    self.i += 3
                    continue
                if e == "\n":  # перенос строки внутри строки
                    self.i += 1
                    continue
                out.append(self._escapes.get(e, e))
                self.i += 1
                continue
            if quote == "`" and s.startswith("${", self.i):
                self.error("Шаблонные строки с ${} не поддерживаются")
            if c == "\n" and quote != "`":
                self.error("Перевод строки внутри строки")
            out.append(c)
            self.i += 1
        self.error("Незакрытая строка")

    def key(self) -> str:
        self.skip()
        c = self.s[self.i]
        if c in "\"'`":
            return self.string()
        m = self._ident.match(self.s, self.i) or self._number.match(self.s, self.i)
        if not m:
            self.error("Ожидался ключ объекта")
        self.i = m.end()
        return m.group()

    def obj(self) -> dict:
        self.i += 1
        result = {}
        while True:
            self.skip()
            if self.s[self.i] == "}":
                self.i += 1
                return result
            k = self.key()
            self.skip()
            if self.s[self.i] != ":":
                self.error("Ожидалось ':'")
            self.i += 1
            result[k] = self.value()
            self.skip()
            if self.s[self.i] == ",":
                self.i += 1
            elif self.s[self.i] != "}":
                self.error("Ожидалось ',' или '}'")

    def arr(self) -> list:
        self.i += 1
        result = []
        while True:
            self.skip()
            if self.s[self.i] == "]":
                self.i += 1
                return result
            result.append(self.value())
            self.skip()
            if self.s[self.i] == ",":
                self.i += 1
            elif self.s[self.i] != "]":
                self.error("Ожидалось ',' или ']'")


def parse_js_literal(src: str, pos: int = 0):
    return _JSLiteralParser(src, pos).value()


_TASKS_RE = re.compile(r"\b(?:const|let|var)\s+tasks\s*=\s*")


def extract_tasks(html: str) -> list[dict]:
    """Находит в HTML `const tasks = [...]` и разбирает массив."""
    m = _TASKS_RE.search(html)
    if not m:
        raise CatalogError("На странице не найден массив каталога (const tasks)")
    try:
        data = parse_js_literal(html, m.end())
    except (JSLiteralError, IndexError, ValueError) as exc:
        raise CatalogError(f"Не удалось разобрать каталог: {exc}") from exc
    if not isinstance(data, list):
        raise CatalogError("Каталог на странице имеет неожиданный формат")
    return data


# ------------------------------------------------------- нормализация

def _industries(value) -> list[str]:
    """Отрасль на сайте бывает строкой 'А, Б', строкой 'А,Б' или массивом."""
    items = value if isinstance(value, list) else [value or ""]
    out: list[str] = []
    for item in items:
        for part in str(item).split(","):
            part = part.strip()
            if part and part not in out:
                out.append(part)
    return out


def _int(value, default: int | None = None) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_task(raw: dict) -> dict:
    industries = _industries(raw.get("industry"))
    main_type = raw.get("mainType") if raw.get("mainType") in MAIN_TYPE_LABELS else "point"
    point_sub = raw.get("pointSub") if main_type == "point" else None
    examples = []
    for ex in raw.get("examples") or []:
        if not isinstance(ex, dict):
            continue
        examples.append({
            "name": str(ex.get("name") or "").strip(),
            "vendor": str(ex.get("vendor") or "").strip(),
            "result": str(ex.get("result") or "").strip(),
            "link": str(ex.get("link") or "").strip(),
            "ugt": _int(ex.get("ugt")),
        })
    return {
        "id": str(raw.get("id") or ""),
        "name": str(raw.get("name") or "").strip(),
        "short_desc": str(raw.get("shortDesc") or "").strip(),
        "full_desc": str(raw.get("fullDesc") or "").strip(),
        "industries": industries,
        "industry": ", ".join(industries),
        "direction": str(raw.get("direction") or "").strip(),
        "main_type": main_type,
        "point_sub": point_sub,
        "type_label": type_label(main_type, point_sub),
        "ugt": _int(raw.get("commonUgt")),
        "examples": examples,
    }


@dataclass
class Catalog:
    solutions: list[dict]
    fetched_at: float
    source: str = "live"  # live | stale | cache
    raw: list = field(default_factory=list, repr=False)  # исходный массив tasks с сайта (для выгрузки)
    by_id: dict = field(init=False, repr=False)

    def __post_init__(self):
        self.by_id = {s["id"]: s for s in self.solutions}

    @classmethod
    def from_raw(cls, tasks: list[dict], fetched_at: float, source: str = "live") -> "Catalog":
        solutions = [normalize_task(t) for t in tasks if isinstance(t, dict) and t.get("id")]
        if not solutions:
            raise CatalogError("Каталог пуст")
        return cls(solutions, fetched_at, source, raw=tasks)

    @property
    def industries(self) -> list[str]:
        seen: list[str] = []
        for s in self.solutions:
            for ind in s["industries"]:
                if ind not in seen:
                    seen.append(ind)
        return seen

    def directions_by_industry(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        for s in self.solutions:
            for ind in s["industries"]:
                lst = result.setdefault(ind, [])
                if s["direction"] and s["direction"] not in lst:
                    lst.append(s["direction"])
        return {k: sorted(v) for k, v in result.items()}

    def summary(self) -> dict:
        return {
            "available": True,
            "source": self.source,
            "fetched_at": self.fetched_at,
            "total": len(self.solutions),
            "implementations": sum(len(s["examples"]) for s in self.solutions),
            "industries": self.industries,
            "directions": self.directions_by_industry(),
            "main_types": [{"key": k, "label": v} for k, v in MAIN_TYPES],
            "point_subs": [{"key": k, "label": v} for k, v in POINT_SUBS],
        }


# ------------------------------------------------------- сервис с кешем

class CatalogService:
    def __init__(self, url: str, ttl_sec: int = 600, cache_path: str | Path | None = None,
                 timeout: float = 30.0):
        self.url = url
        self.ttl = ttl_sec
        self.cache_path = Path(cache_path) if cache_path else None
        self.timeout = timeout
        self._catalog: Catalog | None = None
        self._lock = asyncio.Lock()

    def _fresh(self) -> bool:
        return self._catalog is not None and self._catalog.source == "live" \
            and time.time() - self._catalog.fetched_at < self.ttl

    async def get(self) -> Catalog:
        if self._fresh():
            return self._catalog
        async with self._lock:
            if self._fresh():  # пока ждали, другой запрос уже обновил
                return self._catalog
            try:
                html = await fetch_html(self.url, timeout=self.timeout, max_bytes=10 * 1024 * 1024)
                tasks = extract_tasks(html.decode("utf-8", errors="replace"))
                self._catalog = Catalog.from_raw(tasks, time.time(), "live")
                self._save(tasks)
                log.info("Каталог загружен с %s: %d решений", self.url, len(self._catalog.solutions))
                return self._catalog
            except (FetchError, CatalogError) as exc:
                log.warning("Не удалось обновить каталог с %s: %s", self.url, exc)
                return self._fallback(exc)

    async def refresh(self) -> Catalog:
        """Перечитать каталог с сайта прямо сейчас, не дожидаясь окончания TTL."""
        if self._catalog is not None:
            self._catalog.fetched_at = 0
            self._catalog.source = "stale"
        return await self.get()

    def _fallback(self, exc: Exception) -> Catalog:
        if self._catalog is not None:  # последняя удачная копия в памяти
            self._catalog.source = "stale"
            return self._catalog
        cached = self._load()
        if cached is not None:
            self._catalog = cached
            return cached
        raise CatalogError(str(exc)) from exc

    def _save(self, tasks: list[dict]) -> None:
        if not self.cache_path:
            return
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(
                json.dumps({"fetched_at": time.time(), "tasks": tasks}, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as exc:
            log.warning("Не удалось сохранить кеш каталога: %s", exc)

    def _load(self) -> Catalog | None:
        if not self.cache_path or not self.cache_path.is_file():
            return None
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return Catalog.from_raw(data["tasks"], data.get("fetched_at", 0), "cache")
        except (OSError, ValueError, KeyError, CatalogError) as exc:
            log.warning("Кеш каталога повреждён: %s", exc)
            return None
