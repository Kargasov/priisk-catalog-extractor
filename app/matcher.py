"""Поиск похожих ИИ-решений в каталоге (TF-IDF + косинусное сходство).

Без внешних сервисов и тяжёлых библиотек: каждое решение каталога
превращается в «мешок слов» с весами, текст сайта поставщика — тоже,
и считается, насколько они похожи. Слова сокращаются до основы, чтобы
«месторождения» и «месторождений» считались одним словом.
"""
import math
import re
from collections import Counter
from urllib.parse import urlparse

# Порог, с которого решение считаем подходящим. Подобран на каталоге priisk.pro:
# у правильных совпадений медиана ~0.27, у заведомо чужих текстов — до 0.17.
MATCH_THRESHOLD = 0.18
TOP_N = 3
INDUSTRY_BONUS = 1.2

_STOP = set("""
и в во на с со к ко по о об от до из за для при без над под про через или либо а но же ли не ни
это этот эта эти тот та те как так что чтобы его ее их мы вы они он она оно наш ваш свой все всё
также уже еще ещё только может могут быть был была были есть более менее очень
the a an and or of to in on for with by from at as is are be this that it its our your we you
""".split())

_WORD = re.compile(r"[a-zа-я0-9]+")


# Окончания русских слов (от длинных к коротким). Это упрощённый стеммер:
# отрезаем окончание, если после него остаётся основа не короче 4 букв.
_RU_ENDINGS = sorted("""
ировать ирует ированн ование ования ованием ость ости остью ение ения ением ении ений
ание ания анием ании аний тель теля телей тели ческий ческая ческое ческих ческие ческого
ческой ическ ывает ивает ями ами иями ьями ого его ому ему ыми ими ой ей ий ый ая яя ое ее
ые ие ых их ую юю ом ем ам ям ах ях ов ев ия ья ье ию ью ии ть ться тся ешь ет ют ут ит ят
им ал ала али ало ил ила или ило ует уют а я о е ы и у ю ь й
""".split(), key=len, reverse=True)
_EN_ENDINGS = ("ings", "ing", "ed", "es", "s")


def _stem(word: str) -> str:
    endings = _EN_ENDINGS if word[0].isascii() else _RU_ENDINGS
    for end in endings:
        if word.endswith(end) and len(word) - len(end) >= 4:
            return word[: -len(end)]
    return word


def tokens(text: str) -> list[str]:
    text = (text or "").lower().replace("ё", "е")
    return [_stem(w) for w in _WORD.findall(text) if len(w) > 2 and w not in _STOP]


def _solution_text(s: dict) -> str:
    examples = " ".join(f"{e['name']} {e['result']}" for e in s["examples"])
    return " ".join([
        s["name"], s["name"], s["name"],
        s["short_desc"], s["short_desc"],
        s["full_desc"],
        s["direction"], s["direction"],
        examples,
    ])


class Matcher:
    def __init__(self, solutions: list[dict]):
        self.solutions = solutions
        docs = [Counter(tokens(_solution_text(s))) for s in solutions]
        n = len(docs)
        df = Counter(t for d in docs for t in d)
        self.idf = {t: math.log((n + 1) / (c + 1)) + 1 for t, c in df.items()}
        self.vectors = [self._vector(d) for d in docs]

    def _vector(self, counts: Counter) -> dict[str, float]:
        vec = {t: (1 + math.log(c)) * self.idf.get(t, 0.0) for t, c in counts.items()}
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        return {t: v / norm for t, v in vec.items() if v}

    def match(self, query_text: str, industry: str | None = None, top: int = TOP_N) -> list[dict]:
        q = self._vector(Counter(tokens(query_text)))
        scored = []
        for s, vec in zip(self.solutions, self.vectors):
            score = sum(w * vec.get(t, 0.0) for t, w in q.items())
            if industry and industry in s["industries"]:
                score *= INDUSTRY_BONUS
            scored.append((min(score, 1.0), s))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [
            {
                "id": s["id"],
                "name": s["name"],
                "short_desc": s["short_desc"],
                "industry": s["industry"],
                "direction": s["direction"],
                "type_label": s["type_label"],
                "ugt": s["ugt"],
                "implementations": len(s["examples"]),
                "score": round(score, 3),
            }
            for score, s in scored[:top] if score > 0
        ]


def build_query(card: dict, page_text: str = "") -> str:
    """Текст сайта поставщика: важные поля повторяем — они весят больше."""
    return " ".join([
        card.get("name", ""), card.get("name", ""),
        card.get("description", ""), card.get("description", ""),
        card.get("full_description", ""),
        card.get("keywords", ""),
        page_text[:6000],
    ])


def _domain(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def find_duplicates(solutions: list[dict], url: str, product_name: str) -> list[dict]:
    """Ищет реализации, которые, похоже, уже есть в каталоге:
    тот же домен в ссылке или то же название продукта."""
    domain = _domain(url)
    name = product_name.strip().lower()
    found = []
    for s in solutions:
        for ex in s["examples"]:
            same_domain = bool(domain) and bool(ex["link"]) and _domain(ex["link"]) == domain
            same_name = len(name) >= 4 and name in ex["name"].lower()
            if same_domain or same_name:
                found.append({
                    "solution_id": s["id"],
                    "solution_name": s["name"],
                    "implementation": ex["name"],
                    "vendor": ex["vendor"],
                    "reason": "та же ссылка" if same_domain else "то же название",
                })
    return found
