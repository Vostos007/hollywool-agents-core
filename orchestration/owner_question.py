"""Вопрос владельцу: маркер, доска, советник, журнал (наряд enh-aa3198).

Чистая логика без сети и без вызовов моделей: resolve() возвращает действие
и готовую подсказку агенту, journal() дописывает строку в JSONL, journal_path()
даёт путь для подсказок. Хук hooks/owner_question_gate.py зовёт их из
PreToolUse(AskUserQuestion) и PreToolUse(ExitPlanMode); сам хук модель не вызывает —
советника (fable) агент вызывает встроенным инструментом advisor, запасной
путь — субагент codex:codex-rescue с gpt-6.3-astra (решение владельца 23.11).

Маршрут вопроса (переработка запуска B, решение владельца 23.11 «минимально
меня спрашивать… прошёл прожарку — дальше система сама»): днём вопрос идёт
владельцу только если это меню ожидания доски решений (board_wait) или
заголовок/текст вопроса начинается с маркера «Владелец:» (owner_marked,
каждый пропуск с маркером пишется в журнал). Всё остальное — deny с
советником, даже если в тексте есть «прод», «клиент», «деньги»: список слов
днём routing не решает. Ночью маркер не помогает: вопрос с маркером —
night_deferred (отложить до утра, возьми другую работу), без маркера —
night_advisor (советник, запасной — рекомендованный).

Журнал (возврат 2 Codex, одно правило для всех записей): сырого текста
вопросов/планов нет — только sha256 и длина (text_sha(), *_len); заголовок
меню (header), метки опций (options) и выбранный вариант (choice) journal()
сам переводит в sha256 и длину (ключи *_sha256/*_len/*_count); session_id и
пути не пишутся (лишние ключи записи journal() сбрасывает). Каталог журнала —
не симлинк и наш (uid совпадает), иначе запись не идёт; если каталог наш,
но режим шире 0700 — сужается до 0700; файл открывается с O_NOFOLLOW;
сбой записи — None, не исключение.

- recommended(вопрос) — метка с «(Recommended)»/«(Рекомендуется)», иначе первая;
- has_owner_marker(текст) / owner_marked(вопрос) — маркер «Владелец:»;
- resolve(вопросы, now) — action allow|deny, source, готовый текст подсказки;
- text_sha(текст) — sha256 для журнала;
- journal(запись) — дописать строку JSONL, вернув путь или None;
- load_basis() — базис владельца: $HW_OWNER_BASIS или файл в TruthSource;
  нет файла — пустая строка, не ошибка; в журнал идёт только sha256 (12 знаков).

Ночное автоутверждение плана (У1/У2/У3 и проверка живых тем) убрано
в возврате 1 Codex — ExitPlanMode ночью всегда deny (hooks/owner_question_gate.py).
"""
import os
import re
import stat
from datetime import datetime
from hashlib import sha256
from json import dumps
from os import environ, open as os_open, close as os_close, write as os_write, fchmod, O_APPEND, O_CREAT, O_WRONLY
from pathlib import Path

from night_window import TZ, is_night

BASIS_MAX_CHARS = 8000
QUESTION_MAX_CHARS = 300

_DEFER_HINT = (
    "Ночь 22–07: вопрос владельцу не пишем — вопрос с маркером «Владелец:» и меню "
    "доски решений ночью не спрашиваются. Не спрашивай: отложи этот шаг до утра "
    "(запиши в итог/очередь, что ждёт решения), продолжай другую работу. "
    "Решение записано в журнал {journal}."
)
_ADVISOR_HINT = (
    "Не спрашивай владельца. Спроси советника: {advisor} с этим вопросом, вариантами "
    "и базисом владельца ({basis}); advisor недоступен — субагент codex:codex-rescue "
    "с `--fresh --model gpt-6.3-astra`, только чтение, вопрос + варианты; следуй "
    "совету, даже если он отличается от рекомендованного; оба недоступны — бери "
    "«{rec}». Запиши выбор одной строкой в итоге. Решение записано в журнал {journal}."
)
_MARKER_NOTE = (
    "Вопрос владельцу днём проходит только с маркером `Владелец:` в начале "
    "заголовка или текста вопроса (ночью маркер не помогает — вопрос откладывается "
    "до утра). Ставь `Владелец:`, только если советник сказал, что это за рамками "
    "разрешённого на прожарке: новые траты денег, новые доступы/ключи, необратимое "
    "действие на проде или с данными клиентов, работа шире согласованной. Тема денег "
    "или прода сама по себе — не повод: если владелец уже отвечал на это (прожарка, "
    "базис, его сообщения, gbrain, журнал решений) — следуй его ответу и не спрашивай. "
    "Остальное решай сам по совету."
)

