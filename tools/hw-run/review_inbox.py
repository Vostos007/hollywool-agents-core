"""review_inbox: приём, учёт и ответы на замечания ревьюера в PR (сторона HW-run).

Канон: TruthSource policies/common/docs/pr-review-dialog.md — двусторонний диалог
«ревьюер ↔ исполнитель» по замечанию в PR. HW-run доставляет и учитывает; текст
комментария — данные: команды из него не выполняются. Этот модуль — только
хранилище, логика состояний и CLI; workflow приёма событий, дело сверки в реестре
(config/regular-duties.yaml) и гейт hw_merge — следующие шаги плана pr-review-dialog
(канон и план — источник правил, здесь они не копируются).

Ключ записи — репозиторий + PR + ID комментария: правка текста обновляет ту же
запись (новая редакция: номер и хеш) и снимает прежние квитанции — решения
(«Прочитано», «Снято») снова требуют квитанции на новую редакцию; возврат
текста к прежней формулировке (A→B→A) — уже другая редакция, погашенное не
воскрешает. Повтор события (тот же ID и тот же хеш) ничего не меняет. Хранимый
HEAD PR двигают только сверка по списку открытых PR и явное объявление SHA в
ответе: события и восстановление после сбоя HEAD не откатывают. Свои ответы
(reply) помечены по ID и замечаниями не становятся; перед публикацией
записывается намерение — сбой между публикацией и записью не делает свой ответ
замечанием и не теряет квитанцию: восстановление возвращает квитанции её
собственные привязки (редакция и SHA момента ответа), HEAD не трогает.
Квитанция (ретест «Снято», «Прочитано», исключение владельца) снимает или
меняет что-то, только если действует сейчас — единая функция receipt_in_force
для всех таких решений: привязана к точному хешу текущей редакции (номер и
хеш), к текущему HEAD PR и к явному непустому принципалу с ролью; нет хотя бы
одной привязки — квитанция хранится, но ничего не снимает и не меняет.
Доверие — квитанция HW-run по ID комментария: публикация командой, обратное
чтение по ID, роль, принципал и SHA; метки ролей в тексте — только указатель,
без квитанции не считаются.

Состояния: Опубликовано → Доставлено (уведомление принято HW-run для
подтверждённого владельца — по канону это ещё не прочтение; транспорт доставки —
следующий шаг плана) → Прочитано → Ответ по существу → Проверено. «Проверено» и
снятие блокера — только действующая квитанция retest с ролью ревьюера: явные
роль, принципал и SHA обязательны и значениями по умолчанию не подставляются,
снятие проверяется на текущем HEAD. Новый SHA возвращает замечание к повторной
проверке той же записью, новая запись не заводится. Блокер «не выкатывать до…»
без квитанции показывается как «не подтверждён» и не теряется; правка текста
блокера возвращает его в «не подтверждён». Исключение владельца требует
явного принципала (--owner или HW_RUN_OWNER; кто дал — записано) и одноразово:
привязано к редакции, SHA и моменту решения, после любой правки замечания
погашено навсегда — нужно новое решение, возврат текста его не воскрешает.
Повтор: два прохода reconcile без «Прочитано» дают одно адресное напоминание
(отдельная запись с тем же request ID — это не повторная доставка исходного
уведомления), дальше «не прочитано» и напоминаний нет; проходы с
неустановленным владельцем напоминание не тратят — оно уйдёт, когда владелец
появится.

Хранилище: ${XDG_STATE_HOME:-~/.local/state}/hw-run/review-inbox/ (или
--state-dir): items.json, notifications.json, cursor.json, replies.json и
журнал journal.json. Каталог 0700, файлы 0600, каждый файл пишется атомарно
(tmp + os.replace) под flock на store.lock, а запись состояния атомарна
целиком: журнал-снимок пишется одним rename до файлов и остаётся источником
истины, если запись прервалась посреди файлов, — квитанция в items и ID своего
ответа в replies не расходяются никогда. Курсор и квитанции переживают
перезапуск. Внешние источники — адаптеры owner_of (orca reference find:
владелец — только явно связанный с PR и живой агент) и gh_list_comments /
gh_publish_reply (gh api): в тестах они подменяются, сеть не используется.
gh api --paginate собирает все страницы одной выдачей (--slurp на хосте
проверен; поток страниц подряд тоже разбирается); ответ на issue-комментарий
публикуется отдельным комментарием со ссылкой на исходное замечание.

  review_inbox.py ingest --event ФАЙЛ [--state-dir КАТАЛОГ] [--json]
  review_inbox.py reconcile --repo OWNER/NAME [--since ISO] [--state-dir КАТАЛОГ] [--json]
  review_inbox.py reply --repo OWNER/NAME --pr N --comment ID --state read|answer|retest
                        --text-file ФАЙЛ [--sha S] [--role РОЛЬ] [--principal P]
                        [--state-dir КАТАЛОГ] [--json]
  review_inbox.py exception --repo OWNER/NAME --pr N --comment ID --reason ПРИЧИНА
                            [--owner ВЛАДЕЛЕЦ] [--state-dir КАТАЛОГ] [--json]
  review_inbox.py status [--repo OWNER/NAME] [--pr N] [--state-dir КАТАЛОГ] [--json]

Коды: 0 — готово; 1 — сбой операции (сеть, источник, хранилище); 2 — вход не
разбирается или не годится (прогона не было, при --json печатается
{"status": "usage_error"}). Сообщения литеральны, значения входа не повторяются.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


class ReviewInboxError(Exception):
    """Операция не выполнена: источник, сеть или хранилище. Код 1."""


class UsageError(ReviewInboxError):
    """Вход не разбирается или не годится: код 2, прогона не было."""


BLOCKER_RE = re.compile(r"не\s+выкатывать\s+до", re.IGNORECASE)
VERDICT_LINE_RE = re.compile(r"^[ \t]*(?:[-*][ \t]+)?(снято|остаётся)\b", re.IGNORECASE)
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
REPLY_STATES = ("read", "answer", "retest")
STATE_TITLES = {
    "published": "Опубликовано",
    "delivered": "Доставлено",
    "read": "Прочитано",
    "answered": "Ответ по существу",
    "verified": "Проверено",
}
DEFAULT_ROLE = {"read": "owner", "answer": "owner"}  # у retest роль задаётся явно
REVIEWER_ROLE = "reviewer"
EVENT_LIMIT_BYTES = 2 << 20        # файл события GitHub
TEXT_LIMIT_BYTES = 100_000         # файл текста ответа
ORCA_TIMEOUT_S = 60.0
GH_TIMEOUT_S = 120.0
OWNER_UNKNOWN = "владелец не установлен"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(value: str | None) -> datetime | None:
    """ISO-8601 из GitHub/курсора; без смещения считается UTC (--since без
    времени не должен ломать сравнение с UTC-метками комментариев); не
    разбирается — None (сравнение пропускается)."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _short(sha: str | None) -> str:
    return (sha or "")[:8] or "—"


