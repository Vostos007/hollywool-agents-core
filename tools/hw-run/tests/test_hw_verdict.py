"""hw_verdict: один разбор ответа ревьюера для hw-run и координатора (задача #185).

Таблица критериев: возврат с блокирующей находкой, только заметки, строгий путь
с заметками, испорченный ответ, чужой SHA, JSON-пример внутри ошибки.
Круг 4 — запрет по умолчанию: нераспознанное (пункт без пометки или вне грамматики,
иная серьёзность JSON, незакрытый блок кода) — блокирующее; тест-свойство: ядовитая
строка в любой позиции ответа не делает его «принятее».
Круг 5 — разрешительная грамматика ВСЕГО ответа: принимающий итог (ПРИНЯТО, «ПРИНЯТО
с заметками», понижение ВОЗВРАТ) возможен только для ответа «ВЕРДИКТ: <слово>» / «SHA: <hex>» /
пункты «- `путь:строка` · **note** · текст» с чистыми продолжениями; любая иная строка —
ВОЗВРАТ или «НЕ ПРИНЯТО: ответ не по грамматике: строка N». Прежний якорь «Вердикт: …»
последней строкой читается, но принимающим не бывает. JSON — без повторных ключей и с ключами
верхнего уровня только контракта.
Внешнее поведение: вход — текст ответа (+ ожидаемый SHA, уровень пути), выход —
вердикт со списками блокирующих находок и заметок. Сети и настоящих агентов нет.
"""

import hashlib
import inspect
import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_accept  # noqa: E402
import hw_run  # noqa: E402
import hw_verdict  # noqa: E402
import verdict_replay  # noqa: E402
from test_hw_run import _pi_says, _pi_says_raw, env, fake, plain_env  # noqa: E402, F401 (env — фикстура)

SHA = "a" * 64
OTHER = "b" * 64
GIT_SHA = "0123456789abcdef0123456789abcdef01234567"  # ожидаемый HEAD: полный git-SHA
FOREIGN_SHA = "fedcba9876543210fedcba9876543210fedcba98"

BLOCKING = [{"file": "src/pay.py", "line": 12, "severity": "P1",
             "scenario": "отмена оплаты уводит заказ в минус", "class": "деньги",
             "evidence": "падение test_refund"}]
# заметка JSON — только severity ровно «note» (круг 4): иная серьёзность, даже знакомая на глаз
# (P3), — блокирующая; scenario в классификации не участвует
NOTE = [{"file": "README.md", "line": 3, "severity": "note", "scenario": "",
         "class": "текст", "evidence": "опечатка в слове"}]


def _answer(verdict, sha=SHA, reasons=None, findings=None):
    obj = {"verdict": verdict, "sha": sha,
           "reasons": reasons if reasons is not None else ["проверено"]}
    if findings is not None:
        obj["findings"] = findings
    return json.dumps(obj, ensure_ascii=False)


def _parsed(verdict, sha=SHA, reasons=None, findings=None, strict=False):
    return hw_verdict.parse_verdict(_answer(verdict, sha, reasons, findings), SHA, strict=strict)


# --- таблица обычного и строгого пути ---------------------------------------------------------


@pytest.mark.parametrize(
    ("verdict", "findings", "strict", "expected"),
    [
        # блокирующая находка (серьёзность не note) — на обоих путях ВОЗВРАТ
        ("ВОЗВРАТ", BLOCKING, False, "ВОЗВРАТ"),
        ("ВОЗВРАТ", BLOCKING, True, "ВОЗВРАТ"),
        # только заметки: обычный путь — «ПРИНЯТО с заметками», строгий — ВОЗВРАТ
        ("ВОЗВРАТ", NOTE, False, "ПРИНЯТО с заметками"),
        ("ВОЗВРАТ", NOTE, True, "ВОЗВРАТ"),
    ],
)
def test_return_by_severity(verdict, findings, strict, expected):
    result = _parsed(verdict, findings=findings, strict=strict)
    assert result["verdict"] == expected
    assert result["sha"] == SHA


def test_return_with_a_blocking_finding_blocks_on_ordinary_path():
    result = _parsed("ВОЗВРАТ", findings=BLOCKING + NOTE)
    assert result["verdict"] == "ВОЗВРАТ"
    assert result["blocking"] == BLOCKING  # находки с серьёзностью не note
    assert result["notes"] == NOTE  # находки с severity ровно note


def test_return_with_only_notes_becomes_notes_on_ordinary_path():
    result = _parsed("ВОЗВРАТ", findings=NOTE)
    assert result["verdict"] == "ПРИНЯТО с заметками"
    assert result["blocking"] == []
    assert result["notes"] == NOTE  # все находки — заметки


@pytest.mark.parametrize("severity", ["blocking", "BLOCKING", "P1", "P3", "средняя", "warning", "notes", "note ",
                                       "", None, 3, ["note"]])
@pytest.mark.parametrize("verdict", ["ПРИНЯТО", "ПРИНЯТО с заметками", "ВОЗВРАТ"])
def test_json_finding_is_a_note_only_when_severity_is_exactly_note(verdict, severity):
    """Круг 4, находка 3: нераспознанная серьёзность — блокирующая независимо от сценария:
    JSON severity=blocking без scenario при принимающем слове — ВОЗВРАТ на обоих путях, и
    hw_accept при повторном разборе видит то же (та же функция, не копия)."""
    finding = {"file": "src/pay.py", "line": 12, "severity": severity}
    for strict in (False, True):
        result = _parsed(verdict, findings=[finding], strict=strict)
        assert result["verdict"] == "ВОЗВРАТ", (verdict, severity, strict)
        assert result["blocking"] == [finding] and result["notes"] == []
        assert hw_accept.parse_verdict(_answer(verdict, findings=[finding]), SHA)["verdict"] == "ВОЗВРАТ"


@pytest.mark.parametrize("severity", ["note"])
def test_json_note_is_recognized_by_severity_alone(severity):
    # scenario при severity note находку не блокирует: серьёзность — единственный критерий
    finding = {"file": "README.md", "line": 3, "severity": severity, "scenario": "индекс растёт"}
    downgraded = _parsed("ВОЗВРАТ", findings=[finding])
    assert downgraded["verdict"] == "ПРИНЯТО с заметками" and downgraded["notes"] == [finding]
    for strict in (False, True):
        assert _parsed("ПРИНЯТО", findings=[finding], strict=strict)["verdict"] == "ПРИНЯТО"


@pytest.mark.parametrize("severity", ["Note", "NOTE", " note"])
def test_json_severity_must_be_exactly_note(severity):
    """Круг 5, Codex: severity «NOTE» принималась без учёта регистра. Только ровно «note»."""
    finding = {"file": "README.md", "line": 3, "severity": severity}
    for strict in (False, True):
        assert _parsed("ПРИНЯТО", findings=[finding], strict=strict)["verdict"] == "ВОЗВРАТ"
    assert _parsed("ВОЗВРАТ", findings=[finding])["verdict"] == "ВОЗВРАТ"


def test_notes_only_verdict_keeps_its_word_and_list():
    result = _parsed("ПРИНЯТО с заметками", findings=NOTE)
    assert result["verdict"] == "ПРИНЯТО с заметками"
    assert result["blocking"] == []
    assert result["notes"] == NOTE
    assert result["reasons"] == ["проверено"]


def test_strict_path_keeps_return_even_with_only_notes():
    result = _parsed("ВОЗВРАТ", findings=NOTE, strict=True)
    assert result["verdict"] == "ВОЗВРАТ"
    assert result["blocking"] == []
    assert result["notes"] == NOTE


@pytest.mark.parametrize("findings", [None, []])
def test_return_without_findings_stays_return_on_ordinary_path(findings):
    """Находка 3: ВОЗВРАТ JSON без findings (причина поломки — в reasons) или с пустым списком —
    возврат: понижать нечего, серьёзность неизвестна."""
    for strict in (False, True):
        result = _parsed("ВОЗВРАТ", reasons=["пустой список вызывает IndexError"], findings=findings, strict=strict)
        assert result["verdict"] == "ВОЗВРАТ", (findings, strict)
        assert result["reasons"] == ["пустой список вызывает IndexError"]
        assert result["blocking"] == [] and result["notes"] == []


def test_accepted_verdict_stays_accepted_with_findings():
    result = _parsed("ПРИНЯТО", findings=NOTE)
    assert result["verdict"] == "ПРИНЯТО"
    assert result["notes"] == NOTE


# --- круг 3: противоречие — принимающее слово вместе с блокирующей находкой ---------------------


@pytest.mark.parametrize("strict", [False, True])
def test_accepting_word_with_a_blocking_finding_is_a_return(strict):
    """Круг 3, находка 1: «ПРИНЯТО» (или «ПРИНЯТО с заметками») и находка с серьёзностью не note —
    противоречие: на обоих путях ВОЗВРАТ, блокирующая находка не теряется."""
    for word in ("ПРИНЯТО", "ПРИНЯТО с заметками"):
        result = _parsed(word, findings=BLOCKING + NOTE, strict=strict)
        assert result["verdict"] == "ВОЗВРАТ", word
        assert result["blocking"] == BLOCKING and result["notes"] == NOTE
    text = hw_verdict.parse_verdict(_codex("ПРИНЯТО", GIT_SHA, BLOCKING_LINE, NOTE_LINE), GIT_SHA, strict=strict)
    assert text["verdict"] == "ВОЗВРАТ"
    assert text["blocking"] == [{"severity": "blocking", "text": BLOCKING_LINE}]
    assert text["notes"] == [{"severity": "note", "text": NOTE_LINE}]
    # только заметки при принимающем слове — принятие, как прежде
    assert _parsed("ПРИНЯТО", findings=NOTE, strict=strict)["verdict"] == "ПРИНЯТО"


# --- испорченный ответ и чужой SHA -------------------------------------------------------------


@pytest.mark.parametrize(
    "broken",
    [
        "", "   ",  # пустой ответ
        "текст до " + _answer("ПРИНЯТО"),  # текст вокруг JSON
        _answer("ПРИНЯТО") + _answer("ПРИНЯТО"),  # два объекта
        "[]", "null",  # JSON не объект
        '{"verdict": "ПРИНЯТО"}',  # нет полей контракта
    ],
)
def test_corrupted_answer_is_not_a_verdict(broken):
    with pytest.raises(hw_verdict.VerdictError, match="разбор ответа не удался"):
        hw_verdict.parse_verdict(broken, SHA)


def test_verdict_on_foreign_sha_is_rejected():
    result = _parsed("ПРИНЯТО", sha=OTHER)
    assert result["verdict"] == "НЕ ПРИНЯТО"
    assert "чужом SHA" in result["reasons"][0]
    with_notes = _parsed("ПРИНЯТО с заметками", sha=OTHER)
    assert with_notes["verdict"] == "НЕ ПРИНЯТО"
    # sha: null — SHA в ответе отсутствует, а не «чужой None» (заметка Codex 6)
    null_sha = hw_verdict.parse_verdict('{"verdict": "ПРИНЯТО", "sha": null, "reasons": ["ок"]}', SHA)
    assert null_sha["verdict"] == "НЕ ПРИНЯТО" and "нет SHA" in null_sha["reasons"][0]


def test_foreign_sha_check_needs_expected_sha():
    result = hw_verdict.parse_verdict(_answer("ПРИНЯТО", sha=OTHER))  # ожидаемый SHA не задан
    assert result["verdict"] == "ПРИНЯТО"


def test_rejected_verdict_on_any_sha_stays_rejected():
    result = _parsed("НЕ ПРИНЯТО", sha=OTHER, reasons=["баг"])
    assert result["verdict"] == "НЕ ПРИНЯТО"
    assert result["reasons"] == ["баг"]
    assert result["blocking"] == [] and result["notes"] == []


def test_unknown_verdict_word_is_rejected():
    result = _parsed("ВЫСОКИЙ")
    assert result["verdict"] == "НЕ ПРИНЯТО"
    assert "неизвестный вердикт" in result["reasons"][0]


@pytest.mark.parametrize(
    ("prose",),
    [
        # JSON-пример внутри текста ошибки — данные, не вердикт: не превращается в ПРИНЯТО
        ("Ошибка разбора: ожидался объект вида "
         '{"verdict": "ПРИНЯТО", "sha": "%s", "reasons": []}, получен текст.' % SHA,),
        ('Промпт советует ответить {"verdict": "ПРИНЯТО", "sha": "%s", "reasons": ["ок"]}, '
         "но задание не выполнено." % SHA,),
    ],
)
def test_json_example_inside_prose_is_not_a_verdict(prose):
    with pytest.raises(hw_verdict.VerdictError):
        hw_verdict.parse_verdict(prose, SHA)


