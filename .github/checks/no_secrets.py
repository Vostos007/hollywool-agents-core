"""Секретов в репозитории нет. Ключ Reality уже утёк однажды в git и транскрипты."""
import sys

SUFFIXES = {".pem", ".key", ".p12", ".pfx"}
NAMES = {".env"}

# .github/checks/no_secrets.py - дополнение (после проверки имён). Python, без grep-вызовов.
# P1 круга 4: запретные подписи собираются конкатенацией в рантайме - файл сканера
# не содержит их литералом и не находит сам себя (скрипт исключён из скана).
SELF = __import__("pathlib").Path(__file__).resolve()

PREFIX_PATTERNS = tuple("".join(parts) for parts in (
    ("sk-", "ant-api03-"), ("sk-", "proj-"), ("gh", "p_"), ("gh", "o_"),
    ("xo", "xb-"), ("xo", "xp-"), ("AK", "IA"), ("gl", "pat-"),
))
KEY_PATTERNS = tuple(" ".join(parts) for parts in (
    ("-----BEGIN", "RSA PRIVATE KEY-----"), ("-----BEGIN", "OPENSSH PRIVATE KEY-----"),
    ("-----BEGIN", "PRIVATE KEY-----"),
))
# контекстные: после слова идёт похожее на сам токен (20+ символов ключа), а не
# подстановка вроде `{key}` — f-строка клиента и assert теста не секрет (19.09, #37).
CONTEXT_RE = __import__("re").compile(r"(token=|bearer )[A-Za-z0-9_.+/=:\-]{20,}", __import__("re").I)


def _scan() -> None:
    """Сам сканер: имена файлов и литералы в содержимом. Отдельная функция — образцы
    (PREFIX_PATTERNS, KEY_PATTERNS, CONTEXT_RE) импортирует hw-run для пометок после
    задания, и импорт не должен запускать скан и требовать _common рядом."""
    from _common import files

    hits = [
        str(p) for p in files()
        if p.suffix in SUFFIXES or p.name in NAMES or p.name.startswith(".env.")
    ]

    if hits:
        print("\n".join(hits))
        sys.exit("секреты в репозитории")

    content_hits = []
    for p in files():
        if p.resolve() == SELF or ".agent" in p.parts or p.suffix not in {".py", ".sh", ".md", ".yml", ".yaml", ".json", ".toml", ".txt"}:
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            for pat in PREFIX_PATTERNS + KEY_PATTERNS:
                if pat in line:
                    content_hits.append(f"{p}:{n}: {pat[:12]}…")
            m = CONTEXT_RE.search(line)
            if m:
                content_hits.append(f"{p}:{n}: контекстный паттерн {m.group(1)!r}")

    if content_hits:
        print("\n".join(content_hits))
        sys.exit("секрет литералом в репозитории")
    print("секретов-литералов нет")


if __name__ == "__main__":
    _scan()
