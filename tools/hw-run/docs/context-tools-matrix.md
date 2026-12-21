# Контекстные инструменты hw-run: serena, ripwire, codegraph, graphify, gbrain

Дата: 30.10.2026, ветка enh/c8d2a8. Задание: убедиться, что пять контекстных инструментов
доходят до каждого агента hw-run (pi, cursor-agent, agy, opencode2) в режимах review и
implementation, и что промпт не советует инструмент, которого в этом режиме нет.

## Каналы доставки

- **MCP-конфиг программы**: pi — `~/.pi/agent/mcp.json` (объявления видны через codemode,
  `--tools` содержит codemode, см. hw_run.py:192); cursor-agent — `~/.cursor/mcp.json`
  (запуск с `--approve-mcps`); agy — `~/.gemini/config/mcp_config.json`; opencode2 —
  `~/.config/opencode/opencode.jsonc` (секция `mcp`).
- **Переменная PATH** (review: белое окружение `ENV_ALLOW`, implementation: белое окружение `WORKER_ENV_ALLOW`).
- **ro-bind в bwrap**: `HOME_RO` = `.local/bin`, `.local/opt`, `.local/lib`,
  `.local/share/cursor-agent`, `.local/share/uv`; `/usr` и `/etc` — `SYSTEM_RO`.
- **Строка в промпте**: только запрет на удаление записей gbrain (`UB_MODE_PRIORITY`,
  тест `TestGbrainLineInEveryPrompt`); советов инструментов в промпте нет — сознательно,
  ради экономии контекста.

В review конфиги чистит `scrub_mcp` (hw_run.py:650): остаются только `MCP_ALLOW`
= `{codegraph, serena, graphify}` — по имени И команде (basename), stdio, без url.
opencode2 review с решением владельца 30.11 идёт (прежний отказ снят): запуск `--standalone` —
приватный сервер внутри песочницы, общая фоновая служба вне её не достигается. Секция `mcp`
конфига opencode (`mcp.<name>`, не `mcpServers`) — ключ с «mcp» в имени, scrub_mcp снимает её
целиком: столбца «opencode2 review» в матрице нет, в нём у всех MCP было бы «нет».

## Матрица

Проверено фактически: scrub_mcp прогнан на копиях реальных конфигов во временном HOME
(вызов функции из hw_run.py, без запуска агентов); песочница — настоящий pasta+bwrap
(тест в tests/test_hw_run_bwrap.py). Имена серверов в конфигах: pi и cursor —
`codegraph, gbrain, graphify, serena`; agy — те же четыре в `config/mcp_config.json`.

| Инструмент | pi review | pi impl | cursor review | cursor impl | agy review | agy impl | opencode2 impl |
|---|---|---|---|---|---|---|---|
| codegraph MCP | да (scrub сохраняет; бинарник /usr/local/bin, виден) | да | да | да | да | да | нет (конфиг вложен не туда, см. расхождение 3) |
| serena MCP (uvx) | конфиг да; запуск не проверено¹ | да | конфиг да; запуск не проверено¹ | да | конфиг да; запуск не проверено¹ | да | нет (расхождение 3) |
| graphify MCP | было нет, исправлено² | да | было нет, исправлено² | да | было нет, исправлено² | да | нет (расхождение 3) |
| graphify CLI | было нет, исправлено² | да (PATH) | — | да (PATH) | — | да (PATH) | да (PATH) |
| ripwire CLI | да (реальный файл в .local/bin, тест в песочнице) | да | да | да | да | да | да |
| codegraph CLI | да (/usr/local/bin под /usr, тест в песочнице) | да | да | да | да | да | да |
| gbrain MCP | нет (scrub убирает, намеренно) | да | нет (намеренно) | да | нет (намеренно) | да | да³ |

