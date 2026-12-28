# hw-run: one launcher for every development agent (source proposal)

Owner decision 28.10: hw-run is a global development launcher. In `implementation` every agent
is started with its own bypass flags, in the real mode, with no waiting for approvals. In
`review` (the default) the same program runs behind `pasta` + `bwrap` in a read-only confinement,
see [HW_RUN_SECURITY.md](HW_RUN_SECURITY.md). It works in any repository: the launcher, the
roster recipes and the preamble name no project and no path. It records job identity, requested
model/effort, task mode, timeout and result. hw-run is **not** a permission system; in
`implementation` it is also not a sandbox. A roster entry or green fake-CLI test is not live
provider/task acceptance.

Status words used below: **проверено** means a live run or a read of the named file,
with the date; **не проверено** means source and offline tests only.

## Имена и модели

Правило имён, все записи, алиасы и смена latest описаны в [HW_RUN_MODELS.md](HW_RUN_MODELS.md).
В `roster.yaml` каждая запись задаёт программу, провайдера и семейство.
В `models.yaml` находятся latest и рецепты моделей с уровнями усилия.
`family_block()` в `orchestration/model_registry.py` раскрывает рецепт для запуска и оценок.

```yaml
hw_run:
  cli: pi
  provider: openai-codex
  family: terra
```

## CLI

```
hw-run task --agent A [--model M] [--effort E] [--fast-ok] [--task-mode review|implementation]
            [--workdir DIR] [--timeout S] [--stall-timeout S] [--slot-wait S] [--prompt-file F | PROMPT]
hw-run task --agent A ... --plan-only [--json]     # план запуска, ничего не запускает
```

- `--plan-only` печатает план запуска и выходит с кодом 0: `argv` (команда, промпт последним
  аргументом; у pi без `HW_RUN_PI_ONESHOT` запуск, как и раньше, уводит промпт в stdin — `--mode rpc`),
  `env_overlay` (что hw-run ставит поверх окружения программы; `HW_RUN_JOB_ID` добавляет запуск),
  `preamble` и `preamble_bytes` (текст подхода и его размер в байтах), `journal` (поля квитанции
  `request.json`) и `warnings`. Ничего не запускается и не записывается; проверки допуска запуска
  (квота, занятость задачи и папки, песочница) не выполняются, отказы ростера и реестра те же.
  Обычный запуск собирает argv и преамбулу той же функцией (`plan_launch`). Вывод `task` всегда
  JSON; `--json` принят для единообразия. Школа запуска — `journal.school` (`--school`, без флага
  `ecc`; `--preset` — прежнее имя флага): её текст стоит в начале `preamble`.
- `M` must belong to the expanded family recipe. Legacy names keep runtime-wide overrides.
- Paths in `--workdir` and `--prompt-file` may contain spaces, parentheses and Cyrillic:
  each reaches the executor as one argv element (regression: `tests/test_hw_run_paths.py`).
- Задание на правку (`--task-mode implementation` или `--write`) несёт раздел
  `## Готовые решения` (или `## Prior art`): ссылку на найденное готовое решение, либо
  «не найдено» и запросы в кавычках, либо «не применимо: причина». Без него — отказ до
  запуска. Ищет координатор до задания (свой код и gbrain → Context7 → WebSearch → Tavily
  basic по бюджету канона): у исполнителей нет Tavily. Проверка — `prior_art_problem`,
  тесты — `tools/hw-run/tests/test_hw_run_prior_art.py`.
- `E` must be a key of that model's `efforts` (the known level names are
  `off none minimal low medium high xhigh max ultra`), otherwise a refusal that lists the
  keys or says the model takes no levels. Automatic replacements, and only these, change the
  requested model/level: a dated quota block (the first admissible `scoring.fallback` record
  for the type, as described below), a step up one effort level of the same model after
  `premature_finish` (then the next ladder bundle for the type — see
  «Месячный лимит и замена модели» and `docs/HW_RUN_SECURITY.md`), and a step down a level
  table on `rate_limited`/1302 for GLM. Other errors don't change the requested model.