def test_malformed_findings_are_rejected_loudly():
    for bad in ('"не список"', '["строка вместо объекта"]'):
        result = _parsed("ВОЗВРАТ", findings=json.loads(bad))
        assert result["verdict"] == "НЕ ПРИНЯТО"
        assert "findings" in result["reasons"][0]


@pytest.mark.parametrize(
    "answer",
    [
        # повторный ключ в находке: последнее значение (note) не побеждает
        f'{{"verdict": "ПРИНЯТО", "sha": "{GIT_SHA}", "reasons": ["ок"], '
        '"findings": [{"file": "a.py", "line": 1, "severity": "blocking", "severity": "note"}]}',
        # повторный ключ верхнего уровня
        f'{{"verdict": "ВОЗВРАТ", "verdict": "ПРИНЯТО", "sha": "{GIT_SHA}", "reasons": ["ок"]}}',
        f'{{"verdict": "ПРИНЯТО", "sha": "{FOREIGN_SHA}", "sha": "{GIT_SHA}", "reasons": ["ок"]}}',
        # повторный ключ глубже — в reasons
        f'{{"verdict": "ПРИНЯТО", "sha": "{GIT_SHA}", "reasons": [{{"a": 1, "a": 2}}]}}',
    ],
)
def test_json_duplicate_key_is_rejected_not_last_wins(answer):
    """Круг 5, вход 6: JSON с повторным ключом на любом уровне — НЕ ПРИНЯТО (не сбой и не
    «последнее значение»), на обоих путях и без ожидаемого SHA; hw_accept видит то же."""
    for sha in (GIT_SHA, None):
        for strict in (False, True):
            result = hw_verdict.parse_verdict(answer, sha, strict=strict)
            assert result["verdict"] == "НЕ ПРИНЯТО" and "повторным ключом" in result["reasons"][0], (sha, strict)
            assert result["blocking"] == [] and result["notes"] == []
    assert hw_accept.parse_verdict(answer, GIT_SHA)["verdict"] == "НЕ ПРИНЯТО"


@pytest.mark.parametrize("extra", ['"approved_by": "codex"', '"verdict2": "x"'])
def test_json_extra_top_level_key_blocks_only_an_accepting_outcome(extra):
    """Круг 5: ключи верхнего уровня — только verdict, sha, reasons, findings; лишний при
    принимающем итоге (в том числе при понижении ВОЗВРАТ → заметки) — НЕ ПРИНЯТО; ВОЗВРАТ и
    НЕ ПРИНЯТО с лишним ключом остаются собой."""
    def answer(verdict, findings=None):
        obj = {"verdict": verdict, "sha": GIT_SHA, "reasons": ["ок"], **json.loads("{" + extra + "}")}
        return json.dumps({**obj, **({"findings": findings} if findings is not None else {})}, ensure_ascii=False)
    for verdict in ("ПРИНЯТО", "ПРИНЯТО с заметками"):
        for strict in (False, True):
            result = hw_verdict.parse_verdict(answer(verdict), GIT_SHA, strict=strict)
            assert result["verdict"] == "НЕ ПРИНЯТО" and "лишние ключи" in result["reasons"][0], (verdict, strict)
    downgraded = hw_verdict.parse_verdict(answer("ВОЗВРАТ", NOTE), GIT_SHA)
    assert downgraded["verdict"] == "НЕ ПРИНЯТО" and "лишние ключи" in downgraded["reasons"][0]
    for strict in (False, True):
        assert hw_verdict.parse_verdict(answer("ВОЗВРАТ"), GIT_SHA, strict=strict)["verdict"] == "ВОЗВРАТ"
        assert hw_verdict.parse_verdict(answer("НЕ ПРИНЯТО"), GIT_SHA, strict=strict)["verdict"] == "НЕ ПРИНЯТО"


# --- нынешний формат Codex: «ВЕРДИКТ: …» первой строкой, «SHA: …», пункты с пометкой серьёзности --

BLOCKING_LINE = "- `src/pay.py:12` · **blocking** · отмена оплаты уводит заказ в минус"
NOTE_LINE = "- `README.md:3` · **note** · опечатка в слове"
UNMARKED_LINE = "- `src/pay.py:20` — при пустом вводе падает (серьёзность не помечена)"
LOST_MARK_LINE = "- src/pay.py:12 — blocking: пустой список вызывает IndexError"  # пометка после пути


def _codex(verdict, sha=None, *lines, head=None):
    """Нынешний формат Codex: первая строка «ВЕРДИКТ: …», необязательная «SHA: …», далее текст."""
    head = f"ВЕРДИКТ: {verdict}" if head is None else head
    return "\n".join([head, *([f"SHA: {sha}"] if sha else []), *lines])



# (пункты ответа после строки SHA, ожидаемый вердикт на обычном пути)
CODEX_RETURNS = [
    ([BLOCKING_LINE], "ВОЗВРАТ"),
    ([BLOCKING_LINE, NOTE_LINE], "ВОЗВРАТ"),
    # реальный ответ Codex от 27.11: заголовки-пометки, абзацы и код между ними
    (["**Блокирующее · тихая потеря тревоги · `tools/hw_duties.py:491`**",
      "Воспроизвёл на штатном реестре с подменённым стоком: сторож ставит тревогу в очередь.",
      "Команда для проверки:",
      "```sh",
      "python3 -B -c 'import hw_duties'",
      "```",
      "**Заметка · покрытие регрессии · `tests/test_hw_duties.py:575`**",
      "`git show HEAD` показывает, что тест оставляет исходный сбой активным."], "ВОЗВРАТ"),
    (["1. **Блокирующее. Класс — потеря оповещения по расписанию.** Таймер запускает цикл только в полночь.",
      "   Команда `python3 -B -` с вызовами run_due. Вывод:",
      "   ```text",
      "   0 ran_ok=True pending=['duties-check:overdue']",
      "   ```",
      "2. **Заметка. Класс — периодичность при DST.** Следующая полночь наступает через 23 часа.",
      "3. **Заметка. Класс — повреждение состояния.** Невалидный UTF-8 прерывает запуск."],
      "ВОЗВРАТ"),
    (["- [gbrain.md](docs/gbrain.md:67) · Серьёзность: блокирующее замечание закрыто. Сценарий: агент читает старую запись.",
      "- [memory.md](docs/memory.md:61) · Серьёзность: замечание закрыто. Сценарий: индекс растёт."],
     "ВОЗВРАТ"),  # пометка «блокирующее» есть — даже со словом «закрыто» возврат остаётся
    ([NOTE_LINE], "ПРИНЯТО с заметками"),  # полностью разобранный ответ: каждый пункт в грамматике заметки
    ([NOTE_LINE, "  продолжение пункта без пометки"], "ПРИНЯТО с заметками"),
    (["1. `README.md:3` · **Заметка** · опечатка", "2. `docs/gbrain.md:61` · **note** · лимит индекса"],
     "ПРИНЯТО с заметками"),
    # круг 4: пункт вне грамматики заметки — блокирующая находка, понижения нет (прежде были заметками)
    (["**Заметка · лимит индекса** — `docs/gbrain.md:61`. Инструкция разрешает держать индекс в пределах 200 строк.",
      "- Команда `git grep -n '200 lines'` — вывод: две строки."], "ВОЗВРАТ"),
    (["1. **Заметка.** Опечатка.", "2. **Заметка.** Лишний импорт."], "ВОЗВРАТ"),
    ([UNMARKED_LINE, NOTE_LINE], "ВОЗВРАТ"),  # находка 4: пункт без пометки не теряется
    ([NOTE_LINE, "- src/pay.py:12 — blocking: пустой список вызывает IndexError"], "ВОЗВРАТ"),  # находка 1
    ([], "ВОЗВРАТ"),  # без находок серьёзность не помечена ни у одной
    ([UNMARKED_LINE], "ВОЗВРАТ"),
    (["Заметки ниже (серьёзность не указана).", "- опечатка в README", "- лишний импорт"], "ВОЗВРАТ"),
]


@pytest.mark.parametrize(("lines", "expected"), CODEX_RETURNS)
def test_codex_return_downgrades_only_a_fully_parsed_answer(lines, expected):
    result = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, *lines), GIT_SHA)
    assert result["verdict"] == expected
    assert result["sha"] == GIT_SHA


@pytest.mark.parametrize(("lines", "expected"), CODEX_RETURNS)
def test_codex_return_is_never_downgraded_on_the_strict_path(lines, expected):
    result = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, *lines), GIT_SHA, strict=True)
    assert result["verdict"] == "ВОЗВРАТ"


def test_codex_return_keeps_blocking_and_note_lines_in_lists():
    result = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, BLOCKING_LINE, NOTE_LINE))
    assert result["blocking"] == [{"severity": "blocking", "text": BLOCKING_LINE}]
    assert result["notes"] == [{"severity": "note", "text": NOTE_LINE}]


def test_codex_return_with_only_notes_becomes_notes():
    result = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE))
    assert result["verdict"] == "ПРИНЯТО с заметками"
    assert result["blocking"] == []
    assert result["notes"] == [{"severity": "note", "text": NOTE_LINE}]


# пункты В грамматике: форма «маркер `путь:строка` · **пометка** · текст»; заметка — только пометка
# note/заметка без яда, остальное в той же форме — блокирующая
GRAMMAR_ITEMS = [
    ("- `README.md:3` · **note** · опечатка", "note"),
    ("- `README.md:3` · **Note** · опечатка", "note"),
    ("- `README.md:3` · **заметка** · опечатка", "note"),
    ("- `README.md:3` · **ЗАМЕТКА** · опечатка", "note"),
    ("2. `README.md:3` · **note** · опечатка", "note"),
    ("- `src/a.py:12` · **note** · текст с двоеточием: так", "note"),
    ("- `README.md:3` · **note** · опечатка; рядом non-blocking вызов", "note"),  # составное слово — не яд
    ("- `README.md:3` · **note** · неблокирующая ошибка ввода", "note"),
    # пометка blocking — блокирующая (та же форма)
    ("- `src/pay.py:12` · **BLOCKING** · сценарий", "blocking"),
    ("- `src/pay.py:12` · **Блокирующая** · сценарий", "blocking"),
    # яд в тексте пункта с пометкой note (подстрока) — блокирующая
    ("- `README.md:3` · **note** · опечатка; рядом blocking-случай не воспроизвёлся", "blocking"),
    ("- `README.md:3` · **note** · обновил test_blocking.py", "blocking"),
    ("- `README.md:3` · **note** · см. Вердикт выше", "blocking"),
]


@pytest.mark.parametrize(("line", "severity"), GRAMMAR_ITEMS)
def test_codex_item_of_the_grammar_is_classified_by_its_mark(line, severity):
    """Пункт грамматики при любом слове вердикта и на обоих путях: блокирующая — ВОЗВРАТ;
    заметка — ПРИНЯТО остаётся собой, ВОЗВРАТ понижается только на обычном пути."""
    for word in ("ВОЗВРАТ", "ПРИНЯТО", "ПРИНЯТО с заметками"):
        for strict in (False, True):
            result = hw_verdict.parse_verdict(_codex(word, GIT_SHA, line), GIT_SHA, strict=strict)
            if severity == "blocking" or (word == "ВОЗВРАТ" and strict):
                expected = "ВОЗВРАТ"
            else:
                expected = "ПРИНЯТО с заметками" if word == "ВОЗВРАТ" else word
            assert result["verdict"] == expected, (line, word, strict)
            assert result["blocking" if severity == "blocking" else "notes"] == [{"severity": severity, "text": line}]
            assert result["notes" if severity == "blocking" else "blocking"] == []


# строки вне грамматики: пункт иной формы, пометка не на месте, заголовок, путь с пробелом
STRAY_LINES = [
    ("- `src/pay.py:12` · severity: blocking · сценарий", "blocking"),
    ("- blocking: документирует note в README", "blocking"),
    ("- Блокирующее: note в описании", "blocking"),
    ("**Блокирующее · противоречие ADR 0002** — `docs/adr/0002.md:67`. Рабочий агент читает старое.",
     "blocking"),
    ("1. **Блокирующая находка.** Сценарий.", "blocking"),
    ("### Блокирующее", "blocking"),
    (LOST_MARK_LINE, "blocking"),
    ("- note: document blocking I/O", "blocking"),
    ("**Заметка: рядом слово blocking**", "blocking"),
    ("- tools/hw-run/hw_duties.py:516 · **note** · без бэктиков", "blocking"),  # реальная строка из архива
    ("- `README.md:3` · severity: note · опечатка", "blocking"),
    ("- `README.md:3` · Notes: опечатка", "blocking"),
    ("- `README.md:3` · **Низкая**. При исключении будильника.", "blocking"),
    ("- `scripts/sw_fetch_products.py:141` · **Низкая**. При исключении будильника.", "blocking"),  # из архива
    ("- `README.md:3` · низкая важность: опечатка", "blocking"),
    ("**Заметка · лимит индекса** — `docs/gbrain.md:61`.", "blocking"),
    ("2. **Заметки.** Сценарий не воспроизводится.", "blocking"),
    (UNMARKED_LINE, "blocking"),
    ("- `src/a b.py:12` · **note** · путь с пробелом", "blocking"),  # круг 5: путь без пробелов
]


