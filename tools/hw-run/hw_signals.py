"""Три сигнала статьи (канон continuous-improvement п.4, владелец 04.12.2026). Только чтение.

Неделя сравнивается с прошлой по тому, что уже записано, нового сборщика нет:
1. Откаты: доля слитых в main PR недели, которые позже откатил коммит в main («This reverts
   commit <sha>» или заголовок «Revert ... (#N)»). Рядом — доля установок недели, откаченных
   командой hw-update --rollback-release (журнал выпусков hw-update/releases.jsonl).
2. Время от доказательства до решения: от последнего доказательства на слитой вершине PR
   (зелёные проверки GitHub и принятая квитанция hw-review этой вершины, если есть) до слияния.
   Слияние по правилам ждёт этих доказательств, поэтому число мало по построению; рядом —
   полное время от открытия PR до слияния (круги ревью и очередь CI входят в него).
3. Доля неудачных проб, закрытых в срок: по реестру проб hw_probes.py (срок закрытия due,
   итог failed); открытые пробы с прошедшим сроком показываются отдельно.

Неизвестное печатается как неизвестное, не как 0; меньше 10 случаев — пометка «мало данных».
"""
from __future__ import annotations

import json
import math
import os
import stat
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

PROJECT_SLUG = "Vostos007/hollywool-agents"
WEEK = 7 * 86400
SPARSE = 10
PR_LIMIT = 300
REVERT_LOOKUPS = 20  # вызовов git на разбор «This reverts commit X» не больше этого
RECEIPTS = Path.home() / ".local" / "state" / "hw-review" / "hollywool-agents"
SHA = re.compile(r"[0-9a-f]{40}")
PR_REF = re.compile(r"\(#([1-9][0-9]{0,8})\)")
REVERTS = re.compile(r"This reverts commit ([0-9a-f]{7,40})")
QUOTED = re.compile(r'"(.*)"')
PROOF_OK = {"SUCCESS", "SKIPPED", "NEUTRAL"}


