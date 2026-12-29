# tools — hw-secrets

`hw-ci wait|status [--repo OWNER/NAME] (--pr N | --sha FULLSHA)... [--timeout-min 90] [--out DIR]` бережно проверяет CI одним циклом; коды 0/1/2/3: зелёный/падение/таймаут/ошибка, журналы в `--out`, иначе `$HW_CI_OUT`, по умолчанию `$HOME/.cache/hw-ci`; `status` при низком лимите сразу возвращает 2 без ожидания.

Единый вход в Infisical: один раннер, одна карта проектов, вход только по
universal-auth личности хоста. Значения секретов не печатает никогда:
stdout/stderr несут имена, счётчики и хэши. Замена трёх обёрток с зашитой
картой (`infisical-hw-run`, `hw-infisical`, `hermes-vault-run`).

Запуск: `bin/hw-secrets <команда>` (после bootstrap: `hw-secrets <команда>`).
Карта проектов — первый существующий путь: `$HW_SECRETS_PROJECTS`,
`~/.config/hw-secrets/projects.yaml`, `~/Dev/TruthSource/config/infisical-projects.yaml`,
`~/TruthSource/config/infisical-projects.yaml`; нет ни одного — exit 78.

## Команды

    hw-secrets run --project <alias> --env <env> [--path <folder>] [--no-recursive] [--strict] [--direct] [--require <KEY>] -- <cmd…>
    hw-secrets names --project <alias> --env <env> [--path <folder>] [--inventory]
    hw-secrets check
    hw-secrets whoami
    hw-secrets export-envfile --project <alias> --env <env> [--path <folder>] [--strict] [--direct] [--require <KEY>] --out <file>
    hw-secrets set --project <alias> --env <env> --path <folder> <KEY> (--generate [--bytes N] | --from-file <file> | --from-stdin) [--replace] [--create-folder]
    hw-secrets delete --project <alias> --env <env> --path <folder> <KEY>
    hw-secrets admin bootstrap | identity-create | grant | grant-sync | rotate | delete

- `run` — вколачивает секреты в окружение и exec-ает команду; токен в
  окружение ребёнка не попадает.
- `names` — совместимый список эффективных имён: `requestedPath<TAB>KEY`, значений нет.
  Без `--inventory` первая колонка обозначает область запроса, не фактическую папку:
  рекурсивный результат схлопывает одинаковые имена и может включать imports.
- `names --inventory` — физические пары `secretPath<TAB>KEY`, отсортированные по
  папке и имени. Папки обнаруживаются через `infisical secrets folders get`, затем
  каждая читается нерекурсивно, без imports и personal overrides. Одинаковое имя
  в разных папках остаётся отдельными строками; stderr сообщает только число таких
  имён, без сравнения значений. Это не доказательство дублирования credentials.
  Обход неатомарен и ограничен доступными identity папками (до 1000); пустые папки
  обходятся, но отдельных строк не дают. Обнаруженные ошибки CLI/JSON/обхода: exit 75
  без частичного stdout. Фильтрация папок серверными правами может быть незаметна.
  Некорректный путь: exit 64; прежние login/prod-гейты сохраняют свои коды 76/77.
  Пустая доступная область: exit 0 и пустой stdout. Схема JSON проверена по
  upstream CLI v0.43.129; установленную версию и права list-folders нужно проверить
  до применения. Сам CLI получает значения в памяти процесса; раннер не выводит их.
  Это инвентаризация прямых shared secrets, не карта imports, прав или runtime.
- `check` — по строке на project×env: `<alias> <env>=OK|нет|id-null`.
- `whoami` — identityId из JWT (без проверки подписи) + таблица check.
- `export-envfile` — пишет `KEY=VALUE` (0600, umask 077), печатает только
  `keys=<n> sha256=<hex>`; отказ, если `--out` уже есть и не 0600.

## Recursive по умолчанию

Выгрузка по умолчанию рекурсивная: `infisical secrets --recursive -o json`
(09.09: корень `/` один вернул 14 из 81 ключа). `--no-recursive` — только
указанная папка, через `infisical export` (механика hermes-vault-run).

## Поэтапный переход от first-wins

Существующие вызовы не меняют источник: рекурсивная выгрузка по-прежнему
сохраняет первое вхождение имени. `--path /` с рекурсией **не** означает
«только корень». Менять режим всех потребителей сразу нельзя: им могут быть
нужны ключи из соседних папок.

Новые режимы `run` и `export-envfile` включаются только явными аргументами:

- `--strict`: отказывает с exit 75 и `export invalid`, если в возвращённом
  CLI-массиве имя встречается повторно. Значения не сравниваются; одинаковые
  значения тоже не разрешают коллизию. Порядок строк не влияет на отказ.
  Область и поведение imports/personal overrides остаются прежними, поэтому
  это проверка дубликатов **в результате CLI**, а не полная проверка физических
  источников: CLI мог уже разрешить imports/overrides. Фактические папки
  проверяются отдельно через `names --inventory`.