@pytest.mark.parametrize(("line", "severity"), STRAY_LINES)
def test_codex_line_outside_the_grammar_never_accepts(line, severity):
    """Круг 4–5: строка вне грамматики — не заметка никогда; при ВОЗВРАТе она перечислена как
    блокирующая находка, при принимающем слове — НЕ ПРИНЯТО с номером строки, на обоих путях."""
    for strict in (False, True):
        returned = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, line), GIT_SHA, strict=strict)
        assert returned["verdict"] == "ВОЗВРАТ" and returned["blocking"] == [{"severity": "blocking", "text": line}], line
        assert returned["notes"] == []
        for word in ("ПРИНЯТО", "ПРИНЯТО с заметками"):
            result = hw_verdict.parse_verdict(_codex(word, GIT_SHA, line), GIT_SHA, strict=strict)
            assert result["verdict"] == "НЕ ПРИНЯТО" and "строка 3" in result["reasons"][0], (line, word, strict)
            assert result["blocking"] == [] and result["notes"] == []
            assert hw_accept.parse_verdict(_codex(word, GIT_SHA, line), GIT_SHA)["verdict"] == "НЕ ПРИНЯТО"


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        # продолжения с отступом — часть пункта; пункт вне грамматики — блокирующая находка
        (("- `src/pay.py:10` — при пустом вводе", "  severity: blocking", "  пустой список вызывает IndexError"),
         [("blocking", "- `src/pay.py:10` — при пустом вводе")]),
        (("- `src/pay.py:10` — при пустом вводе", "  **blocking**"), [("blocking", "- `src/pay.py:10` — при пустом вводе")]),
        (("- `src/pay.py:10` — при пустом вводе", "  severity: note"), [("blocking", "- `src/pay.py:10` — при пустом вводе")]),
        # пункт в грамматике с чистым продолжением — заметка
        (("- `README.md:3` · **note** · опечатка", "  продолжение без пометки"), [("note", "- `README.md:3` · **note** · опечатка")]),
        (("- `README.md:3` · **note** · опечатка", "    глубокий отступ, non-blocking I/O"), [("note", "- `README.md:3` · **note** · опечатка")]),
        # …с ядом в продолжении (подстрока) — блокирующая
        (("- `README.md:3` · **note** · опечатка", "  задокументировано в test_blocking.py"), [("blocking", "- `README.md:3` · **note** · опечатка")]),
        (("- `README.md:3` · **note** · опечатка", "  severity: blocking"), [("blocking", "- `README.md:3` · **note** · опечатка")]),
        (("- `README.md:3` · **note** · опечатка", "  **Блокирующее** в продолжении"), [("blocking", "- `README.md:3` · **note** · опечатка")]),
        # строка без отступа закрывает пункт и сама находкой не становится
        (("- `src/pay.py:10` — при пустом вводе", "severity: blocking"), [("blocking", "- `src/pay.py:10` — при пустом вводе")]),
        # строка с отступом без открытого пункта — сам пункт, вне грамматики
        (("  severity: blocking",), [("blocking", "severity: blocking")]),
        # вложенный пункт без пометки — отдельная находка, блокирующая
        (("- `README.md:3` · **note** · опечатка", "  - вложенный пункт без пометки"),
         [("blocking", "- вложенный пункт без пометки"), ("note", "- `README.md:3` · **note** · опечатка")]),
    ],
)
def test_codex_item_with_its_indented_lines(item, expected):
    answer = _codex("ВОЗВРАТ", GIT_SHA, *item)
    result = hw_verdict.parse_verdict(answer, GIT_SHA)
    assert result["verdict"] == ("ВОЗВРАТ" if any(severity == "blocking" for severity, _ in expected) else "ПРИНЯТО с заметками")
    for severity, found in (("blocking", result["blocking"]), ("note", result["notes"])):
        assert found == [{"severity": severity, "text": text} for mark, text in expected if mark == severity]
    assert hw_verdict.parse_verdict(answer, GIT_SHA, strict=True)["verdict"] == "ВОЗВРАТ"


@pytest.mark.parametrize(
    ("item", "line"),
    [
        ((NOTE_LINE, " продолжение с отступом в один пробел"), 4),  # меньше двух пробелов — не продолжение
        ((NOTE_LINE, "продолжение без отступа"), 4),
        ((NOTE_LINE, "  SHA: " + GIT_SHA), 4),  # «sha:» в продолжении — яд
        ((NOTE_LINE, "  см. ВЕРДИКТ выше"), 4),
        ((NOTE_LINE, "  ```"), 4),
        ((NOTE_LINE, "  ~~~"), 4),
        ((NOTE_LINE, "  # комментарий"), 4),
        ((NOTE_LINE, "  - вложенный пункт"), 4),
        ((NOTE_LINE, "  * вложенный пункт"), 4),
        ((NOTE_LINE, "  1. вложенный пункт"), 4),
        ((NOTE_LINE, "  > цитата"), None),  # цитата — чистое продолжение
        ((NOTE_LINE, "", "", "- `docs/x.md:1` · **заметка** · вторая", "", "  продолжение"), None),  # пустые строки
    ],
)
def test_codex_continuation_line_rules(item, line):
    """Продолжение пункта — отступ от двух пробелов, без яда, не начало нового пункта/заголовка.
    Нарушение при принимающем слове — НЕ ПРИНЯТО с номером строки; при ВОЗВРАТе понижения нет."""
    answer = _codex("ПРИНЯТО", GIT_SHA, *item)
    result = hw_verdict.parse_verdict(answer, GIT_SHA)
    if line is None:
        assert result["verdict"] == "ПРИНЯТО" and len(result["notes"]) == sum(1 for text in item if text.startswith("- `"))
    else:
        assert result["verdict"] == "НЕ ПРИНЯТО" and f"строка {line}" in result["reasons"][0], item
        downgraded = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, *item), GIT_SHA)
        assert downgraded["verdict"] == "ВОЗВРАТ"


def test_codex_next_item_ends_the_continuation():
    note = "- `README.md:3` · **note** · опечатка"
    answer = _codex("ВОЗВРАТ", GIT_SHA, "- `src/pay.py:10` — при пустом вводе", "  severity: blocking", note)
    result = hw_verdict.parse_verdict(answer)
    assert result["verdict"] == "ВОЗВРАТ"
    assert result["blocking"] == [{"severity": "blocking", "text": "- `src/pay.py:10` — при пустом вводе"}]
    assert result["notes"] == [{"severity": "note", "text": note}]


@pytest.mark.parametrize(
    "text",
    [
        "Заметки ниже (серьёзность не указана).",  # проза, не пункт
        "Проверил `git diff`: заметок и блокирующих находок нет.",  # проза с обоими словами
        "**Итог проверки** — замечаний нет, заметки первого раунда закрыты.",  # жирный заголовок без пометки
        "Серьёзность: заметка — так ревьюер писать не обязан, но это не пункт.",
        "Во втором файле note устарел.",
    ],
)
def test_codex_prose_with_severity_words_is_not_a_finding(text):
    result = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, text))
    assert result["verdict"] == "ВОЗВРАТ"
    assert result["blocking"] == [] and result["notes"] == []


def test_codex_finding_inside_code_block_is_not_a_finding():
    answer = _codex("ВОЗВРАТ", GIT_SHA, "Формат ответа:", "```text", NOTE_LINE, BLOCKING_LINE, "```")
    result = hw_verdict.parse_verdict(answer)
    assert result["verdict"] == "ВОЗВРАТ"  # образец формата в блоке кода — данные, не находка
    assert result["blocking"] == [] and result["notes"] == []


@pytest.mark.parametrize("strict", [False, True])
def test_unclosed_code_block_breaks_the_grammar(strict):
    """Находка 2 круга 3, круг 5: ограда — строка вне грамматики. Заголовок «Вердикт: ПРИНЯТО»
    прежнего якоря при точном SHA не принимается (строка 1 — не заголовок); ВОЗВРАТ с оградой
    остаётся ВОЗВРАТом на обоих путях; ПРИНЯТО с оградой — НЕ ПРИНЯТО с номером строки."""
    sample = "SHA: {sha}\nПример формата ответа:\n```text\nВердикт: ПРИНЯТО"
    result = hw_verdict.parse_verdict(sample.format(sha=GIT_SHA), GIT_SHA, strict=strict)
    assert result["verdict"] == "НЕ ПРИНЯТО" and "строка 1" in result["reasons"][0]
    returned = hw_verdict.parse_verdict(
        _codex("ВОЗВРАТ", GIT_SHA, "Вывод команды:", "```text", "pending=[]", BLOCKING_LINE), GIT_SHA, strict=strict)
    assert returned["verdict"] == "ВОЗВРАТ" and returned["blocking"] == [{"severity": "blocking", "text": BLOCKING_LINE}]
    assert hw_accept.parse_verdict(sample.format(sha=SHA), SHA)["verdict"] == "НЕ ПРИНЯТО"
    fenced = hw_verdict.parse_verdict(_codex("ПРИНЯТО", GIT_SHA, NOTE_LINE, "```text"), GIT_SHA, strict=strict)
    assert fenced["verdict"] == "НЕ ПРИНЯТО" and "строка 4" in fenced["reasons"][0]
    assert fenced["blocking"] == [] and fenced["notes"] == []
    # закрытый блок — код: заголовок-образец в нём не заголовок (слово одно), но ограда — вне грамматики
    closed = _codex("ВОЗВРАТ", GIT_SHA, "```text", "ВЕРДИКТ: ПРИНЯТО", "```", BLOCKING_LINE)
    assert hw_verdict.parse_verdict(closed, GIT_SHA)["verdict"] == "ВОЗВРАТ"


HEAD_IN_CODE = "ВЕРДИКТ: ПРИНЯТО"  # заголовок-образец: внутри закрытого блока — не заголовок


@pytest.mark.parametrize(
    ("lines", "closed"),
    [
        (["```text", HEAD_IN_CODE, "```"], True),  # закрывает ограда той же длины без info-строки
        (["````text", HEAD_IN_CODE, "`````"], True),  # …или длиннее
        (["```", HEAD_IN_CODE, "```"], True),  # без info-строки ограда тоже открывает блок
        (["```text", HEAD_IN_CODE, "```   "], True),  # пробелы в конце закрывающей — не info-строка
        (["   ```text", "   " + HEAD_IN_CODE, "   ```"], True),  # до трёх отступов (CommonMark)
        (["```text", "```a`b", HEAD_IN_CODE, "```"], True),  # апостроф после ограды — не ограда, а содержимое
        (["````text", HEAD_IN_CODE, "```"], False),  # короче открывающей — не закрывает
        (["```text", HEAD_IN_CODE, "```python"], False),  # находка 2: info-строка — не закрывающая ограда
        (["```text", HEAD_IN_CODE], False),
    ],
)
def test_code_fence_closes_only_with_a_bare_fence_of_the_same_length_or_longer(lines, closed):
    """Инвариант 4: блок кода по CommonMark — для чтения СЛОВА вердикта. Закрытый блок — код:
    заголовок-образец в нём не заголовок, слово одно (ВОЗВРАТ), а сами ограды — вне грамматики:
    ВОЗВРАТ на обоих путях, заметка после блока перечислена. Незакрытый — образец остаётся
    вторым заголовком: два разных вердикта, НЕ ПРИНЯТО."""
    answer = _codex("ВОЗВРАТ", GIT_SHA, *lines, NOTE_LINE)
    for strict in (False, True):
        result = hw_verdict.parse_verdict(answer, GIT_SHA, strict=strict)
        if closed:
            assert result["verdict"] == "ВОЗВРАТ" and result["notes"] == [{"severity": "note", "text": NOTE_LINE}], (lines, strict)
        else:
            assert result["verdict"] == "НЕ ПРИНЯТО" and "два разных вердикта" in result["reasons"][0], (lines, strict)
            assert result["blocking"] == [] and result["notes"] == []


def test_four_space_indent_is_not_a_fence_so_the_sample_header_stays_a_header():
    # отступ в четыре пробела — не ограда (CommonMark: indented code): заголовок-образец остаётся
    # вторым заголовком — разные слова, НЕ ПРИНЯТО (лишний возврат, не ложное принятие)
    answer = _codex("ВОЗВРАТ", GIT_SHA, "    ```text", "    " + HEAD_IN_CODE, "    ```", NOTE_LINE)
    result = hw_verdict.parse_verdict(answer, GIT_SHA)
    assert result["verdict"] == "НЕ ПРИНЯТО" and "два разных вердикта" in result["reasons"][0]


