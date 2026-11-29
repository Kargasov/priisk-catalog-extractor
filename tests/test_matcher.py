from pathlib import Path

from app.catalog import Catalog, extract_tasks
from app.matcher import MATCH_THRESHOLD, Matcher, find_duplicates, tokens

FIXTURE = Path(__file__).parent / "fixtures" / "priisk_catalog.html"
CATALOG = Catalog.from_raw(extract_tasks(FIXTURE.read_text(encoding="utf-8")), 0)
MATCHER = Matcher(CATALOG.solutions)


def test_stemming_merges_word_forms():
    assert tokens("месторождения")[0] == tokens("месторождений")[0]


def test_finds_right_solution():
    text = ("Система видеоаналитики для стройки: камеры на стройплощадке, контроль СИЗ, "
            "простои спецтехники, прогресс строительства по BIM-модели")
    best = MATCHER.match(text, "Строительство")[0]
    assert best["id"] in {"qmonitoring-ai", "video-monitor", "photo-defect"}
    assert best["score"] >= MATCH_THRESHOLD

    best = MATCHER.match("Корпоративный чат-бот на LLM, RAG по базе знаний, регламенты для сотрудников")[0]
    assert best["id"] == "chatbot-rag"


def test_unrelated_text_is_below_threshold():
    best = MATCHER.match("Интернет-магазин одежды и обуви с доставкой")
    assert not best or best[0]["score"] < MATCH_THRESHOLD


def test_duplicates_by_domain_and_name():
    dups = find_duplicates(CATALOG.solutions, "https://www.qmonitoring.ru/", "Qmonitoring")
    assert dups and dups[0]["solution_id"] == "qmonitoring-ai"
    assert find_duplicates(CATALOG.solutions, "https://new-startup.ru", "Новый продукт") == []

