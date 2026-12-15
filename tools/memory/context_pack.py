#!/usr/bin/env python3
"""context_pack — пакет памяти проекта из gbrain на старт сессии (ADR 0002,
задача TruthSource #200; потребитель пакета — хук SessionStart Claude Code).

Подкоманды:
  refresh --project P [--gbrain-cmd CMD] [--json]
      Собирает проверенные страницы memory/<P>/ из gbrain и атомарно записывает
      $XDG_STATE_HOME/hw-run/context-pack/<P>.md + <P>.json (slugs пакета,
      время, число кандидатов). Список — list_pages порциями по 100
      (slug_prefix, where {"status": "verified"}, sort updated_asc, продолжение
      updated_after + updated_after_slug, курсор — updated_at_iso); больше 2000
      строк — отказ с причиной, не тихое усечение. Статус каждой страницы
      берётся из get_page: фильтр verified применяется дважды — where на
      сервере и шапка из get_page; страницы без шапки/статуса в пакет не идут,
      гипотезы не идут.
      Отбор под бюджет 1000 токенов (оценка 1 токен ≈ 3.5 байта UTF-8, как
      TruthSource scripts/startup_budget.py; бюджет — на весь файл): сначала
      правила ядра — в заголовке или описании есть слово, начинающееся с одного
      из (без учёта регистра): секрет, ключ, токен, пароль, infisical, доступ, прод, боев,
      деньг, платеж, платёж, оплат, клиент, необратим, удал; остальные следом
      по checked (свежие выше), при равенстве по slug. Строки, чей stem уже
      есть ссылкой в локальном MEMORY.md проекта
      (~/.claude/projects/<папка>/memory), пропускаются — они грузятся и так.
      Строка пакета: `- <описание или title> (gbrain: <slug>)`, описание
      обрезано до 200 знаков. Шапка одна: `Память проекта P из gbrain
      (проверенное, N из M, собрано <дата>):`.
  refresh-all [--root ~/.claude/projects] [--gbrain-cmd CMD]
      То же по каждому R/*/memory с записями (как memmigrate apply-all:
      claude-tmp и scratchpad пропускаются, имя проекта через project_name).
      Отказ одного проекта не мешает другим, итоговый код ненулевой.
  hook
      Хук SessionStart Claude Code: читает JSON со stdin (поле cwd), определяет
      проект — главная рабочая копия по `git -C cwd rev-parse
      --path-format=absolute --git-common-dir` (оканчивается на /.git →
      родитель; иначе сам каталог; не git → cwd), путь → имя папки Claude
      (каждый / и . → -) → project_name. Печатает {"hookSpecificOutput":
      {"hookEventName": "SessionStart", "additionalContext": <пакет>}}. Пакета
      нет — короткая строка-замена; пакет старше 3 суток (дата из sidecar
      .json, иначе из шапки) — пометка «(устарел: собран <дата>)» в шапке.
      Хук в сеть не ходит, завершается кодом 0; любой сбой до печати —
      короткая строка о сбое в additionalContext, без трассировки.

Подмена gbrain (--gbrain-cmd, тесты): команда получает на stdin JSON
{"tool": ..., "arguments": ...} и печатает ответ инструмента JSON. По умолчанию
вызов через gbrain_mcp.call/resolve_token из <AGENTS_HOME или ~/Dev>/
gbrain-context/scripts — как put-команда memmigrate. Таймаут одного вызова —
30 с (переопределяется переменной CONTEXT_PACK_TIMEOUT_S — стык для тестов).

Границы честности:
- слова ядра ищутся с начала слова в заголовке и описании (тело не смотрится):
  «прод» ловит и «продукт», «удал» — «удалённый»; ошибка в пользу включения;
- текст ошибки gbrain (поле ответа, stderr команды) в вывод не идёт вовсе:
  только имя вызова и код выхода — сервер может повторить в ошибке что угодно;
- «проверенное, N из M»: M — страницы, прошедшие оба фильтра verified; N —
  строки пакета (локальный индекс и бюджет режут N, не M);
- датой пакета считается дата машины, где прошёл refresh; пометка «устарел»
  ставится только когда дату удалось прочитать;
- сбой любого вызова gbrain (код ≠0, таймаут, битый JSON, isError) оставляет
  прежние файлы пакета нетронутыми, код 1 с причиной на stderr;
- этот инструмент пакет обратно не читает; то, что хук реально отдал пакет в
  сессию, проверяется отдельно, при живом старте сессии.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import memclean
import memmigrate

GBRAIN_TIMEOUT_S = 30.0     # сек на один вызов list_pages/get_page
PAGE_LIMIT = 100            # порция list_pages (предел сервера)
MAX_ROWS = 2000             # больше — отказ с причиной, не усечение
BYTES_PER_TOKEN = 3.5       # оценка TruthSource scripts/startup_budget.py
BUDGET_BYTES = int(1000 * BYTES_PER_TOKEN)  # весь файл: ≈1000 токенов
DESC_MAX = 200              # знаков описания в строке пакета
STALE_DAYS = 3              # «устарел: собран …» в шапке хука
GIT_TIMEOUT_S = 5.0         # rev-parse в хуке; сети он не касается
CORE_WORDS = ("секрет", "ключ", "токен", "пароль", "infisical", "доступ",
              "прод", "боев", "деньг", "платеж", "платёж", "оплат", "клиент",
              "необратим", "удал")
NO_PACK_TEXT = ("Пакета памяти gbrain для {project} нет; "
                "локальный индекс MEMORY.md загружен как обычно.")


class GbrainError(Exception):
    """Сбой gbrain или ответ вне контракта: одна строка причины."""


def today() -> date:
    """Локальная дата машины (не UTC): пометки «собрано» и «устарел» на неё."""
    return datetime.now(timezone.utc).astimezone().date()


def gbrain_timeout() -> float:
    """30 с по умолчанию; CONTEXT_PACK_TIMEOUT_S — стык для тестов отказов."""
    raw = os.environ.get("CONTEXT_PACK_TIMEOUT_S")
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return GBRAIN_TIMEOUT_S
        if value > 0:
            return value
    return GBRAIN_TIMEOUT_S


# --------------------------------------------------------------- вызов gbrain

class Gbrain:
    """Один вызов инструмента gbrain: подставная команда или gbrain_mcp.

    Любая неудача (код ≠0, таймаут, битый JSON, isError, не объект) —
    GbrainError с причиной в одну строку. Ничего не пишет и не ретраит.
    """

    def __init__(self, cmd: str | None = None):
        self.cmd = cmd

    def call(self, tool: str, arguments: dict) -> dict:
        if self.cmd:
            return self._via_cmd(tool, arguments)
        return self._via_mcp(tool, arguments)

    def _via_cmd(self, tool: str, arguments: dict) -> dict:
        request = json.dumps({"tool": tool, "arguments": arguments},
                             ensure_ascii=False)
        try:
            proc = subprocess.run(
                shlex.split(self.cmd), input=request, capture_output=True,
                text=True, timeout=gbrain_timeout(), check=False,
            )
        except subprocess.TimeoutExpired:
            raise GbrainError(
                f"вызов {tool} превысил таймаут {gbrain_timeout():g} с") from None
        except OSError as exc:
            raise GbrainError(
                f"команда gbrain не запущена ({type(exc).__name__})") from None
        if proc.returncode != 0:
            # stderr команды не печатается: в нём может оказаться что угодно
            raise GbrainError(f"код {proc.returncode} на вызове {tool}")
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            raise GbrainError(f"битый JSON в ответе на {tool}") from None
        if not isinstance(payload, dict):
            raise GbrainError(f"ответ на {tool} — не объект JSON")
        if payload.get("_isError"):
            raise GbrainError(f"isError на вызове {tool} (текст ошибки не печатается)")
        return payload

    def _via_mcp(self, tool: str, arguments: dict) -> dict:
        root = os.environ.get("AGENTS_HOME") or str(Path.home())
        scripts = Path(root) / "Dev" / "gbrain-context" / "scripts"
        if not (scripts / "gbrain_mcp.py").is_file():
            raise GbrainError(f"gbrain_mcp.py не найден: {scripts}")
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        try:
            import gbrain_mcp
        except ImportError as exc:
            raise GbrainError(
                f"gbrain_mcp не импортируется ({type(exc).__name__})") from None
        try:
            token, _source = gbrain_mcp.resolve_token()
        except (gbrain_mcp.TokenError, OSError) as exc:
            raise GbrainError(
                f"токен gbrain недоступен ({type(exc).__name__})") from None
        try:
            payload = gbrain_mcp.call(tool, arguments, gbrain_mcp.env_url(),
                                      token, max_time=int(gbrain_timeout()))
        except (OSError, ValueError, KeyError, TypeError, AttributeError,
                IndexError) as exc:
            raise GbrainError(
                f"ошибка ответа MCP на {tool} ({type(exc).__name__})") from None
        if not isinstance(payload, dict):
            raise GbrainError(f"ответ на {tool} — не объект JSON")
        if payload.get("_isError"):
            raise GbrainError(f"isError на вызове {tool} (текст ошибки не печатается)")
        return payload


def list_verified(gbrain: Gbrain, project: str) -> list:
    """Строки list_pages по slug_prefix memory/<project>/, where verified.

    Порции по 100 с продолжением (updated_after + updated_after_slug) до
    исчерпания; повтор курсора без новых slug останавливает цикл, больше
    MAX_ROWS строк — GbrainError. Повторы slug сгоняются (контроль от сервера,
    который вернул курсорную строку снова).
    """
    rows, seen = [], set()
    arguments = {
        "slug_prefix": f"memory/{project}/",
        "where": {"status": "verified"},
        "sort": "updated_asc",
        "limit": PAGE_LIMIT,
    }
    while True:
        payload = gbrain.call("list_pages", arguments)
        page = payload.get("items")
        if not isinstance(page, list):
            raise GbrainError("list_pages отдал ответ без items")
        fresh = [r for r in page
                 if isinstance(r, dict) and r.get("slug")
                 and r["slug"] not in seen]
        if not fresh and page:
            break  # сервер повторяет курсор — продолжать нечему
        for row in fresh:
            seen.add(row["slug"])
        rows.extend(fresh)
        if len(rows) > MAX_ROWS:
            raise GbrainError(f"по memory/{project}/ больше {MAX_ROWS} строк —"
                              " отказ, не усечение")
        if len(page) < PAGE_LIMIT or not page:
            break
        last = page[-1]
        cursor = last.get("updated_at_iso") or last.get("updated_at")
        if not cursor:
            break  # сервер не дал курсор — продолжить нечем
        arguments["updated_after"] = cursor
        arguments["updated_after_slug"] = last["slug"]
    return rows


def unwrap_quoted(text):
    """Снять обёртку «quoted conversation excerpt» gbrain 0.60 (та же форма,
    что unwrap_quoted в gbrain-context/scripts/gbrain_put.py); остальное — как есть."""
    if not isinstance(text, str):
        return text
    lines = text.rstrip("\n").split("\n")
    if len(lines) < 4 or not lines[0].startswith("[quoted "):
        return text
    fence = re.fullmatch(r"(`{3,})text[ \t]*", lines[1])
    if not fence:
        return text
    closing = re.fullmatch(re.escape("`" * len(fence.group(1))) + r"[ \t]*",
                           lines[-1])
    if not closing:
        return text
    return "\n".join(lines[2:-1])


def header_fields(body: str) -> dict:
    """Поля «key: value» из шапки --- … --- тела; шапки нет — пусто."""
    lines = body.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}
    fields = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return fields
        key, sep, value = line.partition(":")
        if sep and key.strip():
            fields[key.strip()] = value.strip().strip("'\"")
    return {}


def page_info(payload: dict, fallback_title: str = "") -> dict:
    """(status, checked, title, description, body) из ответа get_page.

    Поля собираются из шапки тела и из pages.frontmatter (значения-строки
    разворачиваются из обёртки «quoted …»); frontmatter сильнее. Статуса нет
    нигде — status None: вызывающий страницу не включает.
    """
    body = unwrap_quoted(payload.get("compiled_truth") or "")
    fields = header_fields(body)
    frontmatter = payload.get("frontmatter")
    if isinstance(frontmatter, dict):
        for key, value in frontmatter.items():
            if isinstance(value, str):
                fields[key] = unwrap_quoted(value).strip()
            else:
                fields[key] = value
    status = fields.get("status")
    return {
        "status": (status or "").strip() or None,
        "checked": str(fields.get("checked") or "")[:10],
        "title": str(payload.get("title") or fields.get("title")
                     or fallback_title or ""),
        "description": str(fields.get("description") or ""),
        "body": body,
    }


CORE_RE = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, CORE_WORDS)) + r")",
                     re.IGNORECASE)


def is_core(info: dict) -> bool:
    """Правило ядра: слово ядра с начала слова в заголовке или описании.

    Тело не смотрится: в длинном уроке слово ядра встречается почти всегда, и
    ядром стало бы всё. Начало слова отсекает «включить» для «ключ»."""
    text = " ".join((info["title"], info["description"]))
    return bool(CORE_RE.search(text))


def sort_key(info: dict):
    """Ядро первым; внутри группы свежий checked выше, равенство — по slug.

    Без даты проверки — в конец своей группы (0 старше любой отрицательной
    отметки времени).
    """
    stamp = 0.0
    if info["checked"]:
        try:
            stamp = -datetime.fromisoformat(info["checked"]).timestamp()
        except ValueError:
            stamp = 0.0
    return (0 if info["core"] else 1, stamp, info["slug"])


def collect_candidates(gbrain: Gbrain, project: str) -> list:
    """Кандидаты пакета: list_verified + get_page, только verified из шапки."""
    candidates = []
    for row in list_verified(gbrain, project):
        slug = row["slug"]
        payload = gbrain.call("get_page", {"slug": slug})
        info = page_info(payload, fallback_title=str(row.get("title") or ""))
        if info["status"] != "verified":
            continue  # гипотеза или страница без статуса — не кандидат
        info["slug"] = slug
        info["core"] = is_core(info)
        candidates.append(info)
    return candidates


# --------------------------------------------------------------- сборка пакета

def local_index_stems(projects_root: Path, project: str) -> set:
    """Stems (нижний регистр) записей, на которые ссылается MEMORY.md проекта.

    Папки проекта — R/<имя>, где project_name(имя) == project. Нечитаемый
    индекс даёт пустое множество: дедупликация просто не сработает.
    """
    stems = set()
    if not projects_root.is_dir():
        return stems
    for sub in sorted(projects_root.iterdir()):
        if memmigrate.project_name(sub.name) != project:
            continue
        index = sub / "memory" / "MEMORY.md"
        if not index.is_file():
            continue
        try:
            text = index.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.split("\n"):
            match = memclean.ENTRY_RE.match(line)
            if match:
                stems.add(match.group("target").rsplit("/", 1)[-1][:-3].lower())
    return stems


def pack_line(info: dict) -> str:
    desc = info["description"] or info["title"]
    if len(desc) > DESC_MAX:
        desc = desc[:DESC_MAX]
    return f"- {desc} (gbrain: {info['slug']})"


def build_pack(project: str, candidates: list, stems: set) -> tuple:
    """(текст пакета, N строк, M кандидатов, slugs) под бюджет байтов.

    Ядро первым (sort_key), строка, не влезающая в бюджет, завершает набор;
    финальная проверка байтов ловит и разницу ширины N в шапке.
    """
    built_on = today().isoformat()
    ordered = sorted(candidates, key=sort_key)
    lines, slugs = [], []
    for info in ordered:
        if info["slug"].rsplit("/", 1)[-1] in stems:
            continue  # stem уже в локальном индексе — грузится и так
        lines.append(pack_line(info))
        slugs.append(info["slug"])
    while True:
        text = (f"Память проекта {project} из gbrain "
                f"(проверенное, {len(lines)} из {len(candidates)}, "
                f"собрано {built_on}):\n") + "".join(f"{line}\n" for line in lines)
        size = len(text.encode("utf-8"))
        if size <= BUDGET_BYTES or not lines:
            return text, len(lines), len(candidates), slugs, size
        lines.pop()
        slugs.pop()


# --------------------------------------------------------------- файлы пакета

def pack_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") \
        or Path(os.environ.get("HOME") or str(Path.home())) / ".local" / "state"
    return Path(base) / "hw-run" / "context-pack"


def write_atomic(path: Path, text: str) -> None:
    """Атомарно (tmp + os.replace), права 0600 — как состояние hw-run."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.parent / f"{path.name}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC,
                 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, path)


