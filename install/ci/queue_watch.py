#!/usr/bin/env python3
"""Сторож очереди CI: облако — крайняя мера (решение владельца 24.11).

Свои раннеры (agents-linux-work-1/2) бесплатны; машины GitHub тратят деньги
владельца. Сторож включает переменную репозитория CI_RUNNER=cloud только когда
ВСЕ свои раннеры заняты или офлайн И самая старая ожидающая работа стоит
дольше STUCK_MIN минут — два замера подряд. Выключает (удаляет переменную),
как только хотя бы один свой раннер свободен и онлайн.

Границы полномочий: переменные CI меняет только владелец; сторож управляет
ровно одним рычагом — наличием значения cloud у CI_RUNNER. Явное значение
self, поставленное владельцем, сторож не трогает никогда.

Только stdlib + gh CLI. Чтение (GET):
  gh api repos/<repo>/actions/runners
  gh api repos/<repo>/actions/runs?status=queued&per_page=100
  gh api repos/<repo>/actions/variables
Запись — только при принятом решении (не при --dry-run):
  gh variable set CI_RUNNER --body cloud --repo <repo>
  gh variable delete CI_RUNNER --repo <repo>
Сбой gh/сети: ничего не менять (облако не включать), строка decision=fail в
журнале, код выхода 0 (сбой обработан штатно). Неожиданная форма ответа API
(не объект, нет ключа, не список, неверные типы полей): decision=fail,
ничего не менять, код выхода 1, без трассировки. Отказ облака по бюджету —
не обходить: решение о деньгах остаётся за владельцем.

Каждое решение — одна строка в ~/.local/state/hw-ci/queue_watch.log
(время, раннеры, возраст очереди, решение, причина). Решение enable/disable
пишется в журнал ПОСЛЕ результата gh: outcome=applied или outcome=apply_failed
с причиной (без секретов); сбой применения — код выхода 1. --dry-run печатает
решение и НЕ пишет ничего: ни переменную, ни журнал, ни файл состояния.

Форма ответов GitHub API (docs.github.com, REST API Actions):
  actions/runners: total_count + runners[] (id, name, os, status
  "online"|"offline", busy bool, labels[]) — поля online у раннера нет;
  actions/runs?status=queued: total_count + workflow_runs[] (id, name,
  status, created_at);
  actions/variables: total_count + variables[] (name, value).

Состояние «два замера подряд» хранится в
~/.local/state/hw-ci/queue_watch_state.json (каталог переопределяется
переменной HW_CI_STATE_DIR для тестов).

Запуск: таймер systemd --user каждые 5 минут; юниты install/ci/
hw-ci-queue-watch.{service,timer} в живую систему ставит владелец вручную
(команды в install/ci/README.md).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import subprocess
import sys

REPO_DEFAULT = "Vostos007/hollywool-agents"
SELF_RUNNERS_DEFAULT = "agents-linux-work-1,agents-linux-work-2"
STUCK_MIN_DEFAULT = 30
STATE_FILE = "queue_watch_state.json"
LOG_FILE = "queue_watch.log"
GH_TIMEOUT = 120


def gh(args: list[str]) -> tuple[int, str, str]:
    """gh CLI; возвращает (код, stdout, stderr). Токен берёт сам gh из его
    входа — сторож ничего не читает и не печатает из окружения."""
    try:
        p = subprocess.run(
            ["gh", *args], capture_output=True, text=True, timeout=GH_TIMEOUT
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)
    return p.returncode, p.stdout, p.stderr


def gh_json(args: list[str]) -> object:
    rc, out, err = gh(args)
    if rc != 0:
        raise RuntimeError((err or out).strip() or f"gh rc={rc}")
    return json.loads(out)


class BadApiResponse(Exception):
    """Неожиданная форма ответа GitHub API: ничего не менять, rc ≠ 0."""


def _require(cond: bool, what: str) -> None:
    if not cond:
        raise BadApiResponse(what)


def is_stuck(own_total: int, free: int, age_min: float | None, stuck_min: float) -> bool:
    """Все свои заняты или офлайн И очередь стоит строго дольше порога.

    Своих раннеров, видимых в API, нет — не застрявший случай: включать облако
    на пустом списке нельзя, иначе вечный облако после переименования раннера.
    """
    if own_total <= 0 or free > 0 or age_min is None:
        return False
    return age_min > stuck_min


def parse_ts(ts: str) -> dt.datetime:
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))


def state_dir() -> pathlib.Path:
    base = os.environ.get("HW_CI_STATE_DIR") or os.path.join(
        os.path.expanduser("~"), ".local", "state", "hw-ci"
    )
    return pathlib.Path(base)


def read_state(directory: pathlib.Path) -> dict:
    try:
        return json.loads((directory / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"prev_stuck": False}


def write_state(directory: pathlib.Path, state: dict) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / STATE_FILE).write_text(
        json.dumps(state, sort_keys=True) + "\n", encoding="utf-8"
    )


def append_log(directory: pathlib.Path, line: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / LOG_FILE).open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def observe(repo: str, self_names: set[str], stuck_min: float, now: dt.datetime) -> dict:
    """Читает раннеров, очередь и переменные; считает свободных и возраст очереди.

    Ответы валидируются по форме GitHub API: любой неожиданный ответ (не
    объект, нет ключа, не список, неверные типы) — BadApiResponse. Раннер
    онлайн ⇔ ``status == "online"`` (поля online в API нет), свободен ⇔
    онлайн и ``busy`` ложь.
    """
    data = gh_json(["api", f"repos/{repo}/actions/runners"])
    _require(isinstance(data, dict), "runners: ответ не объект")
    items = data.get("runners")
    _require(isinstance(items, list), "runners: нет списка runners")
    own_total = free = 0
    detail: list[str] = []
    for r in items:
        _require(isinstance(r, dict), "runners: элемент списка не объект")
        name, status, busy = r.get("name"), r.get("status"), r.get("busy")
        _require(
            isinstance(name, str) and isinstance(status, str)
            and isinstance(busy, bool),
            "runners: поля name/status/busy отсутствуют или неверного типа",
        )
        if name in self_names:
            online = status == "online"
            own_total += 1
            detail.append(
                "{}:{}".format(
                    name,
                    "free" if (online and not busy) else
                    "offline" if not online else "busy",
                )
            )
            if online and not busy:
                free += 1

    runs = gh_json(["api", f"repos/{repo}/actions/runs?status=queued&per_page=100"])
    _require(isinstance(runs, dict), "runs: ответ не объект")
    run_items = runs.get("workflow_runs")
    _require(isinstance(run_items, list), "runs: нет списка workflow_runs")
    created = []
    for r in run_items:
        _require(isinstance(r, dict), "runs: элемент списка не объект")
        ts = r.get("created_at")
        _require(isinstance(ts, str), "runs: поля created_at нет или тип неверный")
        try:
            created.append(parse_ts(ts))
        except ValueError as exc:
            raise BadApiResponse(f"runs: created_at не дата-время: {exc}") from None
    age_min = None
    if created:
        age_min = (now - min(created)).total_seconds() / 60

    variables = gh_json(["api", f"repos/{repo}/actions/variables"])
    _require(isinstance(variables, dict), "variables: ответ не объект")
    var_items = variables.get("variables")
    _require(isinstance(var_items, list), "variables: нет списка variables")
    current = None
    for v in var_items:
        _require(isinstance(v, dict), "variables: элемент списка не объект")
        vname, vvalue = v.get("name"), v.get("value")
        _require(
            isinstance(vname, str) and isinstance(vvalue, str),
            "variables: поля name/value отсутствуют или неверного типа",
        )
        if vname == "CI_RUNNER":
            current = vvalue

    return {
        "own_total": own_total,
        "free": free,
        "detail": ",".join(detail),
        "age_min": age_min,
        "current": current,
        "stuck": is_stuck(own_total, free, age_min, stuck_min),
    }


def decide(obs: dict, prev_stuck: bool) -> tuple[str, str, bool]:
    """Решение по наблюдению. Возвращает (действие, причина, новый prev_stuck).

    Действия: enable / disable / none.
    """
    cur = obs["current"]
    if cur == "self":
        return "none", "владелец явно поставил self — не трогаю", prev_stuck
    if obs["free"] > 0:
        if cur == "cloud":
            return "disable", "свой раннер свободен и онлайн", False
        return "none", "свой раннер свободен, облако выключено", False
    if obs["stuck"]:
        if cur == "cloud":
            return "none", "уже в облаке, свои всё ещё заняты", prev_stuck
        if prev_stuck:
            return "enable", "все свои заняты/офлайн, очередь стоит дольше порога (второй замер подряд)", False
        return "none", "первый замер: все свои заняты, очередь дольше порога — жду второго подряд", True
    if obs["own_total"] == 0:
        return "none", "свои раннеры не видны в API — облако не включаю", prev_stuck
    return "none", "крайней меры нет: свои свободны или очередь не стоит", False


ACTIONS = {
    "enable": (["variable", "set", "CI_RUNNER", "--body", "cloud"], "включён CI_RUNNER=cloud"),
    "disable": (["variable", "delete", "CI_RUNNER"], "выключен CI_RUNNER (удалён)"),
}


def apply(action: str, repo: str) -> None:
    args, _ = ACTIONS[action]
    rc, out, err = gh([*args, "--repo", repo])
    if rc != 0:
        raise RuntimeError((err or out).strip() or f"gh rc={rc}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Сторож очереди CI (решение владельца 24.11)")
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY") or REPO_DEFAULT)
    ap.add_argument("--stuck-min", type=float, default=STUCK_MIN_DEFAULT)
    ap.add_argument("--dry-run", action="store_true",
                    help="печатает решение, ничего не пишет: ни gh, ни журнал, ни состояние")
    args = ap.parse_args(argv)

    self_names = set(
        filter(None, os.environ.get("HW_CI_SELF_RUNNERS", SELF_RUNNERS_DEFAULT).split(","))
    )
    now = dt.datetime.now(dt.timezone.utc)
    ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    directory = state_dir()

    try:
        obs = observe(args.repo, self_names, args.stuck_min, now)
    except BadApiResponse as exc:
        # Неожиданный ответ API: ничего не менять, rc ≠ 0, без трассировки.
        line = f"{ts} decision=fail reason=неожиданный ответ API: {exc}"
        print(line)
        if not args.dry_run:
            append_log(directory, line)
        return 1
    except (RuntimeError, ValueError, KeyError) as exc:
        # Сбой gh/сети: облако не включать, ничего не менять, журнал.
        line = f"{ts} decision=fail reason=gh-сбой: {exc}"
        print(line)
        if not args.dry_run:
            append_log(directory, line)
        return 0

    prev_stuck = read_state(directory).get("prev_stuck", False)
    action, reason, new_prev = decide(obs, prev_stuck)
    age = "n/a" if obs["age_min"] is None else f"{obs['age_min']:.1f}"
    obs_part = (
        f"runners={obs['detail'] or 'нет своих'} "
        f"queue_age_min={age} stuck={obs['stuck']} prev_stuck={prev_stuck} "
    )

    def log_and_print(line: str) -> None:
        print(line)
        append_log(directory, line)

    if args.dry_run:
        print(f"{ts} decision={action} {obs_part}reason={reason}")
        if action != "none":
            print(f"dry-run: было бы {ACTIONS[action][1]}")
        return 0

    if action == "none":
        # Решение без действия — строка в журнале как раньше.
        log_and_print(f"{ts} decision=none {obs_part}reason={reason}")
    else:
        # Решение пишется в журнал ПОСЛЕ результата apply.
        try:
            apply(action, args.repo)
        except RuntimeError as exc:
            log_and_print(
                f"{ts} decision={action} outcome=apply_failed {obs_part}"
                f"reason={reason}; gh: {exc}"
            )
            if new_prev != prev_stuck:
                write_state(directory, {"prev_stuck": new_prev, "updated": ts})
            return 1
        log_and_print(
            f"{ts} decision={action} outcome=applied {obs_part}reason={reason}"
        )
        print(ACTIONS[action][1])
    if new_prev != prev_stuck:
        write_state(directory, {"prev_stuck": new_prev, "updated": ts})
    return 0


if __name__ == "__main__":
    sys.exit(main())