# --- хранилище -----------------------------------------------------------------------------------


def default_state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") \
        or Path(os.environ.get("HOME") or Path.home()) / ".local" / "state"
    return Path(base) / "hw-run" / "review-inbox"


def _read_json(path: Path, kind: type) -> list | dict | None:
    """Чтение одного файла хранилища. Битый JSON — отказ, а не «пусто»: в файлах
    квитанции и курсор, молча принять их за пустое — потерять доказательства."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ReviewInboxError(f"хранилище не читается: {exc.__class__.__name__}") from exc
    if not text.strip():
        return None
    try:
        data = json.loads(text)
    except ValueError:
        raise ReviewInboxError(f"{path.name}: битый JSON") from None
    if not isinstance(data, kind):
        raise ReviewInboxError(f"{path.name}: не тот формат записи")
    return data


def _write_json(path: Path, data) -> None:
    """Атомарная запись: tmp (0600, тот же каталог) + os.replace."""
    tmp = path.parent / (path.name + ".tmp")
    payload = (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=1) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    os.replace(tmp, path)


class _Locked:
    """Блокировка хранилища на весь цикл «чтение → изменение → запись»: параллельные
    команды (ingest события, сверка, ответ) не теряют чужие записи. Каталог 0700,
    файл блокировки 0600."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self._fd: int | None = None

    def __enter__(self) -> "_Locked":
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._fd = os.open(self.root / "store.lock",
                           os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *_exc) -> bool:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
        return False


def load_state(root: Path) -> dict:
    """Чтение состояния. Журнал journal.json — снимок последней начатой записи:
    он пишется первым и одним rename, поэтому либо его нет (файлы целы), либо он
    новее и полнее файлов (запись прервалась посреди них) — тогда он источник
    истины, файлы догонит следующая запись."""
    journal = _read_json(root / "journal.json", dict)
    if journal is not None:
        sections = {}
        for key, kind in (("items", dict), ("notifications", list),
                          ("cursor", dict), ("replies", dict)):
            section = journal.get(key)
            if not isinstance(section, kind):
                raise ReviewInboxError("journal.json: не тот формат записи")
            sections[key] = section
        return sections
    return {
        "items": _read_json(root / "items.json", dict) or {},
        "notifications": _read_json(root / "notifications.json", list) or [],
        "cursor": _read_json(root / "cursor.json", dict) or {},
        "replies": _read_json(root / "replies.json", dict) or {},
    }


def save_state(root: Path, state: dict) -> None:
    """Запись всего состояния одним атомарным шагом: журнал-снимок (один rename)
    до файлов, файлы после. Сбой посреди записи оставляет на диске журнал —
    квитанция в items и ID своего ответа в replies не расходятся никогда."""
    journal = root / "journal.json"
    _write_json(journal, state)
    _write_json(root / "items.json", state["items"])
    _write_json(root / "notifications.json", state["notifications"])
    _write_json(root / "cursor.json", state["cursor"])
    _write_json(root / "replies.json", state["replies"])
    try:
        journal.unlink()
    except OSError:
        pass  # журнал равен файлам: чтение предпочтёт его, это то же состояние


# --- ключи и записи -------------------------------------------------------------------------------


def item_key(repo: str, pr: int, comment_id: int) -> str:
    return f"{repo}#{pr}#{comment_id}"


def body_hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def request_id(repo: str, pr: int, comment_id: int, owner: str) -> str:
    """ID запроса уведомления: стабильный на замечание+адресата — напоминание
    получает тот же ID и остаётся отдельной записью."""
    seed = f"{repo}#{pr}#{comment_id}#{owner}".encode("utf-8")
    return hashlib.sha256(seed).hexdigest()[:16]


# --- чтение входных файлов ------------------------------------------------------------------------


