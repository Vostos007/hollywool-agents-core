#!/usr/bin/env python3
"""PreToolUse: гейт вопроса владельцу и ночного утверждения плана (enh-aa3198).

Два matcher'а вешаются на один файл (шаблон templates/settings.hooks.json).

AskUserQuestion — маршрут вопроса владельцу (переработка запуска B, решение
владельца 23.11). Ночь (22:00-07:00 Europe/Paris, часы в
orchestration/night_window.py): вопрос владельцу не доходит — deny. Маркер
«Владелец:» ночью не помогает: night_deferred (отложить до утра, возьми другую
работу). Без маркера — night_advisor: спроси советника (инструмент advisor
(fable), запасной — субагент codex:codex-rescue с gpt-6.3-astra). День: allow
только для меню доски решений (board_wait) или вопроса с маркером «Владелец:»
в начале заголовка/текста (owner_marked, пропуск пишется в журнал); всё
остальное — deny с тем же советником и объяснением маркера, даже если в тексте
есть «прод», «клиент», «деньги» (список слов днём routing не решает).

ExitPlanMode — ночной план: автоутверждение убрано целиком (возврат 1 Codex,
решение координатора enh-aa3198: строки «Задача владельца:» / «Совет fable:»
агент пишет сам — хук не может подтвердить, что советника спрашивали; будет
отдельная задача). Ночь — ВСЕГДА deny «план утверждает владелец утром» +
запись plan_deferred в журнал (sha256 и длина плана; без текста плана, без
пути файла, без session_id). День — молча выйти, как раньше. Любой сбой,
битый вход или битый planFilePath ночью — тот же deny (сеть безопасности
не ослабляется), днём — молча, rc 0.

Хук моделей и сети не вызывает: советника вызывает сам агент по подсказке.
Время: сейчас по-парижски; для тестов — HW_NOW (ISO), только при
HW_HOOK_TEST=1 (night_window.hook_now). Журнал:
$HW_DECISIONS_DIR или ~/.local/state/hw-run/decisions/ГГГГ-ММ-ДД.jsonl
(0600/0700, O_APPEND). Сбой разбора входа: днём — пусто (вопрос проходит),
ночью — deny «возьми (Recommended) или первый, запиши решение» (сеть
безопасности: ночью вопрос владельцу не доходит никогда). Другой tool_name —
молча, rc 0. Живые ~/.claude настройки хук не трогает.
"""
import json
import os
import signal
import sys
from pathlib import Path

# путь строкой, без обращения к ФС (resolve/lstat) до вывода решения (возврат 8 Codex)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "orchestration"))

try:
    from night_window import is_night, hook_now  # noqa: E402
    import owner_question as oq  # noqa: E402
except Exception:  # сломанная установка: отказ безопаснее пропуска (и днём)
    reason = ("хук вопроса владельцу не загрузился — реши сам "
              "(вариант с Recommended или первый), итог одной строкой")
    response = ({"decision": "deny", "reason": reason}
                if os.environ.get("HW_HOOK_FORMAT") == "antigravity" else
                {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                        "permissionDecisionReason": reason}})
    print(json.dumps(response, ensure_ascii=False))
    sys.exit(0)

PLAN_MAX_CHARS = 200_000

_PLAN_WAIT_HINT = (
    "Ночь 22–07: план утверждает владелец утром. Не выходи из режима плана; "
    "закончи ход итогом без вопроса (что ждёт утверждения) или займись "
    "другой задачей."
)


def _deny(reason):
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}


def _print(obj):
    """Решение — сразу и целиком: ASCII-экранирование (одиночный суррогат в
    метке не ломает кодирование вывода) и flush до любой работы после решения
    (журнал не задерживает ответ; возврат 4 Codex)."""
    sys.stdout.write(json.dumps(obj, ensure_ascii=True) + "\n")
    sys.stdout.flush()


_PENDING = []
_DEFERRED_LIMIT_S = 5


def _log(build):
    """Запись журнала откладывается до конца хука: решение уже напечатано,
    сборка строки и запись идут в _flush_journal() (возвраты Codex)."""
    _PENDING.append(build)


def _write_pending():
    for build in _PENDING:
        try:
            oq.journal(build())
        except Exception:
            pass
    _PENDING.clear()


def _sync_journal():
    """Синхронная запись — только по явной паре HW_HOOK_TEST=1 и
    HW_HOOK_SYNC_JOURNAL=1 (pytest читает журнал сразу после хука)."""
    return (os.environ.get("HW_HOOK_TEST") == "1"
            and os.environ.get("HW_HOOK_SYNC_JOURNAL") == "1")


def _flush_journal():
    """Работа после решения не может задержать хук: журнал пишет отдельный
    процесс с отвязанными stdin/stdout/stderr и пределом 5 с, родитель
    завершается сразу (возврат 5 Codex: зависшее чтение базиса после flush
    приводило к таймауту хука и потере deny). Сбой fork — журнал пропущен."""
    if not _PENDING:
        return
    if _sync_journal():
        _write_pending()
        return
    try:
        sys.stdout.flush()
        pid = os.fork()
    except Exception:
        _PENDING.clear()
        return
    if pid:
        _PENDING.clear()
        return
    try:  # дочерний процесс: никаких общих каналов с Claude Code
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)
        os.setsid()
        signal.alarm(_DEFERRED_LIMIT_S)
        _write_pending()
    except BaseException:
        pass
    finally:
        os._exit(0)