def default_projects_root() -> Path:
    return Path(os.environ.get("HOME") or str(Path.home())) / ".claude" / "projects"


def refresh_project(project: str, gbrain_cmd: str | None = None,
                    projects_root: Path | None = None) -> dict:
    """Собрать пакет проекта и записать <P>.md + <P>.json; вернуть отчёт.

    GbrainError уходит наружу до любых записей: прежние файлы остаются целыми.
    """
    gbrain = Gbrain(gbrain_cmd)
    candidates = collect_candidates(gbrain, project)
    stems = local_index_stems(projects_root or default_projects_root(), project)
    text, lines, total, slugs, size = build_pack(project, candidates, stems)
    report = {
        "project": project,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "date": today().isoformat(),
        "candidates": total,
        "lines": lines,
        "bytes": size,
        "slugs": slugs,
    }
    write_atomic(pack_dir() / f"{project}.md", text)
    write_atomic(pack_dir() / f"{project}.json",
                 json.dumps(report, ensure_ascii=False, indent=1) + "\n")
    return report


# --------------------------------------------------------------- CLI refresh

def refuse(reason: str) -> None:
    print(f"Отказ: {reason}", file=sys.stderr)
    sys.exit(1)


def cmd_refresh(args) -> None:
    project = args.project.strip()
    if not project:
        refuse("--project пустой")
    try:
        report = refresh_project(project, args.gbrain_cmd)
    except GbrainError as exc:
        refuse(str(exc))
    md = pack_dir() / f"{project}.md"
    if args.json:
        print(json.dumps({**report, "pack": str(md),
                          "index": str(pack_dir() / f"{project}.json")},
                         ensure_ascii=False))
    else:
        print(f"Проект: {project}")
        print(f"Пакет: {md} — {report['lines']} строк из "
              f"{report['candidates']} проверенных "
              f"({report['bytes']} байт ≈ "
              f"{round(report['bytes'] / BYTES_PER_TOKEN)} токенов)")
        print(f"Индекс: {pack_dir() / f'{project}.json'}")


