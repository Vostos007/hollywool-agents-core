# hw-board

Локальная доска показывает активность и закрепление сущностей.
Она не назначает задачи, не заменяет Orca Task/Dispatch/Run и не разрешает запуск.
Исходный ID хранится в id, ссылка на задачу в task, время наблюдения в heartbeat.
owner обозначает запустившего. В claim параметр owner обозначает id записи держателя.

## Использование

Из этого чекаута:

```sh
bin/hw-board register --kind claude-session --id claude:example --repo demo --branch topic --owner coordinator:example --task task-123
bin/hw-board heartbeat claude:example --owner coordinator:example
bin/hw-board claim demo:topic --owner claude:example
bin/hw-board claim pr:demo#123 --owner claude:example
bin/hw-board ls --repo demo
bin/hw-board owner kits
bin/hw-board leaks
bin/hw-board close claude:example --owner coordinator:example
```

kind принимает claude-session, codex-session, agy-session, hw-run-job и orca-task.
register может повторно открыть свою запись. Другой owner не может её заменить.
Дополнительный --claim при register записывает наблюдаемое владение для поиска конфликтов.
Он не получает замок. Настоящий замок выдаёт только claim в SQLite BEGIN IMMEDIATE.
Живой держатель сохраняет замок. После 30 минут без пульса другой живой держатель может его получить.
close освобождает замки своей записи. Повторный close безопасен.

По умолчанию база лежит в `~/.local/state/hw-board/board.db`.
Путь меняется через HW_BOARD_DB, общий корень через XDG_STATE_HOME.
База имеет права 0600. Симлинки в пути запрещены. Права ОС защищают базу от других пользователей.
Проверка owner защищает от ошибок координации, а не от злонамеренного процесса того же пользователя.
Для пилота задайте HW_BOARD_DB в отдельной разрешённой папке.

hw-run регистрирует job после публикации running, обновляет пульс раз в минуту
и закрывает запись после итоговой квитанции. task содержит task_id, но никогда промпт.
Сбой доски даёт предупреждение и не меняет исходную квитанцию.
Старые задания не импортируются в базу; leaks читает их status.json напрямую.

ls выводит не больше 10 строк, leaks не больше 20, остаток обозначается счётчиком.
Обе команды только читают. Отсутствующая база не создаётся.
leaks сообщает о мёртвом runner у running-задания, старом пульсе, двойном
наблюдаемом владении и рабочих деревьях старше суток без процесса в их cwd.
Деревья берутся из Git текущей папки и worktree записей доски. Неполная видимость
процессов отключает проверку пустых деревьев с явным сообщением.
Возраст дерева основан на mtime папки и .git, поэтому это кандидат для осмотра,
а не доказательство, что дерево можно удалить. PID может быть переиспользован.
Ни задания, ни процессы, ни рабочие деревья команда не меняет.

owner ищет слово (подстрока без учёта регистра) в заявках, task и ветках живых
записей всех репо и печатает `repo | owner | branch | claims` (не больше 10 строк).
Если владелец записи и её id расходятся (запись зарегистрировал координатор или
сделан hw-board handoff), в столбце owner показываются оба: `owner (id: <id>)`.
Это ответ на вопрос «кто ведёт X» перед началом чужой работы (радар hw-peers
ссылается на него из карточки `[Другие проекты]`). Код выхода 0 — владелец найден,
1 — нет, 2 — отказ. Только чтение, без сети; --repo ограничивает поиск одним репо.
Гейт раздачи (hooks/claim_dispatch_gate.py, подключение install/wire_claim_gate.py)
использует те же живые заявки, держатель — текущий owner записи: раздача
Agent/Task или `hw-run task` (включая текст брифа из `--prompt-file`) с
упоминанием чужой сущности отклоняется с подсказкой передать работу владельцу.

## Неустановленный хук сессии (Claude, Codex, AGY)

Файл `tools/hw-board/session_hook.py` читает стандартный JSON хука из stdin.
После отдельного разрешения добавьте команду
`python3 "$AGENTS_HOME/tools/hw-board/session_hook.py"`
в hooks SessionStart, PostToolUse, UserPromptSubmit, Stop и SessionEnd настроек Claude,
в hooks Codex с командой `HW_BOARD_SHELL=codex python3 "$AGENTS_HOME/tools/hw-board/session_hook.py"`
и в hooks.json AGY (SessionStart, PreInvocation, PostToolUse, Stop).
AGENTS_HOME должен указывать на проверенный чекаут; существующие hooks сохраняются.
Оболочку и сессию хук берёт из payload: conversationId — AGY (kind agy-session,
id agy:<conversationId>, рабочая папка — первый workspacePaths), session_id — Claude
(claude-session), а при HW_BOARD_SHELL=codex или переменной сессии Codex — Codex
(codex-session). Без сессии в
payload решают переменные ANTIGRAVITY_CONVERSATION_ID, CODEX_THREAD_ID, CODEX_SESSION_ID,
CLAUDE_CODE_SESSION_ID — в этом порядке. conversationId имеет приоритет; session_id
при наличии переменной Codex считается сессией Codex.
Stop и PreInvocation обновляют пульс, SessionEnd закрывает запись.
Ни один хук здесь не установлен.
HW_BOARD_OWNER позволяет указать запустившего; иначе owner совпадает с ID сессии.
Долгий ход без событий может протухнуть; для него нужен внешний heartbeat в следующем этапе.

Откат пилота: убрать только эту команду из hooks и вернуть прежнюю версию hw-run.
Сохранить базу как свидетельство. Не удалять её и чужие записи автоматически.
План продолжения: `docs/unified-coordination/NEXT.md`.