def _ts(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _run(argv, cwd=None, timeout=None):
    try:
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def merged_prs(run, since):
    """Слитые PR с момента since одним запросом; None — gh не ответил."""
    day = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%d")
    rc, body, _ = run(["gh", "pr", "list", "--repo", PROJECT_SLUG, "--state", "merged",
                       "--base", "main", "--limit", str(PR_LIMIT), "--search", f"merged:>={day}",
                       "--json", "number,createdAt,mergedAt,headRefOid,statusCheckRollup"],
                      timeout=30)
    if rc:
        return None
    try:
        rows = json.loads(body)
    except ValueError:
        return None
    if not isinstance(rows, list):
        return None
    out = []
    for row in rows:
        if not isinstance(row, dict) or type(row.get("number")) is not int:
            continue
        merged = _ts(row.get("mergedAt"))
        if merged is not None and merged >= since:
            out.append(dict(row, merged=merged, opened=_ts(row.get("createdAt"))))
    return out, len(rows) >= PR_LIMIT


def reverted_numbers(run, repo_dir, since):
    """(номера откаченных PR, сколько откатов не разобрано) по коммитам main после since;
    None — git не ответил. Заголовок «Revert "…(#N)" (#M)»: берутся номера только из кавычек
    (M — сам PR отката). Не разобранный «This reverts commit X» считается, а не теряется."""
    rc, log, _ = run(["git", "-C", str(repo_dir), "log", "origin/main", f"--since=@{int(since)}",
                      "--format=%H%x00%s%x00%b%x1e"], timeout=30)
    if rc:
        return None
    numbers, shas = set(), set()
    for entry in log.split("\x1e"):
        parts = entry.strip("\n").split("\x00")
        if len(parts) < 3:
            continue
        subject, body = parts[1], parts[2]
        body_shas = REVERTS.findall(body)
        quoted = QUOTED.search(subject) if subject.lower().startswith("revert") else None
        if quoted and PR_REF.search(quoted[1]):
            numbers.add(int(PR_REF.findall(quoted[1])[-1]))  # номер самого PR — последний
        else:
            shas.update(body_shas)
    unresolved = 0
    for index, sha in enumerate(sorted(shas)):  # номер PR берётся из заголовка X
        if index >= REVERT_LOOKUPS:
            unresolved += 1
            continue
        rc, subject, _ = run(["git", "-C", str(repo_dir), "log", "-1", "--format=%s", sha],
                             timeout=10)
        found = PR_REF.findall(subject) if not rc else []
        if found:
            numbers.add(int(found[-1]))
        else:
            unresolved += 1
    return numbers, unresolved


def _receipt_time(sha, receipts):
    """Время принятой квитанции hw-review этой вершины; None — квитанции нет или не принята."""
    if not SHA.fullmatch(str(sha)):
        return None
    try:
        data = json.loads((receipts / f"{sha}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("verdict") not in ("accept", "accept_with_notes"):
        return None
    return _ts(data.get("reviewed_at"))


def proof_delay(pr, receipts):
    """(секунды от последнего доказательства до слияния, есть ли квитанция); None — проверок нет."""
    checks = [c for c in pr.get("statusCheckRollup") or () if isinstance(c, dict)]
    done = [_ts(c.get("completedAt")) for c in checks if c.get("conclusion") in PROOF_OK]
    done = [t for t in done if t is not None]
    if not done:
        return None
    review = _receipt_time(pr.get("headRefOid"), receipts)
    proof = max(done + ([review] if review is not None else []))
    return pr["merged"] - proof, review is not None


def _sparse(n):
    return ", мало данных" if n < SPARSE else ""


def _minutes(seconds):
    return f"{seconds / 60:.0f} мин"


def _spread(values):
    values = sorted(values)
    rank = max(1, math.ceil(0.9 * len(values)))  # p90 по ближайшему рангу
    return f"медиана {_minutes(median(values))}, p90 {_minutes(values[rank - 1])}"


def week_signals(prs, reverted, receipts):
    """(откаты, от доказательства до слияния, от открытия до слияния) для одной недели."""
    merged = len(prs)
    if not merged:
        return "нет данных (слияний не было)", "нет данных", "нет данных"
    if reverted is None:
        rollback = "неизвестно (git не ответил)"
    else:
        numbers, unresolved = reverted
        hit = sum(pr["number"] in numbers for pr in prs)
        rollback = (f"{hit}/{merged}" + (f", не разобрано откатов {unresolved} — неполно" if unresolved
                                         else "") + _sparse(merged))
    delays = [d for d in (proof_delay(pr, receipts) for pr in prs) if d is not None]
    known = [d for d, _ in delays if d >= 0]
    early = sum(d < 0 for d, _ in delays)
    with_review = sum(r for _, r in delays)
    tail = f", слито раньше доказательства {early}" if early else ""
    if known:
        proof = (f"{_spread(known)}; известно {len(known)}/{merged}, с квитанцией ревью {with_review}"
                 + tail + _sparse(len(known)))
    else:
        proof = f"неизвестно (известно 0/{merged}{tail})"
    spans = [pr["merged"] - pr["opened"] for pr in prs
             if pr.get("opened") is not None and pr["merged"] >= pr["opened"]]
    cycle = (f"{_spread(spans)}; известно {len(spans)}/{merged}{_sparse(len(spans))}" if spans
             else f"неизвестно (известно 0/{merged})")
    return rollback, proof, cycle


def _state_home():
    return Path(os.path.abspath(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"))


def _jsonl(path):
    """Строки-объекты журнала; None — журнала нет или он не читается."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            lines = stream.read().splitlines()
    except OSError:
        return None
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def install_rollbacks(rows, start, end):
    """Доля установок [start, end), позже откаченных; rows — журнал выпусков hw-update."""
    if rows is None:
        return "неизвестно (журнала выпусков hw-update нет)"
    stamps = [_ts(row.get("at")) for row in rows]
    first = min((t for t in stamps if t is not None), default=None)
    if first is None or first >= end:
        return "неизвестно (журнал выпусков начат позже)"
    partial = f", журнал с {datetime.fromtimestamp(first, timezone.utc):%d.%m}" if first > start else ""

    def rolled_back(index, release):
        # откат именно этой установки: rollback того же выпуска раньше его следующей установки
        for row in rows[index + 1:]:
            if row.get("release") == release and row.get("kind") in ("install", "rollback"):
                return row.get("kind") == "rollback"
        return False

    installs = [index for index, (row, t) in enumerate(zip(rows, stamps))
                if row.get("kind") == "install" and t is not None and start <= t < end]
    if not installs:
        return "установок не было" + partial
    rolled = sum(1 for index in installs if rolled_back(index, rows[index].get("release")))
    return f"{rolled}/{len(installs)}{_sparse(len(installs))}{partial}"


def probe_signal(probes, start, end):
    """Неудачные пробы, закрытые в [start, end): сколько из них в срок."""
    if probes is None:
        return "нет данных (реестр проб не заведён)"
    failed = []
    for probe in probes:
        closed = _ts(probe["closed"]) if probe["closed"] else None
        if probe["result"] == "failed" and closed is not None and start <= closed < end:
            failed.append(probe)
    if not failed:
        return "неудачных проб не закрывалось"
    on_time = sum(1 for p in failed if p["due"] and p["closed"][:10] <= p["due"])
    return f"в срок {on_time}/{len(failed)}{_sparse(len(failed))}"


def overdue_probes(probes, today):
    return sorted(p["id"] for p in (probes or {}).values()
                  if p["closed"] is None and p["due"] and p["due"] < today)


def report(repo_dir, run=_run, now=None, receipts=RECEIPTS):
    import time
    now = time.time() if now is None else now
    lines = ["## Три сигнала статьи (неделя к прошлой неделе)"]
    fetched = merged_prs(run, now - 2 * WEEK)
    if fetched is None:
        lines.append("- Откаты и время до решения: неизвестно (gh не ответил).")
    else:
        prs, truncated = fetched
        if truncated:
            lines.append(f"- Выборка PR упёрлась в лимит {PR_LIMIT}: числа ниже неполные.")
        reverted = reverted_numbers(run, repo_dir, now - 2 * WEEK)
        this = [pr for pr in prs if pr["merged"] >= now - WEEK]
        last = [pr for pr in prs if pr["merged"] < now - WEEK]
        cur, prev = week_signals(this, reverted, receipts), week_signals(last, reverted, receipts)
        lines.append(f"- Откаты слитых PR (git revert в main): {cur[0]} (прошлая неделя {prev[0]}).")
        lines.append(f"- От доказательства до слияния (мало по построению: слияние ждёт зелёный CI "
                     f"и ревью): {cur[1]} (прошлая неделя {prev[1]}).")
        lines.append(f"- От открытия PR до слияния (с кругами ревью и очередью CI): {cur[2]} "
                     f"(прошлая неделя {prev[2]}).")
    releases = _jsonl(_state_home() / "hw-update" / "releases.jsonl")
    lines.append(f"- Откаты установок hw-update: {install_rollbacks(releases, now - WEEK, now)} "
                 f"(прошлая неделя {install_rollbacks(releases, now - 2 * WEEK, now - WEEK)}).")
    import hw_probes
    try:
        events = hw_probes.read_events(_state_home() / "hw-probes" / "probes.jsonl")
    except OSError:
        lines.append("- Неудачные пробы, закрытые в срок: неизвестно (реестр проб не читается).")
        return lines
    tries = None if events is None else hw_probes.attempts(events)
    today = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
    late = overdue_probes(None if events is None else hw_probes.fold(events), today)
    lines.append(f"- Неудачные пробы, закрытые в срок: {probe_signal(tries, now - WEEK, now)} "
                 f"(прошлая неделя {probe_signal(tries, now - 2 * WEEK, now - WEEK)})"
                 + (f"; просрочены и не закрыты: {', '.join(late)}." if late else "."))
    return lines


def main(argv=None) -> int:
    repo_dir = Path(__file__).resolve().parents[2]
    print("\n".join(report(repo_dir)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
