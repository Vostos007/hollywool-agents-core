"""A small owner-facing view over existing product evidence. No external delivery."""

import re
from collections import defaultdict
from html import escape

STATUS = {
    "recheck": "Проверяем повторно",
    "return": "На доработке",
    "partial": "Принято частично",
    "due": "Пора проверить",
    "observing": "Наблюдаем",
    "accept": "Принято",
}
REASONS = {
    "bug": "ошибка",
    "color": "цвет",
    "speed": "скорость",
    "question": "вопрос",
    "correction": "исправление",
    "reopened": "повторное обращение",
    "other": "отзыв",
}


def plain(value):
    value = value if len(value) <= 68 else value[:65] + "…"
    return re.sub(r"([\\`*_{}\[\]()|!#])", r"\\\1", escape(str(value)))


def digest(data, query="", limit=3):
    """Match everyday words in the result and benefit. No task IDs required."""
    terms = query.casefold().split()

    def matches(text):
        return all(t in text.casefold() for t in terms)

    groups = defaultdict(list)
    by_id = {i["id"]: i for i in data["items"]}
    for issue in data["unassigned"]:
        project = issue["project"]
        reason = REASONS[issue["reason"]]
        titles = [by_id[key]["title"] for key in issue["candidates"]]
        if matches(" ".join([project, reason, *titles])):
            choices = ", ".join(map(plain, titles[:3])) or "пока нет подходящей версии"
            groups[project].append(
                (
                    3,
                    issue["at"],
                    f"Уточняем связь · {issue['at'][:10]} · {reason}. Возможные изменения — {choices}.",
                )
            )
    for item in by_id.values():
        project = item["project"]
        if not matches(
            " ".join(
                item[k] for k in ("project", "title", "benefit", "artifact", "metric")
            )
        ):
            continue
        status = item["status"]
        priority = list(STATUS).index(status) + 1
        title = plain(item["title"])
        line = f"**{STATUS[status]}** · {title}."
        if item["latest_value"] is not None:
            value = item["latest_value"]
            goal = "до" if item["direction"] == "lower" else "от"
            line += (
                f" {plain(item['metric'])} — {value}, цель {goal} {item['threshold']}."
            )
        elif not item["signals"]:
            line += " " + plain(item["benefit"])
        if item["signals"]:
            line += f" Сообщений для проверки — {item['signals']}."
        if item["job_returns"]:
            priority = min(priority, 2)
            line += f" Возвращено на проверку — {item['job_returns']}."
        if item["guard_active"]:
            priority = min(priority, 2)
            line += (
                f" Были превышения — {plain(item['guard'])}, предел {item['ceiling']}."
            )
        if item["effect_due"]:
            line += " Пора собрать данные."
            priority = min(priority, 4)
        elif status == "observing":
            line += f" Проверка {item['due']}."
        groups[project].append((priority, item["due"], line))
    lines = ["## Итоги по проектам"]
    if data["unmatched_returns"]:
        lines.append("Часть замечаний пока не удалось связать с работой.")
    if data["unavailable_boards"]:
        lines.append("Часть ответов недоступна. Сводка неполная.")
    if not groups:
        return lines + ["Подходящих записей пока нет."]
    ordered = sorted(
        (rank, day, project, line)
        for project, entries in groups.items()
        for rank, day, line in entries
    )
    for _, _, project, line in ordered[:limit]:
        lines.append(f"- **{plain(project)}** · {line}")
    if limit and len(ordered) > limit:
        lines.append(f"В полной сводке ещё {len(ordered) - limit}.")
    return lines
