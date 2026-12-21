**Граница пуста.** Первичная прожарка мульти-оркестраторного формата (`Claude Code` + `AGY` + `Codex`) завершена за 3 раунда (Q1–Q16), все решения подтверждены владельцем 30.11.2026.

# Итоговая спецификация: мульти-оркестраторный контур (`Claude Code` + `AGY` + `Codex`)

## 1. Инварианты и доменная модель

- **Три равноправные Оболочки-Оркестратора:** `Claude Code` (`Claude Opus 5.5`), `AGY` (`Gemini 4 Neon high`, запас — `Claude Opus 5.5` внутри AGY при лимите `claude`), `Codex` (`GPT-6.2 Sol medium`, `high`/`Astra` для сложных планов). Встроенные `Orchestrator (Neon/Carbon/Argon)` в AGY — Исполнители `large`.
- **Один мотор, три кузова ([ADR 0005](../../adr/0005-shared-hw-run-motor-three-plugins-and-horcachat.md)):** Python-обёртка `hw-run` (`hw_run_view.py`, `hw_run_state.py`, `hw_run_classify.py`, `systemd-run`, замок папки, фильтр секретов, журнал `.outcome.json`) выносится в общее ядро `tools/hw-run/wrap/`. Каждая Оболочка получает родной плагин и дешёвого Курьера (`haiku` / `flash_lite`→`flash` / `gpt-6-luna low`→`gpt-6.1-terra low`).
- **Граница по ролям и доле ([ADR 0004](../../adr/0004-hw-run-role-and-share-boundaries-not-cli-ban.md)):** запрет программ `codex`/`claude` в `hw-run` снимается. `codex` допускается на `implementation` и `review`; `claude opus` — только `orchestrator`/`reviewer`/`advise`; `claude haiku`/`sonnet` — воркеры последнего резерва с проспективным жёстким лимитом `(claude_impl_7d + 1) / (total_impl_7d + 1) <= 0.10` за скользящие 7 дней (при `total_impl_7d >= 10`) и только при исчерпании лестницы или явном `--claude-worker-reason`.
- **Независимое ревью и Советник ([ADR 0003](../../adr/0003-cross-family-high-risk-review-and-advisor.md)):** независимость считается по фактическому **вендорному семейству автора** (`gpt`, `gemini`, `claude`, `glm`, `deepseek`, `grok`, включая оркестратора, если он сам правил код). На high-risk по умолчанию код пишет не-GPT Исполнитель и проверяет Codex; при фактическом авторе из GPT/Codex обязателен кросс-семейный high-risk ревьюер: `Claude Opus` (основной) / `Gemini 4 Neon` (запасной), с проверкой фактического семейства модели, режима read-only и точного SHA в квитанции. Ревьюер всегда строго read-only. Советник (`hw-run advise`, read-only): в Claude Code сохраняется штатный `fable` (запас — `astra`), в AGY — `astra`, в Codex — `Claude Opus` / `Gemini 4 Neon`.
- **Динамический `latest`:** для всех 6 программ (`pi`, `agy`, `codex`, `claude`, `cursor-agent`, `opencode2`) авто-обзор + короткая read-only проба «ответь OK» в пустом `/tmp` для уже разрешённых семейств (в `hw-update` и/или раз в сутки).
- **Эстафета (`horcachat`):** скилл Matt Pocock `handoff` + перехват владения `hw-run handoff` / `hw-board handoff` + `orca agent launch --agent <claude|codex|antigravity> --surface chat --worktree active --model <latest> --effort <level>` (строго Orca Chat, без тихого отката в терминал).

---

## 2. План реализации (4 волны)

### Волна A — Безопасность, хуки и TruthSource (приоритет №1)
1. **`deny-dangerous.sh`:** добавить извлечение `.tool_input.cmd` (Codex) и `.toolCall.args.CommandLine` (AGY) + режим вывода `antigravity` (`{"decision":"deny"|"allow","reason":...}`, rc 0); включить в `bootstrap.sh` и `register_hook.py` для всех 3 Оболочек.
2. **Универсальный слой хуков (`hooks/tool_payload.py`, `install/register_hook.py`):**
   - Поддержать AGY `toolCall` (`name`, `args`) и JSON-протокол ответа AGY (`decision`, `overwrite`).
   - Расширить `register_hook.py` на `~/.gemini/config/hooks.json` и полный обязательный минимум в `~/.codex/hooks.json` (с учётом `CODEX_HOME`):
     1. `deny-dangerous.sh`
     2. `no_hidden_agents.py`
     3. `owner_question_gate.py` (поддержать AGY `ask_question`, обновить текст советника на `hw-run advise`)
     4. `wait-claim-stop-hook` (убрать хардкод `Bash`, поддержать транскрипты/инструменты Codex и AGY)
     5. `instructions_check.py` (универсальный путь лога)
     6. Реанимированный `hooks/orchestrator_role_guard.py` (универсальные пути проектов вместо устаревшего macOS-пути, мягкое предупреждение на все 3 Оболочки).
