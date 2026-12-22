# Инвентаризация и аудит хуков всех CLI (enh/aca271, 19–19.11.2026)

Метод: живые конфигурации только читались; ничего не менялось и не
устанавливалось. Значения env и токенов не читались и не выводились (только
имена ключей). Замер времени — только для локальных скриптов, которые читают
stdin и печатают ответ (синтетический JSON на stdin, `timeout 30`); нагрузка в
момент замера: load average 40–43 на 16 ядрах, по 3 прогона на скрипт.

## 1. Найденные конфигурационные файлы (ровно то, что есть на диске)

| файл | есть | хуки |
|---|---|---|
| `~/.claude/settings.json` | да | 44 записи (29 своих + 15 обёрток Orca) |
| `~/.claude/settings.local.json` | да | хуков нет; ключи `enabledPlugins` и `extraKnownMarketplaces` |
| `~/.codex/hooks.json` | да | 12 записей |
| `~/.codex/config.toml` | да | хуков не задаёт; `[hooks.state]` — только доверие (trusted_hash) к проектным `hooks.json`, в т.ч. `~/Dev/.shopware-repository/.codex/hooks.json` |
| `~/.grok/hooks/` | да | `orca-status.json` (10), `jev-route.json` (1), `orca-status.json.bak` — резервная копия (не `*.json`) |
| `~/.gemini/settings.json` | да | 4 записи (gemini-hook.sh, timeout 10000) |
| `~/.gemini/config/hooks.json` | да | 6 записей (группы `orca-status` и `jev-route`) |
| `~/.cursor/hooks.json` | да | 8 записей (cursor-hook.sh, version 1) |
| `~/.config/opencode/` | да | `plugin/hollywool-jev.ts` (симлинк на `opencode_jev.ts`), `plugins/orca-opencode-status.js`, `plugins/orca-opencode2-status.js` (+ одноимённые `-tui`-компаньоны) |
| `~/.orca/agent-hooks/` | да | claude/codex/grok/cursor/gemini/antigravity/zcode-hook.sh (хуки панелей; zcode — хук zcode-панели Orca, живой конфиг со ссылкой не найден — Orca ставит запись при старте zcode-панели), claude-statusline.sh (статусбар Claude, не хук — его копию ставит `statusLine` в `~/.claude/settings.json`), claude-statusline.installed (пустой маркер установки статусбара, не хук) |
| `~/.claude/plugins/**/hooks/hooks.json` | да | активны у плагинов из §3; остальные — кэш маркетплейсов |

Не найдено в списке задания: `~/.zcode` не содержит ссылок на
`~/.orca/agent-hooks/zcode-hook.sh` — скрипт лежит, живой конфиг не найден
(Orca ставит запись при старте zcode-панели).

## 2. Таблица хуков по CLI

### Claude Code — `~/.claude/settings.json`

«guarded» = команда-обёртка `sh -c … hw-hook '<путь>'`: файла нет → код 0 и
строка в `~/.cache/hollywool-hooks/missing.log`; файл есть → `exec python3`.
Записи без пометки — прямой `python3 <файл>`: файла нет → python выходит
с кодом 2, а Claude Code читает код 2 у PreToolUse/UserPromptSubmit как
блокировку (fail-closed); missing.log не пишется (см. §5.11).

