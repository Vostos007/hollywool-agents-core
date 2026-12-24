#!/usr/bin/env python3
"""Квитанция «те же тесты уже прошли на этом дереве» для job tests репозитория hollywool-agents.

Квитанцию пишет НЕ это задание и НЕ этот файл: её пишет отдельное задание
tested-receipt без checkout, с пустыми правами, из значений GitHub (номер PR,
head SHA, github.sha как merge) и выводов задания tests. Код запроса в
записи не участвует. Хэш окружения и версию python считает шаг самого workflow
сразу после установки зависимостей и до pytest; вывод завершённого шага pytest
изменить не может. Шаги до хэша (установка пакетов запроса) на main те же, что в
PR, потому что дерево, а с ним и файл workflow, равны, и совпавшее окружение
означает, что код запроса ставился так же.

Модель угроз (решение владельца 04.11). Умышленно вредный код в запросе от автора
с правом записи вне защиты ветки принят как неустранимый риск: при равном дереве такой код
и так выполняется на main и сам может объявить, что тесты прошли (например conftest при
событии push), поэтому подделка квитанции не даёт ему новой возможности. Подделка
квитанции кодом с правом записи возможна и принята. Доверенное: значения, которые ставит
GitHub (номер PR, head SHA, merge-коммит, дерево из API, статусы заданий и шагов, путь
workflow, событие прогона) и файл workflow из самого main. Недоверенное: содержимое
квитанции как таковое и всё, что пишет код запроса. Защита рассчитана на случайные ошибки:
другое дерево, другое окружение, пропущенное или упавшее задание, неполная квитанция.

Здесь только проверка на push в main (`check`): найти PR этого коммита, его
успешный прогон и квитанцию через API (только чтение), сверить поля с
фактическим деревом и выводом того же шага и решить: skip или full. Любой сбой,
несовпадение или неполнота дают full: ошибка никогда не даёт пропуск.
Квитанция читается только как данные, ничего не исполняется.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile

MAX_RECEIPT_BYTES = 65536
MAX_ZIP_BYTES = 1 << 20
WORKFLOW_FILE = ".github/workflows/ci.yml"
ARTIFACT = "tested-receipt"
MEMBER = "receipt.json"
JOB_NAME = "tests"
RECEIPT_JOB = "tested-receipt"
PYTEST_STEP = "pytest"
FIELDS = {"pr", "head", "base", "merge", "env_sha256", "python", "runner", "verdict", "skipped"}
SPLIT_CONF = ".github/repo-split.conf"
# merge-коммит PR при слиянии заменяется коммитом main, поэтому его дерево берётся из API
# и сравнивается с деревом push отдельно (`_merge_is_this_pr`); дерево включает и файл workflow.
# base — от чего отобраны быстрые тесты: у PR его база, у push прежняя вершина main.
COMPARED = {"pr", "head", "base", "env_sha256", "python", "runner", "verdict"}
VERDICTS = ("fast", "full")  # режим набора: квитанция другого режима не подходит


def decide(data: bytes, expected: dict, conclusion: str | None) -> str:
    """Вернуть skip только для полной совпавшей квитанции успешного прогона."""
    if conclusion != "success" or not isinstance(data, bytes) or len(data) > MAX_RECEIPT_BYTES:
        return "full"
    try:
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate field")
                result[key] = value
            return result

        receipt = json.loads(data, object_pairs_hook=unique)
        if not isinstance(receipt, dict) or set(receipt) != FIELDS or set(expected) != COMPARED:
            return "full"
        if type(receipt["pr"]) is not int or receipt["pr"] <= 0:
            return "full"
        for field in ("head", "base", "merge"):
            if not isinstance(receipt[field], str) or not re.fullmatch(r"[0-9a-f]{40}", receipt[field]):
                return "full"
        if not isinstance(receipt["env_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", receipt["env_sha256"]):
            return "full"
        if any(not isinstance(receipt[f], str) or not receipt[f] for f in ("python", "runner")):
            return "full"
        if receipt["verdict"] not in VERDICTS:
            return "full"
        skipped = receipt["skipped"]  # пишет и сверяет с выбором push run_fast_tests.py
        if not isinstance(skipped, dict) or set(skipped) != {"selection", "collected", "tests"}:
            return "full"
        if not isinstance(skipped["selection"], str) or not all(isinstance(skipped[k], list) for k in ("collected", "tests")):
            return "full"
        if not all(isinstance(i, str) for i in skipped["collected"] + skipped["tests"]):
            return "full"
        if any(receipt[field] != expected[field] for field in COMPARED):
            return "full"
        return "skip"
    except (ValueError, TypeError, UnicodeDecodeError, RecursionError):
        return "full"


def _read_member(blob: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        infos = archive.infolist()
        if len(infos) != 1 or infos[0].filename != MEMBER or infos[0].file_size > MAX_RECEIPT_BYTES:
            raise ValueError("unexpected artifact layout")
        with archive.open(infos[0]) as member:
            data = member.read(MAX_RECEIPT_BYTES + 1)
    if len(data) > MAX_RECEIPT_BYTES:
        raise ValueError("receipt too large")
    return data


def _run_belongs_to_pr(run: dict, repo: str, number: int, head: str) -> bool:
    """Прогон принадлежит этому PR: поля ставит GitHub, а не код PR.

    После слияния GitHub очищает у прогона PR поле pull_requests (живой прогон
    41895051294 его не имеет), поэтому принадлежность держится на head_sha PR,
    событии pull_request, пути workflow и том, что прогон идёт из этого же репозитория,
    а не из форка. Если поле всё же заполнено, оно обязано называть этот PR."""
    linked = run.get("pull_requests") or []
    return (
        run.get("event") == "pull_request"
        and run.get("head_sha") == head
        and run.get("path") == WORKFLOW_FILE
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
        and (run.get("repository") or {}).get("full_name") == repo
        and (run.get("head_repository") or {}).get("full_name") == repo
        and all(isinstance(p, dict) and p.get("number") == number for p in linked)
    )


def _pytest_really_passed(api, repo: str, run_id: int) -> bool:
    """Ровно одно задание tested-receipt, job tests и его шаг pytest завершились success.

    Пропущенное, упавшее или отсутствующее задание записи квитанции пропуск не допускает.
    Статус ставит раннер."""
    jobs = api.get_json(f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100")["jobs"]
    receipt_jobs = [j for j in jobs if j.get("name") == RECEIPT_JOB]
    if len(receipt_jobs) != 1 or receipt_jobs[0].get("conclusion") != "success":
        return False
    mine = [j for j in jobs if j.get("name") == JOB_NAME]
    if len(mine) != 1 or mine[0].get("conclusion") != "success":
        return False
    steps = [st for st in mine[0].get("steps") or [] if st.get("name") == PYTEST_STEP]
    return len(steps) == 1 and steps[0].get("conclusion") == "success"


def _merge_is_this_pr(api, repo: str, merge: str, head: str, tree: str, before: str) -> bool:
    """Дерево берётся из API: у merge-коммита два родителя, второй равен head PR, первый — прежняя
    вершина main: быстрый набор отобран по отличиям от базы, другая база — другой набор."""
    commit = api.get_json(f"/repos/{repo}/commits/{merge}")
    parents = commit.get("parents")
    return (
        isinstance(parents, list) and len(parents) == 2 and parents[1].get("sha") == head
        and parents[0].get("sha") == before
        and ((commit.get("commit") or {}).get("tree") or {}).get("sha") == tree
    )


def _full(reason: str, pr=None, run=None) -> dict:
    return {"decision": "full", "pr": pr, "run": run, "reason": reason}


def _check_run(api, repo: str, run: dict, number: int, head: str, want: dict, tree: str, before: str):
    """(None, пропущенные в PR тесты), если прогон подходит, иначе (название барьера, None)."""
    if not _run_belongs_to_pr(run, repo, number, head):
        return "run does not belong to the PR (event, head, workflow path, repository or fork)", None
    artifacts = api.get_json(f"/repos/{repo}/actions/runs/{run['id']}/artifacts?name={ARTIFACT}")["artifacts"]
    live = [a for a in artifacts if a.get("name") == ARTIFACT and not a.get("expired")]
    if len(live) != 1:
        return "receipt artifact missing, expired or duplicated", None
    data = _read_member(api.get_bytes(f"/repos/{repo}/actions/artifacts/{live[0]['id']}/zip"))
    if decide(data, want, run.get("conclusion")) != "skip":
        return "receipt incomplete or environment/python/runner/verdict/base/head/pr differ", None
    if not _pytest_really_passed(api, repo, run["id"]):
        return "pytest, tests or tested-receipt job did not succeed exactly once", None
    if not _merge_is_this_pr(api, repo, json.loads(data)["merge"], head, tree, before):
        return "receipt merge commit is not a two-parent merge of the PR head into the previous main or its tree differs from the pushed tree", None
    return None, json.loads(data)["skipped"]


def decide_push(api, repo: str, sha: str, expected: dict) -> dict:
    """Сквозной поиск PR, прогона и квитанции; любое исключение даёт full.

    PR берётся из commits/{sha}/pulls (merge_commit_sha равен push), прогон PR ищется
    по head_sha PR, а не по полю pull_requests, которое после слияния пусто.
    Квитанция только подсказка: принадлежность прогона PR, успех шага pytest и
    дерево merge-коммита проверяются по API GitHub; поля env_sha256, python и
    runner записаны отдельным заданием без кода запроса из выводов шага до pytest.
    Результат всегда несёт `reason`: какой барьер сработал.
    """
    try:
        if expected["split_changed"]:  # PR читает границу из базы, push — из HEAD: набор другой
            return _full(f"{SPLIT_CONF} changed: the push selects a different set of tests")
        pulls = api.get_json(f"/repos/{repo}/commits/{sha}/pulls")
        merged = [p for p in pulls if p.get("merged_at") and p.get("merge_commit_sha") == sha
                  and (p.get("base") or {}).get("ref") == "main"]
        if len(merged) != 1:
            return _full(f"push is not the merge commit of exactly one merged PR into main (found {len(merged)})")
        number = merged[0]["number"]
        pr = api.get_json(f"/repos/{repo}/pulls/{number}")
        head = pr["head"]["sha"]
        if (pr["head"].get("repo") or {}).get("full_name") != repo or pr.get("merge_commit_sha") != sha:
            return _full("PR head is from a fork or its merge commit differs from the push", pr=number)
        runs = api.get_json(
            f"/repos/{repo}/actions/workflows/ci.yml/runs"
            f"?event=pull_request&head_sha={head}&status=success&per_page=10"
        )["workflow_runs"]
        if not runs:
            return _full("no successful pull_request run of ci.yml for the PR head", pr=number)
        want = {k: v for k, v in expected.items() if k not in ("tree", "split_changed")} | {"pr": number, "head": head}
        reasons = []
        for run in runs[:5]:
            reason, skipped = _check_run(api, repo, run, number, head, want, expected["tree"], expected["base"])
            if reason is None:
                return {"decision": "skip", "pr": number, "run": run["id"], "skipped": skipped,
                        "reason": "all barriers matched"}
            reasons.append(f"run {run.get('id')}: {reason}")
        return _full("; ".join(reasons), pr=number)
    except Exception as error:  # любой сбой API, схемы или архива: полный набор
        return _full(f"error while checking: {type(error).__name__}")


class _KeepOnSameHost(urllib.request.HTTPRedirectHandler):
    """Редирект на хранилище артефактов идёт без токена."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.headers.pop("Authorization", None)
        return new


