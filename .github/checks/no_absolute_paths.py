"""Абсолютный путь на новом сервере отвалится молча.
Корень адресуется только переменной AGENTS_HOME."""
import sys
from _common import files

FORBIDDEN = ("$HOME/Dev", "/Users/", "/home/vostos", "/var/lib/orca", "/root/")

# Файлы-данные, а не исходники: архивные тексты нарядов, снимки экранов TUI,
# рантайм-состояние полос, отчёты ревью и журналы прогонов. Путь сервера в них —
# исторический факт свидетеля, а не адрес, по которому что-то открывается;
# переписывать архив запрещено (см. наряд abs-paths, «Нельзя»).
DATA_PREFIXES = (
    "orchestration/briefs/BRIEF_",   # архивные наряды — дословные свидетельства
    "orchestration/tests/fixtures/",  # эталонные снимки экранов TUI
    "orchestration/state/",          # рантайм-состояние полос
    "state/",                       # рантайм-состояние полос в корне (gitignored)
    "docs/reviews/",                 # отчёты ревью с цитатами команд
    "orchestration/docs/AUDIT_",     # архивные аудиты
    "orchestration/docs/DOC_STALE_",  # устаревшие документы-свидетели
    ".pytest_cache/",                # кэш pytest, не исходник
    # Клиент мака адресует домашний каталог сервера HW work (orca): путь задаёт
    # сервер, для мака он внешний и переменной не выражается (наряд abs-paths п.6).
    "platforms/macos/notebooklm/",
)

hits = []

for p in files():
    posix = p.as_posix()
    if ".github/checks" in posix or ".agent" in p.parts or p.name.startswith("VERDICT"):
        continue
    if posix.startswith(DATA_PREFIXES):
        continue
    try:
        text = p.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        continue
    for n, line in enumerate(text.splitlines(), 1):
        for bad in FORBIDDEN:
            if bad in line:
                hits.append(f"{p}:{n}: {bad}")

if hits:
    print("\n".join(hits))
    sys.exit("абсолютные пути запрещены — используйте AGENTS_HOME")
print("абсолютных путей нет")
