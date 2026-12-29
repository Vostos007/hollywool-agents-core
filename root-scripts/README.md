# root-scripts — скрипты узкого root-входа

Здесь живут единственные скрипты, которые root запускает через
`sudo /usr/local/sbin/hw-root-apply <имя> [--apply]`. Программа берёт байты
только из root-клона `origin/main` (`/var/lib/hw-root-apply/repo`), поэтому
попадать сюда файлы должны только через слияние в `main`.

## Контракт скрипта

1. **Сухой прогон по умолчанию.** Без аргументов скрипт только показывает
   текущее состояние и что изменит. Ничего не меняет.
2. **`--apply` — применить.** Единственный допустимый второй аргумент.
3. **Проверка результата.** После применения скрипт сам читает результат
   обратно (не «команда прошла», а «значение стало нужным») и печатает OK/FAIL.
4. **Строка отката в шапке.** Комментарий в начале файла: как откатить за один шаг.
5. **Без чтения секретов.** Скрипт не читает и не печатает ключи, пароли, токены.

## Запрещённые шаблоны (программа отклонит, код 5)

`sudoers`, `visudo`, `passwd`, `useradd`, `usermod`, `authorized_keys`,
`/etc/hw-root-apply`, `/usr/local/sbin/hw-root-apply`, `chmod +s` / `u+s` —
скрипт, трогающий сам канал или права, не запускается.

## Имя файла

`<имя>.sh`, где `<имя>` под `^[a-z0-9][a-z0-9-]{0,63}$`
(строчные латинские буквы, цифры, дефис; не длиннее 64).

## Как добавить скрипт

1. Ветка → файл `root-scripts/<имя>.sh` → PR в `main`.
2. Проверка sol → слияние в `main`.
3. `sudo hw-root-apply <имя>` — сухой прогон, посмотреть вывод.
4. `sudo hw-root-apply <имя> --apply` — применить.
   Журнал: `/var/log/hw-root-apply.log`, копия вывода: `/var/log/hw-root-apply.d/`.

## Первый пример

`ollama-cpuweight.sh` — приоритет процессора для ollama (эмбеддинги gbrain).
Уже применён на HW work; повторный `--apply` идемпотентен.

`runner-cgroup-delegate.sh` — раннерам CI свой cgroup (`Delegate=cpu memory pids`, подгруппа `main`).
Раннер перезапускается только если он free (есть `Runner.Listener`, нет `Runner.Worker`) в первой
проверке (по всем юнитам, затем пауза 15 с) и во второй, выполняемой непосредственно перед restart именно этого юнита; busy и unknown (любая ошибка чтения) пропускаются, повторный
`--apply` доделывает остальные. Уже настроенный юнит не перезапускается; чужой drop-in не
перезаписывается (FAIL). Созданные файлы записываются в
`/var/lib/hw-root-apply/runner-cgroup-delegate.created`.
Drop-in не пишется и не удаляется через симлинк (файл или каталог `.service.d`): юнит получает FAIL.
Остаточный риск, принят координатором для dev-CI: окно — от последней проверки юнита (прямо перед его
restart) до остановки его раннера, доли секунды; взятый в нём прогон CI будет прерван и перезапускается
повтором. Штатного drain у раннера нет (RunnerService шлёт SIGINT, задание отменяется).
Откат: `sudo hw-root-apply runner-cgroup-delegate-rollback --apply`
(`runner-cgroup-delegate-rollback.sh`: удаляет только файлы из списка с меткой
`HW_CGROUP_DELEGATE_v1`, daemon-reload, restart по тому же двойному условию free, проверка `Delegate=no`).

## Таймер догона делегирования раннеров

`runner-cgroup-delegate-timer.sh` (сухой прогон по умолчанию, `--apply` ставит) сам повторяет
`runner-cgroup-delegate.sh --apply`, пока раннер занят. Что ставит: закреплённую копию
`runner-cgroup-delegate.sh` и обёртку в `/usr/local/libexec/hw-runner-cgroup-delegate/`
(`install -m 0755 -o root -g root`, печатается sha256), юниты `hw-runner-cgroup-delegate.service`
и `.timer` (`OnBootSec=5min`, `OnUnitActiveSec=10min`, `RandomizedDelaySec=60`) в `/etc/systemd/system/`,
затем `daemon-reload` и `enable --now` таймера; результат проверяется чтением.
Таймер исполняет только закреплённую копию: слияние новой версии в `main` на сервере само
не исполняется, нужен повторный `--apply` владельцем.
Самовыключение: обёртка разбирает строки `== итог:`; если нет `занят` и `unknown` (все OK или уже OK)
или есть `FAIL`, или итога нет совсем (сбой без итога, любой rc), она делает `systemctl disable --now` таймера
с диагностикой; при `занят` и `unknown` таймер остаётся. Перед запуском обёртка берёт `flock -n` на
`/var/lib/hw-root-apply/lock` (замок ручного `hw-root-apply`): занято, значит «ручной запуск идёт, пропуск»,
выход 0, таймер остаётся.
Созданные пути: `/var/lib/hw-root-apply/runner-cgroup-delegate-timer.created`.
Откат: `sudo hw-root-apply runner-cgroup-delegate-timer-rollback --apply` (выключает таймер,
удаляет только пути из списка, `daemon-reload`; не удалённые пути остаются в `.created` для повторного отката).
Строку реестра таймеров Shopware (`docs/kb/CRON_REGISTRY.md`, W39) включать только после её слияния.

