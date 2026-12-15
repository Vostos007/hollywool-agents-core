"""Решение для проверок: класс правки, набор, место, причина.

Чистая функция decide() без сети и без часов (всё приходит аргументами) и тонкая
команда поверх неё. Сужение рискованного списка модуль не делает и не предлагает.

Формат файла со списком (самый простой): одна строка на запись,
`ordinary <путь>` или `risky <путь>`; пустые строки и строки с `#` пропускаются.
Запись со слэшем на конце — папка: покрывает только содержимое, сама папка
(путь без слэша) не считается (`docs/` не покрывает `docsx/` и `docs`).
Запись без слэша — точный путь (обычно файл): покрывает и его самого
(`docs/plans/a.md`), и всё внутри него. Если путь подходит под обе, побеждает
risky. Путь правки и запись принимаются только в уже каноническом виде: без точек и пустых
кусков, без ведущего слэша и обратных слэшей, каждый знак печатный (категории Unicode
C* и Z* запрещены, обычный пробел разрешён только внутри имени), сегмент не начинается
с пробела и не кончается точкой или пробелом, строка равна своей форме NFC.
Неканонический путь считается рискованным, а любая некорректная строка в
списке папок делает весь список недействительным. Нет файла, нечитаем или есть
непонятная строка: None, то есть всё рискованное (отказ закрыто). Словарь
{"ordinary": [...], "risky": [...]} принимается в decide() напрямую только с этими
двумя ключами и значениями-списками (или кортежами) строк, иначе недействителен.

Вызов: ci_decision.py --path P [--path P ...] [--classes ФАЙЛ] --hour 0-23
  --wait-min N --spend ДОЛЛАРЫ --event push|ready|deploy|night [--light]
Печатает одну строку JSON {class, suite, place, reason}; код 0 всегда, при ошибке
входа решение «risky, full» (класс: risky, набор: full, место: own).
"""
from __future__ import annotations

import argparse
import json
import math
import posixpath
import sys
import unicodedata
from pathlib import Path

EVENTS = ("push", "ready", "deploy", "night")
WAIT_LIMIT_MIN = 10
BUDGET_LIMIT_USD = 15.0
try:  # часы ночного окна (22/7) живут в night_window (enh-aa3198); здесь реэкспорт
    from night_window import NIGHT_END, NIGHT_START
except ModuleNotFoundError:  # загрузка ci_decision.py по пути файла (тесты, ci_protected_guard)
    import importlib.util

    _spec = importlib.util.spec_from_file_location(
        "hw_night_window", str(Path(__file__).with_name("night_window.py")))
    _night_window = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_night_window)
    globals().update({name: getattr(_night_window, name)
                      for name in ("NIGHT_END", "NIGHT_START")})


def parse_classes(text):
    """Разбирает текст списка папок; None при любой непонятной строке."""
    if not isinstance(text, str):
        return None
    out = {"ordinary": [], "risky": []}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) != 2 or parts[0] not in out:
            return None
        if not _folder_ok(parts[1]):
            return None
        out[parts[0]].append(parts[1])
    return out