def cmd_refresh_all(args) -> None:
    root = Path(args.root).expanduser()
    if not root.is_dir():
        refuse(f"корень не найден: {root}")
    done, failed = [], []
    skipped = {"no_memory": 0, "path_rule": 0, "empty": 0}
    for sub in sorted(root.iterdir()):
        memdir = sub / "memory"
        if not memdir.is_dir():
            skipped["no_memory"] += 1
            continue
        posix = memdir.resolve().as_posix()
        if "claude-tmp" in posix or "scratchpad" in posix:
            skipped["path_rule"] += 1
            continue
        if not memclean.load_records(memdir):
            skipped["empty"] += 1
            continue
        project = memmigrate.project_name(sub.name)
        try:
            done.append(refresh_project(project, args.gbrain_cmd,
                                        projects_root=root))
        except (GbrainError, OSError) as exc:
            # отказ по одному проекту не мешает остальным, но копится в код
            print(f"Отказ: {project} — {exc}", file=sys.stderr)
            failed.append(project)
    for report in done:
        print(f"{report['project']}: {report['lines']} строк из "
              f"{report['candidates']} проверенных")
    for project in failed:
        print(f"Отказ, прежний пакет сохранён: {project}")
    print(f"Пропущено папок: {sum(skipped.values())} "
          f"(без memory {skipped['no_memory']}, "
          f"claude-tmp/scratchpad {skipped['path_rule']}, "
          f"пустых {skipped['empty']})")
    print(f"Итого: проектов {len(done)}, отказов {len(failed)}")
    if failed:
        sys.exit(1)


