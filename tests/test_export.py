import copy

from app.catalog import extract_tasks
from app.export import apply_requests, build_catalog_js, build_preview, snippet_for
from tests.conftest import IMPL_SUB, NEW_SUB


def _approved(db, *subs):
    ids = [db.add_request(s) for s in subs]
    for i in ids:
        db.set_status(i, "approved", "", None)
    return db.approved_requests()


def test_catalog_file_is_readable_by_site_parser(db, catalog):
    approved = _approved(db, IMPL_SUB, NEW_SUB)
    text = build_catalog_js(catalog.raw, approved)
    tasks = extract_tasks("<script>" + text + "</script>")      # тот же разбор, что для priisk.pro
    assert len(tasks) == 58
    q = next(t for t in tasks if t["id"] == "qmonitoring-ai")
    assert q["examples"][-1]["name"] == "Qmonitoring" and q["examples"][-1]["link"] == "https://qmonitoring.ru/"
    new = tasks[-1]
    assert new["name"] == "Автопилот для сельхозтехники" and new["mainType"] == "agent" and new["pointSub"] is None
    assert len(catalog.raw) == 57                                 # исходный каталог не испорчен


def test_missing_solution_and_unique_ids(db, catalog):
    gone = copy.deepcopy(IMPL_SUB)
    gone["solution"] = {"id": "deleted-on-site", "name": "Удалённое решение"}
    clash = copy.deepcopy(NEW_SUB)
    clash["solution"]["name"] = "Контроль СИЗ и опасных зон"   # slug может совпасть с существующим id
    tasks, changes = apply_requests(catalog.raw, _approved(db, gone, clash, clash))
    assert changes[0]["ok"] is False and "нет в текущем каталоге" in changes[0]["problem"]
    ids = [t["id"] for t in tasks]
    assert len(ids) == len(set(ids))


def test_snippet_and_preview(db, catalog):
    approved = _approved(db, IMPL_SUB)
    assert snippet_for(approved[0]).startswith("// В examples решения «qmonitoring-ai» добавить:")
    assert "Qmonitoring" in build_preview(catalog.raw, approved)
