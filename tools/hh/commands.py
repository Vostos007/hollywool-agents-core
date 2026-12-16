"""Service commands: help/помощь, status/статус, ping - never reach the model."""
from __future__ import annotations

import re

MENTION_RE = re.compile(r"<@[A-Z0-9]+>")


def strip_mention(text: str) -> str:
    """Remove a leading bot mention so "…<@UBOT> help" is a bare command."""
    return MENTION_RE.sub(" ", text).strip()


SERVICE_WORDS = {"help": "help", "помощь": "help", "status": "status", "статус": "status", "ping": "ping"}

WORK_CONTROL_WORDS = {"ходы стоп": "stop", "ходы пуск": "start"}

WORK_RUNS_STOP_REPLY = (
    "Рабочие ходы остановлены. Уже идущий ход доработает, "
    "но публиковать результат не будет до команды „ходы пуск“. "
    "Уже открытый PR и сообщение о нём не отменяются."
)
WORK_RUNS_START_REPLY = "Рабочие ходы включены."

# Slice 4: «ход заново <id>» — the manual resumption of one terminal item.
# 18 digits max: every 18-digit id fits SQLite INTEGER (max 2**63 - 1), while
# some 19-digit ids overflow it; fullmatch keeps longer numbers a non-command
# instead of a truncated retry id.
WORK_RETRY_RE = re.compile(r"ход заново ([1-9][0-9]{0,17})")
WORK_RETRY_OK_REPLY = "Элемент #{id} снова в очереди: попытки и сборка сброшены."
WORK_RETRY_MISSING_REPLY = "Элемент #{id} не найден."
WORK_RETRY_STATE_REPLY = (
    "Элемент #{id} нельзя запустить заново: он не в состоянии "
    "no-change, cancelled, failed или refused."
)
WORK_RETRY_PR_REPLY = (
    "У элемента #{id} есть PR — ветка уже опубликована, перезапуск не нужен."
)
WORK_RETRY_GH_REPLY = "Не удалось проверить PR элемента #{id} (GitHub). Попробуйте позже."


def _bare_command(text: str) -> str:
    return strip_mention(text).casefold().strip(" !?.,").replace("ё", "е")


def match_service(text: str) -> str | None:
    """A service command is the whole message, not a keyword inside a sentence."""
    return SERVICE_WORDS.get(_bare_command(text))


def match_work_control(text: str) -> str | None:
    """Authorized DM control: «ходы стоп» / «ходы пуск» (whole message only)."""
    return WORK_CONTROL_WORDS.get(_bare_command(text))


def match_work_retry(text: str) -> int | None:
    """Authorized DM control: «ход заново <id>» (whole message only).

    Same parsing discipline as match_work_control: the command IS the
    message (after mention stripping, case folding and punctuation trim)."""
    match = WORK_RETRY_RE.fullmatch(_bare_command(text))
    return int(match[1]) if match else None


def work_control_reply(kind: str) -> str:
    if kind == "stop":
        return WORK_RUNS_STOP_REPLY
    return WORK_RUNS_START_REPLY


def service_reply(kind: str, *, session: str, queue: int, failed: int = 0,
                  work_runs_stopped: bool | None = None) -> str:
    if kind == "ping":
        return "pong"
    if kind == "help":
        return (
            "Я H_H. Отвечаю, когда мне пишут в личку или упоминают @H_H.\n"
            "Умею: принять задачу на реализацию (авторы задач) или вопрос/отчёт по проекту.\n"
            "Команды без модели: help (помощь), status (статус), ping."
        )
    # status
    state = {
        "open": "открыта",
        "closed": "закрыта",
        "none": "сегодня не открывалась",
    }[session]
    text = f"Сессия на сегодня: {state}. В очереди: {queue}."
    if failed:
        # Requests dropped after their attempts ran out: the count only,
        # never an event id, a user id or any message text.
        text += f" Неудачных запросов: {failed}."
    if work_runs_stopped is not None:
        runs = "остановлены" if work_runs_stopped else "включены"
        text += f" Рабочие ходы: {runs}."
    return text
