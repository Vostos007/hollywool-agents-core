# install/ci — свои раннеры CI, сторож очереди и хук раннера

## Как работает CI (решение владельца 24.11)

Облачный CI — крайняя мера, а не основной канал; облачные минуты — деньги
владельца, свои раннеры (agents-linux-work-1/2) бесплатны. Бюджет повышается
по мере исчерпания, безлимита нет.

- По умолчанию (переменной CI_RUNNER нет) все задания ci.yml идут на своих
  раннерах `[self-hosted, hollywool-agents]` — 0 облачных минут.
- Облако `ubuntu-latest` включается только переменной репозитория
  `CI_RUNNER=cloud`. Переменные CI меняет только владелец.
- Ветки `hh/*` и запуски из форков — CI не запускается вовсе: условие `if:`
  у каждого задания (ни свои раннеры, ни облако). Условие названо в файле:
  комментарий «Решение владельца 24.11» у каждого задания ci.yml.
- Сторож очереди (ниже) — единственный автомат, которому разрешено менять
  рычаг `CI_RUNNER`: включать `cloud` при стоящей очереди и выключать при
  освободившемся раннере. Явное `CI_RUNNER=self`, поставленное владельцем,
  сторож не трогает.

## Сторож очереди queue_watch.py

`install/ci/queue_watch.py` — только stdlib + `gh` CLI. Раз в прогон:

- читает `gh api repos/<repo>/actions/runners`,
  `.../actions/runs?status=queued`, `.../actions/variables`;
- включает `CI_RUNNER=cloud` (`gh variable set`) только если ВСЕ свои раннеры
  заняты или офлайн И самая старая ожидающая работа ждёт дольше `STUCK_MIN`
  минут (константа, по умолчанию 30) — два замера подряд
  (состояние между замерами: `~/.local/state/hw-ci/queue_watch_state.json`);
- выключает (`gh variable delete CI_RUNNER`), как только хотя бы один свой
  раннер свободен и онлайн;
- каждое решение — строка в `~/.local/state/hw-ci/queue_watch.log` (время,
  раннеры, возраст очереди, решение, причина). Решение enable/disable пишется
  ПОСЛЕ результата `gh`: с исходом `outcome=applied` либо `outcome=apply_failed`
  (с причиной без секретов); сбой применения — код выхода 1;
- `--dry-run` печатает решение и ничего не пишет: ни переменную, ни журнал,
  ни состояние;
- сбой gh/сети — ничего не менять (облако не включать), строка
  `decision=fail` в журнале, код выхода 0 (сбой обработан штатно);
  неожиданная форма ответа API (не объект, нет ключа, не список, неверные
  типы) — `decision=fail`, ничего не менять, код выхода 1, без трассировки.
  Раннер онлайн ⇔ `status == "online"` (поля `online` в ответе API нет).
  Отказ облака по бюджету не обходится: решение о
  деньгах остаётся за владельцем.

### Установка (владелец, на машине, где `gh` ходит в Vostos007)

Юниты лежат в `install/ci/hw-ci-queue-watch.{service,timer}`; в живую систему
их ставит владелец (в диалоге с агентом — с префиксом `!`):

```
! cp install/ci/hw-ci-queue-watch.service install/ci/hw-ci-queue-watch.timer ~/.config/systemd/user/
! systemctl --user daemon-reload
! systemctl --user enable --now hw-ci-queue-watch.timer
```

Путь к чекауту в `hw-ci-queue-watch.service` (`%h/Dev/hollywool-agents`)
поправьте под машину, если репозиторий живёт в другом месте.

Проверка установки:

```
! systemctl --user list-timers hw-ci-queue-watch.timer
! python3 install/ci/queue_watch.py --dry-run
! tail -f ~/.local/state/hw-ci/queue_watch.log
```

Откат:

```
! systemctl --user disable --now hw-ci-queue-watch.timer
! rm ~/.config/systemd/user/hw-ci-queue-watch.{service,timer} && systemctl --user daemon-reload
```

Переменную `CI_RUNNER` сторож не удаляет при откате: если облако включено,
владелец снимает его сам (`! gh variable delete CI_RUNNER -R Vostos007/hollywool-agents`).

# Хук своих раннеров: runner-job-started

## Что это

