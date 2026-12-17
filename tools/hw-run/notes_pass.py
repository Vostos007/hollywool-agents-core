"""Еженедельный разбор долга заметок (TruthSource #190): Haiku через Claude Code
собирает один PR на репозиторий, закрывающий заметки из задачи долга.

Источник записей — задача долга (notes_debt: метка review-notes-debt, формат
ENTRY_TEMPLATE). Репозитории: --owner O (открытые задачи с меткой через
`gh search issues`) или --repos A/B,C/D явно. По каждому репозиторию, под
замком notes_debt.repo_lock(repo):

1. сверка прошлых разборов: слитые PR с меткой notes-pass отдают ключи nd:KEY
   из тела — их открытые записи отмечаются `- [x] … — закрыто PR #M`; открытый
   PR notes-pass означает «прошлый разбор открыт: #M» — модель не запускается,
   галочка ставится только после слияния;
2. возраст: дата записи = mergedAt (иначе createdAt) её PR (`gh pr view`, кэш
   на запуск); старше --max-age-days — `- [x] … — не стоило (старше 60 дней)`;
   дату не узнать — запись не трогается, причина в отчёте. Закрытие старых
   идёт и при числе заметок меньше порога;
3. тело задачи пишется при изменениях: перечитывание перед записью (тело
   изменилось — собрать заново, до трёх раз), после записи прочитать и
   сверить; не сошлось — сбой репозитория. Ключ nd:KEY и текст записи не
   меняются — только галочка и хвост-пометка;
4. открытых осталось меньше --min-notes (счётчик notes_debt.open_count, как на
   странице здоровья) — пропуск, модель не вызывается;
5. иначе свежий клон под $XDG_CACHE_HOME/hw-run/notes-pass/ (URL из
   `gh repo view`), ветка notes-pass/ГГГГММДД-ЧЧММСС; модель получает записи и правила
   на stdin (исправить только мелкие безопасные; тесты, CI и обязательные
   проверки не трогать; спорное пропустить; в конце ответа строка
   `ЗАКРЫТО: <KEY>` на каждую исправленную). По умолчанию Claude Code с Haiku,
   инструменты Read, Edit, Glob, Grep (без Bash, Write и MCP), без флагов
   обхода разрешений и без ALLOW_HEADLESS_AGENT: см. MODEL_ARGV;
6. детерминированная проверка после модели: `git add -A` +
   `git diff --cached --name-only` (то же множество, что `git diff
   --name-only`, плюс новые файлы — их модель без Write создать не может, но
   и unchecked в коммит они попасть не должны). Правок нет — пропуск;
   строгий путь (review_brief.classify), .github/, файл тестов или конфиг CI —
   PR не открывается, сбой с путями; ключи из `ЗАКРЫТО:` вне выбранного набора
   игнорируются, ни одного ключа — PR не открывается;
7. коммит, push ветки, метка `gh label create notes-pass --force`,
   `gh pr create --draft --label notes-pass` (заголовок «Разбор долга заметок
   ГГГГ-ММ-ДД», тело: ссылка на задачу долга, строки `- nd:KEY`, правило
   ревьюера «ревьюер оставляет только заметки; ослабление обязательной
   проверки — возврат»). Клон удаляется (только свой каталог mkdtemp).

Отчёт: по строке на репозиторий; общий — атомарно (tmp 0o600 + os.replace,
каталог 0o700 только при создании) в $XDG_STATE_HOME/hw-run/notes-pass/last.json.
Запуск модели оставляет в своём result телеметрию: model_notes,
model_elapsed_s и метрики ответа — model_answer_chars, model_answer_lines,
model_closed_keys (отсортированные уникальные ключи из строк «ЗАКРЫТО:»).
Сам текст ответа модели в отчёт не попадает вовсе; модель не запускалась —
полей нет. Код 0, если ни один
репозиторий не завершился сбоем и отчёт записан, 1 — есть сбой или отчёт не
записан (JSON всё равно печатается), 2 — вход не разбирается (нет
ни --owner, ни --repos, оба сразу, пороги вне границ, --model-cmd не
разбирается или пусто, ошибка argparse). Код 2 — ошибка использования:
прогона не было, отчёт last.json не пишется, а при --json в stdout печатается
{"status": "usage_error", "detail": "<литерал без значений>"}. gh и модель
подменяются (--gh-cmd, --model-cmd): тесты идут на подставных, сеть не
трогается.

  notes_pass.py (--owner O | --repos A/B,C/D) [--min-notes 5] [--max-age-days 60]
                [--dry-run] [--json] [--model-cmd CMD] [--gh-cmd CMD]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import NamedTuple

import notes_debt
import review_brief

LABEL = "notes-pass"
DEBT_LABEL = notes_debt.LABEL
DEFAULT_MIN_NOTES = 5
DEFAULT_MAX_AGE_DAYS = 60
MODEL_TIMEOUT_S = 1800.0   # один ход модели
GIT_TIMEOUT_S = 600.0      # клон, push и прочий git
WRITE_ATTEMPTS = 3         # запись тела с перечитыванием и сверкой
PR_LIMIT = 50              # слитых PR notes-pass смотрим не больше
PR_LIST_TIMEOUT = notes_debt.GH_TIMEOUT_S

# Модель по умолчанию: Claude Code с Haiku, только чтение и правка файлов.
# Никаких Bash, Write, MCP и никаких флагов обхода разрешений — среда и так
# ограничена правами клона, а ослаблять разрешения здесь нечем и незачем.
MODEL_ARGV = [
    "claude", "-p", "--model", "haiku",
    "--tools", "Read,Edit,Glob,Grep",
    "--allowedTools", "Read,Edit,Glob,Grep",
    "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
]

# Запись долга (notes_debt.ENTRY_TEMPLATE) и уже отмеченная запись с хвостом.
ENTRY_RE = re.compile(
    r"^- \[(?P<tick>[ x])\] `(?P<file>[^`]*):(?P<line>[^`]*)` · (?P<text>.*) · "
    r"PR #(?P<pr>\d+) \([0-9a-f]{7}\)(?: <!-- nd:(?P<key>[0-9a-f]{12}) -->)?(?P<tail>.*)$"
)
# Ключи в теле слитого PR notes-pass.
KEY_RE = re.compile(r"nd:([0-9a-f]{12})")
# Строка ответа модели о закрытой заметке.
# Только в начале строки (допускается маркер списка «- » или «* »): «НЕ ЗАКРЫТО: KEY»
# и упоминание внутри фразы подтверждением не считаются (находка Codex на 51d5050f).
CLOSED_RE = re.compile(r"^[ \t]*(?:[-*][ \t]+)?ЗАКРЫТО[ \t]*:[ \t]*([^\s]+)",
                       re.IGNORECASE | re.MULTILINE)
# Конфиги CI вне .github/ (там все пути запрещены отдельно).
CI_BASENAMES = frozenset({".gitlab-ci.yml", ".travis.yml", ".drone.yml",
                          "azure-pipelines.yml", "jenkinsfile"})


class NotesPassError(Exception):
    """Вход не разбирается или репозиторий обработать не удалось."""


class SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise NotesPassError("аргументы не разбираются")


class GitError(NotesPassError):
    """git не выполнен: не найден, не нулевой код или таймаут."""


class ModelError(NotesPassError):
    """Модель не выполнена: таймаут, отказ запуска или не нулевой код."""


class Entry(NamedTuple):
    """Одна открытая запись долга, пригодная к автоматическому разбору."""
    file: str
    line: str
    text: str
    pr: int
    key: str


# --- разбор и разметка тела задачи ------------------------------------------------------


def open_entries(body: str) -> list[Entry]:
    """Открытые (`- [ ]`) записи с ключом nd: — только они разбираются машиной."""
    out = []
    for line in body.splitlines():
        match = ENTRY_RE.match(line)
        if match and match.group("tick") == " " and match.group("key"):
            out.append(Entry(match.group("file"), match.group("line"), match.group("text"),
                             int(match.group("pr")), match.group("key")))
    return out


def apply_marks(body: str, marks: dict[str, str]) -> str:
    """Тело с галочками: ключ nd:KEY и текст записи не меняются — галочка и
    хвост « — причина». Строки без ключа и чужие записи проходят как были."""
    if not marks:
        return body
    out = []
    for line in body.split("\n"):
        match = ENTRY_RE.match(line)
        if match and match.group("tick") == " " and match.group("key") in marks:
            line = "- [x]" + line[len("- [ ]"):] + " — " + marks[match.group("key")]
        out.append(line)
    return "\n".join(out)


def write_marks(repo: str, number: int, marks: dict[str, str], gh_cmd: str,
                result: dict) -> tuple[str | None, str]:
    """Записать отмеченное тело: перечитать перед записью (изменилось — собрать
    заново, до WRITE_ATTEMPTS), после записи прочитать и сверить. Возвращает
    (итоговое тело, причина сбоя); тела нет — сбой.

    Известный остаток (как у notes_debt.repo_lock): у GitHub нет записи тела задачи
    с проверкой версии. Правка, сделанная другим писателем в окно между перечтением
    и `issue edit`, затирается, и сверка после записи этого не видит. Замок закрывает
    писателей этого хоста (notes_debt add и разбор); ручная правка владельца ровно в
    это окно — остаточный риск."""
    for _ in range(WRITE_ATTEMPTS):
        current = dict(list_issues(repo, gh_cmd, result)).get(number)
        if current is None:
            return None, f"задача долга #{number} пропала между чтениями"
        new_body = apply_marks(current, marks)
        if new_body == current:
            return current, ""  # отмечать нечего: тело уже в нужном виде
        with notes_debt.body_file(new_body) as path:
            notes_debt.edit_issue(repo, gh_cmd, number, path)
        written = dict(list_issues(repo, gh_cmd, result)).get(number)
        if written == new_body:
            return written, ""
    return None, "тело задачи не сошлось после записи при каждой попытке (перечитывание не спасло)"


# --- gh-чтения --------------------------------------------------------------------------


def _json_list(out: str, what: str) -> list[dict]:
    try:
        data = json.loads(out)
    except (ValueError, RecursionError) as exc:  # глубокая вложенность — тоже не JSON
        raise notes_debt.GhError(f"{what} вернул не JSON") from exc
    if not isinstance(data, list):
        raise notes_debt.GhError(f"{what} вернул не список объектов")
    return data


def valid_repo(name: object) -> bool:
    """OWNER/NAME: сегменты из [A-Za-z0-9_.-] по 1–100 знаков; «.» и «..» у
    любого из двух запрещены (git-пути вида ../demo не проходят)."""
    if not isinstance(name, str):
        return False
    owner, sep, repo = name.partition("/")
    return (bool(sep) and _SEGMENT_RE.fullmatch(owner) is not None
            and owner not in (".", "..")
            and _SEGMENT_RE.fullmatch(repo) is not None
            and repo not in (".", ".."))


# Сегмент OWNER или NAME в имени репозитория.
_SEGMENT_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}")


def repos_from_owner(owner: str, gh_cmd: str) -> tuple[list[str], int, int]:
    """Репозитории владельца с открытой задачей долга; порядок поиска сохранён."""
    out = notes_debt.gh_run(["search", "issues", "--owner", owner, "--label", DEBT_LABEL,
                             "--state", "open", "--json", "repository,number"], gh_cmd)
    repos: list[str] = []
    invalid = 0
    invalid_records = 0
    for item in _json_list(out, "gh search issues"):
        if not isinstance(item, dict) or type(item.get("number")) is not int:
            invalid_records += 1
            continue
        found = item.get("repository")
        name = found if isinstance(found, str) else \
            (found or {}).get("nameWithOwner") if isinstance(found, dict) else None
        if not valid_repo(name):
            invalid += 1
        elif name not in repos:
            repos.append(name)
    return repos, invalid, invalid_records


def valid_records(out: str, what: str, result: dict, *, body: bool) -> list[dict]:
    valid = []
    for item in _json_list(out, what):
        if (not isinstance(item, dict) or type(item.get("number")) is not int
                or (body and not isinstance(item.get("body"), str))):
            result["invalid_record_count"] += 1
        else:
            valid.append(item)
    return valid


def list_issues(repo: str, gh_cmd: str, result: dict) -> list[tuple[int, str]]:
    out = notes_debt.gh_run(["issue", "list", "--repo", repo, "--label", DEBT_LABEL,
                             "--state", "open", "--json", "number,body", "--limit",
                             str(notes_debt.ISSUE_LIMIT)], gh_cmd)
    return [(i["number"], i["body"]) for i in
            valid_records(out, "gh issue list", result, body=True)]


def pass_prs(repo: str, state: str, gh_cmd: str, result: dict) -> list[tuple[int, str]]:
    """PR notes-pass в состоянии state: [(номер, тело)]."""
    out = notes_debt.gh_run(["pr", "list", "-R", repo, "--label", LABEL, "--state", state,
                             "--json", "number,body", "--limit", str(PR_LIMIT)], gh_cmd)
    return [(p["number"], p["body"]) for p in valid_records(out, "gh pr list", result, body=True)]


def merged_pass_keys(repo: str, gh_cmd: str, result: dict) -> dict[str, int]:
    """Ключи закрытых заметок из слитых PR notes-pass → номер PR (повтор ключа —
    наибольший номер: последняя ссылка точнее)."""
    keys: dict[str, int] = {}
    for number, body in pass_prs(repo, "merged", gh_cmd, result):
        for key in KEY_RE.findall(body):
            keys[key] = max(keys.get(key, 0), number)
    return keys


def open_pass_pr(repo: str, gh_cmd: str, result: dict) -> int | None:
    """Открытый PR notes-pass: наименьший номер, иначе None."""
    out = notes_debt.gh_run(["pr", "list", "-R", repo, "--label", LABEL, "--state", "open",
                             "--json", "number", "--limit", str(PR_LIMIT)], gh_cmd)
    numbers = [p["number"] for p in valid_records(out, "gh pr list", result, body=False)]
    return min(numbers) if numbers else None


def pr_date(repo: str, number: int, gh_cmd: str, cache: dict[int, tuple]) -> datetime | None:
    """Дата записи: mergedAt, иначе createdAt её PR; кэш на запуск. Дату не
    узнать (нет полей, не разобрать, gh не ответил) — None: запись не трогаем."""
    if number not in cache:
        try:
            out = notes_debt.gh_run(["pr", "view", str(number), "-R", repo,
                                     "--json", "mergedAt,createdAt"], gh_cmd)
            data = json.loads(out)
        except notes_debt.GhError:
            cache[number] = (None, None)
        except (ValueError, RecursionError):
            cache[number] = (None, None)  # gh pr view вернул не JSON
        else:
            fields = data if isinstance(data, dict) else {}
            cache[number] = (fields.get("mergedAt"), fields.get("createdAt"))
    for raw in cache[number]:
        if isinstance(raw, str) and raw.strip():
            try:
                moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                continue
            return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    return None


def repo_url(repo: str, gh_cmd: str) -> str:
    """URL для клонирования: gh repo view в тестах отдаёт путь локального bare."""
    out = notes_debt.gh_run(["repo", "view", repo, "--json", "url"], gh_cmd)
    try:
        data = json.loads(out)
    except (ValueError, RecursionError) as exc:
        raise notes_debt.GhError("gh repo view вернул не JSON") from exc
    url = data.get("url") if isinstance(data, dict) else None
    if not isinstance(url, str) or not url.strip():
        raise notes_debt.GhError("gh repo view не назвал url")
    return url.strip()


# --- git и модель -----------------------------------------------------------------------


def git_run(argv: list[str], cwd: Path | None = None) -> str:
    """Один git: stdout строкой; не нулевой код, таймаут или отказ запуска — GitError."""
    try:
        proc = subprocess.run(["git", *argv], cwd=None if cwd is None else str(cwd),
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", stdin=subprocess.DEVNULL,
                              timeout=GIT_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"git не выполнен: {exc.__class__.__name__}") from exc
    if proc.returncode != 0:
        raise GitError(f"git вернул код {proc.returncode}")
    return proc.stdout


def cache_root() -> Path:
    """Корень клонов: $XDG_CACHE_HOME/hw-run/notes-pass."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "hw-run" / "notes-pass"