| событие | matcher | скрипт | timeout | что делает | ECC/hw-run |
|---|---|---|---|---|---|
| PreToolUse | Bash | `~/.agents/hooks/deny-dangerous.sh` | 5 | блокирует катастрофичные команды по `dangerous-patterns.txt` (rm /, dd, mkfs, force-push, sudo rm, секьюр-боксы, infisical secrets read) | защита общая |
| PreToolUse | Bash | `~/.codex/code-index/guard.py` (симлинк → code-navigation-canon) | 5 | no-op (запрет grep снят 26.10.2026, файл оставлен для регистраций) | нет |
| PreToolUse | Bash | guarded `hooks/noise_rewrite.py` | 5 | переписывает шумные bash-команды, идемпотентно, отчёт в additionalContext | канон репо |
| PreToolUse | Bash | guarded `hooks/no_hidden_agents.py` | 5 | защита `GUARD_POLICY.*`; запрет прямого запуска агентов (21.12.2026); программа на Python в heredoc разбирается как Python, отказ — если она сама запускает агента (#1117) | ECC (lane guard) |
| PreToolUse | Bash | guarded `hooks/gh_watch_hint.py` | 5 | подсказка «бери hw-ci wait» на циклы sleep+gh | hw-run смежный |
| PreToolUse | Write\|Edit\|MultiEdit\|NotebookEdit\|serena-replace* | `~/.claude/hooks/minimal_edit_reminder.py` | default | напоминание Minimal-Edit | нет |
| PreToolUse | Write\|Edit\|NotebookEdit | `~/.claude/hooks/orchestrator_role_guard.py` | default | сторож роли координатора («работы руками исполнителей») | ECC |
| PreToolUse / PostToolUse | Edit\|Write\|MultiEdit\|NotebookEdit | прямой `python3 ~/.config/hollywool-agents/home/hooks/subagent_code_cap.py` (→ main-tools; не через обёртку) | 10 | потолок кода субагента по фактическим строкам | ECC |
| PreToolUse | Agent | guarded `hooks/no_named_subagents.py` | 5 | отказ Agent с непустым `name` (teammate-зависание) | ECC (жизненный цикл субагентов) |
| PreToolUse | CronCreate | guarded `hooks/session_cron_guard.py` | 5 | отказ CronCreate, который не сработает в пределах 120 минут — расписание в памяти чата живёт только при простое (замер 21.12.2026: пропали 20 из 55 разовых и 4 из 5 повторяющихся с первым запуском ≥2 ч); замена — systemd-run или реестр регулярных дел | ECC (verification) |
| PreToolUse | Bash | guarded `hooks/background_exit_guard.py` | 5 | отказ фоновой команды с хвостом `; echo rc=$?`: код работы скрыт, уведомление всегда «успех» (замер 21.12.2026: такой хвост у 101 из 1857; однозначные случаи, 83 на архиве, получают отказ, сомнительные пропускаются) | ECC (verification) |
| SessionStart | — | `~/.claude/hooks/sync_plugin_cache.py` | default | досыпает кэш включённым плагинам | нет |
| SessionStart | — | `~/.claude/hooks/task_observer_session.sh` | default | активация task-observer, additionalContext | нет |
| SessionStart, SubagentStart | — | `~/.codex/code-index/navigation.py session` | 30 | жизненный цикл codegraph/serena MCP | нет |
| SessionStart | — | `~/.claude/hooks/coroner_plugin_patches.py` | default | повторное применение хозяйных правок к версионированным скиллам плагинов (fail-open) | нет |
| SessionStart, UserPromptSubmit | — | `~/.claude/skills/security-hardening/scripts/security_hook.py` (симлинк → `~/.codex/skills/...`) | 5 | маршрутизация секьюр-промптов с аудитом цепочки хуков; ничего не блокирует (§5.12) | ECC security-routing |
| UserPromptSubmit | — | прямой `python3 ~/.config/hollywool-agents/home/orchestration/jev/skill_route_hook.py` (не через обёртку) | 10 | маршрут скиллов Jev (зовёт Jev CLI по сети с `--keyed`) | Jev |
| Stop | — | `~/.codex/code-index/navigation.py stop` | 210 | остановка codegraph/serena | нет |
| Stop | — | `~/.claude/skills/unlazy/scripts/stop-hook.mjs` (→ `~/Dev/Skills/unlazy`) | 20 | предупреждение о неготовых gate-файлах, ход не блокирует | unlazy |
| Stop, StopFailure, SubagentStop, SessionEnd | * | `~/Dev/token-contour/hooks/journal_event.py` | 20 | событие → сборщик token-contour, всегда `{}` и код 0 | нет |
| Stop | — | `~/.truthsource/repository/catalog/global/claude/wait-claim-stop-hook/stop_hook.py` | 10 | «ждёт CI» без машинной проверки → ход возвращается модели | ECC (verification) |
| PostToolUse | Write\|Edit\|…\|serena-rename | `~/.codex/code-index/navigation.py post-edit` | 10 | индекс после правки | нет |
| PostToolUse | * | guarded `hooks/compact_after_dispatch.py` | 5 | откладывает автосжатие, пока работа не роздана | ECC (координация) |
| PreCompact | — | guarded `hooks/compact_after_dispatch.py` | 10 | то же, на событии сжатия | ECC |
| InstructionsLoaded | — | guarded `hooks/instructions_check.py` | 15 | тихий contour instructions check | ECC (контур правил) |
| 15 событий (PreToolUse `*`, SessionStart, UserPromptSubmit, Stop, StopFailure, SubagentStart, SubagentStop, TeammateIdle, PostToolUse, PostToolUseFailure, PermissionRequest, SessionEnd, PostCompact, Elicitation, ElicitationResult) | `*`/— | обёртка Orca → `~/.orca/agent-hooks/claude-hook.sh` | 10 | печатает `{}` первой строкой, затем спул + POST `127.0.0.1:<port>/hook/claude` (--connect-timeout 0.5, --max-time 1.5); без порта/токена — только локальный спул | панель Orca |

Запись PostCompact — короткая форма без заглушки Windows, тот же claude-hook.sh.

### Codex — `~/.codex/hooks.json`

| событие | скрипт | timeout | что делает |
|---|---|---|---|
| SessionStart, UserPromptSubmit, PreToolUse, PermissionRequest, PostToolUse, SubagentStart, SubagentStop, Stop | `~/.orca/agent-hooks/codex-hook.sh` (через ORCA_AGENT_HOOK_ROOT или `~/.orca`) | 10 | спул + POST в панель Orca (несколько транспортов); stdout пустой |
| UserPromptSubmit | прямой `python3 skill_route_hook.py` (не через обёртку) | 10 | маршрут скиллов Jev |
| PreToolUse | guarded `hooks/no_hidden_agents.py` | 5 | тот же lane guard, что у Claude |
| Stop | `~/Dev/Skills/unlazy/scripts/stop-hook.mjs` | 30 | unlazy gate-файлы |
| Interrupt | `codex-hook.sh` | 3 | событие прерывания в Orca |

### grok — `~/.grok/hooks/`

| файл | событие | скрипт | timeout |
|---|---|---|---|
| `orca-status.json` | SessionStart, UserPromptSubmit, Stop, StopFailure, SessionEnd, PreToolUse (`.*`), PostToolUse (`.*`), PostToolUseFailure, Notification, StopCancelled | `~/.orca/agent-hooks/grok-hook.sh` | 10 |
| `jev-route.json` | UserPromptSubmit | прямой `python3 skill_route_hook.py` (не через обёртку) | 10 |

`orca-status.json.bak` — не `*.json`, каталогом не читается; в инвентаре как копия.

### Gemini CLI — `~/.gemini/settings.json`

| событие | скрипт | timeout |
|---|---|---|
| BeforeAgent, AfterAgent, BeforeTool, AfterTool | `~/.orca/agent-hooks/gemini-hook.sh` | 10000 |

Единицы `10000` в этом файле против `10` в `~/.gemini/config/hooks.json` —
разночтение, см. §5 (риски).

### Antigravity (agy) — `~/.gemini/config/hooks.json`

| группа | событие | matcher | скрипт | timeout |
|---|---|---|---|---|
| orca-status | PreInvocation, PostInvocation, Stop | — | `~/.orca/agent-hooks/antigravity-hook.sh` (`ORCA_ANTIGRAVITY_EVENT=…`) | 10 |
| orca-status | PreToolUse, PostToolUse | `*` | тот же | 10 |
| jev-route | PreInvocation | — | прямой `python3 skill_route_hook.py` (переменная `JEV_HOOK_FORMAT` выбирает формат ответа для agy), не через обёртку | 10 |

antigravity-hook.sh печатает дефолт заранее: Stop → `{"decision":""}`,
PreToolUse → `{"decision":"ask"}`, остальное `{}` (fail-open по выводу).

### cursor-agent — `~/.cursor/hooks.json`

8 записей, все — обёртка → `~/.orca/agent-hooks/cursor-hook.sh`, timeout 10:
beforeSubmitPrompt, stop, preToolUse, postToolUse, postToolUseFailure,
beforeShellExecution, beforeMCPExecution, afterAgentResponse. Ответ печатается
заранее (`{"continue":true}` / `{"permission":"allow"}` / `{}`) — fail-open по
выводу. Хук только сообщает в панель Orca; решений не принимает.
`deny-dangerous.sh` в этом файле НЕ зарегистрирован (см. §5).

### OpenCode (opencode2) — `~/.config/opencode/`

| файл | точка | что делает |
|---|---|---|
| `plugin/hollywool-jev.ts` (симлинк → `orchestration/jev/opencode_jev.ts`) | `chat.message`, только первое сообщение сессии | зовёт `skill_route --json --keyed` (spawnSync, timeout 8000 мс), fail-open; выключатель `JEV_ROUTE` отключает |
| `plugins/orca-opencode-status.js`, `plugins/orca-opencode2-status.js` (+ `-tui`) | события плагина | статус в панель Orca через endpoint-файл; не guard |

### pi — `~/.pi/agent/extensions/`

| файл | точка | что делает |
|---|---|---|
| `orca-pi-agent-guards.ts` | `tool_call` (bash) | гоняет `~/.agents/hooks/no_hidden_agents.py` (spawnSync, timeout 8000 мс); rc 2 — блок; иной не-0 — блок fail-closed |
| `hollywool-jev.ts` (симлинк → `pi_jev.ts`) | `tool_call`, `before_agent_start` | советник и маршрут Jev; выключатель Jev для pi отключает их (расширение `01-jev-pi-off.ts`, 12.10.2026); жёсткий сторож полосы (`runHardGuard`, pi_jev.ts:222) работает при любом значении выключателя |
| `unlazy-stop.ts` | `session_start`, `agent_settled` | unlazy-гейт: зовёт stop-hook.mjs; предупреждение прерывает ход и досылается сообщением, после 6 подряд останавливает агента; поле decision не выдаёт (решение владельца 27.09) |
| `10-default-skills.ts` | `before_agent_start` | дописывает в system prompt буллеты обязательных скиллов (ponytail, unlazy); выключатель `PI_DEFAULT_SKILLS` |
| `orca-agent-status.ts`, `orca-prefill.ts` | панель, `session_start` | статус/префилл Orca, не guard |
| `orca-titlebar-spinner.ts` | `session_start`, `agent_settled` и др. | спиннер в заголовке панели, UI; не guard |
| `00-jev-pi-key.ts`, `01-jev-pi-off.ts` | — | точек `pi.on` нет: только переменные окружения |

Хук-конфигов у pi нет — роль хуков играют расширения.

### Скрипты `~/.orca/agent-hooks/` (что общего)

claude/codex/grok/cursor/gemini/antigravity/zcode-hook.sh: читаю stdin,
пишу событие в локальный спул `…/spool/pane-*.jsonl` (chmod 600, чистка по
7 дням, потолок 5 МБ) и/или POST на `127.0.0.1:<ORCA_AGENT_HOOK_PORT>` с
токеном из окружения панели; без переменных Orca — только спул. Записи в
конфигах CLI ставит приложение Orca.

## 3. Плагины Claude Code с hooks.json (активные по `enabledPlugins`)

| плагин | записи | timeout | примечание |
|---|---|---|---|
| ast-index@ast-index-marketplace | PreToolUse Grep: grep-reminder.sh (5); PostToolUse Edit\|…: post-edit-update.sh (20); SessionStart `*`: session-start-refresh.sh (90) | — | индекс ast |
| claude-security@claude-plugins-official | UserPromptExpansion banner; PostToolUse/PostToolUseFailure Bash: metrics (10), tip push (5), tip pr (5); PermissionRequest AskUserQuestion: unanswered (90) | — | подсказки безопасности |
| codex@hollywool-companion-pinned (лок. вкл.; codex@openai-codex лок. выкл.) | SessionStart/SessionEnd: session-lifecycle-hook.mjs (5); Stop: stop-review-gate-hook.mjs (900) | — | Stop-гейт ждёт ревью Codex до 15 мин |
| episodic-memory@superpowers-marketplace | SessionStart startup\|resume\|clear: `episodic-memory.js sync --background` | default | фоновая синхронизация памяти |
| security-guidance@claude-plugins-official | SessionStart: ensure_agent_sdk.py (180); UserPromptSubmit, PostToolUse (Edit\|…, Bash ×3, PowerShell ×2), Stop: security_reminder_hook.* | default | напоминания; SessionStart может ставить SDK |
| warp@claude-code-warp | SessionStart startup\|resume, Stop, Notification idle_prompt, PermissionRequest, UserPromptSubmit, PostToolUse, StopFailure: on-*.sh | default | интеграция с Warp |
| function-hooks-модули (без command-записей): cache-tax, filetree, flightdeck, sessions-board, prompt-enhancer, assumptions, idea-shelf, plain-answers | `{"modules": ["./register.tsx"]}` | — | хуки регистрирует модуль; `CLAUDE_CODE_ENABLE_FUNCTION_HOOKS` |

Не активны (выключены в `enabledPlugins`), их hooks.json существует: superpowers,
explanatory-output-style, codex@openai-codex, academic-research-skills (установлен,
в `enabledPlugins` не перечислен). hw-run@hw-run-tools и ecc@ecc — без hooks.json.

### Полный перечень имён плагинов, у которых найден hooks.json

Под `~/.claude/plugins/` (маркетплейс-клоны и старые версии в cache — не активны,
если не перечислены выше; названы по имени плагина ради полноты):
academic-research-skills, assumptions, ast-index, cache-tax,
claude-code-filetree (корень маркетплейса), claude-flightdeck (корень),
claude-security, coderabbit, code-modernization, codex (openai-codex и
hollywool-companion-pinned), episodic-memory, explanatory-output-style,
fable-pin, filetree, flightdeck, hookify, idea-shelf, image-peek,
learning-output-style, mod-builder (включая probe-mod в skills),
oz-harness-support, plain-answers, prompt-enhancer, protect-mcp, ralph-loop,
review-agent-governance, savvy-progress, security-guidance, session-band,
sessions-board, superpowers, theme-examples, warp.

## 4. Замеры (локальные скрипты, синтетический stdin, load 40–43)

| скрипт | 3 прогона, мс | timeout | вывод |
|---|---|---|---|
| deny-dangerous.sh | 38–74 | 5 | запас ×60+ |
| code-index/guard.py | 101–165 | 5 | запас ×30 |
| noise_rewrite.py | 118–319 | 5 | запас ×15 |
| no_hidden_agents.py | 295–486 | 5 | запас ×10 |
| gh_watch_hint.py | 288–437 | 5 | запас ×11 |
| no_named_subagents.py | 110–259 | 5 | запас ×19 |
| compact_after_dispatch.py | 194–380 | 5/10 | запас ×13+ |
| instructions_check.py | 382–597 | 15 | запас ×25 |
| subagent_code_cap.py | 198–306 | 10 | запас ×32 |
| minimal_edit_reminder.py | 102–255 | default | — |
| orchestrator_role_guard.py | 144–308 | default | — |
| security_hook.py | 165–384 | 5 | запас ×13 |
| stop_hook.py (wait-claim) | 134–265 | 10 | запас ×37 |
| journal_event.py (HOME временный) | 276–494 | 20 | запас ×40 |
| unlazy stop-hook.mjs | 270–512 | 20/30 | запас ×39 |
| coroner_plugin_patches.py (HOME временный) | 107–179 | default | — |
| sync_plugin_cache.py (HOME временный) | 162–393 | default | — |
| task_observer_session.sh (HOME временный) | 25–82 | default | — |

Не замерено (по правилам задания):
- обёртки Orca (claude/codex/grok/cursor/gemini/antigravity/zcode-hook.sh) — шлют в панель Orca по сети (localhost POST); по данным владельца claude-hook.sh в покое ≈1 с, один случай >10 c при load 36–47;
- `skill_route_hook.py` — зовёт Jev CLI (модель по сети, ключ);
- `navigation.py` (session/stop/post-edit) — управляет чужими MCP-процессами codegraph/serena, может затронуть живые сессии;
- плагинные скрипты маркетплейсов (security-guidance ставит SDK, codex-плагин ждёт ревью, episodic-memory пишет память) — сторонние/пишущие, не запускались.

## 5. Риски и решения

1. **Orca-хуки, timeout 10** (все CLI). Известный инцидент: UserPromptSubmit в
   `~/.claude/settings.json` не уложился в 10 с при load 36–47. Решение:
   **поднимать не обязательно** — claude-hook.sh, gemini-hook.sh,
   antigravity-hook.sh и cursor-hook.sh печатают валидный ответ (`{}` /
   `{"decision":"ask"}` / `{"permission":"allow"}`) первой строкой ДО сетевой
   части, поэтому убитый по таймауту хук оставляет Claude Code/Cursor/agy
   корректный пустой ответ (fail-open по выводу), теряется только доставка
   события в панель. codex-hook.sh и grok-hook.sh stdout заранее не печатают —
   при таймауте событие просто не доходит (протоколы CLI пермиссивны к пустому
   выводу). Если владелец хочет доставку и под нагрузкой: поднять timeout
   записи claude до 15–20 с — правка возможна только отдельным шагом
   (запись пишет приложение Orca, живые конфиги по условиям задачи не
   трогаются); кандидаты на такую правку перечислены в §7.
2. **Локальные хуки** — по замеру §4 запас ×10…×60 даже при load 43.
   «Не нужно» для всех: timeout исправлен не требуется.
3. **pi guard, spawnSync 8000 мс, fail-closed**: при экстремальной нагрузке
   no_hidden_agents.py (>8 с; замер 0,5 с при load 43, запас ×16) заблокирует
   безобидную bash-команду в pi. «Не нужно, потому что» fail-closed — договор
   hollywool-jev (не смог решить — команда не выполняется), ложный блок редок
   и безопасен (команда повторяется).
4. **Дубли**: внутри одного CLI дублей нет (repeat-записи navigation.py,
   journal_event.py, compact_after_dispatch.py, subagent_code_cap.py — разные
   события). Плагин codex существует в двух копиях с одинаковым набором хуков
   (hollywool-companion-pinned включён, openai-codex выключен
   `~/.claude/settings.local.json`): при включении обеих Stop-гейт ревью
   сработал бы дважды; сейчас дубля нет, соотношение зафиксировано здесь.
   sessions-board установлен в двух скоупах (project 1.1.0, user 1.8.2) —
   function-hooks-модуль, в домашней папке `~` действует project-копия.
   unlazy stop-hook.mjs — один файл в двух CLI с разными timeout (Claude 20,
   Codex 30): не дубль, но таймауты расходятся без причины.
   `orca-status.json.bak` в `~/.grok/hooks/` — мёртвый груз, каталогом не
   читается (суффикс `.bak`).
5. **Конфликты между CLI**: `deny-dangerous.sh` объявлен в шапке как хук
   Claude, Codex и Cursor, но в `~/.cursor/hooks.json` его нет — cursor-agent
   (в т.ч. правщик hw-run в implementation) работает без глобального
   запретителя катастрофичных команд. Остальные пересечения (no_hidden_agents
   у Claude/Codex/pi, skill_route_hook у Claude/Codex/grok/agy, unlazy у
   Claude/Codex) — одинаковые скрипты с согласованной семантикой, конфликтов
   нет.
6. **Блокирование hw-run и шагов ECC**: ни один хук не блокирует `git commit`,
   обычный `git push` (force и удаление main/master — deny-dangerous), `gh pr
   checks/view`, `codex exec/review` (запрет снят 26.10.2026, файл хука
   остаётся no-op для агентных команд). Stop-гейт codex-плагина (t=900)
   придерживает конец хода до ревью Codex — это сам ревью-механизм, не помеха.
   wait-claim stop_hook возвращает ход с заявлением «ждёт CI» без машинной
   проверки — усиливает дисциплину ECC. compact_after_dispatch откладывает
   автосжатие до раздачи работы — влияет на темп координатора, осознанно.
7. **Правщики hw-run: блокирующих хуков не найдено.** hw-run запускает
   pi, cursor-agent, opencode2, agy, codex и claude (`HW_RUN_CLIS` в
   tools/hw-run/hw_run.py; codex и claude — обычные программы с 30.11.2026,
   ADR 0004: роль по roster, для воркеров claude — последний резерв и доля
   ≤10%). pi под hw-run стартует с `--no-extensions` и только тремя
   встроенными расширениями (`PI_BUILTIN_EXTENSIONS` в hw_run.py), поэтому
   пользовательские сторожа pi (orca-pi-agent-guards.ts, pi_jev) в задании
   hw-run не загружаются. cursor-agent — только Orca-хуки отчётности
   (fail-open, решений не принимают) и БЕЗ deny-dangerous; opencode2 —
   hw-run не отключает плагины (аргументы запуска в hw_run.py без такого
   флага); в установленных файлах — статус-плагины Orca и Jev-подсказка,
   но какие плагины на деле загрузила служба OpenCode, не проверено;
   agy — Orca-хук, заранее печатающий заглушку решения, плюс Jev-маршрут.
   Итог: блокирующих хуков у правщика hw-run не найдено ни в одной
   программе (для opencode2 — по установленным файлам, загрузка службой
   не проверена); рассчитывать на них нельзя. Защита implementation — только
   запрет на вход (бриф, отказы самого hw-run) и ревью после
   (docs/HW_RUN_SECURITY.md, «Residual risk of implementation»).
8. **Расхождения с docs/HW_RUN_SECURITY.md** (исправлены в этом же коммите):
   стр. 94–96 приписывали курсору живой хук coordinator_card_after_compact —
   хук снят 28.10.2026 (`RETIRED_HOOK_NAMES` в install/register_hook.py), ни в
   одном живом конфиге его нет; абзац «Protection is only the hooks of each
   runtime» заменён: блокирующих хуков у правщиков hw-run не найдено ни в
   одной программе (п. 7).
9. **Расхождение с docs/JEV_SYSTEM_ONE.md** (исправлено): абзац «Установка agy
   и Hermes на боевом доме снята после пробы» не соответствует живому дому —
   agy (jev-route в `~/.gemini/config/hooks.json`), Hermes (симлинк плагина +
   строка в `plugins.enabled`), OpenCode (симлинк плагина) установлены; pi —
   расширение установлено, но выключено `01-jev-pi-off.ts` (12.10.2026,
   переменная `JEV_PI` отключает функции Jev); жёсткий сторож `runHardGuard` вызывается раньше выключателя (orchestration/jev/pi_jev.ts:222, проверки на 270 и 283) и продолжает работать.
10. **Единицы timeout в Gemini**: `~/.gemini/settings.json` пишет `10000`
    (мс = 10 с), `~/.gemini/config/hooks.json` — `10` (с). Форматы двух файлов
    разные (settings и конфиг хуков Antigravity), записи ставит Orca; риск
    истечения не выявлен, но единицы стоит один раз сверить с доками обоих CLI
    при любой будущей правке (шаг владельца, §7).
11. **Пропуски запрещающих хуков (fail-open)**: `deny-dangerous.sh` без `jq`
    (строка 27) или без файла правил (строка 34) пропускает любую команду;
    обёртка register_hook.py (устойчивая форма, §2) при отсутствующем файле
    хука выходит с кодом 0 и пишет строку в missing.log — хук просто не
    выполняется. Обратная сторона: прямые записи `python3 <файл>`
    (subagent_code_cap, skill_route_hook у Claude/Codex/grok/agy, §2) при
    отсутствующем файле дают код 2 — у Claude это блок (fail-closed); ради
    этого кода обёртка и создана (инцидент 28.10: `git pull` убрал файл хука
    и заблокировал все вызовы). Итог: запретитель работает только при
    наличии jq и файла правил; «нет файла» у обёртки — тихий пропуск,
    у прямой записи — блок.
12. **security_hook.py ничего не блокирует** — выдаёт подсказку модели и
    предупреждение о состоянии цепочки хуков в stdout и на штатном вводе
    возвращает 0; на неверном JSON или слишком большом вводе пишет в stderr
    и возвращает 1 (ошибка хука, не блокировка).
    Это маршрутизация секьюр-промптов, не запись в журнал и не защита.
13. **audit-tools.sh (проектный, Dashboard)** пишет первые 200 знаков входа
    инструмента в `~/.claude/audit.log` без маскирования, журнал не чистится
    (§8.1: 11 410 строк / 2,8 МБ на 19.11) — в строки могут попасть
    фрагменты секретов; решение (ротация, сокращение, отключение) за
    владельцем.

## 6. Связь с ECC и hw-run

- Прямо про ECC-дисциплину: orchestrator_role_guard (роль координатора),
  subagent_code_cap (потолок кода субагента), no_named_subagents (жизненный
  цикл субагентов), compact_after_dispatch (сначала раздать, потом сжимать),
  instructions_check (контур правил), wait-claim stop_hook (проверяемое
  ожидание CI), security_hook.py (security-routing; маршрутизация с аудитом,
  не блокирует — §5.12).
- Lane-защита ECC: no_hidden_agents.py у Claude/Codex (guarded) и в pi
  (расширение, fail-closed); запрет прямого запуска агентов возвращён
  21.12.2026, плюс защита `GUARD_POLICY.*`.
- hw-run: gh_watch_hint уводит от rate-limit GitHub к `hw-ci wait`; хуки не
  мешают ни `hw-run task`, ни шагам git/gh/codex (см. §5.6); у правщиков
  hw-run блокирующих хуков не найдено ни в одной программе (§5.7) — это учтено в
  HW_RUN_SECURITY.md.
- Jev (отключён владельцем 12.10.2026 как обязательный; маршрут скиллов
  остаётся): skill_route_hook.py стоит в Claude/Codex/grok/agy, плагины в
  OpenCode/Hermes, функции Jev в pi выключены; `runHardGuard` вызывается до
  проверок выключателя (orchestration/jev/pi_jev.ts:222, 270, 283) и продолжает работать.
- Панель Orca: 15 событий Claude + 8 Cursor + 9 Codex + 10 grok + 4 Gemini +
  5 agy — наблюдаемость, на решения CLI не влияет (fail-open по выводу).

## 7. Правки живых конфигов — отдельным шагом владельца/координатора

Ничего из перечисленного в этой задаче не делалось (живые конфиги только
читались). Предложения в порядке полезности:

1. `~/.cursor/hooks.json`: добавить в `beforeShellExecution` вызов
   `~/.agents/hooks/deny-dangerous.sh` (формат Cursor JSON, скрипт умеет
   режим Cursor — см. его шапку и `~/.agents/hooks/test-guard.sh`). Почему:
   cursor-agent как правщик hw-run сейчас без глобального запретителя
   катастрофичных команд (§5.5, §5.7).
2. Приложение Orca (не файл руками): поднять timeoutclaude/codex/grok-записей
   с 10 до 15–20 с, если важна доставка событий в панель под нагрузкой
   (§5.1). Без правки деградация ограничена: событие не доходит, CLI не
   блокируется.
3. `~/.grok/hooks/orca-status.json.bak`: удалить как мёртвый груз (§5.4).
4. `~/.codex/hooks.json`: привести timeout unlazy stop-hook.mjs к 20 с
   (сейчас 30) — единое значение с Claude (§5.4). Не срочно.
5. Сверить единицы timeout в `~/.gemini/settings.json` (10000) и
   `~/.gemini/config/hooks.json` (10) с доками обоих CLI при следующей правке
   этих файлов (§5.10).
6. Зафиксировать соотношение плагинов codex (pinned включён, marketplace
   выключен) при смене источника плагина — включение обеих копий задвоит
   Stop-гейт (§5.4).

## 8. Проектные хуки Claude (`~/Dev/*/.claude/settings.json`)

Дополнение шага 2 (19.11.2026). Проект определён по `git remote get-url origin`
папки. Подсчёт — одной командой (числа живые, меняются с worktree'ами; текущий
вывод на момент этой задачи, ветка enh/aca271):

```
find ~/Dev -maxdepth 4 -name .archive -prune -o -type f \
  \( -path '*/.claude/settings.json' -o -path '*/.claude/settings.local.json' \) \
  -exec jq -r '[1,(if (.hooks|length)>0 then 1 else 0 end),([.hooks[]?[]?|.hooks[]?]|length)]|@tsv' {} + \
  | awk '{f+=$1; w+=$2; h+=$3} END{print f,w,h}'
```

Вывод: `271 260 4719` — файлов / с хуками / записей. Все `settings.local.json`
хуков не содержат. Все timeout — `default`, если не указано иное.

Правило: **хук обязан работать из любой текущей папки сессии**. Claude Code запускает
команду хука с CWD папки старта сессии, а не корня проекта, поэтому каждая команда должна
быть либо `cd "$CLAUDE_PROJECT_DIR" && …`, либо путём через `$CLAUDE_PROJECT_DIR`, либо
содержать guard `command -v`. Относительный путь вида `bash .claude/hooks/x.sh` после
`cd` в другую папку даёт код 127 на каждый вызов инструмента.

| проект (git remote) | событие | matcher | команда (сокращённо; все через `cd "$CLAUDE_PROJECT_DIR"` или `$CLAUDE_PROJECT_DIR`/…, если не отмечено иное) | timeout | копий |
|---|---|---|---|---|---|
| Dashboard (вкл. HW-Dashboard и codex-wt `luna-portal-campaigns-dashboard`) | PreToolUse | `.*` | `bash "$CLAUDE_PROJECT_DIR"/.claude/hooks/audit-tools.sh` (включая копию luna, исправлено 19.11; §8.2) | default | 3 |
| ↑ | PreToolUse | Bash\|Write\|Edit\|serena-правки | `pre_edit_guard.py`, `pre_feedback_guard.py`, `graphify_artifact_gate.py`, `orca_pair_layout_gate.py`, `orca_terminal_focus_gate.py`, `pre_git_commit_state.py`, `pre_tool_use_retrieval.py` (`.*`), `pre_browser_delegation_budget.py` (mcp-браузеры), `block-local-logs.sh` (Bash), `plan-validation-gate.sh` (ExitPlanMode), echo-подсказка SUBAGENT (Agent\|Task) | default | 3 |
| ↑ | PostToolUse | Write\|Edit\|serena-правки\|Bash\|`.*`\|Web | `post_edit_lint.py`, `post_edit_kb_check.py`, `post_edit_sync_feedback.py`, `ast-index update` (с guard `command -v`, включая копию luna), `post_commit_analysis.py` (Bash), `post_commit_storefront_design_learn.py` (Bash), `post_tool_output_cap.py` (`.*`), `post_tool_use_research.py` (WebFetch/WebSearch/mcp-поиск), `post_tool_use_signals.py` (Bash), `post_feedback_close.py`, `gsd-context-monitor.js` | default | 3 |
| ↑ | SessionStart | `startup\|resume\|clear\|compact` и — | `ast-index rebuild` (с guard `command -v`, включая копию luna), `orchestration.py start`, `session_start_vault_load.py`, `gsd-check-update.js`, `git_branch_hygiene.py --hook`, echo TOOL-FIRST, `session_start_world_state.py`, `mirror_tg_to_vault.py`, `session_start_codex_digest.py`, `session_start_hot.py`, `session_start_instruction_budget.py`, `session_start_lane_brief.py`, `session_start_open_work.py`, `session_start_skill_learnings.py`, `session_start_vault.py`, `ensure_context.sh` | default | 3 |
| ↑ | UserPromptSubmit / Stop / SessionEnd | — / — / `.*` | `user_prompt_vault_retrieval.py`; `stop_auto_vault_capture.py`, `stop_suggest_vault_save.py`; `orchestration.py finish` | default | 3 |
| Shopware (Dropshipping) (main-дерево + wt/enh-копии; 98 из 110 копий скрыты под `.shopware-repository*` с чуть более старой ревизией того же набора — без `git_branch_hygiene`/`lane_janitor`/`pair_layout`/`output_cap`/`lane_brief`) | PreToolUse | Bash\|Write\|Edit\|serena\|mcp-браузеры | `pre_edit_guard.py`, `pre_feedback_guard.py`, `graphify_artifact_gate.py`, `orca_pair_layout_gate.py`, `orca_terminal_focus_gate.py`, `pre_git_commit_state.py`, `pre_tool_use_retrieval.py` (`.*`), `pre_browser_delegation_budget.py` | default | 110 |
| ↑ | PostToolUse | Bash\|Write\|Edit\|serena\|`.*`\|Web | `post_edit_lint.py`, `post_commit_analysis.py`, `post_commit_storefront_design_learn.py`, `post_tool_output_cap.py` (`.*`), `post_tool_use_research.py`, `post_tool_use_signals.py`, `post_feedback_close.py`, `orca_lane_janitor.py --record` | default | 110 |
| ↑ | SessionStart | — / `startup\|resume\|clear\|compact` | `session_start_world_state.py`, `mirror_tg_to_vault.py`, `session_start_codex_digest.py`, `session_start_hot.py`, `session_start_instruction_budget.py`, `session_start_lane_brief.py`, `session_start_open_work.py`, `session_start_skill_learnings.py`, `session_start_vault.py`, `git_branch_hygiene.py --hook`, `ensure_context.sh`, `orchestration.py start`, `session_start_vault_load.py`, `prod_failed_units.py show` (не во всех ревизиях) | default | 110 |
| ↑ | UserPromptSubmit / Stop | — | `user_prompt_correction.py`, `user_prompt_router.py`, `statusline_freshness.py`, `user_prompt_vault_retrieval.py`; `orca_lane_janitor.py`, `stop_auto_vault_capture.py`, `stop_suggest_vault_save.py` | default | 110 |
| Hollywool-BITRIX | PreToolUse | Bash | `graphify_artifact_gate.py` + echo-подсказка graphify на grep/rg/find | default | 36 |
| ↑ | SessionStart | — | `ensure_context.sh`, `session_start_vault_load.py`, `prod_failed_units.py show` | default | 36 |
| ↑ | UserPromptSubmit / Stop | — | `user_prompt_vault_retrieval.py`; `stop_auto_vault_capture.py`, `stop_suggest_vault_save.py` | default | 36 |
| Hollywool-Loyalty (`.codex-worktrees/luna-*`, `pos-freshness-*`, `ci-resume-*`, `discount-current`, `loyalty-discount-semantics`, `linux-ci-runner`) | тот же набор, что Hollywool-BITRIX, без `prod_failed_units.py` | | | default | 12 |
| hollywool-ru | PreToolUse / SessionStart | Bash / — | `graphify_artifact_gate.py` + echo-подсказка graphify; `git_branch_hygiene.py --hook` | default | 35 |
| SalesNinjaHW | PreToolUse / SessionStart | Bash / — | echo-подсказка graphify; `ensure_context.sh` | default | 1 |
| DaData | PostToolUse | Bash | echo CONSISTENCY CHECK (Google Sheets/Docs против текста уроков) | 5 | 1 |
| без хуков | — | — | `etsy-api-rsync-backup`, `hollywool-core` (settings.json есть, hooks нет) | — | 2 |

### 8.1 Факт 19.11.2026 — исправлено координатором вживую (в git проектов не сохранено)

- Dashboard и HW-Dashboard, PreToolUse `.*`: команда была `bash .claude/hooks/audit-tools.sh`
  без пути проекта; после `cd` в другую папку — код 127 на каждый вызов инструмента.
  Исправлено на `bash "$CLAUDE_PROJECT_DIR"/.claude/hooks/audit-tools.sh`.
- Там же PostToolUse `ast-index update` и SessionStart `ast-index rebuild`: программы
  `ast-index` на машине нет, код 127. Исправлено на
  `command -v ast-index >/dev/null 2>&1 || exit 0; ast-index …`.
- Хук audit-tools пишет в `~/.claude/audit.log` первые 200 знаков каждого вызова
  инструмента; журнал не чистится: 19.11 было 11 410 строк, 2,8 МБ; в строки могут попасть
  фрагменты секретов. Риск; решение (ротация/сокращение/отключение) за владельцем.

### 8.2 Проверка 19.11.2026 (этот шаг): что осталось (скрипт, только чтение)

Все 209 файлов, известные на 19.11, проверены на относительные пути без `$CLAUDE_PROJECT_DIR` и на программы
вне PATH (`command -v`). Найдено:

- `.codex-worktrees/luna-portal-campaigns-dashboard` — единственная копия со старыми
  вариантами: `bash .claude/hooks/audit-tools.sh` (относительный путь, 127 из любой папки
  кроме корня проекта) и `ast-index rebuild` (SessionStart) / `ast-index update`
  (PostToolUse) без guard → 127 (программы на машине нет). Исправление 19.11 покрывало
  только основные деревья Dashboard/HW-Dashboard; эта codex-worktree-копия не исправлена.
  Исправлена координатором вживую 19.11.2026 тем же способом (дерево было чистым; в git
  копии не сохранено).
- Остальные 197 файлов с хуками нарушений не имеют. Срабатывания проверки на
  env-префикс с переменной `HW_WORLD_STATE_WRITE_SHARED`, `d` внутри `python3 -c` и builtin `exit`
  после `command -v … || exit 0` проверены вручную — ложные.
- Повторная проверка на полном наборе (эта задача, 271 файл / 260 с хуками /
  4719 записей по команде из §8): относительных путей и программ вне PATH не
  найдено. Срабатывания эвристики на inline `python3 -c`, на `2>/dev/null`
  (парсится как слово «null») и на аргументах после скриптов — ложные,
  проверены вручную; скрипты, вызываемые по пути через `$CLAUDE_PROJECT_DIR`
  (ensure_context.sh, plan-validation-gate.sh и т.п.), существуют в своих
  деревьях. Дерево luna-portal-campaigns-dashboard: правка 19.11 на месте
  (путь через `$CLAUDE_PROJECT_DIR`, guard перед ast-index).

## 9. Старт сессии: ошибки, не являющиеся хуками (тот же класс «тихо не работает»)

Факты 19.11.2026 (исправлено координатором вживую) и проверка 19.11 (этот шаг):

1. **Плагины pyright-lsp и typescript-lsp** были включены при отсутствующих программах.
   Поставлены в `~/.local/opt/lsp-20261119`, симлинки `~/.local/bin/pyright-langserver` и
   `~/.local/bin/typescript-language-server`; откат — удалить симлинки. Проверка 19.11:
   оба симлинка на месте, обе программы на PATH — ошибка старта устранена.
2. **MCP-сервер `codex`** (`~/.claude.json`, `/usr/local/bin/codex mcp-server`) не работал:
   в codex 0.159.2 и 0.170.0 подкоманды `mcp-server` нет. Убран
   `claude mcp remove codex -s user`, копия `~/.claude/backups/startup-errors-20261119/`;
   ревью Codex идёт через codex:codex-rescue. Проверка 19.11: в user-скоупе остались только
   `gbrain`, `github-gh`, `tavily`, `rea` — записи codex нет.
3. **MCP serena** из плагина стартует через `uvx --from git+https://github.com/oraios/serena`
   без закреплённой версии: 16–18 с при нагрузке 30, лимит был 30 с. В
   `~/.claude/settings.json` в env добавлена переменная `MCP_TIMEOUT` — лимит
   старта MCP поднят (проверено 19.11: ключ есть).
   Остаточный риск: Claude тянет незакреплённую версию serena, тогда как другие программы
   закреплены (пин 7b65d82e).

### 9.1 Проверка 19.11: остальные включённые плагины с lspServers/mcpServers

Метод: `enabledPlugins` из `~/.claude/settings.json` с отключениями из
`~/.claude/settings.local.json`; декларации из папок включённых плагинов, их `.mcp.json`
и `~/.claude/plugins/marketplaces/*/.claude-plugin/marketplace.json`; программы сверены
с PATH. Значения env и токены не читались (github — http-URL с подстановкой токена, не
разворачивалась).

Включённые, проблем нет: pyright-lsp, typescript-lsp (п. 1); episodic-memory
(`node ./cli/mcp-server-wrapper.js`, node на PATH, путь внутри папки плагина); context7,
github, openseo (MCP по http/url, локальной программы нет).

Найдено того же класса:

- **playwright (включён)**: `npx @playwright/mcp@latest` — npx на PATH, но версия `@latest`
  не закреплена: каждый старт может тянуть новую версию из сети. Тот же остаточный риск,
  что у serena (незакреплённый апстрим), плюс зависимость старта от сети.
- **10 LSP-программ не на PATH** объявлены в маркетплейсе claude-plugins-official:
  `clangd`, `csharp-ls`, `gopls`, `intelephense`, `jdtls`, `kotlin-lsp`,
  `lua-language-server`, `ruby-lsp`, `rust-analyzer`, `sourcekit-lsp` (плагины clangd-lsp,
  csharp-lsp, gopls-lsp, jdtls-lsp, kotlin-lsp, lua-lsp, php-lsp, ruby-lsp,
  rust-analyzer-lsp, swift-lsp). Сейчас они НЕ включены — ошибки старта нет; включение
  любого без установки программы повторит инцидент 19.11 с pyright/typescript-lsp.
- `codex@openai-codex` = true в `settings.json`, но false в `settings.local.json` —
  итог выключен (зафиксировано и в §3/§5.4).

## 10. Таймер уборки /tmp (systemd-tmpfiles-clean) — не срабатывал

Факт 19.11.2026: `systemctl list-timers --all` показывал NEXT «-», LAST «-», у службы нет
ExecMainStartTimestamp — таймер не запускался ни разу за 20 дней, `/tmp` (tmpfs 4G) был
заполнен на 100%. Причина: `platforms/linux/memory/install_root.sh` писал drop-in
с пустым присваиванием `OnUnitActiveSec=` (сброс штатного расписания перед
своим значением). По man systemd.timer пустое присваивание сбрасывает весь
список расписаний таймера — и монотонные (в том числе штатные 15 минут после
загрузки, `OnBootSec`), и календарные. После drop-in у таймера не осталось первой точки отсчёта:
нет первого срабатывания — не от чего считать и `OnUnitActiveSec`. Это и есть
причина «ни разу за 20 дней»; сам факт «drop-in поставлен после загрузки»
причиной не был.

Исправлено в репозитории: в drop-in после сброса возвращается `OnBootSec=15min`,
оставлены `OnUnitActiveSec=1h`, `OnCalendar=hourly` (абсолютное расписание) и
`Persistent=true` (догнать пропущенное).

Команда владельцу (живую правку делает владелец через sudo, после слияния в main;
apply прогоняет весь сценарий памяти — возраст, таймер, разовая уборка, потолок tmpfs,
drop-in orca-worker без рестарта службы; drop-in теперь содержит и строку
`OnBootSec=15min`):

    sudo bash ~/Dev/hollywool-agents/platforms/linux/memory/install_root.sh apply

Проверка: `systemctl list-timers systemd-tmpfiles-clean.timer` — в строке NEXT время
(не «-»), следующий тик не позже чем через час; `systemctl cat systemd-tmpfiles-clean.timer`
показывает в drop-in строку `OnBootSec=15min`.
