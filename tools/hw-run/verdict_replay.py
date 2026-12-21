#!/usr/bin/env python3
"""Реплей правила вердикта (#185) по архиву ответов Codex. Только чтение.

Прогоняет журналы заданий плагина codex (state/*/jobs/*.log) и для каждого ответа — текст
после последней строки «Final output» (весь файл, если метки нет) — считает:

1. Обычный путь: слово вердикта текстовой формы в любом из двух видов (hw_verdict.text_verdict,
   «до») и общий hw_verdict.parse_verdict с обычным путём («после»): всего журналов, ВОЗВРАТ
   до, ВОЗВРАТ после, стали заметками, без вердикта.
2. Матрица переходов строгого разбора «старый → новый» (круг 4) по каждой паре итогов.
   Старый — parse_verdict из Git-рефа origin/main (tools/hw-run/hw_accept.py: только JSON
   {verdict, sha, reasons}, ПРИНЯТО только на своём SHA); новый — hw_verdict.parse_verdict
   со strict=True. Ожидаемый SHA — названный в журнале самим ответом (поле sha JSON, строка
   «SHA: <hex>», иначе первый 40-символьный hex): привязки приёмки (промпт с <<<DIFF sha>>>)
   в журналах архива нет; ответ без SHA оба разбора получают без ожидаемого SHA. Итоги:
   ПРИНЯТО, ПРИНЯТО с заметками, НЕ ПРИНЯТО, ВОЗВРАТ, «нет вердикта» (ошибка разбора).
   Суммы переходов: «не принято → принято» (старый вердикт НЕ ПРИНЯТО, новый принял) — код
   возврата 2, если таких больше нуля; «нет вердикта → принято» (старый ответ не разобрал,
   новый принял — текстовая форма, которой у старого разбора не было) и «принято → не принято»
   — печатаются с примерами (журнал, пара итогов, первая строка ответа).
3. Цена грамматики круга 5: сколько ответов с SHA новый строгий разбор вернул «НЕ ПРИНЯТО»
   из-за строки вне грамматики (проза, ограда, вторая строка SHA…) — с примерами и номером
   строки. Ожидаемая цена: брифы ревьюера (#186) будут требовать строгий формат.

Никаких записей: чтение архива и `git show` (чтение) для старого разбора.
"""

# ruff: noqa: RUF001, RUF002 -- подписи чисел кириллицей нарочно.
import collections
import json
import os
import re
import subprocess
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_verdict

ARCHIVE = Path(".claude/plugins/data/codex-openai-codex/state")
OLD_REF, OLD_PATH = "origin/main", "tools/hw-run/hw_accept.py"
NO_VERDICT = "нет вердикта"
OUTCOMES = (hw_verdict.ACCEPTED, hw_verdict.ACCEPTED_WITH_NOTES, hw_verdict.REJECTED, hw_verdict.RETURNED, NO_VERDICT)
KINDS = ("не принято → принято", "нет вердикта → принято", "принято → не принято")
HEX40 = re.compile(r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])")
EXAMPLES = 3


def home() -> Path:
    """Корень агентов: AGENTS_HOME, иначе домашний каталог (как tools/hw_ci.py)."""
    return Path(os.environ.get("AGENTS_HOME") or Path.home())


def answer_of(text: str) -> str:
    """Ответ задания — текст после последней строки «Final output»; без метки — весь файл."""
    lines = text.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if "Final output" in lines[i]:
            return "\n".join(lines[i + 1:])
    return text


def old_parser(ref: str = OLD_REF) -> types.ModuleType:
    """«Старый разбор» — модуль hw_accept из Git-рефа (по умолчанию origin/main), прочитанный
    `git show`, не из рабочей копии: его parse_verdict и InfraError. Недоступный реф — RuntimeError."""
    repo = Path(__file__).resolve().parents[2]
    try:
        show = subprocess.run(["git", "show", f"{ref}:{OLD_PATH}"], cwd=repo, capture_output=True,
                              text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"старый разбор недоступен: git show {ref}:{OLD_PATH}: {exc}") from exc
    if show.returncode != 0:
        raise RuntimeError(f"старый разбор недоступен: git show {ref}:{OLD_PATH}: {show.stderr.strip()[:200]}")
    module = types.ModuleType("hw_accept_old")
    module.__file__ = f"<git:{ref}:{OLD_PATH}>"
    # код своего репозитория из Git (origin/main), не из архива и не из ответа ревьюера
    exec(compile(show.stdout, module.__file__, "exec"), module.__dict__)  # noqa: S102 -- см. строку выше
    return module


def named_sha(answer: str) -> str | None:
    """SHA, названный в журнале самим ответом: поле sha JSON-объекта, строка «SHA: <hex>» или
    первый 40-символьный hex; None — ответ SHA не называет."""
    try:
        obj = json.loads(answer.strip())
    except ValueError:
        obj = None
    if isinstance(obj, dict) and isinstance(obj.get("sha"), str) and obj["sha"]:
        return obj["sha"]
    for line in answer.splitlines():
        if match := re.fullmatch(r"\**\s*sha\s*:\s*\**\s*`?([0-9a-f]{1,128})`?\s*\**", line.strip(), re.IGNORECASE):
            return match.group(1)
    found = HEX40.search(answer)
    return found.group(0) if found else None


def _accepted(outcome: str) -> bool:
    return outcome in hw_verdict.ACCEPTING


