---
name: horcachat
description: Передать живую задачу другой оболочке оркестратора и открыть её строго в Orca Chat.
---

# Эстафета

1. По `~/.agents/skills/handoff/SKILL.md` подготовь handoff-документ во временном
   каталоге, доступном принимающей сессии. Укажи цель, что сделано и что осталось,
   проверки, ссылки на артефакты и PR, точный SHA и рекомендуемые скиллы.
   Не включай секреты, значения переменных окружения и данные клиентов.
2. Передай задачу в выбранную оболочку:

   ```text
   horcachat <agy|codex|claude> "<фокус>" --handoff-doc <файл> [--task-id <id>] [--board-id <id>]
   ```

   Укажи известные идентификаторы действующей задачи и записи доски. При автономном
   вызове не добавляй `--focus`: текстовый фокус задаёт работу, а флаг переключает
   вкладку. Флаг — только для ручного вызова владельцем. Чат принимающей сессии
   открывается рядом с сессией вызывающего; путь рабочей ветки указывай в тексте
   фокуса или в документе эстафеты.
3. Верни квитанцию и остановись. После успеха не продолжай переданную работу в
   прежней оболочке. При отказе сообщи, что произошло и что вернул откат;
   не запускай терминал вместо чата и не повторяй эстафету вслепую.
4. Always create a fresh Orca Chat for the requested family, including a handoff
   to the same family or a full project. Never route a handoff to an existing
   chat. The receipt's `source_close` field reports the source lifecycle.
   `scheduled` means the verified caller will close once its turn finishes,
   preserving history. Leave other chats alone. On `skipped` or `failed`,
   report the open source separately. Never repeat a delivered handoff to
   retry closing. Dry runs, failed launches and rollbacks leave the sender open.
5. Имя чата. Первая строка фокуса становится коротким именем нового чата
   (до 48 знаков; своё — `--name "<суть>"`): называй по сути задачи, а не по
   первому предложению. Итог — поле `chat_name` квитанции; сбой имени эстафету
   не отменяет. Свой чат переименовывай так же, когда меняется суть:
   `orca chat rename --name "<суть>"`.
6. Другая модель того же семейства — не повод для новой сессии:
   `hw-chat model <orca-session-id> --model <id> [--effort <уровень>]` меняет
   модель открытого чата Claude на месте. Для Codex и прочих — код 4
   `in_place_unsupported`: переключатель модели в окне чата Orca.

## Separate project chat

Use `orca worktree list --repo name:PROJECT` to identify a registered local
Git worktree. Check for an existing owner before opening a fresh chat.
Preview with `horcachat codex "Task" --worktree 'id:REPO_ID::/absolute/path' --dry-run --json`.
Verify the exact target and omit `--dry-run` to open it. This mode keeps the
source open and rejects owner, task and board transfer flags. Include only
context authorized for the destination. Check the returned worktree and
delivery receipt before treating the new session as started.