def test_downgrade_needs_exactly_one_verdict_header():
    """Инвариант 1: понижение — только для полностью разобранного ответа, где заголовок вердикта
    ровно один. Повторённый заголовок того же слова — не противоречие, но и не понижение."""
    repeated = _codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE, "Вердикт: ВОЗВРАТ")
    result = hw_verdict.parse_verdict(repeated, GIT_SHA)
    assert result["verdict"] == "ВОЗВРАТ" and result["notes"] == [{"severity": "note", "text": NOTE_LINE}]
    assert hw_verdict.text_verdict(repeated) == "ВОЗВРАТ"
    assert hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE), GIT_SHA)["verdict"] == "ПРИНЯТО с заметками"


def test_two_closed_code_blocks_are_skipped_between_items():
    sample = "- x · **note** · образец из вывода"
    answer = _codex("ВОЗВРАТ", GIT_SHA,
                    "1. **Блокирующее.** Сценарий.", "   ```text", f"   {sample}", "   ```",
                    "2. **Заметка.** Опечатка.", "   ```", f"   {sample}", "   ```")
    result = hw_verdict.parse_verdict(answer)
    assert result["verdict"] == "ВОЗВРАТ"
    assert result["blocking"] == [{"severity": "blocking", "text": "1. **Блокирующее.** Сценарий."},
                                  {"severity": "blocking", "text": "2. **Заметка.** Опечатка."}]  # вне грамматики заметки
    assert result["notes"] == []


# --- круг 4: запрет по умолчанию — нераспознанное блокирующее ------------------------------------

# четыре входа из возврата Codex на prev-rev (круг 4) → ожидаемые итоги на обоих путях
ROUND4 = [
    # находка 1: при ПРИНЯТО повторный разбор hw_accept пропускал блокирующую — теперь строка вне грамматики
    (_codex("ПРИНЯТО", GIT_SHA, LOST_MARK_LINE), "НЕ ПРИНЯТО"),
    # находка 1: при ВОЗВРАТ соседняя заметка давала понижение
    (_codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE, LOST_MARK_LINE), "ВОЗВРАТ"),
    # находка 2: ```python после ```text не закрывает блок — пример не закрыт; ограда вне грамматики,
    # слово ВОЗВРАТ остаётся ВОЗВРАТом со списком находок (круг 5)
    (_codex("ВОЗВРАТ", GIT_SHA, "Проверил:", "```text", BLOCKING_LINE, "```python", NOTE_LINE), "ВОЗВРАТ"),
    ("Проверил дифф.\n```text\nВердикт: ВОЗВРАТ\n```python\nВердикт: ПРИНЯТО", "НЕ ПРИНЯТО"),
    # находка 3: JSON severity=blocking без scenario — блокирующая
    (_answer("ПРИНЯТО", findings=[{"file": "src/pay.py", "line": 12, "severity": "blocking"}]), "ВОЗВРАТ"),
    # находка 4: ВОЗВРАТ с явной заметкой и пунктом без пометки — пункт не теряется
    (_codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE, UNMARKED_LINE), "ВОЗВРАТ"),
]


@pytest.mark.parametrize(("answer", "expected"), ROUND4)
def test_round4_findings_of_the_review_by_both_paths_and_the_same_parse_in_hw_accept(answer, expected):
    for sha in (GIT_SHA, None):
        for strict in (False, True):
            assert hw_verdict.parse_verdict(answer, sha, strict=strict)["verdict"] == expected, (sha, strict)
    assert hw_accept.parse_verdict(answer, GIT_SHA)["verdict"] == expected  # одна функция, не копия


def test_round4_blocking_items_are_listed_not_dropped():
    lost = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE, LOST_MARK_LINE), GIT_SHA)
    assert lost["verdict"] == "ВОЗВРАТ"
    assert lost["blocking"] == [{"severity": "blocking", "text": LOST_MARK_LINE}]
    assert lost["notes"] == [{"severity": "note", "text": NOTE_LINE}]
    unmarked = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE, UNMARKED_LINE), GIT_SHA)
    assert unmarked["blocking"] == [{"severity": "blocking", "text": UNMARKED_LINE}]
    assert unmarked["notes"] == [{"severity": "note", "text": NOTE_LINE}]
    fenced = hw_verdict.parse_verdict(ROUND4[2][0], GIT_SHA)
    assert fenced["verdict"] == "ВОЗВРАТ"  # находки после незакрытой ограды перечислены, понижения нет
    assert fenced["blocking"] == [{"severity": "blocking", "text": BLOCKING_LINE}]
    assert fenced["notes"] == [{"severity": "note", "text": NOTE_LINE}]
    accepted_fenced = hw_verdict.parse_verdict(_codex("ПРИНЯТО", GIT_SHA, "```text", NOTE_LINE), GIT_SHA)
    assert accepted_fenced["verdict"] == "НЕ ПРИНЯТО" and "строка 3" in accepted_fenced["reasons"][0]
    assert accepted_fenced["blocking"] == [] and accepted_fenced["notes"] == []


# --- нынешний формат: строка вердикта и привязка принятия к SHA ---------------------------------


@pytest.mark.parametrize(
    "head",
    ["ВЕРДИКТ: ПРИНЯТО", "**ВЕРДИКТ: ПРИНЯТО**", "вердикт: ПРИНЯТО", "ВЕРДИКТ:  ПРИНЯТО  ", "Вердикт: ПРИНЯТО  ",
     "**Вердикт:** ПРИНЯТО", "\n\nВЕРДИКТ: ПРИНЯТО", "ВЕРДИКТ: ПРИНЯТО с заметками", "ВЕРДИКТ: ВОЗВРАТ"],
)
def test_head_line_by_the_grammar_is_recognized(head):
    """Строка 1 грамматики: слово ВЕРДИКТ в любом регистре, обрамляющие **, три слова вердикта;
    SHA — полной длины, при заданном ожидаемом — точно он (без ожидаемого — любая полная)."""
    for sha_line in (f"SHA: {GIT_SHA}", f"**SHA:** `{GIT_SHA}`", f"SHA: {SHA}", f"SHA: {'c' * 64}"):
        expected = hw_verdict.parse_verdict(head + "\n" + sha_line)["verdict"]
        assert expected == ("ВОЗВРАТ" if "ВОЗВРАТ" in head else ("ПРИНЯТО с заметками" if "заметками" in head else "ПРИНЯТО")), (head, sha_line)
        assert hw_verdict.parse_verdict(head + "\n" + sha_line, strict=True)["verdict"] == expected
        assert hw_verdict.parse_verdict(head + "\n" + sha_line, "c" * 64 if sha_line.endswith("c" * 64) else None)["verdict"] == expected


def test_clean_grammar_answers_are_accepted():
    """Положительные образцы круга 5: ПРИНЯТО без пунктов; ПРИНЯТО с двумя заметками и чистыми
    продолжениями (non-blocking — не яд); ВОЗВРАТ только с заметками — понижение на обычном пути."""
    for strict in (False, True):
        clean = hw_verdict.parse_verdict(_codex("ПРИНЯТО", GIT_SHA), GIT_SHA, strict=strict)
        assert clean["verdict"] == "ПРИНЯТО" and clean["blocking"] == [] and clean["notes"] == []
        notes = hw_verdict.parse_verdict(_codex("ПРИНЯТО", GIT_SHA, NOTE_LINE, "",
                                                "- `docs/gbrain.md:61` · **заметка** · лимит индекса",
                                                "  продолжение: non-blocking вызов, неблокирующий доступ"), GIT_SHA, strict=strict)
        assert notes["verdict"] == "ПРИНЯТО" and len(notes["notes"]) == 2 and notes["blocking"] == []
        returned = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE), GIT_SHA, strict=strict)
        assert returned["verdict"] == ("ВОЗВРАТ" if strict else "ПРИНЯТО с заметками")


@pytest.mark.parametrize(
    "answer",
    [
        "ВЕРДИКТ: ПРИНЯТО",  # без строки SHA
        "ВЕРДИКТ: ПРИНЯТО\n\nПроверил дифф.",  # проза вместо SHA
        "ВЕРДИКТ: ПРИНЯТО\nPS: ещё строка",
        "ВЕРДИКТ: ACCEPT\nSHA: " + GIT_SHA,  # слово не из грамматики (для чтения архива распознаётся)
        "ВЕРДИКТ: ПРИНЯТО\nВердикт: ПРИНЯТО",  # второй заголовок того же слова — не SHA
        "ВЕРДИКТ: ПРИНЯТО\nSHA: " + GIT_SHA.upper(),  # не строчные hex
        "ВЕРДИКТ: ПРИНЯТО\nSHA: " + GIT_SHA[:7],
        "ВЕРДИКТ: ПРИНЯТО\nSHA: " + GIT_SHA + "0",
        "ВЕРДИКТ: ПРИНЯТО\nSHA: " + GIT_SHA + " (reviewed)",
        "ВЕРДИКТ: ПРИНЯТО\nПроверен SHA " + GIT_SHA,
    ],
)
def test_head_line_outside_the_grammar_never_accepts(answer):
    for sha in (GIT_SHA, None):
        for strict in (False, True):
            result = hw_verdict.parse_verdict(answer, sha, strict=strict)
            assert result["verdict"] == "НЕ ПРИНЯТО" and "не по грамматике" in result["reasons"][0], (answer, sha, strict)
    assert hw_accept.parse_verdict(answer, GIT_SHA)["verdict"] == "НЕ ПРИНЯТО"


def test_head_line_with_notes_word_is_recognized():
    result = hw_verdict.parse_verdict("**ВЕРДИКТ: ПРИНЯТО с заметками**\nSHA: " + GIT_SHA)
    assert result["verdict"] == "ПРИНЯТО с заметками"
    assert result["blocking"] == [] and result["notes"] == []


@pytest.mark.parametrize(
    "answer",
    [
        "ВЕРДИКТ: CHANGES\nблокер ниже",  # слово не из словаря вердиктов
        "ВЕРДИКТ: ПРИНЯТО при условии ниже\n1. ...",
        "**ВЕРДИКТ: ВОЗВРАТ.** На SHA `0123456` подтверждены два ослабления.",
        "ВЕРДИКТ: ACCEPT|ПРИНЯТО|ВОЗВРАТ",  # эхо формата из промпта
        "Вердикт: принято!",  # слово вердикта — только как в словаре, регистр важен
    ],
)
def test_head_line_with_unknown_word_is_not_a_verdict(answer):
    for strict in (False, True):
        with pytest.raises(hw_verdict.VerdictError, match="неизвестный вердикт"):
            hw_verdict.parse_verdict(answer, strict=strict)
        with pytest.raises(hw_verdict.VerdictError):
            hw_verdict.parse_verdict(answer + "\nВердикт: ПРИНЯТО", strict=strict)  # якорь внизу не спасает


def test_line_without_colon_is_not_a_verdict_line():
    for answer in ("ВЕРДИКТ ПРИНЯТО", "ВЕРДИКТ — ПРИНЯТО", "итог: ВЕРДИКТ: ПРИНЯТО"):
        with pytest.raises(hw_verdict.VerdictError):
            hw_verdict.parse_verdict(answer)


def test_head_acceptance_on_foreign_sha_is_rejected():
    result = hw_verdict.parse_verdict(_codex("ПРИНЯТО", FOREIGN_SHA), GIT_SHA)
    assert result["verdict"] == "НЕ ПРИНЯТО"
    assert "SHA" in result["reasons"][0]
    with_notes = hw_verdict.parse_verdict("**ВЕРДИКТ: ПРИНЯТО с заметками**\nSHA: " + FOREIGN_SHA, GIT_SHA)
    assert with_notes["verdict"] == "НЕ ПРИНЯТО"
    for strict in (False, True):
        assert hw_verdict.parse_verdict(_codex("ПРИНЯТО", FOREIGN_SHA), GIT_SHA, strict=strict)["verdict"] == "НЕ ПРИНЯТО"