def _outcome(parse, errors: tuple, answer: str, sha: str | None) -> tuple[str, str | None]:
    """(Итог разбора, первая причина «НЕ ПРИНЯТО» или None); собственная ошибка разбора
    (InfraError старого, VerdictError нового) — «нет вердикта»; любая другая — сбой реплея."""
    try:
        parsed = parse(answer, sha)
    except errors:
        return NO_VERDICT, None
    return parsed["verdict"], next(iter(parsed.get("reasons") or []), None)


def transition(pair: tuple[str, str]) -> str | None:
    """Имя наблюдаемого перехода для пары итогов (старый, новый); None — переход не наблюдается."""
    was, now = pair
    if _accepted(now):
        if was == hw_verdict.REJECTED:
            return KINDS[0]
        if was == NO_VERDICT:
            return KINDS[1]
        return None
    return KINDS[2] if _accepted(was) else None


def ordinary(answer: str) -> tuple[bool, str | None]:
    """Обычный путь: (слово «до» — ВОЗВРАТ, вердикт «после» или None — без вердикта)."""
    was_return = hw_verdict.text_verdict(answer) == hw_verdict.RETURNED
    try:
        return was_return, hw_verdict.parse_verdict(answer, strict=False)["verdict"]
    except hw_verdict.VerdictError:
        return was_return, None


def strict_pair(old: types.ModuleType, answer: str, sha: str | None) -> tuple[str, str, str | None]:
    """Пара итогов строгого разбора (старый, новый) с одним и тем же ожидаемым SHA и первая
    причина «НЕ ПРИНЯТО» нового разбора (или None)."""
    def strict_new(raw: str, sha: str | None) -> dict:
        return hw_verdict.parse_verdict(raw, sha, strict=True)

    errors = (old.InfraError, hw_verdict.VerdictError)
    was, _ = _outcome(old.parse_verdict, errors, answer, sha)
    now, reason = _outcome(strict_new, errors, answer, sha)
    return was, now, reason


def example(log: Path, root: Path, pair: tuple[str, str], answer: str) -> str:
    """Пример перехода: журнал, пара итогов, первая строка ответа (до 80 знаков)."""
    return f"{log.relative_to(root)}: {pair[0]} → {pair[1]}: {_first_line(answer)}"


def _first_line(answer: str) -> str:
    return next((line.strip() for line in answer.splitlines() if line.strip()), "")[:80]


def report(cells: collections.Counter, bound: int, sums: collections.Counter, examples: dict,
            prose: int, prose_examples: list[str]) -> None:
    """Полная матрица по каждой паре итогов, суммы переходов, цена грамматики и до EXAMPLES
    примеров каждого наблюдаемого перехода."""
    counted = sum(cells.values())
    print(f"матрица строгого разбора старый ({OLD_REF}: {OLD_PATH}) → новый: "
          f"журналов={counted} с_SHA={bound} без_SHA={counted - bound}")
    for was in OUTCOMES:
        for now in OUTCOMES:
            print(f"  {was} → {now}: {cells[was, now]}")
    print("переходы: " + " ".join(f"{kind.replace(' ', '_')}={sums[kind]}" for kind in KINDS))
    for kind in (KINDS[2], KINDS[1], KINDS[0]):
        if sums[kind]:
            print(f"{kind} ({sums[kind]}), примеры ({len(examples[kind])}):")
            for line in examples[kind]:
                print("  " + line)
    print(f"не_по_грамматике_с_SHA={prose} (ответы с SHA: новый строгий разбор — НЕ ПРИНЯТО "
          f"из-за строки вне грамматики; цена круга 5)")
    for line in prose_examples:
        print("  " + line)


def main(old: types.ModuleType | None = None) -> int:
    logs = sorted((home() / ARCHIVE).glob("*/jobs/*.log"))
    if not logs:
        print(f"архив не найден: {home() / ARCHIVE}")
        return 1
    old = old or old_parser()
    root = home()
    total = before = after = became_notes = no_verdict = bound = 0
    cells: collections.Counter = collections.Counter()
    sums: collections.Counter = collections.Counter()
    examples: dict[str, list[str]] = collections.defaultdict(list)
    prose = 0
    prose_examples: list[str] = []
    for log in logs:
        total += 1
        try:
            answer = answer_of(log.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            no_verdict += 1  # нечитаемый журнал: учтён в «всего», вердикта из него нет
            continue
        was_return, parsed = ordinary(answer)
        before += was_return
        after += parsed == hw_verdict.RETURNED
        became_notes += was_return and parsed == hw_verdict.ACCEPTED_WITH_NOTES
        no_verdict += parsed is None
        sha = named_sha(answer)
        bound += sha is not None
        was, now, reason = strict_pair(old, answer, sha)
        pair = (was, now)
        cells[pair] += 1
        kind = transition(pair)
        if kind:
            sums[kind] += 1
            if len(examples[kind]) < EXAMPLES:
                examples[kind].append(example(log, root, pair, answer))
        if sha is not None and now == hw_verdict.REJECTED and reason and reason.startswith(hw_verdict.GRAMMAR_REASON):
            prose += 1
            if len(prose_examples) < EXAMPLES:
                prose_examples.append(f"{log.relative_to(root)}: {reason}: {_first_line(answer)}")
    print(f"всего={total} ВОЗВРАТ_до={before} ВОЗВРАТ_после={after} стали_заметками={became_notes} "
          f"без_вердикта={no_verdict}")
    report(cells, bound, sums, examples, prose, prose_examples)
    return 2 if sums[KINDS[0]] else 0


if __name__ == "__main__":
    raise SystemExit(main())
