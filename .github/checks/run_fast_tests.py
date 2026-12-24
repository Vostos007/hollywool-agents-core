#!/usr/bin/env python3
"""Быстрый дневной прогон тестов для PR и push в main (решение владельца 09.12.2026).

Запускает:
1. Обязательный фиксированный `CORE_SMOKE` (быстрые тесты формы CI, хуков и установщиков).
2. Затронутые изменением тесты по статической карте `tools.test_select`.

Особенности:
- `manifest.yaml` исключается из входного списка diff, т.к. его целостность проверяет
  `guards/manifest_sha.py` за ~25с; обновление SHA не должно форсировать полный набор.
- Если `test_select` возвращает `full=true` (напр. правка `.github/` или `conftest.py`),
  дневной прогон НЕ запускает все 12 000 тестов: он запускает `CORE_SMOKE` + изменённые
  тестовые файлы и явно пишет `::notice`, что полный набор отложен на ночной `nightly.yml`.
- Отказ закрыт: отсутствие любого файла из `CORE_SMOKE`, сбой `git diff` или сбой
  `test_select` завершают шаг кодом 2 (красный check), а не пустым зелёным.
"""
from __future__ import annotations

import contextlib
import argparse
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools import test_select  # noqa: E402

CORE_SMOKE = (
    "tests/test_ci_workflow_shape.py",
    "tests/test_block_heavy_tests_daytime.py",
    "tests/test_prompt_enhancer_hook.py",
    "tests/test_chat_headsup_hook.py",
    "install/tests/test_wire_chat_assist.py",
    "install/tests/test_wire_heavy_test_guard.py",
)

# Минимальный smoke только из приватных тестов для режима --private-only
# (открытые тесты и хуки покрыты полным прогоном public-ci в облаке GitHub Actions).
PRIVATE_SMOKE = (
    "tests/test_ci_workflow_shape.py",
    "install/tests/test_pre_push_private_ci.py",
    "install/tests/test_ci_tmpdir.py",
)

SPLIT_CONF = ".github/repo-split.conf"

# Проверено отдельным быстрым гейтом guards (manifest_sha.py) — не форсируем full.
GUARDS_COVERED = frozenset({"manifest.yaml", "manifest.private.yaml"})

# Порог «широкого транзитивного графа»: если статическая карта задела больше этого
# числа тестовых файлов (напр. правка центрального `hw_run.py`), дневной прогон
# ограничивается `CORE_SMOKE` + изменёнными и прямыми тестами, а транзитивный хвост
# откладывается на ночной `nightly.yml`.
MAX_FAST_FILES = 20


def _summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)
    except OSError:
        print("warning: GITHUB_STEP_SUMMARY не записан", file=sys.stderr)


