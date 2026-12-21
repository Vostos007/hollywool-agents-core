"""Ночная сортировка бэклога: строка -> «безопасно ли чинить ночью без владельца?».

Шаг 4a docs/JEV_SYSTEM_ONE.md: второй фильтр поверх словарного is_dangerous
ночного работника Shopware (сторона 4b — scripts/night_pick.py, отдельный
наряд). Один запрос на строку (state = текст строки), ≤ 4 параллельно, как
diff_screen. Недоступность Jev/таймаут — fail-closed: все safe=False,
degraded=True — ночь без ключа зону не расширяет. CLI: строки на stdin,
rc 0 всегда; ключ — из окружения OPENROUTER_API_KEY либо один re-exec под
обёрткой по флагу --keyed (jev/keyed.py, наряд jev-shared-key).
"""
import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass

from . import client, keyed, rules

MAX_WORKERS = 4


@dataclass
class Verdict:
    line: str
    noul: float = 0.0
    safe: bool = False
    degraded: bool = False


def night_safe(lines: list, *, backend: str | None = None) -> list:
    """Список Verdict по одной на строку, порядок строк сохранён."""
    return _screen(lines, backend=backend)[0]


def _screen(lines: list, *, backend: str | None = None):
    """(verdicts, cost_usd) — общий путь night_safe и CLI."""
    verdicts = [Verdict(line=line) for line in lines]
    if not verdicts:
        return verdicts, 0.0

    def one(verdict):
        from . import registry
        answers, usage = registry.ask("night", verdict.line, rules.night_question(),
                                      backend=backend)
        return client.answer_value(answers, "night"), usage

    try:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            results = list(pool.map(one, verdicts))
    except client.JevUnavailable as exc:
        from . import fallback
        return fallback.apply("night", exc, verdicts=verdicts)

    cost_usd = 0.0
    for verdict, (noul, usage) in zip(verdicts, results):
        verdict.noul = noul
        verdict.safe = noul >= rules.NIGHT_THRESHOLD
        cost_usd += float(usage.get("cost", 0.0))
    return verdicts, cost_usd


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="список вердиктов одним JSON")
    parser.add_argument("--backend", choices=("real", "mock"), default=None,
                        help="real (умолчание, JEV_BACKEND=mock в окружении) или mock")
    parser.add_argument("--keyed", action="store_true",
                        help="нет ключа в окружении — один перезапуск под обёрткой ключа")
    args = parser.parse_args(argv)
    backend = args.backend or os.environ.get("JEV_BACKEND", "real")
    # Наряд jev-shared-key: ключ подводит один re-exec (stdin — насквозь);
    # отказ обёртки — причина в stderr, дальше обычный путь (без ключа →
    # fail-closed), второго запуска нет.
    if args.keyed and backend == "real" and not keyed.has_key():
        proc = keyed.reexec_with_key(
            ["-m", "orchestration.jev.night",
             *[a for a in (argv if argv is not None else sys.argv[1:]) if a != "--keyed"]],
            timeout=300)
        if proc is not None:
            if proc.returncode == 0 and proc.stdout.strip():
                sys.stdout.write(proc.stdout)
                return 0
            reason = (f"обёртка ключа: rc {proc.returncode}" if proc.returncode != 0
                      else "ответ обёртки не JSON")
            print(f"night: {reason}, работаю без ключа", file=sys.stderr)

    lines = [ln.rstrip("\n") for ln in sys.stdin if ln.strip()]
    verdicts, cost_usd = _screen(lines, backend=args.backend)
    if args.json:
        print(json.dumps([asdict(v) for v in verdicts], ensure_ascii=False, indent=2))
        return 0
    print("noul\tsafe\tline")
    for verdict in verdicts:
        print(f"{verdict.noul:.2f}\t{verdict.safe}\t{verdict.line[:80]}")
    degraded = any(verdict.degraded for verdict in verdicts)
    safe_count = sum(1 for verdict in verdicts if verdict.safe)
    print(f"night: {safe_count} безопасно из {len(verdicts)}, ${cost_usd:.6f}, degraded={degraded}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