## Заём RAM на HWwork

`memory-burst.sh` и `memory-burst-rollback.sh` используют только прежний root-вход.
Первый проверяет состояние или запрашивает заём, второй показывает состояние или
начинает досрочный возврат. Временный таймер исполняет закреплённую копию из `/run`.
Контракт и команды: [HW_MEMORY_BURST.md](../docs/HW_MEMORY_BURST.md).

## Самообновление программы

Установленная программа — копия в системном каталоге, правка в репозитории сама
на сервер не попадает. `hw-root-apply-self-update.sh` ставит
`ops/hw-root-apply/hw-root-apply` из того же root-клона `origin/main`:

```bash
sudo hw-root-apply hw-root-apply-self-update          # сухо: sha256 обеих версий
sudo hw-root-apply hw-root-apply-self-update --apply  # применить
```

Без `--apply` — только sha256 установленной и новой версии. С `--apply` —
`bash -n` новой версии, бэкап старой в `/var/lib/hw-root-apply/hw-root-apply.prev`,
установка, сверка sha256. Одинаковые версии — «уже актуально», ничего не пишется.
Откат (строку печатает сам скрипт): `install -m 0755
/var/lib/hw-root-apply/hw-root-apply.prev /usr/local/sbin/hw-root-apply`.

## Приоритет сайта на распродажу 12–15.11.2026

`sale-priority.sh` (`HW_CLAUDE_SALE_PRIORITY_v1`, решение владельца 12.11): останавливает системные раннеры CI
(`actions.runner.*`, `github-runner*`), на время ставит веса процессора `user.slice` 1000 (там rootless docker с сайтом),
`orca-worker.service` 20, `ollama.service` 20, `system-hwci.slice` 10 и таймер возврата
`hw-sale-priority-restore.timer` на 2026-11-15 21:00:30 UTC (16.11 00:00 МСК) с закреплённой копией отката
в `/usr/local/libexec/hw-sale-priority/rollback.sh`. Состояние для отката — `/var/lib/hw-root-apply/sale-priority/state`.
Веса `--runtime`: перезагрузка их сбрасывает и запускает раннеры. Пользовательская часть (веса контейнеров сайта,
раннеры пользователя orca) — `~/.local/share/hw-sale-priority/user-priority.sh` и таймеры `hw-sale-priority-*` пользователя orca.
Откат: `sudo hw-root-apply sale-priority-rollback --apply` (`sale-priority-rollback.sh`).

## Приоритет сайту до 1 декабря (site-priority)

`site-priority.sh` (`HW_CLAUDE_SITE_PRIORITY_v1`, решение владельца 17.11): раннеры CI и агенты НЕ останавливаются;
на время ставит `--runtime` вес процессора `user.slice` 1000 и защиту памяти `MemoryLow=8G` у `user.slice`,
`user-997.slice`, `user@997.service` (там rootless docker с сайтом) и таймер возврата
`hw-site-priority-restore.timer` на 2026-11-30 21:00:30 UTC (01.12 00:00:30 МСК) с закреплённой копией отката
в `/usr/local/libexec/hw-site-priority/rollback.sh`. Состояние для отката — `/var/lib/hw-root-apply/site-priority/state`
(прежние CPUWeight и MemoryLow, MemoryLow отдаётся в байтах или infinity). `--runtime`: перезагрузка сбрасывает.
Повторный `--apply` проверяет существующий снимок целиком до изменений (маркер `complete` — один и последний,
строки только известного вида; то же правило в откате): испорченный снимок — `FAIL`, код 1, ничего не меняется.
Пользовательская часть (веса и память контейнеров сайта, keep-таймер) — `~/.local/share/hw-site-priority/user-priority.sh`
и таймеры `hw-site-priority-*` пользователя orca (см. `ops/site-priority/README.md`).
Откат: `sudo hw-root-apply site-priority-rollback --apply` (`site-priority-rollback.sh`).

## Приоритет раннерам CI над агентами (ci-priority)