def _changed_files(base_ref: str) -> list[str]:
    if base_ref and set(base_ref) != {"0"}:
        if base_ref.startswith("-"):
            raise RuntimeError(f"недопустимое имя базы (начинается с '-'): {base_ref!r}")
        verify = subprocess.run(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}"],
            cwd=ROOT, capture_output=True, text=True,
        )
        if verify.returncode != 0:
            raise RuntimeError(f"не удалось проверить коммит заданной базы {base_ref!r}")
        resolved = verify.stdout.strip()
        # Явно заданная база обязана существовать: молчаливый откат на HEAD~1 теряет файлы многокоммитного PR.
        for cmd in (
            ["git", "diff", "--name-only", f"{resolved}...HEAD"],
            ["git", "diff", "--name-only", resolved, "HEAD"],
        ):
            res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
            if res.returncode == 0:
                return [line.strip() for line in res.stdout.splitlines() if line.strip()]
        raise RuntimeError(f"не удалось вычислить git diff от заданной базы {base_ref!r}")
    res = subprocess.run(["git", "diff", "--name-only", "HEAD~1", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    if res.returncode == 0:
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]
    raise RuntimeError("не удалось вычислить git diff от HEAD~1")


def _run_selector(files: list[str]):
    known = test_select.tracked(ROOT)
    all_known = list(dict.fromkeys([*known, *[p for p in files if (ROOT / p).is_file()]]))
    graph = test_select.Graph.build(ROOT, all_known)
    return graph.select([("M", p) for p in files])


def _direct_tests(filtered: list[str], selected_existing: set[str]) -> set[str]:
    """Изменённые тестовые файлы + прямые `test_<stem>.py` для изменённых модулей."""
    direct = {
        p for p in filtered
        if pathlib.Path(p).name.startswith("test_") and p.endswith(".py") and (ROOT / p).is_file()
    }
    stems = {
        pathlib.Path(p).stem
        for p in filtered
        if p.endswith(".py") and not pathlib.Path(p).name.startswith("test_")
    }
    if stems:
        expected_names = {f"test_{s}.py" for s in stems}
        for p in selected_existing:
            if pathlib.Path(p).name in expected_names:
                direct.add(p)
    return direct


_REL_RE = re.compile(r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$")


def _valid_rel(path: str) -> bool:
    return bool(_REL_RE.fullmatch(path)) and all(part not in (".", "..") for part in path.split("/"))


def _read_split_conf_text(root: pathlib.Path, conf_ref: str) -> str:
    """Читает доверенный `.github/repo-split.conf` без нормализации CRLF (как `export.sh`):
    на PR (`conf_ref` = база PR) — из базы, как в `public-preview.yml`, чтобы новый тест в PR
    не исключался до слияния; на push в `main` (`conf_ref` пуст) — из рабочего дерева HEAD."""
    if conf_ref and set(conf_ref) != {"0"}:
        if conf_ref.startswith("-"):
            raise RuntimeError(f"недопустимое имя ревизии конфига (начинается с '-'): {conf_ref!r}")
        res = subprocess.run(
            ["git", "show", f"{conf_ref}:{SPLIT_CONF}"],
            cwd=root, capture_output=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"не удалось прочитать {SPLIT_CONF} из {conf_ref!r}")
        return res.stdout.decode("utf-8")
    conf = root / SPLIT_CONF
    if not conf.is_file():
        raise RuntimeError(f"отсутствует {SPLIT_CONF} для режима --private-only")
    return conf.read_bytes().decode("utf-8")


def _parse_split_conf(text: str) -> tuple[str, list[tuple[str, str]], list[str]]:
    """Строгий fail-closed разбор `.github/repo-split.conf` по точным правилам `export.sh`
    (разбиение строго по LF без нормализации CRLF/пробелов, отказ на пустых/абсолютных путях)."""
    scheme = ""
    prefix = ""
    includes: list[tuple[str, str]] = []
    excludes: list[str] = []
    for raw in text.split("\n"):
        if not raw or raw.startswith("#"):
            continue
        if "=" not in raw:
            continue
        key, val = raw.split("=", 1)
        if key == "SCHEME":
            scheme = val
        elif key == "PREFIX":
            prefix = val
        elif key == "INCLUDE":
            if ":" in val:
                src, dst = val.split(":", 1)
                if ":" in dst or not _valid_rel(src) or not _valid_rel(dst):
                    raise RuntimeError(f"{SPLIT_CONF}: некорректная строка INCLUDE={val!r}")
            else:
                src = dst = val
                if not _valid_rel(src):
                    raise RuntimeError(f"{SPLIT_CONF}: некорректная строка INCLUDE={val!r}")
            includes.append((src, dst))
        elif key == "EXCLUDE":
            if ":" in val or not _valid_rel(val):
                raise RuntimeError(f"{SPLIT_CONF}: некорректная строка EXCLUDE={val!r}")
            excludes.append(val)
    if scheme != "snapshot":
        raise RuntimeError(f"{SPLIT_CONF}: ожидается SCHEME=snapshot, получено {scheme!r}")
    if prefix != "." and not _valid_rel(prefix):
        raise RuntimeError(f"{SPLIT_CONF}: некорректный PREFIX={prefix!r}")
    if not includes:
        raise RuntimeError(f"{SPLIT_CONF}: пустой список INCLUDE=")
    return prefix, includes, excludes


def _exported_public_tests(root: pathlib.Path, known_files: list[str], conf_ref: str = "") -> set[str]:
    """Исходные пути тестов, реально покрытых `public-ci` (с учётом PREFIX, INCLUDE,
    EXCLUDE, запрета пустого INCLUDE и дублирующегося назначения, а также правила сбора
    имени тестового файла в `public/workflows/preview.yml`)."""
    prefix, includes, excludes = _parse_split_conf(_read_split_conf_text(root, conf_ref))
    base = "" if prefix == "." else f"{prefix}/"
    pub_to_src: dict[str, str] = {}
    head_includes = set(includes)
    if conf_ref and set(conf_ref) != {"0"}:
        head_includes = set(_parse_split_conf(_read_split_conf_text(root, ""))[1])
    for src, dst in includes:
        from_path = f"{base}{src}"
        matched = [
            f for f in known_files
            if f == from_path or f.startswith(from_path + "/")
        ]
        # Строку убрал сам PR: какие её файлы попадут в preview, решает pr_lists в export.sh.
        # Здесь это не угадываем: её тесты идут в закрытом прогоне, лишний запуск безвреден.
        if (src, dst) not in head_includes:
            continue
        if not matched:
            raise RuntimeError(f"{SPLIT_CONF}: INCLUDE={src} не совпал ни с одним файлом")
        for f in matched:
            rel = f[len(from_path):]
            pub = f"{dst}{rel}"
            if pub in pub_to_src:
                raise RuntimeError(f"{SPLIT_CONF}: дублирующийся публичный путь {pub!r}")
            pub_to_src[pub] = f
    for exc in excludes:
        for pub in list(pub_to_src):
            if pub == exc or pub.startswith(exc + "/"):
                pub_to_src.pop(pub, None)
    # Исключаем из private CI только те исходники, чьё публичное имя действительно
    # собирается как тест в `public/workflows/preview.yml`.
    return {src for pub, src in pub_to_src.items() if _is_test_file(pub)}


def _only_here(root: pathlib.Path, changed: list[str], base_ref: str) -> set[str]:
    """Изменённые файлы, которых в облаке может не быть. Preview не берёт точную копию закрытого
    файла (pr_lists в export.sh); здесь отбор строже: любое содержимое, которое уже есть где-то
    в базе, новый и необычный файл остаются в закрытом прогоне."""
    if not base_ref or set(base_ref) == {"0"}:
        return set(changed)

    def entries(ref: str) -> dict[str, tuple[str, str]]:
        out = subprocess.run(["git", "ls-tree", "-r", "-z", ref], cwd=root, capture_output=True, check=True).stdout
        rows = (row.split("\t", 1) for row in out.decode("utf-8", "surrogateescape").split("\0") if row)
        return {path: (meta.split()[0], meta.split()[2]) for meta, path in rows}

    base = entries(base_ref)
    known = {blob for _mode, blob in base.values()}
    parents = subprocess.run(["git", "rev-parse", "HEAD^@"], cwd=root, capture_output=True, text=True, check=True)
    if len(parents.stdout.split()) > 1:  # merge-коммит PR: база preview — его первый родитель
        known |= {blob for _mode, blob in entries("HEAD^1").values()}
    head = entries("HEAD")
    return {path for path in changed
            if path not in head or path not in base or head[path][0] not in ("100644", "100755") or head[path][1] in known}


def _is_test_file(rel: str) -> bool:
    name = pathlib.Path(rel).name
    return rel != "tools/test_select.py" and (
        (name.startswith("test_") and name.endswith(".py")) or name.endswith("_test.py")
    )


def _all_private_tests(root: pathlib.Path, known_files: list[str], public_tests: set[str]) -> set[str]:
    return {
        f for f in known_files
        if _is_test_file(f) and f not in public_tests and (root / f).is_file()
    }


def select_fast_targets(
    base_ref: str,
    *,
    private_only: bool = False,
    split_conf_ref: str | None = None,
) -> tuple[list[str], str]:
    smoke_tuple = PRIVATE_SMOKE if private_only else CORE_SMOKE
    missing_smoke = [p for p in smoke_tuple if not (ROOT / p).is_file()]
    if missing_smoke:
        raise RuntimeError(f"отсутствуют обязательные smoke-тесты: {', '.join(missing_smoke)}")

    changed = _changed_files(base_ref)
    filtered = [p for p in changed if p not in GUARDS_COVERED]
    smoke_set = set(smoke_tuple)

    public_tests: set[str] = set()
    known_files: list[str] = []
    if private_only:
        conf_ref = base_ref if split_conf_ref is None else split_conf_ref
        known_files = list(dict.fromkeys([*test_select.tracked(ROOT), *[p for p in changed if (ROOT / p).is_file()]]))
        # Открытый изменённый тест идёт только в облаке. Здесь остаётся тот, которого там может не
        # быть (_only_here): иначе он не запустился бы нигде.
        public_tests = _exported_public_tests(ROOT, known_files, conf_ref) - _only_here(ROOT, changed, base_ref)

    if not filtered:
        chosen = sorted(smoke_set)
        if private_only:
            return chosen, f"Fast CI (private-only, только guards-файлы): запущен private smoke ({len(chosen)} файлов)"
        return chosen, f"Fast CI (только guards-файлы): запущен core smoke ({len(chosen)} файлов)"

    sel = _run_selector(filtered)
    if sel.full:
        if private_only:
            all_priv = _all_private_tests(ROOT, known_files, public_tests)
            chosen = sorted(smoke_set | all_priv)
            why = "; ".join(sel.why_full or ["full-trigger"])
            note = (
                f"Fast CI (private-only full, открытые тесты идут в public-ci): {why}; "
                f"запущены все {len(chosen)} приватных тестовых файлов (без откладывания на nightly)"
            )
            return chosen, note
        changed_tests = _direct_tests(filtered, set())
        chosen = sorted(smoke_set | changed_tests)
        why = "; ".join(sel.why_full or ["full-trigger"])
        note = (
            f"Fast CI (полный набор отложен на ночной nightly): {why}; "
            f"запущено {len(chosen)} целевых+smoke файлов"
        )
        return chosen, note

    selected_existing = {p for p in sel.selected if (ROOT / p).is_file()}
    if private_only:
        # Добавляем напрямую изменённые тестовые файлы (даже если их каталог вне test_select.TEST_DIRS)
        # и обёртки companion-пакетов (чьи внутренние test_build.py требуют COMPANION_UPSTREAM_SOURCE).
        direct_changed_tests = {p for p in filtered if _is_test_file(p) and (ROOT / p).is_file()}
        if any(p.startswith("tools/codex-companion-") for p in filtered):
            for wrapper in ("tests/test_companion_builds.py", "tests/test_companion_busy_package.py"):
                if (ROOT / wrapper).is_file():
                    direct_changed_tests.add(wrapper)
        candidate_tests = selected_existing | direct_changed_tests
        skipped_public = sum(1 for p in candidate_tests if p in public_tests)
        selected_private = {p for p in candidate_tests if p not in public_tests}
        # В режиме --private-only ночной страховки нет: запускаем ВСЕ затронутые приватные тесты без усечения.
        chosen = sorted(smoke_set | selected_private)
        note = (
            f"Fast CI (private-only): private smoke ({len(smoke_set)}) + все затронутые приватные "
            f"({len(selected_private)}) = {len(chosen)} файлов (открытые {skipped_public} покрыты public-ci)"
        )
        return chosen, note

    if len(selected_existing) > MAX_FAST_FILES:
        direct = _direct_tests(filtered, selected_existing)
        chosen = sorted(smoke_set | direct)
        note = (
            f"Fast CI (широкий граф: {len(selected_existing)} затронутых > {MAX_FAST_FILES}, "
            f"транзитивный хвост отложен на ночной nightly): запущено {len(chosen)} целевых+smoke файлов"
        )
        return chosen, note

    chosen = sorted(smoke_set | selected_existing)
    note = f"Fast CI: core smoke ({len(smoke_set)}) + затронутые ({len(selected_existing)}) = {len(chosen)} файлов"
    return chosen, note


MAX_SKIPPED_BYTES = 32768  # список идёт через переменную среды и квитанцию


def _batches(targets: list[str]) -> list[list[str]]:
    """Одноимённые файлы — в разные запуски pytest; тесты одного файла — в один."""
    batches: list[list[str]] = []
    place: dict[str, int] = {}
    seen: dict[str, int] = {}
    for target in targets:
        path = target.split("::", 1)[0]
        if path not in place:
            name = pathlib.Path(path).name
            place[path] = seen.get(name, 0)
            seen[name] = place[path] + 1
        while place[path] >= len(batches):
            batches.append([])
        batches[place[path]].append(target)
    return batches


def _selection(targets: list[str]) -> str:
    """Отпечаток того, что этот прогон обязан проверить: на одном дереве выбор зависит и от настроек git."""
    facts = [sorted(targets), os.environ.get("HW_NIGHTLY_COMPANION") or ""]
    return hashlib.sha256(json.dumps(facts).encode()).hexdigest()


def _only_from_receipt(raw: str, targets: list[str]) -> dict | None:
    """Что собрано и пропущено в прогоне PR на этом же дереве. Запись чужая: берётся, только если PR выбрал
    те же файлы и каждый названный тест — из них. Иначе None — идёт весь выбор."""
    try:
        receipt = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(receipt, dict) or receipt.get("selection") != _selection(targets):
        return None
    ids = receipt.get("tests")
    if not isinstance(ids, list) or not all(isinstance(i, str) and i.split("::", 1)[0] in set(targets) for i in ids):
        return None
    collected = receipt.get("collected")
    if (not isinstance(collected, list) or len(collected) != len(_batches(targets))
            or not all(isinstance(c, str) and c for c in collected)):
        return None
    return {"collected": collected, "tests": ids}


def _run_batches(targets: list[str], deadline: float, before: dict | None = None) -> tuple[int, dict | None]:
    """(код, что собрано и пропущено); None — какой-то запуск этого не записал. before — такая же запись PR:
    запуск, собравший то же самое, повторяет только пропущенное там."""
    result, skipped, collected = 0, set(), []
    known = True
    # Вывод шага пишет только этот прогон: тесты сами запускают его код и дописали бы свой список.
    # Чужие ключи pytest с раннера сузили бы прогон незаметно для квитанции.
    env = {name: value for name, value in os.environ.items() if name not in ("GITHUB_OUTPUT", "PYTEST_ADDOPTS")}
    try:
        scratch = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    except OSError:  # нет места под список — тесты идут без него, квитанции не будет
        scratch = contextlib.nullcontext()
    with scratch as tmp:
        for number, batch in enumerate(_batches(targets)):
            out = pathlib.Path(tmp, f"{number}.json") if tmp else pathlib.Path(os.devnull)
            only = ""
            if before and tmp:
                try:
                    receipt = pathlib.Path(tmp, f"{number}.before.json")
                    receipt.write_text(json.dumps({"collected": before["collected"][number], "tests": [
                        name for name in before["tests"] if name.split("::", 1)[0] in batch]}),
                                       encoding="utf-8")
                    only = str(receipt)
                except OSError:  # не записать квитанцию — идёт весь запуск
                    print("warning: квитанция PR не записана, идут все тесты", file=sys.stderr)
            proc = subprocess.run(
                [sys.executable, str(pathlib.Path(__file__).with_name("pytest_skips.py")), str(out), only,
                 # confcutdir: с -c /dev/null pytest считает границей /dev и обходит все папки выше дерева
                 # (17 с вместо 0,01 с на TMPDIR с десятками тысяч записей, замер 23.12.2026).
                 "-c", os.devnull, "--rootdir", str(ROOT), "--confcutdir", str(ROOT), *batch, "-o", "faulthandler_timeout=180", "-q"],
                cwd=ROOT,
                env=env,
                timeout=max(0, deadline - time.monotonic()),
            )
            if result in (0, 4, 5) and proc.returncode:  # упавший тест важнее, чем «тестов не нашлось»
                result = proc.returncode if proc.returncode not in (4, 5) else result or proc.returncode
            try:
                seen = json.loads(out.read_text(encoding="utf-8"))
                skipped.update(seen["tests"])
                collected.append(seen["collected"])
            except (OSError, ValueError):
                known = False
    return result, {"collected": collected, "tests": sorted(skipped)} if known else None


def _publish_skipped(seen: dict | None, targets: list[str]) -> None:
    """Вывод шага для квитанции. Не записан — квитанции не будет, main повторит весь выбор."""
    path = os.environ.get("GITHUB_OUTPUT")
    text = json.dumps({"selection": _selection(targets), **(seen or {})})
    if not path or seen is None or len(text) > MAX_SKIPPED_BYTES:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"skipped={text}\n")
    except OSError:
        print("warning: список пропущенных тестов не записан", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Быстрый дневной прогон тестов (core smoke + затронутые).")
    ap.add_argument("--base", default=os.environ.get("HW_CI_BASE_SHA", ""), help="Базовый SHA для git diff.")
    ap.add_argument(
        "--split-conf-ref",
        default=os.environ.get("HW_SPLIT_CONF_REF"),
        help="Ревизия для чтения .github/repo-split.conf (на PR — база PR, на push в main — пусто/HEAD).",
    )
    ap.add_argument("--dry-run", action="store_true", help="Только вывести список выбранных файлов.")
    ap.add_argument(
        "--private-only",
        action="store_true",
        help="Запускать только приватные тесты (исключая открытые файлы из .github/repo-split.conf).",
    )
    args = ap.parse_args(argv)

    try:
        if args.private_only:
            targets, note = select_fast_targets(
                args.base, private_only=True, split_conf_ref=args.split_conf_ref
            )
        else:
            targets, note = select_fast_targets(args.base)
    except Exception as exc:
        print(f"::error title=Fast CI selector failed::{exc}", file=sys.stderr)
        return 2

    print(f"::notice title=Fast CI::{note}")
    _summary(f"### Fast CI\n{note}\n")
    if args.dry_run:
        for t in targets:
            print(t)
        return 0

    os.environ["PYTHONPATH"] = "."
    if args.private_only and any(
        t.startswith("tools/codex-companion-") or t == "tests/test_companion_builds.py"
        for t in targets
    ) and any(
        p.startswith("tools/codex-companion-") or p == "tests/test_companion_builds.py"
        for p in _changed_files(args.base)
    ):
        os.environ["HW_NIGHTLY_COMPANION"] = "1"
    # Быстрый дневной прогон (единицы файлов, < 100 МБ RAM) не занимает тяжёлый слот hw_permit,
    # чтобы не стоять в очереди за чужими долгими прогонами.
    if not targets:
        return 2
    deadline = time.monotonic() + 600
    only = _only_from_receipt(os.environ.get("HW_CI_ONLY") or "null", targets)
    try:
        if only is not None:
            print("::notice title=Fast CI::PR проверил это же дерево; если собраны те же тесты, "
                  f"повторяются только пропущенные там: {len(only['tests'])}")
        result, seen = _run_batches(targets, deadline, only)
        if only is None:
            _publish_skipped(seen, targets)
        return result
    except subprocess.TimeoutExpired:
        print("::error title=Fast CI timeout::быстрый прогон превысил 600с", file=sys.stderr)
        return 124


if __name__ == "__main__":
    raise SystemExit(main())
