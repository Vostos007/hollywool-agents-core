"""Сито вердикта проверяющего: текст VERDICT.md -> «есть ли свой замер?».

Наряд agents-jev-verdict-screen: вердикт, принимающий сдачу без СОБСТВЕННОГО
замера (команда, числа, HEAD своего прогона), не доходит до координатора как
приёмка. Один запрос на вердикт (state = текст вердикта). Пустой текст в Jev не
идёт: это не вердикт, запроса нет. Недоступность Jev — fail-closed:
evidenced=False, degraded=True. ВОЗВРАТ сито не решает (вопрос возвращает
низкий noul — false_when называет возврат), а relay возвраты не смотрит вовсе.
CLI: путь VERDICT.md, rc 0 всегда; ключ — из окружения OPENROUTER_API_KEY либо
один re-exec по --keyed (jev/keyed.py).
"""
import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass

from . import client, keyed, registry, rules


@dataclass
class Verdict:
    noul: float = 0.0
    evidenced: bool = False
    degraded: bool = False
    reason: str = ""
    cost_usd: float = 0.0


def screen_verdict(text: str, *, backend: str | None = None) -> Verdict:
    """Один Verdict на текст вердикта; JevUnavailable — fail-closed."""
    if not text.strip():
        return Verdict(reason="пустой вердикт: замера нет")
    try:
        answers, usage = registry.ask("verdict_screen", text,
                                      rules.verdict_evidence_question(), backend=backend)
    except client.JevUnavailable as exc:
        from . import fallback
        return fallback.apply("verdict_screen", exc)
    noul = client.answer_value(answers, "verdict_evidence")
    evidenced = noul >= rules.VERDICT_EVIDENCE_THRESHOLD
    # Наряд l25-reviewer-on-demand: «собственный замер» проверяющего — это
    # решающий гейт задачи плюс контрольная мутация; порог и fail-closed
    # прежние (сито не ослаблено, смысл замера назван в самой причине).
    reason = ("замер проверяющего есть" if evidenced else
              "собственного замера нет: ни команды решающего гейта или "
              "контрольной мутации, ни чисел, ни HEAD своего прогона")
    return Verdict(noul=noul, evidenced=evidenced, reason=reason,
                   cost_usd=float(usage.get("cost", 0.0)))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("verdict", help="путь VERDICT.md")
    parser.add_argument("--json", action="store_true", help="вердикт одним JSON")
    parser.add_argument("--backend", choices=("real", "mock"), default=None,
                        help="real (умолчание, JEV_BACKEND=mock в окружении) или mock")
    parser.add_argument("--keyed", action="store_true",
                        help="нет ключа в окружении — один перезапуск под обёрткой ключа")
    args = parser.parse_args(argv)
    backend = args.backend or os.environ.get("JEV_BACKEND", "real")
    # Наряд jev-shared-key: ключ подводит один re-exec; отказ обёртки —
    # причина в stderr, дальше обычный путь (без ключа → fail-closed),
    # второго запуска нет.
    if args.keyed and backend == "real" and not os.environ.get("OPENROUTER_API_KEY"):
        proc = keyed.reexec_with_key(
            ["-m", "orchestration.jev.verdict_screen",
             *[a for a in (argv if argv is not None else sys.argv[1:]) if a != "--keyed"]],
            timeout=300)
        if proc is not None:
            if proc.returncode == 0 and proc.stdout.strip():
                sys.stdout.write(proc.stdout)
                return 0
            reason = (f"обёртка ключа: rc {proc.returncode}" if proc.returncode != 0
                      else "ответ обёртки не JSON")
            print(f"verdict_screen: {reason}, работаю без ключа", file=sys.stderr)

    try:
        with open(args.verdict, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        verdict = Verdict(degraded=True, reason=f"вердикт не прочитан: {exc}")
    else:
        verdict = screen_verdict(text, backend=args.backend)
    if args.json:
        print(json.dumps(asdict(verdict), ensure_ascii=False, indent=2))
        return 0
    print(f"{verdict.noul:.2f}\tevidenced={verdict.evidenced}\t{args.verdict}")
    print(f"verdict_screen: evidenced={verdict.evidenced}, noul={verdict.noul:.2f}, "
          f"${verdict.cost_usd:.6f}, degraded={verdict.degraded} — {verdict.reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
