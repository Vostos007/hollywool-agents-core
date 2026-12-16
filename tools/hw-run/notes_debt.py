"""Долг заметок ревью: заметки из вердиктов сами попадают в задачу репозитория.

Координатор после разбора ответа ревьюера дописывает заметки (severity «note»; блокирующие
находки не пишет — они возврат, а не долг) в ОДНУ постоянную задачу с меткой
review-notes-debt, размеченную hw_verdict.parse_verdict. Повтор той же заметки не
дублируется. Каждая заметка — одна строка тела:

  - [ ] `файл:строка` · текст · PR #N (sha7) <!-- nd:KEY -->

KEY — первые 12 hex sha256 от «файл\0строка\0нормализованный текст» (нормализация:
схлопнуть пробелы; регистр значим). Задача создаётся, если её нет; открытых с меткой
больше одной — берётся наименьшая, предупреждение в stderr. Ключи закрытых задач долга тоже
считаются «уже было». Запись идёт под замком репозитория на хосте (параллельные add по
очереди); тело правится одной записью `gh issue edit` (или создаётся задача), затем
перечитывается: записи, затёртые писателем с другого хоста, пишутся снова (до трёх
попыток), дальше отказ rc 4. Новое тело больше 60000 знаков (предел GitHub 65536) — отказ rc 3, ничего
не пишется; разбор долга — еженедельная задача потребителя.

GitHub трогается только подставной командой gh: --gh CMD или переменная HW_NOTES_GH,
умолчание gh. Коды выхода: 0 — успех (в том числе «заметок нет», без обращения к GitHub);
1 — сбой gh или системы, замок занят дольше HW_NOTES_LOCK_TIMEOUT; 2 — вход не разбирается
в вердикт (VerdictError, файл не читается, argv); 3 — задача долга переполнена; 4 — записи
затирались при каждой попытке, заметки не записаны (ничего не теряем молча).

  notes_debt.py add --repo OWNER/NAME --pr N --sha S (--verdict-file F | --stdin)
  notes_debt.py count --repo OWNER/NAME [--json]
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import hw_verdict

TITLE = "Долг заметок ревью"
LABEL = "review-notes-debt"
ISSUE_LIMIT = 5          # открытых задач с меткой смотрим не больше
BODY_LIMIT = 60000       # пишем не больше, предел тела задачи GitHub — 65536
KEY_LEN = 12             # nd:<12 hex>
SHA7_LEN = 7
GH_TIMEOUT_S = 30        # один вызов gh
ATTEMPTS = 3             # запись + проверка перечитыванием; потерянная запись повторяется
CLOSED_LIMIT = 20        # закрытых задач долга, чьи ключи тоже считаются «уже было»
LOCK_TIMEOUT_S = 120.0   # ждать замок репозитория не дольше (HW_NOTES_LOCK_TIMEOUT)

ISSUE_HEADER = (
    f"{TITLE}: заметки из вердиктов hw-run, дописывает tools/hw-run/notes_debt.py; "
    "разобранную строку отмечают `- [x]`.\n\n"
)

# Одна запись заметки — строка тела задачи. Формат один, правится только здесь.
ENTRY_TEMPLATE = "- [ ] `{file}:{line}` · {text} · PR #{pr} ({sha7}) <!-- nd:{key} -->"

# Открытая запись для count: строка «- [ ]» с маркером nd.
OPEN_ENTRY_RE = re.compile(r"^- \[ \] .*<!-- nd:[0-9a-f]{12}", re.MULTILINE)

# Текстовая форма находки hw_verdict — {severity: note, text: первая строка пункта
# «- `путь:строка` · **note** · текст»}; та же грамматика, что NOTE_ITEM_RE hw_verdict.
TEXT_NOTE_RE = re.compile(r"^(?:- |\d{1,3}\. )`([^`\s]+):(\d+)` · \*\*(?:note|заметка)\*\* · ?(.*)$",
                          re.IGNORECASE)


class GhError(RuntimeError):
    """gh не выполнен: не найден, не нулевой код, таймаут или не-JSON в ответе.

    stderr — необработанный stderr gh (None при отказе запуска и таймауте): признак
    удалённой задачи сверяется по нему, а не по всему тексту исключения с argv (#639).
    """

    def __init__(self, message: str, stderr: str | None = None) -> None:
        super().__init__(message)
        self.stderr = stderr


def note_key(file: str, line: str, text: str) -> str:
    """Первые 12 hex sha256 от «файл\0строка\0нормализованный текст»: повтор той же заметки
    (тот же KEY уже в теле, отмечен он или нет) не дописывается."""
    normalized = " ".join(text.split())  # регистр значим: Foo и foo — разные идентификаторы
    digest = hashlib.sha256(f"{file}\0{line}\0{normalized}".encode())
    return digest.hexdigest()[:KEY_LEN]


def note_parts(note: dict) -> tuple[str, str, str]:
    """(файл, строка, текст) одной заметки. Текстовая форма — {severity, text} в грамматике
    пункта; JSON-форма несёт поля file/line, суть — scenario, иначе evidence. Координат нет —
    пишутся пустыми: заметку не теряем, отсутствие видно в задаче."""
    text_field = note.get("text")
    if isinstance(text_field, str) and "file" not in note and "line" not in note:
        match = TEXT_NOTE_RE.match(text_field)
        if match:
            return match.group(1), match.group(2), match.group(3).strip()
        return "", "", text_field  # пункт вне грамматики: координаты неизвестны
    essence = note.get("scenario") or note.get("evidence") or ""
    return _plain(note.get("file")), _plain(note.get("line")), _plain(essence)


def _plain(value: object) -> str:
    return "" if value is None else str(value)


def entry_line(file: str, line: str, text: str, pr: int, sha7: str, key: str) -> str:
    """Одна строка тела задачи; текст в одну строку (пробелы схлопнуты)."""
    return ENTRY_TEMPLATE.format(file=file, line=line, text=" ".join(text.split()),
                                 pr=pr, sha7=sha7, key=key)


def open_count(body: str) -> int:
    """Число открытых (`- [ ]`) записей с маркером nd: в теле задачи."""
    return len(OPEN_ENTRY_RE.findall(body))


def gh_run(args: list[str], gh_cmd: str) -> str:
    """Один вызов gh; stdout строкой. Не нулевой код, таймаут или отказ запуска — GhError."""
    argv = [gh_cmd, *args]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", stdin=subprocess.DEVNULL,
                              timeout=GH_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GhError(f"gh не выполнен ({argv[0]}): {exc.__class__.__name__}") from exc
    if proc.returncode != 0:
        lines = (proc.stderr or "").strip().splitlines()
        reason = lines[0][:200] if lines else "без пояснения"
        raise GhError(f"gh rc {proc.returncode}: {reason}", stderr=proc.stderr)
    return proc.stdout


def list_issues(repo: str, gh_cmd: str, state: str = "open") -> list[tuple[int, str]]:
    """Задачи с меткой в состоянии state: [(номер, тело)]. Не-JSON или не список — GhError."""
    limit = ISSUE_LIMIT if state == "open" else CLOSED_LIMIT
    out = gh_run(["issue", "list", "--repo", repo, "--label", LABEL, "--state", state,
                  "--json", "number,body", "--limit", str(limit)], gh_cmd)
    try:
        data = json.loads(out)
    except ValueError as exc:
        raise GhError("gh issue list вернул не JSON") from exc
    if not isinstance(data, list) or not all(isinstance(i, dict) for i in data):
        raise GhError("gh issue list вернул не список объектов")
    return [(int(i.get("number", 0)), i.get("body") or "") for i in data]


NOT_FOUND = "Could not resolve to an Issue"  # ответ gh на удалённую задачу


def view_issue(repo: str, gh_cmd: str, number: int) -> str | None:
    """Тело задачи по номеру (`gh issue view`): открыта — тело, закрыта — None. Список задач
    GitHub отстаёт от только что созданной задачи на секунды, чтение по номеру — нет: без него
    проверка после создания не видела задачу и создавала вторую (27.11, #639 и #640)."""
    out = gh_run(["issue", "view", str(number), "--repo", repo, "--json", "body,state,labels"], gh_cmd)
    try:
        data = json.loads(out)
    except ValueError as exc:
        raise GhError("gh issue view вернул не JSON") from exc
    if not isinstance(data, dict):
        raise GhError("gh issue view вернул не объект")
    if str(data.get("state", "")).upper() != "OPEN":
        return None
    labels = {lab.get("name") for lab in data.get("labels") or [] if isinstance(lab, dict)}
    if LABEL not in labels:  # метку сняли: count и notes-pass такую задачу не видят
        return None
    return data.get("body") or ""


def pick(issues: list[tuple[int, str]]) -> tuple[int | None, str]:
    """Задача для записи: постоянная одна, открытых несколько — наименьший номер и слово
    об этом в stderr."""
    if not issues:
        return None, ""
    number = min(n for n, _ in issues)
    if len(issues) > 1:
        print(f"открытых задач с меткой {LABEL} несколько ({len(issues)}); "
              f"беру наименьшую #{number}", file=sys.stderr)
    return number, next(b for n, b in issues if n == number)


def create_issue(repo: str, gh_cmd: str, body_path: str) -> int:
    """Создать задачу с меткой; номер берём из URL, который печатает gh issue create."""
    try:
        gh_run(["label", "create", LABEL, "--repo", repo], gh_cmd)
    except GhError:
        pass  # метка может уже существовать: отказ создания метки не отказ задачи
    out = gh_run(["issue", "create", "--repo", repo, "--title", TITLE, "--label", LABEL,
                  "--body-file", body_path], gh_cmd)
    found = re.search(r"/issues/(\d+)", out)
    if not found:
        raise GhError("gh issue create не назвал номер задачи")
    return int(found.group(1))


def edit_issue(repo: str, gh_cmd: str, number: int, body_path: str) -> None:
    """Тело задачи — одной записью gh issue edit."""
    gh_run(["issue", "edit", str(number), "--repo", repo, "--body-file", body_path], gh_cmd)


@contextmanager
def body_file(body: str) -> Iterator[str]:
    """Тело задачи во временном файле для --body-file; файл удаляется после записи."""
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix="-notes-debt.md",
                                     delete=False) as handle:
        handle.write(body)
        handle.flush()  # gh читает файл по имени, пока контекст держит его открытым
        try:
            yield handle.name
        finally:
            os.unlink(handle.name)


def append_entries(body: str, lines: list[str]) -> str:
    """Тело с дописанными записями; каждая запись — своя строка."""
    body = body.rstrip("\n")
    added = "".join(line + "\n" for line in lines)
    return f"{body}\n{added}" if body else added


def _overflow() -> int:
    print("задача долга переполнена: разберите заметки", file=sys.stderr)
    return 3


def cmd_add(repo: str, pr: int, sha: str, raw: str, gh_cmd: str) -> int:
    """Разобрать вердикт, дописать заметки в задачу; только notes, блокирующие не пишутся."""
    try:
        verdict = hw_verdict.parse_verdict(raw, sha, strict=False)
    except hw_verdict.VerdictError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    blocking = verdict.get("blocking") or []
    if blocking:  # строка вне грамматики заметки (например, со словом «вердикт») — не молча
        print(f"блокирующих {len(blocking)} — в долг не пишутся: "
              + "; ".join(" ".join(str(b.get("text", "")).split())[:80] for b in blocking),
              file=sys.stderr)
    notes = verdict.get("notes") or []
    if not notes:
        print("заметок нет")  # без обращения к GitHub
        return 0
    parts: list[tuple[str, str, str, str]] = []  # (файл, строка, текст, KEY)
    seen: set[str] = set()
    repeats = 0
    for note in notes:
        file, line, text = note_parts(note)
        key = note_key(file, line, text)
        if key in seen:  # та же заметка дважды в одном ответе — одна запись
            repeats += 1
            continue
        seen.add(key)
        parts.append((file, line, text, key))
    with repo_lock(repo):
        return _add_locked(repo, pr, sha[:SHA7_LEN], parts, repeats, gh_cmd)


def lock_dir() -> Path:
    """Каталог замков: HW_NOTES_LOCK_DIR, иначе $XDG_STATE_HOME/hw-run/notes-debt."""
    explicit = os.environ.get("HW_NOTES_LOCK_DIR")
    if explicit:
        return Path(explicit)
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "hw-run" / "notes-debt"


def _repo_file(repo: str, suffix: str) -> Path:
    """Файл репозитория в каталоге замков; GitHub не различает регистр в OWNER/NAME."""
    return lock_dir() / (re.sub(r"[^a-z0-9._-]", "__", repo.casefold()) + suffix)


def remembered_issue(repo: str) -> int | None:
    """Номер задачи, созданной прошлым add этого хоста (список GitHub мог её ещё не показать)."""
    try:
        text = _repo_file(repo, ".issue").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def remember_issue(repo: str, number: int) -> None:
    try:
        _repo_file(repo, ".issue").write_text(f"{number}\n", encoding="utf-8")
    except OSError as exc:  # память — подстраховка от задержки списка, не условие записи
        print(f"номер задачи #{number} не запомнен: {exc.__class__.__name__}", file=sys.stderr)


class LockBusy(RuntimeError):
    """Замок репозитория занят дольше LOCK_TIMEOUT_S."""


@contextmanager
def repo_lock(repo: str) -> Iterator[None]:
    """Один писатель задачи долга на хосте: GitHub не даёт сравнить-и-записать тело задачи,
    поэтому параллельные add одного репозитория (два ревью сразу) идут по очереди. Писатель
    с другого хоста замком не закрыт: перечитывание до и после записи сужает окно, но не
    закрывает его — запись, затёртая после нашей проверки, теряется (остаточный риск; все
    add сейчас идут с одного хоста)."""
    directory = lock_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = _repo_file(repo, ".lock")
    timeout = float(os.environ.get("HW_NOTES_LOCK_TIMEOUT") or LOCK_TIMEOUT_S)
    with open(path, "a+", encoding="utf-8") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockBusy(f"задача долга {repo} занята другим add дольше {timeout:g} с") from None
                time.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _add_locked(repo: str, pr: int, sha7: str, parts: list[tuple[str, str, str, str]],
                repeats: int, gh_cmd: str) -> int:
    """Под замком: дописать новые записи и убедиться перечитыванием, что они в задаче.
    Ключи закрытых задач долга тоже «уже было»: закрытие задачи не воскрешает её заметки
    в новой. Запись, которую затёр писатель с другого хоста, повторяется (до ATTEMPTS)."""
    # задача, созданная этим или прошлым вызовом на этом хосте: в списке её может ещё не быть
    created: int | None = remembered_issue(repo)
    for _ in range(ATTEMPTS):
        # закрытые перечитываются на каждой попытке: задачу могли закрыть между попытками
        closed = "".join(body for _, body in list_issues(repo, gh_cmd, state="closed"))
        number, body = pick(list_issues(repo, gh_cmd))
        by_number = False
        if number is None and created is not None:
            try:
                seen = view_issue(repo, gh_cmd, created)  # список отстаёт — читаем по номеру
            except GhError as exc:
                if NOT_FOUND not in (exc.stderr or ""):  # только stderr gh, без argv (#639)
                    raise  # таймаут или сбой сети — не «задачи нет»: вторую не создаём
                seen = None  # запомненную задачу удалили: создаётся новая
            if seen is None:
                created = None
            if seen is not None:
                number, body, by_number = created, seen, True
        fresh_parts = [p for p in parts if f"nd:{p[3]}" not in body and f"nd:{p[3]}" not in closed]
        already = repeats + len(parts) - len(fresh_parts)
        if not fresh_parts:
            print(f"добавлено 0, уже было {already}, задача #{number}" if number is not None
                  else f"добавлено 0, уже было {already}, задачи нет")
            return 0
        lines = [entry_line(f, l, t, pr, sha7, k) for f, l, t, k in fresh_parts]
        if number is None:
            new_body = ISSUE_HEADER + "".join(line + "\n" for line in lines)
        else:
            new_body = append_entries(body, lines)
        if len(new_body) > BODY_LIMIT:
            return _overflow()  # ничего не пишем: разбор долга — дело потребителя
        if number is not None:
            current = view_issue(repo, gh_cmd, number) if by_number \
                else dict(list_issues(repo, gh_cmd)).get(number)
            if current != body:
                continue  # тело изменилось после чтения (отметка владельца, чужая запись): заново
        with body_file(new_body) as path:
            if number is None:
                number = created = create_issue(repo, gh_cmd, path)
                remember_issue(repo, number)
            else:
                edit_issue(repo, gh_cmd, number, path)
        written = view_issue(repo, gh_cmd, number)  # проверка по номеру: записи на месте?
        if written is not None and all(f"nd:{p[3]}" in written for p in fresh_parts):
            print(f"добавлено {len(fresh_parts)}, уже было {already}, задача #{number}")
            return 0
    print("записи затирались конкурентом при каждой попытке; заметки не записаны, повторите",
          file=sys.stderr)
    return 4


def cmd_count(repo: str, as_json: bool, gh_cmd: str) -> int:
    """Число открытых записей задачи; задачи нет — 0 и issue: null. Сбой gh — не ноль:
    страница здоровья должна показать «нет данных», а не 0."""
    number, body = pick(list_issues(repo, gh_cmd))
    count = open_count(body)
    if as_json:
        print(json.dumps({"open": count, "issue": number}, ensure_ascii=False))
    else:
        print(count)
    return 0


def gh_command(explicit: str | None) -> str:
    """Явный --gh, затем HW_NOTES_GH, затем обычный gh (подмена — для тестов)."""
    return explicit or os.environ.get("HW_NOTES_GH") or "gh"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="notes_debt.py",
        description="Долг заметок ревью: заметки из вердиктов сами попадают в задачу репозитория")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--gh", default=None, help="команда gh (умолчание HW_NOTES_GH или gh)")
    sub = parser.add_subparsers(dest="command", required=True)
    p_add = sub.add_parser("add", parents=[common], help="дописать заметки вердикта в задачу")
    p_add.add_argument("--repo", required=True, help="OWNER/NAME")
    p_add.add_argument("--pr", required=True, type=int, help="номер PR ревью")
    p_add.add_argument("--sha", required=True, help="SHA, на котором шло ревью")
    source = p_add.add_mutually_exclusive_group(required=True)
    source.add_argument("--verdict-file", help="файл с ответом ревьюера")
    source.add_argument("--stdin", action="store_true", help="ответ ревьюера в stdin")
    p_count = sub.add_parser("count", parents=[common], help="число открытых заметок в задаче")
    p_count.add_argument("--repo", required=True, help="OWNER/NAME")
    p_count.add_argument("--json", action="store_true", dest="as_json", help="вывод JSON")
    args = parser.parse_args(argv)
    gh_cmd = gh_command(args.gh)
    try:
        if args.command == "add":
            if args.verdict_file:
                try:
                    raw = Path(args.verdict_file).read_text(encoding="utf-8")
                except OSError as exc:
                    print(f"ответ ревьюера не читается: {args.verdict_file} "
                          f"({exc.__class__.__name__})", file=sys.stderr)
                    return 2
            else:
                raw = sys.stdin.read()
            return cmd_add(args.repo, args.pr, args.sha, raw, gh_cmd)
        return cmd_count(args.repo, args.as_json, gh_cmd)
    except (GhError, LockBusy) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