`ci-priority.sh` (`HW_CLAUDE_CI_PRIORITY_v1`, решение владельца 17.11 ~22:00 UTC): ставит `--runtime`
`CPUWeight=800` и `IOWeight=800` на `system-hwci.slice`, `github-runner-4.service` и `github-runner-hollywool-ru.service`
(оба вне `system-hwci.slice`) и таймер автовозврата `hw-ci-priority-restore.timer` на 2026-11-18 12:00:00 UTC
с закреплённой копией отката в `/usr/local/libexec/hw-ci-priority/rollback.sh`. Состояние для отката —
`/var/lib/hw-root-apply/ci-priority/state` (прежние `CPUWeight` и `IOWeight`). Сайт (`user.slice`, `user-997.slice`,
`user@997.service`), `orca-worker.service` и `docker` не трогаются. Откат возвращает сохранённые значения
(`unset` остаётся `unset`) и снимает таймер.
Откат: `sudo hw-root-apply ci-priority-rollback --apply` (`ci-priority-rollback.sh`).

## Автоперезапуск разблокировки keyring (orca-keyring-unlock-dropin)

`orca-keyring-unlock-dropin.sh` (`HW_ORCA_KEYRING_DROPIN_v1`, 30.12.2026): ставит drop-in
`/etc/systemd/system/orca-keyring-unlock.service.d/10-restart-replace.conf` — `Restart=on-failure`,
`RestartSec=10`, `StartLimitIntervalSec=0` (гасим темп повторов, но редкий crash-loop не может
отключить восстановление насовсем) и новый `ExecStart` (тот же
`gnome-keyring-daemon --replace --foreground ... --unlock < %d/orca-login`). Смысл: сбой разблокировки
keyring больше не гасит юнит насовсем — иначе индикаторы Orca (лимиты провайдеров) выпадают молча;
их сторож — `tools/hw-run/hw_quota_watchdog.py` + таймер `hw-quota-watchdog` (см.
`orchestration/systemd-user/`). Сухой прогон по умолчанию; `--apply` пишет файл (mktemp в каталоге
drop-in, 0644, mv на место), делает `daemon-reload`, проверяет чтением. Базовый юнит обязан быть
обычным непустым файлом (0 байт systemd считает пустой файл юнита маской); чужой drop-in
(первая строка — не наша строка managed-by байт-в-байт, `cmp`, не `grep`), не-файл, симлинк на любом
уровне (файл, каталог `.service.d`, сам юнит, корень юнитов) или записываем группой/чужой владелец
каталог — `FAIL`, ничего не меняется. Повторный `--apply` идемпотентен.
Откат (только наш файл; чужой drop-in не трогаем) — ОДНА команда `sudo bash -ec`:
все проверки, удаление и перезапуск внутри одного корневого прогона с errexit
(любая неувязка прерывает его до `rm`). Доверие: каталоги `/etc/systemd/system` и
`.../orca-keyring-unlock.service.d` — настоящие каталоги (`-d` и не симлинки),
принадлежат uid 0 и не записываемы группой/остальными (`stat -c "%u %a"`,
маска 022); `10-restart-replace.conf` — обычный не-симлинк файл, принадлежит uid 0
и не записываем группой/остальными (`stat -c "%u %a"`, маска 022; P3 ревью
job-20261229T192008-e73fc0), его первая строка
совпадает с нашей строкой managed-by байт-в-байт (`cmp`, не `grep`: NUL или обрезок
не проходит). Всё сошлось — удаляем (`rm --`), пустой каталог убирается, и только
после успешного `rm` — `daemon-reload` и перезапуск юнита. Каждая проверка —
отдельная команда: errexit не видит отказ первого операнда AND-списка, связка
`[ ... ] && [ ... ]` пропустила бы чужой uid:

```bash
sudo bash -ec '
D=/etc/systemd/system
S=$D/orca-keyring-unlock.service.d
F=$S/10-restart-replace.conf
for d in "$D" "$S"; do
  [ -d "$d" ]
  [ ! -L "$d" ]
  set -- $(stat -c "%u %a" "$d")
  [ "$1" -eq 0 ]
  [ $((8#$2 & 8#022)) -eq 0 ]
done
[ -f "$F" ]
[ ! -L "$F" ]
set -- $(stat -c "%u %a" "$F")
[ "$1" -eq 0 ]
[ $((8#$2 & 8#022)) -eq 0 ]
head -n 1 "$F" | cmp -s - <(printf "%s\n" "# managed-by: hollywool-agents orca-keyring-unlock-dropin")
rm -- "$F"
rmdir "$S" 2>/dev/null || true
systemctl daemon-reload && systemctl restart orca-keyring-unlock.service
'
```
Для юнит-тестов скрипт принимает `HW_TARGET_ROOT` и `HW_SYSTEMCTL` (подмена корня юнитов и
systemctl; без root — в root-прогоне переменные игнорируются).
