#!/usr/bin/env python3
"""Круги, возвраты и время слитых PR: только чтение журналов hw-review.

stage_report.py [--repo owner/name] [--state-name папка] [--last N | --prs 1,2,3] [--json]

Для каждого слитого PR — одна строка: круги ревью по квитанциям hw-review, возвраты
(квитанции плюс отметки возврата: повторная квитанция ПРИНЯТО на том же SHA прежний
возврат не стирает) и время кругов. Расход токенов не считает. Читаются
${XDG_STATE_HOME:-~/.local/state}/hw-review/<state-name> и `gh api graphql`;
ничего не пишется, модели не запускаются.

Правила чтения квитанций и отметок — из tools/hw_review.py (load_receipt,
receipt_problem, RETURN_MARK_NAME — то же правило имени, что в count_branch_returns), второго
разбора нет. Битая или оборванная квитанция не считается «квитанции нет»: видна числом
в строке «неполные данные» и исключает PR из «с первого раза». Не видно и другое: чат
координатора, субагенты Claude, сорванные прямые ревью Codex (журнал не хранится).
Вывод не содержит текстов журналов и путей к домашней папке.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics as st
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hw_review import RETURN_MARK_NAME, load_receipt, parse_answer, receipt_problem

GH_TIMEOUT_S = 120
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
OID_RE = re.compile(r"[0-9a-f]{40}")  # oid коммита: ровно 40 строчных шестнадцатеричных цифр
COMMITS_PAGE = 100
PR_FIELDS = ("number title headRefName createdAt mergedAt additions deletions "
             f"commits(first:{COMMITS_PAGE}){{totalCount nodes{{commit{{oid authoredDate}}}}}}")
SIZE_BUCKETS = (("до 150 строк", lambda lines: lines < 150),
                ("150–499 строк", lambda lines: 150 <= lines < 500),
                ("от 500 строк", lambda lines: lines >= 500))
TOP_KEYS = ("pr", "lines", "returns", "loop_min")
BROKEN = object()  # квитанция есть, но негодна: не вердикт и не «квитанции нет»


class ReportError(Exception):
    """Отказ с понятной причиной: одна строка в stderr, код 2, без трассировки."""


# --- аргументы ---------------------------------------------------------------------------------------


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        """Одна строка без самих значений: в них бывает путь домашней папки."""
        raise ReportError("негодные аргументы, см. --help")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = Parser(description="Круги, возвраты и время слитых PR (только чтение); "
                                "расход токенов не считает.")
    parser.add_argument("--repo", default="Vostos007/hollywool-agents", help="owner/name")
    parser.add_argument("--state-name", default="hollywool-agents", help="папка состояния hw-review")
    parser.add_argument("--last", type=int, default=60, help="сколько последних слитых PR")
    parser.add_argument("--prs", help="номера PR через запятую, вместо --last")
    parser.add_argument("--json", action="store_true", help="строки по PR без сводки")
    return parser.parse_args(argv)


def split_repo(value: str) -> tuple[str, str]:
    """(owner, name); проверяется до запроса, чтобы не собирать строку запроса из мусора."""
    if not REPO_RE.fullmatch(value):
        raise ReportError("--repo: не вида owner/name")
    owner, name = value.split("/")
    return owner, name


def checked_state_name(value: str) -> str:
    """Имя одной папки состояния: без пути внутрь (/, ..) — читается ровно заданная папка."""
    if not value or "/" in value or value in (".", ".."):
        raise ReportError("--state-name: не имя одной папки")
    return value


def parse_prs(value: str) -> list[int]:
    numbers = []
    for part in value.split(","):
        if not part.isdigit() or not part.isascii():
            raise ReportError("--prs: не целые положительные номера PR через запятую")
        number = int(part)
        if number <= 0:
            raise ReportError("--prs: не целые положительные номера PR через запятую")
        numbers.append(number)
    return list(dict.fromkeys(numbers))  # повтор номера считается один раз


# --- данные GitHub через gh api graphql ---------------------------------------------------------------


def prs_query(numbers: list[int]) -> tuple[str, dict[str, int]]:
    """Запрос конкретных PR: номера идут переменными $n0…, не склейкой строк."""
    aliases = " ".join(f"p{i}:pullRequest(number:$n{i}){{{PR_FIELDS}}}" for i, _ in enumerate(numbers))
    decl = "".join(f"$n{i}:Int!" for i in range(len(numbers)))
    query = ("query($owner:String!$name:String!" + decl + ")"
             "{repository(owner:$owner,name:$name){" + aliases + "}}")
    return query, {f"n{i}": n for i, n in enumerate(numbers)}


def last_query(last: int) -> tuple[str, dict[str, int]]:
    query = ("query($owner:String!$name:String!$last:Int!)"
             "{repository(owner:$owner,name:$name)"
             "{pullRequests(states:MERGED,last:$last,orderBy:{field:UPDATED_AT,direction:ASC})"
             "{nodes{" + PR_FIELDS + "}}}}")
    return query, {"last": last}


def run_gh(query: str, str_vars: dict[str, str], int_vars: dict[str, int]) -> dict:
    """Один запрос gh api graphql: отказ, таймаут и не-JSON — понятный отказ без трассировки."""
    argv = ["gh", "api", "graphql", "-f", f"query={query}"]
    argv += [part for key, value in str_vars.items() for part in ("-f", f"{key}={value}")]
    argv += [part for key, value in int_vars.items() for part in ("-F", f"{key}={value}")]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=GH_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        raise ReportError(f"gh api graphql: таймаут {GH_TIMEOUT_S} с") from None
    except OSError as exc:
        raise ReportError(f"gh не запустился: {exc.strerror or exc}") from None
    if proc.returncode != 0:
        raise ReportError(f"gh api graphql: отказ (код выхода {proc.returncode})")
    try:
        body = json.loads(proc.stdout)
    except ValueError:
        raise ReportError("gh api graphql: ответ не JSON") from None
    if not isinstance(body, dict):
        raise ReportError("gh api graphql: ответ не объект")
    return body


def repository(body: dict) -> dict:
    if body.get("errors"):
        raise ReportError("gh api graphql: частичный ответ (errors)")
    data = body.get("data")
    data = data.get("repository") if isinstance(data, dict) else None
    if not isinstance(data, dict):
        raise ReportError("gh api graphql: в ответе нет repository")
    return data


def fetch_prs(owner: str, name: str, numbers: list[int] | None, last: int) -> list[dict]:
    if numbers is not None:
        query, int_vars = prs_query(numbers)
        repo = repository(run_gh(query, {"owner": owner, "name": name}, int_vars))
        return [repository_alias(repo, f"p{i}", n) for i, n in enumerate(numbers)]
    query, int_vars = last_query(last)
    nodes = repository(run_gh(query, {"owner": owner, "name": name}, int_vars)).get("pullRequests", {})
    nodes = nodes.get("nodes") if isinstance(nodes, dict) else None
    if not isinstance(nodes, list):
        raise ReportError("gh api graphql: в ответе нет pullRequests")
    return nodes


def repository_alias(repo: dict, alias: str, number: int) -> dict:
    """PR по псевдониму запроса; null вместо PR — частичный ответ, а не пустая строка."""
    node = repo.get(alias)
    if not isinstance(node, dict):
        raise ReportError(f"PR {number}: нет в ответе (нет такого PR или нет доступа)")
    if node.get("number") != number:
        raise ReportError(f"PR {number}: в ответе другой номер или его нет")
    return node


# --- состояние: квитанции и отметки -------------------------------------------------------------------


def state_root() -> Path:
    """Корень состояния (только чтение): XDG_STATE_HOME или ~/.local/state."""
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")


def ts(value: str) -> float:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def read_receipt(state_dir: Path, sha: str) -> tuple[str, float] | None | object:
    """(вердикт, время) квитанции коммита; None — квитанции нет; BROKEN — есть, но негодна."""
    path = state_dir / f"{sha}.json"
    receipt = load_receipt(path)
    if receipt is None:
        return BROKEN if path.exists() else None
    verdict = receipt_verdict(receipt) if receipt.get("sha") == sha else None
    try:
        return (verdict, ts(receipt["reviewed_at"])) if verdict else BROKEN
    except (KeyError, TypeError, ValueError):
        return BROKEN


def receipt_verdict(receipt: dict) -> str | None:
    """Вердикт годной квитанции по правилу hw_review.receipt_problem, иначе None. Часть
    старых квитанций хранит return при принимающем ответе: такая считается по ответу.
    Обратное (accept при ответе с блокирующей находкой) — негодная квитанция."""
    if receipt_problem(receipt) is None:
        return receipt["verdict"]
    if receipt.get("verdict") != "return" or not isinstance(receipt.get("answer"), str):
        return None
    verdict, word, _ = parse_answer(receipt["answer"])
    if verdict == "accept" and receipt_problem({**receipt, "verdict": verdict, "verdict_text": word}) is None:
        return verdict
    return None


def return_marks(state_dir: Path, sha: str) -> int:
    """Отметки возврата коммита — файлы uuid4.hex в returns/<sha>: правило имени то же,
    что читает дневной счёт hw_review.count_branch_returns."""
    try:
        files = list((state_dir / "returns" / sha).iterdir())
    except OSError:
        return 0
    return sum(1 for m in files if m.is_file() and RETURN_MARK_NAME.fullmatch(m.name))


def sha_returns(verdict: str | None, marks: int) -> int:
    """Возвраты одного коммита: каждая отметка — один опубликованный ВОЗВРАТ, квитанция —
    только последний вердикт. Повторная квитанция ПРИНЯТО на том же SHA прежний возврат
    не стирает, пока отметка сохранилась; квитанция ВОЗВРАТ без отметки тоже считается."""
    return max(marks, 1 if verdict == "return" else 0)


def commit_owners(prs: list[dict]) -> dict[int, dict[str, float]]:
    """Коммит принадлежит одному PR — слитому раньше других (в стеке это родитель):
    квитанция и отметка общего коммита не считаются дважды. PR → {sha: время}."""
    owned, taken = {}, set()
    for pr in sorted(prs, key=lambda pr: (ts(pr["mergedAt"]), pr["number"])):
        commits = {c["commit"]["oid"]: ts(c["commit"]["authoredDate"]) for c in pr["commits"]["nodes"]}
        owned[pr["number"]] = {sha: at for sha, at in commits.items() if sha not in taken}
        taken |= set(commits)
    return owned


# --- строка PR и отчёт ---------------------------------------------------------------------------------


def pr_row(pr: dict, commits: dict[str, float], state_dir: Path) -> dict:
    """Строка PR; commits — его собственные коммиты (commit_owners)."""
    rounds = []  # (вердикт, время) квитанций коммитов PR
    returns = broken = 0
    for sha in commits:
        receipt = read_receipt(state_dir, sha)
        if receipt is BROKEN:
            broken += 1
            receipt = None
        if receipt is not None:
            rounds.append(receipt)
        returns += sha_returns(receipt[0] if receipt else None, return_marks(state_dir, sha))
    rounds.sort(key=lambda r: r[1])
    start = min(commits.values() or (ts(c["commit"]["authoredDate"]) for c in pr["commits"]["nodes"]))
    end = ts(pr["mergedAt"])
    return {
        "pr": pr["number"], "lines": pr["additions"] + pr["deletions"],
        "reviews": len(rounds), "returns": returns, "receipts_broken": broken,
        "truncated_commits": pr["commits"]["totalCount"] > COMMITS_PAGE,
        "to_first_review_min": minutes(rounds[0][1] - start) if rounds else None,
        "loop_min": minutes(rounds[-1][1] - rounds[0][1]) if rounds else None,
        "to_merge_min": minutes(end - rounds[-1][1]) if rounds else None,
        "total_min": minutes(end - start),
    }


def minutes(delta: float) -> float:
    return delta / 60


def check_pr_shape(pr: object) -> None:
    """Форма PR из graphql: коммиты в ответе есть и разобраны, числа, даты и oid годны —
    иначе отказ с номером PR (null в nodes, нет коммитов, негодная дата, oid не 40
    строчных шестнадцатеричных цифр), без трассировки."""
    number = pr.get("number") if isinstance(pr, dict) else None
    label = (f"PR {number}" if isinstance(number, int) and not isinstance(number, bool)
             else "PR без номера")
    if number is None or label == "PR без номера":
        raise ReportError("gh api graphql: PR без номера в ответе")
    if not isinstance(pr.get("headRefName"), str):
        raise ReportError(f"{label}: нет имени ветки")
    for key in ("additions", "deletions"):
        value = pr.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ReportError(f"{label}: поле {key} не число")
    commits = pr.get("commits")
    nodes = commits.get("nodes") if isinstance(commits, dict) else None
    total = commits.get("totalCount") if isinstance(commits, dict) else None
    if isinstance(total, bool) or not isinstance(total, int):
        raise ReportError(f"{label}: поле totalCount не число")
    if not isinstance(nodes, list) or not nodes:
        raise ReportError(f"{label}: нет коммитов в ответе")
    if len(nodes) != min(total, COMMITS_PAGE):
        raise ReportError(f"{label}: в ответе {len(nodes)} коммитов из {total}")
    for node in nodes:
        commit = node.get("commit") if isinstance(node, dict) else None
        if not isinstance(commit, dict) or not isinstance(commit.get("oid"), str):
            raise ReportError(f"{label}: негодная запись коммита (null в nodes)")
        if not OID_RE.fullmatch(commit["oid"]):
            raise ReportError(f"{label}: негодный oid коммита")
        try:
            ts(commit["authoredDate"])
        except (KeyError, TypeError, ValueError):
            raise ReportError(f"{label}: негодная дата коммита") from None
    if pr.get("mergedAt") is None:
        raise ReportError(f"{label}: не слит, отчёт только по слитым")
    try:
        ts(pr["mergedAt"])
    except (TypeError, ValueError):
        raise ReportError(f"{label}: негодная дата слияния") from None


def build_rows(prs: list[dict], state_name: str) -> list[dict]:
    for pr in prs:
        check_pr_shape(pr)
    state_dir = state_root() / "hw-review" / state_name
    commits = commit_owners(prs)
    return [pr_row(pr, commits[pr["number"]], state_dir) for pr in prs]


# --- вывод -----------------------------------------------------------------------------------------------


def quantiles(values: list[float]) -> dict:
    values = sorted(values)
    if not values:
        return {"n": 0}
    return {"n": len(values), "median": round(st.median(values), 1),
            "p80": round(values[int(len(values) * .8)], 1)}


def pr_numbers(rows: list[dict], fits) -> str:
    return ", ".join(str(x["pr"]) for x in rows if fits(x))


def print_summary(rows: list[dict]) -> None:
    with_receipts = [x for x in rows if x["reviews"]]
    # возвраты и группы по размеру — PR с годной квитанцией ИЛИ хотя бы одним возвратом:
    # PR без квитанции, но с отметкой возврата, из счёта возвратов не выпадает
    counted = [x for x in rows if x["reviews"] or x["returns"]]
    print("PR", len(rows), "| с квитанциями", len(with_receipts),
          "| с первого раза", sum(not x["returns"] and not x["receipts_broken"]
                                  for x in with_receipts),
          "| возвратов", sum(x["returns"] for x in counted),
          "| 3+ возврата", sum(x["returns"] >= 3 for x in counted))
    print_incomplete(rows)
    for key in ("returns", "to_first_review_min", "loop_min", "to_merge_min", "total_min"):
        print(f"{key:22}", quantiles([x[key] for x in counted if x[key] is not None]))
    print_size_groups(counted)
    # верхние PR — по времени кругов; без известного времени — в конец
    for x in sorted(counted, key=lambda x: (x["loop_min"] is None, -(x["loop_min"] or 0.0)))[:8]:
        print({k: (round(v) if isinstance(v, float) else v) for k, v in x.items() if k in TOP_KEYS})


def print_incomplete(rows: list[dict]) -> None:
    """Неполные данные видны в выводе: PR без квитанций, негодные квитанции, больше
    100 коммитов."""
    parts = []
    for label, fits in (("PR без квитанций", lambda x: not x["reviews"]),
                        ("негодные квитанции", lambda x: x["receipts_broken"]),
                        ("больше 100 коммитов", lambda x: x["truncated_commits"])):
        numbers = pr_numbers(rows, fits)
        if numbers:
            parts.append(f"{label} {numbers}")
    if parts:
        print("неполные данные: " + "; ".join(parts))


def print_size_groups(rows: list[dict]) -> None:
    """Группировка по размеру PR: число PR, доля с 3+ возвратами, медиана времени кругов
    (только по PR, где время известно)."""
    print("размер PR        число  доля 3+ возвр.  медиана кругов, мин")
    for label, fits in SIZE_BUCKETS:
        bucket = [x for x in rows if fits(x["lines"])]
        share = f"{sum(x['returns'] >= 3 for x in bucket) / len(bucket):.2f}" if bucket else "-"
        loops = [x["loop_min"] for x in bucket if x["loop_min"] is not None]
        median = f"{round(st.median(loops), 1)}" if loops else "-"
        print(f"{label:15} {len(bucket):5}  {share:>12}  {median:>16}")


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(argv)
        owner, name = split_repo(args.repo)
        checked_state_name(args.state_name)
        if not 1 <= args.last <= 100:
            raise ReportError(f"--last: {args.last} вне 1–100")
        numbers = parse_prs(args.prs) if args.prs is not None else None
        prs = fetch_prs(owner, name, numbers, args.last)
        rows = build_rows(prs, args.state_name)
    except ReportError as exc:
        print(f"stage_report: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    else:
        print_summary(rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
