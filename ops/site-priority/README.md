# site-priority — сайту приоритет CPU и память до 1 декабря

Решение владельца 17.11: сайту hollywool.ru (rootless docker пользователя orca на HW work,
контейнеры `rufo-live-app`, `rufo-live-db`, `rufo-live-web`, `rufo-live-cron`) — приоритет
процессора и защита памяти от вытеснения. Тесты CI и агенты НЕ останавливаются. Срок — до
1 декабря: автовозврат 01.12 00:00:30 МСК (2026-11-30 21:00:30 UTC) двумя таймерами.

## Что меняет

Системная часть (`sudo hw-root-apply site-priority`, `--runtime`, до перезагрузки):
- `CPUWeight=1000` у `user.slice`;
- `MemoryLow=8G` у `user.slice`, `user-997.slice`, `user@997.service`.

Пользовательская часть (`user-priority.sh apply`, `--runtime`):
- `CPUWeight=1000` scope контейнеров `rufo-live-app`, `rufo-live-db`, `rufo-live-web`, `300` — `rufo-live-cron`;
- `MemoryLow`: `user.slice` 8G, `rufo-live-db` 5G, `rufo-live-app` 2G, `rufo-live-web` 256M, `rufo-live-cron` 256M.

Чужие контейнеры, `app.slice` и раннеры CI не трогаются. Прежние значения записываются в
состояние до изменений; откат возвращает ровно их. `--runtime` значения сбрасываются
перезагрузкой — keep-таймер пользователя восстанавливает их раз в 5 минут.

Каждый вызов `docker`/`systemctl` в `user-priority.sh` ограничен `HW_TIMEOUT` (3 с): зависший
вызов пишет WARN в журнал и считается сбоем, а не держит общий замок. У служб есть
`TimeoutStartSec` (keep 240 с — меньше периода таймера, restore 1800 с). Успешный `restore`
оставляет метку «выключено» (`~/.local/share/hw-site-priority/disabled`): `apply`, дошедший до
замка после отката, ничего не меняет; `install` метку снимает. `restore` глушит keep-таймер и
keep-службу до захвата замка, поэтому зависший `apply` не блокирует откат.

## Как включить

```bash
sudo hw-root-apply site-priority          # сухой прогон
sudo hw-root-apply site-priority --apply  # применить системную часть
bash ops/site-priority/user-priority.sh install   # закрепить копию и таймеры пользователя, один apply
```

## Как проверить

```bash
systemctl show -p CPUWeight --value user.slice                 # 1000
systemctl show -p MemoryLow --value user@997.service           # 8589934592 (8G)
bash ops/site-priority/user-priority.sh status                 # веса/память scope и таймеры
journalctl --user -u hw-site-priority-keep.service -n 5        # журнал apply: ~/.local/share/hw-site-priority/user-priority.log
```

## Как откатить

```bash
sudo hw-root-apply site-priority-rollback --apply       # системная часть (то же делает таймер в срок)
bash ~/.local/share/hw-site-priority/user-priority.sh restore   # пользовательская часть
```

## Как продлить

Поменять две даты и пройти PR: в `root-scripts/site-priority.sh` — `RESTORE_AT_EPOCH` и
`RESTORE_AT_CAL` (и `OnCalendar` в таймере), в `ops/site-priority/user-priority.sh` —
`DEADLINE` и `OnCalendar` restore-таймера. Дальше обычный путь root-скриптов: ветка → PR →
слияние в `main` → `sudo hw-root-apply site-priority --apply`.