`ACTIONS_RUNNER_HOOK_JOB_STARTED` — хук, который раннер исполняет до любого
шага задания. Условия `if:` в ci.yml отсекают `hh/*` и форки, но ветка
приносит свой workflow сама и переписала бы любое правило YAML. Хук —
единственная защита СВОИХ раннеров от такой ветки: он живёт на машине
раннера, вне кода ветки, поэтому ветка его не меняет.

Отказ (код 1) получают:

- ветки бота H/H: `GITHUB_HEAD_REF` начинается с `hh/` или
  `GITHUB_REF` = `refs/heads/hh/*`;
- любое событие, чей payload несёт объект `pull_request` (не только
  `pull_request`/`pull_request_target`, но и `pull_request_review`,
  `pull_request_review_comment` и другие): `pull_request.head.repo.fork`
  обязан быть строго `false`, `pull_request.head.ref` не начинается с `hh/`;
- `workflow_run`: `workflow_run.head_branch` начинается с `hh/` или
  `workflow_run.head_repository.fork` не строго `false`;
- непрочитанное или не-JSON событие — любое `GITHUB_EVENT_NAME`,
  fail closed.

Всё остальное проходит: payload без `pull_request`/`workflow_run` — свои
ветки, push `main`/`develop`, `workflow_dispatch`.

При отказе хук печатает `runner-guard: отказ — <причина>` и цепочку comm
предков, затем убивает предка `Runner.Worker` сигналом 9: при простом
`exit 1` раннер исполнил бы шаги с `if: always()`. Граница приёма: процесс
тем же uid не переживает SIGKILL вне состояния D (непрерываемый
ввод-вывод ядра); если Worker всё же жив после kill, хук повторяет
SIGKILL (только если comm всё ещё `Runner.Worker` — защита от
переиспользованного PID) и печатает громкое предупреждение — в этом
случае шаги задания МОГУТ исполниться, гарантий нет. Если /proc читается,
а Worker-предка нет — процесс не раннер: сообщение «Runner.Worker не
найден», код 1, никого не убиваем. При ошибке чтения comm или status на
любом уровне подтверждённого Worker нет: сигнал никому не отправляется,
слепой kill по `$PPID` исключён — непроверенный процесс мог оказаться
чужим Runner.Worker (круг 3 #610: тесты хука на CI-раннере исполняются в
дереве настоящей работы, и непроверенный сигнал убивал её Worker).
Fail closed здесь достигается самим отказом задания (код 1): хук не
пускает задание, но, как при любом отказе без сигнала, шаги с
`if: always()` после такого отказа могли бы исполниться — этот
остаточный риск принят сознательно, вместо риска убить непроверенный
процесс; /proc на машине раннера читается всегда, так что в бою ветка
недостижима, а слепой сигнал был бы опаснее самой недостижимой ветки.
Хук защищает только свои раннеры; облако GitHub он не контролирует.

## Установка (на машине раннера, root)

1. Положить файл: путь `/usr/local/lib/hollywool-runner-guard/job-started.sh`,
   владелец `root:root`, права `0755` (источник в репозитории:
   `install/ci/runner-job-started.sh`).
2. В `.env` раннера добавить строку:
   `ACTIONS_RUNNER_HOOK_JOB_STARTED=/usr/local/lib/hollywool-runner-guard/job-started.sh`
3. Перезапустить службу раннера (`systemctl restart` юнита раннера).

## Откат

Убрать строку `ACTIONS_RUNNER_HOOK_JOB_STARTED` из `.env` раннера и
перезапустить его службу. Файл `/usr/local/lib/hollywool-runner-guard/`
можно удалить.

## Область действия

Ставится на раннеры трёх репозиториев: hollywool-agents (push, pull_request),
Hollywool-Loyalty (push и pull_request в `main`/`develop`,
`workflow_dispatch`), hollywool-ru (push `main`, pull_request,
`workflow_dispatch`). Свои ветки и push в `develop` проходят.
Решение владельца 23.11.2026.

Раннер 2.338.2 записывает event.json до запуска хука (JobHookProvider.cs:50,
StepsRunner.cs:313); при ошибке записи хук не запускается. Actions скачиваются
и распаковываются до хука (JobExtension.cs:273–287), их код до хука не исполняется.