- Без `E`: у `agy` первым действует `default_effort` из ростера. Ревью (`task_mode=review`)
  без `--review-risk` идёт на `medium`, если он есть в `efforts` (замер 10.12.2026); ревью
  с риском и остальные режимы (#664) — на `high`, если он есть в её `efforts`; иначе — прежний порядок: `implementation_default_effort` (только для
  implementation) и `default_effort` из models.yaml, кроме `max` и `ultra`.
  `max` и `ultra` без явного `--effort` не выбираются ни одним путём (умолчание, автоповтор,
  лестница, подмена, смена модели), даже если уровень у модели единственный. Для набора
  `{low, max, ultra}` без `high` умолчание — `low`. Явный `max` или `ultra` без
  `--effort-reason` идёт с предупреждением в `warnings` — оно и есть запись решения.
  С `--effort-reason ТЕКСТ` причина пишется в журнал (`request.json`, поле `effort_reason`)
  и переносится в повторы и замены. Тройку считает одна функция: уровень, `effort_source`
  (`explicit` — человек назвал уровень и запуск идёт ровно на нём; `runner` — уровень
  выбрал раннер; `default` — умолчание) и причина. То же попадает в оценку
  (`effort`, `effort_source`, `effort_reason`); там же — `preamble_bytes`.
  План (`--plan-only`) несёт и `context_sources` — список контекстных источников, которые
  программа читает на старте, насколько это известно статически (замер стартового контекста
  живым запуском делает координатор после слияния).
- `request.json` and `result.json` carry `requested_model`, `resolved_model_id`,
  `requested_effort`, `native_effort_token`; `result.json` adds `observed_effort`,
  `effort_match` (`null` means not verified) and `runtime_proof`.
- Выбор связки — поле `selection` в `request.json`, `result.json` и `status.json`.
  Неизменяемая часть (`source: auto|explicit`, `task_type` (нормализованный тип задачи для выбора),
  `candidate` (связка suggest_choice —
  только для auto), `launched` (плановая связка попытки 1 — пишется в `request.json` до
  старта процесса, поэтому при нуле запусков называет связку, которая не стартовала;
  факт запуска — `attempts`/`launches.json`), `why` (причина выбора),
  `below_threshold` (все оценки ниже порога — взята сильнейшая) и `diverged_because`
  (подмена при лимите, явный `--effort`)) пишется в `request.json` при первой записи и
  повторами не меняется; `result.json` собирает её при итоге и дописывает `attempts`
  (запуски, реально дошедшие до старта процесса, с причиной повтора: premature_finish,
  лимит, 1302) и `final` (связка последнего запуска; запусков ноль — attempts пуст,
  final нет); источник `attempts` и `final` — `launches.json`. Если раннер погиб между
  `Popen` и записью журнала попытки, процесс мог стартовать без записи в `attempts`;
  задание помечается `lost` + `survivors_unverified`. `--agent auto` — только
  `--task-mode implementation`; для ревью — `hw-run review-pick`/hw-review. Все кандидаты
  отсечены ролью/квотой/лимитом — задание не стартует, отказ перечисляет отсечённых с
  причинами; все оценки ниже порога — стартует сильнейшая с предупреждением в stderr.
  У модели есть уровни, а подсказка не выбрала уровень (например, доступны только max/ultra) —
  нужен явный `--effort`; у модели уровней нет вовсе (пустой `efforts` ростера) — запуск без
  уровня, как явный `--agent` с этой моделью (явный `--effort` для неё отказывает, как явному запуску).
- `--task-id ID --owner язык:имя`: задача и владелец пишутся в `request.json`, `status.json`,
  `result.json` (`answer_verdict` читается из последней строки ответа). Оркестратор назначает себя
  через `--owner` или переменную `HW_RUN_OWNER` (формат `^[a-z]+:[A-Za-z0-9._-]{1,64}$`); без них это
  `claude:<CLAUDE_CODE_SESSION_ID>`, когда значение подходит формату. Отказ с кодом 2 и полем `error`
  приходит прямо из ядра, без плагина: идущая задача уже у другого владельца или implementation
  в папке идущего задания; `hw-run list [--task ID]` показывает `task_id`, `owner`, `mine`.