- `--direct --path /folder`: читает только прямые shared secrets явно названной
  папки, без потомков, imports и personal overrides. Используется
  `infisical secrets --recursive=false --include-imports=false
  --secret-overriding=false -o json --silent --expand=false` (CLI v0.43.129).
  Режим сам включает строгую проверку дубликатов. `--path /` здесь означает
  только корень. Отсутствующий или некорректный абсолютный путь: exit 64 до
  чтения identity. `--no-recursive` рядом избыточен, но допустим.
  Пустой ответ остаётся ошибкой 75. Переменных окружения для включения этих
  режимов или неявного выбора папки нет.

`--require KEY` можно повторять; он допустим только вместе с `--direct`
и явным `--path`. Имена должны соответствовать `[A-Za-z_][A-Za-z0-9_]*`, иначе
exit 64 до чтения identity. После валидации полного экспорта, но **до** смешивания
с окружением родителя, запуска команды или записи envfile, раннер проверяет
наличие каждого обязательного имени именно в выбранной папке. Отсутствующее имя:
exit 75 и `BLOCKED: KEY missing in /folder/dev` (первое имя по алфавиту).
Ошибки CLI, сломанный или полностью пустой экспорт по-прежнему дают `export invalid`.
Это проверка наличия имени: пустая строка считается присутствующим значением,
работоспособность credential не проверяется, значения не сравниваются.
Наличие имени в окружении родителя не заменяет его отсутствия в выбранном экспорте.
Флаг не передаётся в Infisical CLI; неявной переменной окружения для него нет.

Пример source-complete browser Copilot запуска после подтверждения папки:

    hw-secrets run --project hollywool-shopware --env dev \
      --direct --path /shopware-core \
      --require SHOPWARE_COPILOT_ADMIN_USER \
      --require SHOPWARE_COPILOT_ADMIN_PASSWORD -- <cmd…>

Потребитель должен отдельно гарантировать, что после этого не перезапишет пару
из `.env`/`.env.local` или другого источника. Раннер не контролирует изменения,
которые приложение делает после запуска. Без `--require` прежнее поведение
выбранного режима сохраняется.

Оба режима проверяют весь ответ до запуска команды или записи envfile.
Ошибка CLI (даже при валидном JSON), повреждённый JSON и неверные записи дают
exit 75 без тела ответа, значений или частичного вывода. Старый envfile при
ошибке чтения/валидации не заменяется. Прод-гейт и протокол входа не меняются.
`run` по-прежнему наследует окружение процесса; выбранные ключи перекрывают
одноимённые переменные, session token удаляется. Это **не** очистка всего
окружения и **не** проверка наличия всех ключей приложения. Если нужного ключа
нет в выбранной папке, оставшаяся одноимённая переменная родителя не считается
доказательством наличия ключа в Infisical. `export-envfile` содержит только
выбранную проекцию. Старый формат `KEY=VALUE` и механизм записи здесь не
переделываются: это не универсальное экранирование для shell/systemd, особенно
для многострочных значений; ошибки/конкуренция во время самой записи требуют
отдельной проверки и не входят в гарантию сохранения при отказе валидации.

Порядок миграции: найти точный project/env/path и список требуемых ключей каждого
потребителя по метаданным; установить авторитетную папку для повторяющихся имён;
проверить отсутствие зависимостей от других папок/imports/overrides; затем
перевести один потребитель на `--direct` и проверить его работу. Для составных
потребителей пока сохранить прежний режим: этот патч не добавляет объединение
папок или per-key bindings и не выбирает победителей за владельца.
Нельзя включать `--strict` на известной коллизии, ожидая сохранения доступности.

Пример после проверки состава ключей конкретного потребителя:

    hw-secrets run --project hollywool-shopware --env dev \
      --direct --path /shopware-core -- <cmd…>
    hw-secrets export-envfile --project hollywool-shopware --env dev \
      --direct --path /shopware-core --out /run/hw/shopware-core.env

Это механизм постепенной миграции, а не завершённая очистка хранилища. Патч не
удаляет/перемещает секреты, не меняет потребителей и не устанавливает strict
режим по умолчанию. Схема flags подтверждена исходниками CLI; внедрение требует
отдельной проверки реально установленной версии и runtime-потребителей.

## Утренние страницы: morning_report

`python3 tools/morning_report.py [--out DIR] [--night FILE] [--now EPOCH]`

Одна страница на каждого оркестратора за сутки и одна на ночную смену,
Markdown по-русски, простыми фразами. Читает только существующее состояние:
задания hw-run (`$XDG_STATE_HOME/hw-run/jobs`, оркестратор — поле owner,
окно 24 часа), сессии с доски hw-board (необязательно) и итог ночной смены
из JSON в `--night` (словарь `night_shift.run_shift`; поле `shop_down: true`
означает упавшую витрину; отдельной проверки доступности в репозитории нет).
Вывод — `--out` или `$XDG_STATE_HOME/hw-morning/<дата>/`. Сигнал владельцу
только при упавшем магазине: файл ALERT рядом со страницами, отметка в странице
и код выхода 3. Юнит падает, его `OnFailure=hollywool-hw-work-failure@%N.service`
(тот же контур хоста, что у `hw-run-night`) будит владельца; иначе код 0.
Таймеры и юниты не ставит: включение — отдельное решение владельца.


## Расписание ночи

Ночные дела запускает не GitHub schedule (он задерживал и терял запуски), а
локальные systemd-таймеры; ставит координатор после слияния, воркер хост не трогает. Порядок ночи (Europe/Paris):

