#!/usr/bin/env python3
"""Хук Claude на InstructionsLoaded (круг 4-5): тихий contour instructions check.

Sol-P1 (runtime path): корень чекаута резолвится от РАСПОЛОЖЕНИЯ ФАЙЛА хука
(Path(__file__).parents[1]) - команда регистрации не зависит от $AGENTS_HOME, который
в среде Claude-сессии не задан ($AGENTS_HOME в команде превратился бы в /hooks/...).
Payload события читается (stdin) и пишется в журнал: проверка привязана к реально
загруженному источнику. Sol-P2: собственный SHA сверяется с записью в manifest.yaml.
Всегда код 0; AGY SessionStart получает {}, остальные события — пустой stdout.
Негатив пишется строкой в журнал."""
import hashlib
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]          # корень чекаута - не env
INSTALL = ROOT / "install"
sys.path.insert(0, str(INSTALL))
CORE_BYTES = None
LOG = Path(os.environ.get("HW_INSTRUCTIONS_LOG") or (
    Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    / "hollywool-agents" / "instructions-check.log"))


def _log(line: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def _bad_quotes(token: str) -> bool:
    # Зеркало install/manifest_io.py._bad_quotes: разборы обязаны совпадать до импорта модуля.
    if not token or (token[0] not in "\"'" and token[-1] not in "\"'"):
        return False
    return (len(token) < 2 or token[0] != token[-1]
            or token[1:-1].find(token[0]) != -1)


def _parse_entries(text: str) -> list[dict]:
    # До проверки SHA нельзя исполнять manifest_io; семантика сверяется после проверки.
    entries, seen, sections, current = [], set(), set(), None
    indent, field_indent = -1, None
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        level = len(line) - len(line.lstrip())
        if s.startswith("- name:"):
            if current is not None and level > indent:
                raise ValueError(f"{current['name']}: вложенная запись")
            raw_name = s.split(":", 1)[1].strip()
            if _bad_quotes(raw_name):
                raise ValueError(f"непарные кавычки имени: {raw_name}")
            name = raw_name.strip('"\'')
            if name in seen:
                raise ValueError(f"имя записи повторено: {name}")
            seen.add(name)
            current = {"name": name}
            entries.append(current)
            indent, field_indent = level, None
        elif s.startswith("-"):
            raise ValueError(f"неверное начало записи: {s}")
        elif current is not None and level > indent:
            if field_indent is None:
                field_indent = level
            elif level != field_indent:
                raise ValueError(f"{current['name']}: неверный отступ поля {s}")
            key, sep, value = s.partition(":")
            key = key.strip()
            if not sep or not key or not key.replace("-", "").replace("_", "").isalnum():
                raise ValueError(f"{current['name']}: неверное поле {s}")
            if key in current:
                raise ValueError(f"{current['name']}: повторено поле {key}")
            value = value.strip()
            if _bad_quotes(value):
                raise ValueError(f"{current['name']}: непарные кавычки поля {key}")
            current[key] = value.strip('"\'')
        elif level or not s.endswith(":") or s[:-1].strip().strip('"\'') in (
                "name", "path", "sha256", "output", "kind", "source", "version"):
            raise ValueError(f"поле вне записи: {s}")
        else:
            section = s[:-1].strip()
            if not section.replace("-", "").replace("_", "").isalnum():
                raise ValueError(f"неверный раздел {section}")
            if section in sections:
                raise ValueError(f"повторен раздел {section}")
            sections.add(section)
            current = None
    return entries


def _manifest_sha_ok() -> tuple[bool, str]:
    """Sol-P2 (перепроверка 3): provenance ДО check и покрывает ТРИ исполняемые части -
    сам хук, импортируемый install/instructions.py и install/manifest_io.py (общий читатель
    манифестов). manifest_io сверяется ДО импорта: сначала SHA записи manifest-io по сырому
    manifest.yaml, только потом импорт и чтение обоих файлов по правилу стороны HW_SPLIT_SIDE
    (install/manifest_io.py). Нарушение правила или нечитаемый файл (любой из двух) - отказ,
    как раньше для manifest.yaml."""
    # manifest-io до импорта: несовпадение - отказ без исполнения подменённого модуля
    for rel in ("manifest.yaml", "install/manifest_io.py"):
        cur = ROOT
        for part in Path(rel).parts:
            cur = cur / part
            if os.path.islink(cur):
                return False, f"manifest-io: {rel} или его каталог — симлинк"
    try:
        raw_manifest = (ROOT / "manifest.yaml").read_text(encoding="utf-8")
        io_bytes = (ROOT / "install" / "manifest_io.py").read_bytes()
        io_sha = hashlib.sha256(io_bytes).hexdigest()
    except (OSError, ValueError):  # ValueError: битый UTF-8 манифеста — отказ, не трейсбек (круг 3, п. 5)
        return False, "manifest-io: manifest.yaml или manifest_io.py не читается"
    try:
        bootstrap_entries = _parse_entries(raw_manifest)
    except ValueError as e:
        return False, f"manifest: {e}"
    io_entry = next((e for e in bootstrap_entries if e["name"] == "manifest-io"), None)
    if io_entry is None:
        return False, "запись manifest-io отсутствует в manifest.yaml"
    if io_entry.get("path") != "install/manifest_io.py":
        return False, "manifest-io: неверный path"
    if io_entry.get("sha256") != io_sha:
        return False, "manifest_io.py: SHA не совпадает с manifest.yaml"
    # исполняются ровно проверенные байты, а не то, что найдёт import (пакет
    # install/manifest_io/__init__.py обошёл бы сверку: ревью Codex #902, п. 4)
    try:
        import types
        io_mod = types.ModuleType("manifest_io")
        io_mod.__file__ = str(ROOT / "install" / "manifest_io.py")
        exec(compile(io_bytes, io_mod.__file__, "exec"), io_mod.__dict__)
        ManifestRuleError, read_manifest = io_mod.ManifestRuleError, io_mod.read_manifest
        if io_mod.parse_entries(raw_manifest) != bootstrap_entries:
            return False, "manifest-io: разбор манифеста не совпадает"
    except Exception as e:  # noqa: BLE001 - любой сбой проверенного модуля = отказ хука
        return False, f"manifest_io недоступен: {e}"
    try:
        # единая точка чтения: правило стороны, симлинки обоих файлов, канон path, пустой
        # закрытый манифест, кавычки, место записи manifest-io (круг 3, находки 3–7)
        texts, files = read_manifest(ROOT)
    except ManifestRuleError as e:
        return False, str(e)
    if texts["manifest.yaml"] != raw_manifest:
        return False, "manifest.yaml изменился после проверки manifest-io"
    entries = files["manifest.yaml"] + files.get(io_mod.PRIVATE_NAME, [])
    global CORE_BYTES
    core_bytes = None
    # resolve(): хук, запущенный через симлинк, обязан сверять путь записи, а не падать
    # с ValueError на path.relative_to(ROOT) (круг 3, п. 1)
    for name, path in (("instructions-check", Path(__file__).resolve()),
                       ("instructions-core", ROOT / "install" / "instructions.py")):
        try:
            data = path.read_bytes()
            my_sha = hashlib.sha256(data).hexdigest()
            if name == "instructions-core":
                core_bytes = data
        except OSError:
            return False, f"{path.name}: файл не читается"
        entry = next((e for e in entries if e["name"] == name), None)
        if entry is None:
            return False, f"запись {name} отсутствует в manifest.yaml"
        expected_path = path.relative_to(ROOT).as_posix()
        if entry.get("path") != expected_path:
            return False, f"{name}: неверный path"
        if entry.get("sha256") != my_sha:
            return False, f"{path.name}: SHA не совпадает с manifest.yaml"
    CORE_BYTES = core_bytes
    return True, ""


def main() -> int:
    source = ""
    agy = os.environ.get("HW_HOOK_FORMAT") == "antigravity"
    try:
        payload = json.load(sys.stdin)  # payload InstructionsLoaded: источник, который загрузился
        if not isinstance(payload, dict):
            raise ValueError("payload не объект")
        agy = agy or payload.get("hookEventName") == "SessionStart" or any(
            key in payload for key in ("conversationId", "workspacePaths", "artifactDirectoryPath")
        )
        source = str(payload.get("source") or payload.get("path") or "")
    except (json.JSONDecodeError, ValueError, TypeError) as e:
        # Sol-P2 (перепроверка 3): причина malformed payload - в журнал (тип исключения, без сырого тела)
        _log(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} instructions hook: malformed payload: {type(e).__name__}")
    if agy:
        print("{}", flush=True)
    ok, why = _manifest_sha_ok()  # provenance ДО check: изменённая зависимость не выполняет проверку
    if not ok:
        _log(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} instructions hook: {why} - проверка не считается доверенной")
        return 0
    try:
        import types
        core = types.ModuleType("_verified_instructions_core")
        core.__file__ = str(ROOT / "install" / "instructions.py")
        sys.modules[core.__name__] = core
        exec(compile(CORE_BYTES, core.__file__, "exec"), core.__dict__)
        rep = core.check(root=ROOT)
        if not rep.get("ok"):
            _log(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} instructions check not ok "
                 f"(source={source or 'n/a'}; "
                 f"{[x['harness'] + ':' + x['status'] for x in rep.get('targets', []) if x['status'] != 'ok']})")
    except Exception as e:  # P2 круга 4: тип исключения - в журнал, не молча
        _log(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} instructions check: исключение {type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
