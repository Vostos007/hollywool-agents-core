"""Сторож защищённого раздела: явный список защищённых путей.

Решение владельца 11.11, вариант А: один файл со списком защищённых путей;
правка пути из списка требует отметки владельца, сужение списка
отклоняется всегда, разбор команд не применяется (три круга ревью находили
в нём бесконечные лазейки: кавычки, склейка, python -m, -c).

Список живёт в файле LIST_PATH (orchestration/ci_protected_paths.txt):
одна строка — один путь или glob, комментарии с #, хвостовой слэш каталога
равен dir/**. Подстановочные знаки: ** пересекает границы каталогов (и
допускает ноль каталогов: **/x.md ловит и корневой x.md), * и ? действуют
внутри одного сегмента; скобочные классы и обратные слэши не
поддерживаются. Любая непонятная строка делает весь список
недействительным (отказ закрыто). В списке стоят обязательные проверки, их
скрипты, workflow, сам список и сам сторож.

Вердикт по правкам PR (каждая несёт старый и новый путь и тексты до и
после; переименование несёт обе стороны, копия — только новую; исчезнувший путь
проверяется как удаление):
- сужение списка (хоть одна строка базы отсутствует в новой версии),
  удаление или переименование файла списка, непонятный список — отказ
  всегда, отметка владельца его не снимает: сузить список может только сам
  владелец;
- правка файла, подходящего под список базовой или новой версии
  (объединение: правка не уходит от защиты, добавленной в том же PR), —
  нужна отметка владельца; расширение списка новой строкой проходит без
  отметки;
- сужение списка рискованного (файл папок ordinary/risky, разбор общий с
  ci_decision.parse_classes, файл узнаётся по содержимому, а не по имени)
  и любое изменение файла, содержащего имя BUDGET_LIMIT_USD, — без отметки
  отказ, с отметкой пропуск.

Отметка владельца приходит аргументом от доверенного вызова (CI или хук):
сторож проверяет её наличие, а не происхождение; санкция снимает запреты,
кроме сужения списка защищённых путей.

Рабочий вход CI — guard_ci: сторож сам строит полный список правок между
двумя коммитами (collect_edits: git diff с распознаванием переименований
и копий, содержимое до и после через git show) и читает список защищённых
путей из деревьев обеих версий; готовый список правок снаружи не
принимается. Функция с готовым списком (guard_internal) — внутренний вход
для тестов. Путь канонизируется (обратные слэши, повторные слэши и ./
схлопываются; абсолютный путь, выход .. за корень и управляющие знаки —
отказ); сравнение с шаблонами без учёта регистра.

Чистые функции без сети; всё приходит аргументами. Выход: вердикт allow
или reject и одна строка причины. Некорректный вход — ValueError; команда
на любой ошибке отвечает отказом (отказ закрыто).

Вызов (рабочий, CI): ci_protected_guard.py --repo ПУТЬ --base SHA --head SHA
  [--owner-mark ОТМЕТКА]
Вызов (внутренний, тесты): ci_protected_guard.py --edit ПУТЬ СТАРЫЙ НОВЫЙ
  [--edit ...] [--protected ФАЙЛ] [--owner-mark ОТМЕТКА]
СТАРЫЙ и НОВЫЙ — файлы с текстом до и после правки; «-» значит «файла не было».
Печать: одна строка JSON {verdict, reason}; код 0 — разрешено, 2 — отклонено.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import posixpath
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

ALLOW, REJECT = "allow", "reject"
LIST_PATH = "orchestration/ci_protected_paths.txt"
BUDGET_NAME = "BUDGET_LIMIT_USD"
_EMPTY = {"ordinary": [], "risky": []}


def _load_ci_decision():
    """ci_decision.py из соседнего файла; второй разбор не заводим."""
    src = Path(__file__).with_name("ci_decision.py")
    spec = importlib.util.spec_from_file_location("hollywool_ci_decision_for_guard", src)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


parse_classes = _load_ci_decision().parse_classes


def _canonical(path):
    """Канонический относительный posix-путь; None, если путь непонятный.

    Обратные слэши заменяются на прямые, повторные слэши и ./ схлопываются
    normpath. Абсолютный путь, выход .. за корень и управляющие знаки
    (категории Unicode C*, включая NUL) не принимаются: непонятный путь это
    отказ. Защищённые пути сравниваются без учёта регистра.
    """
    if not isinstance(path, str) or not path:
        return None
    p = path.replace("\\", "/")
    if p.startswith("/"):
        return None
    p = posixpath.normpath(p)
    if p in (".", "..") or p.startswith("../"):
        return None
    if unicodedata.normalize("NFC", p) != p:
        return None
    if any(unicodedata.category(ch)[0] == "C" for ch in p):
        return None
    return p


def _side(text):
    """Список из текста; пустой текст (файла нет) — пустой список."""
    if text == "":
        return _EMPTY
    parsed = parse_classes(text)
    return parsed if parsed and (parsed["ordinary"] or parsed["risky"]) else None


def _check_classes(path, old, new):
    """Сужение рискованного покрытия; None, если файл не список папок."""
    o, n = _side(old), _side(new)
    if n is None:
        if o is None or old == "":
            return None  # не список папок ни до, ни после; нового файла не было
        return f"{path}: список папок стал непонятным"
    if o is None:
        o = _EMPTY
    gone = sorted(set(o["risky"]) - set(n["risky"]))
    if gone:
        return f"{path}: сужение списка рискованного: удалено {', '.join(gone)}"
    added = sorted(set(n["ordinary"]) - set(o["ordinary"]))
    if added:
        return f"{path}: сужение рискованного покрытия: в обычные добавлено {', '.join(added)}"
    return None


def _check_budget(path, old, new):
    """Защищён весь файл с именем потолка, а не отдельное присваивание."""
    if old != new and (BUDGET_NAME in old or BUDGET_NAME in new):
        return f"{path}: изменение файла потолка трат без отметки владельца"
    return None


# --- Список защищённых путей ----------------------------------------------------


def _pattern_ok(pat):
    """Шаблон понятен: относительный posix-путь из печатных знаков NFC.

    Сегменты не пустые и не точка/..; подстановочные знаки только * ? **;
    скобочные классы не поддерживаются (их молчаливая литеральность сузила
    бы защиту против ожиданий пишущего).
    """
    if not isinstance(pat, str) or not pat or "[" in pat or "]" in pat:
        return False
    if pat.startswith("/") or "\\" in pat:
        return False
    if unicodedata.normalize("NFC", pat) != pat:
        return False
    if any(unicodedata.category(ch)[0] == "C" for ch in pat):
        return False
    return all(seg not in ("", ".", "..") for seg in pat.split("/"))


def parse_protected(text):
    """Множество шаблонов из текста списка (нижний регистр); None — брак.

    Одна строка — один путь или glob; пустые строки и комментарии (#)
    пропускаются; хвостовой слэш каталога заменяется на dir/**. Любая
    непонятная строка делает весь список недействительным (отказ закрыто).
    """
    if not isinstance(text, str):
        return None
    out = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("/") and len(line) > 1:
            line += "**"
        if not _pattern_ok(line):
            return None
        out.add(line.lower())
    return out


_RE_CACHE = {}


def _pattern_regex(pat):
    """Скомпилированное регулярное выражение шаблона (с кэшем).

    ** пересекает границы каталогов, в паре со слэшем допускает ноль
    каталогов (**/x ловит и корневой x); * и ? действуют внутри одного
    сегмента; остальное литералы.
    """
    rx = _RE_CACHE.get(pat)
    if rx is None:
        out, i, n = [], 0, len(pat)
        while i < n:
            if pat.startswith("**/", i):
                out.append("(?:[^/]+/)*")
                i += 3
            elif pat.startswith("**", i):
                out.append(".*")
                i += 2
            elif pat[i] == "*":
                out.append("[^/]*")
                i += 1
            elif pat[i] == "?":
                out.append("[^/]")
                i += 1
            else:
                out.append(re.escape(pat[i]))
                i += 1
        rx = re.compile(r"\A" + "".join(out) + r"\Z")
        _RE_CACHE[pat] = rx
    return rx


def _match(patterns, path):
    """Канонический путь (любого регистра) подходит под один из шаблонов?"""
    low = path.lower()
    return any(_pattern_regex(p).match(low) for p in patterns)


# --- Сборщик правок ------------------------------------------------------------


class _GitFailure(Exception):
    """git не ответил или ответил непонятно; причина одной строкой."""


def _git_out(repo, *args, binary=False):
    """Вывод git как текст или байты; любая ошибка — _GitFailure."""
    try:
        p = subprocess.run(["git", "-C", str(repo), *args],
                           capture_output=True, timeout=180)
    except (OSError, subprocess.SubprocessError):
        raise _GitFailure("git не запустился или не уложился в срок")
    if p.returncode != 0:
        note = p.stderr.decode("utf-8", "replace").strip().splitlines()
        raise _GitFailure(note[-1][:160] if note else f"код выхода {p.returncode}")
    if binary:
        return p.stdout
    try:
        return p.stdout.decode("utf-8")
    except UnicodeDecodeError:
        raise _GitFailure("вывод git не разбирается как текст")


def _blob(repo, sha, path):
    """Содержимое файла коммита; ошибка чтения — _GitFailure."""
    try:
        return _git_out(repo, "show", f"{sha}:{path}", binary=True).decode(
            "utf-8", "surrogateescape")
    except _GitFailure:
        raise _GitFailure(f"не читается {path[:120]} из {sha[:12]}")


def collect_edits(repo, base_sha, head_sha):
    """Полный список правок: (старый путь, новый путь, до, после).

    У добавленного файла старый путь пуст, у удалённого пуст новый;
    переименование несёт обе стороны, копия — только новый путь. Ошибка
    git, неизвестный SHA, пустой diff при разных коммитах — ValueError.
    """
    if not (isinstance(base_sha, str) and base_sha
            and isinstance(head_sha, str) and head_sha):
        raise ValueError("нужны два непустых SHA")
    try:
        out = _git_out(repo, "diff", "--name-status", "-z", "--find-renames",
                       "--find-copies-harder", "--no-textconv", "--no-color",
                       base_sha, head_sha)
    except _GitFailure as e:
        raise ValueError(f"git diff не удался: {e}")
    toks = out.split("\0")
    edits = []
    i = 0
    try:
        while i < len(toks):
            if not toks[i]:
                i += 1
                continue
            kind = toks[i][0].upper()
            if kind in ("M", "T", "A"):
                path = toks[i + 1]
                old = _blob(repo, base_sha, path) if kind != "A" else ""
                edits.append(("", path, old, _blob(repo, head_sha, path))
                             if kind == "A" else (path, path, old,
                                                  _blob(repo, head_sha, path)))
                i += 2
            elif kind == "D":
                path = toks[i + 1]
                i += 2
                edits.append((path, "", _blob(repo, base_sha, path), ""))
            elif kind in ("R", "C"):
                old, new = toks[i + 1], toks[i + 2]
                i += 3
                edits.append((old, new, _blob(repo, base_sha, old),
                              _blob(repo, head_sha, new)) if kind == "R" else
                             ("", new, "", _blob(repo, head_sha, new)))
            else:
                raise IndexError
    except IndexError:
        raise ValueError(f"непонятная запись diff: {toks[i][:60]!r}")
    except _GitFailure as e:
        raise ValueError(f"содержимое правки не прочитано: {e}")
    if not edits and base_sha != head_sha:
        raise ValueError("пустой diff при разных коммитах, отказ")
    return edits


# --- Вердикты ------------------------------------------------------------------


def _expand_edit(edit):
    """Тройка или четвёрка в (старый путь, новый путь, до, после); None — брак.

    Тройка (путь, старый, новый) — правка одного пути; четвёрка несёт
    старый и новый путь переименования или копии. Хотя бы один путь
    непустой, тексты — строки.
    """
    if not isinstance(edit, (list, tuple)):
        return None
    if len(edit) == 3:
        path, old, new = edit
        old_path = new_path = path
    elif len(edit) == 4:
        old_path, new_path, old, new = edit
    else:
        return None
    if not (isinstance(old_path, str) and isinstance(new_path, str)
            and (old_path or new_path)
            and isinstance(old, str) and isinstance(new, str)):
        return None
    return old_path, new_path, old, new


def _sides(old_path, new_path, old, new):
    """Виртуальные стороны правки: (путь, текст до, текст после)."""
    if new_path and new_path == old_path:
        return [(new_path, old, new)]
    out = []
    if old_path:
        out.append((old_path, old, ""))  # по старому пути файла больше нет
    if new_path:
        out.append((new_path, "", new))  # по новому пути файл появился
    return out


def _norm_pattern(pattern):
    """Один шаблон из списка в нормальном виде; ValueError при браке."""
    if not isinstance(pattern, str):
        raise ValueError("шаблон защищённого пути должен быть строкой")
    p = pattern.strip().lower()
    if p.endswith("/") and len(p) > 1:
        p += "**"
    if not _pattern_ok(p):
        raise ValueError(f"непонятный шаблон защищённого пути: {pattern[:80]}")
    return p


def _list_rule(norm):
    """Правило самого списка (до проверки отметки): (шаблоны новой версии,
    расширен ли, причина отказа) или (None, False, None), если список не тронут.

    Сужение, исчезновение и непонятный список отклоняются всегда, даже с
    отметкой владельца. Первое появление списка в репозитории считается
    расширением: базы нет, сравнивать не с чем.
    """
    head_patterns, expanded = None, False
    for old_path, new_path, old, new in norm:
        if old_path == LIST_PATH and new_path != LIST_PATH:
            return None, False, (f"{old_path}: файл списка защищённых путей"
                                 " исчез или переименован, отказ")
        if new_path != LIST_PATH:
            continue
        base = parse_protected(old) if old_path == LIST_PATH else set()
        head = parse_protected(new)
        if head is None or base is None:
            return None, False, f"{new_path}: список защищённых путей непонятен, отказ"
        if not base <= head:
            gone = sorted(base - head)
            return None, False, (f"{new_path}: сужение списка защищённых путей:"
                                 f" убрано {', '.join(gone)}")
        head_patterns = head if head_patterns is None else head_patterns | head
        expanded = expanded or bool(head - base)
    return head_patterns, expanded, None


def guard_internal(edits, owner_mark="", protected=()):
    """Вердикт по готовому списку правок; ВНУТРЕННИЙ вход для тестов.

    Рабочий вход CI — guard_ci: список правок и защита вычисляются там по
    самому репозиторию, готовый список принять нельзя. Здесь защита —
    явный список шаблонов protected плюс строки файла списка из самих
    правок. ValueError при некорректном входе.
    """
    if not isinstance(owner_mark, str):
        raise ValueError("отметка владельца должна быть строкой")
    norm = []
    for e in edits:
        n = _expand_edit(e)
        if n is None:
            raise ValueError("правка — тройка (путь, старый, новый) или "
                             "четвёрка (старый путь, новый путь, старый, новый)")
        norm.append(n)
    if not norm:
        return {"verdict": REJECT, "reason": "пустой список правок, отказ"}
    patterns = {_norm_pattern(p) for p in protected}
    head_patterns, expanded, fatal = _list_rule(norm)
    if fatal is not None:
        return {"verdict": REJECT, "reason": fatal}
    if head_patterns:
        patterns |= head_patterns
    if owner_mark:
        return {"verdict": ALLOW, "reason": "отметка владельца: санкция на защищённое"}
    for old_path, new_path, old, new in norm:
        # Добавление, удаление, переименование: файл появился или исчез,
        # это правка даже при пустом тексте с обеих сторон.
        moved = not (new_path and new_path == old_path)
        for path, before, after in _sides(old_path, new_path, old, new):
            cpath = _canonical(path)
            if cpath is None:
                return {"verdict": REJECT,
                        "reason": f"{path}: непонятный путь"
                                  " (абсолютный, выход за корень или управляющие знаки), отказ"}
            if cpath == LIST_PATH:
                continue  # сам список проверен правилом сужения выше
            if (moved or before != after) and _match(patterns, cpath):
                return {"verdict": REJECT,
                        "reason": f"{path}: правка защищённого пути без отметки владельца"}
            reason = (_check_classes(cpath, before, after)
                      or _check_budget(cpath, before, after))
            if reason:
                return {"verdict": REJECT, "reason": reason}
    why = ("расширение списка защищённых путей" if expanded
           else "защищённый раздел не тронут")
    return {"verdict": ALLOW, "reason": why}


def _tree_file(repo, sha, path):
    """Текст файла из дерева коммита; файла нет — пустая строка; ошибка — _GitFailure."""
    if not _git_out(repo, "ls-tree", "-z", sha, "--", path):
        return ""
    return _git_out(repo, "show", f"{sha}:{path}")


def guard_ci(repo, base_sha, head_sha, owner_mark=""):
    """Рабочий вход CI: сторож сам собирает правки и защиту из git.

    Полный список правок строит collect_edits (готовый список снаружи
    принять нельзя), список защищённых путей читается из деревьев базовой и
    проверяемой версии и объединяется: правка не уходит от защиты,
    добавленной в том же PR. Ошибка git или непонятный список — отказ.
    """
    if not isinstance(owner_mark, str):
        raise ValueError("отметка владельца должна быть строкой")
    try:
        edits = collect_edits(repo, base_sha, head_sha)
    except ValueError as e:
        return {"verdict": REJECT, "reason": f"сборщик правок отказал: {e}"}
    try:
        base_pat = parse_protected(_tree_file(repo, base_sha, LIST_PATH))
        head_pat = (base_pat if head_sha == base_sha
                    else parse_protected(_tree_file(repo, head_sha, LIST_PATH)))
    except _GitFailure as e:
        return {"verdict": REJECT,
                "reason": f"список защищённых путей не читается: {e}"}
    if base_pat is None or head_pat is None:
        return {"verdict": REJECT, "reason": "список защищённых путей непонятен, отказ"}
    if not head_pat:
        return {"verdict": REJECT, "reason": f"{LIST_PATH}: список защищённых путей"
                " пуст или отсутствует, отказ"}
    if not base_pat <= head_pat:
        return {"verdict": REJECT, "reason": f"{LIST_PATH}: сужение списка защищённых путей:"
                f" убрано {', '.join(sorted(base_pat - head_pat))}"}
    result = guard_internal(edits, owner_mark=owner_mark, protected=base_pat | head_pat)
    if result["verdict"] == REJECT or owner_mark:
        return result
    try:
        for old_path, new_path, _, _ in edits:
            if old_path and old_path == new_path and _match(base_pat | head_pat, old_path):
                pathspec = ":(literal)" + old_path
                before = _git_out(repo, "ls-tree", "-z", base_sha, "--", pathspec).split(" ", 1)[0]
                after = _git_out(repo, "ls-tree", "-z", head_sha, "--", pathspec).split(" ", 1)[0]
                if before != after:
                    return {"verdict": REJECT, "reason":
                            f"{old_path}: правка защищённого пути без отметки владельца"}
    except _GitFailure as e:
        return {"verdict": REJECT, "reason": f"режим файла не прочитан: {e}"}
    return result


def _read(side_file):
    if side_file == "-":
        return ""
    return Path(side_file).read_text(encoding="utf-8")


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def main(argv=None):
    try:
        p = _Parser(description=__doc__.splitlines()[0])
        p.add_argument("--repo", help="рабочий вход: репозиторий с двумя коммитами")
        p.add_argument("--base", help="базовый SHA рабочего входа")
        p.add_argument("--head", help="проверяемый SHA рабочего входа")
        p.add_argument("--edit", action="append", nargs=3, default=[],
                       metavar=("ПУТЬ", "СТАРЫЙ", "НОВЫЙ"))
        p.add_argument("--protected", help="внутренний вход: файл списка защищённых путей")
        p.add_argument("--owner-mark", default="")
        a = p.parse_args(argv)
        if a.repo:
            if not a.base or not a.head:
                raise ValueError("с --repo нужны --base и --head")
            out = guard_ci(a.repo, a.base, a.head, a.owner_mark)
        else:
            if not a.edit:
                raise ValueError("нет правок для проверки")
            edits = [(path, _read(old_f), _read(new_f)) for path, old_f, new_f in a.edit]
            pat = ()
            if a.protected:
                parsed = parse_protected(_read(a.protected))
                if parsed is None:
                    raise ValueError("список защищённых путей непонятен")
                pat = parsed
            out = guard_internal(edits, a.owner_mark, pat)
    except (ValueError, TypeError, OSError) as e:
        out = {"verdict": REJECT, "reason": f"ошибка входа, отказ закрыто: {e}"}
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out["verdict"] == ALLOW else 2


if __name__ == "__main__":
    sys.exit(main())