¹ uvx = /usr/local/bin/uvx, виден в песочнице; но кэш uvx (`~/.cache/uv`) не монтируется —
холодный старт через сеть pasta; serena пишет кэш в проект, а в review проект read-only.
Запуск агентов заданием запрещён, поэтому «не проверено», а не «да».
² Исправлено в этом коммите: `~/.local/share/uv` добавлен в `HOME_RO` (ro-bind); до этого
`~/.local/bin/graphify-mcp` — симлинк в `~/.local/share/uv/tools/graphifyy/...`, цель не
монтировалась, сервер объявлен в конфиге (scrub сохраняет), но бинарник в песочнице висячий.
Подтверждено уроком gbrain-gf-mcp (анатомия установки graphify) и песочницей.
³ opencode: `mcp.gbrain` — локальный запуск `gbrain-mcp-remote`; permission-ключи конфига
ставят его разрушающие глаголы (delete_page, forget, revert_version и др.) в режим «ask» —
opencode спрашивает разрешение перед вызовом, технического запрета нет.
⁴ opencode2 review: глобальный `opencode.jsonc` (с комментариями — разбирается как JSONC) чистится в
слое оверлея; плагины и история чужих сессий — пустые папки, хранилище сессий и `mcp-auth.json`
стартуют пустыми; вызов модели из песочницы живьём не проверен (docs/HW_RUN_SECURITY.md).

## Расхождения и что с ними сделано

1. **Исправлено (тест красный → зелёный).** graphify/graphify-mcp в review: конфиг
   выживает scrub, симлинк-цель не смонтирована → инструмент «обещан, но сломан».
   Правка: `.local/share/uv` в `HOME_RO` (только review; implementation без sandbox не
   менялась вовсе). Тест: `test_review_sees_the_cli_tools_it_is_expected_to_use` — в
   настоящей песочнице ripwire, graphify, graphify-mcp исполнимы, codegraph найден.
   Защита не ослаблена: `.env*` и сокеты внутри бинда гасятся существующим механизмом
   `_hidden_files`, MCP-скан конфигов не затронут.
2. **Не исправляемо в этом репо (бэклог, текст ниже).** gbrain в review отсутствует.
   Добавлять его в `MCP_ALLOW` нельзя: нет доказательства read-only. Наоборот, есть
   доказательство обратного — opencode permission-ключи ставят у этого набора
   `gbrain_delete_page`, `gbrain_forget`, `gbrain_revert_version` и другие пишущие
   глаголы режим «ask»: opencode спрашивает разрешение перед вызовом, технического
   запрета нет. Review-песочница при этом имеет интернет (pasta) → gbrain-сервер получил бы
   канал записи в общий мозг из «read-only» режима при первом подтверждении оператора.
3. **Не исправляемо в этом репо (бэклог).** opencode2 получает меньше MCP, чем остальные:
   в `~/.config/opencode/opencode.jsonc` серверы codegraph/graphify/serena лежат вложенно
   в `mcp.servers.*`, а не в `mcp.*`; оба бэкапа конфига mcp-секции не содержали, т.е.
   вложенность появилась вместе с добавлением gbrain. По плоскому формату opencode эти
   три записи не должны подхватываться. Файл в $HOME — вне этого репозитория.
4. **Не расхождение.** Строка про gbrain в каждом промпте — запрет удаления записей, а не
   совет; тест `TestGbrainLineInEveryPrompt` остаётся без изменений в обоих режимах.
5. **Не расхождение.** ripwire не упоминается в hw_run.py и в промпте — при этом доходит
   до всех агентов в обоих режимах через PATH; в промпт сознательно не добавляется.
6. **Вне задачи.** Упоминания crapper/dryer/mutator в преамбуле ub-mode — предмет
   параллельной задачи (ветка enh/a8bd1a); здесь не трогались и не повторялись.

## Стоимость контекста

- Префикс скилла ub-mode: SKILL.md 3958 Б (~990 токенов) + заголовок и строка приоритетов;
  не менялся (sha256 совпадает с пином hw_run.py).