3. **TruthSource (`policies/` и `scripts/`):**
   - Вынести фронтенд-персону из `policies/gemini/GEMINI.md` в отдельный скилл; переписать `GEMINI.md` в короткую оркестраторскую дельту (< 12 000 знаков), создать `policies/gemini/docs/` (`routing.md`, `code-navigation.md`).
   - Перевести `antigravity` в `phase="A"` в `install/instructions.py` (автоконтроль лимита 12 000 знаков и целостности в `install/check`).
   - Закрыть проверку 7 разрушительных инструментов `gbrain` для `agy` в `TruthSource/scripts/connect_mcp.py`.
   - Дополнить `policies/codex/docs/routing.md` (оркестраторские маршруты) и убрать правило «ревьюер правит ≤50 строк» из `policies/common/docs/reviewer-timing.md`.
   - Обновить `policies/common/docs/autonomous-decisions.md` и `ecc-workflow.md` под ADR 0003/0004/0005.
   - Привести симлинки в `~/.agents/hooks/` к единому живому чекауту (`hw-home`).

### Волна B — Общий мотор `hw-run`, 3 плагина с Курьерами и `horcachat`
1. **Общий мотор `tools/hw-run/wrap/`:** перенести `hw_run_view.py`, `hw_run_state.py`, `hw_run_classify.py` (обновить импорт в `hw_run.py:513`); заменить `CLAUDE_CODE_SESSION_ID`-хардкод на универсальный резолвер владельца (`--owner` → `HW_RUN_OWNER` → `CLAUDE_CODE_SESSION_ID` → `ANTIGRAVITY_CONVERSATION_ID` → `CODEX_THREAD_ID`/`CODEX_SESSION_ID` → `ORCA_AGENT_SESSION_ID`), сохранить обратную совместимость чтения старых `.meta.json`/`.outcome.json`.
2. **Снятие запрета `codex`/`claude` в `hw-run` + 10% гейт:** добавить адаптеры `codex` и `claude` в `hw_run.py`, роли в `roster.yaml`/`models.yaml`, жёсткую проверку ≤10% `claude`-воркеров за 7 дней (минимум 10 запусков) + `--claude-worker-reason` в `hw_scores.py`.
3. **Три родных плагина поверх общего мотора:**
   - **Claude:** `tools/claude-plugins/hw-run/` (делегирует в общий `wrap/`, без дублирования).
   - **AGY:** `tools/agy-plugins/hw-run/` (`plugin.json`, `agents/hw-run-job.md` на `flash_lite`, `skills/hw-run-*/SKILL.md`, `rules/AGENTS.md`, `hooks.json`).
   - **Codex:** локальный marketplace `tools/codex-plugins/` (`.agents/plugins/marketplace.json`, `.codex-plugin/plugin.json`, `skills/`) + роль Курьера `hw-run-job.toml` (`gpt-6-luna` `low` / запас `gpt-6.1-terra` `low`).
4. **Доска активности и утренний отчёт:** добавить `'agy-session'` в `tools/hw-board/hw_board.py`, `'agy:'` в `tools/morning_report.py`, сделать `tools/hw-board/session_hook.py` универсальным для всех 3 Оболочек.
5. **Эстафета (`horcachat` + `handoff`):**
   - Подкоманда `hw-run handoff --task-id <id> [--from <old>]` + `hw-board handoff`.
   - CLI `bin/horcachat` (`~/.local/bin/horcachat`) + общий скилл `skills/own/horcachat/SKILL.md` (симлинки в `~/.claude/skills`, `~/.codex/skills`, `~/.gemini/config/skills`): вызов скилла Matt Pocock `handoff` → перенос владения → `orca agent launch --agent <claude|codex|antigravity> --surface chat --worktree active --model <latest> --effort <level> [--focus] --prompt ... --json`.
