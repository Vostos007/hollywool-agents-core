#!/usr/bin/env python3
"""Следующий шаг ветки по записям ревью: квитанциям и отметкам возвратов hw-review.

`hw-run next --workdir W [--pr N --repo owner/name] [--level strict] [--json]`
печатает одно слово шага, причину одной строкой и числа. Команда только читает
и печатает: ничего не запускает и не меняет (замер 27.12.2026 — три четверти
возвратов ревью приходятся на третий круг и дальше, счёт кругов ведёт запись, а
не память координатора). Источники — записи hw-review, второй счёт не пишется:
квитанция HEAD читается hw_review.load_receipt через hw_review.receipt_path в
hw_review.default_state_dir, возвраты ветки считает hw_review.count_branch_returns
(отметки origin/main..HEAD не стираются, поэтому это ВСЕ возвраты ветки, не только
дневные; возврат, чью квитанцию того же SHA позже заменило ПРИНЯТО, остаётся в
счёте по отметке). Уровень пути — тот же, что у review-brief (функции review_brief
и config/strict-paths.yaml чекаута hw-run); поднять его можно только явно
(--level strict), понизить нельзя. CI читается только при --pr, одним вызовом
`gh pr view --json`; обязательные имена — .github/merge-gate.toml кандидата, как
у ворот hw-merge.

Шаги (порядок проверки — порядок таблицы):
  unknown — папка грязная, база не найдена, запись повреждена, gh не ответил (код 2);
  review  — на HEAD нет вердикта, возвратов ниже предела;
  fix     — на HEAD ВОЗВРАТ (обычный путь, всего 1; строгий — 1–2), либо упал CI (любая
            проверка: hw-merge необязательную тоже не пропустит) или обязательная SKIPPED;
  decide  — на HEAD ВОЗВРАТ, обычный путь, всего 2: упростить или разделить; находки
            без сценария поломки — в заметки;
  park    — всего возвратов 3 и больше, на HEAD нет ПРИНЯТО (любой путь): отложить
            с записью, PR остаётся открытым;
  wait    — на HEAD ПРИНЯТО, --pr не дан, CI идёт или обязательной проверки ещё нет в rollup;
  merge   — на HEAD ПРИНЯТО, обязательный CI зелёный на этом же SHA, голова PR равна
            HEAD; слияние выполняет и окончательно проверяет hw-merge.
Коды выхода: 0 — шаг назван, 2 — unknown. Голова PR не равна HEAD — шаг review:
квитанция ПРИНЯТО не покрывает голову PR, сведение ветки и PR — до всего остального.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # tools/: правила hw-review и hw-merge
import hw_merge  # noqa: E402  — нормализация statusCheckRollup и список обязательного CI: один источник
import hw_review  # noqa: E402  — квитанции, отметки и счёт возвратов: второй счёт не пишется
import review_brief  # noqa: E402  — уровень пути: те же правила, что у брифа ревьюера

GH_TIMEOUT_S = 30.0     # gh отвечает быстрее; дольше — «не ответил», не зависание
PR_VIEW_FIELDS = "headRefOid,statusCheckRollup"
# «всего 3 возврата и больше» — тот же предел, после которого круги ревью остановлены
PARK_RETURNS = hw_review.DAY_RETURN_LIMIT + 1
BASE = hw_review.CLAUDE_DIFF_BASE  # origin/main — единственная цель PR, счёт и уровень на ней


class NextUnknown(Exception):
    """Шаг назвать нельзя: причина в сообщении (код 2, никогда не merge)."""


def head_of(workdir: Path) -> str:
    """HEAD чистой папки W; грязная папка или сбой git — NextUnknown: шаг считается
    только для чистой ветки, HEAD «почти тот» не угадывается."""
    try:
        head = hw_review._git(workdir, "rev-parse", "HEAD")  # noqa: SLF001 — те же предосторожности, что у ревью
        dirty = hw_review.working_tree_status(workdir)
    except (hw_review.ReviewError, OSError) as exc:
        raise NextUnknown(f"git в W не выполнился: {exc}") from exc
    if dirty:
        raise NextUnknown(f"папка не чиста ({len(dirty.splitlines())} строк git status): "
                          "закоммить или убери изменения")
    return head


def branch_returns(workdir: Path) -> int:
    """Все возвраты ветки origin/main..HEAD по отметкам канонической папки; нет базы
    или копия неполная — NextUnknown, молча 0 нельзя: предел был бы занижен."""
    try:
        return hw_review.count_branch_returns(workdir)
    except hw_review.DayGateRefusal as exc:  # нет origin/main / shallow
        raise NextUnknown(str(exc)) from exc
    except OSError as exc:
        raise NextUnknown(f"счёт возвратов не выполнился: {exc}") from exc


def head_verdict(state_dir: Path, workdir: Path, head: str) -> str | None:
    """Вердикт квитанции HEAD: accept | return | None (квитанции нет, либо она другого
    репозитория с тем же именем — имя папки состояния не тождество, тождество
    repo_common_dir). Повреждённая запись — NextUnknown: «нет вердикта» вслепую
    запускало бы ревью поверх существующего решения."""
    path = hw_review.receipt_path(state_dir, workdir, head)
    if not path.is_file():
        return None
    receipt = hw_review.load_receipt(path)
    if receipt is None or receipt.get("sha") != head:
        raise NextUnknown(f"квитанция {head[:12]} повреждена: не разбирается или называет другой SHA")
    if problem := hw_review.receipt_problem(receipt):  # та же проверка, что у hw-merge
        raise NextUnknown(f"квитанция {head[:12]} повреждена: {problem}")
    verdict = receipt["verdict"]
    common = receipt.get("repo_common_dir")
    if isinstance(common, str) and common:
        try:
            mine = hw_review.git_common_dir(workdir)
        except (hw_review.ReviewError, OSError) as exc:
            raise NextUnknown(f"репозиторий квитанции не сверить: {exc}") from exc
        if common != mine:
            return None  # чужой репозиторий с тем же именем: записи общие, вердикт не этой ветки
    return verdict


def path_level(workdir: Path, head: str, raised: bool) -> str:
    """Уровень пути «строгий|обычный» по правилам review-brief; --level strict только
    поднимает, понизить нельзя. Не вычисляется — NextUnknown: fix и decide не различить."""
    try:
        rules = review_brief.load_rules()
        paths = review_brief.changed_paths(workdir, BASE, head)
        level, _ = review_brief.classify(paths, rules)
    except review_brief.BriefError as exc:
        raise NextUnknown(f"уровень пути не вычислить: {exc}") from exc
    return "строгий" if raised or level == "строгий" else "обычный"


def _gh(workdir: Path, *args: str) -> str:
    """Один вызов gh в чекауте W (GH_REPO из окружения снят — репозиторий выбирает
    чекаут или --repo); отказ и таймаут — NextUnknown, merge никогда."""
    env = {k: v for k, v in os.environ.items() if k != "GH_REPO"}
    try:
        proc = subprocess.run(["gh", *args], cwd=workdir, env=env, capture_output=True,
                              text=True, timeout=GH_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired as exc:
        raise NextUnknown(f"gh не ответил: таймаут {GH_TIMEOUT_S:g} с") from exc
    except OSError as exc:
        raise NextUnknown(f"gh не запустить: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        why = detail[-1][:200] if detail else f"код {proc.returncode}"
        raise NextUnknown(f"gh не ответил: {why}")
    return proc.stdout


def gh_pr_view(workdir: Path, pr: int, repo: str | None) -> tuple[str, list]:
    """(голова PR, statusCheckRollup) из одного gh pr view --json; только чтение."""
    argv = ["pr", "view", str(pr), "--json", PR_VIEW_FIELDS]
    if repo:
        argv += ["--repo", repo]
    out = _gh(workdir, *argv)
    try:
        data = json.loads(out)
        head, rollup = data["headRefOid"], data["statusCheckRollup"]
        if not isinstance(head, str) or not hw_review.FULL_SHA_RE.fullmatch(head) \
                or not isinstance(rollup, list) or not all(isinstance(row, dict) for row in rollup):
            raise ValueError("голова PR или rollup не той формы")
        return head, rollup
    except (ValueError, KeyError, TypeError) as exc:
        raise NextUnknown(f"gh pr view: неожиданный JSON ({exc})") from exc


def ci_state(rollup: list, required: list[str]) -> tuple[str, str, dict]:
    """(шаг по CI, причина, состояния): merge при зелёном; fix при FAILURE любой проверки
    или SKIPPED обязательной (ожидание их не позеленит — упавшая даёт fix, даже пока другие
    ещё идут); wait, пока какая-то проверка PENDING или обязательной ещё нет в rollup
    (CI идёт или ещё не начался). Нормализация строк и список обязательных — hw-merge:
    у ворот слияния и у следующего шага один счёт — упавшая или неокончившаяся необязательная
    проверка тоже не пускает слияние, поэтому merge только при зелёном всём rollup."""
    part = hw_merge.evaluate_ci([row if isinstance(row, tuple) else hw_merge.check_state(row)
                                 for row in rollup], required)
    states = dict(part.states)
    if part.ok:
        return "merge", "обязательный CI зелёный на этом же SHA", states
    reasons = "; ".join(part.reasons[:5]) + (" …" if len(part.reasons) > 5 else "")
    broken = sorted(name for name, state in states.items() if state == hw_merge.FAILURE)
    broken += sorted(name for name in required if states.get(name) == hw_merge.SKIPPED)
    if broken:
        return "fix", f"CI на HEAD не зелёный: {reasons}", states
    pending = sorted(name for name, state in states.items() if state == hw_merge.PENDING)
    missing = [name for name in required if name not in states]
    if pending and missing:
        why = ("CI идёт: " + ", ".join(f"{name} PENDING" for name in pending)
               + "; ещё нет в rollup: " + ", ".join(missing))
    elif pending:
        why = "CI идёт: " + ", ".join(f"{name} PENDING" for name in pending)
    elif missing:
        why = "CI ещё не начался: нет в rollup: " + ", ".join(missing)
    else:  # причина без состояния (запись без имени): ожидание не поможет
        return "fix", f"CI на HEAD не зелёный: {reasons}", states
    return "wait", why, states


def next_step(workdir: str | Path, pr: int | None = None, repo: str | None = None,
              level: str | None = None, state_dir: Path | None = None) -> dict:
    """{step, reason, числа} — следующий шаг ветки; NextUnknown, когда шаг не называется."""
    workdir = Path(workdir)
    if repo and not pr:
        raise NextUnknown("--repo задаётся только вместе с --pr")
    state = Path(state_dir) if state_dir is not None else hw_review.default_state_dir()
    head = head_of(workdir)
    returns = branch_returns(workdir)
    verdict = head_verdict(state, workdir, head)
    level_word = path_level(workdir, head, level == "strict")
    facts: dict = {"returns": returns, "level": level_word, "head": head,
                   "verdict": verdict or "none", "pr": pr, "pr_head": None, "ci": None}

    def result(step: str, reason: str) -> dict:
        return {"step": step, "reason": reason, **facts}

    if verdict != "accept" and returns >= PARK_RETURNS:
        return result("park", f"всего возвратов {returns}, на HEAD нет ПРИНЯТО (любой путь): "
                              "отложить с записью, PR остаётся открытым")
    if verdict == "return":
        if level_word == "строгий" or returns <= 1:
            return result("fix", f"на HEAD ВОЗВРАТ, путь {level_word}, всего возвратов {returns}")
        return result("decide", f"на HEAD ВОЗВРАТ, путь обычный, всего возвратов {returns}: "
                                "упростить или разделить; находки без сценария поломки — в заметки")
    if verdict == "accept":
        if pr is None:
            return result("wait", "на HEAD ПРИНЯТО; --pr не дан — CI не проверялся")
        try:
            required = hw_merge.load_required(workdir)
        except hw_merge.MergeError as exc:
            raise NextUnknown(str(exc)) from exc
        pr_head, rollup = gh_pr_view(workdir, pr, repo)
        facts["pr_head"] = pr_head
        if pr_head != head:
            return result("review", f"голова PR {pr_head[:12]} не равна HEAD: квитанция ПРИНЯТО "
                                    "не покрывает голову PR — сведи ветку и PR, затем ревью")
        background = hw_merge.background_tests(workdir, hw_merge._main_sha(workdir), head)
        if background:
            rows = [row if isinstance(row, tuple) else hw_merge.check_state(row) for row in rollup]
            deferred = hw_merge.background_jobs(required)
            step, why, _ = ci_state([row for row in rows if row[0] not in deferred],
                                    [name for name in required if name not in deferred])
            states = hw_merge.evaluate_ci(rows, required).states
        else:
            step, why, states = ci_state(rollup, required)
        facts["ci"] = states
        if step == "merge" and background:
            reason = "Review accepted. Background test results do not block hw-merge. Check failures separately."
        elif step == "merge":
            reason = ("на HEAD ПРИНЯТО, обязательный CI зелёный на этом же SHA, голова PR равна "
                      "HEAD; слияние выполняет и окончательно проверяет hw-merge")
        elif step == "fix":
            reason = f"на HEAD ПРИНЯТО, {why} — починить и дождаться CI того же SHA"
        else:
            reason = f"на HEAD ПРИНЯТО; {why}"
        return result(step, reason)
    return result("review", f"на HEAD нет вердикта ревью, возвратов {returns} — ниже предела "
                            f"{PARK_RETURNS}")


def _numbers_line(result: dict) -> str:
    """Строка чисел: возвраты, уровень, SHA; у unknown — что успело стать известно."""
    parts = []
    if "returns" in result:
        parts.append(f"возвратов: {result['returns']}")
    if "level" in result:
        parts.append(f"путь: {result['level']}")
    if result.get("head"):
        parts.append(f"HEAD: {result['head'][:12]}")
    if result.get("pr") is not None:
        parts.append(f"PR: {result['pr']}")
        if result.get("pr_head"):
            parts.append(f"голова PR: {result['pr_head'][:12]}")
    return " · ".join(parts)


def cmd_next(workdir: str | Path, pr: int | None = None, repo: str | None = None,
             level: str | None = None, as_json: bool = False,
             state_dir: Path | None = None) -> int:
    """Печатает шаг, причину одной строкой и числа; 0 — шаг назван, 2 — unknown."""
    try:
        result = next_step(workdir, pr=pr, repo=repo, level=level, state_dir=state_dir)
        code = 0
    except NextUnknown as exc:
        result, code = {"step": "unknown", "reason": str(exc)}, 2
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return code
    lines = [result["step"], result["reason"]]
    numbers = _numbers_line(result)
    if numbers:
        lines.append(numbers)
    print("\n".join(lines))
    return code


def main(argv: list[str] | None = None) -> int:
    """Автономный запуск: python3 tools/hw-run/hw_next.py … (обычно — hw-run next …)."""
    parser = argparse.ArgumentParser(description="следующий шаг ветки по записям ревью")
    parser.add_argument("--workdir", required=True, help="рабочий git-чекоут кандидата")
    parser.add_argument("--pr", type=int, help="номер PR: с ним читается CI через gh")
    parser.add_argument("--repo", help="owner/name для gh (по умолчанию удалённый чекаута)")
    parser.add_argument("--level", choices=("strict",), help="поднять уровень пути до строгого")
    parser.add_argument("--json", action="store_true", help="машиночитаемый JSON вместо текста")
    args = parser.parse_args(argv)
    return cmd_next(args.workdir, pr=args.pr, repo=args.repo, level=args.level, as_json=args.json)


if __name__ == "__main__":
    sys.exit(main())