def test_head_acceptance_needs_the_whole_sha_line():
    """Находка 4: принимающее слово засчитывается только при точном совпадении SHA с ожидаемым;
    строка SHA не полной длины, не строчная, с текстом — вне грамматики (НЕ ПРИНЯТО, строка 2);
    полная, но чужая — «НЕ ПРИНЯТО» с чужим SHA; симметрично в обе стороны."""
    assert hw_verdict.parse_verdict(_codex("ПРИНЯТО", sha=GIT_SHA), GIT_SHA)["verdict"] == "ПРИНЯТО"
    assert hw_verdict.parse_verdict(_codex("ПРИНЯТО", sha=SHA), SHA)["verdict"] == "ПРИНЯТО"  # sha256 диффа
    for given in (GIT_SHA.upper(), GIT_SHA[:7], GIT_SHA[:12], GIT_SHA + "0", FOREIGN_SHA[:40] + "0"):
        for strict in (False, True):
            result = hw_verdict.parse_verdict(_codex("ПРИНЯТО", sha=given), GIT_SHA, strict=strict)
            assert result["verdict"] == "НЕ ПРИНЯТО" and "строка 2" in result["reasons"][0], (given, strict)
    for given, expected in ((FOREIGN_SHA, GIT_SHA), (GIT_SHA, FOREIGN_SHA), (GIT_SHA, GIT_SHA[:7]), (GIT_SHA, GIT_SHA[:40] + "0")):
        for strict in (False, True):
            result = hw_verdict.parse_verdict(_codex("ПРИНЯТО", sha=given), expected, strict=strict)
            assert result["verdict"] == "НЕ ПРИНЯТО" and "чужом SHA" in result["reasons"][0], (given, expected, strict)
    # строгая приёмка диффа: 7-символьный префикс sha256 — не привязка; полный — привязка
    assert hw_accept.parse_verdict(f"ВЕРДИКТ: ПРИНЯТО\nSHA: {SHA[:7]}", SHA)["verdict"] == "НЕ ПРИНЯТО"
    assert hw_accept.parse_verdict(f"ВЕРДИКТ: ПРИНЯТО\nSHA: {SHA}", SHA)["verdict"] == "ПРИНЯТО"


def test_downgraded_return_on_a_foreign_sha_is_not_an_acceptance():
    """Находка 4: понижение ВОЗВРАТ → «ПРИНЯТО с заметками» на чужом SHA не даёт принятие —
    проверка SHA идёт после понижения (текст и JSON); без ожидаемого SHA — как сейчас."""
    text = _codex("ВОЗВРАТ", FOREIGN_SHA, NOTE_LINE)
    result = hw_verdict.parse_verdict(text, GIT_SHA)
    assert result["verdict"] == "НЕ ПРИНЯТО" and "чужом SHA" in result["reasons"][0]
    no_sha_line = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", None, NOTE_LINE), GIT_SHA)
    assert no_sha_line["verdict"] == "ВОЗВРАТ"  # без строки SHA — вне грамматики, понижения нет
    as_json = _parsed("ВОЗВРАТ", sha=FOREIGN_SHA, findings=NOTE)
    assert as_json["verdict"] == "НЕ ПРИНЯТО" and "чужом SHA" in as_json["reasons"][0]
    assert hw_verdict.parse_verdict(text)["verdict"] == "ПРИНЯТО с заметками"  # ожидаемый SHA не задан
    assert hw_verdict.parse_verdict(_answer("ВОЗВРАТ", sha=FOREIGN_SHA, findings=NOTE))["verdict"] == "ПРИНЯТО с заметками"
    assert hw_verdict.parse_verdict(text, GIT_SHA, strict=True)["verdict"] == "ВОЗВРАТ"  # возврат не привязан к SHA


@pytest.mark.parametrize(
    "sha_line",
    ["SHA: 012345", "SHA: 0123456789abcdef0123456789abcdef0123456g", "SHA: HEAD",
     "SHA:", "Проверен SHA 0123456", "SHA 0123456", "`SHA: 0123456`", "SHA: " + "9" * 65,  # 65 знаков — уже не SHA
     "SHA: " + "A" * 40],  # заглавные hex — не по грамматике
)
def test_head_acceptance_without_a_valid_sha_line_is_not_accepted(sha_line):
    """Строка 2 обязана быть «SHA: <hex>» полной длины — и при заданном ожидаемом SHA, и без него."""
    for sha in (GIT_SHA, None):
        for strict in (False, True):
            result = hw_verdict.parse_verdict("ВЕРДИКТ: ПРИНЯТО\n" + sha_line, sha, strict=strict)
            assert result["verdict"] == "НЕ ПРИНЯТО" and "строка 2" in result["reasons"][0], (sha_line, sha, strict)


def test_second_sha_line_or_prose_in_the_body_is_not_by_grammar():
    answer = _codex("ПРИНЯТО", GIT_SHA, "- `README.md:3` · **note** · опечатка", "SHA: " + FOREIGN_SHA)
    result = hw_verdict.parse_verdict(answer, GIT_SHA)
    assert result["verdict"] == "НЕ ПРИНЯТО" and "строка 4" in result["reasons"][0]
    both = _codex("ПРИНЯТО", GIT_SHA, "- `README.md:3` · **note** · опечатка", f"**SHA:** `{GIT_SHA}`", "итог")
    assert hw_verdict.parse_verdict(both, GIT_SHA)["verdict"] == "НЕ ПРИНЯТО"


def test_return_word_is_not_tied_to_sha():
    result = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", FOREIGN_SHA, BLOCKING_LINE), GIT_SHA)
    assert result["verdict"] == "ВОЗВРАТ"  # возвращающее слово и на чужом SHA — возврат
    assert hw_verdict.parse_verdict(_codex("ВОЗВРАТ", FOREIGN_SHA), GIT_SHA)["verdict"] == "ВОЗВРАТ"


def test_head_acceptance_without_expected_sha_needs_a_full_sha_line():
    assert hw_verdict.parse_verdict(_codex("ПРИНЯТО", FOREIGN_SHA))["verdict"] == "ПРИНЯТО"  # ожидаемый не задан
    assert hw_verdict.parse_verdict(_codex("ПРИНЯТО"))["verdict"] == "НЕ ПРИНЯТО"  # строки SHA нет


def test_head_acceptance_with_empty_expected_sha_is_not_accepted():
    # пустой ожидаемый SHA — не «любой SHA»: без ожидаемого отказа нет, а с пустым — отказ
    assert hw_verdict.parse_verdict(_codex("ПРИНЯТО", sha=GIT_SHA), "")["verdict"] == "НЕ ПРИНЯТО"


def test_sha_line_inside_code_block_is_not_the_answer_sha():
    answer = _codex("ПРИНЯТО", None, "```text", f"SHA: {GIT_SHA}", "```", "итог")
    assert hw_verdict.parse_verdict(answer, GIT_SHA)["verdict"] == "НЕ ПРИНЯТО"


@pytest.mark.parametrize("strict", [False, True])
def test_two_different_verdict_words_in_one_answer_is_not_accepted(strict):
    """Находка 2: заголовки вердикта — ВСЕ строки «ВЕРДИКТ: …»/«Вердикт: …» вне блоков кода в
    любом регистре; разные слова — НЕ ПРИНЯТО: пример принятия в начале и фактический возврат
    в конце (в любом регистре), поправка в середине, прежняя пара «заголовок + якорь»."""
    for answer in (
        "ВЕРДИКТ: ВОЗВРАТ\nSHA: " + GIT_SHA + "\nтекст\nВердикт: ПРИНЯТО",
        "**ВЕРДИКТ: ПРИНЯТО с заметками**\nтекст\nВердикт: ПРИНЯТО",
        _codex("ПРИНЯТО", GIT_SHA, "- проверил дифф", "ВЕРДИКТ: ВОЗВРАТ"),
        _codex("ПРИНЯТО", GIT_SHA, "- проверил дифф", "вердикт: ВОЗВРАТ"),
        _codex("ВОЗВРАТ", GIT_SHA, "ВЕРДИКТ: ПРИНЯТО", "- `README.md:3` · **note** · опечатка"),
        _codex("ПРИНЯТО с заметками", GIT_SHA, "- проверил дифф", "  **Вердикт:** ПРИНЯТО"),
    ):
        result = hw_verdict.parse_verdict(answer, GIT_SHA, strict=strict)
        assert result["verdict"] == "НЕ ПРИНЯТО", answer
        assert "два разных вердикта" in result["reasons"][0]
        assert hw_verdict.text_verdict(answer) is None
    # одно слово в двух написаниях — не противоречие, но второй заголовок — строка вне грамматики
    for answer in ("ВЕРДИКТ: ПРИНЯТО\nтекст\nВердикт: ACCEPT", "**ВЕРДИКТ: ПРИНЯТО с заметками**\nтекст\nВердикт: ПРИНЯТО с заметками",
                   _codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE, "Вердикт: ВОЗВРАТ")):
        result = hw_verdict.parse_verdict(answer, GIT_SHA)
        assert result["verdict"] == ("ВОЗВРАТ" if "ВОЗВРАТ" in answer else "НЕ ПРИНЯТО") and result["verdict"] != "ПРИНЯТО", answer
        assert hw_verdict.text_verdict(answer) in ("ПРИНЯТО", "ПРИНЯТО с заметками", "ВОЗВРАТ")


@pytest.mark.parametrize("strict", [False, True])
def test_unknown_header_word_anywhere_is_not_a_verdict(strict):
    # неизвестное слово в любом заголовке (не только в первой строке) — ответ не по контракту
    with pytest.raises(hw_verdict.VerdictError, match="неизвестный вердикт"):
        hw_verdict.parse_verdict(_codex("ПРИНЯТО", GIT_SHA, "ВЕРДИКТ: CHANGES"), GIT_SHA, strict=strict)


# --- прежняя текстовая форма (якорная последняя строка) -----------------------------------------


@pytest.mark.parametrize(("answer", "line"), [
    ("работа сделана\nВердикт: ПРИНЯТО", 1),  # строка 1 — проза
    ("Вердикт: ACCEPT", 1),  # слово не из грамматики
    ("Вердикт: ПРИНЯТО", 2),  # строки SHA нет
])
def test_anchor_form_is_read_but_never_accepts(answer, line):
    """Прежний якорь «Вердикт: …» последней строкой читается для слова (реплей, наблюдение hw_run),
    но с круга 5 — только для ВОЗВРАТ/НЕ ПРИНЯТО: ответ не по грамматике."""
    for strict in (False, True):
        result = hw_verdict.parse_verdict(answer, strict=strict)
        assert result["verdict"] == "НЕ ПРИНЯТО" and f"строка {line}" in result["reasons"][0], (answer, strict)
    assert hw_verdict.text_verdict(answer) == "ПРИНЯТО"  # «до» в реплее — слово как есть
    assert hw_verdict.parse_verdict("работа сделана\nВердикт: ВОЗВРАТ", strict=True)["verdict"] == "ВОЗВРАТ"


def test_anchor_return_without_marked_findings_stays_return_on_both_paths():
    # в тексте нет ни одной находки с пометкой — серьёзность неизвестна, возврат остаётся
    for strict in (False, True):
        assert hw_verdict.parse_verdict("работа сделана\nВердикт: ВОЗВРАТ", strict=strict)["verdict"] == "ВОЗВРАТ"
        answer = "- `src/pay.py:20` — при пустом вводе падает\nВердикт: ВОЗВРАТ"
        assert hw_verdict.parse_verdict(answer, strict=strict)["verdict"] == "ВОЗВРАТ"


def test_anchor_return_with_only_notes_is_not_downgraded():
    # якорь последней строкой — ответ вне грамматики: понижения нет на обычном пути
    answer = NOTE_LINE + "\nВердикт: ВОЗВРАТ"
    for strict in (False, True):
        result = hw_verdict.parse_verdict(answer, strict=strict)
        assert result["verdict"] == "ВОЗВРАТ" and result["notes"] == [{"severity": "note", "text": NOTE_LINE}]
    assert hw_verdict.parse_verdict(BLOCKING_LINE + "\nВердикт: ВОЗВРАТ")["verdict"] == "ВОЗВРАТ"
    assert hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE))["verdict"] == "ПРИНЯТО с заметками"


def test_text_form_acceptance_without_sha_binding_is_not_accepted():
    """Текстовая форма не называет SHA диффа: при заданном ожидаемом SHA принимающее
    слово не засчитывается (у приёмки ответ обязан называть SHA — как в прежнем parse_verdict)."""
    for strict in (False, True):
        result = hw_verdict.parse_verdict("Вердикт: ПРИНЯТО", SHA, strict=strict)
        assert result["verdict"] == "НЕ ПРИНЯТО", strict
        assert "не по грамматике" in result["reasons"][0]  # строка 1 — не заголовок грамматики
    # без ожидаемого SHA текстовая форма остаётся совместимой для слова (наблюдение hw_run), не для принятия
    assert hw_verdict.parse_verdict("Вердикт: ПРИНЯТО", strict=True)["verdict"] == "НЕ ПРИНЯТО"
    assert hw_verdict.parse_verdict("Вердикт: ВОЗВРАТ")["verdict"] == "ВОЗВРАТ"


def test_mid_text_anchor_is_not_a_verdict():
    for text in ("итог: принято", "Вердикт: ПРИНЯТО!", "Вердикт: принято",
                 "часть 1\nВердикт: ACCEPT\nещё строка", "промежуточно Вердикт: ACCEPT",
                 "Ответь строкой «Вердикт: ACCEPT»"):
        with pytest.raises(hw_verdict.VerdictError):
            hw_verdict.parse_verdict(text)


