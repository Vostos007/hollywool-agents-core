#!/usr/bin/env python3
"""Сторож платных раннеров CI (наряд ci-paid-audit).

Решение владельца 27.09: лимит трат GitHub Actions не растёт, по умолчанию
платных минут 0 — всё идёт на своих раннерах, облако только через
маршрутизатор ``ci-router.yml``, сам выбор раннера — на своём раннере с
меткой ``router``. Сторож только ЧИТАЕТ workflow и сообщает о нарушениях;
ничего не меняет в репозиториях и переменных.

Правила (нарушение = строка ``repo:path:job: причина``):
  1. ``runs-on`` с литералом ``ubuntu-*``/``windows-*``/``macos-*`` вне
     ``ci-router.yml`` — «платный раннер вне маршрутизатора».
  2. в ``ci-router.yml`` job ``route`` с ``runs-on`` != ``router`` —
     «выбор на платном или общем раннере»; исключение — решение владельца
     23.11: у Vostos007/hollywool-agents нет раннера router, там разрешено
     ровно ``${{ vars.CI_ROUTE_RUNNER || 'ubuntu-latest' }}``.
  3. ``runs-on`` через выражение ``${{ ... }}`` — не нарушение (это вывод
     маршрутизатора).
  4. ``default:`` входа ``workflow_call`` с ``ubuntu-latest`` внутри
     ``ci-router.yml`` — не нарушение (облачные метки выбирает маршрутизатор).
  5. (дополнение координатора, только с ``--host-check``) раннер ``router`` на
     этом хосте обязан быть жив: ``systemctl --user is-active
     github-runner-router`` = active, а последний ``_diag/Runner_*.log``
     кончается «Listening for Jobs» (ошибка соединения после него без
     восстановления — нарушение; восстановление — снова «Listening for
     Jobs» — не нарушение).

Код возврата: 0 — всё прочитано и нарушений нет; 1 — есть нарушения и все
репозитории прочитаны; 2 — не удалось прочитать хотя бы один репозиторий
(строки «не проверен …» в выводе).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import pathlib
import re
import subprocess
import sys

DEFAULT_REPOS_FILE = os.path.join(os.path.dirname(__file__), "ci_repos.txt")
ROUTER_FILE = "ci-router.yml"
ROUTER_JOB = "route"
ROUTER_RUNNER = "router"
RUNNER_UNIT = "github-runner-router"
DEFAULT_RUNNER_DIAG = str(pathlib.Path.home() / "actions-runner-router" / "_diag")
PAID_RE = re.compile(r"(?i)\b(ubuntu|windows|macos)-")
EXPRESSION_RE = re.compile(r"^\s*\$\{\{")
# Решение владельца 23.11 (ci/router-overflow): у hollywool-agents нет своего
# бесплатного раннера `router`; выбор раннера стоит секунды облака, поэтому job
# route этого единственного репозитория может идти на GitHub-hosted.
AGENTS_REPO = "Vostos007/hollywool-agents"
AGENTS_ROUTE_EXPR = "${{ vars.CI_ROUTE_RUNNER || 'ubuntu-latest' }}"


def gh_api(path: str) -> object:
    """``gh api`` с токеном машины; только чтение."""
    out = subprocess.run(
        [os.environ.get("CI_AUDIT_GH", "gh"), "api", path],
        capture_output=True, text=True,
    )
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout).strip() or f"gh rc={out.returncode}")
    return json.loads(out.stdout)


def _runs_on_paid(value) -> bool:
    """Литерал платного раннера: строка-метка или список меток."""
    if value is None:
        return False
    if EXPRESSION_RE.match(str(value)):
        return False  # правило 3: выражение — вывод маршрутизатора
    items = value if isinstance(value, list) else [value]
    return any(PAID_RE.search(str(item)) for item in items)


MANUAL_DISPATCH_EXACT = "github.event_name == workflow_dispatch"


def _is_manual_dispatch_job(job_if: str) -> bool:
    """Ровно ``github.event_name == 'workflow_dispatch'`` (в кавычках или без,
    с произвольными пробелами); составные или отрицательные условия не проходят."""
    return " ".join(job_if.split()).replace("'", "").replace('"', "") == MANUAL_DISPATCH_EXACT


def _router_expression_allowed(value: str, repo: str = "") -> bool:
    """Дополнение координатора: из выражений в job route разрешены только
    ``router`` и ровно ``${{ vars.CI_ROUTE_RUNNER || 'router' }}``; для
    Vostos007/hollywool-agents — ещё и ``${{ vars.CI_ROUTE_RUNNER ||
    'ubuntu-latest' }}`` (решение владельца 23.11: у репозитория нет раннера
    router, выбор стоит секунды облака; только этот repo, только это выражение)."""
    normalized = " ".join(value.split())
    if normalized == "${{ vars.CI_ROUTE_RUNNER || 'router' }}":
        return True
    return repo == AGENTS_REPO and normalized == AGENTS_ROUTE_EXPR


def check_workflow(repo: str, name: str, text: str) -> tuple[list[str], list[str]]:
    """Возвращает (нарушения, строки «ручной платный запуск»)."""
    import yaml
    try:
        data = yaml.safe_load(text)
    except Exception as exc:  # битый YAML — репозиторий не брошаем
        raise ValueError(f"yaml: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("workflow без mapping-корня")
    jobs = data.get("jobs") or {}
    found: list[str] = []
    manual: list[str] = []
    is_router = name == ROUTER_FILE
    for job, spec in jobs.items():
        if not isinstance(spec, dict):
            continue
        runs_on = spec.get("runs-on")
        if runs_on is None:
            continue
        if is_router:
            # правило 2: job route обязан стоять на своём раннере `router`
            # (для hollywool-agents — исключение решения владельца 23.11,
            # см. _router_expression_allowed); выражение допустимо, только если
            # внутри есть `router` или это допущенный fallback агентов;
            # ${{ 'ubuntu-latest' }} — нарушение
            value = str(runs_on).strip()
            if job == ROUTER_JOB and value != ROUTER_RUNNER and not _router_expression_allowed(value, repo):
                found.append(
                    f"{repo}:{ROUTER_FILE}:{job}: выбор на платном или общем раннере "
                    f"(runs-on: {runs_on})"
                )
        elif _runs_on_paid(runs_on):
            job_if = str(spec.get("if") or "")
            if _is_manual_dispatch_job(job_if):
                # lane amend координатора: задача только с if workflow_dispatch —
                # не нарушение, а строка «ручной платный запуск»
                manual.append(
                    f"{repo}:{name}:{job}: ручной платный запуск (if: {job_if.strip()})"
                )
            else:
                found.append(
                    f"{repo}:{name}:{job}: платный раннер вне маршрутизатора "
                    f"(runs-on: {runs_on})"
                )
    return found, manual


def audit_repo(repo: str) -> tuple[list[str], list[str], str | None]:
    """Возвращает (нарушения, ручные запуски, причина_непрочитанности)."""
    try:
        listing = gh_api(f"repos/{repo}/contents/.github/workflows")
    except RuntimeError as exc:
        return [], [], f"не проверен {repo}: {exc}"
    violations: list[str] = []
    manual: list[str] = []
    for entry in listing:
        name = entry.get("name", "")
        if not str(name).endswith((".yml", ".yaml")) or entry.get("type") != "file":
            continue
        try:
            doc = gh_api(f"repos/{repo}/contents/.github/workflows/{name}")
            text = base64.b64decode(doc["content"]).decode("utf-8")
            v, m = check_workflow(repo, name, text)
            violations.extend(v)
            manual.extend(m)
        except (RuntimeError, KeyError, ValueError) as exc:
            reason = f"не проверен {repo}: .github/workflows/{name}: {exc}"
            return violations, manual, reason
    return violations, manual, None


def check_host_runner() -> tuple[list[str], list[str]]:
    """Правило 5 (дополнение координатора): жив ли раннер `router` на хосте.

    - ``systemctl --user is-active github-runner-router`` обязан вернуть active;
    - последний ``_diag/Runner_*.log`` обязан кончиться состоянием
      «Listening for Jobs»: ошибка соединения ПОСЛЕ него без восстановления —
      нарушение; ошибка, за которой снова идёт «Listening for Jobs», —
      восстановился, не нарушение.
    Диаг-каталог берётся из env ``CI_AUDIT_RUNNER_DIAG``; без него журнал не
    проверяется. Сторож только читает.
    """
    violations: list[str] = []
    unverified: list[str] = []
    try:
        unit = subprocess.run(
            [os.environ.get("CI_AUDIT_SYSTEMCTL", "systemctl"), "--user",
             "is-active", RUNNER_UNIT],
            capture_output=True, text=True,
        )
    except OSError as exc:
        unverified.append(f"не проверен host:systemd:{RUNNER_UNIT}: {exc}")
    else:
        state = unit.stdout.strip()
        if unit.returncode != 0 or state != "active":
            violations.append(
                f"host:systemd:{RUNNER_UNIT}: раннер router не запущен "
                f"(is-active: {state or unit.returncode})"
            )
    diag_dir = os.environ.get("CI_AUDIT_RUNNER_DIAG") or DEFAULT_RUNNER_DIAG
    # живой журнал слушателя — самый свежий по mtime: лексикографически
    # последний может быть разовым конфиг-логом без «Listening for Jobs»
    logs = sorted(pathlib.Path(diag_dir).glob("Runner_*.log"),
                  key=lambda p: p.stat().st_mtime)
    if not logs:
        unverified.append(
            f"не проверен host:_diag: нет Runner_*.log в {diag_dir} "
            "(каталог отсутствует или пуст)"
        )
    else:
        text = logs[-1].read_text(encoding="utf-8", errors="replace")
        last_listen = text.rfind("Listening for Jobs")
        if last_listen < 0:
            violations.append(
                f"host:{logs[-1].name}: в последнем журнале нет «Listening for Jobs»"
            )
        elif re.search(r"(?i)\berror\b", text[last_listen:]):
            violations.append(
                f"host:{logs[-1].name}: соединение потеряно после "
                f"«Listening for Jobs» (нет восстановления)"
            )
    return violations, unverified


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repos-file", default=DEFAULT_REPOS_FILE)
    parser.add_argument("--host-check", action="store_true",
                        help="проверить также живость раннера router на этом хосте "
                             "(правило 5; в юните таймера включено)")
    args = parser.parse_args(argv)

    try:
        repos = [
            line.strip()
            for line in open(args.repos_file, encoding="utf-8")
            if line.strip() and not line.startswith("#")
        ]
    except OSError as exc:
        print(f"не удалось прочитать список репозиториев {args.repos_file}: {exc}",
              file=sys.stderr)
        return 2

    violations: list[str] = []
    manual: list[str] = []
    unread: list[str] = []
    if args.host_check:
        host_v, host_u = check_host_runner()
        violations.extend(host_v)
        unread.extend(host_u)
    for repo in repos:
        repo_v, repo_m, reason = audit_repo(repo)
        violations.extend(repo_v)
        manual.extend(repo_m)
        if reason:
            print(reason)
            unread.append(reason)

    for line in manual + violations:
        print(line)
    return 2 if unread else 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