def state_path() -> str:
    """last.json: $XDG_STATE_HOME/hw-run/notes-pass/last.json."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return str(Path(base) / "hw-run" / "notes-pass" / "last.json")


def save_report(path: str, record: dict) -> None:
    """Отчёт атомарно: свой уникальный tmp (mkstemp, права 0o600) + os.replace;
    каталог 0o700 при создании. Оставленный оборванным прогоном tmp запись не блокирует."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)  # существующий не трогаем
    body = (json.dumps(record, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)  # только свой tmp
        raise


def build_prompt(entries: list[Entry]) -> str:
    """Промпт модели: правила и список записей (файл:строка, текст, ключ)."""
    lines = [
        "Ты разбираешь долг заметок ревью в этом репозитории (ветка уже создана).",
        "",
        "Правила:",
        "- исправь только мелкие безопасные заметки из списка ниже;",
        "- тесты, CI и обязательные проверки не ослаблять и не трогать;",
        "- спорное пропусти;",
        "- в конце ответа — по одной строке `ЗАКРЫТО: <KEY>` на каждую исправленную заметку.",
        "",
        "Записи (файл:строка · текст · ключ):",
    ]
    lines += [f"- `{e.file}:{e.line}` · {e.text} · nd:{e.key}" for e in entries]
    return "\n".join(lines) + "\n"


def run_model(workdir: Path, prompt: str, model_cmd: list[str] | None) -> str:
    """Ход модели в клоне: записи на stdin, ответ stdout. Таймаут, отказ запуска
    и не нулевой код — ModelError; stdin закрыт после промпта."""
    argv = model_cmd if model_cmd is not None else list(MODEL_ARGV)
    try:
        proc = subprocess.run(argv, cwd=str(workdir), input=prompt, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=MODEL_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ModelError(f"модель не уложилась в {MODEL_TIMEOUT_S:g} с") from exc
    except OSError as exc:
        raise ModelError(f"модель не запущена: {exc.__class__.__name__}") from exc
    if proc.returncode != 0:
        raise ModelError(f"модель вернула код {proc.returncode}")
    return proc.stdout


def is_test_path(path: str) -> bool:
    """Файл тестов: сегмент tests, test_*.py, *_test.py, *.test.*, *.spec.*."""
    parts = PurePosixPath(path).parts
    if "tests" in parts:
        return True
    name = parts[-1].lower()
    return (name.startswith("test_") or name.endswith("_test.py")
            or ".test." in name or ".spec." in name)


def is_ci_path(path: str) -> bool:
    """Конфиг CI: .github/ целиком (там и GitHub Actions), плюс известные имена."""
    parts = PurePosixPath(path).parts
    if not parts:
        return False
    return parts[0] == ".github" or ".circleci" in parts or parts[-1].lower() in CI_BASENAMES


def forbidden_paths(paths: list[str], rules: dict) -> list[str]:
    """Запретные пути с причинами: строгий (review_brief.classify), .github/,
    файлы тестов, конфиги CI — ослабление обязательной проверки недопустимо."""
    bad: list[str] = []
    for path in paths:
        parts = PurePosixPath(path).parts
        if not parts or "." in parts or ".." in parts:  # «.», «..», пустой путь
            bad.append(f"{path} (запрещённый путь)")
            continue
        level, reasons = review_brief.classify([path], rules)
        if level == "строгий":
            bad.append(f"{path} (строгий путь: {reasons[0] if reasons else 'правила'})")
        elif is_test_path(path):
            bad.append(f"{path} (файл тестов)")
        elif is_ci_path(path):
            bad.append(f"{path} (конфиг CI)")
    return bad


# --- обработка одного репозитория --------------------------------------------------------


def process_repo(repo: str, *, gh_cmd: str, model_cmd: list[str] | None, min_notes: int,
                 max_age_days: int, dry_run: bool, now: datetime) -> dict:
    """Один репозиторий под замком: отметки, порог, модель, PR. Любой сбой —
    статус failed с причиной; остальные репозитории продолжаются."""
    result: dict = {"repo": repo, "status": "failed", "detail": "", "pr": None,
                    "closed": [], "aged": [], "unknown_dates": [], "invalid_record_count": 0}
    try:
        with notes_debt.repo_lock(repo):
            _process_locked(repo, result, gh_cmd=gh_cmd, model_cmd=model_cmd,
                            min_notes=min_notes, max_age_days=max_age_days,
                            dry_run=dry_run, now=now)
    except (notes_debt.GhError, notes_debt.LockBusy, OSError, ValueError) as exc:
        result["status"] = "failed"
        prefix = "gh: " if isinstance(exc, notes_debt.GhError) else ""
        result["detail"] = f"сбой: {prefix}{exc.__class__.__name__}"
    except (GitError, ModelError, NotesPassError) as exc:
        result["status"] = "failed"
        result["detail"] = str(exc)
    except Exception as exc:  # обрамление: непредвиденное — сбой репозитория, прогон продолжается
        result["status"] = "failed"
        result["detail"] = f"сбой: {exc.__class__.__name__}"
    if result["unknown_dates"] and result["detail"] \
            and "дату не узнать" not in result["detail"]:
        # дату записи не узнать — запись не тронута; владелец видит почему в отчёте
        result["detail"] += f"; дату не узнать: {', '.join(result['unknown_dates'])}"
    return result


def _process_locked(repo: str, result: dict, *, gh_cmd: str, model_cmd: list[str] | None,
                    min_notes: int, max_age_days: int, dry_run: bool, now: datetime) -> None:
    number, body = notes_debt.pick(list_issues(repo, gh_cmd, result))
    if number is None:
        result["status"] = "skip"
        result["detail"] = "задачи долга нет"
        return
    entries = open_entries(body)
    merged_keys = merged_pass_keys(repo, gh_cmd, result)
    open_pr = open_pass_pr(repo, gh_cmd, result)
    date_cache: dict[int, tuple] = {}

    # Отметки: прошлые разборы (слитые PR notes-pass), потом возраст.
    marks: dict[str, str] = {}
    unknown: list[str] = []
    for entry in entries:
        if entry.key in merged_keys:
            marks[entry.key] = f"закрыто PR #{merged_keys[entry.key]}"
            continue
        date = pr_date(repo, entry.pr, gh_cmd, date_cache)
        if date is None:
            unknown.append(f"nd:{entry.key} (PR #{entry.pr})")
        elif now - date > timedelta(days=max_age_days):
            marks[entry.key] = f"не стоило (старше {max_age_days} дней)"
    result["closed"] = sorted(k for k in marks if "закрыто PR" in marks[k])
    result["aged"] = sorted(k for k in marks if k not in result["closed"])
    result["unknown_dates"] = unknown

    if dry_run:
        remaining = notes_debt.open_count(apply_marks(body, marks))
        would = open_pr is None and remaining >= min_notes
        result["status"] = "skip"
        result["detail"] = (f"сухой прогон: отметок {len(marks)}, осталось бы {remaining}, "
                            f"модель: {'запуск' if would else 'пропуск'}"
                            + (f"; дату не узнать: {', '.join(unknown)}" if unknown else ""))
        return

    if marks:
        body, failure = write_marks(repo, number, marks, gh_cmd, result)
        if body is None:
            result["detail"] = failure
            return

    remaining = notes_debt.open_count(body)
    if open_pr is not None:
        result["status"] = "skip"
        result["detail"] = f"прошлый разбор открыт: #{open_pr}"
        return
    if remaining < min_notes:
        result["status"] = "skip"
        result["detail"] = f"заметок {remaining} < {min_notes}"
        return

    selected = [e for e in entries if e.key not in marks]
    _run_pass(repo, number, selected, result, gh_cmd=gh_cmd, model_cmd=model_cmd, now=now)


def _run_pass(repo: str, number: int, selected: list[Entry], result: dict, *,
              gh_cmd: str, model_cmd: list[str] | None, now: datetime) -> None:
    """Клон, модель, детерминированная проверка, коммит, push, PR."""
    if not selected:
        result["status"] = "skip"
        result["detail"] = "заметок для разбора нет"
        return
    url = repo_url(repo, gh_cmd)
    root = cache_root()
    root.mkdir(parents=True, exist_ok=True)
    clone_dir = Path(tempfile.mkdtemp(dir=str(root),
                                      prefix=re.sub(r"[^A-Za-z0-9._-]", "_", repo) + "-"))
    try:
        branch = f"notes-pass/{now:%Y%m%d-%H%M%S}"  # повтор в тот же день — своя ветка
        title = f"Разбор долга заметок {now:%Y-%m-%d}"
        git_run(["clone", "--quiet", url, str(clone_dir)])
        git_run(["checkout", "-q", "-b", branch], cwd=clone_dir)
        # Телеметрия хода модели: elapsed пишется и при ModelError (try/finally);
        # ответ модели — недоверенные данные, в отчёт не попадает вовсе,
        # только числа и ключи из «ЗАКРЫТО:».
        result["model_notes"] = len(selected)
        started = time.monotonic()
        try:
            answer = run_model(clone_dir, build_prompt(selected), model_cmd)
        finally:
            result["model_elapsed_s"] = round(time.monotonic() - started, 1)
        result["model_answer_chars"] = len(answer)
        result["model_answer_lines"] = sum(1 for line in answer.splitlines() if line.strip())
        selected_keys = {e.key for e in selected}
        claims = CLOSED_RE.findall(answer)
        keys = list(dict.fromkeys(key for key in claims if key in selected_keys))
        result["model_closed_keys"] = sorted(keys)
        result["unmatched_count"] = sum(key not in selected_keys for key in claims)

        git_run(["add", "-A"], cwd=clone_dir)
        # -z разделяет пути нулевым байтом и отключает экранирование (иначе не-ASCII путь
        # вроде `".github/workflows/\320\260.yml"` не узнаётся как CI, находка Codex);
        # -c core.quotePath=false при -z избыточен и оставлен без правки вызова git
        changed = sorted({name for name in
                          git_run(["-c", "core.quotePath=false", "diff", "--cached",
                                   "--name-only", "--no-renames", "-z"],
                                  cwd=clone_dir).split("\0") if name})
        if not changed:
            result["status"] = "skip"
            result["detail"] = "правок нет — PR не нужен"
            return
        bad = forbidden_paths(changed, review_brief.load_rules())
        if bad:
            raise NotesPassError(f"модель задела запретные пути: {len(bad)}")
        if not keys:
            result["status"] = "skip"
            result["detail"] = "правки без ЗАКРЫТО: ключей нет — PR не открывается"
            return

        message = f"Разбор долга заметок: закрыто {len(keys)} заметок (задача #{number})"
        git_run(["-c", "user.name=notes-pass", "-c", "user.email=notes-pass@hw-run.invalid",
                 "commit", "-q", "-m", message], cwd=clone_dir)
        git_run(["push", "-q", "origin", branch], cwd=clone_dir)
        notes_debt.gh_run(["label", "create", LABEL, "-R", repo, "--force"], gh_cmd)
        pr_body = "\n".join([
            f"Разбор долга заметок: https://github.com/{repo}/issues/{number}",
            "",
            "Закрытые заметки:",
            *(f"- nd:{key}" for key in keys),
            "",
            ("Правило ревьюера: ревьюер оставляет только заметки; "
             "ослабление обязательной проверки — возврат."),
        ]) + "\n"
        with notes_debt.body_file(pr_body) as path:
            out = notes_debt.gh_run(["pr", "create", "--draft", "--label", LABEL, "-R", repo,
                                     "--head", branch, "--title", title,
                                     "--body-file", path], gh_cmd)
        found = re.search(r"/pull/(\d+)", out)
        pr_number = int(found.group(1)) if found else None
        result["status"] = "pr"
        result["pr"] = pr_number
        result["detail"] = f"PR #{pr_number if pr_number else '?'}: закрыто {len(keys)}"
    finally:
        try:
            shutil.rmtree(clone_dir)  # только свой каталог mkdtemp
        except OSError as exc:
            print(f"клон не удалён: {exc.__class__.__name__}", file=sys.stderr)


# --- CLI ---------------------------------------------------------------------------------


def cmd_notes_pass(*, owner: str | None = None, repos: str | None = None,
                   min_notes: int = DEFAULT_MIN_NOTES, max_age_days: int = DEFAULT_MAX_AGE_DAYS,
                   dry_run: bool = False, as_json: bool = False, model_cmd: str | None = None,
                   gh_cmd: str = "gh") -> int:
    """Весь прогон: репозитории, обработка, отчёт. Возвращает число сбоев."""
    if bool(owner) == bool(repos):
        raise NotesPassError("укажи ровно одно: --owner O или --repos A/B,C/D")
    if min_notes < 1:
        raise NotesPassError("--min-notes: целое ≥ 1")
    if not 1 <= max_age_days <= timedelta.max.days:
        raise NotesPassError("--max-age-days: целое от 1 до 999999999")
    model_argv = None
    if model_cmd is not None:
        try:
            model_argv = shlex.split(model_cmd)
        except ValueError as exc:
            raise NotesPassError("--model-cmd: не разбирается") from exc
        if not model_argv:
            raise NotesPassError("--model-cmd: пусто")
        if any("\0" in arg for arg in model_argv):
            raise NotesPassError("--model-cmd: не разбирается")
    now = datetime.now(timezone.utc)
    repo_list: list[str] = []
    invalid_repo_count = 0
    invalid_record_count = 0
    results: list[dict] = []
    if repos:
        repo_list = [r.strip() for r in repos.split(",") if r.strip()]
        if any("/" not in r for r in repo_list):
            raise NotesPassError("--repos: ожидается OWNER/NAME")
        invalid_repo_count = sum(not valid_repo(r) for r in repo_list)
        repo_list = [r for r in repo_list if valid_repo(r)]
    else:
        try:
            repo_list, invalid_repo_count, invalid_record_count = repos_from_owner(owner, gh_cmd)
        except (notes_debt.GhError, ValueError) as exc:
            repo_list = []
            results = [{"repo": "*", "status": "failed", "detail": f"сбой: {exc.__class__.__name__}",
                        "pr": None, "closed": [], "aged": [], "unknown_dates": []}]
    for repo in repo_list:
        results.append(process_repo(repo, gh_cmd=gh_cmd, model_cmd=model_argv,
                                    min_notes=min_notes, max_age_days=max_age_days,
                                    dry_run=dry_run, now=now))
    failures = sum(1 for r in results if r["status"] == "failed")
    record = {
        "ran_at": now.isoformat(timespec="seconds"),
        "owner": None,
        "repos": repo_list,
        "invalid_repo_count": invalid_repo_count,
        "invalid_record_count": invalid_record_count + sum(r.get("invalid_record_count", 0) for r in results),
        "min_notes": min_notes,
        "max_age_days": max_age_days,
        "dry_run": dry_run,
        "failures": failures,
        "results": results,
    }
    report_written = False
    try:
        save_report(state_path(), record)
        report_written = True
    except (OSError, RuntimeError, ValueError) as exc:
        # включает и неопределимый путь отчёта (нет HOME и т.п.) — как сбой записи
        print(f"отчёт не записан: {exc.__class__.__name__}", file=sys.stderr)
    if as_json:
        print(json.dumps(record, ensure_ascii=False, indent=1))
    else:
        for r in results:
            print(f"[{r['repo']}] {r['status']}: {r['detail']}")
        print(f"итог: репозиториев {len(results)}, сбоев {failures}"
              + ("; отчёт записан" if report_written else ""))
    return 1 if failures or not report_written else 0


def _wants_json(rest: list[str]) -> bool:
    """Запрошен ли --json, когда полный разбор аргументов не удался."""
    probe = SafeArgumentParser(prog="notes_pass.py", add_help=False)
    probe.add_argument("--json", action="store_true", dest="as_json")
    try:
        return bool(probe.parse_known_args(rest)[0].as_json)
    except NotesPassError:
        return False


def main(argv: list[str] | None = None) -> int:
    rest = list(sys.argv[1:]) if argv is None else list(argv)
    parser = SafeArgumentParser(
        prog="notes_pass.py",
        description="Еженедельный разбор долга заметок (#190): отметки и PR силами модели")
    parser.add_argument("--owner", help="владелец GitHub: репозитории = открытые задачи "
                                        "с меткой review-notes-debt")
    parser.add_argument("--repos", help="репозитории явно: A/B,C/D (вместо --owner)")
    parser.add_argument("--min-notes", type=int, default=DEFAULT_MIN_NOTES,
                        help="порог запуска модели (по умолчанию 5)")
    parser.add_argument("--max-age-days", type=int, default=DEFAULT_MAX_AGE_DAYS,
                        help="срок жизни заметки (по умолчанию 60)")
    parser.add_argument("--dry-run", action="store_true",
                        help="только отчёт: без записей и без модели")
    parser.add_argument("--json", action="store_true", dest="as_json", help="отчёт JSON")
    parser.add_argument("--model-cmd", help="подмена запуска модели (строка команды)")
    parser.add_argument("--gh-cmd", default="gh", help="подмена gh (для тестов)")
    try:
        args = parser.parse_args(rest)
        return cmd_notes_pass(owner=args.owner, repos=args.repos, min_notes=args.min_notes,
                              max_age_days=args.max_age_days, dry_run=args.dry_run,
                              as_json=args.as_json, model_cmd=args.model_cmd,
                              gh_cmd=args.gh_cmd)
    except NotesPassError as exc:
        detail = str(exc)  # литерал без значений входа
        if _wants_json(rest):
            print(json.dumps({"status": "usage_error", "detail": detail},
                             ensure_ascii=False))
        else:
            print(detail, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
