"""Чтение манифеста(-ов) — одна общая функция для всех читателей (гейт CI, хук, тесты).

Правило стороны (круг 2): сторона копии задаётся переменной окружения HW_SPLIT_SIDE,
а не файлом-признаком — файл PUBLIC_SNAPSHOT в head PR подложить легко, поэтому он
сторону не доказывает.
- HW_SPLIT_SIDE не задана или пустая — сторона private (закрытая по умолчанию);
- HW_SPLIT_SIDE=private — закрытый репо: manifest.private.yaml обязателен, а
  PUBLIC_SNAPSHOT в корне (файл, каталог или симлинк, любой тип — os.path.lexists) —
  ошибка «маркер открытой копии в закрытом дереве»;
- HW_SPLIT_SIDE=public — требуется одновременно обычный файл PUBLIC_SNAPSHOT в корне
  (не симлинк) и отсутствие manifest.private.yaml; читается только manifest.yaml;
- другое значение — ошибка «неизвестное HW_SPLIT_SIDE».

Без yaml-библиотеки: все читатели применяют один строгий построчный разбор.

Круг 3 ревью #902: три читателя (гейт .github/checks/manifest_sha.py, хук
hooks/instructions_check.py, hw-merge tools/hw_merge.py) обязаны получать записи только
отсюда и отказывать одинаково: симлинки обоих файлов манифестов, неканоничный path
(./, ../, абсолютный, обратные слэши, симлинк на файл), пустой закрытый манифест,
битый UTF-8, непарные и повторные кавычки, запись manifest-io не в manifest.yaml.
"""
import os
from pathlib import Path

PUBLIC_SNAPSHOT = "PUBLIC_SNAPSHOT"
PRIVATE_NAME = "manifest.private.yaml"


class ManifestRuleError(ValueError):
    """Нарушение правила открытой/закрытой копии; текст — готовое сообщение об отказе."""


def _bad_quotes(token: str) -> bool:
    """Непарные или повторные кавычки (находка 7 круга 3 #902: «sha256: "abc""» принималась):
    значение либо без кавычек, либо «"..."» / «'...'» целиком и без кавычек внутри."""
    if not token or (token[0] not in "\"'" and token[-1] not in "\"'"):
        return False
    return (len(token) < 2 or token[0] != token[-1]
            or token[1:-1].find(token[0]) != -1)


def parse_entries(text: str) -> list[dict]:
    """Разобрать записи манифеста, отказав при повторе имени или поля."""
    entries, seen, sections, current = [], set(), set(), None
    indent, field_indent = -1, None
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        level = len(line) - len(line.lstrip())
        if s.startswith("- name:"):
            if current is not None and level > indent:
                raise ManifestRuleError(f"{current['name']}: вложенная запись")
            raw_name = s.split(":", 1)[1].strip()
            if _bad_quotes(raw_name):
                raise ManifestRuleError(f"непарные кавычки имени: {raw_name}")
            name = raw_name.strip('"\'')
            if name in seen:
                raise ManifestRuleError(f"имя записи повторено: {name}")
            seen.add(name)
            current = {"name": name}
            entries.append(current)
            indent, field_indent = level, None
        elif s.startswith("-"):
            raise ManifestRuleError(f"неверное начало записи: {s}")
        elif current is not None and level > indent:
            if field_indent is None:
                field_indent = level
            elif level != field_indent:
                raise ManifestRuleError(f"{current['name']}: неверный отступ поля {s}")
            key, sep, value = s.partition(":")
            key = key.strip()
            if not sep or not key or not key.replace("-", "").replace("_", "").isalnum():
                raise ManifestRuleError(f"{current['name']}: неверное поле {s}")
            if key in current:
                raise ManifestRuleError(f"{current['name']}: повторено поле {key}")
            value = value.strip()
            if _bad_quotes(value):
                raise ManifestRuleError(f"{current['name']}: непарные кавычки поля {key}")
            current[key] = value.strip('"\'')
        elif level or not s.endswith(":") or s[:-1].strip().strip('"\'') in (
                "name", "path", "sha256", "output", "kind", "source", "version"):
            raise ManifestRuleError(f"поле вне записи: {s}")
        else:
            section = s[:-1].strip()
            if not section.replace("-", "").replace("_", "").isalnum():
                raise ManifestRuleError(f"неверный раздел {section}")
            if section in sections:
                raise ManifestRuleError(f"повторен раздел {section}")
            sections.add(section)
            current = None
    return entries


def path_problem(path: str) -> str | None:
    """Канон path (ревью круга 3 #902, п. 3): относительный POSIX-путь без '.', '..',
    пустых сегментов и обратных слэшей. None — каноничен, иначе готовый текст отказа."""
    if not path:
        return "у записи нет поля path"
    if "\\" in path:
        return "обратные слэши в path"
    if path.startswith("/"):
        return "абсолютный path"
    for part in path.split("/"):
        if part in ("", ".", ".."):
            return "неканоничный path (., .. или пустой сегмент)"
    return None


