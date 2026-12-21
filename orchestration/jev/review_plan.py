"""План проверки из сита Jev: JEV.md + RESULT.md + diff_stat -> light|focused|full.

Наряд agents-jev-led-review, obj1: сито НАПРАВЛЯЕТ проверку, глубину решает
правило (детерминировано, без платных вызовов), а не привычка. REVIEW_DEPTH
(obj3) — единственный платный шаг и только через depth_ask.

CLI: python3 -m orchestration.jev.review_plan <JEV.md> <RESULT.md> [DIFFSTAT]
  --json [--ask-depth]; rc 0 всегда: план отбирает, не судит. DIFFSTAT — путь
  к `git diff --numstat` или число строк; нет аргумента — рядом с JEV.md ищется
  diffstat.txt, нет и его — `git diff --numstat origin/main...HEAD` в cwd.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import client, keyed, rules

LIGHT_MAX_LINES = 150
FOCUSED_MAX_LINES = 600
ESCALATE_SCORE = 0.85
DEPTH_LOW = 0.70
# Historical constant names stay stable for plan() callers; values are seconds.
LIGHT_BUDGET_MIN = 60
FOCUSED_BUDGET_MIN = 180
FULL_BUDGET_MIN = 600

# Пути, трогающие деньги/секреты/прод: закрывают light. Ключи — имена осей
# diff_screen (rules.AXES), значения — подстроки пути нижним регистром.
SENSITIVE_PATH_PATTERNS = {
    "money_stock": ("price", "payment", "billing", "invoice", "stock", "order",
                    "money", "charge", "refund", "shopware", "checkout", "cart"),
    "secrets_pii": ("secret", "token", "password", "passwd", "credential",
                    "private", ".env", "auth", "pii"),
    "prod_paths": ("systemd", "deploy", "cron", "ssh", ".service", ".timer",
                   "drop-in", "infra", "ansible", "prod"),
}

DEFAULT_MUST_RUN = ("python3 -m pytest orchestration/tests install/tests "
                    "-q -p no:cacheprovider")

# Шапка JEV.md — грамматика шапки JEV.md.
JEV_HEADER_RE = re.compile(
    r"^jev: (\d+) ханков чисто, (\d+) подозрительных, \$([\d.]+), degraded=(True|False)"
)
REPRODUCE_RE = re.compile(r"^-\s*Reproduce:\s*(.+?)\s*$", re.MULTILINE)
CODE_SPAN_RE = re.compile(r"`([^`]+)`")


@dataclass
class ReviewPlan:
    mode: str = "full"  # light|focused|full
    hunks: list = field(default_factory=list)  # [(file, lines, axis, score)]
    must_run: list = field(default_factory=list)
    skip: list = field(default_factory=list)  # чистые файлы
    budget_minutes: int = FULL_BUDGET_MIN
    reason: str = ""
    degraded: bool = False


def _parse_jev_md(path: Path):
    """(clean, suspicious, degraded, [(file, lines, axis, score)]) по убыванию score."""
    body = Path(path).read_text(encoding="utf-8", errors="replace")
    match = JEV_HEADER_RE.match(body)
    if not match:
        raise ValueError("шапка JEV.md не распознана")
    hunks = []
    for line in body.splitlines()[2:]:
        if line.startswith(("file\t", "вход:")) or not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        axes = [a for a in parts[2].split(",") if a and a != "-"]
        try:
            score = float(parts[3])
        except ValueError:
            score = 0.0
        hunks.append((parts[0], parts[1], axes[0] if axes else "", score))
    hunks.sort(key=lambda h: h[3], reverse=True)
    return int(match[1]), int(match[2]), match[4] == "True", hunks


def _parse_result_md(path: Path):
    """(must_run, outcome_lines): гейты брифа из Reproduce, строки исхода для Jev."""
    try:
        body = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [DEFAULT_MUST_RUN], []
    must_run, outcome = [], []
    match = REPRODUCE_RE.search(body)
    if match:
        spans = CODE_SPAN_RE.findall(match[1])
        must_run = spans or [match[1].strip()]
    if not must_run:
        must_run = [DEFAULT_MUST_RUN]
    for i, line in enumerate(body.splitlines()):
        if line.startswith("- Outcome evidence:"):
            tail = line.split(":", 1)[1].strip()
            if tail:
                outcome.append(tail)
            for cont in body.splitlines()[i + 1:]:
                if not cont.strip() or cont.startswith(("- ", "#", "|")):
                    break
                outcome.append(cont.strip())
            break
    return must_run, outcome


def _parse_diff_stat(diff_stat):
    """(lines|None, [files]): None|int|dict|путь к numstat|numstat text."""
    if diff_stat is None:
        return None, []
    if isinstance(diff_stat, int):
        return diff_stat, []
    if isinstance(diff_stat, dict):
        return diff_stat.get("lines"), list(diff_stat.get("files") or [])
    if isinstance(diff_stat, str) and ("\n" in diff_stat or diff_stat.count("\t") >= 2):
        rows = diff_stat.splitlines()
    else:
        path = Path(diff_stat)
        if path.is_file():
            rows = path.read_text(encoding="utf-8", errors="replace").splitlines()
        else:
            try:
                return int(str(diff_stat).strip()), []
            except (ValueError, TypeError):
                return None, []
    lines, files = 0, []
    for row in rows:
        parts = row.split("\t")
        if len(parts) < 3:
            continue
        name = parts[2].strip()
        try:
            if not (name.startswith(("tests/", "docs/"))
                    or "/tests/" in name or name.endswith(".md")):
                lines += int(parts[0]) + int(parts[1])
        except ValueError:
            pass  # бинарный файл: «- -»
        files.append(name)
    return lines, files


def _sensitive_files(files):
    """Файлы, чей путь задевает SENSITIVE_PATH_PATTERNS."""
    hit = []
    for name in files:
        low = name.lower()
        if any(sub in low for subs in SENSITIVE_PATH_PATTERNS.values() for sub in subs):
            hit.append(name)
    return hit


def real_depth_ask(state: str, *, backend=None):
    """Один вопрос REVIEW_DEPTH живому Jev; без ключа — JevUnavailable (fail-closed)."""
    from . import fallback, registry
    try:
        answers, _usage = registry.ask(
            "review_depth", state, rules.review_depth_question(), backend=backend)
    except client.JevUnavailable as exc:
        fallback.apply("review_depth", exc)
    return client.answer_value(answers, "review_depth")


def plan(jev_md, result_md, diff_stat=None, *, depth_ask=None) -> ReviewPlan:
    """Детерминированный план; depth_ask(state)->float|None — только obj3."""
    must_run, outcome = _parse_result_md(result_md)
    lines, files = _parse_diff_stat(diff_stat)
    changed_tests = [f for f in files if f.endswith(".py")
                     and (f.startswith("tests/") or "/tests/" in f)]
    narrowed = False
    if changed_tests:
        value_options = {"-p", "-k", "-m", "-c", "-n", "--ignore", "--ignore-glob",
                         "--rootdir", "--maxfail", "--dist", "--durations", "--timeout",
                         "--junitxml", "--cov"}
        narrowed_commands = []
        for command in must_run:
            tokens = command.split()
            pytest = next((i for i, token in enumerate(tokens)
                           if token == "pytest" or token.endswith("/pytest")), None)
            if pytest is None:
                narrowed_commands.append(command)
                continue
            options, targets = [], []
            i = pytest + 1
            while i < len(tokens):
                token = tokens[i]
                if token.startswith("-") and token != "-":
                    options.append(token)
                    if "=" not in token and token in value_options and i + 1 < len(tokens):
                        options.append(tokens[i + 1])
                        i += 2
                        continue
                else:
                    targets.append(token)
                i += 1
            if targets and all(target.endswith(".py") or "::" in target
                               for target in targets):
                narrowed_commands.append(command)
                continue
            if "-q" not in options:
                options.append("-q")
            if "no:cacheprovider" not in options:
                options.extend(("-p", "no:cacheprovider"))
            narrowed_commands.append(" ".join(tokens[:pytest + 1] + changed_tests + options))
            narrowed = True
        must_run = narrowed_commands
    note = "; полный набор один раз в обязательном CI" if narrowed else ""
    try:
        _clean, _susp, degraded, hunks = _parse_jev_md(jev_md)
    except (OSError, ValueError):
        return ReviewPlan(mode="full", must_run=must_run,
                          budget_minutes=FULL_BUDGET_MIN, degraded=True,
                          reason="сито недоступно — полная проверка" + note)
    suspicious = [h for h in hunks if h[3] > 0 or h[2]]
    top = max((h[3] for h in suspicious), default=0.0)
    skip = [f for f in files if f not in {h[0] for h in suspicious}]
    if degraded:
        return ReviewPlan(mode="full", hunks=suspicious, must_run=must_run,
                          skip=skip, budget_minutes=FULL_BUDGET_MIN,
                          degraded=True, reason="сито недоступно — полная проверка" + note)
    if lines is None:
        return ReviewPlan(mode="full", hunks=suspicious, must_run=must_run,
                          skip=skip, budget_minutes=FULL_BUDGET_MIN,
                          reason="размер диффа неизвестен — полная проверка" + note)
    if not suspicious and lines <= LIGHT_MAX_LINES and not _sensitive_files(files):
        return ReviewPlan(mode="light", must_run=must_run, skip=skip,
                          budget_minutes=LIGHT_BUDGET_MIN,
                          reason="сито чисто, дифф мал, чувствительных путей нет" + note)
    if suspicious and top < ESCALATE_SCORE and lines <= FOCUSED_MAX_LINES:
        plan_ = ReviewPlan(mode="focused", hunks=suspicious, must_run=must_run,
                            skip=skip, budget_minutes=FOCUSED_BUDGET_MIN,
                            reason=f"{len(suspicious)} подозр. ханка ниже "
                                   f"{ESCALATE_SCORE}, дифф {lines} строк" + note)
        if any(DEPTH_LOW <= h[3] < ESCALATE_SCORE for h in suspicious):
            table = "\n".join(f"{f}\t{ln}\t{ax}\t{sc:.2f}"
                              for f, ln, ax, sc in suspicious)
            state = f"JEV table:\n{table}\nOutcome evidence:\n" + "\n".join(outcome)
            # Наряд jev-shared-key: настоящего Jev спрашивает только доверенный
            # дочерний процесс. plan() зовут в процессе relay/lane напрямую
            # (ключа там нет) — один reexec CLI review_plan с ключом вместо
            # fail-closed фолбэка.
            if (depth_ask is real_depth_ask and not keyed.has_key() and keyed.key_prefix()
                    and os.environ.get("JEV_BACKEND", "real") == "real"):
                proc = keyed.reexec_with_key(
                    ["-m", "orchestration.jev.review_plan", str(jev_md), str(result_md),
                     json.dumps({"lines": lines, "files": files}), "--json", "--ask-depth"],
                    timeout=120)
                if proc is not None and proc.returncode == 0 and proc.stdout.strip():
                    try:
                        data = json.loads(proc.stdout)
                        data["hunks"] = [tuple(h) for h in data.get("hunks", [])]
                        return ReviewPlan(**data)
                    except (ValueError, TypeError):
                        pass
            try:
                noul = depth_ask(state) if depth_ask is not None else None
            except Exception:  # noqa: BLE001 — глубина fail-closed: любой отказ = правило
                noul = None
            if noul is not None and noul >= rules.REVIEW_DEPTH_THRESHOLD:
                plan_.mode, plan_.budget_minutes = "full", FULL_BUDGET_MIN
                plan_.reason += f"; Jev REVIEW_DEPTH {noul:.2f} — полный обход модуля"
            elif noul is not None:
                plan_.reason += f"; Jev REVIEW_DEPTH {noul:.2f} — хватит ханков"
            else:
                plan_.reason += "; глубину решило правило"
        return plan_
    why = (f"верхний скор {top:.2f} ≥ {ESCALATE_SCORE}" if suspicious and top >= ESCALATE_SCORE
           else f"дифф {lines} строк > {FOCUSED_MAX_LINES}" if lines > FOCUSED_MAX_LINES
           else f"дифф {lines} строк без подозрительных, но с чувствительными путями: "
                f"{', '.join(_sensitive_files(files))}")
    return ReviewPlan(mode="full", hunks=suspicious, must_run=must_run, skip=skip,
                      budget_minutes=FULL_BUDGET_MIN, reason=why + note)


def _cli_diff_stat(jev_md: Path, explicit):
    """DIFFSTAT из argv, diffstat.txt рядом с JEV.md или git numstat в cwd."""
    if explicit is not None:
        if isinstance(explicit, str) and explicit.lstrip().startswith("{"):
            try:
                return _parse_diff_stat(json.loads(explicit))
            except ValueError:
                pass
        try:
            return int(explicit), []
        except ValueError:
            pass
        if Path(explicit).is_file():
            return _parse_diff_stat(explicit)
    sibling = jev_md.parent / "diffstat.txt"
    if sibling.is_file():
        return _parse_diff_stat(sibling)
    try:
        proc = subprocess.run(("git", "diff", "--numstat", "origin/main...HEAD"),
                              capture_output=True, text=True, check=False, timeout=60)
        if proc.returncode == 0 and proc.stdout.strip():
            return _parse_diff_stat(proc.stdout)
    except (OSError, subprocess.SubprocessError):
        pass
    return None, []


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jev_md", type=Path)
    parser.add_argument("result_md", type=Path)
    parser.add_argument("diffstat", nargs="?", default=None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--ask-depth", action="store_true")
    parser.add_argument("--backend", choices=("real", "mock"), default=None)
    parser.add_argument("--keyed", action="store_true",
                        help="нет ключа в окружении — один перезапуск под обёрткой ключа")
    args = parser.parse_args(argv)
    backend = args.backend or os.environ.get("JEV_BACKEND", "real")
    if args.keyed and backend == "real" and not os.environ.get("OPENROUTER_API_KEY"):
        proc = keyed.reexec_with_key(
            ["-m", "orchestration.jev.review_plan",
             *[a for a in (argv if argv is not None else sys.argv[1:]) if a != "--keyed"]],
            timeout=120)
        if proc is not None:
            if proc.returncode == 0 and proc.stdout.strip():
                sys.stdout.write(proc.stdout)
                return 0
            reason = (f"обёртка ключа: rc {proc.returncode}" if proc.returncode != 0
                      else "ответ обёртки не JSON")
            print(f"review_plan: {reason}, работаю без ключа", file=sys.stderr)
    lines, files = _cli_diff_stat(args.jev_md, args.diffstat)
    review = plan(args.jev_md, args.result_md, {"lines": lines, "files": files},
                  depth_ask=(lambda s: real_depth_ask(s, backend=args.backend))
                  if args.ask_depth else None)
    if args.json:
        print(json.dumps(asdict(review), ensure_ascii=False, indent=2))
        return 0
    for fname, ln, axis, score in review.hunks:
        print(f"{fname}\t{ln}\t{axis}\t{score:.2f}")
    print(f"план проверки: {review.mode}, {len(review.hunks)} ханка, "
          f"≤ {review.budget_minutes} с — {review.reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