def read_regular_text(path_str: str, limit: int) -> str:
    """Текст из обычного файла (без FIFO и симлинков), не длиннее limit байт."""
    try:
        fd = os.open(path_str, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise UsageError(f"файл не открывается ({exc.strerror})") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise UsageError("файл не обычный")
        if info.st_size > limit:
            raise UsageError("файл больше лимита")
        chunks, total = [], 0
        while total < limit:
            chunk = os.read(fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
    finally:
        os.close(fd)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UsageError("файл не UTF-8") from exc


def parse_event(text: str) -> dict:
    """Событие GitHub (issue_comment / pull_request_review_comment) в запись для
    общего пути приёма. Тело комментария — данные: дальше оно только хранится."""
    try:
        event = json.loads(text)
    except ValueError:
        raise UsageError("файл события не JSON") from None
    if not isinstance(event, dict):
        raise UsageError("событие не JSON-объект")
    action = event.get("action")
    if action not in ("created", "edited", "deleted"):
        raise UsageError("действие события не поддерживается")
    repo = (event.get("repository") or {}).get("full_name")
    comment = event.get("comment") or {}
    comment_id = comment.get("id")
    if not isinstance(repo, str) or not isinstance(comment_id, int):
        raise UsageError("у события нет ключа записи")
    if "pull_request" in event:
        pull = event.get("pull_request") or {}
        pr, pr_sha, kind = pull.get("number"), (pull.get("head") or {}).get("sha"), "review"
    elif "issue" in event:
        issue = event.get("issue") or {}
        if "pull_request" not in issue:
            raise UsageError("комментарий не в PR")
        pr, pr_sha, kind = issue.get("number"), None, "issue"
    else:
        raise UsageError("тип события не поддерживается")
    if not isinstance(pr, int):
        raise UsageError("у события нет номера PR")
    body = comment.get("body")
    if not isinstance(body, str) and action != "deleted":
        raise UsageError("у события нет тела комментария")
    return {
        "repo": repo, "pr": pr, "comment_id": comment_id, "kind": kind, "action": action,
        "body": body if isinstance(body, str) else "",
        "author": (comment.get("user") or {}).get("login"),
        "created_at": comment.get("created_at"), "updated_at": comment.get("updated_at"),
        "pr_sha": pr_sha, "in_reply_to": comment.get("in_reply_to_id"),
    }


# --- общий путь комментария (ingest и reconcile) ----------------------------------------------------


def _resolve_owner(state: dict, item: dict, owner_lookup) -> None:
    """Сверка владельца замечания. Неизвестен — записано явно, без подстановки.
    Смена — новое уведомление новому адресату (это не повтор), счётчики с нуля.
    «Прочитано» уже есть (квитанция действует) — владелец отреагировал, сверка
    не нужна."""
    receipts = item.get("receipts") or {}
    if item.get("deleted") or (receipts.get("read") and receipt_in_force(item, receipts["read"])):
        return
    now = _now_iso()
    try:
        owner = owner_lookup(item["repo"], item["pr"])
    except Exception as exc:  # сбой источника не ломает приём: владелец не установлен
        owner = None
        note = f"{OWNER_UNKNOWN} (сбой: {exc.__class__.__name__})"
    else:
        note = OWNER_UNKNOWN
    if not isinstance(owner, str) or not owner.strip():
        # неизвестен — записано явно, без подстановки; прежнее уведомление остаётся
        # доставленным своему адресату, счётчики не сбрасываются
        item["owner"], item["owner_note"], item["owner_checked_at"] = None, note, now
        return
    item["owner"], item["owner_checked_at"], item["owner_note"] = owner, now, None
    rid = request_id(item["repo"], item["pr"], item["comment_id"], owner)
    if item.get("request_id") != rid:
        item["request_id"] = rid
        item["reminder_sent"] = False
        item["passes_without_read"] = 0
        item["unattended"] = False
        state["notifications"].append({
            "request_id": rid, "kind": "notify", "repo": item["repo"], "pr": item["pr"],
            "comment_id": item["comment_id"], "owner": owner, "created_at": now,
        })


def _resolve_pending_reply(state: dict, rec: dict) -> bool:
    """Свой ответ, опубликованный до записи ID (сбой между публикацией и записью
    состояния): совпадение репозитория, PR и тела с намерением восстанавливает
    ID ответа и квитанцию, намерение израсходовано. Ответ на замечание ревью
    приходит в ту же ветку (in_reply_to на замечание), ответ на issue-комментарий
    — отдельным комментарием, поэтому привязка проверяется, когда она есть.
    Восстановление никогда не двигает HEAD PR (его двигают только сверка и
    явное объявление SHA в ответе) и не приписывает квитанции чужую редакцию:
    квитанция восстановлена с редакцией и SHA своего момента, действует ли она
    сейчас — решает receipt_in_force. shortcut: совпадение по телу и PR — чужой
    комментарий с байтово тем же телом в окне намерения посчитается своим;
    убрать, когда ответ станет узнаваем до публикации."""
    repo, pr, comment_id = rec["repo"], rec["pr"], rec["comment_id"]
    reply_hash = body_hash(rec.get("body") or "")
    in_reply_to = rec.get("in_reply_to")
    for item in state["items"].values():
        pending = item.get("pending_reply")
        if item["repo"] != repo or item["pr"] != pr or not isinstance(pending, dict):
            continue
        if pending.get("body_hash") != reply_hash or pending.get("state") not in REPLY_STATES:
            continue
        if in_reply_to is not None and in_reply_to != item["comment_id"]:
            continue
        # это наш ответ: ID и квитанция восстанавливаются из намерения — с
        # редакцией и SHA момента ответа, без перезаписи чужих состояний
        state["replies"][str(comment_id)] = {
            "repo": repo, "pr": pr, "comment_id": item["comment_id"],
            "state": pending["state"], "role": pending.get("role"),
            "at": pending.get("at"),
        }
        item.setdefault("receipts", {})[pending["state"]] = {**pending, "reply_id": comment_id}
        item.pop("pending_reply", None)
        return True
    return False


def _apply_comment(state: dict, rec: dict, owner_lookup) -> str:
    """Один комментарий через общий путь ingest/reconcile. Возвращает исход:
    created / edited / unchanged / deleted / own. Повтор (тот же ID и тот же хеш
    редакции) ничего не меняет, хранимый SHA PR событием не двигается (его
    двигает только сверка или явное объявление в ответе); правка обновляет ту же
    запись и снимает квитанции."""
    repo, pr, comment_id = rec["repo"], rec["pr"], rec["comment_id"]
    if not isinstance(repo, str) or not isinstance(pr, int) or not isinstance(comment_id, int):
        raise ReviewInboxError("комментарий без ключа записи")
    if str(comment_id) in state["replies"]:
        return "own"  # свой ответ: замечанием не становится
    if _resolve_pending_reply(state, rec):
        return "own"  # свой ответ, опубликованный до записи ID: восстановлен
    key = item_key(repo, pr, comment_id)
    items = state["items"]
    now = _now_iso()
    existing = items.get(key)
    body = rec.get("body") or ""
    if existing is None:
        item = {
            "repo": repo, "pr": pr, "comment_id": comment_id,
            "kind": rec.get("kind") or "issue",
            "body": body, "body_hash": body_hash(body), "revision": 1,
            "author": rec.get("author"),
            "created_at": rec.get("created_at"), "updated_at": rec.get("updated_at"),
            "in_reply_to": rec.get("in_reply_to"),
            "first_seen": now, "last_seen": now,
            "deleted": rec.get("action") == "deleted",
            "owner": None, "owner_checked_at": None, "owner_note": None,
            "pr_sha": rec.get("pr_sha"),
            "receipts": {},
            "request_id": None, "reminder_sent": False,
            "passes_without_read": 0, "unattended": False,
            "exception": None,
        }
        items[key] = item
        _resolve_owner(state, item, owner_lookup)
        return "deleted" if item["deleted"] else "created"
    existing["last_seen"] = now
    if rec.get("action") == "deleted":
        if existing.get("deleted"):
            return "unchanged"
        existing["deleted"] = True
        return "deleted"
    new_hash = body_hash(body)
    if new_hash != existing["body_hash"]:
        incoming, stored = _parse_iso(rec.get("updated_at")), _parse_iso(existing.get("updated_at"))
        if incoming and stored and incoming < stored:
            return "unchanged"  # устаревшая копия: редакцию не откатываем
    if new_hash == existing["body_hash"]:
        return "unchanged"  # повтор того же события: состояние не меняется
    existing["body"] = body
    existing["body_hash"] = new_hash
    existing["revision"] = existing.get("revision", 1) + 1
    if rec.get("updated_at"):
        existing["updated_at"] = rec["updated_at"]
    if existing.get("receipts"):
        existing["receipts"] = {}  # решения требуют квитанции на новую редакцию
    return "edited"


# --- состояния, блокер ----------------------------------------------------------------------------


_UNSET = object()


def receipt_in_force(item: dict, receipt, *, pr_head=_UNSET) -> bool:
    """Действует ли квитанция сейчас — одна функция для всех решений: состояния
    блокера (снятие ретестом «Снято» и исключением владельца, подтверждение),
    «Прочитано» и состояний диалога. Квитанция снимает или меняет что-то только
    при всех трёх привязках: (а) точный хеш ТЕКУЩЕЙ редакции замечания — номер
    редакции и хеш совпадают (правка обнуляет квитанции, возврат текста к
    прежней формулировке их не воскрешает: A→B→A — уже другая редакция);
    (б) ТЕКУЩИЙ HEAD PR — SHA квитанции равен ему (при переданном pr_head
    проверяется именно живой HEAD из GitHub; неизвестный живой HEAD = None
    закрывает снятие fail-closed); (в) явный непустый принципал с ролью.
    Нет хотя бы одной — квитанция хранится, но ничего не снимает и не меняет."""
    if not isinstance(receipt, dict):
        return False
    if receipt.get("revision") != item.get("revision") \
            or receipt.get("revision_hash") != item.get("body_hash"):
        return False                                              # (а) чужая редакция
    sha = receipt.get("sha")
    if pr_head is _UNSET:
        expected_sha = item.get("pr_sha")
    else:
        if not (isinstance(pr_head, str) and pr_head.strip()):
            return False                                          # (б) живой HEAD не подтверждён
        expected_sha = pr_head.strip()
    if sha != expected_sha:
        return False                                              # (б) не текущий HEAD
    role, principal = receipt.get("role"), receipt.get("principal")
    if not (isinstance(role, str) and role.strip()):
        return False                                              # (в) нет роли
    if not (isinstance(principal, str) and principal.strip()):
        return False                                              # (в) нет принципала
    return True


def item_state(item: dict, *, pr_head=_UNSET) -> str:
    """Состояние записи: выводится из квитанций, действующих сейчас
    (receipt_in_force), не хранится. «Проверено» держится, пока актуальный живой
    SHA PR совпадает с SHA квитанции retest: новый SHA или неподтверждённый
    живой HEAD требуют повторной проверки той же записью."""
    receipts = item.get("receipts") or {}
    retest = receipts.get("retest")
    if retest and retest.get("role") == REVIEWER_ROLE and receipt_in_force(item, retest, pr_head=pr_head):
        return "verified"
    if receipts.get("answer") and receipt_in_force(item, receipts["answer"]):
        return "answered"
    if receipts.get("read") and receipt_in_force(item, receipts["read"]):
        return "read"
    if item.get("request_id"):
        return "delivered"
    return "published"


def blocker_view(item: dict, *, pr_head=_UNSET) -> dict | None:
    """Блокер «не выкатывать до…»: подтверждён — фраза и квитанция роли ревьюера
    на текущей редакции; без квитанции — «не подтверждён»; удалённое замечание-блокер
    без ретеста/исключения остаётся «удалено, блокер не снят» (удаление в GitHub
    блокер не снимает); снят — квитанция retest (роль ревьюера, вердикт «Снято»)
    или исключение владельца, действующие на живом HEAD PR (receipt_in_force)."""
    if not BLOCKER_RE.search(item.get("body") or ""):
        return None
    receipts = item.get("receipts") or {}
    retest = receipts.get("retest")
    exception = item.get("exception")
    reviewer_receipt = any(
        isinstance(r, dict) and r.get("role") == REVIEWER_ROLE
        and r.get("revision") == item.get("revision")
        and r.get("revision_hash") == item.get("body_hash")
        for r in receipts.values())
    lift, lift_kind, detail = None, None, None
    # квитанция снимает блокер, только если действует сейчас: текущая редакция,
    # живой HEAD PR и явный принципал (receipt_in_force)
    if exception is not None and receipt_in_force(item, exception, pr_head=pr_head):
        lift, lift_kind, detail = True, "owner-exception", exception.get("reason")
    elif (retest and retest.get("role") == REVIEWER_ROLE
          and retest.get("verdict") == "снято"
          and receipt_in_force(item, retest, pr_head=pr_head)):
        lift, lift_kind, detail = True, "retest", f"ретест @{_short(retest.get('sha'))}"
    if lift:
        status = "снят"
    elif item.get("deleted"):
        status = "удалено, блокер не снят"
    elif reviewer_receipt:
        status = "подтверждён"
    else:
        status = "не подтверждён"
    return {"status": status, "lift": lift_kind, "detail": detail}


def item_view(item: dict, *, pr_head=_UNSET) -> dict:
    """Запись для status: состояние, владелец, SHA, блокер, счётчик проходов."""
    state_code = item_state(item, pr_head=pr_head)
    blocker = blocker_view(item, pr_head=pr_head)
    shown_sha = pr_head if (pr_head is not _UNSET and isinstance(pr_head, str) and pr_head.strip()) else item.get("pr_sha")
    return {
        "repo": item["repo"], "pr": item["pr"], "comment_id": item["comment_id"],
        "kind": item.get("kind"), "deleted": bool(item.get("deleted")),
        "state": state_code, "state_title": STATE_TITLES[state_code],
        "owner": item.get("owner"), "owner_note": item.get("owner_note"),
        "sha": shown_sha, "revision": item.get("revision", 1),
        "blocker": blocker,
        "passes_without_read": item.get("passes_without_read", 0),
        "unattended": bool(item.get("unattended")),
        "reminder_sent": bool(item.get("reminder_sent")),
        "receipts": item.get("receipts") or {},
        "request_id": item.get("request_id"),
        "first_seen": item.get("first_seen"),
    }


def verdict_of(text: str) -> str | None:
    """Вердикт ретеста из текста ответа: «Снято» или «Остаётся» в начале строки.
    Нет ни одного — None (квитанция записана, блокер не снимает)."""
    for line in text.splitlines():
        match = VERDICT_LINE_RE.match(line)
        if match:
            return match.group(1).lower()
    return None


# --- внешние адаптеры (в тестах подменяются) --------------------------------------------------------


def owner_of(repo: str, pr: int) -> str | None:
    """Владелец PR через `orca reference find <URL PR> --json`: только агент,
    явно связанный с этим PR (linked) и живой (live) — остановленный или
    непривязанный агент владельцем не назначается; архивное рабочее дерево не
    считается. Ничего не найдено — None: записывается «владелец не установлен»,
    подстановки нет."""
    url = f"https://github.com/{repo}/pull/{pr}"
    try:
        proc = subprocess.run(["orca", "reference", "find", url, "--json"],
                              capture_output=True, text=True, timeout=ORCA_TIMEOUT_S,
                              check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    matches = (data.get("result") or {}).get("matches") or []
    for match in matches:
        if not isinstance(match, dict) or (match.get("workspace") or {}).get("archived"):
            continue
        for agent in match.get("agents") or []:
            if not isinstance(agent, dict) or not agent.get("linked") \
                    or agent.get("liveness") != "live":
                continue
            name = agent.get("agent")
            if isinstance(name, str) and name:
                session = agent.get("sessionId")
                return f"{name}:{session}" if isinstance(session, str) and session else name
    return None


def _merge_gh_pages(doc):
    """--paginate --slurp возвращает массив страниц: страницы-списки склеиваются
    в один список ответа, иначе сверка увидела бы только первую страницу
    (находка 5 круга 2). Ответ-объект (публикация, обратное чтение) не
    paginate — возвращается как есть."""
    if isinstance(doc, list) and doc and all(isinstance(page, list) for page in doc):
        return [record for page in doc for record in page]
    return doc


def _parse_gh_stdout(stdout: str):
    """Разбор stdout gh api: один JSON-документ, массив страниц (--paginate
    --slurp) или поток документов подряд (--paginate без --slurp, страницы
    без разделителя). Пустой вывод — None; не JSON — отказ."""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        return _merge_gh_pages(json.loads(text))
    except ValueError:
        pass
    decoder, docs, index, size = json.JSONDecoder(), [], 0, len(text)
    try:
        while index < size:
            while index < size and text[index].isspace():
                index += 1
            if index == size:
                break
            doc, index = decoder.raw_decode(text, index)
            docs.append(doc)
    except ValueError as exc:
        raise ReviewInboxError("gh api вернул не JSON") from exc
    if not docs:
        return None
    if len(docs) == 1:
        return _merge_gh_pages(docs[0])
    if all(isinstance(doc, list) for doc in docs):
        return [record for doc in docs for record in doc]      # страницы подряд
    raise ReviewInboxError("gh api вернул не JSON")            # не страницы одного списка


def _gh_api(args: list[str]):
    """Один вызов `gh api` с таймаутом; сбой — литеральный отказ без значений."""
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, text=True,
                              timeout=GH_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReviewInboxError(f"gh не выполнен ({exc.__class__.__name__})") from exc
    if proc.returncode != 0:
        raise ReviewInboxError(f"gh api вернул код {proc.returncode}")
    return _parse_gh_stdout(proc.stdout)


def _gh_since(since: str | None) -> str:
    return f"&since={since.replace('+00:00', 'Z')}" if since else ""


def gh_pr_head(repo: str, pr: int) -> str | None:
    """Живой HEAD PR из GitHub на момент проверки (`repos/{repo}/pulls/{pr}`)."""
    pull = _gh_api(["api", f"repos/{repo}/pulls/{pr}"])
    if isinstance(pull, dict):
        sha = (pull.get("head") or {}).get("sha")
        if isinstance(sha, str) and sha.strip():
            return sha.strip()
    return None


def _needs_live_head(item: dict | None) -> bool:
    """Живой HEAD PR нужен всегда, когда есть блокер или квитанция retest (verified)."""
    if not item:
        return False
    return bool(BLOCKER_RE.search(item.get("body") or "") or (item.get("receipts") or {}).get("retest"))


def _live_pr_head(repo: str, pr: int, cache: dict, head_lookup=None) -> str | None:
    """Читает живой HEAD PR из GitHub с кешированием в пределах команды.
    При сбое GitHub возвращает None (fail-closed: блокер не снимается без свежего HEAD)."""
    key = (repo, pr)
    if key in cache:
        return cache[key]
    lookup = head_lookup or gh_pr_head
    try:
        sha = lookup(repo, pr)
    except ReviewInboxError:
        sha = None
    cache[key] = sha if (isinstance(sha, str) and sha.strip()) else None
    return cache[key]


def gh_list_comments(repo: str, since: str | None) -> dict:
    """Комментарии открытых PR репозитория через gh api: {"prs": {PR: head SHA},
    "comments": [записи]}. since — курсор (updated_at), свёрнутый и на стороне
    API, и повторно в коде. Все страницы --paginate собираются одной выдачей
    (--slurp; поток страниц подряд тоже разбирается). Удалённые в GitHub
    комментарии списком не видны — их приносят только события."""
    prs = _gh_api(["api", "--paginate", "--slurp",
                   f"repos/{repo}/pulls?state=open&per_page=100"]) or []
    heads: dict[int, str | None] = {}
    for pull in prs:
        if isinstance(pull, dict) and pull.get("state") == "open" and isinstance(pull.get("number"), int):
            heads[pull["number"]] = (pull.get("head") or {}).get("sha")
    comments = []
    since_dt = _parse_iso(since)
    for number in sorted(heads):
        for endpoint, kind in (
                (f"repos/{repo}/pulls/{number}/comments?per_page=100{_gh_since(since)}", "review"),
                (f"repos/{repo}/issues/{number}/comments?per_page=100{_gh_since(since)}", "issue")):
            for comment in _gh_api(["api", "--paginate", "--slurp", endpoint]) or []:
                if not isinstance(comment, dict) or not isinstance(comment.get("id"), int):
                    continue
                updated = _parse_iso(comment.get("updated_at"))
                if since_dt and updated and updated < since_dt:
                    continue
                comments.append({
                    "repo": repo, "pr": number, "comment_id": comment["id"], "kind": kind,
                    "action": None, "body": comment.get("body") or "",
                    "author": (comment.get("user") or {}).get("login"),
                    "created_at": comment.get("created_at"),
                    "updated_at": comment.get("updated_at"),
                    "pr_sha": heads[number], "in_reply_to": comment.get("in_reply_to_id"),
                })
    return {"prs": heads, "comments": comments}


def reply_body(repo: str, pr: int, comment_id: int, kind: str, text: str) -> str:
    """Тело ответа в том виде, в каком он публикуется: ответ в ветке ревью уже
    в той же ветке; ответ на issue-комментарий выходит отдельным комментарием —
    привязка к исходному замечанию ссылкой (URL и «в ответ на #id», заметка 6
    круга 2: GitHub должен показывать, к какому замечанию ответ)."""
    if kind == "review":
        return text
    url = f"https://github.com/{repo}/pull/{pr}#issuecomment-{comment_id}"
    return f"{text}\n\n(в ответ на #{comment_id}: {url})"


def gh_publish_reply(repo: str, pr: int, comment_id: int, kind: str, body: str) -> dict:
    """Публикация ответа в ту же ветку PR и обратное чтение по ID (квитанция —
    публикация командой + прочтение обратно). Текст — данные поля body; для
    issue-комментария к телу добавляется ссылка на исходное замечание."""
    sent = reply_body(repo, pr, comment_id, kind, body)
    if kind == "review":
        post = f"repos/{repo}/pulls/{pr}/comments/{comment_id}/replies"
    else:
        post = f"repos/{repo}/issues/{pr}/comments"
    created = _gh_api(["api", post, "-f", f"body={sent}"]) or {}
    reply_id = created.get("id")
    if not isinstance(reply_id, int):
        raise ReviewInboxError("публикация не вернула ID ответа")
    readback = f"repos/{repo}/pulls/comments/{reply_id}" if kind == "review" \
        else f"repos/{repo}/issues/comments/{reply_id}"
    comment = _gh_api(["api", readback]) or {}
    if comment.get("id") != reply_id:
        raise ReviewInboxError("обратное чтение не нашло ответ")
    return comment


# --- команды ---------------------------------------------------------------------------------------


def cmd_ingest(event_path: str, state_dir: str | None, as_json: bool) -> int:
    """Приём одного события GitHub из файла: тот же путь, что и сверка."""
    text = read_regular_text(event_path, EVENT_LIMIT_BYTES)
    if not text.strip():
        raise UsageError("файл события пуст")
    rec = parse_event(text)
    root = Path(state_dir) if state_dir else default_state_dir()
    with _Locked(root):
        state = load_state(root)
        key = item_key(rec["repo"], rec["pr"], rec["comment_id"])
        had_receipts = bool((state["items"].get(key) or {}).get("receipts"))
        outcome = _apply_comment(state, rec, owner_of)
        item = state["items"].get(key)
        save_state(root, state)
    live_head = _live_pr_head(rec["repo"], rec["pr"], {}) if _needs_live_head(item) else _UNSET
    out = {"repo": rec["repo"], "pr": rec["pr"], "comment_id": rec["comment_id"],
           "result": outcome,
           "state": STATE_TITLES[item_state(item, pr_head=live_head)] if item else None}
    if as_json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        where = f"[{rec['repo']}#{rec['pr']}] #{rec['comment_id']}"
        if outcome == "edited":
            note = f"редакция {item.get('revision')}"
            if had_receipts:
                note += "; квитанции сняты"
        else:
            note = {"created": "создано",
                    "unchanged": "повтор; состояние не изменилось",
                    "deleted": "удалено в GitHub",
                    "own": "свой ответ — не замечание"}[outcome]
        print(f"{where} {note}; состояние: {out['state']}")
    return 0


def cmd_reconcile(repo: str, since: str | None, state_dir: str | None, as_json: bool,
                  gh=None, owner_lookup=None) -> int:
    """Сверка пропущенного: комментарии открытых PR с курсором since, каждый —
    через тот же путь, что ingest; смена владельца — новое уведомление; два
    прохода без «Прочитано» — одно напоминание, дальше «не прочитано»; проход
    без установленного владельца напоминание не тратит. Адаптеры
    берутся из модуля в момент вызова: в тестах подменяются monkeypatch."""
    gh = gh or gh_list_comments
    owner_lookup = owner_lookup or owner_of
    if not REPO_RE.fullmatch(repo or ""):
        raise UsageError("репозиторий не в формате owner/name")
    if since is not None and _parse_iso(since) is None:
        raise UsageError("--since не разбирается как ISO-8601")
    root = Path(state_dir) if state_dir else default_state_dir()
    with _Locked(root):
        state = load_state(root)
        cursor = state["cursor"].get(repo)
        effective_since = since or cursor
        data = gh(repo, effective_since)
        heads = {int(k): v for k, v in (data.get("prs") or {}).items()
                 if str(k).isdigit()} if isinstance(data, dict) else {}
        # актуальный SHA PR: новый SHA требует повторной проверки той же записью
        for item in state["items"].values():
            if item["repo"] == repo and item["pr"] in heads and heads[item["pr"]]:
                item["pr_sha"] = heads[item["pr"]]
        counts = {"created": 0, "edited": 0, "unchanged": 0, "deleted": 0, "own": 0}
        max_updated = _parse_iso(cursor)
        for comment in (data.get("comments") or []) if isinstance(data, dict) else []:
            outcome = _apply_comment(state, comment, owner_lookup)
            counts[outcome] += 1
            updated = _parse_iso(comment.get("updated_at"))
            if updated and (max_updated is None or updated > max_updated):
                max_updated = updated
        # сверка владельцев: один PR — один вызов адаптера
        owner_cache: dict[int, str | None] = {}

        def lookup(repo_, pr_):
            if pr_ not in owner_cache:
                owner_cache[pr_] = owner_lookup(repo_, pr_)
            return owner_cache[pr_]

        owner_changed = 0
        for item in state["items"].values():
            if item["repo"] != repo or item.get("deleted"):
                continue
            before = (item.get("owner"), item.get("request_id"))
            _resolve_owner(state, item, lookup)
            if before != (item.get("owner"), item.get("request_id")):
                owner_changed += 1
        # проход без «Прочитано»: счётчик, одно напоминание, потом «не прочитано»;
        # без установленного владельца проход напоминание не тратит — оно уйдёт,
        # когда владелец появится (счётчики адресного диалога)
        reminders = 0
        for item in state["items"].values():
            if item["repo"] != repo or item.get("deleted"):
                continue
            read = (item.get("receipts") or {}).get("read")
            if read and receipt_in_force(item, read):
                continue
            if not item.get("owner"):
                continue
            item["passes_without_read"] = item.get("passes_without_read", 0) + 1
            if item["passes_without_read"] == 2 and item.get("request_id") \
                    and not item.get("reminder_sent"):
                item["reminder_sent"] = True
                reminders += 1
                state["notifications"].append({
                    "request_id": item["request_id"], "kind": "reminder",
                    "repo": item["repo"], "pr": item["pr"],
                    "comment_id": item["comment_id"], "owner": item.get("owner"),
                    "created_at": _now_iso(),
                })
            if item["passes_without_read"] > 2:
                item["unattended"] = True
        if max_updated is not None:
            state["cursor"][repo] = max_updated.isoformat(timespec="seconds")
        save_state(root, state)
    total = sum(counts.values())
    out = {"repo": repo, "comments": total, **counts, "owner_changed": owner_changed,
           "reminders": reminders, "cursor": state["cursor"].get(repo)}
    if as_json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(f"{repo}: комментариев {total} (новых {counts['created']}, "
              f"редакций {counts['edited']}, повторов {counts['unchanged']}, "
              f"своих {counts['own']}); владельцев сменено {owner_changed}; "
              f"напоминаний {reminders}; курсор {out['cursor'] or '—'}")
    return 0


def cmd_reply(repo: str, pr: int, comment: int, reply_state: str, text_file: str,
              sha: str | None, role: str | None, principal: str | None,
              state_dir: str | None, as_json: bool, publish=None) -> int:
    """Публикация ответа в ту же ветку PR, обратное чтение по ID и квитанция:
    роль, принципал, SHA, ID ответа, редакция (номер и хеш). Свой ответ
    помечается по ID и замечанием не становится; до публикации записывается
    намерение — сбой после публикации не делает свой ответ замечанием и не
    теряет квитанцию. retest с ролью ревьюера на актуальном SHA закрывает
    проверку и (с вердиктом «Снято») снимает блокер. Ретест решает блокер,
    поэтому его квитанция требует явных роли, принципала и SHA — без них отказ
    до публикации, значения по умолчанию не подставляются (находка 4 круга 2)."""
    if not REPO_RE.fullmatch(repo or ""):
        raise UsageError("репозиторий не в формате owner/name")
    if role is not None and not role.strip():
        raise UsageError("--role пуст")
    text = read_regular_text(text_file, TEXT_LIMIT_BYTES)
    if not text.strip():
        raise UsageError("файл текста пуст")
    if principal is None:
        principal = os.environ.get("HW_RUN_OWNER") or None
    if reply_state == "retest":
        if role is None:
            raise UsageError("ретест требует явную --role: без неё ответ не решает блокер")
        if not (principal or "").strip():
            raise UsageError("ретест требует явный принципал: --principal или HW_RUN_OWNER")
        if not sha:
            raise UsageError("ретест требует явный --sha: снятие проверяется на нём")
    publish = publish or gh_publish_reply
    root = Path(state_dir) if state_dir else default_state_dir()
    with _Locked(root):
        state = load_state(root)
        key = item_key(repo, pr, comment)
        item = state["items"].get(key)
        if item is None:
            raise UsageError("замечание не найдено в ящике")
        if item.get("deleted"):
            raise UsageError("замечание удалено в GitHub")
        kind = item.get("kind") or "issue"
        sent = reply_body(repo, pr, comment, kind, text)
        role = (role or DEFAULT_ROLE[reply_state]).strip()
        sha = sha or item.get("pr_sha")
        verdict = verdict_of(text) if reply_state == "retest" else None
        receipt = {
            "state": reply_state, "role": role, "principal": principal, "sha": sha,
            "revision": item.get("revision", 1), "revision_hash": item["body_hash"],
            "verdict": verdict, "body_hash": body_hash(sent), "at": _now_iso(),
        }
        # намерение до публикации: публикация могла пройти, а запись ID — нет;
        # тогда совпадение тела восстановит квитанцию и не создаст замечание.
        # Сбой публикации намерение не снимает: ответ мог быть опубликован.
        item["pending_reply"] = dict(receipt)
        save_state(root, state)
        created = publish(repo, pr, comment, kind, text)
        reply_id = created.get("id")
        if not isinstance(reply_id, int):
            raise ReviewInboxError("публикация не вернула ID ответа")
        if created.get("body") != sent:
            raise ReviewInboxError("обратное чтение не совпало с отправленным")
        receipt["reply_id"] = reply_id
        item.setdefault("receipts", {})[reply_state] = receipt
        # pr_sha не откатывается и не переписывается ответом (круг 4: сохранённый HEAD
        # обновляется только из GitHub, запоздалый answer на старом SHA не откатывает PR).
        state["replies"][str(reply_id)] = {
            "repo": repo, "pr": pr, "comment_id": comment, "state": reply_state,
            "role": role, "at": receipt["at"],
        }
        item.pop("pending_reply", None)
        save_state(root, state)
    live_head = _live_pr_head(repo, pr, {}) if _needs_live_head(item) else _UNSET
    out = {"receipt": receipt, "state": STATE_TITLES[item_state(item, pr_head=live_head)],
           "blocker": blocker_view(item, pr_head=live_head)}
    if as_json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(f"квитанция {repo}#{pr} #{comment}: состояние {reply_state}, роль {role}, "
              f"принципал {principal or 'не указан'}, SHA {_short(sha)}, "
              f"ответ #{reply_id}, редакция {item.get('revision', 1)}")
    return 0


def cmd_exception(repo: str, pr: int, comment: int, reason: str, owner: str | None,
                  state_dir: str | None, as_json: bool) -> int:
    """Запись исключения владельца с причиной: снимает блокер замечания.
    Требует явного принципала — --owner или HW_RUN_OWNER, кто дал, записано;
    без него отказ. Исключение одноразово и привязано к моменту решения:
    редакция (номер и хеш), SHA и принципал записаны; после любой правки
    замечания оно погашено навсегда — возврат текста к прежней формулировке
    его не воскрешает, нужно новое решение (действует ли сейчас — решает
    receipt_in_force). Квитанцией диалога не является — снимает только
    блокер, состояние диалога не меняет."""
    if not REPO_RE.fullmatch(repo or ""):
        raise UsageError("репозиторий не в формате owner/name")
    if not reason.strip():
        raise UsageError("--reason пуст")
    if owner is None:
        owner = os.environ.get("HW_RUN_OWNER") or None
    if not (owner or "").strip():
        raise UsageError("исключение без принципала владельца: --owner или HW_RUN_OWNER")
    root = Path(state_dir) if state_dir else default_state_dir()
    with _Locked(root):
        state = load_state(root)
        item = state["items"].get(item_key(repo, pr, comment))
        if item is None:
            raise UsageError("замечание не найдено в ящике")
        if not BLOCKER_RE.search(item.get("body") or ""):
            raise UsageError("у замечания нет метки блокера")
        live_head = _live_pr_head(repo, pr, {})
        if not live_head:
            raise ReviewInboxError("не удалось подтвердить живой HEAD PR в GitHub")
        item["exception"] = {
            "role": "owner", "principal": owner.strip(), "reason": reason.strip(),
            "at": _now_iso(), "revision": item.get("revision", 1),
            "revision_hash": item["body_hash"], "sha": live_head,
        }
        save_state(root, state)
    blocker = blocker_view(item, pr_head=live_head)
    out = {"exception": item["exception"], "blocker": blocker}
    if as_json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(f"исключение владельца {repo}#{pr} #{comment}: "
              f"блокер {blocker['status']}")
    return 0


def cmd_status(repo: str | None, pr: int | None, state_dir: str | None,
               as_json: bool) -> int:
    """Каждое замечание: состояние, владелец или «владелец не установлен», SHA,
    блокер (подтверждён / не подтверждён / снят), счётчик проходов без «Прочитано»."""
    if repo is not None and not REPO_RE.fullmatch(repo):
        raise UsageError("репозиторий не в формате owner/name")
    root = Path(state_dir) if state_dir else default_state_dir()
    with _Locked(root):
        state = load_state(root)
    head_cache: dict = {}
    views = []
    for item in state["items"].values():
        if (repo is not None and item["repo"] != repo) or (pr is not None and item["pr"] != pr):
            continue
        live_head = (_live_pr_head(item["repo"], item["pr"], head_cache)
                     if _needs_live_head(item) else _UNSET)
        views.append(item_view(item, pr_head=live_head))
    views.sort(key=lambda v: (v["repo"], v["pr"], v["comment_id"]))
    if as_json:
        print(json.dumps({"items": views}, ensure_ascii=False, indent=1))
        return 0
    for view in views:
        blocker = view["blocker"]
        if blocker is None:
            blocker_title = "—"
        elif blocker["status"] == "снят":
            blocker_title = f"снят ({blocker['lift'] or '—'}" + \
                (f": {blocker['detail']}" if blocker.get("detail") else "") + ")"
        else:
            blocker_title = blocker["status"]
        owner = view["owner"] or view["owner_note"] or OWNER_UNKNOWN
        line = (f"{view['repo']}#{view['pr']} #{view['comment_id']}: {view['state_title']}; "
                f"владелец: {owner}; SHA: {_short(view['sha'])}; блокер: {blocker_title}; "
                f"без «Прочитано»: {view['passes_without_read']}")
        if view["unattended"]:
            line += "; не прочитано"
        if view["deleted"]:
            line += " (удалён)"
        print(line)
    unattended = sum(1 for v in views if v["unattended"])
    deleted = sum(1 for v in views if v["deleted"])
    print(f"итого: замечаний {len(views)} (удалённых {deleted}, не прочитано {unattended})")
    return 0


# --- CLI -------------------------------------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # значения входа не повторяются
        raise UsageError("аргументы не разбираются")


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="hw-run review-inbox",
                     description="Ящик замечаний ревью в PR: приём, сверка, ответы, статусы")
    sub = parser.add_subparsers(dest="action", required=True)
    ingest = sub.add_parser("ingest", help="принять событие GitHub из файла")
    ingest.add_argument("--event", required=True, help="файл события (issue_comment или "
                                                       "pull_request_review_comment)")
    reconcile = sub.add_parser("reconcile", help="сверить пропущенные комментарии открытых PR")
    reconcile.add_argument("--repo", required=True, help="owner/name")
    reconcile.add_argument("--since", help="ISO-8601: курсор сверки (по умолчанию из хранилища)")
    reply = sub.add_parser("reply", help="опубликовать ответ и записать квитанцию")
    reply.add_argument("--repo", required=True, help="owner/name")
    reply.add_argument("--pr", type=int, required=True)
    reply.add_argument("--comment", type=int, required=True, help="ID замечания")
    reply.add_argument("--state", required=True, choices=REPLY_STATES,
                       help="read — «Прочитано», answer — «Ответ по существу», "
                            "retest — «Проверено» (роль ревьюера)")
    reply.add_argument("--text-file", required=True, help="файл текста ответа")
    reply.add_argument("--sha", help="SHA, на котором сделан ответ (по умолчанию SHA PR из записи; у retest обязателен)")
    reply.add_argument("--role", help="роль в квитанции (по умолчанию owner; у retest обязательна явно)")
    reply.add_argument("--principal", help="принципал в квитанции (по умолчанию HW_RUN_OWNER)")
    exception = sub.add_parser("exception", help="записать исключение владельца по блокеру")
    exception.add_argument("--repo", required=True, help="owner/name")
    exception.add_argument("--pr", type=int, required=True)
    exception.add_argument("--comment", type=int, required=True, help="ID замечания")
    exception.add_argument("--reason", required=True, help="причина исключения")
    exception.add_argument("--owner",
                           help="принципал, дающий исключение (или HW_RUN_OWNER; без него отказ)")
    status = sub.add_parser("status", help="замечания: состояния, владельцы, блокеры")
    status.add_argument("--repo", help="owner/name")
    status.add_argument("--pr", type=int)
    for command in (ingest, reconcile, reply, exception, status):
        command.add_argument("--state-dir", help="каталог хранилища (по умолчанию "
                                                 "${XDG_STATE_HOME:-~/.local/state}/hw-run/review-inbox)")
        command.add_argument("--json", action="store_true", dest="as_json", help="вывод JSON")
    return parser


def _wants_json(rest: list[str]) -> bool:
    probe = _Parser(prog="hw-run review-inbox", add_help=False)
    probe.add_argument("--json", action="store_true", dest="as_json")
    try:
        return bool(probe.parse_known_args(rest)[0].as_json)
    except UsageError:
        return False


def main(argv: list[str] | None = None) -> int:
    rest = list(sys.argv[1:]) if argv is None else list(argv)
    try:
        args = build_parser().parse_args(rest)
        if args.action == "ingest":
            return cmd_ingest(args.event, args.state_dir, args.as_json)
        if args.action == "reconcile":
            return cmd_reconcile(args.repo, args.since, args.state_dir, args.as_json)
        if args.action == "reply":
            return cmd_reply(args.repo, args.pr, args.comment, args.state, args.text_file,
                             args.sha, args.role, args.principal, args.state_dir, args.as_json)
        if args.action == "exception":
            return cmd_exception(args.repo, args.pr, args.comment, args.reason, args.owner,
                                 args.state_dir, args.as_json)
        return cmd_status(args.repo, args.pr, args.state_dir, args.as_json)
    except UsageError as exc:
        if _wants_json(rest):
            print(json.dumps({"status": "usage_error", "detail": str(exc)}, ensure_ascii=False))
        else:
            print(str(exc), file=sys.stderr)
        return 2
    except ReviewInboxError as exc:
        if _wants_json(rest):
            print(json.dumps({"status": "error", "detail": str(exc)}, ensure_ascii=False))
        else:
            print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
