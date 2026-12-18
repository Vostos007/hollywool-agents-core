"""Тесты репозитория: install/tests, orchestration/tests, tests, tools/tests, tools/hw-run/tests, tools/memory/tests и tools/scanner.

Полный набор идёт под семафором тяжёлой работы hw_permit (наряд
svyaz-board-automerge): вид tests, любой свободный слот вида. Лимит теперь на
репозиторий (задача 04.11, уточняет решение владельца от 26.09): один
активный прогон (GITHUB_RUN_ID) на GITHUB_REPOSITORY, job-ы одного прогона
делят бюджет, чужие репозитории идут рядом. Умолчание числа слотов вида (3,
решение владельца п.14, фиксирует test_hw_permit_mem_reaper) не меняется.

Ожидание слота — не бесконечное и не мгновенный отказ: timeout_s=600
заметно длиннее типичного полного прогона на этой машине (замеры G1:
358 с и 336 с) и заметно короче потолка гейта G1 `timeout 1200`, чтобы
таймаут семафора не съедал бюджет самого прогона.

В CI (GITHUB_ACTIONS=true) ожидание 3000 с: слоты общие с раннерами других
репозиториев и локальным гейтом, при очереди из 3–4 PR 600 с не хватало, и job падал
NOT-RUN без единого теста (21.10: #376, #314, #187). Потолка G1 у job нет
(умолчание GitHub 360 мин), а concurrency GitHub не годится — в группе ждёт
одна заявка, остальные отменяются.

Аварийный проход (Б3, 05.11): HW_PERMIT_URGENT=1 занимает обычный слот с приоритетом очереди,
при всех занятых ждёт первый свободный; учитывает общий бюджет памяти.
HW_PERMIT_MAX_RUNTIME_S (секунды, больше нуля) обязателен,
по истечении дерево гасится, код 124 без NOT-RUN. Без срока шаг отказывает кодом 2,
pytest не запускается.

Наблюдение селектора тестов (аудит П10) — режим тени: полный набор идёт всегда, наблюдение не
влияет на обязательный CI — код, время, отмену. Здесь (обязательном шаге) только одно: в CI на
pull_request к команде pytest добавляется плагин -p tools.test_select. Отчёт упавших плагин пишет
в место, которое назвал workflow (TEST_SELECT_REPORT — фиксированный путь в RUNNER_TEMP), и ничего
не трогает: не бросает и не меняет код возврата pytest. Отчёт уходит артефактом в отдельный workflow
test-select-shadow.yml, где его читает .github/checks/observe_test_select.py (карта, merge-base и
сводка — там). До pytest шаг не делает ничего, кроме прежней проверки, что плагин загрузится тем же
интерпретатором (не загрузится — pytest кончится кодом 4). Уборку отчёта прошлого запуска делает
отдельный шаг workflow перед этим скриптом: одно место решения, безусловное и вне кода набора.

Время шага (06.12, задача #650): после каждого исхода сводка шага и строка ::notice дают раздельно
ожидание слота hw_permit и время самого pytest, и исход — прошёл, красный или NOT-RUN. Так долгое
ожидание очереди не выглядит медленными тестами. Время назначения раннера GitHub шаг не видит: оно
берётся из API задания (created_at → started_at). Запись сводки не меняет код возврата.
"""
import os, pathlib, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parents[2]  # корень репозитория
sys.path.insert(0, str(ROOT / "orchestration"))
import hw_permit  # noqa: E402

PLUGIN = "tools.test_select"  # плагин наблюдения — тот же модуль, что и селектор
_PROBE = "import tools.test_select"  # дословно `import <PLUGIN>`: карте селектора видна зависимость, не вычисляемое имя
FAILED_ENV = "TEST_SELECT_FAILED"  # куда плагин пишет отчёт; обязан совпадать с test_select.FAILED_ENV
REPORT_ENV = "TEST_SELECT_REPORT"  # место отчёта: задаёт ci.yml шагу pytest, то же место читает задание наблюдения

tests = sorted(pathlib.Path("install/tests").glob("test_*.py")) + \
        sorted(pathlib.Path("orchestration/tests").glob("test_*.py")) + \
        sorted(pathlib.Path("tests").glob("test_*.py")) + \
        sorted(pathlib.Path("tools/tests").glob("test_*.py")) + \
        sorted(pathlib.Path("tools/hw-run/tests").glob("test_*.py")) + \
        sorted(pathlib.Path("tools/memory/tests").glob("test_*.py")) + \
        sorted(pathlib.Path("tools/scanner").glob("test_*.py"))
if not tests:
    print("тестов пока нет — скелет")
    sys.exit(0)