# --------------------------------------------------------------- hook

def main_dir_of(cwd: Path) -> Path:
    """Главная рабочая копия: git-common-dir с концом /.git → родитель,
    иначе (worktree с общим dir вне /.git не бывает, bare, не git) — cwd."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--path-format=absolute",
             "--git-common-dir"],
            capture_output=True, text=True, timeout=GIT_TIMEOUT_S, check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return cwd
    out = (proc.stdout or "").strip()
    if proc.returncode != 0 or not out:
        return cwd
    common = Path(out)
    if common.as_posix().endswith("/.git"):
        return common.parent
    return cwd


def claude_folder_name(path: Path) -> str:
    """Имя папки проекта Claude: каждый / и . пути → '-'."""
    return "".join("-" if ch in "/." else ch for ch in path.as_posix())


def project_for_path(cwd: Path) -> str:
    folder = claude_folder_name(main_dir_of(cwd))
    return memmigrate.project_name(folder)


def pack_date(project: str, text: str) -> date | None:
    """Дата сборки: sidecar .json (date/generated_at), иначе шапка пакета."""
    stamp = None
    try:
        data = json.loads(
            (pack_dir() / f"{project}.json").read_text(encoding="utf-8"))
        stamp = data.get("date") or str(data.get("generated_at") or "")[:10]
    except (OSError, ValueError):
        pass
    if not stamp:
        found = re.search(r"собрано (\d{4}-\d{2}-\d{2})",
                          text.split("\n", 1)[0])
        stamp = found.group(1) if found else None
    if not stamp:
        return None
    try:
        return date.fromisoformat(stamp)
    except ValueError:
        return None


def load_pack_text(project: str) -> str | None:
    """Текст пакета или None — файла нет. Старше 3 суток — пометка в шапке."""
    path = pack_dir() / f"{project}.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    built = pack_date(project, text)
    if built and (today() - built).days > STALE_DAYS:
        head, sep, rest = text.partition("\n")
        if sep and head.endswith(":"):
            head = head[:-1] + f" (устарел: собран {built.isoformat()}):"
            text = head + sep + rest
    return text


def cmd_hook(args) -> int:
    context, project, failure = None, None, None
    try:
        data = json.loads(sys.stdin.read())
        if not isinstance(data, dict) or not str(data.get("cwd") or "").strip():
            raise ValueError("в stdin нет cwd")
        project = project_for_path(Path(str(data["cwd"]).strip()))
        context = load_pack_text(project)
    except Exception as exc:  # noqa: BLE001 — хук обязан пережить любой сбой
        failure = " ".join(str(exc).split())[:200] or repr(exc)
    if failure is not None:
        context = f"Сбой хука пакета памяти gbrain: {failure}"
    elif context is None:
        context = NO_PACK_TEXT.format(project=project)
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "SessionStart",
        "additionalContext": context,
    }}, ensure_ascii=False))
    return 0


# --------------------------------------------------------------- CLI

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="context_pack",
        description="Пакет проверенной памяти проекта из gbrain на старт "
                    "сессии (ADR 0002, TruthSource #200).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_refresh = sub.add_parser("refresh", help="пакет одного проекта")
    p_refresh.add_argument("--project", required=True)
    p_refresh.add_argument("--gbrain-cmd", default=None,
                           help="подставить команду gbrain (в тестах); "
                                "stdin JSON, stdout JSON ответа")
    p_refresh.add_argument("--json", action="store_true",
                           help="отчёт JSON вместо краткой сводки")
    p_refresh.set_defaults(func=cmd_refresh, is_hook=False)

    p_all = sub.add_parser("refresh-all", help="пакеты по всем проектам корня")
    p_all.add_argument("--root", default=str(default_projects_root()))
    p_all.add_argument("--gbrain-cmd", default=None)
    p_all.set_defaults(func=cmd_refresh_all, is_hook=False)

    p_hook = sub.add_parser("hook", help="хук SessionStart Claude Code")
    p_hook.set_defaults(func=cmd_hook, is_hook=True)

    args = parser.parse_args(argv)
    if args.is_hook:
        return args.func(args)
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