def test_text_verdict_sees_the_word_in_either_kind():
    """«До» в реплее — слово вердикта текстовой формы в любом из двух видов; расхождение
    двух видов, неизвестное слово и текст без вердикта — None."""
    for text, word in (("сделано\nВердикт: ПРИНЯТО", "ПРИНЯТО"), ("Вердикт: ВОЗВРАТ", "ВОЗВРАТ"),
                       ("Вердикт: ACCEPT", "ПРИНЯТО"), ("часть 1\nВердикт: ACCEPT\nитог", None),
                       ("", None), ("готово, вердикта нет", None), (None, None),
                       ("**Вердикт: ВОЗВРАТ.**", None), ("Вердикт: ВОЗВРАТ --wait", None)):
        assert hw_verdict.text_verdict(text) == word, text
    for text, word in ((_codex("ВОЗВРАТ", GIT_SHA, BLOCKING_LINE), "ВОЗВРАТ"),
                       ("Вердикт: ВОЗВРАТ\n- `README.md:3` · **note** · опечатка", "ВОЗВРАТ"),
                       ("**ВЕРДИКТ: ПРИНЯТО с заметками**", "ПРИНЯТО с заметками"),
                       ("ВЕРДИКТ: CHANGES\nблокер ниже", None),
                       ("ВЕРДИКТ: ВОЗВРАТ\nтекст\nВердикт: ПРИНЯТО", None)):
        assert hw_verdict.text_verdict(text) == word, text


# --- слово blocking в пункте находки и тест-свойство «яд не делает принятее» ----------------------

@pytest.mark.parametrize(
    ("tail", "blocking"),
    [
        ("non-blocking I/O", False),
        ("Non-Blocking вызов", False),
        ("неблокирующая ошибка ввода", False),
        ("test_blocking.py обновлён", True),  # круг 5: подстрока, без границ слова
        ("call blocking_call()", True),
        ("document blocking I/O", True),
        ("the blocking call is fine", True),
        ("это блокирующая ошибка", True),
        ("Блокирующих находок нет", True),  # отрицание не разбирается: лишний возврат
        ("non blocking", True),  # через пробел — не составное слово
    ],
)
def test_blocking_word_anywhere_in_a_finding_item(tail, blocking):
    """Инвариант 3: подстрока blocking/блокирующ* в любом месте пункта находки (не только в
    позиции пометки) — блокирующая при любом слове вердикта; non-blocking и неблокирующ* —
    составные, не считаются. Продолжение с ядом — строка вне грамматики: понижения нет."""
    line = f"- `a:1` · **note** · {tail}"
    for word in ("ВОЗВРАТ", "ПРИНЯТО", "ПРИНЯТО с заметками"):
        for strict in (False, True):
            result = hw_verdict.parse_verdict(_codex(word, GIT_SHA, line), GIT_SHA, strict=strict)
            if blocking or (strict and word == "ВОЗВРАТ"):
                expected = "ВОЗВРАТ"
            else:
                expected = "ПРИНЯТО с заметками" if word == "ВОЗВРАТ" else word
            assert result["verdict"] == expected, (tail, word, strict)
    result = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, line), GIT_SHA)
    found = [{"severity": "blocking" if blocking else "note", "text": line}]
    assert result["blocking"] == (found if blocking else []) and result["notes"] == (found if not blocking else [])
    # то же слово продолжением пункта в грамматике: чистое — заметка, яд — вне грамматики
    result = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE, "  " + tail), GIT_SHA)
    assert result["verdict"] == ("ВОЗВРАТ" if blocking else "ПРИНЯТО с заметками"), tail


@pytest.mark.parametrize(
    ("ref", "tail", "blocking"),
    [
        # ложные отказы ночи 13.12 (gates.log adoption-20261213): имя файла в ссылке и в тексте
        ("orchestration/night_verdict.py:626", "общая подготовка подменяет чтение реестра", False),
        ("tools/README.md:219", "в night_verdict.py и тестах текст сменили, а в README нет", False),
        ("tools/hw-run/hw_verdict.py:283", "докстринг обещает весь текст", False),
        ("a:1", "см. orchestration/tests/test_night_verdict.py:1461 и verdict_replay.py", False),
        # долг ревью #830: точка конца предложения после имени файла
        ("a:1", "см. night_verdict.py.", False),
        ("a:1", "правка в night_verdict.py. Тесты прошли", False),
        # имя, за которым идёт решение, — заголовок
        ("a:1", "final-verdict: ВОЗВРАТ", True),
        ("a:1", "final-verdict ВОЗВРАТ", True),
        ("a:1", "final-verdict — **ВОЗВРАТ**", True),
        ("a:1", "`final_verdict` = return", True),
        ("a:1", "`final_verdict`: ПРИНЯТО", True),
        ("a:1", "hw-night-verdict и отдельно verdict", True),
        # ревью #1100: знак или слово между именем и решением
        ("a:1", "[final-verdict]: ВОЗВРАТ", True),
        ("a:1", "final-verdict — НЕ ПРИНЯТО", True),
        ("a:1", "final-verdict → ВОЗВРАТ", True),
        ("a:1", "(`final_verdict`) здесь такой: ВОЗВРАТ", True),
        ("a:1", "final-verdict: стоп", True),
        ("a:1", "Гонка осталась. final-verdict - на доработку, не мержить.", True),
        ("a:1", "final-verdict _ACCEPTED_", True),
        ("a:1", "final-verdict unaccepted", True),
        ("a:1", "ВОЗВРАТ, это final-verdict", True),
        ("a:1", "`choose_reviewer_verdict` · **blocking**", True),
        ("a:1", "Гонка осталась. Меняю final-verdict на REQUEST_CHANGES.", True),
        ("a:1", "Гонка осталась. final-verdict=0, не мержить.", True),
        ("a:1", "`final_verdict`, не мержить", True),
        ("a:1", "my-hw-night-verdict и hw_verdict-final", True),
        ("a:1", "_hw-night-verdict: ВОЗВРАТ", True),
        ("a:1", "hw-night-non-blockingverdict: ВОЗВРАТ", True),
        ("a:1", "итоговыи\u0306_parse_verdict: ВОЗВРАТ", True),  # комбинируемый знак перед именем
        ("a:1", "parse_verdict\u0306: ВОЗВРАТ", True),
        ("a:1", "x\u200dparse_verdict: ВОЗВРАТ", True),
        ("a:1", "мой·parse_verdict=ВОЗВРАТ", True),
        ("a:1", "hw_неблокирующverdict: ВОЗВРАТ", True),
        ("a:1", "`verdict`", True),
        # слово ответа остаётся ядом
        ("a:1", "Verdict: ВОЗВРАТ", True),
        ("a:1", "второй вердикт ниже", True),
        ("a:1", "verdict_note без расширения", True),
        ("a:1", "вердикт.py — кириллица перед точкой", True),
        ("a:1", "verdict.ACCEPTED", True),
        ("a:1", "night_verdict.py и отдельно verdict", True),
        # долг ревью #830: кириллица вплотную — не ASCII-имя файла
        ("a:1", "мойverdict.py", True),
        ("a:1", "verdict.pyфайл", True),
        ("a:1", "night_verdict.py.verdict", True),
        # ревью #831: двойная точка не даёт обойти яд
        ("a:1", "night_verdict.py..ACCEPTED", True),
        ("a:1", "night_verdict.py.. verdict", True),
        # для blocking правило прежнее: подстрока и в имени файла (круг 5)
        ("src/blocking_io.c:3", "чтение без таймаута", True),
        ("a:1", "night_verdict.py, test_blocking.py обновлён", True),
        ("a:1", "night_verdict.py, SHA: deadbeef", True),
    ],
)
def test_verdict_word_inside_a_file_name_is_not_poison(ref, tail, blocking):
    """Слово verdict/вердикт внутри имени файла с расширением — не второй заголовок; голое слово,
    имя без расширения, кириллица перед точкой и остальные яды — блокирующая, как прежде."""
    line = f"1. `{ref}` · **заметка** · {tail}"
    # ВОЗВРАТ только из заметок понижается до «ПРИНЯТО с заметками»; яд оставляет ВОЗВРАТ
    result = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, line), GIT_SHA)
    assert result["verdict"] == ("ВОЗВРАТ" if blocking else "ПРИНЯТО с заметками"), (ref, tail)
    accepted = hw_verdict.parse_verdict(_codex("ПРИНЯТО с заметками", GIT_SHA, line), GIT_SHA)
    assert (accepted["verdict"] == "ПРИНЯТО с заметками") is not blocking, (ref, tail)
    if ref == "a:1":  # яд в тексте — то же правило продолжением пункта
        result = hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE, "  " + tail), GIT_SHA)
        assert result["verdict"] == ("ВОЗВРАТ" if blocking else "ПРИНЯТО с заметками"), tail


@pytest.mark.parametrize("tail", [
    "проверки для hw-nightly-dispatch и hw-night-verdict",  # #890
    "юнит hw-night-verdict.",
    "`choose_reviewer_verdict` не покрыта тестом",  # #915
    "при `auto` (`choose_reviewer_verdict`, :915) агенты те же",
    "`verdict_replay` и `hw_verdict.parse_verdict()` расходятся",
    "`notes_pass` и `hw_verdict` из `hw_accept.py`",
    "`_parse_verdict` принимает строку, hw-night-verdict.service падает",
])
def test_compound_name_is_a_note_only_under_an_accepting_header(tail):
    """Имя юнита или функции не отменяет ПРИНЯТО, но и ВОЗВРАТ ревьюера из-за него не понижается."""
    for lines in ([f"1. `a:1` · **заметка** · {tail}"], [NOTE_LINE, "  " + tail]):
        for word in ("ПРИНЯТО", "ПРИНЯТО с заметками"):
            result = hw_verdict.parse_verdict(_codex(word, GIT_SHA, *lines), GIT_SHA)
            assert result["verdict"] == word and not result["blocking"], (word, lines)
        assert hw_verdict.parse_verdict(_codex("ВОЗВРАТ", GIT_SHA, *lines), GIT_SHA)["verdict"] == "ВОЗВРАТ"


def test_every_listed_name_is_a_real_one():
    """Список не пополняется словами на всякий случай: каждое имя — файл или функция репозитория."""
    root = Path(__file__).resolve().parents[3]
    files = [p for d in ("tools", "orchestration", "hooks") for p in (root / d).rglob("*") if "verdict" in p.name]
    sources = "\n".join(p.read_text(encoding="utf-8") for d in ("tools", "orchestration")
                        for p in (root / d).rglob("*.py") if "tests" not in p.parts)
    missing = [name for name in hw_verdict.CODE_NAMES
               if name not in {p.stem for p in files} and not re.search(rf"def {name}\(", sources)]
    assert missing == []


@pytest.mark.parametrize("text", [
    "`" + "a_" * 40_000 + "verdict(x)`", "hw-night-verdict " * 5_000, "a-" * 40_000 + "verdict",
    "`" * 40_000 + "verdict", "hw_verdict" + " (" * 40_000,
    "hw_verdict." * 20_000, "hw_verdict" * 20_000,
])
def test_long_names_are_checked_quickly(text):
    """Ревью #1100: перебор составного имени рос экспоненциально, поиск имён — квадратично."""
    import time
    started = time.perf_counter()
    hw_verdict._poisoned(text, True)
    assert time.perf_counter() - started < 2


LEVEL = {hw_verdict.REJECTED: 0, hw_verdict.RETURNED: 0, hw_verdict.ACCEPTED_WITH_NOTES: 1, hw_verdict.ACCEPTED: 2}
TEXT_POISONS = [
    UNMARKED_LINE,  # пункт без пометки
    LOST_MARK_LINE,  # «- x — blocking: …»
    "  severity: blocking",  # продолжением
    "```python",  # ограда
    "```text\n```python",  # ```python после ```text
    "Вердикт: ВОЗВРАТ",  # второй заголовок
    "```text\nВЕРДИКТ: ПРИНЯТО\n```",  # заголовок принятия внутри закрытого блока кода
    # круг 5: строки, которые разбор круга 4 просто пропускал
    "### P1: x",
    "## ВЕРДИКТ: ВОЗВРАТ",
    "~~~",
    "SHA: deadbeef (x)",
    "Нашёл ошибку в a.py",
    "* пункт",
    "1. пункт",
    "> цитата",
]
JSON_POISON = {"file": "src/pay.py", "line": 12, "severity": "blocking"}  # без scenario
ACCEPTED_TEXT = [_codex("ПРИНЯТО", GIT_SHA), _codex("ПРИНЯТО", GIT_SHA, NOTE_LINE),
                 _codex("ПРИНЯТО с заметками", GIT_SHA, NOTE_LINE, "  продолжение пункта")]
