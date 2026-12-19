"""Лимиты композитов: канон + каждый adapter не превышают 12 000 символов и 32 KiB (Р5).

Строится install/instructions.py по реальным CANON.md/adapters репозитория:
длинный канон краснеет в CI до живой машины."""
import sys

sys.path.insert(0, "install")
from instructions import CANON_POINTER_MARK, MATRIX, canon_path, compose, enforce_limit, InstructionsError

# 03.10: CANON.md — указатель на TruthSource; композиты и их лимиты собирает и проверяет TruthSource.
if CANON_POINTER_MARK in canon_path(__import__("pathlib").Path(".")).read_bytes():
    print("CANON.md — указатель: композиты собирает TruthSource, здесь мерить нечего")
    sys.exit(0)

# Sol-P1 (перепроверка 3): только Фаза A - compose() строк Фазы B до live proof не вызывается
rows = [row for row in MATRIX if row.phase == "A"]
bad = []
for row in rows:
    try:
        payload, _ = compose(row, __import__("pathlib").Path("."))  # root = корень репозитория
        enforce_limit(row, payload)
    except InstructionsError as e:
        bad.append(str(e))

if bad:
    print("\n".join(bad))
    sys.exit("композит превышает лимит - сократи CANON/adapter")
print("лимиты композитов в норме")