def load_classes(path):
    """Читает файл списка папок; None при любой проблеме (отказ закрыто)."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    return parse_classes(text)


def _canonical(path):
    """Строка уже канонический относительный путь?

    Каждый знак печатный и не из категорий C* (управляющие, форматные, суррогаты,
    частные, неназначенные) и Z* (кроме обычного пробела внутри имени); нет
    обратного слэша и ведущего слэша; сегмент не пуст, не точка, не начинается
    с пробела и не кончается точкой или пробелом; строка равна своей форме NFC.
    """
    if not isinstance(path, str) or not path:
        return False
    if path != path.strip() or path.startswith("/") or "\\" in path:
        return False
    if unicodedata.normalize("NFC", path) != path:
        return False
    for ch in path:
        cat = unicodedata.category(ch)
        if cat[0] == "C" or (cat[0] == "Z" and ch != " "):
            return False
    return all(
        seg not in ("", ".", "..") and not seg.startswith(" ")
        and not seg.endswith((" ", "."))
        for seg in path.split("/")
    )


def _folder_ok(folder):
    """Папка каноническая, возможно с одним слэшем на конце (`docs/`)."""
    if not isinstance(folder, str):
        return False
    return _canonical(folder) or (folder.endswith("/") and _canonical(folder[:-1]))


def _norm(path):
    """Неканонический путь не нормализуется, а бракуется (отказ закрыто)."""
    return path if _canonical(path) else None


def _under(path, folder):
    """Путь лежит строго внутри папки; сама папка (путь без слэша) не считается."""
    f = posixpath.normpath(folder)
    return f != "." and path.startswith(f + "/")


def _covered(path, folder):
    """Путь покрыт записью списка.

    Запись со слэшем на конце — папка (только содержимое). Запись без слэша —
    точный путь: покрывает и его самого, и всё внутри него.
    """
    if _under(path, folder):
        return True
    return not folder.endswith("/") and path == posixpath.normpath(folder)


def _classes_valid(classes):
    """Ровно ключи ordinary и risky; значения только список или кортеж строк."""
    if not isinstance(classes, dict) or set(classes) != {"ordinary", "risky"}:
        return False
    return all(
        isinstance(classes[key], (list, tuple))
        and all(_folder_ok(f) for f in classes[key])
        for key in ("ordinary", "risky")
    )


def _path_class(path, classes):
    n = _norm(path)
    if n is None:
        return "risky"
    if any(_covered(n, f) for f in classes.get("risky", ())):
        return "risky"
    if any(_covered(n, f) for f in classes.get("ordinary", ())):
        return "ordinary"
    return "risky"


def decide(changed, classes, hour, wait_min, spend_usd, event, light_enabled=False):
    """Возвращает {class, suite, place, reason}; ValueError при плохом входе."""
    if event not in EVENTS:
        raise ValueError(f"неизвестное событие: {event!r}")
    if type(hour) is not int or not 0 <= hour <= 23:
        raise ValueError("час должен быть целым 0-23")
    for v in (wait_min, spend_usd):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise ValueError("ожидание и расход должны быть неотрицательными числами")

    if not changed:
        cls, why = "risky", "нет списка изменённых путей"
    elif classes is None:
        cls, why = "risky", "список папок недоступен"
    elif not _classes_valid(classes):
        cls, why = "risky", "список папок непонятный"
    elif any(_path_class(p, classes) == "risky" for p in changed):
        cls, why = "risky", "есть рискованный или незнакомый путь"
    else:
        cls, why = "ordinary", "все пути обычные"

    night = event == "night" or hour >= NIGHT_START or hour < NIGHT_END
    if cls == "risky":
        suite, why = "full", why + ", полный набор"
    elif night:
        suite, why = "full", why + ", ночь: полный набор"
    elif light_enabled is True:
        suite, why = "light", why + ", лёгкая проверка"
    else:
        suite, why = "full", why + ", лёгкая не включена: полный набор"

    if wait_min > WAIT_LIMIT_MIN:
        if spend_usd <= BUDGET_LIMIT_USD:
            place, why = "cloud", why + f", ожидание {wait_min:g} мин: облако"
        else:
            place, why = "own", why + ", свои раннеры: бюджет исчерпан"
    else:
        place = "own"
    return {"class": cls, "suite": suite, "place": place, "reason": why}


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def main(argv=None):
    p = _Parser(description=__doc__.splitlines()[0])
    p.add_argument("--path", action="append", default=[])
    p.add_argument("--classes")
    p.add_argument("--hour", type=int, required=True)
    p.add_argument("--wait-min", type=float, required=True)
    p.add_argument("--spend", type=float, required=True)
    p.add_argument("--event", required=True)
    p.add_argument("--light", action="store_true")
    try:
        a = p.parse_args(argv)
        classes = load_classes(a.classes) if a.classes else None
        out = decide(a.path, classes, a.hour, a.wait_min, a.spend, a.event, a.light)
    except (ValueError, TypeError) as e:
        out = {"class": "risky", "suite": "full", "place": "own",
               "reason": f"ошибка входа, отказ закрыто: {e}"}
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