6. **Обновление `bin/hw-update`, `install/bootstrap.sh`, `bin/hw-coordinator`:**
   - `hw-update` синхронно обновляет общий `wrap/` и плагины/субагенты всех 3 Оболочек.
   - `bootstrap.sh` прокидывает `skills/own`, `skills/vendor`, `bin/horcachat`, `bin/hw-ci`, `bin/hw-board`, `bin/hw-review`, `bin/hw-merge` для всех 3 Оболочек.

### Волна C — Универсальный ревью/слияние и динамический `latest`
1. **Мультибэкендный `hw_review.py` + `hw_merge.py` + `hw-run advise`:**
   - Убрать жёсткую зависимость `hw_review.py` от `~/.claude/plugins/cache/openai-codex/.../codex-companion.mjs`; перевести Codex-ревью на `codex exec -s read-only -C <repo> -c approval_policy="never" --json -o <file> -`.
   - Поддержать квитанции от всех допущенных ревьюеров (`codex`, `sol-pi`, `claude-opus`, `gemini-4-neon`, `agy`, `glm-5.4`) в `hw_review.py` и `hw_merge.py`; починить `cwd=args.repo` в `hw_merge.py`.
   - Добавить `hw-run advise` (read-only советник: в Claude Code остаётся встроенный `fable` с запасом `astra`, для AGY — кросс-семейный `astra`, для Codex — кросс-семейный `Claude Opus` / `Gemini 4 Neon`).
   - Перевести `hw_scores.py` (`review-pick`, `reviewer_refusal`) на вендорные семейства и ADR 0003.
2. **Новые модели AGY и авто-`latest`:**
   - Добавить в `models.yaml` / `roster.yaml` `gemini-4-neon`, `gemini-4-carbon`, `orch-neon-agy`, `orch-carbon-agy`, `orch-argon-agy` (id `gemini-pro-orchestrator-argon`), `opus-agy`, `sonnet-agy`, вендорные семейства.
   - Расширить `models_discovered.py` на все 6 программ (`pi`, `agy`, `codex`, `claude`, `cursor-agent`, `opencode2`) с безопасной read-only smoke-пробой «ответь OK» в пустом `/tmp` для разрешённых семейств (и запуском в `hw-update` / раз в сутки).
3. **Сопутствующие фиксы из аудита:**
   - `orchestration/jev/skill_route_hook.py`: сканировать скиллы `~/.claude/skills`, `~/.codex/skills`, `~/.gemini/config/skills`, `~/.agents/skills`.
   - `tools/hw_ci.py`: кэш логов строго в `$HOME/.cache/hw-ci`, не в `$AGENTS_HOME/.cache/hw-ci`.
   - `templates/mcp-base.json` и `install/install_mcp_base.py`: убрать удалённый `codegraph serve --mcp`, починить `--home` в `expand_home()`.

### Волна D — CLI-агностичные доски решений
- Отвязать `tools/decision-board/` от `window.claude` / `comments.sendToClaude` / `ArtifactComments watch`: единый локальный приёмник (или Orca-канал), который сохраняет ответы и будит любую активную сессию (`claude`, `agy`, `codex`) через `orca orchestration send`.

---

## 3. Приёмка и проверки (обязательные для каждой волны)

- **Пара прогонов на каждый хук:** отрицательный (нарушение → отказ) и положительный (нормальный вызов → пропуск) для форматов Claude, Codex и AGY.
- **Живые пробы до включения в боевую оркестрацию:**
  1. Живой прогон Курьера в AGY (`flash_lite`) и в Codex (`gpt-6-luna low`) через `tools/hw-run/wrap/`.
  2. Проверка, срабатывают ли родительские `hooks.json` внутри субагентов AGY (пробел из разведки).
  3. Живая проверка `turn_context.permission_profile` у `codex exec -s read-only` против `hw_review.py:check_journal`.
  4. Живой прогон `horcachat agy` / `horcachat codex` / `horcachat claude` с проверкой `--surface chat` и передачи владения в `hw-run` / `hw-board`.
- **Независимое ревью** по ADR 0003 на каждом PR (отдельные PR по волнам, без прямых коммитов в `main`).

---

## 4. Термины, добавленные в `GLOSSARY.md`

- **Оболочка** (_Avoid_: харнесс, клиент, инструмент без уточнения)
- **Курьер** (_Avoid_: воркер-обёртка, субагент-ожидатель, job-runner)
- **Эстафета** (_Avoid_: перекидка, передача панели, handoff в русской речи)