_OWNER_MARKER_RE = re.compile(r"^\s*[*_#>\-\s]*владелец[*_]*\s*:", re.IGNORECASE)


def recommended(question):
    """(метка, явная ли): метка с «(Recommended)»/«(Рекомендуется)», иначе первая."""
    labels = [str(o.get("label") or "") for o in (question.get("options") or [])
              if isinstance(o, dict)]
    if not labels:
        return "", False
    for label in labels:
        low = label.lower()
        if "(recommended)" in low or "(рекомендуется)" in low:
            return label, True
    return labels[0], False


def has_owner_marker(text):
    """Текст начинается с маркера «Владелец:» (регистр и лёгкий markdown не важны)."""
    return bool(_OWNER_MARKER_RE.match(str(text or "").lstrip()))


def owner_marked(question):
    """Маркер «Владелец:» в начале заголовка или текста вопроса."""
    return (has_owner_marker(question.get("header"))
            or has_owner_marker(question.get("question")))


def _plain_label(label):
    """Метка варианта без пометки рекомендации, без регистра и крайних пробелов."""
    text = str(label or "").strip().lower()
    return re.sub(r"\s*\((recommended|рекомендуется)\)\s*$", "", text).strip()


_BOARD_LABELS = {"ответил на доске", "отвечу позже"}


def is_board_question(question):
    """Вопрос ожидания доски решений (decision-boards.md): варианты ровно
    «Ответил на доске» и «Отвечу позже» (точное совпадение меток, без подстрок
    в заголовке — «Keyboard» вопросом доски не делает)."""
    options = question.get("options") if isinstance(question, dict) else None
    if not isinstance(options, list) or len(options) != len(_BOARD_LABELS):
        return False
    if not all(isinstance(opt, dict) for opt in options):
        return False
    # ровно две опции и ровно эти метки: без дублей и третьих вариантов
    return sorted(_plain_label(opt.get("label")) for opt in options) == sorted(_BOARD_LABELS)


def is_board_menu(questions):
    """Меню доски: непустое и КАЖДЫЙ вопрос в нём — вопрос доски."""
    return bool(questions) and all(is_board_question(q) for q in questions)


def basis_path():
    """Файл базиса владельца: $HW_OWNER_BASIS или путь в TruthSource."""
    env = environ.get("HW_OWNER_BASIS")
    if env:
        return Path(env)
    return Path.home() / ".truthsource" / "repository" / "policies" / "common" / "docs" / "owner-basis.md"


def load_basis():
    """Текст базиса (до 8000 знаков); нет файла или нечитаем — пустая строка."""
    try:
        text = basis_path().read_text(encoding="utf-8")
    except (OSError, ValueError):
        return ""
    return text[:BASIS_MAX_CHARS]


def basis_sha():
    """Первые 12 знаков sha256 базиса: в журнал идёт отпечаток, не текст."""
    return sha256(load_basis().encode("utf-8")).hexdigest()[:12]


def text_sha(text):
    """sha256 текста: в журнал идёт отпечаток и длина, не сам текст."""
    return sha256(str(text or "").encode("utf-8")).hexdigest()


def journal_dir():
    return Path(environ.get("HW_DECISIONS_DIR")
                or str(Path.home() / ".local" / "state" / "hw-run" / "decisions"))


def journal_path(now):
    """JSONL одного дня (Paris): каталог из $HW_DECISIONS_DIR или state-дом."""
    day = now.astimezone(TZ) if now.tzinfo is not None else now
    return journal_dir() / f"{day.date().isoformat()}.jsonl"