- Журнал задания (аудит П7): в `status.json` и `result.json` есть `head_start` и `head_end`
  (`head_start` — SHA, прочитанный синхронно до старта, тем же чтением, что и раньше;
  `branch` — из фонового снимка `git rev-parse HEAD --abbrev-ref HEAD`, только если он видел
  тот же SHA; `head_end` — фоновый снимок после задания, финализация ждёт его не дольше 2,5 с;
  ответа нет и к моменту чтения — `null`; возвраты 2–6 Codex: медленный git не сдвигает старт; вне git или при
  отказе git — `null`) и `branch`, а также
  `label` — метка плагина (`HW_RUN_LABEL`), наблюдение, НЕ задача (возврат 1 Codex: две сессии с
  одной меткой идут одновременно, отказ «задача у другого владельца» — только явному `--task-id`).
  Задание получает `HW_RUN_JOB_ID` в окружении: ребёнок (гейты, CI) пишет ожидание слота с
  привязкой к заданию. Журнал ожидания слота — `hw-permit/waits.jsonl` рядом с файлами permit
  (пишет `orchestration/hw_permit.py` после выдачи слота и при отказе по таймауту, вне замка
  допуска, фоновым потоком-демоном — выдача и отказ по таймауту не ждут записи журнала (на пути выдачи — только запуск потока),
  возврат 2 Codex): одна JSON-строка `{ts, kind, job_id, repo, waited_s, granted}` на ожидание;
  `job_id` — только формат генератора hw-run, иначе null; `repo` — только короткое имя, без путей;
  открытие файла неблокирующее (FIFO не задерживает выдачу), файл — свой обычный 0600, каталог —
  без симлинков; сбой записи не влияет на выдачу. Сводка за окно — `hw-run stats --days N`
  (умолчание 30): задания с `task_id` и без, медиана и сумма `waited_s` по kind, топ-5 задач
  (task_id, без него — метка); путь чтения — лёгкий модуль-зеркало `hw_permit_paths.py` (сам
  hw_permit на импорте разбирает лимиты и падает на плохом env, а stats — только чтение, возврат 2;
  равенство с hw_permit.SLOT_DIR пинится тестом), сбой пути — пустая сводка с пометкой; фильтр
  `--repo` сравнивает короткие имена с обеих сторон; только чтение журналов (`scores.jsonl`,
  `waits.jsonl`).

## Месячный лимит и замена модели

`hw-run` распознаёт месячный лимит только у модели с провайдером cursor.
Нужны обе фразы `You've hit your usage limit` и `monthly cycle ends on MM/DD/YYYY`
в stderr cursor-agent или его итоговом событии ошибки. События `tool_call`,
ответы assistant и обычный текст stdout не считаются доказательством.
JSON-поток делится только по LF, поэтому U+2028 внутри цитаты остаётся частью JSON.
Блок появляется только при ненулевом коде выхода и пустом ответе.
Дата может совпадать с текущей датой или быть в пределах следующих 40 дней.
Прошлая, неверная или слишком далёкая дата даёт событие `limit_date_invalid`, но не блок.
Обычные 429 и лимиты без подтверждённой даты работают как прежде.

### Предел частоты — не исчерпанная квота (23.11.2026)

