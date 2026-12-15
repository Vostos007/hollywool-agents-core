"""Тело скилла держит правило. Обоснование живёт по ссылке и не грузится."""
import pathlib, sys

LIMIT = 200
long_ones = []
for p in pathlib.Path("skills/own").rglob("SKILL.md"):
    n = len(p.read_text(encoding="utf-8").splitlines())
    if n > LIMIT:
        long_ones.append(f"{p}: {n} строк")

if long_ones:
    print("\n".join(long_ones))
    sys.exit(f"скилл длиннее {LIMIT} строк — вынесите обоснование по ссылке")
print("длина скиллов в норме")
