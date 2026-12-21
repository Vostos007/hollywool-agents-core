"""Замер маршрута скиллов на фиксстуре: precision@1, hit@1, ложные подсказки.

CLI: python3 -m orchestration.jev.skill_route_eval [--fixture DIR] [--json]
[--dump PATH] [--backend real|mock] [--keyed]. rc 0 всегда; сеть — только при
backend=real (умолчание mock). Числа отсюда — вход для порогов rules.py
(NEED_SKILL_THRESHOLD, CONFIRM_THRESHOLD): порог ставится замером, не мнением.
"""
import argparse
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import keyed, skill_route

FIXTURE_DEFAULT = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "skill_route_v2"


@dataclass
class Row:
    """Один промпт фиксстуры и вердикт маршрута по нему."""
    prompt: str
    expected: list = field(default_factory=list)
    suggested: str | None = None
    top: list = field(default_factory=list)
    need: float = 0.0
    confirm: float = 0.0
    degraded: bool = False


def _row_for(prompt: str, expected: list, *, backend: str | None) -> Row:
    """Реальный прогон маршрута (сеть при backend=real); поля need/confirm —
    из Route v2 (0.0 у старого маршрута)."""
    registry = skill_route.skill_registry(
        [Path(d).expanduser() for d in skill_route.HOOK_DIRS])
    route = skill_route.route(prompt, registry, backend=backend)
    return Row(prompt=prompt, expected=expected,
               suggested=route.top[0][0] if route.top else None,
               top=[list(pair) for pair in route.top],
               need=float(getattr(route, "need", 0.0) or 0.0),
               confirm=float(getattr(route, "confirm", 0.0) or 0.0),
               degraded=bool(route.degraded))


def run(fixture_dir: Path, dump: Path | None = None, *, backend: str | None = "mock") -> dict:
    """Прогон всех строк prompts.jsonl; summary — счётчики и доли."""
    rows, lines_out = [], []
    for line in (fixture_dir / "prompts.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        row = _row_for(rec["prompt"], rec.get("expected", []), backend=backend)
        rows.append(row)
        lines_out.append(json.dumps(asdict(row), ensure_ascii=False))
    if dump is not None:
        dump.write_text("\n".join(lines_out) + "\n", encoding="utf-8")
    # Деградированная строка — не замер: ни промах, ни «подсказки нет» (review P1).
    live = [r for r in rows if not r.degraded]
    with_expected = [r for r in live if r.expected]
    suggested = [r for r in live if r.suggested]
    hit1 = sum(1 for r in with_expected if r.suggested in r.expected)
    false_suggest = sum(1 for r in live if not r.expected and r.suggested)
    return {
        "prompts": len(rows),
        "degraded": len(rows) - len(live),
        "with_expected": len(with_expected),
        "suggested": len(suggested),
        "hit1": hit1,
        "precision1": round(hit1 / len(suggested), 3) if suggested else None,
        "false_suggest": false_suggest,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, default=FIXTURE_DEFAULT)
    parser.add_argument("--dump", type=Path, help="JSONL строк — вход для выбора порогов")
    parser.add_argument("--backend", choices=("real", "mock"), default="mock")
    parser.add_argument("--keyed", action="store_true",
                        help="нет ключа в окружении — один перезапуск под обёрткой")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.keyed and args.backend == "real":
        reexec_argv = ["-m", "orchestration.jev.skill_route_eval",
                       "--fixture", str(args.fixture), "--backend", "real", "--json"]
        if args.dump is not None:
            reexec_argv += ["--dump", str(args.dump)]
        proc = keyed.reexec_with_key(reexec_argv, timeout=600)
        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            print(proc.stdout, end="")
            return 0
        if proc is not None:
            print(f"skill_route_eval: обёртка ключа rc {proc.returncode}, работаю без ключа",
                  file=__import__("sys").stderr)
    summary = run(args.fixture, args.dump, backend=args.backend)
    print(json.dumps(summary, ensure_ascii=False) if args.json else summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