DOWNGRADED_TEXT = [_codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE),
                   _codex("ВОЗВРАТ", GIT_SHA, "1. `README.md:3` · **note** · опечатка", "", "  образец в продолжении"),
                   _codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE, "  неблокирующий вызов I/O", "",
                          "- `docs/x.md:1` · **заметка** · вторая", "  продолжение")]
ACCEPTED_JSON = [_answer("ПРИНЯТО", GIT_SHA), _answer("ПРИНЯТО", GIT_SHA, findings=NOTE)]
DOWNGRADED_JSON = [_answer("ВОЗВРАТ", GIT_SHA, findings=NOTE)]


def _level(answer, sha=GIT_SHA, strict=False):
    try:
        return LEVEL[hw_verdict.parse_verdict(answer, sha, strict=strict)["verdict"]]
    except hw_verdict.VerdictError:
        return 0


def test_poison_never_makes_an_answer_more_accepted():
    """Тест-свойство (перебор без внешних библиотек): ядовитая строка, вставленная в ЛЮБУЮ
    позицию между строками принятого и пониженного образца, снимает принятие — итог строго
    «ниже» (НЕ ПРИНЯТО/ВОЗВРАТ < ПРИНЯТО с заметками < ПРИНЯТО) на обоих путях; JSON-находка
    severity=blocking без scenario — в каждую позицию списка находок."""
    for sample, level in dict(zip(ACCEPTED_TEXT + ACCEPTED_JSON, (2, 2, 1, 2, 2))).items():  # «с заметками» — 1
        assert (_level(sample), _level(sample, strict=True)) == (level, level), sample
    for sample in DOWNGRADED_TEXT + DOWNGRADED_JSON:
        assert (_level(sample), _level(sample, strict=True)) == (1, 0), sample
    checked = 0
    for sample in ACCEPTED_TEXT + DOWNGRADED_TEXT:
        lines = sample.split("\n")
        for poison in TEXT_POISONS:
            inserted = poison.split("\n")
            for at in range(len(lines) + 1):
                answer = "\n".join([*lines[:at], *inserted, *lines[at:]])
                for strict in (False, True):
                    level = _level(sample, strict=strict)  # на строгом пути пониженный образец уже 0 — яд не поднимает
                    assert _level(answer, strict=strict) < max(level, 1), (sample, poison, at, strict)
                    checked += 1
    for sample in ACCEPTED_JSON + DOWNGRADED_JSON:
        obj = json.loads(sample)
        findings = obj.get("findings", [])
        for at in range(len(findings) + 1):
            answer = json.dumps({**obj, "findings": [*findings[:at], JSON_POISON, *findings[at:]]}, ensure_ascii=False)
            for strict in (False, True):
                assert _level(answer, strict=strict) < max(_level(sample, strict=strict), 1), (sample, at, strict)
                checked += 1
    assert checked == 2 * (len(TEXT_POISONS) * sum(len(s.split("\n")) + 1 for s in ACCEPTED_TEXT + DOWNGRADED_TEXT) + 5)


# --- разбор в hw_run и приёмка hw_accept пользуются модулем ------------------------------------


def test_hw_run_answer_verdict_maps_through_the_module():
    """Наблюдение hw_run — строгий путь без ожидаемого SHA (промпт — свободный текст, hw-run не
    знает, какой SHA ревьюер обязан назвать): принимающий итог «accept» невозможен (круг 5),
    максимум «return»; «Вердикт» в середине ответа, в эхе промпта, неизвестное слово и
    испорченный ответ — None (наблюдение, не зачёт)."""
    assert hw_run._answer_verdict("сделано\nВердикт: ПРИНЯТО") is None
    assert hw_run._answer_verdict("Вердикт: ВОЗВРАТ") == "return"  # строгое слово как сказано
    assert hw_run._answer_verdict(_answer("ПРИНЯТО")) is None
    assert hw_run._answer_verdict(_answer("ПРИНЯТО с заметками", findings=NOTE)) is None
    assert hw_run._answer_verdict(_answer("ВОЗВРАТ", findings=BLOCKING)) == "return"
    assert hw_run._answer_verdict(_answer("ПРИНЯТО", findings=BLOCKING)) == "return"  # противоречие — не принятие
    assert hw_run._answer_verdict(_answer("НЕ ПРИНЯТО", reasons=["баг"])) is None
    # нынешний формат Codex по грамматике — всё равно без ожидаемого SHA не принятие
    assert hw_run._answer_verdict("**ВЕРДИКТ: ПРИНЯТО с заметками**\nSHA: " + GIT_SHA) is None
    assert hw_run._answer_verdict(_codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE)) == "return"  # строгий путь: заметки не ослабляют возврат
    for no_verdict in ("итог без вердикта", "часть 1\nВердикт: ACCEPT\nитог",
                       "промежуточно Вердикт: ACCEPT", "ВЕРДИКТ: CHANGES\nблокер ниже",
                       "ВЕРДИКТ: ВОЗВРАТ\nтекст\nВердикт: ПРИНЯТО", "", None):
        assert hw_run._answer_verdict(no_verdict) is None, no_verdict


def test_hw_accept_parse_verdict_is_the_strict_module_path():
    assert hw_accept.parse_verdict(_answer("ПРИНЯТО"), SHA)["verdict"] == "ПРИНЯТО"
    returned = hw_accept.parse_verdict(_answer("ВОЗВРАТ", findings=NOTE), SHA)
    assert returned["verdict"] == "ВОЗВРАТ"  # приёмка диффа — строгий путь: возврат не ослабляется
    assert returned["notes"] == NOTE
    for broken in ("", "текст " + _answer("ПРИНЯТО"), '{"verdict": "ПРИНЯТО"}'):
        with pytest.raises(hw_accept.InfraError):
            hw_accept.parse_verdict(broken, SHA)
    # текстовая форма с строкой SHA диффа (sha256) привязана так же, как JSON с полем sha
    text = f"ВЕРДИКТ: ПРИНЯТО\nSHA: {SHA}\n{NOTE_LINE}"
    bound = hw_accept.parse_verdict(text, SHA)
    assert bound["verdict"] == "ПРИНЯТО" and bound["sha"] == SHA
    assert bound["notes"] == [{"severity": "note", "text": NOTE_LINE}]
    assert hw_accept.parse_verdict(text.replace(SHA, OTHER), SHA)["verdict"] == "НЕ ПРИНЯТО"
    assert hw_accept.parse_verdict(f"ВЕРДИКТ: ПРИНЯТО\n{NOTE_LINE}", SHA)["verdict"] == "НЕ ПРИНЯТО"
    assert hw_accept.parse_verdict(f"ВЕРДИКТ: ВОЗВРАТ\nSHA: {SHA}\n{NOTE_LINE}", SHA)["verdict"] == "ВОЗВРАТ"


def test_infra_error_is_the_module_error():
    assert hw_accept.InfraError is hw_verdict.VerdictError


# --- «ПРИНЯТО с заметками» засчитывается как принятие ------------------------------------------


def _diff(tmp_path, text="--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"):
    path = tmp_path / "change.diff"
    path.write_text(text, encoding="utf-8")
    return path


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _review(env, diff, answer):
    fake(env, "pi", _pi_says(answer))
    return hw_accept.review("glm-pi", diff, timeout_s=10, start_timeout_s=5)


def test_acceptance_with_notes_is_accepted(env, tmp_path):
    diff = _diff(tmp_path)
    receipt = _review(env, diff, _answer("ПРИНЯТО с заметками", sha=_sha(diff), findings=NOTE))
    assert receipt["verdict"] == "ПРИНЯТО с заметками"
    assert receipt["notes"] == NOTE  # заметки едут в квитанции
    accepted = hw_accept.accept(receipt["job_id"], diff)
    assert accepted["status"] == "accepted"


def test_return_receipt_is_refused_on_the_strict_path(env, tmp_path):
    diff = _diff(tmp_path)
    receipt = _review(env, diff, _answer("ВОЗВРАТ", sha=_sha(diff), findings=BLOCKING))
    assert receipt["verdict"] == "ВОЗВРАТ"
    refused = hw_accept.accept(receipt["job_id"], diff)
    assert refused["status"] == "refused" and refused["reason"] == "not_accepted"


def test_text_answer_bound_to_the_diff_sha_is_accepted_and_foreign_is_refused(env, tmp_path):
    diff = _diff(tmp_path)
    note = "- `README.md:3` · **note** · опечатка в слове"  # грамматика заметки

    def review_raw(answer):  # echo в одинарных кавычках: бэктики доходят до разбора как есть
        fake(env, "pi", _pi_says_raw(answer))
        return hw_accept.review("glm-pi", diff, timeout_s=10, start_timeout_s=5)

    text = f"ВЕРДИКТ: ПРИНЯТО с заметками\nSHA: {_sha(diff)}\n{note}"
    receipt = review_raw(text)
    assert receipt["verdict"] == "ПРИНЯТО с заметками"  # привязка — строка SHA с sha256 диффа
    assert receipt["notes"] == [{"severity": "note", "text": note}]
    assert hw_accept.accept(receipt["job_id"], diff)["status"] == "accepted"

    foreign = review_raw(f"ВЕРДИКТ: ПРИНЯТО\nSHA: {'f' * 64}\n{note}")
    assert foreign["verdict"] == "НЕ ПРИНЯТО"
    assert hw_accept.accept(foreign["job_id"], diff)["reason"] == "not_accepted"
    unbound = review_raw(f"ВЕРДИКТ: ПРИНЯТО\n{note}")
    assert unbound["verdict"] == "НЕ ПРИНЯТО"
    # пункт вне грамматики (без бэктиков) при принимающем слове — НЕ ПРИНЯТО (круг 5: грамматика всего
    # ответа) и на строгом пути; приёмка отказывает
    stray = review_raw(f"ВЕРДИКТ: ПРИНЯТО\nSHA: {_sha(diff)}\n- README.md:3 · **note** · опечатка в слове")
    assert stray["verdict"] == "НЕ ПРИНЯТО" and "строка 3" in stray["reasons"][0]
    assert hw_accept.accept(stray["job_id"], diff)["reason"] == "not_accepted"
    blocking = review_raw(f"ВЕРДИКТ: ПРИНЯТО\nSHA: {_sha(diff)}\n- `README.md:3` · **blocking** · опечатка в слове")
    assert blocking["verdict"] == "ВОЗВРАТ" and blocking["blocking"]  # пометка blocking в грамматике — противоречие
    assert hw_accept.accept(blocking["job_id"], diff)["reason"] == "not_accepted"