| время | таймер | что делает |
|-------|--------|------------|
| 23:30 | `ci-night-shift` | ночная смена shopware; итог — `$XDG_STATE_HOME/hw-morning/night.json` |
| 00:00 | `hw-run-night` | ночной цикл улучшения hw-run; отчёт — `$XDG_STATE_HOME/hw-run/night/<дата>/REPORT.md` |
| 01:00 Paris | `hw-nightly-dispatch` | Run both nightly shards and report independently of public CI |
| 07:05 | `hw-run-duties-check` | доставка тревог сторожа регулярных дел, накопленных за ночь |
| 07:10 | `hw-night-verdict` | утренняя строка итога последней закрывшейся ночи (GitHub, ci-night-shift, hw-run-night) в сток реестра дел |
| 10:00 | `hw-night-verdict` | повтор той же строки: прогон, идущий в 07:10, к этому времени обычно завершён |

Ключ ночи — дата утра, когда окно [23:00, 07:00) закрывается: 23:30 10.12 и
01:00 11.12 — одна ночь «2026-12-11». Квитанция запуска —
`~/.local/state/hw-night/agents/id-<id репозитория в GitHub>/<ночь>.json` (одна база для таймера и ручного запуска) (0600): второй dispatch той же
ночи ничего не запускает. Итог прогона виден в GitHub Actions
(`nightly-full-tests`) и в утренней строке. Установка юнитов —
`orchestration/systemd-user/install_night_agents.sh` (по образцу
`install_hw_run_night.sh`, заменяемые юниты сначала сохраняются).

### Interrupted nightly checks

Each of the two GitHub nightly jobs writes private progress inside its own temporary directory.
After a genuine execution timeout the job can acquire a new permit and continue once inside
the original combined time allowance. The Paris window is checked again. A test failure,
admission timeout, journal write error or lack of new passes cannot trigger this retry.
A gap of five minutes without a new pass at the limit is treated as a possible hang.
The job remains red and saves the completed work. On a progressing shard the interrupted
case runs again. The timeout stays in the job log and is also surfaced in the job summary,
even if the continuation succeeds. Without confirmed process cleanup the job fails
and does not retry or publish a journal that may still have a writer.
The morning verdict reflects the final job result. Waiting and execution are
reported separately. Look for `Night progress` with the planned, restored and remaining counts.

A timed-out job with usable progress exports only opaque case hashes for seven days.
A rerun of the same workflow run can read the previous attempt for that matrix index.
The revision, workflow, repository, dispatch ID, shard, runner environment, Python,
installed packages and ordered collection must agree. Only clean setup, call and teardown
count. Missing or invalid evidence runs the full selection. A hard runner loss before upload
can lose the private journal. A new dispatch always starts fresh. Never infer a green night
from a checkpoint. The morning verdict still requires all mandatory jobs on the verified
attempt. A rerun of a single job alone may leave that verdict incomplete.

### Morning report

With HW_NIGHTLY_BATCH set, check six enabled and active timers before remote
queries. Prefer run-status.json v1 and fall back only when absent to REPORT.md under
~/.local/state/hw-run/night on this host. A missing boot history can be
recovered from that report. A failed or running service keeps its status.
Incomplete iterations, rollbacks and failed regular duties stay visible.
A successful cycle does not establish that a proposed fix shipped.

