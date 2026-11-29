"""Выгрузка каталога (вариант Б) и фрагменты для вставки (вариант А).

Берём массив tasks, прочитанный с priisk.pro, добавляем в него одобренные
заявки и отдаём готовый файл catalog.js, который заменяет массив на сайте.
Записи формируются тем же кодом, что и фрагменты в письме модератору.
"""
import copy
import json
from datetime import datetime

from .mailer import implementation_entry, solution_entry


def _impl(req: dict) -> dict:
    return {"name": req["product"], "vendor": req["vendor"], "result": req["result"], "ugt": req["ugt"]}


def snippet_for(req: dict) -> str:
    """Вариант А: фрагмент кода для одной одобренной заявки."""
    if req["mode"] == "implementation":
        entry = implementation_entry(_impl(req), req["url"])
        return f"// В examples решения «{req['solution_id']}» добавить:\n" + json.dumps(entry, ensure_ascii=False, indent=2)
    entry = solution_entry(req["new_solution"], _impl(req), req["url"])
    return "// В массив tasks добавить новое решение:\n" + json.dumps(entry, ensure_ascii=False, indent=2)


def apply_requests(raw_tasks: list[dict], approved: list[dict]) -> tuple[list[dict], list[dict]]:
    """Возвращает (новый массив tasks, список изменений для таблицы «Что изменится»)."""
    tasks = copy.deepcopy(raw_tasks)
    by_id = {t.get("id"): t for t in tasks}
    changes = []
    for req in approved:
        if req["mode"] == "implementation":
            task = by_id.get(req["solution_id"])
            change = {"request_id": req["id"], "kind": "implementation", "product": req["product"],
                      "solution_id": req["solution_id"], "solution": req["solution_name"],
                      "decided_at": req["decided_at"], "ok": task is not None}
            if task is not None:
                task.setdefault("examples", []).append(implementation_entry(_impl(req), req["url"]))
            else:
                change["problem"] = "Решения нет в текущем каталоге сайта — реализация не добавлена"
            changes.append(change)
        else:
            entry = solution_entry(req["new_solution"], _impl(req), req["url"])
            base, n = entry["id"], 2
            while entry["id"] in by_id:  # id должен быть уникальным
                entry["id"] = f"{base}-{n}"
                n += 1
            tasks.append(entry)
            by_id[entry["id"]] = entry
            changes.append({"request_id": req["id"], "kind": "new_solution", "product": req["product"],
                            "solution_id": entry["id"], "solution": entry["name"],
                            "decided_at": req["decided_at"], "ok": True})
    return tasks, changes


def build_catalog_js(raw_tasks: list[dict], approved: list[dict], source_info: str = "") -> str:
    """Вариант Б: полный файл catalog.js. JSON — допустимый JavaScript, сайт прочитает его как есть."""
    tasks, changes = apply_requests(raw_tasks, approved)
    added = sum(1 for c in changes if c["ok"])
    header = [
        f"// Каталог ИИ-решений прИИск — выгрузка из админ-панели, {datetime.now():%d.%m.%Y %H:%M}",
        f"// Основа: {len(raw_tasks)} решений с priisk.pro{source_info}. Добавлено из админки: {added}",
        "// Этот массив целиком заменяет массив tasks на странице каталога.",
    ]
    body = json.dumps(tasks, ensure_ascii=False, indent=4)
    return "\n".join(header) + "\nconst tasks = " + body + ";\n"


def build_preview(raw_tasks: list[dict], approved: list[dict]) -> str:
    """Короткий предпросмотр: только изменённые части, остальное свёрнуто."""
    _, changes = apply_requests(raw_tasks, approved)
    by_req = {r["id"]: r for r in approved}
    indent = lambda text, pad: "\n".join(pad + line for line in text.split("\n"))  # noqa: E731
    lines = ["const tasks = [", f"  // … {len(raw_tasks)} решений с priisk.pro …"]
    for ch in changes:
        if not ch["ok"]:
            continue
        req = by_req[ch["request_id"]]
        if ch["kind"] == "implementation":
            entry = implementation_entry(_impl(req), req["url"])
            lines += ["", f"  // «{ch['solution_id']}»: + реализация",
                      f'  {{ id: "{ch["solution_id"]}", …', "    examples: [", "      // … реализации с сайта …",
                      indent(json.dumps(entry, ensure_ascii=False, indent=2), "      ") + ",", "    ]", "  },"]
        else:
            entry = solution_entry(req["new_solution"], _impl(req), req["url"])
            entry["id"] = ch["solution_id"]
            lines += ["", "  // новое решение", indent(json.dumps(entry, ensure_ascii=False, indent=2), "  ") + ","]
    lines.append("];")
    return "\n".join(lines)