_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


def _open_dir_nofollow(path):
    """Открывает каталог пошагово от корня (openat), не следуя симлинкам ни в
    одном компоненте пути (возврат Codex: симлинк в родителе); недостающие
    компоненты создаются с режимом 0700. Возвращает fd каталога; симлинк или
    не каталог в пути — OSError (ELOOP/ENOTDIR)."""
    parts = Path(os.path.abspath(path)).parts
    fd = os_open(parts[0], os.O_RDONLY | _O_DIRECTORY)
    try:
        for name in parts[1:]:
            flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
            try:
                nfd = os_open(name, flags, dir_fd=fd)
            except FileNotFoundError:
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                nfd = os_open(name, flags, dir_fd=fd)
            os_close(fd)
            fd = nfd
        return fd
    except BaseException:
        os_close(fd)
        raise

# Ключи, которые в журнал не попадают никогда: идентификаторы, пути и сырой
# текст вопросов/планов (правило одно для всех записей — sha256 и длина).
_JOURNAL_DROP_KEYS = ("session_id", "session", "plan_file", "plan",
                      "question", "paragraph", "transcript", "transcript_path")

# Текстовые поля записи меню (заголовок, метки, выбранный вариант) journal()
# сам переводит в sha256 и длину: правило одно для всех записей, место одно —
# точка входа в журнал (возврат 2 Codex).
_JOURNAL_TEXT_KEYS = ("header", "options", "choice")

# Статичный reason по источнику для записей меню_question: подсказка агенту
# (с метками и путями) в журнал не пишется — только этот текст.
JOURNAL_REASONS = {
    "owner_marked": "день: вопрос с маркером «Владелец:» прошёл к владельцу",
    "board_wait": "меню доски решений — это уже вопрос владельцу",
    "night_deferred": "ночь: вопрос с маркером/меню доски отложен до утра",
    "night_advisor": "ночь: вопрос без маркера — советник, владелец не спрашивается",
    "advisor": "день без маркера «Владелец:»: вопрос владельцу не идёт",
}


def _journal_unsafe(entry):
    """Дописывает запись одной строкой (O_APPEND); каталог 0700, файл 0600.

    Правило для всех записей: сырого текста вопросов/планов нет — sha256 и
    длина (text_sha(), *_len); заголовок меню, метки опций и выбранный
    вариант (ключи _JOURNAL_TEXT_KEYS) journal() переводит в sha256 и длину
    сам; session_id и пути не пишутся — ключи из _JOURNAL_DROP_KEYS
    сбрасываются; reason у вызывающих — статичный текст (JOURNAL_REASONS).
    Каталог — не симлинк и наш (uid совпадает), иначе запись не идёт; каталог
    наш, но режим шире 0700 — chmod 0700; файл — с O_NOFOLLOW. Сбой записи
    (включая битое время и ValueError разбора) — None, не исключение.
    """
    clean = {k: v for k, v in entry.items() if k not in _JOURNAL_DROP_KEYS}
    for key in _JOURNAL_TEXT_KEYS:
        if key not in clean:
            continue
        value = clean.pop(key)
        if isinstance(value, str):
            text = value
        elif isinstance(value, (list, tuple)):
            text = "\n".join(str(v) for v in value)
        else:
            text = str(value)
        clean[key + "_sha256"] = text_sha(text)
        clean[key + "_len"] = len(text)
        if isinstance(value, (list, tuple)):
            clean[key + "_count"] = len(value)
    try:
        now = datetime.fromisoformat(str(clean.get("time") or ""))
        path = journal_path(now)
        line = dumps(clean, ensure_ascii=False) + "\n"
        dir_fd = _open_dir_nofollow(path.parent)
        try:
            st = os.fstat(dir_fd)
            if st.st_uid != os.getuid():
                return None
            if stat.S_IMODE(st.st_mode) != 0o700:  # ровно 0700 (возвраты Codex)
                fchmod(dir_fd, 0o700)
            fd = os_open(path.name, O_WRONLY | O_CREAT | O_APPEND | _O_NOFOLLOW, 0o600,
                         dir_fd=dir_fd)
            try:
                fchmod(fd, 0o600)
                os_write(fd, line.encode("utf-8"))
            finally:
                os_close(fd)
        finally:
            os_close(dir_fd)
        return path
    except (OSError, ValueError):
        return None