def parse_manifest_pair(public_text: str, private_text: str | None = None) -> dict[str, list[dict]]:
    """Разобрать пару текстов манифестов по единым правилам всех трёх читателей (гейт CI,
    хук, hw-merge по дереву git): находки 3–7 круга 3 #902 — один класс, и отказ у всех
    один. Отказ — ManifestRuleError с готовым сообщением: пустой закрытый манифест,
    повтор имени между файлами, неканоничный path записи, запись manifest-io вне
    manifest.yaml (и всё, что отказывает parse_entries). Возвращает {имя файла: записи}."""
    files = {"manifest.yaml": parse_entries(public_text)}
    if private_text is not None:
        entries = parse_entries(private_text)
        if not entries:
            raise ManifestRuleError("manifest.private.yaml без записей")
        files[PRIVATE_NAME] = entries
    names = [e["name"] for entries in files.values() for e in entries]
    if len(names) != len(set(names)):
        dup = sorted({n for n in names if names.count(n) > 1})
        raise ManifestRuleError(
            f"имя записи повторено между файлами манифеста - оставьте его в одном файле: {', '.join(dup)}")
    for label, entries in files.items():
        for entry in entries:
            why = path_problem(entry.get("path", ""))
            if why:
                raise ManifestRuleError(f"{entry['name']}: {why} ({label})")
    if PRIVATE_NAME in files and any(e["name"] == "manifest-io" for e in files[PRIVATE_NAME]):
        raise ManifestRuleError(
            "запись manifest-io должна быть в manifest.yaml, а не в manifest.private.yaml")
    return files


def split_side() -> str:
    """Сторона копии из HW_SPLIT_SIDE: «private» или «public»; нет переменной или пустая —
    private (отсутствие переменной открытую сторону не доказывает)."""
    raw = os.environ.get("HW_SPLIT_SIDE") or ""
    if not raw:
        return "private"
    if raw not in ("private", "public"):
        raise ManifestRuleError(f"неизвестное HW_SPLIT_SIDE: {raw}")
    return raw


def read_manifest_texts(root):
    """(текст manifest.yaml, текст manifest.private.yaml или None) по правилу стороны.

    Нечитаемый файл (нет доступа, битая кодировка) отдаётся как есть (OSError/ValueError) —
    читатель отказывает так же, как для нечитаемого manifest.yaml сейчас.
    """
    root = Path(root)
    side = split_side()
    public_path = root / "manifest.yaml"
    # симлинк manifest.yaml — тот же отказ, что для manifest.private.yaml (круг 3, п. 5)
    if os.path.islink(public_path) or (os.path.lexists(public_path) and not public_path.is_file()):
        raise ManifestRuleError("manifest.yaml не обычный файл")
    public = public_path.read_text(encoding="utf-8")
    private = root / PRIVATE_NAME
    marker = root / PUBLIC_SNAPSHOT
    if side == "private":
        if os.path.lexists(marker):
            raise ManifestRuleError("маркер открытой копии в закрытом дереве")
        if os.path.islink(private) or (os.path.lexists(private) and not private.is_file()):
            raise ManifestRuleError("manifest.private.yaml не обычный файл")
        if not private.exists():
            raise ManifestRuleError("manifest.private.yaml отсутствует в закрытом репо")
        return public, private.read_text(encoding="utf-8")
    if not os.path.lexists(marker) or os.path.islink(marker) or not marker.is_file():
        raise ManifestRuleError("public: в корне нет обычного файла PUBLIC_SNAPSHOT (HW_SPLIT_SIDE=public)")
    if os.path.lexists(private):
        raise ManifestRuleError("закрытый манифест в открытой копии (HW_SPLIT_SIDE=public)")
    return public, None


def _has_symlink_prefix(root: Path, rel_path: str) -> bool:
    """True, если сам путь или любой каталог-префикс под root — симлинк."""
    cur = root
    for part in Path(rel_path).parts:
        cur = cur / part
        if os.path.islink(cur):
            return True
    return False


def read_manifest(root):
    """Единая точка чтения и разбора пары манифестов из рабочего дерева (гейт CI и хук;
    hw-merge проверяет те же правила по дереву git через parse_manifest_pair). Правило
    стороны HW_SPLIT_SIDE, все общие проверки parse_manifest_pair, плюс: оба файла
    манифестов и файл каждой записи — обычные файлы, не симлинки. Отказ — всегда
    ManifestRuleError с готовым сообщением, включая нечитаемый файл и битый UTF-8.
    Возвращает (тексты: {имя файла: текст}, записи: {имя файла: [записи]})."""
    try:
        public, private = read_manifest_texts(root)
    except ManifestRuleError:
        raise
    except (OSError, ValueError) as exc:
        raise ManifestRuleError(f"манифест не читается: {exc}") from exc
    files = parse_manifest_pair(public, private)
    root = Path(root)
    for label, entries in files.items():
        for entry in entries:
            if _has_symlink_prefix(root, entry.get("path", "")):
                raise ManifestRuleError(
                    f"{entry['name']}: path указывает на симлинк, а не обычный файл ({label})")
    texts = {"manifest.yaml": public}
    if private is not None:
        texts[PRIVATE_NAME] = private
    return texts, files