class GitHubApi:
    def __init__(self, token: str, base: str = "https://api.github.com") -> None:
        self.token, self.base = token, base.rstrip("/")
        self.opener = urllib.request.build_opener(_KeepOnSameHost)

    def _get(self, path: str, limit: int) -> bytes:
        request = urllib.request.Request(self.base + path, method="GET", headers={
            "Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"})
        with self.opener.open(request, timeout=20) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("response too large")
        return data

    def get_json(self, path: str):
        return json.loads(self._get(path, 8 << 20))

    def get_bytes(self, path: str) -> bytes:
        return self._get(path, MAX_ZIP_BYTES)


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True, timeout=60).stdout.strip()


def local_facts(runner: str) -> dict:
    """Дерево из git; хэш окружения и python - вывод шага workflow (пустое значение даёт full)."""
    base = os.environ["PUSH_BEFORE"]
    return {
        "tree": _git("rev-parse", "HEAD^{tree}"),
        "env_sha256": os.environ["ENV_SHA256"],
        "python": os.environ["ENV_PYTHON"],
        "runner": runner,
        "verdict": os.environ["VERDICT"],
        "base": base,
        "split_changed": _git("rev-parse", f"{base}:{SPLIT_CONF}") != _git("rev-parse", f"HEAD:{SPLIT_CONF}"),
    }