Из прежнего класса `limit` вычтен предел частоты запросов провайдера. Если в сообщении самой
программы об ошибке есть признак частоты (`rate limit`, `too many requests`, `throttl`, код z.ai
`1302`, «速率限制», «请求频率») и нет явных слов исчерпанной квоты (`quota`, `usage limit`,
`insufficient credits`, `out of usage`, код z.ai `1308` «使用上限» / «Usage limit reached for
5 hour … reset at …»), задание получает `status: failed`, `reason: rate_limited` и подсказку
`hint`. Такой отказ не ставит автоотметку и блок по квоте и не останавливает ночной цикл.
Код z.ai `1302` при наличной квоте (28.11.2026, #679):

| Условие | Действие |
| --- | --- |
| Модель `glm-5.4` и (усилие `high`/`xhigh`/`max`, или тип `large`, или вид работы `feature`/`refactor`) | Одна замена на `glm-5.3` (тот же или парный агент oc): `substitution_reason: rate_limit 1302`; уровень и его причина — исходного запроса (`--effort`, `--effort-reason`) |
| Модель `glm-5.4`, остальное | Замена на `glm-5.3-flash` (агент `glm-flash-oc` / `glm-flash-pi`), уровень и причина — исходного запроса. В режиме `review` — вместо этого `glm-5.3` (тот же или парный агент): у flash роли reviewer нет, повтор отклонялся бы проверкой роли и пропадал (вариант Б, 30.11) |
| Уже `glm-5.3` или `glm-5.3-flash`, в том числе после шага вниз | До трёх повторов той же связкой с паузами 30, 60, 120 с (в пределах `timeout_s`), без нового шага вниз |
| Иные модели / иные коды частоты | Прежнее поведение: подсказка повторить после паузы без автопереключения |

В `result.json`, журнале запуска и записи `kind: run` при 1302 пишется
`rate_limit_1302_concurrent` — сколько заданий уже шло на том же аккаунте (ключ — квота
аккаунта из roster, напр. `zcode`) в момент отказа; по накопленным данным уточняется предел.

Шаг вниз идёт сразу, без паузы — однако при объявленном ревью (`--reviews` или
`--reviews-author`) замена проходит ту же проверку ревьюера по ADR 0002/0003: у `glm-5.3`
допуска нет (без признаков риска допустимы `glm-5.4`, `agy`, `sol-pi`, с риском — класс Codex
или кросс-семейный ревьюер по ADR 0003), поэтому повтор не начинается, а задание завершается
квитанцией первой попытки (`status: failed`, `reason: rate_limited`,
`substitution_refused: "шаг вниз после 1302 не допущен при объявленном ревью: ..."`). Без
объявления ревью замена на `glm-5.3` выполняется. Если младшая модель тоже отвечает `1302`,
задание не кончается: каждый такой отказ уходит в архив попытки, а следующий повтор идёт на
той же связке после паузы 30, 60, затем 120 с — четвёртый подряд `1302` на ней даёт итог
`rate_limited`.

Итоговая квитанция `result.json` пишется ровно один раз на любом выходе из цикла повторов —
успех, `premature_finish`, квота без лестницы, исчерпание повторов или срока. Попытка повтора
с отложенной квитанцией (снова `1302`, `premature_finish`, квота `limit_retry_safe` без замены)
пару статус+квитанция не пишет: её пишет следующий шаг цикла — архив попытки `attempt-N` при
новом `1302` либо итоговая пара с итоговой причиной. Пара, написанная самим повтором (в том
числе `partial`), итоговой записью не переписывается.

Перед стартом агента действует предел одновременных заданий на аккаунт (`provider_slots`).
Ключ аккаунта — квота аккаунта из roster (`hw_run.quota`, напр. `zcode`), если она задана и не
`none`; иначе — `provider`. Одна квота — один счёт: `glm-pi` (`zai-coding-cn`) и `glm-oc` /
`glm-flash-oc` (`zai-coding-plan`) тратят квоту `zcode` вместе. Для `zcode` по умолчанию **4**
(замер 28.11: при 5 параллельных GLM на одном аккаунте job-example упала с 1302
через 168 с при наличной квоте; 4 — верхняя граница ниже наблюдённого сбоя, не доказанный
безопасный предел). Для остальных аккаунтов предел выключен. Ключ записывается в `request.json`
(поле `quota`); задание старого формата без поля сопоставляется с квотой по `provider` через
roster. Сверх предела задание ждёт в `starting` свободный слот до срока `--slot-wait`
(отдельно от времени старта программы: `start_timeout_s` к ожиданию слота не относится).
По умолчанию 600 с; `0` — отказ сразу, если аккаунт занят; допустимо 0–7200 с, иное значение —
отказ до создания задания. Ожидание не тратит предел работы самой модели: срок задания
(`timeout_s`) и надзор `_supervise` отсчитываются от запуска агента, не от начала задания; у автоповторов то же.
В итоге ожидание названо отдельно (`slot_waited_s`) и в `elapsed_s` не входит.
Пока идёт ожидание, в stderr идёт строка в начале и не чаще раза в минуту: аккаунт,
занято/предел, сколько жду, сколько осталось; отмена во время ожидания действует, как прежде.
Задание пишет `provider_slot_wait`
в `status.json` и событие `provider_slot_wait`; по истечении срока — `reason:
provider_slot_timeout` с полями `account`, `limit`, `concurrent_at_start`, `waited_s`
и строкой в stderr с действием: подождать дольше (`--slot-wait`) или взять другую связку.
`--plan-only` показывает значение ожидания (`journal.slot_wait_s`).
То же ожидание идёт перед повтором, который сменил аккаунт (лестница квоты, шаг вниз):
`request.json` повтора получает `provider`/`quota` новой связки, слот считается по ним, а счёт
и запуск идут под тем же замком задач, что у нового старта; статус повтора остаётся `running`
с `provider_slot_wait`. Повтор на том же аккаунте не ждёт — слот за ним остаётся.
Ожидание не держит замок задач: слоты считаются под ним, пауза между счётами идёт без него, и
запуски других аккаунтов в это время стартуют. Запись ожидания идёт под замком задания — тем же,
что и отмена: отмена во время ожидания не затирается, задание не стартует после отмены.
Переопределение: `HW_RUN_ZCODE_CONCURRENT`.
Сообщение `1308` с датой/временем
сброса даёт `reason: limit`, `limit_reset_date` и `limit_reset_at`. Штамп без пояса — пекинское
время (UTC+8, z.ai/BigModel); блок держится до этого момента, а не до полудня UTC следующих суток
как у Cursor monthly. Признак ищется только в собственных сообщениях программы об ошибке
(pi — `stopReason: error` и итог авто-повтора, opencode2 — события `error`, cursor-agent —
терминальное событие, agy — последний ответ; плюс stderr): вывод инструментов с теми же словами
решает лишь прежнее правило `LIMIT_RE`. Что лимитом не называли и прежде, не называется и теперь.
Живой случай: job-example (z.ai 1302 при четырёх одновременных заданиях GLM,
квота в наличии). Классификатор плагина относит такую квитанцию к `degraded` с меткой
`rate_limited`, а не к окну квоты.

Opus, Sonnet и Haiku в Cursor используют общий `hw_run.quota_pool: cursor-premium`.
Ошибка любого участника блокирует весь запас, но не Composer, Auto и Grok.
Сопоставление использует провайдера и фактический id модели через записи roster
с `quota_pool`, включая id уровней усилия. Старое имя агента не меняет запас.
`hw-run models` показывает причину и дату, а `hw-run suggest` пропускает блоки.

Состояние хранится в `${XDG_STATE_HOME:-~/.local/state}/hw-run/limits.json`
с правами 0600. Запись проходит под flock через временный файл и replace.
Каждая запись содержит дату сброса, исходный job_id и время обнаружения; у z.ai 1308 —
ещё `reset_at` (точный момент). Без `reset_at` блок перестаёт действовать в конце дня сброса
по UTC−12, в 12:00Z следующего дня; с `reset_at` — ровно в этот момент.
Битый или нечитаемый файл означает отсутствие блоков и предупреждение в stderr.
Команда `hw-run limits` показывает действующие блоки.
Если квота вернулась раньше, снимите блок командой `hw-run limits clear cursor-premium`.

Для заблокированной модели `task` берёт первую допустимую запись
`scoring.fallback[task_type]` из roster. Запись имеет вид `агент[:модель]`.
Без `--task-type` implementation использует code, а review использует review.
Роль и режим сохраняются. Отбор замены исключает платные и быстрые маршруты,
в том числе при `--fast-ok`. Усилие сохраняется, если поддержано, иначе берётся ближайшее ниже.
Для модели без уровней усилие не передаётся. Без допустимой замены команда отказывает
с кодом 2 до запуска.

При замене stderr содержит одну строку с причиной и новым агентом.
В request.json и result.json остаётся исходное `requested_model`, а
`substituted_from` содержит исходные агент и модель. Поле `substitution_reason`
содержит причину. Фактические `agent`, `model_key`, `resolved_model_id` и усилие
проверяются обычными проверками runtime, поэтому замена сама по себе не означает mismatch.
Оценка относится к фактической модели. Журнал получает событие `model_substitution`.

При первом обнаружении лимита возможен ровно один повтор с заменой в том же задании.
Для повтора нужны git-папка, пустой ответ и ненулевой код выхода.
Во всём потоке `tools_used` должен быть нулевым или отсутствовать, а событий `tool_call`
не должно быть. HEAD и `git status --porcelain --ignored` до и после должны совпасть.
Если любое условие не выполнено, остаются блок и исходный отказ без повтора.
job_id не меняется, первая попытка хранится в attempt-1, а статус между попытками
остаётся running. Второй отказ разбирает координатор.

## Живые лимиты Orca: отказ до запуска

Перед запуском hw-run сверяет ключ квоты маршрута со снимком Orca
(`orca account list --json`, без обновления; кэш на 60 с). Явный `--agent` на маршруте,
закрытом по живой квоте,
получает отказ кодом 2: `reason: limit`, одна строка `message` по-русски и поля
`provider`, `cause`, `windows`, `windows_total`, `resets_at`, `hint`, `reserve_percent`.
`cause` — ровно одна из четырёх причин:

- `exhausted` — хотя бы одно закрывающее окно исчерпано (у окна `limited` или расход 100 %);
- `reserve` — есть закрывающие окна, но ни одно не исчерпано: остаток ниже запаса
  5 %. Общий флаг провайдера может действовать одновременно и не меняет эту причину;
- `provider_flag` — действует общий флаг провайдера, но ни одно окно не закрывает маршрут;
- `unknown_quota_key` — страховка внутри `assess()` для неизвестного ключа квоты.
  При обычном `--agent` опечатку в roster раньше ловит проверка с отказом
  «roster: некорректный quota».

`windows_total` — число всех закрывающих окон. В `windows` не больше восьми:
сначала исчерпанные, затем по наименьшему остатку в каждой группе; у окна есть
имя, остаток, `exhausted` и `resets_at` (может быть `null`). В `message` остаток
округляется вниз до одного знака (погрешность float меньше 1e-12 сначала
отбрасывается: расход 95.2 даёт «4.8 %»), а за неполным списком следует «и ещё K».
`hint` — допустимая замена из `scoring.fallback` или указание, что её нет.
Пример для `composer-cursor` с заменой из лестницы `code`:

```json
{"status": "refused", "reason": "limit", "provider": "cursor-models",
 "cause": "reserve", "reserve_percent": 5, "windows_total": 1,
 "windows": [{"window": "monthly", "remaining": 4.9, "exhausted": false,
              "resets_at": "2026-11-18T21:00:00+00:00"}],
 "resets_at": "2026-11-18T21:00:00+00:00", "hint": "hydrogen-agy",
 "message": "лимит cursor-models: окно monthly — осталось 4.9 %, запас 5 % (не исчерпан, придержан); сброс 2026-11-18T21:00:00+00:00; замена: hydrogen-agy"}
```

Чего этот отказ не говорит: датированные блоки `hw_limits` (запас
`cursor-premium`, выводимый из текста ошибки, — отдельный механизм, см. выше) и
отказы самой программы после старта (`classify`, автоотметка лимита) этим
изменением не затронуты. Плагин Claude Code выводит поля, прошедшие проверку,
и собирает `message` заново при валидных `provider` и `cause`. Если в квитанции
с `reason: limit` есть `job_id` нового каталога задания этого запуска, плагин,
как и раньше, привязывает задание и возвращает `job_id` с кодом 0; иначе
печатает отказ с кодом 2. `hint` проверяется по форме id агента ядра
(буквы любого регистра, цифры, `._:-`, до 64 знаков).

## Scores: stats / score / suggest

hw-run копит оценки связок «агент + модель + уровень» под тип задачи
(`--task-type code|large|check|review`; без флага implementation → code, review → review)
в одном файле `${XDG_STATE_HOME:-~/.local/state}/hw-run/scores.jsonl` и подсказывает, кого
назначить: `hw-run stats [--repo R] [--json]` — таблица оценок и долей запусков;
`hw-run score JOB --verdict accept|return [--owner good|bad] [--chain ID]` — вердикт ревью;
`hw-run score --reconcile [--days N] [--dry-run] [--gh-limit M] [--json]` — вердикты из
независимого источника: задания-правки с веткой и коммитом сверяются с PR их веток (чтение
`gh pr list`, один вызов на репозиторий+ветка в пределах общего бюджета хоста); `accept` —
последнему заданию слитого PR (`pr_merge`), `return` — более ранним заданиям (`pr_sequence`, не учитывается в оценках до сверки), остальное без записи с причиной;
`status=ok` приёмкой не считается;
`hw-run suggest --task-type T [--returns N]` — подсказка по лестнице из блока `scoring:`
в `roster.yaml`, только печатает. В хранилище нет answer/prompt/stderr_tail/workdir/session_id.
Ключ, метрики, калибровка и порог «мало данных»: `docs/HW_RUN_SCORES.md`.
Бриф ревьюера — `hw-run review-brief --workdir W --base B --sha S [--level strict|normal] [--json]`:
уровень строгого пути по config/strict-paths.yaml этого чекаута (координатор только поднимает)
и текст порога из config/review-threshold.md; форма ответа в брифе — та же грамматика,
которую разбирает hw_verdict.parse_verdict (TruthSource #186, ADR 0001).
Долг заметок ревью: после разбора ответа ревьюера (`hw_verdict.parse_verdict`) координатор дописывает заметки (не блокирующие находки) в постоянную задачу с меткой `review-notes-debt` — `python3 tools/hw-run/notes_debt.py add --repo OWNER/NAME --pr N --sha SHA --stdin` (или `--verdict-file F`), а `count [--json]` отдаёт число открытых заметок для страницы здоровья; повтор той же заметки не дублируется (ключ — sha256 файла, строки и нормализованного текста).

For a reaped owned leader, group existence is checked before each signal; a race remains between the check and signal.

## Проверка после задания

Репозиторий может объявить проверки в файле `.hw-run/check.json`. После задания-правки
(`--task-mode implementation`) с итогом `ok` hw-run сам выполняет объявленные команды
и кладёт итог в `result.json` под ключом `check`. Статус задания и его `reason` эта
проверка не меняет: `ok` остаётся `ok`, а красная проверка видна оркестратору
как предупреждение `checks_red` и поле `check`. Время проверки не входит в `elapsed_s`
задания (по нему считается скорость модели).

Формат объявления — JSON-объект: `commands` — список из 1..10 команд, каждая — список
из 1..40 непустых строк без NUL; необязательный `timeout_s` — общий бюджет на все
команды в секундах, зажимается в [10, 1800], по умолчанию 600. Лишние ключи
игнорируются. Плохое объявление даёт `check.status = "invalid"` с коротким `why`,
ничего не запускается.

Объявление читается ТОЛЬКО из базового коммита задания (HEAD до запуска
исполнителя). Снимок — текст объявления и хеши файлов проверки — hw-run снимает
ДО запуска исполнителя и держит только в своей памяти; повтор задания работает
по снимку первой попытки. После исполнителя git его рабочей папки эталоном не
служит: объекты, индекс и настройки `.git` он мог переписать. Команды из файла
рабочей папки не берутся; подмена файла объявления видна в `declaration_changed`.

Защищён список команд, а не вся проверка. Файлы, которые запускают эти команды
(например `.github/checks/compiles.py`), лежат в рабочей папке исполнителя — их
правка видна в `checkers_changed`, имена — в `checkers_changed_files`. Сверка идёт
прямым чтением файлов против снимка и до запуска первой команды: ловится
закоммиченная и незакоммиченная правка, удаление, смена типа и бита запуска,
подмена каталога ссылкой, файл, который сам возвращает себе исходные байты.
`None` значит «сверить не удалось» (git отказал при снимке, имя с управляющим
знаком, подмодуль, файл проверки — ссылка или не отслеживается git, слишком
большой каталог), это не
«не менялось». Файл, который git хранит через фильтр (перевод строк, LFS),
покажется изменённым.

Чего отметка НЕ ловит — это ловит только независимая проверка, зелёный итог тогда
не доказательство: правку тестов и вспомогательных файлов, которые проверка
подключает сама; новый файл в объявленном каталоге; программы из `PATH`; процесс
исполнителя, оставшийся в фоне и меняющий файлы между сверкой и запуском; запись
в каталог задания. Исполнитель работает от того же пользователя, что и hw-run.

Команды идут по порядку без оболочки; вывод пишется в `check.log` каталога задания
(права 0600, не больше 2 МиБ, дальше одна строка-пометка, остальное отбрасывается,
но труба дочитывается). При истечении срока hw-run посылает группе SIGTERM, ждёт
лидера до 3 с и посылает SIGKILL; итог `timeout`. При отмене или SIGTERM раннеру — тот же
kill, итог `cancelled`. Ненулевой код — `red`, остальные команды не запускаются; все
нули — `green`.

Флаг `hw-run task --no-check` проверку пропускает: в итоге `{"status": "skipped"}`.
Он нужен тому, кто проверяет сам и ограничивает hw-run своим внешним сроком: время
проверки (до `timeout_s`) идёт сверх `--timeout` исполнителя. Так запускает
исполнителя ночной цикл.

Поля `check`: `status` (`none|invalid|green|red|timeout|cancelled|error|skipped`),
`declared_at` (базовый коммит), `head` (HEAD после, или None при отказе git), `dirty`,
`declaration_changed` и `checkers_changed` (bool или None — «сверить не удалось», см. выше),
`checkers_changed_files` (до 5 имён, каждое до 200 знаков, секреты вычищены),
`commands` (сколько объявлено), `elapsed_s`, `log` (путь журнала). Для не-green ещё:
`failed` (номер команды с 1), `failed_argv` (до 200 знаков, секреты вычищены), `rc`,
`tail` (хвост вывода упавшей команды, до 1500 знаков, секреты вычищены). Без объявления
в базе пишется `{"status": "none"}` — это значит «не проверено», а не «зелёное». Просмотрщик
плагина показывает `check` в выводе `result <job>` (без пути журнала), `tail` отдаётся как
недоверенные данные исполнителя, как `answer`. Значение `true` в `declaration_changed`
или `checkers_changed` показывает отличие от базового коммита (в том числе правки
до запуска) или что файл нельзя сверить (слишком большой, не читается): сверка охватывает
распознанные пути из argv и объявленные каталоги и идёт до первой команды. `green` при таких
отметках — не подтверждение: смотреть дифф этих файлов от базы. Хотя бы одно true в этих
двух полях — предупреждение `check_files_changed`; при green, если ни одного true нет,
а хотя бы одно поле есть и равно None («сверить не удалось»), — `check_files_unverified`.

## Runtime: no ceiling, watched for stalls

There is no wall-clock ceiling by default: `--timeout` defaults to `None` in `task` and in
`hw_accept review`. The main loop checks the size of `stdout.txt` + `stderr.txt` on every
poll. Every `PROGRESS_CHECK_S` (30 s), a separate worker samples bounded fingerprints of the
job folder's tree and the working folder's tree, `.git` included (a commit moves `.git/refs`, `.git/logs` and the
index). A growing output or a changed complete tree fingerprint is progress. These signals
are independent: when a tree sample is unknown or truncated, output growth still counts. The fingerprint is
BLAKE2b over sorted relative paths and each entry's inode, size, mtime and ctime, including the
root and directories. Roots may be symlinks: their real paths are resolved and opened once at
supervision start. Walks use the pinned descriptors even if a path is replaced. Inside them the
walk uses `O_NOFOLLOW` and `dir_fd`, follows no symlink and starts no program or repository hook.

The walk is bounded to `TREE_MAX_ENTRIES` (300000), `TREE_MAX_DEPTH` (64) and
`TREE_DEADLINE_S` (5 seconds per tree). An unreadable subdirectory contributes its metadata
and an unreadable marker. An entry or depth limit disables that entire tree signal: changes
anywhere in it are ignored. If both trees are truncated, only output counts, so a silent job can
be stalled even while editing files. Failure to open the root or expiry of
the deadline gives an unknown sample. A daemon thread measures the trees without blocking
cancellation or an explicit timeout; a sample hanging for twice the tree deadline is unknown.
On exit the walk is asked to stop and joined for one second; a stuck system call cannot be interrupted.
While a previous tree measurement thread remains stuck, new measurements are skipped and only output counts.
A continuous unknown period is excluded from idle for at most one stall threshold, after which
it counts as no change. No visible progress for `--stall-timeout` seconds (default 1800,
`0` disables the stall check, though the start check can still watch trees) kills the job with reason `stalled` and integer `idle_s` in
`result.json` and `status.json`. An explicit `--timeout` is an optional fuse (reason `timeout`).
Without an explicit timeout agy receives its required `--print-timeout` of 30 days
(`AGY_NO_LIMIT_S`); this is agy's finite argument, not an hw-run ceiling. Named limitation: an agent from `NO_EARLY_OUTPUT` (agy, cursor-agent) prints
nothing until the end, so in review the watch effectively sees only the job folder (its
overlay writes) and the workdir.

Before each group signal the runner verifies the recorded leader start time. A live leader must
match it; if the leader has exited, every remaining group member must be at least as new as that
leader. Missing start time, an empty group or a read error cannot prove ownership. Unverified
survivors are reported rather than signalled.

## Canonical model registry (`models.yaml`)

A model must be enabled for the selected runtime in `models.yaml`.
The registry combines explicit model records and expanded family recipes.
Explicit disabled, runtime and paid-route restrictions remain in force.
New names accept only their family's model keys. Legacy names keep known runtime overrides.
`--fast-ok` permits a fast mode; the paid-route filter still applies.
`HW_MODEL_REGISTRY` selects another registry; `HW_RUN_ROSTER` selects another roster.
A changed or missing school skill file is a warning, not a refusal.

## Bypass flags

All four programs run in both task modes. An unknown program, or codex/claude, is refused by
`resolve_plan` before any job folder or process exists. Flags (checked against each program's help
on 28.10):

Table for the program argv. It is the same in `implementation` and in `review`: what limits a
review is the environment (bwrap, next section), not the program's own modes.

| Program | Flags that remove prompts and confinement |
|---|---|
| pi | all built-in tools `read,grep,find,ls,bash,edit,write,codemode`, `--approve`, MCP left on |
| cursor-agent | `--yolo --trust --approve-mcps --sandbox disabled`, no `--mode ask` |
| opencode2 | `run --auto`, default agent (`build`), no `--agent`; `--standalone` in review only (30.11) |
| agy | `--dangerously-skip-permissions`, no `--sandbox`, slash commands off |

The old `opencode` (1.x) adapter and the `hw-review` agent are gone; GLM and DeepSeek-free agents
run through opencode2. Codex uses its own route (`codex:rescue` or the project's worker
launcher); Claude uses native subagents. hw-run refuses both by name.


## Дополнительные разделы

- [Изоляция review, права и установка](HW_RUN_SECURITY.md).
- [Проверка модели и уровня, программы и текст школы](HW_RUN_ADAPTERS.md).
- [Школы hw-run: ecc, ub, matt, poteto](HW_RUN_PRESETS.md).