def _question_entry(now, question, source):
    """Строка журнала по одному вопросу меню: весь текст (вопрос, заголовок,
    метки, выбранный вариант) — только sha256 и длина (перевод journal()),
    без session_id; reason — статичный текст по источнику (без меток, путей
    и подсказки агенту), возврат 2 Codex."""
    label, explicit = oq.recommended(question)
    text = str(question.get("question") or "")
    return {
        "time": now.isoformat(),
        "kind": "menu_question",
        "question_sha256": oq.text_sha(text),  # отпечаток полного текста, как и длина
        "question_len": len(text),
        "header": str(question.get("header") or ""),  # journal() → sha256+длина полного
        "options": [str(opt.get("label") or "")
                    for opt in (question.get("options") or []) if isinstance(opt, dict)],
        "choice": label,
        "explicit": explicit,
        "source": source,
        "reason": oq.JOURNAL_REASONS.get(source, source),
        "basis_sha": oq.basis_sha(),
    }


def handle_question(data, agy=False, codex=False):
    """PreToolUse(AskUserQuestion): маршрут вопроса владельцу."""
    now = hook_now()
    tool_input = data.get("tool_input")

    def deny(reason):
        _print({"decision": "deny", "reason": reason} if agy else _deny(reason))
    questions = None
    if isinstance(tool_input, dict):
        qs = tool_input.get("questions")
        if isinstance(qs, list) and all(isinstance(q, dict) for q in qs):
            questions = qs

    if questions is None:  # неразобранное меню: ни маркера, ни доски — deny и днём
        deny("вопрос не разобран (нет списка questions) — реши сам: вариант с "
             "(Recommended) или первый, запиши решение одной строкой в итоге")
        return 0

    result = oq.resolve(questions, now)
    if result["action"] != "deny":
        if result["source"] in ("owner_marked", "board_wait"):
            # каждый дневной пропуск к владельцу виден в журнале
            for q in questions:
                _log(lambda q=q: _question_entry(now, q, result["source"]))
        if agy:
            _print({"decision": "allow"})
        return 0

    reason = result["reason"]
    if (agy or codex) and result["source"] in ("advisor", "night_advisor"):
        fallback = "astra-pi" if agy else "agy-argon"
        reason = (f'Не спрашивай владельца. Спроси советника: hw-run task --agent {fallback} --task-mode review -- "<вопрос>". '
                  "Если советник недоступен, выбери рекомендованный вариант и запиши решение. "
                  "Вопрос владельцу днём только с маркером «Владелец:».")
    deny(reason)
    for q in questions:
        _log(lambda q=q: _question_entry(now, q, result["source"]))
    return 0


def _plan_text(data):
    """Полный текст плана из tool_input.plan или None (только для отпечатка в журнале)."""
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    plan = tool_input.get("plan")
    if isinstance(plan, str) and plan:
        return plan  # отпечаток и длина — по полному плану (возврат 8 Codex)
    # planFilePath не читается: чтение файла (FIFO, /dev/fd, медленный диск) могло
    # задержать хук; журналу хватает текста из tool_input (возврат 4 Codex)
    return None


def handle_plan(data):
    """PreToolUse(ExitPlanMode): ночью план ждёт утреннего утверждения владельца —
    всегда deny + plan_deferred в журнал; день — молча, как раньше."""
    now = hook_now()
    if not is_night(now):
        return 0  # день: окно утверждения у владельца, как раньше

    _print(_deny(_PLAN_WAIT_HINT))

    def entry():
        plan = _plan_text(data)  # путь файла не используется и не пишется
        return {"time": now.isoformat(), "kind": "plan_deferred",
                "plan_sha256": oq.text_sha(plan) if plan else "",
                "plan_len": len(plan) if plan else 0}
    _log(entry)
    return 0


_NIGHT_UNPARSED = ("ночь: вопрос не разобран — возьми вариант с (Recommended) или первый, "
                   "запиши решение одной строкой в итоге")


def _route(raw):
    """Разбор входа и маршрут; любой сбой — исключение, его ловит main()."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("вход хука — не объект")
    call = data.get("toolCall")
    if isinstance(call, dict):
        if call.get("name") == "ask_question":
            try:
                return handle_question({"tool_input": call.get("args")}, agy=True)
            except Exception:
                _print({"decision": "deny", "reason": _NIGHT_UNPARSED})
                return 0
        _print({"decision": "allow"})
        return 0
    tool_name = data.get("tool_name")
    if not isinstance(tool_name, str):
        raise ValueError("tool_name — не строка")
    if tool_name == "ExitPlanMode":
        return handle_plan(data)
    if tool_name == "AskUserQuestion":
        return handle_question(data)
    if tool_name in ("request_user_input", "ask_question"):
        return handle_question(data, codex=True)
    return 0  # чужой инструмент: matcher сюда его не шлёт, решение не наше


def _night_now():
    """Ночь ли сейчас; сбой часов считается ночью (отказ безопаснее пропуска)."""
    try:
        return is_night(hook_now())
    except Exception:
        return True


def main():
    """Любой сбой (битый/глубоко вложенный JSON, неверные типы, исключение в
    обработчике): днём молча (владелец на месте), ночью — deny; до владельца
    ночью не доходит ничего (возвраты Codex 3–4)."""
    raw = ""
    try:
        raw = sys.stdin.read()
        return _route(raw)
    except Exception:
        if os.environ.get("HW_HOOK_FORMAT") == "antigravity":
            _print({"decision": "deny", "reason": _NIGHT_UNPARSED})
        elif _night_now():
            plan = '"ExitPlanMode"' in raw[:4096]
            _print(_deny(_PLAN_WAIT_HINT if plan else _NIGHT_UNPARSED))
        return 0
    finally:
        try:  # работа после решения не меняет исход и не роняет хук
            _flush_journal()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
