# Механика расхода токенов (волна tokens-*-1010)

Четыре механики наряда tokens-agents-1010 (план humaniser-majestic-pearl:
М3, М7, М8; решение владельца 10.10). Живые `~/.claude/settings.json` эта
полоса не трогает — подключение после «да» координатора, фрагмент в
`.agent/artifacts/tokens-agents-1010/`.

## 1. Дедупликация тела скилла — `orchestration/jev/skill_route_hook.py`

Исход (a) (тело SKILL.md, потолок `BODY_MAX_CHARS=12000`) вставляется один
раз на контекст. Ключ: сессия + `agent_id` + поколение контекста (размер и
mtime транскрипта — сжатие меняет поколение, находка снова видна). Кэш —
хэши в `$HW_STATE_HOME/<проект>/skill_route_dedup/`, неблокирующий flock.
Нет identity, битый кэш, занятый замок, недоступный каталог — прежнее
поведение (вставить). Тело строкой-советом не заменяется.

## 2. Маркер роли — `bin/hw-coordinator`

Лаунчер координатора ставит `HW_ROLE=coordinator` и `HW_SESSION_ID` (маркер
сессии для журнала замера). Другие панели маркеров не получают.

## 3. Бюджет координатора — `hooks/coordinator_budget.py`

PreToolUse: считаются Read/Bash/Grep/Edit/WebFetch только при
`HW_ROLE=coordinator` без `agent_id`; 4-й и далее за ход — deny с подсказкой
«check / git-ops / researcher». Agent, SendMessage,
AskUserQuestion и правка плана (путь с `.claude/plans`) не считаются. Ход
сбрасывает UserPromptSubmit. Счётчик — `~/.local/state/hollywool-agents/budget/
<session>.json` под flock; сбой счётчика ход не блокирует.

## 4. Гейт моделей субагентов — `hooks/subagent_model_gate.py` + `orchestration/model_grant.py`

PreToolUse(Agent): эффективная модель opus/fable (алиасы, полные ID
`claude-opus-*`, `inherit` от родителя-opus) отклоняется. Разбор без модели —
frontmatter агента (проект → дом → плагины), встроенные general-purpose
(`CLAUDE_CODE_SUBAGENT_MODEL`, без неё — запасное значение кода sonnet),
Explore/Plan (haiku). Неизвестный агент —
отказ. Исключения владельца 10.10 (`cat-skeptic`, `code-coroner` на opus) сняты
07.12.2026 вместе с выводом агентов из канона.
Допуск — подписанный файл в `~/.local/state/hollywool-agents/model-grants/`
(0600, пишет только `model_grant.py issue`), расходуется атомарно (flock +
`os.replace` в `consumed/`), ровно один раз, аудит в `grants.log`. Переменной
окружения-разрешения нет. Граница честно: на однопользовательском хосте
файловые права и подпись дают защиту от правки конфигурации агентом и
подделки допуска, но не от чтения ключа тем же пользователем; усиление
(каталог root:группа) — отдельное решение владельца.

## 5. Журнал замера — `hooks/subagent_size_journal.py`

PostToolUse(Agent): ответ субагента больше ~2 КБ или 10 строк — строка
`{ts, agent, agent_id, bytes, lines, session}` в
`~/.local/state/hollywool-agents/measure/subagent_sizes.jsonl`. Не блокирует,
в контекст не пишет, сбой записи ход не ломает.

## 6. Сначала раздать, потом сжиматься — `hooks/compact_after_dispatch.py`

Автосжатие контекста иногда срабатывает до того, как оркестратор раздал
поставленную работу; сводка теряет детали задачи. PreCompact: авто-сжатие
(trigger=auto) главной сессии откладывается, пока в текущем ходе есть
поставленная, но не розданная работа. По хвосту транскрипта (до 8 МБ) ищется
последний ход (настоящее сообщение человека; после compact_boundary ход
считается заново). «Идут исполнители» — фоновый Agent без уведомления о
завершении — сжатие разрешается; «раздача в ходе» — Agent/SendMessage/
Workflow или Bash с `hw-run task` — разрешается и сбрасывает цикл. Иначе —
до трёх отсрочек за цикл; при заполненности под потолком (autoCompactWindow
+ 200000, не больше 850000) или без usage — разрешается сразу. Ручное
сжатие, субагенты и порог autoCompactWindow не меняются.

PostToolUse: после раздачи сбрасывает цикл; после отложенного сжатия один
раз напоминает модели через additionalContext.

Состояние — `~/.local/state/hollywool-agents/compact/<session>.json`
(0700/0600, O_NOFOLLOW, flock, атомарная запись). Fail-open: любой сбой
хука — пустой вывод, rc 0, сжатие не блокируется. Содержимое транскрипта
наружу не выходит. Установка `python3 install/register_hook.py` (записи
PreCompact и PostToolUse), откат — `--restore`.

## Подключение (после «да», отдельным шагом координатора)

Зарегистрировать три хука в `~/.claude/settings.json` (фрагмент и `before/`
снимок — в артефактах полосы), заменить точку запуска панели координатора на
`bin/hw-coordinator`, установленную копию обновить в main-tools.