def _summary(text: str) -> None:
    """Необязательный отчёт шага: неудача записи меняет только stderr, не rc."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)
    except OSError:  # текст фиксированный: без путей
        print("warning: GITHUB_STEP_SUMMARY не записан", file=sys.stderr)


def _mmss(seconds) -> str:
    """Секунды → м:сс; нет замера — «не замерено» (выдумывать время нельзя)."""
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds < 0:
        return "не замерено"
    whole = int(seconds)
    return f"{whole // 60}:{whole % 60:02d}"


def _timing(stats: dict, rc: int, not_run: bool) -> None:
    """Раздельное время шага: ожидание слота, pytest, исход. Только отчёт: rc не трогает."""
    if not_run:
        outcome, run = "NOT-RUN (слот не получен, pytest не запускался)", "не запускался"
    else:
        outcome = "прошёл" if rc == 0 else f"красный (rc {rc})"
        run = _mmss(stats.get("run_s"))
    wait = _mmss(stats.get("wait_s"))
    print(f"::notice title=Время шага tests::ожидание hw_permit {wait}; pytest {run}; исход {outcome}")
    _summary("### Время шага tests\n\n| ожидание hw_permit | pytest | исход |\n|---|---|---|\n"
             f"| {wait} | {run} | {outcome} |\n")


def _observing() -> bool:
    """Наблюдение включено только в CI на pull_request. Под pytest (проверки этого скрипта) его нет:
    команда pytest и итог те же, что до наблюдения."""
    return "PYTEST_CURRENT_TEST" not in os.environ and os.environ.get("GITHUB_ACTIONS") == "true" \
        and os.environ.get("GITHUB_EVENT_NAME") == "pull_request"


def _plugin_loads() -> bool:
    """Плагин обязан загрузиться в том же интерпретаторе, каталоге и окружении, что и pytest: не
    загрузится — pytest кончится кодом 4, и зелёный прогон станет красным. Импортируем его тем же
    интерпретатором до запуска; не вышло — наблюдения нет, команда прежняя."""
    try:
        probe = subprocess.run([sys.executable, "-c", _PROBE], capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


try:  # P2 (Opus): pip install на PEP 668 (Homebrew) обрывал гейт до первого теста
    import pytest  # noqa: F401
except ImportError:
    print("pytest не установлен: python3 -m pip install pytest (в CI - шаг setup)", file=sys.stderr)
    sys.exit(1)
urgent = os.environ.get("HW_PERMIT_URGENT") == "1"
max_runtime = None
raw_runtime = os.environ.get("HW_PERMIT_MAX_RUNTIME_S", "")
if urgent or raw_runtime:
    try:
        max_runtime = float(raw_runtime)
    except ValueError:
        max_runtime = None
    if not hw_permit._valid_runtime(max_runtime):
        print("error: urgent требует HW_PERMIT_MAX_RUNTIME_S больше нуля (секунды)", file=sys.stderr)
        sys.exit(2)
    max_runtime = int(max_runtime) if max_runtime == int(max_runtime) else max_runtime
os.environ["PYTHONPATH"] = "."  # P2 (Opus): "." обязан выигрывать; cmd_run копирует окружение
report = os.environ.get(REPORT_ENV)  # место отчёта — от ci.yml: одно с workflow наблюдения
# Переменную плагина скрипт ставит и снимает только сам: её прежнее значение (например, у обрамляющего pytest,
# в котором проверки запускают этот скрипт через runpy) после выхода возвращается как было. Иначе finally
# снимал чужую переменную, и плагин полного набора CI не мог записать итог сессии (аудит П10, 28.11).
previous = os.environ.get(FAILED_ENV)
plugin_set = False
if _observing():
    if not report:
        print("warning: место отчёта селектора не задано, селектор не посчитан", file=sys.stderr)
    elif _plugin_loads():
        os.environ[FAILED_ENV] = report  # только окружению pytest: в GITHUB_ENV шаг не пишет
        plugin_set = True
    else:
        print("warning: плагин наблюдения не загрузится, селектор не посчитан", file=sys.stderr)
stats: dict = {}  # wait_s и run_s пишет run_result: замер своего вызова
try:
    rc, not_run = hw_permit.run_result(
        "tests",
        [sys.executable, "-m", "pytest", "install/tests", "orchestration/tests", "tests", "tools/tests", "tools/hw-run/tests", "tools/memory/tests", "tools/scanner", "-o", "faulthandler_timeout=900", "-q"]
        + (["-p", PLUGIN] if plugin_set else []),
        timeout_s=3000 if os.environ.get("GITHUB_ACTIONS") == "true" else 600,
        stats=stats,
        **({"urgent": True, "max_runtime_s": max_runtime} if urgent else
           {"max_runtime_s": max_runtime} if max_runtime is not None else {}),
    )
    if rc == 124 and not_run:  # слот не получен: pytest не стартовал — not-run; 124 самих тестов сюда не попадает
        note = ("NOT-RUN: ожидание слота tests истекло (rc 124), pytest не запускался; "
                "тесты не пройдены и не провалены, нужен повторный прогон того же SHA, когда слот освободится")
        print(f"::error title=NOT-RUN (не тесты упали)::{note}", file=sys.stderr)
        _summary(f"### NOT-RUN\n{note}\n")
    _timing(stats, rc, bool(rc == 124 and not_run))
    sys.exit(rc)  # код не меняется: красный шаг без доказательства — не зелёный; наблюдения здесь нет
finally:
    if plugin_set:
        if previous is None:
            os.environ.pop(FAILED_ENV, None)
        else:
            os.environ[FAILED_ENV] = previous