- Оценка gbrain-набора (снятого scrub'ом в review): одно codemode-объявление
  (`search`) ~2.4 КБ; полный набор на порядок больше — порядка десятков КБ, т.е. тысячи
  токенов экономии в review. Цифра оценочная, полный список инструментов не снимался.
- ripwire/codegraph/graphify как CLI: 0 Б контекста (не в промпте).
- Правка не добавляет ни одного unconditional-текста в промпт; лимит
  `MAX_FINAL_PROMPT_BYTES` (125 000 Б) не затронут.

## Тексты записей в бэклог

**Б-1 (gbrain read-only для review).** «hw-run review (pi, cursor-agent, agy) не имеет
доступа к gbrain: scrub_mcp вычищает сервер gbrain-mcp-remote из всех конфигов, а в
MCP_ALLOW его нет. Причина: у gbrain-набора есть пишущие глаголы (в opencode их permission-ключи хотя
бы ставят в «ask» — opencode спрашивает разрешение, технического запрета нет), а
review-песочница имеет интернет. Нужно: доказанно
read-only канал (отдельный сервер/режим gbrain только с поисковыми и читающими глаголами,
или CLI), затем — если brain-хост доступен из pasta (не host loopback) — добавить его в
MCP_ALLOW по имени+команде с красным тестом. До тех пор проверяющий в review работает
без gbrain: искать/читать уроки должен оркестратор до запуска review.»

**Б-2 (opencode mcp-секция).** «В ~/.config/opencode/opencode.jsonc серверы
codegraph, graphify, serena объявлены вложенно в mcp.servers.*, а не в mcp.*; opencode2,
вероятно, видит только gbrain (запись servers без type/command — мусор). Оба бэкапа
(bak-20260921, bak-20261027-gbrain) mcp-секции не имели. Поднять serena/codegraph/graphify
на уровень mcp.*, сохранить permission-ключи gbrain, проверить по живому запуску
opencode2. Конфиг в $HOME, в репозитории hollywool-agents правки нет.»

**Б-3 (serena в review).** «serena в review: конфиг выживает scrub, но запуск не проверен;
uvx тянет serena из сети (кэша ~/.cache/uv в песочнице нет), кэш serena пишет в проект,
который read-only. Если serena нужен проверяющему — прогреть кэш на хосте и/или дать
writable-каталог кэша через --bind в job, с отдельным решением владельца.»

**Б-4 (Shopware-скрипты, другой репозиторий, только выводы).** «scripts/mcp/serena.sh,
scripts/hooks/codegraph_sync.py, scripts/setup_code_intelligence.sh,
scripts/vault_graphify.py, scripts/hooks/session_start_vault.py:
(а) serena.sh — агентно-независимый лаунчер (SERENA_MCP_WRAPPER > PATH >
~/.codex/project-bootstrap), но в review hw-run serena из проектного .mcp.json Shopware
вычищается: basename команды serena.sh ≠ uvx из MCP_ALLOW — fail-closed по конструкции;
(б) codegraph_sync.py ставит git-хуки post-commit/post-checkout — срабатывают для любого
агента, делающего git-операции; (в) session_start_vault.py подключён как хук в
.claude/settings.json и .codex/hooks.json — pi, cursor-agent, agy, opencode его не
исполняют, vault-синк и graphify-status у них в начале сессии не случается; (г)
vault_graphify.py и setup_code_intelligence.sh — обычные CLI/утилиты, доступны всем,
у кого graphify в PATH (в review это теперь тоже работает благодаря ro-bind
.local/share/uv). Правки в Shopware не вносились.»

## Что не проверено

- Фактический запуск serena/codegraph/graphify MCP-серверов внутри review (запуск
  агентов запрещён заданием); проверена достижимость бинарников и выживание конфигов.
- Доступность brain-хоста gbrain из review-сети (pasta): если хост на loopback —
  недостижим по построению, если внешний https — достижим.
- Живой запуск opencode2 (влияние вложенности mcp.servers) — запрещено заданием.
- Префикс ub-mode: рекомендации crapper/dryer/mutator — предмет параллельной задачи
  enh/a8bd1a.

## Рецепт проверки

В этом репозитории нет docs/engineering/TESTING.md и pre-commit, маркер not integration
из рецепта Shopware здесь неприменим. Прогон из корня, HOME строго вне /tmp: у 15
real-тестов песочницы (включая `test_review_sees_the_cli_tools_it_is_expected_to_use`)
skipif на HOME в /tmp, а голый `HOME=$(mktemp -d)` зависит от TMPDIR — при TMPDIR=/tmp
рецепт тихо пропускает их и даёт 808 passed, 15 skipped вместо полного набора:
`H=$(mktemp -d -p "$PWD/.."); RH=$HOME; HOME="$H" PYTHONUSERBASE=$RH/.local
/usr/bin/python3 -m pytest -q tools/hw-run/tests tests/test_hw_run_plugin.py
tests/test_hw_run_state.py tests/test_hw_run_classify.py; rm -rf "$H"` → 823 passed,
0 skipped (test_output_growth_during_slow_probe_prevents_stall прошёл с первого раза,
перезапуск не понадобился). Красный→зелёный целевого теста подтверждён в настоящей
песочнице: hw_run.py из origin/main (без `.local/share/uv` в HOME_RO) → 1 failed,
внутри bwrap `broken:graphify`, `broken:graphify-mcp`; HEAD prev-rev → 1 passed.
