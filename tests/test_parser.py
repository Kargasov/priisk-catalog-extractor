from app.parser import (
    NOT_FOUND_NAME, detect_industry, detect_type, guess_ugt, parse_html, parse_page,
)

URL = "https://example-ai.ru/product"


def test_full_page():
    html = """<html><head><title>Title tag</title>
    <meta name="Description" content="ИИ для анализа керна на месторождениях">
    <meta property="og:site_name" content="КернТех">
    <meta name="keywords" content="ИИ, геология, керн"></head>
    <body><h1>  Керн<span>AI</span> </h1><p>Платформа для горнодобычи.</p>
    <script>var агент = 1;</script></body></html>"""
    card = parse_html(html, URL)
    assert card["name"] == "Керн AI"
    assert card["vendor"] == "КернТех"
    assert card["description"] == "ИИ для анализа керна на месторождениях"
    assert card["keywords"] == "ИИ, геология, керн"
    assert card["industry"] == "Горная добыча"
    assert (card["main_type"], card["point_sub"]) == ("platform", None)  # <script> не учитывается
    assert card["source_url"] == URL


def test_title_fallback_and_paragraph():
    long_p = "Слово " * 100
    html = f"<html><head><title>Только title</title></head><body><p>Вход</p><p>{long_p}</p></body></html>"
    card, text = parse_page(html, URL)
    assert card["name"] == "Только title"
    assert len(card["description"]) <= 300 and card["description"].endswith("…")
    assert len(card["full_description"]) <= 1000
    assert card["keywords"] == ""
    assert "Слово" in text


def test_empty_page_does_not_crash():
    card = parse_html("<html><body></body></html>", URL)
    assert card["name"] == NOT_FOUND_NAME
    assert card["industry"] == "Не определена"
    assert (card["main_type"], card["point_sub"]) == ("point", None)
    assert card["ugt"] is None
    assert card["vendor"] == "example-ai.ru"   # запасной вариант — домен


def test_vendor_from_copyright():
    html = "<html><body><h1>X</h1><footer>© 2019–2025 Qmonitoring | Политика</footer></body></html>"
    assert parse_html(html, URL)["vendor"] == "Qmonitoring"


def test_cp1251_bytes():
    html = '<html><head><meta charset="windows-1251"><title>Сталь</title></head><body><h1>Плавка стали</h1></body></html>'
    card = parse_html(html.encode("cp1251"), URL)
    assert card["name"] == "Плавка стали"
    assert card["industry"] == "Металлургия"


def test_industry_rules():
    assert detect_industry("Модели для BIM и проверки сметы") == "Строительство"
    assert detect_industry("Помощник врача, диагностика по снимкам") == "Медицина"
    assert detect_industry("Станки с ЧПУ и машиностроение") == "Машиностроение"
    assert detect_industry("Анализ отзывов о кофейне") == "Не определена"
    assert detect_industry("бимодальный сталкер") == "Не определена"


def test_type_rules():
    assert detect_type("Автономный ИИ-агент") == ("agent", None)
    assert detect_type("Единая экосистема и платформа") == ("platform", None)
    assert detect_type("Рекламное агентство") == ("point", None)      # «агентство» — не агент
    assert detect_type("Видеоаналитика: распознавание дефектов камерами") == ("point", "perceptual")
    assert detect_type("Чат-бот на LLM для сотрудников") == ("point", "generative")
    assert detect_type("Советчик оператору, рекомендации по режимам") == ("point", "recommendation")
    assert detect_type("Прогноз отказов, предиктивная аналитика") == ("point", "analytical")


def test_ugt_guess():
    assert guess_ugt("Внедрено на 20 заводах, наши клиенты")[0] == 8
    assert guess_ugt("Идёт пилот, открыта бета-версия")[0] == 5
    assert guess_ugt("Прототип, ведутся исследования")[0] == 3
    assert guess_ugt("Бетонные конструкции")[0] is None      # «бетон» — не «бета»