def _append(env_name: str, text: str) -> None:
    target = os.environ.get(env_name)
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    check = sub.add_parser("check")
    check.add_argument("--repo", required=True)
    check.add_argument("--sha", required=True)
    check.add_argument("--runner", required=True)
    args = parser.parse_args(argv)
    verdict = _full("not decided")
    try:
        api = GitHubApi(os.environ["GITHUB_TOKEN"], os.environ.get("GITHUB_API_URL", "https://api.github.com"))
        verdict = decide_push(api, args.repo, args.sha, local_facts(args.runner))
    except Exception as error:  # сбой скрипта: полный набор
        print(f"receipt check failed, full suite: {type(error).__name__}")
        verdict = _full(f"script error: {type(error).__name__}")
    reason = verdict.get("reason") or "no reason given"
    print(f"tested-receipt decision: {verdict['decision']} (pr={verdict['pr']}, run={verdict['run']}); reason: {reason}")
    skip = verdict["decision"] == "skip"
    try:
        if skip:
            _append("GITHUB_STEP_SUMMARY",
                    f"то же дерево уже прошло те же тесты в PR #{verdict['pr']}, прогон {verdict['run']}; "
                    f"pytest повторяет только пропущенные там: {len(verdict['skipped']['tests'])}. Причина: {reason}")
        else:
            _append("GITHUB_STEP_SUMMARY", f"pytest идёт. Причина: {reason}")
    except OSError as error:  # без записи в summary пропуск не объявляется
        print(f"summary write failed, full suite: {type(error).__name__}")
        skip = False
    if skip:
        _append("GITHUB_OUTPUT", f"only={json.dumps(verdict['skipped'])}")
    # Запись решения - последняя операция: сбой раньше не оставит skip=true.
    _append("GITHUB_OUTPUT", f"skip={'true' if skip else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
