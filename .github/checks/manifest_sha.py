"""P0 (Opus, пост-проверка Фазы A): SHA каждой записи в manifest.yaml и manifest.private.yaml
совпадает с байтами файла на HEAD. Иначе provenance-гейт хука InstructionsLoaded молча отключает
check - зелёный CI при мёртвом runtime. Разбор без yaml-библиотеки, как в самом хуке.

Записи обоих файлов читаются одной функцией install/manifest_io.py (read_manifest) по правилу
стороны HW_SPLIT_SIDE и общим правилам: private (умолчание) требует manifest.private.yaml и
запрещает PUBLIC_SNAPSHOT в корне, public требует обычный файл PUBLIC_SNAPSHOT и запрещает
закрытый манифест; симлинки, неканоничный path, пустой закрытый манифест, битый UTF-8,
кавычки и место записи manifest-io отказывают здесь так же, как в хуке и hw-merge
(ревью круга 3 #902: находки 3–7 - один класс). Граница доверия для слияния - hw-merge на
хосте (tools/hw_merge.py), не этот шаг CI.

Список файлов берётся из поля path: самой записи. Свой словарь здесь был третьим местом,
где живёт один и тот же список: новый хук попадал в манифест и не попадал в гейт - гейт
оставался зелёным ровно на том, что добавили."""
import hashlib, pathlib, sys

# Модуль берётся рядом с этим файлом, а не из рабочего каталога: hw-merge запускает гейт из
# копии кода main, а рабочий каталог - проверяемое дерево PR, его install/ не должен попадать
# в путь импорта (иначе PR подложил бы свой модуль).
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "install"))
from manifest_io import ManifestRuleError, read_manifest  # noqa: E402


try:
    texts, files = read_manifest(pathlib.Path.cwd())
except ManifestRuleError as e:
    print(f"manifest: {e}")
    sys.exit(1)

bad = []
entries = {}
for label, parsed in files.items():
    for entry in parsed:
        name, path, sha = entry["name"], entry.get("path", ""), entry.get("sha256", "")
        entries[name] = path
        target = pathlib.Path(path)
        # симлинк-цель уже отброшен read_manifest; здесь остаётся только отсутствие файла
        if not target.is_file():
            bad.append(f"{name}: path указывает на {path}, которого нет ({label})")
            continue
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if sha != actual:
            bad.append(f"{name}: manifest {sha[:12]}… != {path} {actual[:12]}…")

# Каждый файл хука обязан иметь запись: без этого новый хук едет без версии и провенанса.
covered = {pathlib.Path(p).as_posix() for p in entries.values()}
for hook in sorted(pathlib.Path("hooks").glob("*.py")):
    if hook.as_posix() not in covered:
        bad.append(f"{hook.as_posix()}: файла нет в manifest.yaml - хук без записи")

if bad:
    print("манифест расходится с файлами (хук InstructionsLoaded не будет доверять check):")
    print("\n".join("  " + b for b in bad))
    sys.exit(1)
print(f"manifest.yaml{'+manifest.private.yaml' if 'manifest.private.yaml' in texts else ''}: "
      f"SHA совпадают с файлами ({len(entries)} записей)")
