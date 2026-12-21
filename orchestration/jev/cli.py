"""CLI сита диффа.

python3 -m orchestration.jev.cli --diff <файл|-> [--json] [--backend mock] [--keyed]
Код возврата 0 всегда: сито отбирает, не судит. --keyed: нет ключа в
окружении — один перезапуск под обёрткой ключа (jev/keyed.py, наряд
jev-shared-key); отказ обёртки — причина в stderr и обычный путь.
"""
import argparse
import json
import os
import sys
from dataclasses import asdict

from . import keyed
from .diff_screen import screen

REEXEC_TIMEOUT_S = 80


def _reexec_with_key(argv: list) -> bool:
    """Один перезапуск сита под обёрткой ключа; True — ответ напечатан."""
    proc = keyed.reexec_with_key(
        ["-m", "orchestration.jev.cli",
         *[a for a in argv if a != "--keyed"]], timeout=REEXEC_TIMEOUT_S)
    if proc is None:
        return False
    if proc.returncode == 0 and proc.stdout.strip():
        sys.stdout.write(proc.stdout)
        return True
    reason = (f"обёртка ключа: rc {proc.returncode}" if proc.returncode != 0
              else "ответ обёртки не JSON")
    print(f"jev: {reason}, работаю без ключа", file=sys.stderr)
    return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--diff", required=True, help="путь к unified diff или - для stdin")
    parser.add_argument("--json", action="store_true", help="весь отчёт одним JSON")
    parser.add_argument("--backend", choices=("real", "mock"), default=None,
                        help="real (умолчание, JEV_BACKEND=mock в окружении) или mock")
    parser.add_argument("--keyed", action="store_true",
                        help="нет ключа в окружении — один перезапуск под обёрткой ключа")
    args = parser.parse_args(argv)
    backend = args.backend or os.environ.get("JEV_BACKEND", "real")
    if args.keyed and backend == "real" and not keyed.has_key() \
            and _reexec_with_key(argv if argv is not None else sys.argv[1:]):
        return 0

    if args.diff == "-":
        diff_text = sys.stdin.read()
    else:
        with open(args.diff, encoding="utf-8") as fh:
            diff_text = fh.read()

    report = screen(diff_text, backend=args.backend)
    if args.json:
        print(json.dumps(asdict(report), ensure_ascii=False, indent=2))
        return 0
    print("file\tlines\taxes\tmax")
    for hunk in report.hunks:
        if not hunk.suspicious:
            continue
        axes = ",".join(hunk.reasons) or "-"
        top = f"{max(hunk.scores.values()):.2f}" if hunk.scores else "-"
        print(f"{hunk.file}\t{hunk.lines}\t{axes}\t{top}")
    print(f"jev: {report.clean} ханков чисто, {report.suspicious} подозрительных, "
          f"${report.cost_usd:.6f}, degraded={report.degraded}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
