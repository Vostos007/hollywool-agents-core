"""Наблюдение селектора тестов (аудит П10): отдельный workflow после завершения обязательного прогона ci.yml.

Обязательный прогон (задание tests, .github/checks/run_tests.py) только подключает плагин к pytest и отдаёт
его отчёт артефактом: плагин пишет отчёт в фиксированное место RUNNER_TEMP (TEST_SELECT_REPORT) и не трогает
код возврата pytest, карта в обязательном шаге не строится. Workflow test-select-shadow.yml запускается по
завершении ci.yml (workflow_run), скачивает отчёт того прогона в то же место своего RUNNER_TEMP и вызывает
этот скрипт. Здесь отчёт читается, по head PR берётся diff — и в GITHUB_STEP_SUMMARY пишется, что выбрал бы
селектор и что упало вне этого выбора.

Откуда что берётся. Событие workflow_run исполняет код default-ветки: этот скрипт и модуль селектора
(tools/test_select.py) — из её чекаута (ROOT). Дерево head PR — второй чекаут, для скрипта только данные:
TEST_SELECT_HEAD называет его каталог, observe читает оттуда тексты файлов и git-историю; ничего из этого
каталога не импортируется и не запускается — на sys.path его нет.

Чужой отчёт не читается. Ожидаемые номер и попытка прогона (TEST_SELECT_RUN_ID, TEST_SELECT_RUN_ATTEMPT)
обязаны совпасть с отметкой в отчёте (run_id, run_attempt — их ставит плагин из GITHUB_RUN_ID и
GITHUB_RUN_ATTEMPT прогона ci.yml): не совпали или отметки нет — одна строка «отчёт не от этого прогона»,
без git и карты. Отчёта нет (файла или отметки начала сессии в нём нет), сессия оборвана, дерево уже в base —
тоже по одной строке. TEST_SELECT_BASE — коммит base-ветки на момент запуска ci.yml; пусто — origin/main.

В команде стоит `timeout` короче потолка задания: шаг кончается кодом 124, который гасит continue-on-error
задания, а до потолка задания дело не доходит. Скрипт всегда возвращает 0. Любая его неудача — предупреждение
в stderr и одна строка в сводке, текст фиксированный: без путей и без значений переменных окружения.
"""
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]  # чекаут default-ветки: отсюда исполняются скрипт и селектор
HEAD_ENV = "TEST_SELECT_HEAD"  # каталог дерева head PR — только данные; нет — дерево самого чекаута
BASE_ENV = "TEST_SELECT_BASE"  # коммит base-ветки на момент запуска ci.yml; пусто — origin/main
RUN_ENV = ("TEST_SELECT_RUN_ID", "TEST_SELECT_RUN_ATTEMPT")  # прогон, чей отчёт скачан
BASE = "origin/main"


def _summary(text: str) -> None:
    """Сводка задания: не записалась — предупреждение в stderr, код возврата всё равно 0."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)
    except OSError:
        print("warning: GITHUB_STEP_SUMMARY не записан", file=sys.stderr)


def main() -> int:
    lines = []
    try:
        sys.path.insert(0, str(ROOT / "tools"))
        import test_select  # noqa: E402  — машина и интерпретатор здесь другие, чем у задания tests: не загрузится — предупреждение ниже
        head = pathlib.Path(os.environ.get(HEAD_ENV) or ROOT)  # данные: не добавляется на sys.path
        base = os.environ.get(BASE_ENV) or BASE
        # Ожидаемая отметка в отчёте — из workflow: номер и попытка прогона, чей артефакт скачан. Не GITHUB_RUN_ID
        # этого прогона: у наблюдения он свой, и с ним всякий отчёт был бы «чужим».
        run = tuple(os.environ.get(name, "") for name in RUN_ENV)
        lines = test_select.observe(head, os.environ.get(test_select.REPORT_ENV), base=base, run=run)
    except Exception as exc:  # имя исключения — не путь и не значение: его и печатаем
        print(f"warning: селектор тестов не посчитан ({type(exc).__name__})", file=sys.stderr)
        lines = [f"предупреждение: селектор не посчитан: ошибка наблюдения ({type(exc).__name__})"]
    _summary("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
