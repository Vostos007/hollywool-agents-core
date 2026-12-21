"""Самопроверка до сдачи: критерии ## Objective наряда против диффа (шаг 3).

CLI: python3 -m orchestration.jev.self_check --brief <НАРЯД.md> --diff <файл|->
[--json] [--backend mock]. Недоступность Jev — fail-open: все ok=true,
degraded=true. rc 0 всегда: самопроверка отбирает, не судит.
"""
import argparse
import json
import os
import re
import sys
from dataclasses import asdict, dataclass

from . import client, keyed, rules

MAX_DIFF_CHARS = 24000
TIMEOUT_S = 20


@dataclass
class Criterion:
    n: int
    score: float | None
    ok: bool
    degraded: bool = False


def parse_criteria(brief_text: str) -> list:
    """[(номер, текст)] нумерованных пунктов раздела ## Objective.

    Продолжение пункта — строки до следующего номера или раздела; раздел без
    единого пункта — пустой список (самопроверке нечего мерить).
    """
    if not brief_text.strip():
        return []
    match = re.search(r"^## Objective\s*$([\s\S]*?)(?=^## |\Z)", brief_text, re.MULTILINE)
    if match is None:
        return []
    items: list[tuple[int, str]] = []
    for line in match.group(1).splitlines():
        item = re.match(r"^(\d+)\.\s+(.+)$", line)
        if item:
            items.append((int(item.group(1)), item.group(2).strip()))
        elif items and line.strip():
            number, body = items[-1]
            items[-1] = (number, f"{body} {line.strip()}")
    if [number for number, _ in items] != list(range(1, len(items) + 1)):
        return []
    return items


def trim_diff(diff_text: str) -> str:
    """Дифф длиннее 24 000 символов — первые 24 000 с пометкой об обрезке."""
    if len(diff_text) <= MAX_DIFF_CHARS:
        return diff_text
    return (diff_text[:MAX_DIFF_CHARS]
            + f"\n...[дифф обрезан: показаны первые {MAX_DIFF_CHARS} из {len(diff_text)} символов]")


def self_check(brief_text: str, diff_text: str, *, backend: str | None = None) -> list:
    """[Criterion] — по одному score-запросу на критерий наряда."""
    criteria = parse_criteria(brief_text)
    diff = trim_diff(diff_text)
    question = rules.self_check_question()
    out: list = []
    for n, text in criteria:
        state = f"criterion {n}: {text}\n\ndiff:\n{diff}"
        try:
            from . import registry
            answers, _usage = registry.ask(
                "self_check", state, question, backend=backend, timeout=TIMEOUT_S)
            score = client.answer_value(answers, "criterion")
            out.append(Criterion(n, score, score >= rules.SELF_CHECK_THRESHOLD))
        except client.JevUnavailable as exc:
            from . import fallback
            return fallback.apply("self_check", exc, criteria=criteria)
    return out


def _reexec_with_key(argv: list) -> bool:
    """Ключа в окружении нет: один перезапуск себя под обёрткой (jev/keyed),
    stdin — насквозь. Наряд jev-shared-key: единая reexec_with_key вместо
    локальной копии. True — перезапуск состоялся и ответил (rc 0, stdout есть);
    отказ обёртки — причина в stderr, вызывающий работает сам."""
    proc = keyed.reexec_with_key(
        ["-m", "orchestration.jev.self_check", *argv], timeout=300)
    if proc is None:
        return False
    if proc.returncode == 0 and proc.stdout.strip():
        sys.stdout.write(proc.stdout)
        return True
    reason = (f"обёртка ключа: rc {proc.returncode}" if proc.returncode != 0
              else "ответ обёртки не JSON")
    print(f"self-check: {reason}, работаю без ключа", file=sys.stderr)
    return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--brief", required=True, help="путь к наряду с разделом ## Objective")
    parser.add_argument("--diff", required=True, help="путь к unified diff или - для stdin")
    parser.add_argument("--json", action="store_true", help="весь список одним JSON")
    parser.add_argument("--backend", choices=("real", "mock"), default=None,
                        help="real (умолчание, JEV_BACKEND=mock в окружении) или mock")
    parser.add_argument("--keyed", action="store_true",
                        help="нет ключа в окружении — один перезапуск под обёрткой ключа")
    args = parser.parse_args(argv)
    backend = args.backend or os.environ.get("JEV_BACKEND", "real")
    if args.keyed and backend == "real" and not keyed.has_key() \
            and _reexec_with_key(argv or sys.argv[1:]):
        return 0
    with open(args.brief, encoding="utf-8") as fh:
        brief_text = fh.read()
    diff_text = sys.stdin.read() if args.diff == "-" else open(args.diff, encoding="utf-8").read()
    result = self_check(brief_text, diff_text, backend=args.backend)
    if args.json:
        print(json.dumps([asdict(c) for c in result], ensure_ascii=False, indent=2))
        return 0
    print("критерий\tбалл\tok")
    for c in result:
        score = "-" if c.score is None else f"{c.score:.1f}"
        # Наряд relay-thread-gate obj.5: degraded — проверка не состоялась,
        # «ok» воркеру не пишется (rc и логика отбора не тронуты).
        verdict_text = ("проверка не состоялась" if c.degraded
                        else "ok" if c.ok else "ниже порога")
        print(f"{c.n}\t{score}\t{verdict_text}")
    below = sum(1 for c in result if not c.ok)
    line = f"self-check: {below} из {len(result)} ниже порога"
    if result and all(c.degraded for c in result):
        line += ", degraded=True"
    print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