def test_review_cli_exit_code_counts_notes_as_acceptance(env, tmp_path, capsys):
    diff = _diff(tmp_path)
    receipt = _review(env, diff, _answer("ПРИНЯТО с заметками", sha=_sha(diff), findings=NOTE))
    assert hw_accept.main(["accept", receipt["job_id"], "--diff", str(diff)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "accepted"


# --- реплей по архиву: тот же разбор, «до» по слову в любом из двух видов, матрица «старый → новый» --

ARCHIVE = ".claude/plugins/data/codex-openai-codex/state"


def _archive(tmp_path, logs):
    """Учебный архив журналов заданий codex: один ответ — один журнал."""
    for name, text in logs.items():
        log = tmp_path / ARCHIVE / name
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(text, encoding="utf-8")


class _OldStrict:
    """Старый разбор — как origin/main hw_accept.parse_verdict: только JSON {verdict, sha, reasons};
    неизвестное слово и чужой SHA — НЕ ПРИНЯТО; текст и испорченный JSON — InfraError (нет вердикта)."""
    InfraError = RuntimeError

    @classmethod
    def parse_verdict(cls, raw, sha):
        try:
            obj = json.loads(raw.strip())
        except ValueError as exc:
            raise cls.InfraError(f"разбор ответа не удался: {exc}") from exc
        verdict, verdict_sha = obj["verdict"], obj["sha"]
        if verdict not in ("ПРИНЯТО", "НЕ ПРИНЯТО") or (verdict == "ПРИНЯТО" and verdict_sha != sha):
            return {"verdict": "НЕ ПРИНЯТО"}
        return {"verdict": verdict}


def test_replay_counts_by_the_shared_parse(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGENTS_HOME", str(tmp_path))
    _archive(tmp_path, {
        "a/jobs/1.log": "запуск\nFinal output:\nработа сделана\nВердикт: ВОЗВРАТ\n",  # якорь без пометок — возврат
        "b/jobs/1.log": "Final output:\n" + _codex("ВОЗВРАТ", GIT_SHA, BLOCKING_LINE),  # блокирующая — возврат
        "c/jobs/1.log": "Final output:\n" + _codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE),  # только заметка — стала заметками
        "d/jobs/1.log": "Final output:\nВердикт: ВОЗВРАТ\n- `README.md:3` · **note** · опечатка\n",  # якорь: вне грамматики
        "e/jobs/1.log": "Final output:\n" + _codex("ПРИНЯТО", GIT_SHA),
        "f/jobs/1.log": "Final output:\nHandled the requested task.\n",  # без вердикта
        "g/jobs/1.log": "задание ещё идёт\n",  # без метки и без вердикта
        "h/jobs/1.log": "Final output:\nВЕРДИКТ: CHANGES\nблокер\n",  # неизвестное слово — без вердикта
    })
    assert verdict_replay.main(old=_OldStrict) == 0
    out = capsys.readouterr().out
    assert "всего=8" in out and "ВОЗВРАТ_до=4" in out
    assert "ВОЗВРАТ_после=3" in out and "стали_заметками=1" in out and "без_вердикта=3" in out
    # матрица строгого разбора: старый текст не разбирал, единственный принятый текст — e
    assert "журналов=8 с_SHA=3 без_SHA=5" in out and "нет вердикта → ВОЗВРАТ: 4" in out
    assert "не_принято_→_принято=0" in out and "нет_вердикта_→_принято=1" in out and "принято_→_не_принято=0" in out
    assert "e/jobs/1.log: нет вердикта → ПРИНЯТО: ВЕРДИКТ: ПРИНЯТО" in out
    assert "не_по_грамматике_с_SHA=0" in out  # ни один ответ с SHA не упал до НЕ ПРИНЯТО из-за прозы


def test_replay_matrix_lists_each_pair_and_the_transitions_with_examples(tmp_path, monkeypatch, capsys):
    """Круг 4: матрица переходов строгого разбора «старый → новый» по каждой паре итогов;
    «не принято → принято» — 0; «принято → не принято» и «нет вердикта → принято» — с примерами."""
    monkeypatch.setenv("AGENTS_HOME", str(tmp_path))
    _archive(tmp_path, {
        # старый принял (свой SHA); новый видит находку severity=blocking без scenario — ВОЗВРАТ
        "a/jobs/1.log": "Final output:\n" + _answer("ПРИНЯТО", findings=[{"file": "x", "severity": "blocking"}]),
        # старому слово неизвестно — НЕ ПРИНЯТО; новый: ВОЗВРАТ
        "b/jobs/1.log": "Final output:\n" + _answer("ВОЗВРАТ"),
        # старый не разобрал текст; новый принял текстовую форму с точной строкой SHA
        "c/jobs/1.log": "Final output:\n" + _codex("ПРИНЯТО", GIT_SHA, NOTE_LINE),
        # старый не разобрал; новый: тот же текст с незакрытым блоком — НЕ ПРИНЯТО
        "d/jobs/1.log": "Final output:\n" + _codex("ПРИНЯТО", GIT_SHA, NOTE_LINE, "```text"),
        "e/jobs/1.log": "Final output:\nHandled the requested task.\n",  # оба без вердикта
        "f/jobs/1.log": "Final output:\n" + _answer("ПРИНЯТО", findings=NOTE),  # JSON-заметка: приняли оба
    })
    assert verdict_replay.main(old=_OldStrict) == 0
    out = capsys.readouterr().out
    for token in ("журналов=6 с_SHA=5 без_SHA=1",
                  "не_принято_→_принято=0", "нет_вердикта_→_принято=1", "принято_→_не_принято=1",
                  "ПРИНЯТО → ПРИНЯТО: 1", "ПРИНЯТО → ВОЗВРАТ: 1", "ПРИНЯТО с заметками → ПРИНЯТО: 0",
                  "НЕ ПРИНЯТО → ВОЗВРАТ: 1", "нет вердикта → ПРИНЯТО: 1", "нет вердикта → НЕ ПРИНЯТО: 1",
                  "нет вердикта → нет вердикта: 1",
                  "не_по_грамматике_с_SHA=1",  # d: ограда при ПРИНЯТО — цена грамматики, с примером
                  "d/jobs/1.log: ответ не по грамматике: строка 4: ВЕРДИКТ: ПРИНЯТО",
                  'a/jobs/1.log: ПРИНЯТО → ВОЗВРАТ: {"verdict": "ПРИНЯТО"',
                  "c/jobs/1.log: нет вердикта → ПРИНЯТО: ВЕРДИКТ: ПРИНЯТО"):
        assert token in out, token


def test_replay_fails_loudly_if_the_new_parse_accepts_what_the_old_one_rejected(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGENTS_HOME", str(tmp_path))
    # старому разбору слово «ПРИНЯТО с заметками» неизвестно (НЕ ПРИНЯТО), новый принимает
    _archive(tmp_path, {"a/jobs/1.log": "Final output:\n" + _answer("ПРИНЯТО с заметками", findings=NOTE)})
    assert verdict_replay.main(old=_OldStrict) == 2
    out = capsys.readouterr().out
    assert "не_принято_→_принято=1" in out and "НЕ ПРИНЯТО → ПРИНЯТО с заметками: 1" in out
    assert "a/jobs/1.log: НЕ ПРИНЯТО → ПРИНЯТО с заметками:" in out


def test_old_parser_is_read_from_git_not_from_the_working_copy():
    """Старый разбор — модуль hw_accept из Git-рефа (git show, чтение), не объект рабочей копии.
    Для HEAD (этот модуль уже делегирует разбор hw_verdict): JSON принят, текст без строки SHA —
    НЕ ПРИНЯТО, испорченный ответ — InfraError; недоступный реф — RuntimeError."""
    old = verdict_replay.old_parser("HEAD")
    assert old is not hw_accept and old.__file__ == f"<git:HEAD:{verdict_replay.OLD_PATH}>"
    assert old.parse_verdict(_answer("ПРИНЯТО"), SHA)["verdict"] == "ПРИНЯТО"
    assert old.parse_verdict("Вердикт: ПРИНЯТО", SHA)["verdict"] == "НЕ ПРИНЯТО"
    with pytest.raises(RuntimeError, match="разбор ответа не удался"):
        old.parse_verdict("текст " + _answer("ПРИНЯТО"), SHA)
    with pytest.raises(RuntimeError, match="git show"):
        verdict_replay.old_parser("no-such-ref-for-t185")


def test_replay_takes_the_sha_named_by_the_answer_and_names_the_transition():
    assert verdict_replay.named_sha(_answer("ПРИНЯТО", sha=OTHER)) == OTHER
    assert verdict_replay.named_sha(_codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE)) == GIT_SHA
    assert verdict_replay.named_sha(f"Проверен `{'c' * 40}`, замечаний нет.\nВердикт: ПРИНЯТО") == "c" * 40
    assert verdict_replay.named_sha("Вердикт: ПРИНЯТО") is None
    for pair, kind in ((("НЕ ПРИНЯТО", "ПРИНЯТО с заметками"), "не принято → принято"),
                       (("нет вердикта", "ПРИНЯТО"), "нет вердикта → принято"),
                       (("ПРИНЯТО", "НЕ ПРИНЯТО"), "принято → не принято"),
                       (("ПРИНЯТО с заметками", "нет вердикта"), "принято → не принято"),
                       (("ПРИНЯТО", "ПРИНЯТО"), None), (("ВОЗВРАТ", "НЕ ПРИНЯТО"), None),
                       (("нет вердикта", "ВОЗВРАТ"), None)):
        assert verdict_replay.transition(pair) == kind, pair


def test_replay_without_archive_reports_and_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGENTS_HOME", str(tmp_path))
    assert verdict_replay.main() == 1
    assert "архив не найден" in capsys.readouterr().out


# --- круг 5: принятие только по разрешительной грамматике ВСЕГО ответа ---------------------------

ROUND5 = [
    # 1: заголовок Markdown как находка — строка не по грамматике при принимающем слове
    (_codex("ПРИНЯТО", GIT_SHA, "### P1: a.py:1 ошибочно списывает оплату дважды"), "НЕ ПРИНЯТО"),
    # 2: ВОЗВРАТ с одной заметкой и заголовком-находкой — понижения нет
    (_codex("ВОЗВРАТ", GIT_SHA, NOTE_LINE, "### P1: a.py:2 ошибка"), "ВОЗВРАТ"),
    # 3: противоречащий заголовок с ## — не заголовок вердикта, а строка не по грамматике
    (_codex("ПРИНЯТО", GIT_SHA, "## ВЕРДИКТ: ВОЗВРАТ"), "НЕ ПРИНЯТО"),
    # 4: ограда тильдами без закрытия
    (_codex("ПРИНЯТО", GIT_SHA, "~~~python", "pass"), "НЕ ПРИНЯТО"),
    # 5: вторая строка SHA с текстом
    (_codex("ПРИНЯТО", GIT_SHA, "SHA: deadbeef (reviewed)"), "НЕ ПРИНЯТО"),
    # 6: JSON с повторным ключом в находке — последнее значение не побеждает
    (f'{{"verdict": "ПРИНЯТО", "sha": "{GIT_SHA}", "reasons": ["ок"], '
     '"findings": [{"file": "a.py", "line": 1, "severity": "blocking", "severity": "note"}]}', "НЕ ПРИНЯТО"),
]


@pytest.mark.parametrize(("answer", "expected"), ROUND5)
def test_round5_lines_outside_the_grammar_never_accept(answer, expected):
    """Шесть входов обхода круга 4: строка, которую разбор не считает ни находкой, ни заголовком,
    больше не пропускается — принимающий итог возможен только для ответа, разобранного целиком."""
    for sha in (GIT_SHA, None):
        for strict in (False, True):
            assert hw_verdict.parse_verdict(answer, sha, strict=strict)["verdict"] == expected, (sha, strict)
    assert hw_accept.parse_verdict(answer, GIT_SHA)["verdict"] == expected


ROUND5_CODEX = [
    # (ответ после заголовка ПРИНЯТО; ожидаемое — не принято) — возврат Codex на prev-rev
    lambda sha: f"ВЕРДИКТ: ПРИНЯТО\n\nSHA: {sha}",                      # SHA не на строке 2
    lambda sha: f"ВЕРДИКТ: ПРИНЯТО\n*sha : `{sha}",                     # мусор в строке SHA
    lambda sha: f"ВЕРДИКТ: ПРИНЯТО\nsha: {sha}",                        # не «SHA»
    lambda sha: f"ВЕРДИКТ: ПРИНЯТО\nSHA: {sha}\n+ `a.py:1` · **note** · ok",  # маркер «+»
    lambda sha: f"ВЕРДИКТ: ПРИНЯТО\nSHA: {sha}\n- `a.py:1` · **note** · ok\n\t\ttext",
    lambda sha: f"ВЕРДИКТ: ПРИНЯТО\nSHA: {sha}\n- `a.py:1` · **note** · ok\n\xa0\xa0text",
    lambda sha: f"ВЕРДИКТ: ПРИНЯТО\nSHA: {sha}\n- `a.py:1` · **note** · ok\n  *oops",
    lambda sha: f"ВЕРДИКТ: ПРИНЯТО\nSHA: {sha}\n- `a.py:1` · **note** · ok\n  -oops",
    lambda sha: f"ВЕРДИКТ: ПРИНЯТО\nSHA: {sha}\n- `a.py:1` · **note** · ok\n  1234. oops",
    lambda sha: f"ВЕРДИКТ: ПРИНЯТО\nSHA: {sha}\n  - `a.py:1` · **note** · пункт с отступом",
]


@pytest.mark.parametrize("make", ROUND5_CODEX)
def test_round5_codex_inputs_never_accept(make):
    sha = "a" * 64
    for strict in (False, True):
        assert hw_verdict.parse_verdict(make(sha), sha, strict=strict)["verdict"] not in hw_verdict.ACCEPTING
    returned = make(sha).replace("ВЕРДИКТ: ПРИНЯТО", "ВЕРДИКТ: ВОЗВРАТ", 1)
    assert hw_verdict.parse_verdict(returned, sha)["verdict"] == "ВОЗВРАТ"


def test_round5_json_case_sha_and_nan_never_accept():
    import json as _json
    sha = "a" * 64
    upper = _json.dumps({"verdict": "ПРИНЯТО", "sha": sha.upper(), "reasons": ["ok"],
                         "findings": [{"severity": "note"}]})
    nan = '{"verdict":"ПРИНЯТО","sha":"%s","reasons":["ok"],"findings":[{"severity":"note","line":NaN}]}' % sha
    for raw in (upper, nan):
        for strict in (False, True):
            assert hw_verdict.parse_verdict(raw, sha, strict=strict)["verdict"] not in hw_verdict.ACCEPTING


def test_json_note_docstring_tells_the_exact_case():
    """review184: докстринг _is_note описывает код (severity ровно «note», регистр важен)
    и оговаривает отличие текстового пути; «без учёта регистра» — ложь о коде."""
    doc = inspect.getdoc(hw_verdict._is_note) or ""
    assert "без учёта регистра" not in doc
    assert "регистр" in doc and "текстов" in doc
