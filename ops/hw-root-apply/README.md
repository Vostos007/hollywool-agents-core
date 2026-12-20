# hw-root-apply — узкий sudo-вход root для координатора

У пользователя `orca` на HW work нет sudo. Этот вход даёт root ровно на одну
программу: она выполняет только проверенные скрипты из `root-scripts/` главного
репозитория. Выбрано владельцем 25.09.2026.

## Схема

```
orca (координатор)          владелец                     root-мир
------------------   --------------------------   ----------------------------
ветка → PR → main    sudo hw-root-apply <имя>     /usr/local/sbin/hw-root-apply
       │             sudo hw-root-apply <имя>         │ EUID=0, SUDO_USER
       │                    --apply                   │ flock (один запуск)
       │             светофор кодов: 2 3 4 5 6       │ git fetch + reset origin/main
       ▼                                             │ запрет-шаблоны (код 5)
  Vostos007/hollywool-agents ──── deploy key (RO) ──▶ /var/lib/hw-root-apply/repo
                                                     │  (root 0700)
                                                     ▼
                                        bash root-scripts/<имя>.sh [--apply]
                                                     │
                              журнал /var/log/hw-root-apply.log (root 0600)
                              вывод  /var/log/hw-root-apply.d/<UTC>-<имя>.out
```

## Честная граница

Превенции нет. `main` не защищена, `orca` может в неё писать; проверка
запрет-шаблонов обходится обфускацией. Граница держит на трёх видимых вещах:
1. root выполняет только байты из root-клона (`/var/lib/hw-root-apply/repo`,
   владелец root, 0700) после свежего `fetch` и `reset --hard origin/main`;
   байты из каталогов `orca` не выполняются никогда;
2. каждый запуск (кто, когда, имя, коммит, sha256 скрипта, режим, код возврата)
   пишется в журнал root `/var/log/hw-root-apply.log` (root 0600), `orca` его не правит;
3. скрипт, трогающий сам канал или права, отклоняется до запуска (код 5).

Цель проверки — поймать честную ошибку, а не злоумышленника.

## Установка (владелец, один раз)

```bash
sudo bash install.sh            # сухой прогон: показывает план, ничего не меняет
sudo bash install.sh --apply    # выполняет план
```

`install.sh` кладёт программу в `/usr/local/sbin/` (root 0755), проверяет
sudoers-файл `visudo -cf` ДО установки, создаёт каталоги, делает deploy-ключ
ed25519 и печатает только публичную часть. Дальше владелец добавляет ключ
на GitHub как deploy key **без** `--allow-write` (`gh repo deploy-key add`),
после чего повторный `sudo bash install.sh --apply` доклонирует репозиторий
(скрипт идемпотентен).

Проверка, что канал работает:

```bash
sudo hw-root-apply ollama-cpuweight          # сухой прогон
sudo hw-root-apply ollama-cpuweight --apply  # идемпотентное применение
```

## Ключ канала и конфиг root

Канал ходит на GitHub только своим deploy-ключом. И программа, и `install.sh`
зывают ssh с `-F /dev/null`, поэтому `~/.ssh/config` (там `Host github.com`
→ `IdentityFile ~/.ssh/id_ed25519`) не читается и ключ root не предлагается:
вместе с `-i` и `IdentitiesOnly=yes` единственный предлагаемый ключ — ключ
канала. 25.09.2026 проверка от root показала, что fetch шёл ключом root из
конфига (`IdentitiesOnly` отключает агент, но не `IdentityFile` из конфига);
исправлено добавлением `-F /dev/null` (наряд l62).

## Самообновление программы

Установленная программа — копия в системном каталоге, правка в репозитории сама
на сервер не попадает. Новая версия ставится из того же root-клона `origin/main`:

```bash
sudo hw-root-apply hw-root-apply-self-update          # сухо: sha256 обеих версий
sudo hw-root-apply hw-root-apply-self-update --apply  # bash -n, бэкап, установка
```

Перед заменой новая версия проходит `bash -n`, старая копируется в
`/var/lib/hw-root-apply/hw-root-apply.prev`. Откат одной командой (её печатает
скрипт): `install -m 0755 /var/lib/hw-root-apply/hw-root-apply.prev /usr/local/sbin/hw-root-apply`.

## Как координатору добавить скрипт

1. Ветка → `root-scripts/<имя>.sh` по контракту (`root-scripts/README.md`) → PR.
2. Проверка sol → слияние в `main`.
3. `sudo hw-root-apply <имя>` — сухо, посмотреть.
4. `sudo hw-root-apply <имя> --apply` — применить.

Каждый шаг просит владельца только вставить одну и ту же команду sudo —
передавать файлы и скринкасты больше не нужно.

## Журнал и коды выхода

Журнал: `sudo tail /var/log/hw-root-apply.log` — строки `start`/`end` (время UTC,
`SUDO_USER`, имя, коммит, sha256 скрипта, режим, код возврата) и `fail` при отказе
до запуска. Копии вывода: `/var/log/hw-root-apply.d/<UTC>-<имя>.out` (root 0600).

| Код | Значение |
|---|---|
| 1 | не root или нет `SUDO_USER` |
| 2 | плохие аргументы (имя, лишний аргумент, не `--apply`) |
| 3 | fetch/reset не прошёл (нет сети, битый клон) — старые байты не запускаются |
| 4 | скрипта нет или он не обычный файл (симлинк) |
| 5 | запрет-шаблон: скрипт трогает канал или права |
| 6 | другой запуск уже идёт |

## Как выключить

```bash
sudo rm /etc/sudoers.d/hw-root-apply
```

Дополнительно можно убрать программу и данные: `sudo rm /usr/local/sbin/hw-root-apply
&& sudo rm -rf /var/lib/hw-root-apply /var/log/hw-root-apply.d`.

## Тесты

```bash
python3 -m pytest tests/test_hw_root_apply.py -q -p no:cacheprovider
```

Без root и без сети: копия программы с путями во временный каталог, `git`
подменён тестовой переменной; подменные переменные действуют только пока копия
лежит вне `/usr/local/sbin` (отдельный тест проверяет это).