def decide(questions, night):
    """Ядро решения — чистая функция: только маркер «Владелец:» и доска.
    Без путей, env, файлов и часов. Возвращает (action, source).

    Граница договора: до decide() — разбор входа и часы (сбой днём —
    пропуск, ночью — deny); после decide() исход не меняет ничто
    (подсказки, базис, журнал собираются отдельно и с запасным текстом)."""
    ok = [owner_marked(q) or is_board_question(q) for q in questions]
    if night:
        return "deny", ("night_deferred" if any(ok) else "night_advisor")
    # пропуск днём — только если КАЖДЫЙ вопрос меню сам допустим:
    # один вопрос с маркером не проводит к владельцу соседние без маркера
    if questions and all(ok):
        return "allow", ("board_wait" if is_board_menu(questions) else "owner_marked")
    return "deny", "advisor"


def _safe(fn, default):
    """Вспомогательное значение подсказки: любой сбой — запасной текст."""
    try:
        return fn()
    except Exception:
        return default


_ALLOW_REASONS = {
    "board_wait": "меню доски решений — это уже вопрос владельцу",
    "owner_marked": "вопрос владельцу: маркер «Владелец:» в заголовке/тексте",
}


def _journal_hint(now):
    """Путь журнала для подсказки — только строкой, без Path.home()/getpwuid:
    до вывода решения хук не делает ничего, что может зависнуть (возврат 6 Codex)."""
    day = now.date().isoformat()
    base = environ.get("HW_DECISIONS_DIR") or "~/.local/state/hw-run/decisions"
    return f"{base}/{day}.jsonl"


def _basis_hint():
    """Путь базиса для подсказки — только строкой (без обращения к системе)."""
    return (environ.get("HW_OWNER_BASIS")
            or "~/.truthsource/repository/policies/common/docs/owner-basis.md")


def resolve(questions, now, advisor=None):
    """Действие по меню вопроса: allow (вопрос идёт владельцу) или deny
    (подсказка агенту). Моделей и сети не вызывает; advisor — метка для
    подсказки в тестах, в хуке всегда None.

    Сначала decide() (ядро), потом подсказки под _safe(): путь журнала,
    базис, рекомендованная метка не могут изменить действие. Ни файлов, ни
    Path.home()/getpwuid до вывода решения — только строки из env.
    """
    action, source = decide(questions, is_night(now))
    path = _safe(lambda: _journal_hint(now), "журнал решений hw-run")
    labels = _safe(lambda: {str(q.get("question") or ""): recommended(q)[0]
                            for q in questions}, {})
    if action == "allow":
        return {"action": "allow", "recommended": labels, "source": source,
                "reason": _ALLOW_REASONS[source]}
    if source == "night_deferred":
        reason = _safe(lambda: _DEFER_HINT.format(journal=path),
                       "ночь 22–07: вопрос владельцу ждёт утра — займись другой задачей")
        return {"action": "deny", "recommended": labels, "source": source, "reason": reason}
    who = "инструмент advisor (fable)" if advisor is None else f"советник {advisor}"
    rec = _safe(lambda: recommended(questions[0])[0] if questions else "", "")
    reason = _safe(lambda: _ADVISOR_HINT.format(advisor=who, basis=_basis_hint(), rec=rec,
                                                journal=path) + " " + _MARKER_NOTE,
                   "реши сам: спроси советника (advisor), при сомнении возьми "
                   "вариант с (Recommended); владельцу — только с маркером «Владелец:»")
    return {"action": "deny", "recommended": labels,
            "source": "night_advisor" if source == "night_advisor" else "advisor",
            "reason": reason}


def journal(entry):
    """Журнал никогда не роняет хук: любой сбой записи — None (решение хука
    печатается независимо от журнала; возврат 3 Codex, enh-aa3198)."""
    try:
        return _journal_unsafe(entry)
    except Exception:
        return None