Утренняя строка итога ночи — `orchestration/night_verdict.py` (задача #806):
читатель без состояния, ничего не пишет и не помнит прошлых строк. За
последнюю закрывшуюся ночь читает запуски `nightly.yml` на main в
hollywool-agents, shopware и hollywool-ru. Зелёный запуск GitHub:
status == completed И conclusion == success — общий итог самого GitHub,
он покрывает непрочитанные страницы, дубли имён и расхождения счётчиков —
И каждое обязательное имя (window-check, full-suite (1/2), full-suite
(2/2); route / route, nightly-full; nightly-full) присутствует среди
заданий выбранной попытки с conclusion success (ловит пропущенный skipped
набор при зелёном итоге запуска: skipped — «пропущен», нет обязательного —
«нет задания <имя>»; итог запуска не success — «провален» с этим итогом);
запись запуска в окне без положительного int id, created_at без явного
пояса, нецелый run_attempt или два запуска с одинаковым максимальным
created_at — неизвестно; у hollywool-ru нет запуска в окне — «не
подключён ночной запуск» (его nightly никто не запускает по расписанию:
cron ни разу не срабатывал, таймер запуска ставится только для
hollywool-agents): это НЕ зелёное — его тесты ночью не проверены. `night.json`
ночной смены shopware (весь сбор — под call_timeout(), чтение отдельным
потоком с join(timeout), не дождались — «нет времени»; нет файла —
«нет файла», а не «прогон отсутствует»: о самом прогоне сказать нечего;
ночь файла — по полю `started_at` — только
датой-временем со временем и явным смещением, пишет night_shift_run, — а
не по mtime; верхние repo и sha обязательны: непустая строка и 40 hex)
и итог `hw-run-night.service` (ок — старт в окне ночи, и
«ещё идёт» только для старта в окне: старт вне окна — «нет данных о
ночном запуске», даже если юнит активен; после ветки running — сначала
явные признаки отказа: Result не success, ExecMainCode не 1/CLD_EXITED
или ExecMainStatus != 0 — провален (снимок после reset-failed с
Result=success и ExecMainStatus=1, старт и выход в одну секунду — тоже);
только потом метки выхода как условие зелёного; ок — ActiveState
inactive, выход
после старта, Result=success, ExecMainCode=1 (CLD_EXITED) и
ExecMainStatus=0). Любой источник собирается под
одной обёрткой: любое исключение (включая RecursionError, не-UTF-8,
не-JSON) — неизвестно источника с типом ошибки, остальные источники
собираются, строка доставляется. Граница доверия: night.json пишет
только наш night_shift_run через json.dump, ответы GitHub считаются
внутренне согласованными; повтор ключей в JSON и подобная порча — вне
цели. Собирает одну строку, очищает её перед стоком (управляющие символы
— пробелом, длина до 1500; каждый компонент ограничен: detail и ссылка —
до 200 знаков, общая обрезка не съедает следующие источники) и
доставляет в сток реестра дел (карточка
Orca, `--unread`) под общим со сторожем дел замком `sink.lock`, как
сторож дел. «Ночь <дата>: всё зелёное» или «Ночь <дата>: НЕ зелёное —
<имя>: <статус> [ссылка]». Не зелёная строка — не ошибка юнита
(тревога — сама строка): код 0, если доставлена; 1 — сток отказал; 2 —
собственная ошибка программы. Общий срок программы — 240 с
(TimeoutStartSec юнита 5 мин); одна функция call_timeout() =
min(30, deadline - 60 - now) — таймаут каждого вызова сбора, включая
каждую страницу; если она <= 0 — вызов не делается, источник неизвестно
«нет времени»: на доставку остаётся не меньше 60 с, строка всё равно
доставляется (доставка получает исходный deadline, остаток
пересчитывается перед замком, show и set).
Обещание доставки — точное, не гарантия: две попытки по расписанию
(07:10 и 10:00) плюс OnFailure юнита при отказе стока (код 1); если обе
попытки пропущены и к включению хоста закрылась следующая ночь, строка за
прошлую ночь не придёт и сигнала об этом нет. Пропущенные более старые
ночи строкой не отчитываются. Ручная проверка без
доставки: `python3 orchestration/night_verdict.py --print`.

## Идентичности

- обычные команды: `~/.config/hw-secrets/identity` (override `HW_SECRETS_IDENTITY=<путь>`);
  нет файла, но есть `~/.infisical-identity` — разовый fallback и одна строка предупреждения;
- `admin *`: `~/.config/hw-secrets/admin-identity`; каждый вызов дописывает строку в
  `~/.local/state/hw-secrets/admin.log` (время, user@host, подкоманда, аргументы, статус).

## Коды выхода

| код | смысл |
|-----|-------|
| 64  | usage, неизвестный alias/env (печатает известные) |
| 69  | файл идентичности отсутствует или нечитаем |
| 73  | `set`: ключ уже есть, а `--replace` не задан (ничего не записано) |
| 74  | `set`/`delete`: запрос к API не прошёл (только HTTP-статус) |
| 75  | export failed / кривой JSON («export invalid», тело не печатается) |
| 76  | логин не удался (только HTTP-статус) |
| 77  | `prod` без `HW_SECRETS_ALLOW_PROD=1` |
| 78  | карта проектов не найдена или `id: null` |

## Юнитам: export-envfile

Юнит не хранит .env в репозитории и не читает секреты в свой лог:

    hw-secrets export-envfile --project hollywool-shopware --env dev \
      --path /shopware-core --out /run/hw/shopware-core.env
    # SetEnvironmentFile=/run/hw/shopware-core.env в unit + EnvironmentFile=

## Запись секретов: set и delete

`set` создаёт или (с `--replace`) заменяет один ключ; значение берётся из `--generate`
(`secrets.token_urlsafe`, 48 байт по умолчанию), из файла `--from-file` (первая строка,
файл только 0600 и свой) или из stdin. Значение не попадает в argv и не печатается;
после записи ключ читается обратно и сверяется в памяти. `--create-folder` создаёт
недостающие папки пути. `prod` требует `HW_SECRETS_ALLOW_PROD=1`. Каждая запись и
удаление дописываются (без значения) в `~/.local/state/hw-secrets/set.log`. `delete`
удаляет ключ и проверяет, что его больше нет.

### Proposed selected-key multi-folder run (offline, not deployed)

`run --source /folder:KEY[,KEY]` is repeatable and additive to the existing runner.
It replaces the single-source flags for that invocation, implies direct/strict
reads, and requires every selected value to be present and nonempty before exec.
Each name and normalized folder may occur only once. Only the selected names are
injected; unrelated folder records cannot overwrite the child environment. Legacy
invocations are unchanged. `INFISICAL_TOKEN` cannot be selected and is stripped
from the executed child as before. No envfile export mode is added.

Approved dev daily-proof invocation (the five-name binding is an invocation of
the approved canonical map, not another configuration registry):

```sh
hw-secrets run --project hollywool-shopware --env dev \
  --source /shopware-core:SW_API_BASE,SW_CLIENT_ID,SW_CLIENT_SECRET \
  --source /sendcloud:SENDCLOUD_PUBLIC_KEY,SENDCLOUD_SECRET_KEY \
  -- python3 scripts/daily_money_proof.py
```

The same project/environment and login are used for both reads. Imports, recursion,
secret overriding and expansion are disabled by the existing direct exporter.
This proves the selected-source contract only to the extent that the pinned CLI
honors its direct-read flags; it is not independent attestation of server behavior.

Inherited values cannot rescue missing selected names because validation uses each
source dictionary before creating the child environment. Selected nonempty values
then replace inherited names, so the current consumer's `.env` and `.env.local`
`setdefault` loader cannot change those five names. Unmanaged environment/config is
preserved and carries no vault-provenance claim. This is not an environment sandbox.

The consumer is not edited here: launching it without this command still permits
its existing fallbacks. Its actual dev launch binding and prevention of bypass must
be reviewed/tested separately before adoption. No production binding changes.

## gh-ledger: общий журнал обращений к GitHub

Лимит 5000 REST-запросов в час общий для всего хоста, а кто его тратит,
было не видно. `gh-ledger exec -- <аргументы gh>` запускает настоящий gh
прозрачно (stdin/stdout/stderr, TTY, код выхода, сигналы) и дописывает одну
строку JSONL на вызов: `ts`, `caller`, `job` (HW_RUN_JOB_ID или null),
`unit` (systemd-юнит из /proc/self/cgroup), `chain` (comm до 4 родителей по
/proc/<pid>/status, через «>»), `agent_pid` (PID ближнего предка с comm
claude/codex/pi, а если такого нет — node/python3; обход до 16 предков,
не сам gh-ledger), `cwd` (basename рабочего каталога, до 64 знаков),
`repo` (basename git toplevel или `--repo`),
`cmd` — только имена подкоманд и нормализованный путь api
(`api GET /repos/:o/:r/actions/runs/:n`; числа → `:n`, sha → `:sha`,
query отброшен; путь api — первое позиционное слово после разбора флагов,
прошедшее барьер «похож на путь» (без пробелов и «=»), иначе `<?>`; метод —
по `-X/--method` (склеенные формы `-XPOST`, `--method=DELETE` и кластер
`-iH` понимаются), только из белого списка GET/POST/PUT/PATCH/DELETE/HEAD,
иначе `<?>`; иначе POST при наличии `-f/-F/--input`, иначе GET; второе слово не из белого списка команд/подкоманд
gh записывается как `<?>` — имя расширения или значение не попадает в журнал),
`rc`, `duration_ms`. Значения флагов (`-f`, `--body`, `--jq`, `-i` — булев,
токены) в журнал не попадают никогда. Ошибка записи журнала молча
проглатывается и не ломает вызов; flock на дневной файл берётся не дольше
~2 с (LOCK_NB в цикле), потом запись пропускается. Открытие журнала не
ждет никогда: если под именем дневного файла FIFO, симлинк или каталог —
запись молча пропускается (lstat + O_NONBLOCK, ENXIO гасится). Раз в 60 с фоном снимается
`gh api rate_limit` (лимит не тратит) — строка `kind=limit` с
`core_remaining`, `core_reset`, `graphql_remaining`.

Журнал: `HW_GH_LEDGER_DIR`, иначе `~/.local/state/hw-gh-ledger/<ГГГГ-ММ-ДД>.jsonl`
(дата UTC, запись под flock, O_APPEND). `caller` для top — `job`, если задан наряд;
иначе «<unit или -> <agent_pid> <cwd>» (например, «orca-worker.service
3305923 hollywool-ru»): юнит у всех сессий хоста один, и без наряда их
различает пара agent_pid + cwd, а не юнит. Из /proc читается только
status (Name, PPid); argv, cmdline и environ не читаются никогда.
Настоящий gh: путь из `HW_GH_REAL`, если это не наш собственный шим/обёртка
(иначе рекурсия — такой путь игнорируется), иначе файл `gh-real` рядом с шимом gh
из PATH (при установке настоящий бинарь переименован именно так), иначе
первый `gh` из PATH, не являющийся нашим шимом. Страховка от зацикливания:
дочернему gh передаётся `HW_GH_LEDGER_DEPTH=1`, и повторный вход в обёртку
сразу exec-ит настоящий gh без журнала (или выход 127 с понятной строкой).

    gh-ledger top [--since 1h]

До 20 строк: вызовы по caller с топ-3 командами и скоростью «N/мин»
и «core N» (сколько из них тратят REST core) за окно --since;
«ЛИМИТ core: потрачено ~N, через gh ~M, мимо gh ~K (P%)» — падение
core.remaining между снимками против вызовов gh, которые тратят core;
считается по окнам одного `core_reset`, вызовы берутся только с меткой между
первым и последним снимком окна, окна с одним снимком не входят, окна
складываются; нет ни одного окна с двумя снимками — «нет данных», не 0
(`graphql_remaining`/`graphql_reset` в снимке — GraphQL-команды `pr`/`issue`/`repo view`/`repo list`/`label list`,
`api graphql`, REST-`search` и `api rate_limit` core не тратят, `label create`
и `auth status` тратят). При ненулевом остатке строка называет MCP github-gh
и runner возможными, но не подтверждёнными источниками: оценка не доказывает,
какой процесс или токен потратил лимит; возможны и ошибки оценки вызовов gh;
«graphql: потрачено ~N, вызовов gh M» — падение graphql.remaining по окнам
`graphql_reset` (старые снимки без него не считаются; тогда только число вызовов); «ОПРОС: caller cmd [repo] N раз, шаг ~X с» — один caller+команда+repo
чаще 10 раз с шагом меньше 120 с.

### Установка шима (координатор)

1. Запустить `./install/bootstrap.sh` из чекаута репозитория: карта MAP ставит
   симлинк `bin/gh-ledger` → `~/.local/bin/gh-ledger` (или явно:
   `ln -s "$PWD/bin/gh-ledger" ~/.local/bin/gh-ledger`). Проверить:
   `~/.local/bin/gh-ledger top` отвечает.
2. Переименовать настоящий бинарь: `mv ~/.local/bin/gh ~/.local/bin/gh-real`.
3. Положить шим на его место:
   `cp bin/gh-shim ~/.local/bin/gh && chmod +x ~/.local/bin/gh`.
   Явный путь можно задать и через `HW_GH_REAL=~/.local/bin/gh-real`.

Шим без установленного gh-ledger не ломает gh: вызов уходит прямо в `gh-real`
рядом с шимом (или `gh-real` из PATH), просто без строки журнала. То же —
если gh-ledger найден, но не запустится: нет python3 или лаунчер не исполняем
(шим проверяет это перед exec).

### Откат

1. Одной командой: `mv ~/.local/bin/gh-real ~/.local/bin/gh` — шим затирается,
   gh снова настоящий (`gh --version`).
2. При полном откате удалить симлинк `~/.local/bin/gh-ledger`; записи манифеста
   убрать вместе с кодом. Журнал `~/.local/state/hw-gh-ledger/` можно оставить —
   это просто данные.

Накладные расходы обёртки ~60 мс (старт Python); сам gh отвечает не быстрее
~110 мс, поэтому на фоне вызова это незаметно. Тест
`test_overhead_soft` помечает превышение 50 мс как skip с указанием факта.

## Слияние по свидетелям: hw-review и hw-merge (П9)

Решение опирается на квитанцию независимого ревью и CI того же SHA. По умолчанию
`hw-merge` только показывает решение.

```sh
hw-review --repo . --brief ../brief.md --reviewer codex --author-job JOB --review-risk security
hw-merge --repo . --pr N --author-job JOB --review-risk security
```

- Указывайте `--author-job` для каждого задания `hw-run`, которое внесло правку.
  Проверяются модели из квитанций всех попыток, замен и смен. Если у запущенной
  попытки нет наблюдения модели, инструмент отказывает. `--author-family`
  предназначен только для авторов вне `hw-run`: он добавляет их семейства, но
  не заменяет квитанцию указанного задания. Доступные семейства: `gpt`, `gemini`,
  `claude`, `glm`, `deepseek`, `grok`. Git не сообщает, какая модель правила код.
- Если задание правило файлы, а коммит сделал координатор, указывайте то же
  `--author-job`. Оно принимается, когда само коммитов не делало и в проверяемой
  ветке есть коммит, сделанный после его конца.
- Для high-risk работы без GPT-авторов подходят `codex` и `sol-pi`. Если
  среди авторов есть GPT, первым выбирают `claude-opus`. Для запасного
  `gemini-4-neon` указывают `--opus-unavailable`, если Claude не входит
  в список авторов. Любое совпадение семейства ревьюера с семейством автора
  запрещено, даже если у правки несколько авторов.
- Codex запускается напрямую с `exec -s read-only -C REPO -c approval_policy="never"
  --json -o FILE -`. Бриф идёт на stdin. Ограниченный запуск использует
  песочницу `hw-run` и отдельный слой состояния. Файл последнего ответа,
  события stdout и родной журнал должны назвать один ответ. Все ходы журнала
  должны подтвердить рабочую папку, одну GPT-модель и отсутствие запросов
  разрешений. Родной журнал копируется до удаления слоя. Плагин Claude не нужен.
- Claude Opus работает с инструментами `Read`, `Grep` и `Glob`, без оболочки,
  сетевых инструментов и помощников. Инструмент строит снимок из объектов Git
  и передаёт diff и SHA в запросе. Проверяется исходный поток Claude, включая
  модель каждого сообщения и разрешения. Подробности в ADR 0006.
- `sol-pi`, `agy`, `gemini-4-neon` и `glm-5.4` используют режим review
  в `hw-run`. GLM работает через отдельный процесс OpenCode
  (`glm-oc`, `--standalone`), а не фоновый сервис. `hw-review` передаёт
  `--review-author-families`, риск и отметку о недоступности Opus в `hw-run`.
  При отказе квоты раннер не подменяет исполнителя; автоповтор и смена модели
  отключены для этих запусков. Pi подтверждает модель и провайдера событиями
  ассистента, AGY читает метаданные генерации и исполнителя, OpenCode читает
  сообщения ассистента из экспорта своей сессии. Раннер экспортирует факты до
  очистки слоя. `hw-review` сверяет их с журналом, сессией и read-only
  монтированиями чекаута и общей папки Git. Без этих доказательств квитанция
  не выдаётся. Контракт описан в
  [спецификации Wave C](../.scratch/multi-orchestrator/wave-c-review/spec.md).
- `--repo` должен указывать на чистый чекаут ветки без отслеживаемых
  подмодулей, скрывающих правки флагов индекса и настроенных clean-фильтров.
  После ревью проверяются чистота, HEAD и ответ. Квитанции и их доказательства
  лежат в `HW_REVIEW_STATE` (обычно `~/.local/state/hw-review`) и доступны
  тому же пользователю. Они защищают от ошибки, но не от его сознательной
  подделки. Связанные worktree одного репозитория видят те же квитанции.
- Днём [07:00, 23:00) Europe/Paris третий и следующие круги ревью ветки не
  запускаются: после двух ВОЗВРАТОВ на коммитах `origin/main..HEAD` запуск
  отказывает до вызова ревьюера (код выхода 2). При каждой квитанции ВОЗВРАТ
  hw-review пишет отметку в каноническую папку
  `~/.local/state/hw-review/<repo>/returns/<sha>` — домашний каталог берётся
  из учётной записи (`pwd.getpwuid`), а не из переменной HOME, и отметка
  пишется после успешной записи самой квитанции: упавшая публикация квитанции
  дневной счёт не увеличивает. Дневной счёт читает только эти отметки — от
  переданной папки квитанций (`--state` / `HW_REVIEW_STATE`) он не зависит:
  подмена папки счёт не обнуляет и не прячет. Нет `origin/main` — днём тот же
  отказ с кодом 2 (`git fetch origin`), и так же для shallow-копии; ночью
  предела нет. Квитанции ВОЗВРАТ, выданные до установки #869, отметок не имеют
  и в дневной счёт не входят: в первый день после установки ветка может
  получить ещё до двух дневных кругов. `--day-override
  ПРИЧИНА` обходит предел только вместе с `--review-risk` из prod, money или
  customer_data и пишется в квитанцию (поле day_override).
  `--owner-request СЛОВА` снимает предел при любом риске, если владелец сам
  попросил дневной круг этого ревью; его слова дословно пишутся в то же поле с
  меткой «просьба владельца:». Агент сам себе такую просьбу не выдаёт.
  Подлинность слов команда не проверяет — их сверяют по квитанции. Метка занята:
  `--day-override`, начинающийся с «просьба владельца:», отклоняется с кодом 2
  в любое время, в том числе ночью.
- На время ревью git-каталог рабочей копии держит открытым `hw-review.lock`
  с эксклюзивным flock ({sha, started_at} в файле — только для сообщения:
  занятость решает flock, а не содержимое); замок снимается закрытием файла
  — в finally или смертью процесса, «мёртвого замка» нет. Второй запуск
  hw-review в занятой копии отказывает до ревьюера: дождись конца или
  запусти его из другой рабочей копии.
- Ревьюер читает не копию автора, а временную `.hw-review-<pid>-<sha>-<id>` рядом с
  основной копией репозитория: detached worktree ровно на проверяемом коммите.
  Во время ревью в своей копии можно коммитить и переключать ветки (#877).
  Копия удаляется после ревью. Если в ней появились файлы (и игнорируемые),
  правки, коммит или ветка, hw-review её оставляет и печатает путь. Копию
  убитого процесса никто не убирает сам: следующий завершённый запуск
  напомнит о ней и напечатает команду удаления.

`hw-merge` выполняет все вызовы `gh` в указанном репозитории. Он принимает
только PR в `main`, проверяет обязательные CI из `.github/merge-gate.toml`
и повторно проверяет сохранённые доказательства. Новая квитанция применяется
к своему SHA, а после «Update branch» (#866.5) переносится на новый head, пока
собственный дифф PR не изменился (patch-id) и в ветку после ревью вливали только
main. Старые квитанции без указания авторов и риска читаются по прежним правилам,
включая перенос через механический merge и особые случаи удалённого журнала Codex
из #712. Если при проверке явно заданы авторы или риск, старая квитанция не считается
их подтверждением.

`--apply` повторно проверяет CI и SHA перед `gh pr merge --squash
--match-head-commit SHA`. `--override "причина"` требует двух возвратов
на разных SHA этой ветки и не отменяет проверок CI. Защиту ветки на GitHub
инструмент не меняет.

Очередь на слияние. Main принимает только свежую ветку, поэтому чужое слияние
обесценивает идущий CI. Займите место до обновления ветки:

```sh
hw-merge --repo . --pr N --hold sh -c '
  gh pr update-branch N; sleep 30
  hw-ci wait --sha "$(gh pr view N --json headRefOid -q .headRefOid)" &&
  git fetch -q origin && hw-merge --repo . --pr N --apply <те же ключи>'
```

`--hold` ждёт замок и держит его, пока работает команда; код возврата — её.
Пока место занято, `--apply` другого PR отказывает и называет держателя,
свободно — работает как раньше. Замок один на репозиторий для всех копий на
этом хосте (`~/.local/state/hw-merge-queue/`), ядро снимает его со смертью
держателя; уже начатого им слияния новый держатель дожидается. Обновление
ветки, ожидание CI и повторы — дело команды. Срока у
места нет: зависшую команду видно по номеру процесса в отказе. Строгий порядок
ожидающих не обещан; слияние мимо hw-merge замок не видит.

Доверенная проверка закрытого манифеста (круг 2): когда в текущем
`origin/main` есть `manifest.private.yaml`, hw-merge собирает итоговое
дерево слияния (`git merge-tree --write-tree`; конфликт — отказ), собирает
нужные проверке файлы по точным blob (`ls-tree -r -z` и `cat-file blob`,
не `git archive` — тот учитывает export-ignore/export-subst из head),
записывает поверх них код проверки из origin/main
(`.github/checks/manifest_sha.py` и `install/manifest_io.py`) и запускает
его `python3 -I -S` с `HW_SPLIT_SIDE=private` в собранном дереве. Код из
head не исполняется никогда. Записи `path` в манифестах — только обычные
файлы дерева: симлинк, подмодуль, `..`, абсолютный путь или отсутствие
файла — отказ. Применимость решается по актуальному origin/main, а не по
merge-base: старая ветка с чистой базой защиту не обходит. Первое введение
(в origin/main закрытого файла ещё нет, в дереве слияния есть) проверяется
тем же кодом main: если тот закрытого файла ещё не знает, отказа нет, а
hw-merge пишет заметку о первом введении. Перед `--apply` SHA base и head
перечитываются: изменились после проверки — остановка без слияния.

Известное ограничение: слияние в обход hw-merge (`gh pr merge` руками,
веб-интерфейс GitHub) доверенную проверку закрытого манифеста не проходит;
правила GitHub при этом не меняются, границей доверия остаётся только
запуск `hw-merge --apply` на хосте.

## horcachat: потолок оркестраторов (правило владельца 11.12)

В одном репозитории (один git common dir, все его worktree вместе) открыто
не больше одного оркестратора каждого семейства (claude, codex,
antigravity). Правило применяется ТОЛЬКО в эстафете `bin/horcachat`
(круг 5: новые сессии-оркестраторы в репозитории порождает она — реплей
транскриптов 04.12 показал 30 сессий Codex в shopware, все запущены
шаблоном «Продолжи работу по эстафете»); прямые запуски через интерфейс
Orca и команды оболочки не ограничиваются — разбор команд в хуке вёл в
бесконечные круги ревью и убран.

Перед запуском нового чата horcachat спрашивает
`tools/hw-run/wrap/orchestrator_cap.py` (`cap_decision`): место занято —
код 3, чат не запускается и владение не передаётся; квитанция называет
адресатов и готовую команду `hw-peers send --kind handoff [--include-idle]
<id>` — только для адресатов, прошедших `hw_peers.send_preflight` (ровно
те проверки, что hw-peers send до фактической отправки); без прошедших —
«поставь задачу в очередь репозитория (GitHub issue) или продолжи сам»;
единственная занятая — сама сессия — «оркестратор этого семейства здесь ты
сам, продолжай в этой сессии»; долгий текст эстафеты (больше 1500 байт) —
файл под `$XDG_STATE_HOME/hw-run/horcachat/`. Проверка не удалась — одна
строка предупреждения в stderr и прежнее поведение (запуск); `--dry-run`
показывает поле cap. Правило про нагрузку, не про безопасность: проверка
идёт по снимку сессий Orca (working всегда, done — пока не старше 7200 с),
не замок, и fail-open.

### Review-first rollout

The default rules above apply until the integration branch enables
`background_tests = true` in the merge gate. With an unchanged policy and
a verified approval, hw-merge and hw-run next treat tests, tested-receipt,
check, wait-preview and public-ci as advisory. Missing and failed tests still
need follow-up. Keep guards and export-guard blocking. When export-guard is
mandatory, push-preview is also advisory unless explicitly required.
The export workflow still enforces its own checks before publishing.
Observe and next use local origin/main. Apply checks the server again.

Before setting BATCH_PRIVATE_TESTS to nightly, verify the installed
hw-nightly-dispatch.timer at 01:00 Europe/Paris and the morning report.
Keep the public main workflow running after export as the durable result
when a preview is cancelled. Only replace test status requirements after
confirming guards and export-guard are required from GitHub Actions.
Use the existing nightly workflow dispatch for urgent full runs within
approved runner limits. Record a failure with its run and SHA, retest the
affected case and check the next full run, including unfinished work.

To restore per-change tests, remove BATCH_PRIVATE_TESTS first, restore
the saved GitHub checks after verifying new runs, then revert the policy.
Restore the previous timer state last.

For hollywool-agents, dispatch can reuse yesterday's receipt only when main
is unchanged and the latest nightly run, exact attempt, window check and
both shards are verified successful on that SHA. The morning report reads
the receipt and checks GitHub again. Missing evidence at dispatch means a
normal full run. A missing or invalid receipt in the morning never counts
as coverage. Other repositories retain their own nightly contracts.

For the Python matrix, enable the same flag only after proving the complete
nightly job list and the morning report. The supported PR sets require `security` and
`test (3.13)`, with or without `test (3.12)`. Preserve both Python versions
on the full suite. Security must always succeed. Only the configured matrix
tests can run asynchronously, and only on ordinary
paths under the unchanged main ci_classes.txt with main included in HEAD.
Unknown paths, rule edits, renamed risky files and stale bases require the
full checks. Revert the flag to require the complete matrix again.

Both existing systemd services must enable HW_NIGHTLY_BATCH together.
Keep the operator inventory private (mode 0600 under ~/.config/hw-run in
nightly-repos.json). Use the actual reusable workflow job names, including
the `suite / ` prefix, as a string or a list of mandatory names per repository.
Restore the previous string-only inventory before rolling back matrix support.
