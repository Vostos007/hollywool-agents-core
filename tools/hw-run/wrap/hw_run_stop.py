#!/usr/bin/env python3
"""Хук SubagentStop плагина hw-run: наблюдатель hw-run-job не бросает ожидание до конца задания (fd6316).

Событие Claude Code приходит на stdin (agent_type, agent_transcript_path,
stop_hook_active, last_assistant_message). Своё задание субагента хук находит в
транскрипте JSONL: job_id из результата вызова `hw_run_view.py start` с кодом 0
и без is_error (результат с ошибкой — обрыв, не квитанция) — квитанция
просмотрщика печатает только {"job_id": …}, поля статуса у неё нет;
отказ запуска (коды 2 и 3: занятая папка, лимит, неоднозначная привязка) всегда
содержит поле отказа (`error`, `reason` или `status: refused`), чужой job_id в
отказе своего задания не создаёт. Состояние спрашивает ядро через run_hw (мотор
hw_run_view, тот же путь, что cmd_status). Пока задание не в терминальном
состоянии и бюджет ожидания не исчерпан (--timeout из аргументов start до
разделителя `--` + 600 с; без --timeout — 4200 с; числа — job_wait_budget_s
мотора, те же, что в hw-run-job.md), остановка блокируется с подсказкой вызвать
wait снова. После бюджета остановка разрешается только с честной первой строкой
pending-отчёта с job_id задания («задание не завершено: <job> …», как печатает
pending); блок после бюджета ставится один раз по признаку в файле состояния,
повторный приход хука остановку разрешает — иначе нечестный отчёт зацикливает.
Статус недоступен — остановка разрешена сразу.
Пустой вывод и код 0 — разрешить остановку; любая ошибка разбора входа — разрешить:
хук не должен ломать чужих субагентов.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run_view as view  # noqa: E402 — модуль-сосед: run_hw, TERMINAL_STATES, _TrustedMetadata

AGENT_SUFFIX = "hw-run-job"
# вызов входа плагина с подкомандой start (wait/result/record/start в других командах — нет)
START_RE = re.compile(r"hw_run_view\.py[\"']?\s+start\b")
JOB_TOKEN_RE = re.compile(r"job-[0-9]{8}T[0-9]{6}-[0-9a-f]{6}")
# отказ запуска (коды 2 и 3) просмотрщик печатает всегда с полем отказа: «error»
# (занятая папка, неоднозначная привязка, отказ scope), «reason» (нет квитанции
# ядра) или «status: refused» (лимит); квитанция успеха — только {"job_id": …},
# код 0. По этим полям отказ с чужим job_id своим заданием не считается
REFUSAL_RE = re.compile(r'"(?:error|reason)"\s*:|"status"\s*:\s*"refused"')
STATUS_TIMEOUT_S = 20  # тот же порядок, что у остальных вызовов ядра из хука
TRANSCRIPT_LIMIT = 64 * 1024 * 1024
NOT_DONE_PREFIX = view.NOT_DONE_PREFIX


def _block(reason: str) -> dict:
    """Причина блока собирается из проверенных полей (формат job_id, шаблоны),
    печатается без фильтра длинных строк: команда с ${CLAUDE_PLUGIN_ROOT} длиннее
    порога _LONG_RUN и должна дойти до наблюдателя как есть."""
    return {"decision": "block", "reason": view._TrustedMetadata(reason)}


def _content_list(obj: dict) -> list:
    message = obj.get("message")
    if isinstance(message, dict) and isinstance(message.get("content"), list):
        return message["content"]
    return []


def _item_text(item: dict) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part["text"] for part in content
                         if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


def _result_text(obj: dict, item: dict) -> str:
    text = _item_text(item)
    if text:
        return text
    extra = obj.get("toolUseResult")  # старый формат: результат рядом с tool_result
    if isinstance(extra, str):
        return extra
    if isinstance(extra, dict) and isinstance(extra.get("stdout"), str):
        return extra["stdout"]
    return ""


def _line_time(obj: dict) -> float | None:
    """Время строки транскрипта (timestamp ISO с зоной) в секундах epoch."""
    value = obj.get("timestamp")
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.timestamp()


def _read_transcript(path: object) -> str:
    if not isinstance(path, str) or not path:
        return ""
    try:
        with Path(path).open("rb") as stream:
            data = stream.read(TRANSCRIPT_LIMIT + 1)
        if len(data) > TRANSCRIPT_LIMIT:
            return ""
    except OSError:
        return ""
    return data.decode("utf-8", errors="replace")


def _iter_objects(text: str):
    """Разобрать весь JSONL до поиска: оборванный транскрипт ненадёжен."""
    try:
        # только "\n": splitlines() режет и по U+2028/U+2029 внутри JSON-строки
        objects = [json.loads(line) for line in text.split("\n") if line.strip()]
    except (ValueError, RecursionError):
        return
    yield from (obj for obj in objects if isinstance(obj, dict))


def find_own_job(text: str) -> tuple[str | None, float | None, str | None]:
    """Первый успешный start в транскрипте: (job_id, время первого start, его аргументы).
    Отказ запуска с чужим job_id своим заданием не считается, как и результат с
    is_error (обрыв вызова); вызовов start успешных у наблюдателя не больше одного
    (повтор после отказа инструкция запрещает)."""
    pending_ids: dict[str, str] = {}
    first_start_time: float | None = None
    for obj in _iter_objects(text):
        kind = obj.get("type")
        if kind == "assistant":
            for item in _content_list(obj):
                if not isinstance(item, dict) or item.get("type") != "tool_use":
                    continue
                command = item.get("input")
                command = command.get("command") if isinstance(command, dict) else None
                if not isinstance(command, str) or START_RE.search(command) is None:
                    continue
                if first_start_time is None:
                    first_start_time = _line_time(obj)
                tool_id = item.get("id")
                if isinstance(tool_id, str):
                    pending_ids[tool_id] = command
        elif kind == "user":
            for item in _content_list(obj):
                if not isinstance(item, dict) or item.get("type") != "tool_result":
                    continue
                tool_id = item.get("tool_use_id")
                if not isinstance(tool_id, str) or tool_id not in pending_ids:
                    continue
                if item.get("is_error"):
                    continue  # ошибка вызова («Bash interrupted…») — не квитанция успеха
                out = _result_text(obj, item)
                if REFUSAL_RE.search(out) is not None:
                    continue  # отказ запуска: чужой job_id своим не считается
                match = JOB_TOKEN_RE.search(out)
                if match is not None:
                    return match.group(0), first_start_time, pending_ids[tool_id]
    return None, first_start_time, None


def _start_task_args(command: str) -> list[str]:
    """Токены после первого `task` в команде start: строка heredoc stdin или
    однострочный вызов; флаги самого просмотрщика (--label, --stdin, <<heredoc)
    остаются до task и разбор ядра пропускает как неизвестные."""
    for line in command.split("\n"):  # как bash: U+2028 в кавычках не конец строки
        argv_parts = view._split_args_line(line, "start")
        if len(argv_parts) == 1 and argv_parts[0].startswith("task "):
            argv_parts = view._split_args_line(argv_parts[0], "start")
        elif START_RE.search(line) is not None and "task" not in argv_parts and "--" in argv_parts:
            rest = argv_parts[argv_parts.index("--") + 1:]
            if len(rest) == 1:
                argv_parts = view._split_args_line(rest[0], "start")
        if "task" in argv_parts:
            return argv_parts[argv_parts.index("task") + 1:]
    return []


def _start_timeout(command: str) -> float | None:
    """--timeout из аргументов start: разбор тот же, что у просмотрщика
    (_parse_task_args на токенах после task), поэтому --timeout=N и --timeout N
    равнозначны, повтор флага — последний, а --timeout в тексте задания после
    разделителя `--` бюджет не меняет."""
    try:
        parsed = view._parse_task_args(_start_task_args(command))
    except Exception:  # noqa: BLE001 — битая строка аргументов: бюджет по умолчанию
        return None
    value = parsed.timeout
    if not isinstance(value, str):
        return None
    try:
        timeout = float(value)
    except ValueError:
        return None
    return timeout if timeout >= 0 else None


def _first_line(message: object) -> str:
    if not isinstance(message, str) or not message.strip():
        return ""
    return message.splitlines()[0].strip()


def _require_pending(job: str) -> bool:
    """Сохранить однократное требование; при ошибке не блокировать остановку."""
    if JOB_TOKEN_RE.fullmatch(job) is None:
        return False
    try:
        root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
        directory = root / "hw-run" / "stop-hook"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / (job + ".json")
        try:
            with path.open(encoding="utf-8") as stream:
                json.load(stream)
            return False
        except FileNotFoundError:
            pass
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".pending-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"pending_required": True}, stream)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return True
    except Exception:  # noqa: BLE001 — любая ошибка состояния: fail-open
        return False


def decide(payload: dict, *, now: float | None = None) -> dict | None:
    """Решение хука: None — разрешить остановку, иначе блок с причиной."""
    agent_type = payload.get("agent_type")
    if not isinstance(agent_type, str) or not agent_type.endswith(AGENT_SUFFIX):
        return None  # чужой субагент: хук его не касается
    job, fallback_time, start_command = find_own_job(_read_transcript(
        payload.get("agent_transcript_path")))
    if job is None:
        return None  # своего задания нет (отказ до запуска) — остановка законна
    first_line = _first_line(payload.get("last_assistant_message"))
    status, rc = view.run_hw(["status", job], timeout_s=STATUS_TIMEOUT_S)
    state = status.get("state") if isinstance(status, dict) else None
    pending_report = first_line.startswith(f"{NOT_DONE_PREFIX} {job},")
    if rc != 0 or not isinstance(state, str):
        return None  # при ошибке статуса не задерживать остановку
    if state in view.TERMINAL_STATES:
        return None  # задание кончилось — остановка свободна
    started_at = status.get("started_at")
    if isinstance(started_at, bool) or not isinstance(started_at, (int, float)) or started_at <= 0:
        started_at = fallback_time  # время первого start в транскрипте
    budget = view.job_wait_budget_s(_start_timeout(start_command or ""))
    in_budget = (started_at is None
                 or (time.time() if now is None else now) - float(started_at) < budget)
    if in_budget:
        return _block(f"задание {job} ещё идёт (state {state}): это не конец — вызови wait "
                      f"снова: python3 \"${{CLAUDE_PLUGIN_ROOT}}/scripts/hw_run_view.py\" "
                      f"wait {job} --max-seconds 100")
    if pending_report or not _require_pending(job):
        return None  # после бюджета повторный блок не ставится; ошибка состояния — fail-open
    return _block(f"задание {job} ещё идёт (state {state}), бюджет ожидания исчерпан: вызови "
                  f"pending {job} и верни его вывод; первая строка отчёта — "
                  f"«{NOT_DONE_PREFIX} {job}, состояние {state} …»")


def main(argv: list[str] | None = None) -> int:
    """Вход хука: любой сбой разбора или печати — разрешить (пустой вывод, код 0)."""
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        decision = decide(payload) if isinstance(payload, dict) else None
    except Exception:  # noqa: BLE001 — хук не должен ломать чужих субагентов
        return 0
    if decision is not None:
        try:
            # ensure_ascii: строгий ASCII-stdout не роняет печать, кириллица уходит экранированной
            print(json.dumps(view.redact_any(decision), ensure_ascii=True))
            sys.stdout.flush()
        except Exception:  # noqa: BLE001 — любой сбой печати: rc 0 без вывода
            try:
                # сброс fd в devnull: финальный flush интерпретатора не даёт код 120
                target = sys.stdout.fileno()
                fd = os.open(os.devnull, os.O_WRONLY)
                if fd != target:
                    os.dup2(fd, target)
                os.close(fd)
            except (OSError, ValueError):
                pass
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
