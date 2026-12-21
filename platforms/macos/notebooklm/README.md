# NotebookLM: авто-обновление сессии (Mac → HW work)

Ежедневно на Mac открывается окно Chrome с NotebookLM. Если вход живой —
окно закрывается само (~30 сек) и свежая сессия уезжает на сервер HW work
(пользователь orca). Если вход протух — окно остаётся открытым и ждёт,
пока человек введёт пароль (без таймаута), после чего всё обновляется само.

Интервал — день, а не 3 дня, потому что cookie Google живёт ~2 суток:
3-дневный интервал пропускал смерть сессии (инцидент 22.09).

## Файлы

| Что | Где |
|---|---|
| Скрипт | `~/.local/bin/nb-refresh` |
| LaunchAgent (ежедневно) | `~/Library/LaunchAgents/local.notebooklm-refresh.plist` |
| Лог | `~/.notebooklm/refresh.log` |
| Сессия (креденшел!) | `~/.notebooklm/profiles/default/storage_state.json` (0600) |
| Профиль браузера CLI | `~/.notebooklm/profiles/default/browser_profile/` |
| Сессия на сервере | `<orca-home>/.notebooklm/profiles/default/storage_state.json` (orca:orca 0600) |

## Как работает

1. launchd запускает `nb-refresh` (интервал 86400 сек).
2. Playwright (из venv notebooklm-py) открывает Chrome с постоянным профилем
   CLI. Флаги запуска скопированы из самого `notebooklm login`
   (`ignore_default_args=["--enable-automation"]`,
   `--disable-blink-features=AutomationControlled`) — без них Google блокирует
   вход «браузер небезопасен».
3. Цикл ждёт живые auth-cookie (SID/SAPISID/…), а не смену URL: после входа
   таб может остаться на accounts.google.com, и это нормально. Тухлые cookie
   перепроверяются через `notebooklm auth check --test --json` раз в 5 минут.
4. Критерий успеха: `status: ok` + `token_fetch: true`.
5. `scp`/`ssh` (root@HW-work) кладут файл под orca с правами 600 и прогоняют
   серверную проверку. Результат — строка в `refresh.log`.

## Установка с нуля (если что-то сломалось)

```sh
# 1. CLI с playwright (uv tool)
uv tool install "notebooklm-py[browser]"

# 2. Скрипт на месте: ~/.local/bin/nb-refresh (chmod +x)
# 3. Джоб
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.notebooklm-refresh.plist
```

Первый вход — руками один раз: запустить `nb-refresh` и войти в Google
в открывшемся окне (или `notebooklm login --browser chrome`).

## Обслуживание

```sh
# форс-запуск прямо сейчас (окно откроется ~30 сек)
launchctl kickstart gui/$(id -u)/local.notebooklm-refresh

# лог
cat ~/.notebooklm/refresh.log

# состояние джоба
launchctl print gui/$(id -u)/local.notebooklm-refresh | grep -E 'state|last exit'

# серверная проверка от orca
ssh root@HW-work 'sudo -n -u orca <orca-home>/.local/bin/notebooklm auth check --test --json'
```

Признак здоровья: в логе свежая строка `pushed, server check: ok`.

## Если что-то не так

- **Окно висит открытым** — это штатно: ждёт ручного входа. Войти и дождаться
  закрытия.
- **`server check: FAILED` / exit≠0** — сервер недоступен или ssh-ключ root
  не работает; смотреть вывод в логе. Файл сессии при этом на Mac уже свежий,
  повторный запуск добьёт пуш.
- **После переустановки notebooklm-py** — поправить шебанг `nb-refresh`
  (путь к python в venv uv-инструмента).

## Безопасность

`storage_state.json` — bearer-креденшел Google-аккаунта: только 0600,
никогда не печатать, не копировать в репозитории/чаты. На сервере владелец
orca:orca 600. Orca на HW work не имеет SSH-ключа — все операции через
`ssh root@HW-work` + `sudo -n -u orca`.
