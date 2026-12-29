# Временный запас RAM для orca-worker на HWwork

Из Claude Code (`/hw-run:memory-burst`), AGY или Codex (скилл `hw-run-memory-burst`) начните с одной команды:

```bash
hw-permit memory-burst
```

Она только читает ресурсный гейт для обычной локальной полосы (`lane`). Запускайте её из того же контура cgroup, где ждёт работа. `candidate` означает, что измерения указывают на `orca-worker.service`, а не на RAM хоста, другую cgroup или CPU PSI. Проверьте очередь отдельно: `hw-permit status --safe-json`. Не запрашивайте заём вместо слота, при смене приоритета, для CI, при ином блокере или если работа не попадёт под измеренные ограничения. Этот вход не купит ресурсы, не изменит правила пропуска и не выдаст слот. Воркеры и циклы ожидания не запускают root.

## Запрос, чтение состояния и отзыв

После ревью и слияния в `main` обычный CLI и плагины обновляют прежним путём. В новой сессии проверьте `hw-permit memory-burst --help` и обнаружение команды или скилла. Только уполномоченный координатор на HWwork явно запускает существующий reviewed root-вход (без новых прав):

```bash
sudo -n hw-root-apply memory-burst          # план или состояние активного займа
sudo -n hw-root-apply memory-burst --apply  # запрос, если единственный блокер — память worker
sudo -n hw-root-apply memory-burst-rollback # только чтение состояния, в том числе завершённого
sudo -n hw-root-apply memory-burst-rollback --apply  # досрочный безопасный возврат
```

Длинный срок идёт тем же займом и тем же следящим возвратом: до 24 часов, заявку с числом секунд пишет CLI в `$AGENTS_HOME/.config/orca/host-mem-request.json`, рут-скрипт проверяет владельца, режим 0600, свежесть не старше 120 секунд и диапазон 60…86400:

```bash
orca host mem hold --for 2h        # заявка → sudo -n hw-root-apply memory-hold --apply
orca host mem hold --until 07:00   # ближайшее наступление времени
orca host mem                       # состояние: то же, что memory-burst без --apply
orca host mem revert                # досрочный возврат
```

Проверьте `phase`, `before`, `effective`, `timer_active`, `remaining_seconds` и имя таймера. `active` с включённым таймером означает, что ядро подтвердило обе границы. `draining` означает, что возврат начался, но для жёсткой границы ещё нет безопасного запаса. `restored` означает, что принадлежащие займу границы вернулись. `drift` означает, что изменённые администратором значения не тронуты; `stale` — что прежняя cgroup или экземпляр службы сменились. Если таймер неактивен при `applying`, `active` или `draining`, нужен уполномоченный оператор. Посмотрите журнал и запустите отзыв. Если отзыв ждёт освобождения памяти, повторите его позднее. При `stale` проверьте лимиты новой группы отдельно. Не удаляйте журнал и не понижайте `max` принудительно под нагрузкой.

Независимое чтение (без sudo):

```bash
systemctl show orca-worker.service -p ActiveState -p ControlGroup -p MemoryHigh -p MemoryMax
for p in high max current; do
  printf 'memory.%s=' "$p"
  head -n 1 "/sys/fs/cgroup/system.slice/orca-worker.service/memory.$p"
done
systemctl list-timers 'hw-memory-burst-*.timer'
```

`systemctl show` отражает базовую настройку, а не значения займа. Снимок на HWwork (обновлено 29.12.2026 после переноса CI на `hw-ci`): настройка 24/28 ГиБ, эффективные лимиты займа при таком снимке 28/32 ГиБ (потолок займа 30/34 ГиБ); возврат использует снятый снимок, а не константы. Лишнее место на момент запроса должно покрыть рост до нового `max` с сохранением 12 ГиБ RAM хоста и запаса предков. Таймер PID 1 каждые 15 секунд проверяет срок и состояние; выход координатора не влияет на возврат. Срок по умолчанию — 15 минут (`memory-burst`), верхняя граница — 24 часа (`memory-hold`). После конца займа действует 15-минутная пауза. При drain мягкий предел возвращается первым; жёсткий — только если и `high`, и потребление как минимум на 1 ГиБ ниже исходного `max`. Если память не освобождается, таймер продолжит проверять, но срок займа не продлевается и следующий заём запрещён, в том числе при повторном `memory-hold`. Перезагрузка удаляет временные значения и состояние.

Не делайте reload/restart или параллельный ручной `set-property` для этой службы во время займа. Не управляем системными изменениями вне нашего замка: администратор может прервать заём; нет атомарной блокировки внешней правки и скачка памяти. Runtime-снимок и закреплённый возврат хранятся в `/run/hw-memory-burst`; постоянных drop-in, таймеров или прав этот вход не ставит. Журнал приёма — стандартный журнал `hw-root-apply`; возврата — `journalctl -u <имя-таймера-без-.timer>.service` при имеющемся доступе. Если отказал сам доступ, не обходите его.

The reviewed root entry evaluates default admission policy in its own calling context. Request from the same lane context and always run normal admission again afterwards, especially when local thresholds differ. The root wrapper scans the entry shell script. The Python helper and admission module come from the same reviewed root checkout and require review as privileged code.

The HWwork hostname was observed as `hw-work`. A transient timer using the same collection and rearming options on the host's user systemd manager produced four successive deliberately failed oneshot ticks in twelve seconds. That probe covered timer behavior only. The system manager and cgroup restore are separate live acceptance checks.
