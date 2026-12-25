# Память HW work: /tmp в ОЗУ, swap, сырьё агентов

На Debian 13 `/tmp` — это tmpfs: каталог живёт в оперативной памяти, а его холодные
страницы ядро вытесняет в swap. 15.09.2026 swap (zram 8 ГБ + файл 4 ГБ) был полон при
живых процессах на 5 ГБ: его забили файлы `/tmp` — копии репозитория из сессий, каталоги
pip, тысячи пустых замков. Уборка `systemd-tmpfiles-clean` ходила раз в сутки с возрастом
десять дней. Здесь три скрипта, все — готовые рецепты сообщества (источники внизу).

| Скрипт | Кто запускает | Что делает |
|---|---|---|
| `install_root.sh` | владелец, `sudo bash … apply` | возраст `/tmp` один день, уборка раз в час (в drop-in возвращён `OnBootSec=15min`, плюс `OnUnitActiveSec=1h`, `OnCalendar=hourly`, `Persistent=true`), потолок tmpfs 4 ГБ |
| `install_user.sh` | рабочий пользователь (orca) | сырьё Claude Code, pip, uv на диск в `~/.cache`, уборка пользовательским таймером |
| `install_root_step2.sh` | владелец, отдельным решением | swap-файл долой, `systemd-oomd` по давлению памяти (пакет `systemd-oomd` ставится заранее, без него скрипт отказывает до любых изменений) |

По `man systemd.timer` пустое присваивание `OnUnitActiveSec=` сбрасывает весь список
расписаний таймера: монотонные и календарные, включая штатный `OnBootSec` (15 минут
после загрузки). Без него у таймера только с `OnUnitActiveSec` нет первой точки отсчёта —
инцидент 19.11.2026 (ни одного запуска
за 20 дней, `/tmp` забит на 100%). Поэтому drop-in после сброса возвращает `OnBootSec=15min`,
а `OnCalendar=hourly` с `Persistent=true` даёт абсолютный часовой тик и догоняет пропущенное.

Без аргумента каждый root-скрипт только печатает отчёт. `install_root.sh apply --age 3d`
даёт мягкий первый прогон, если в отчёте видны незнакомые старые каталоги.

## Что исключено из уборки по возрасту

`x /tmp/claude-[0-9]*` — каталоги сессий Claude Code (scratchpad, журналы фоновых задач): сессии
живут дольше суток, уборка по возрасту сносит файлы под живым процессом (issue #78475).
Их убирает пользовательский таймер на диске с возрастом неделя. Старый `/tmp/claude-<uid>`
после переезда не растёт (новые сессии пишут в `~/.cache/claude-tmp`), но сам не пустеет:
каталоги завершённых сессий в нём убираются руками или исчезают с перезагрузкой (tmpfs).

## Orca — системная служба

`orca-worker.service` — системный юнит с `User=orca`, `environment.d` пользователя ему не виден.
`install_root.sh apply` кладёт drop-in `orca-worker.service.d/tmp.conf` с тем же файлом переменных
(`EnvironmentFile`) и созданием каталогов до старта. Применяется только после
`systemctl restart orca-worker` — делать в окно без живых панелей воркеров, иначе панели
упадут и ручка координатора протухнет. До рестарта панели пишут сырьё по-старому в `/tmp`.

Кэши pip и uv на диске (`~/.cache/pip`, `~/.cache/uv`) — это кэши, не сырьё; их объём (uv 3,6 ГБ
на 15.09) держит сам инструмент (`uv cache prune`), таймер их не трогает. Диск 1 ТБ, 684 ГБ свободно.

Автоматические папки `~/.cache/tmp` раз в ночь убирает дело `tmp-clean` (`tools/memory/tmp_clean.py`,
`config/regular-duties.yaml`): tmpfiles учитывает и время чтения, поэтому часто читаемое не убирал.

## Откат

```bash
sudo rm /etc/tmpfiles.d/tmp.conf /etc/systemd/system/systemd-tmpfiles-clean.timer.d/hourly.conf \
        /etc/systemd/system/tmp.mount.d/override.conf
sudo systemctl daemon-reload && sudo systemctl restart systemd-tmpfiles-clean.timer
sudo mount -o remount,size=50% /tmp
# шаг 2: sudo swapon /swapfile; вернуть строку в /etc/fstab из копии fstab.bak-*;
#         sudo rm /etc/systemd/system/user.slice.d/oomd.conf; sudo systemctl disable --now systemd-oomd
sudo rm /etc/systemd/system/orca-worker.service.d/tmp.conf && sudo systemctl daemon-reload  # и рестарт в окно без полос
# пользователь: rm ~/.config/environment.d/10-tmp.conf ~/.config/user-tmpfiles.d/tmp.conf;
#         systemctl --user unset-environment CLAUDE_CODE_TMPDIR TMPDIR PIP_CACHE_DIR UV_CACHE_DIR
```

## Проверка

- `systemctl cat tmp.mount` показывает `size=4G`; `df -h /tmp` — размер 4,0G.
- `systemctl list-timers systemd-tmpfiles-clean.timer` — в строке NEXT время (не «-»); следующий тик не позже чем через час.
- `systemctl --user show-environment` содержит `CLAUDE_CODE_TMPDIR`; новая сессия `hw claude`
  пишет scratchpad в `~/.cache/claude-tmp/claude-<uid>/`.
- Утро после установки: `free -m`, `df -h /tmp`, `cat /proc/pressure/memory` — ожидание
  `/tmp` меньше 2 ГБ, swap не растёт, `some avg60` около нуля.

## Источники

- systemd, [Using /tmp/ and /var/tmp/ Safely](https://systemd.io/TEMPORARY_DIRECTORIES/)
- [/tmp Cleanup Best Practices — tmpfiles.d](https://penguin-gym-linux.com/en/articles/tutorials/tmp-cleanup)
- [Debian 13 /tmp: What's New](https://lowendbox.com/blog/a-deep-dive-into-debian-13s-tmp-whats-new-and-what-to-do-if-you-dont-like-it/), [How to change tmp size](https://sleeplessbeastie.eu/2026/04/16/how-to-change-tmp-size/)
- [CachyOS #267: tmpfs без явного потолка забивает zram](https://github.com/CachyOS/cachyos-calamares/issues/267)
- [Chris Down: zswap vs zram](https://chrisdown.name/2026/03/24/zswap-vs-zram-when-to-use-what.html)
- [systemd-oomd с PSI](https://dev.to/lyraalishaikh/stop-linux-memory-death-spirals-early-practical-systemd-oomd-with-psi-and-cgroup-policy-369j), [Fedora: EnableSystemdOomd](https://fedoraproject.org/wiki/Changes/EnableSystemdOomd)
- [Claude Code: CLAUDE_CODE_TMPDIR](https://claudelog.com/faqs/what-is-claude-code-tmpdir-in-claude-code/), [issue #78475](https://github.com/anthropics/claude-code/issues/78475)
