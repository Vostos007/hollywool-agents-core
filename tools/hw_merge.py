#!/usr/bin/env python3
"""hw-merge: машинное решение о слиянии PR — ревью Codex с квитанцией + CI итогового SHA.

  hw_merge.py --repo DIR --pr N [--apply] [--override "причина"] [--state DIR]

По умолчанию наблюдение (--observe): печатает «можно слить» или «нельзя: причины» и код 0/1,
ничего не сливает и ничего не пишет. --apply при положительном решении выполняет
`gh pr merge N --squash --match-head-commit <SHA>`.

  hw_merge.py --repo DIR --pr N --hold КОМАНДА...

Место в очереди на слияние: ждёт замок репозитория и держит его, пока работает КОМАНДА (обновить
ветку, дождаться CI, hw-merge --apply). Чужой --apply в это время отказывает; --apply того же PR
изнутри КОМАНДЫ проходит. Допуск к слиянию замок не меняет.

  hw_merge.py --repo DIR --pr N --finalize [--timeout-min 90] [--prepare COMMAND...]

Take the existing merge turn before optional caller-supplied preparation. The
command runs in DIR and must leave the intended PR revision checked out and
published. No implicit branch edits, pushes or overrides. Wait via hw-ci for
that SHA, require full CI, recheck current main and review, then apply once.
A stale base returns control to the caller. Use the installed trusted tool.

Exception to the default CI rules below: after approval, background_tests=true on
unchanged main policy makes BACKGROUND_JOBS advisory, including failures and missing runs.
For the supported Python matrices with mandatory security, defer only its
test jobs on ordinary paths classified by trusted main with no base drift.
All other checks and GitHub protections remain in force.

Правила (ci-flow: до включения лёгкой проверки — полный CI до слияния):
- CI: на head SHA нет FAILURE/PENDING/CANCELLED; обязательные имена из .github/merge-gate.toml
  (`required = [...]`) присутствуют и SUCCESS (SKIPPED обязательной — отказ: тестов не было),
  необязательные могут быть SKIPPED;
- ревью: квитанция hw-review для head SHA с ACCEPT/ПРИНЯТО (ВОЗВРАТ блокирует), либо квитанция для
  более раннего SHA R, если git merge-tree --write-tree R <второй родитель головы> даёт дерево,
  равное дереву головы (после ревью добавлено только механическое слияние main), либо — «Update
  branch», #866.5 — квитанция ACCEPT на предке R переносится на head, когда путь от head по первым
  родителям до R состоит только из механических слияний main: у каждого коммита два родителя,
  второй уже в origin/main, и дерево коммита равно дереву git merge-tree --write-tree его родителей
  (любая ручная правка, смена gitlink или режима файла это равенство ломает); CI проверяется на
  текущем head — как всегда;
- a receipt with a `reviewer` object (Claude Opus, ADR 0006) counts in every review rule above only
  when hw_review.receipt_problem and hw_review.receipt_evidence_problem find nothing in it: kind,
  vendor family and opus tier of the observed model, the three read-only tools under dontAsk and no
  tool use outside them, a uuid session, non-empty author families disjoint from the reviewer's, and
  the stream beside the receipt hashing to `stream_sha256` and passing `check_stream` again. A Codex
  journal still on disk must pass `check_journal` against this repository; a journal cleaned up after
  the review preserves genuine refusals and keeps historical validity for acceptance only when the
  receipt carries the recorded answer (which `receipt_problem` recomputes from answer evidence).
  Evidence is read only for receipts on the head or its ancestors, so an unrelated dead journal is
  never traversed. Every receipt, the Codex one
  included, counts only when `verdict` and `verdict_text` are a pair hw-review writes: accept
  only over an accepting word; a return keeps the reviewer's word verbatim, an accepting word
  overruled by a blocking finding included. A file that fails is reported in the decision
  («ревью, не засчитано: …») and counts neither for nor against the merge; a receipt without
  `reviewer` is the Codex receipt, accepted as before under that one check;
- --override: решение координатора после второго возврата — нужны минимум две квитанции ВОЗВРАТ
  на SHA этой ветки (origin/main..head); квитанция с причиной пишется только на пути --apply после
  окончательного решения, слияние разрешено и это видно в выводе. Override не прячет красный CI
  и не прячет отказ доверенной проверки закрытого манифеста.
- закрытый манифест (круг 2): если в текущем origin/main есть manifest.private.yaml, итоговое
  дерево слияния проверяется доверенным кодом .github/checks/manifest_sha.py из origin/main
  (HW_SPLIT_SIDE=private, python3 -I -S; код из head не исполняется). Записи path — только
  обычные файлы дерева. Перед --apply SHA base и head перечитываются: изменились — остановка;
  сверка base с сервером (ls-remote) — только на пути --apply с применимым закрытым
  манифестом: --observe и репо без закрытого манифеста на сервер не ходят (ревью круга 3, п. 2).
  Первое введение (в main файла ещё нет, в дереве слияния есть) — заметка, не блок. Граница
  доверия — этот хост-инструмент: CI события pull_request собирается из самого PR и границей
  не служит. Слияние в обход hw-merge (gh pr merge руками, веб-интерфейс) доверенную проверку
  не проходит; правила GitHub при этом не меняются.
- второй родитель головы-слияния засчитывается как main, только если он уже входит в origin/main.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_review  # noqa: E402

# The installer links bin/hw-merge to this release; hw-update archives install/ alongside tools/.
_io_spec = importlib.util.spec_from_file_location("hw_merge_manifest_io", Path(__file__).resolve().parent.parent / "install" / "manifest_io.py")
_io = importlib.util.module_from_spec(_io_spec)
_io_spec.loader.exec_module(_io)
parse_entries = _io.parse_entries
parse_manifest_pair = _io.parse_manifest_pair
ManifestRuleError = _io.ManifestRuleError

CI_WAITER = Path(__file__).resolve().with_name("hw_ci.py")
GATE_CONFIG = ".github/merge-gate.toml"
PR_VIEW_FIELDS = "headRefOid,baseRefName,statusCheckRollup,mergeStateStatus"
# Замки очереди: папка одна на пользователя хоста и не зависит от --state и HOME, иначе замков было бы два
QUEUE_DIR = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "state" / "hw-merge-queue"
TURN_ENV = "HW_MERGE_TURN"  # метка места: её получает КОМАНДА от --hold
TARGET_BRANCH = "main"  # перенос ревью сверяется с историей origin/main — другие цели не поддерживаются
OK, SKIPPED, PENDING, FAILURE = "ok", "skipped", "pending", "failure"
PRIVATE_NAME = "manifest.private.yaml"
# Доверенный код проверки закрытого манифеста: берётся только из origin/main (круг 2).
TRUSTED_CODE = (".github/checks/manifest_sha.py", "install/manifest_io.py")


class MergeError(Exception):
    pass


# --- CI --------------------------------------------------------------------------------------------

def load_required(repo: Path) -> list[str]:
    path = Path(repo) / GATE_CONFIG
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise MergeError(f"{GATE_CONFIG} не читается: {exc}") from exc
    required = data.get("required")
    if not isinstance(required, list) or not required or not all(isinstance(x, str) and x for x in required):
        raise MergeError(f"{GATE_CONFIG}: нужен непустой список required = [\"…\"]")
    return required


def check_state(row: dict) -> tuple[str | None, str, str]:
    """(имя, состояние, чем подтверждено) одной записи statusCheckRollup."""
    if row.get("__typename") == "StatusContext":
        state = str(row.get("state", "")).upper()
        verdict = {"SUCCESS": OK, "EXPECTED": PENDING, "PENDING": PENDING}.get(state, FAILURE)
        return row.get("context"), verdict, state
    status = str(row.get("status", "")).upper()
    conclusion = str(row.get("conclusion", "")).upper()
    if status != "COMPLETED":
        return row.get("name"), PENDING, status
    if conclusion == "SUCCESS":
        return row.get("name"), OK, conclusion
    if conclusion == "SKIPPED":
        return row.get("name"), SKIPPED, conclusion
    # NEUTRAL, CANCELLED, TIMED_OUT, ACTION_REQUIRED и неизвестное — не в списке допустимых исходов
    return row.get("name"), FAILURE, conclusion


def evaluate_ci(rollup: list, required: list[str]) -> "Part":
    """rollup нормализован: список (имя, состояние, подтверждение)."""
    reasons = []
    states: dict[str, str] = {}
    evidence: dict[str, str] = {}
    rank = {OK: 0, SKIPPED: 1, PENDING: 2, FAILURE: 3}
    for name, state, detail in rollup:
        if not name:
            reasons.append("проверка без имени в statusCheckRollup")
            continue
        # одно имя дважды (повтор) — худшее состояние
        if name not in states or rank[state] > rank[states[name]]:
            states[name] = state
        evidence[name] = detail
    for name, state in sorted(states.items()):
        if state == PENDING:
            reasons.append(f"CI {name}: PENDING ({evidence[name]}; не завершена)")
        elif state == FAILURE:
            reasons.append(f"CI {name}: FAILURE ({evidence[name]})")
    for name in required:
        if name not in states:
            reasons.append(f"CI {name}: обязательной проверки нет в rollup")
        elif states[name] == SKIPPED:
            # пропущенная обязательная проверка — тестов не было (форк, ветка hh/*): не допуск
            reasons.append(f"CI {name}: SKIPPED — обязательная проверка не выполнялась")
    return Part(not reasons, reasons, states=states)


@dataclass
class Part:
    ok: bool
    reasons: list[str]
    basis: dict | None = None
    base: str | None = None  # с чем сравнивалось дерево после механического слияния main
    states: dict = field(default_factory=dict)
    reviewer: str | None = None  # kind of the receipt that decided (claude-opus); None for a Codex receipt


# --- ревью -----------------------------------------------------------------------------------------

def list_receipts(state_dir: Path, repo: Path, head: str | None = None, *,
                  expected: dict | None = None) -> tuple[list[dict], list[str]]:
    """(Действительные квитанции, заметки о файлах, которые не засчитаны). Квитанция с объектом
    reviewer (Claude Opus, ADR 0006) считается только без замечаний hw_review.receipt_problem:
    подделанный или неполный файл не открывает и не держит ворота, решение его называет.
    Квитанция Codex — как прежде, с той же проверкой пары verdict/verdict_text (review712).
    Durable evidence (the stream beside a Claude receipt, the journal of a Codex one) is read
    only for receipts that can affect this head — the head itself or one of its ancestors; a
    dead journal of an unrelated SHA is never traversed merely to decide a head (review712-r2)."""
    folder = hw_review.receipt_path(state_dir, repo, "x").parent
    result, notes = [], []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        if path.name.endswith(".override.json"):
            continue
        receipt = hw_review.load_receipt(path)
        if not receipt or receipt.get("sha") != path.stem:
            continue
        problem = hw_review.receipt_problem(receipt)
        if problem:
            notes.append(f"квитанция {path.name}: {problem}")
            continue
        if head is not None and receipt["sha"] != head and not _is_ancestor(repo, receipt["sha"], head):
            continue  # no decision path can use evidence outside this branch
        problem = hw_review.receipt_evidence_problem(receipt, state_dir=state_dir, repo=repo)
        if problem:
            notes.append(f"квитанция {path.name}: {problem}")
            continue
        if expected is not None:
            context = receipt.get("review_context")
            if not isinstance(context, dict) or any(
                not set(expected[field]).issubset(context[field])
                for field in ("author_jobs", "author_families", "risks")
            ):
                notes.append(f"квитанция {path.name}: не подтверждены указанные авторы и риск")
                continue
        result.append(receipt)
    return result, notes


def _reviewer_of(receipt: dict) -> str | None:
    reviewer = receipt.get("reviewer")
    return reviewer.get("kind") if isinstance(reviewer, dict) else ("codex" if receipt.get("codex_exec") else None)


def _git_argv(*args: str) -> list[str]:
    """Argv of every git call hw-merge makes, protected against external helpers and against
    replace refs that would make the compared objects differ from the pinned ones."""
    return ["git", "-c", "core.fsmonitor=false", "--no-replace-objects", *args]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(_git_argv(*args), cwd=repo, capture_output=True, text=True)
    if proc.returncode != 0:
        raise MergeError(f"git {' '.join(args)}: {proc.stderr.strip()[:200]}")
    return proc.stdout.strip()


def _try_git(repo: Path, *args: str) -> str | None:
    try:
        return _git(repo, *args)
    except MergeError:
        return None


def _is_ancestor(repo: Path, sha: str, head: str) -> bool:
    """Whether `sha` can affect a decision about `head`. A git error counts as "no": the gate
    then sees no receipt and blocks, which is fail closed."""
    return _try_git(repo, "merge-base", "--is-ancestor", sha, head) is not None


def _ls_tree(repo: Path, ref: str) -> dict[str, tuple[str, str, str]]:
    """{path: (mode, тип, sha)} рекурсивного ls-tree по точному объекту. -z: имена целиком,
    без квотинга; без strip() stdout, чтобы не портить имена с краевыми пробелами."""
    proc = subprocess.run(_git_argv("ls-tree", "-r", "-z", ref), cwd=repo, capture_output=True)
    if proc.returncode != 0:
        raise MergeError(f"git ls-tree {ref[:12]}: {proc.stderr.decode(errors='replace').strip()[:200]}")
    out: dict[str, tuple[str, str, str]] = {}
    for record in proc.stdout.decode("utf-8", errors="surrogateescape").split("\0"):
        if not record:
            continue
        meta, _, path = record.partition("\t")
        mode, otype, sha = meta.split(" ")
        out[path] = (mode, otype, sha)
    return out


def _blob(repo: Path, sha: str) -> bytes:
    """Байты объекта по точному sha (не git archive: тот учитывает export-ignore и
    export-subst из head и тем прячет файлы от проверки)."""
    proc = subprocess.run(_git_argv("cat-file", "blob", sha), cwd=repo, capture_output=True)
    if proc.returncode != 0:
        raise MergeError(f"git cat-file blob {sha[:12]}: {proc.stderr.decode(errors='replace').strip()[:200]}")
    return proc.stdout


def check_private_manifest(repo: Path, head: str) -> tuple[bool, list[str], list[str], str | None]:
    """Доверенная проверка закрытого манифеста итогового дерева слияния (круг 2): граница
    доверия — hw-merge на хосте, не CI (workflow события pull_request берётся из самого PR,
    PR может убрать шаг, оставив имя job для защиты ветки).

    (ok, причины отказа, заметки, SHA origin/main на момент проверки). Применимость — по
    актуальному origin/main, не по merge-base: есть там manifest.private.yaml — проверка
    обязательна, старая ветка с чистым merge-base защиту не обходит. Проверяется дерево
    `git merge-tree --write-tree origin/main head` (конфликт — отказ); файлы собираются по
    точным blob (ls-tree/cat-file). Записи манифестов разбираются общими правилами
    install/manifest_io.py (parse_manifest_pair), как у гейта и хука: неканоничный path,
    пустой закрытый манифест, кавычки, место записи manifest-io — отказ (ревью круга 3 #902);
    применимость решается до разбора — чужой репо с иной схемой manifest.yaml и без закрытого
    файла слияние не отказывает (ревью круга 3, п. 6). Код проверки (.github/checks/manifest_sha.py и его общий
    модуль) берётся из origin/main и перезаписывается в собранном дереве — код из head не
    исполняется никогда; запуск `python3 -I -S` с HW_SPLIT_SIDE=private и PYTHONPATH только
    на копию кода main. Первое введение (в main закрытого файла ещё нет, в дереве слияния
    есть) проверяется тем же кодом main: если тот закрытого файла ещё не знает, отказа не
    будет — заметка, не блок."""
    main_sha = _main_sha(repo)
    if not main_sha:
        return False, ["нет origin/main (git fetch?)"], [], None
    try:
        main_files = _ls_tree(repo, main_sha)
        merged = _merge_tree(repo, main_sha, head)
        if merged is None:
            return False, ["слияние с origin/main конфликтует (merge-tree)"], [], main_sha
        tree = merged.split()[0]
        files = _ls_tree(repo, tree)
        marker = subprocess.run(_git_argv("ls-tree", "-z", tree, "--", "PUBLIC_SNAPSHOT"),
                                cwd=repo, capture_output=True)
        if marker.returncode:
            raise MergeError("git ls-tree PUBLIC_SNAPSHOT: ошибка чтения дерева")
    except MergeError as exc:
        return False, [str(exc)], [], main_sha
    main_has, tree_has = PRIVATE_NAME in main_files, PRIVATE_NAME in files
    if not main_has and not tree_has:
        # закрытого манифеста нет нигде — проверка неприменима; отказ до какого-либо разбора:
        # чужой репо с иной схемой manifest.yaml слияние не отказывает (ревью круга 3, п. 6)
        return True, [], [], None
    notes: list[str] = []
    if marker.stdout:
        # любой тип (файл, симлинк, gitlink, каталог): в закрытом дереве маркера быть не может
        return False, ["маркер открытой копии в закрытом дереве слияния (PUBLIC_SNAPSHOT)"], notes, main_sha
    if "manifest.yaml" not in files:
        return False, ["в дереве слияния нет manifest.yaml"], notes, main_sha
    if main_has and not tree_has:
        return False, [f"{PRIVATE_NAME} удалён из дерева слияния"], notes, main_sha
    try:
        parsed_sets = []
        for tree_files in (main_files, files):
            texts_by_file: dict[str, str] = {}
            for label in ("manifest.yaml", PRIVATE_NAME):
                if label in tree_files:
                    mode, kind, sha = tree_files[label]
                    if mode not in ("100644", "100755") or kind != "blob":
                        raise MergeError(f"{label} в дереве слияния не обычный файл (mode {mode})")
                    texts_by_file[label] = _blob(repo, sha).decode("utf-8")
            parsed_sets.append(parse_manifest_pair(
                texts_by_file.get("manifest.yaml", ""), texts_by_file.get(PRIVATE_NAME)))
        main_parsed, parsed = parsed_sets
    except (MergeError, ManifestRuleError, UnicodeError) as exc:
        return False, [f"manifest: {exc}"], [], main_sha
    try:
        texts = {"manifest.yaml": _blob(repo, files["manifest.yaml"][2]).decode("utf-8", errors="replace")}
        if tree_has:
            texts[PRIVATE_NAME] = _blob(repo, files[PRIVATE_NAME][2]).decode("utf-8", errors="replace")
    except (MergeError, UnicodeError) as exc:
        return False, [f"manifest: {exc}"], notes, main_sha
    if main_has:
        # закрытая запись main не может исчезнуть из закрытого манифеста: иначе PR снял бы
        # сверку закрытого файла, просто стерев запись (ревью Codex #902, п. 1)
        old = main_parsed[PRIVATE_NAME]
        new = parsed.get(PRIVATE_NAME, [])
        kept = {(e['name'], e.get('path')) for e in new}
        lost = sorted(f"{e['name']} ({e['path']})" if 'path' in e else e['name']
                      for e in old if (e['name'], e.get('path')) not in kept)
        if lost:
            return False, [f"из {PRIVATE_NAME} пропали записи main: {', '.join(lost)}"], notes, main_sha
    needed: dict[str, str] = {}
    problems: list[str] = []
    for label, entries in parsed.items():
        for entry in entries:
            name, path = entry['name'], entry.get('path', '')
            mode, kind, sha = files.get(path, ("", "", ""))
            if mode in ("100644", "100755") and kind == "blob":
                actual = hashlib.sha256(_blob(repo, sha)).hexdigest()
                if entry.get("sha256") != actual:
                    problems.append(f"{name}: SHA не совпадает с {path} ({label})")
            needed.setdefault(path, name)
    hook_paths = sorted(p for p in files if p.startswith("hooks/") and p.endswith(".py"))
    for path, name in needed.items():
        mode, otype, _ = files.get(path, ("", "", ""))
        if not mode:
            problems.append(f"{name}: path {path}: файла нет в дереве слияния")
        elif mode == "120000":
            problems.append(f"{name}: path {path}: симлинк в дереве слияния, а не обычный файл")
        elif otype == "commit":
            problems.append(f"{name}: path {path}: подмодуль в дереве слияния")
        elif mode not in ("100644", "100755") or otype != "blob":
            problems.append(f"{name}: path {path}: не обычный файл в дереве слияния (mode {mode} {otype})")
    if problems:
        return False, [f"закрытый манифест не прошёл проверку доверенным кодом main: {problems[0]}"], notes, main_sha
    gate_rel, io_rel = TRUSTED_CODE
    if gate_rel not in main_files or main_files[gate_rel][1] != "blob":
        return False, [f"в origin/main нет {gate_rel} — доверенный код недоступен"], notes, main_sha
    gate_src = _blob(repo, main_files[gate_rel][2]).decode("utf-8", errors="replace")
    if 'Path("install")' in gate_src or "Path('install')" in gate_src:
        # гейт строит путь импорта от рабочего каталога, а рабочий каталог здесь - дерево PR:
        # такой гейт исполнил бы модуль из head, поэтому он не запускается вовсе
        return False, [f"{gate_rel} в main импортирует из рабочего каталога — запуск небезопасен"], notes, main_sha
    if io_rel not in main_files and "manifest_io" in gate_src:
        # гейт main импортирует модуль, которого в main нет: иначе исполнился бы модуль из head
        return False, [f"{gate_rel} в main импортирует {io_rel}, которого нет в main — доверенный код недоступен"], notes, main_sha
    tmp = Path(tempfile.mkdtemp(prefix="hw-merge-manifest-"))  # $TMPDIR
    try:
        tree_dir, code_dir = tmp / "tree", tmp / "code"
        # дерево собирается из дерева слияния как есть (в том числе install/manifest_io.py из
        # head, если он записан в манифесте: его SHA сверяется); исполняется только code_dir
        sources = dict(files)
        wanted = set(texts) | set(needed) | set(hook_paths)
        for rel in sorted(wanted):
            mode, otype, sha = sources.get(rel, ("", "", ""))
            if otype != "blob":
                continue
            dest = tree_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(_blob(repo, sha))
        for rel in TRUSTED_CODE:
            if rel in main_files and main_files[rel][1] == "blob":
                dest = code_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(_blob(repo, main_files[rel][2]))
        env = os.environ.copy()
        env["HW_SPLIT_SIDE"] = "private"
        # гейт исполняется из code_dir (только код main) и импортирует свой модуль рядом с собой;
        # рабочий каталог - собранное дерево, его файлы в путь импорта не попадают
        proc = subprocess.run([sys.executable, "-I", "-S", str(code_dir / gate_rel)], cwd=tree_dir, env=env,
                              capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            lines = (proc.stdout or "").strip().splitlines() or (proc.stderr or "").strip().splitlines()
            first = lines[0].strip() if lines else f"проверка завершилась с кодом {proc.returncode}"
            return False, [f"закрытый манифест не прошёл проверку доверенным кодом main: {first}"], notes, main_sha
    except (MergeError, OSError, subprocess.TimeoutExpired) as exc:
        return False, [f"закрытый манифест не прошёл проверку доверенным кодом main: {exc}"], notes, main_sha
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if not main_has and tree_has:
        notes.append("первое введение manifest.private.yaml: доверенная проверка кодом main не знает закрытого файла")
    return True, [], notes, main_sha


def _merge_driver_env(repo: Path) -> tuple[dict | None, str | None]:
    """Environment that disables every configured external merge driver for `merge-tree`.
    `git merge-tree` honours `.gitattributes` merge drivers and would run them while checking
    receipt equivalence (review712-r2). Driver names are read with `--name-only` (no values are
    ever printed) and each is overridden through GIT_CONFIG_* entries, which avoids parsing a
    subsection name into a `-c key=value` argument. A config read error is a refusal, not an
    empty list of drivers."""
    proc = subprocess.run(_git_argv("config", "--name-only", "--get-regexp", r"^merge\..*\.driver$"),
                          cwd=repo, capture_output=True, text=True)
    if proc.returncode == 1 and not proc.stdout.strip():
        return None, None  # no merge driver configured
    if proc.returncode != 0:
        return None, "git config не читается: внешние merge-драйверы не проверены"
    names = sorted({line.strip() for line in proc.stdout.splitlines() if line.strip()})
    env = os.environ.copy()
    try:
        base = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    except ValueError:
        return None, "GIT_CONFIG_COUNT не число: конфигурацию git нельзя переопределить безопасно"
    for index, name in enumerate(names):
        env[f"GIT_CONFIG_KEY_{base + index}"] = name
        env[f"GIT_CONFIG_VALUE_{base + index}"] = "false"
    if names:
        env["GIT_CONFIG_COUNT"] = str(base + len(names))
    return env, None


def _merge_tree(repo: Path, reviewed: str, base: str) -> str | None:
    """Tree of the mechanical merge, or None. No external merge driver runs: every configured
    one is overridden to a failing shell builtin, which turns a path it would have merged into a
    conflict instead of executing the command; renormalization (and its clean filters) is off,
    and replace refs are ignored so the pinned objects are the ones compared."""
    env, problem = _merge_driver_env(repo)
    if problem:
        return None
    argv = _git_argv("-c", "merge.renormalize=false", "merge-tree", "--write-tree", reviewed, base)
    proc = subprocess.run(argv, cwd=repo, capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


_CARRY_MAX_MERGES = 50  # длиннее цепочка «Update branch» — не переносим, нужен новый ревью
# Полное имя: короткое «origin/main» git разрешает сначала как тег refs/tags/origin/main, и такой
# тег на непросмотренный коммит открыл бы ворота (Codex, круг 2 на #870).
MAIN_REF = "refs/remotes/origin/main"


def _remote_main_sha(repo: Path) -> str | None:
    """SHA ветки main на сервере (git ls-remote), None при ошибке: отказ, не догадка."""
    out = _try_git(repo, "ls-remote", "origin", "refs/heads/" + TARGET_BRANCH)
    sha = out.split()[0] if out and out.split() else ""
    return sha if hw_review.FULL_SHA_RE.fullmatch(sha) else None


def _main_sha(repo: Path) -> str | None:
    """SHA ровно refs/remotes/origin/main или None. show-ref --verify требует точного полного
    имени: rev-parse при отсутствии ветки нашёл бы тег refs/tags/refs/remotes/origin/main
    (Codex, круг 3 на #870)."""
    out = _try_git(repo, "show-ref", "--verify", "--hash", MAIN_REF)
    return out.strip() if out else None


def _private_manifest_applies(repo: Path, head: str, main_sha: str) -> bool:
    """Грубая локальная оценка применимости доверенной проверки: есть ли manifest.private.yaml
    в дереве origin/main или в дереве head. Точную применимость (дерево слияния, тип файла)
    решает check_private_manifest; эта оценка нужна, чтобы --apply не ходил на сервер там,
    где проверка заведомо неприменима (ревью круга 3 #902, п. 2)."""
    for rev in (main_sha, head):
        proc = subprocess.run(_git_argv("cat-file", "-e", f"{rev}:{PRIVATE_NAME}"),
                              cwd=repo, capture_output=True)
        if proc.returncode == 0:
            return True
    return False


def _mechanical_main_merges(repo: Path, reviewed: str, head: str) -> bool:
    """От `head` по первым родителям до `reviewed` — только механические слияния main (#866.5):
    у каждого коммита ровно два родителя, второй уже в origin/main, а дерево коммита в точности
    равно дереву `git merge-tree --write-tree` его родителей (без конфликтов, без внешних
    драйверов). Сравнение деревьев видит любую ручную правку: другую функцию, отступ, смену
    gitlink подмодуля, режим файла. Ошибка git — «нет», ворота закрываются."""
    main = _main_sha(repo)
    if not main:
        return False
    current = head
    for _ in range(_CARRY_MAX_MERGES + 1):  # +1: проверка current == reviewed после последнего слияния
        if current == reviewed:
            return True
        parents = _try_git(repo, "rev-list", "--parents", "-n1", current)
        if not parents or len(parents.split()) != 3:  # ровно два родителя — merge-коммит
            return False
        _, first, second = parents.split()
        if not _is_ancestor(repo, second, main):
            return False  # влита не main
        tree = _try_git(repo, "rev-parse", f"{current}^{{tree}}")
        merged = _merge_tree(repo, first, second)
        if tree is None or merged is None or merged.split()[0] != tree:
            return False  # в слиянии есть правка сверх механической
        current = first
    return False


def _carried_review(repo: Path, head: str, receipts: list[dict]) -> Part | None:
    """Перенос квитанции ACCEPT через «Update branch» (#866.5): квитанции на head нет, а путь от
    head по первым родителям до ревьюированного R состоит только из механических слияний main
    (см. _mechanical_main_merges). Квитанции уже проверены list_receipts (семья ревьюера, авторы,
    риск, evidence). Любое невыполненное условие — квитанции нет, поведение как раньше."""
    for receipt in receipts:
        reviewed = receipt["sha"]
        if reviewed == head or receipt.get("verdict") != "accept":
            continue
        if (receipt.get("review_context") or {}).get("owner_exception"):
            continue  # решение владельца — на один точный SHA, на слияние с main не переносится (ADR 0003)
        if not _mechanical_main_merges(repo, reviewed, head):
            continue
        return Part(True, [], basis={"kind": "main-merges", "sha": reviewed},
                    reviewer=_reviewer_of(receipt))
    return None


def merge_base_for_head(repo: Path, head: str) -> tuple[str | None, str | None]:
    """(база, причина отказа). База — второй родитель головы-слияния, иначе текущий origin/main.
    Второй родитель годится только если он уже в origin/main: иначе через --no-ff можно влить
    боковую ветку от ревьюированного коммита с непроверенной правкой."""
    main = _main_sha(repo)
    if not main:
        return None, "нет origin/main (git fetch?)"
    parents = _try_git(repo, "rev-list", "--parents", "-n1", head)
    if parents and len(parents.split()) >= 3:
        if len(parents.split()) > 3:
            return None, "голова — слияние больше двух родителей"
        second = parents.split()[2]
        if _try_git(repo, "merge-base", "--is-ancestor", second, main) is None:
            return None, f"второй родитель головы {second} не входит в origin/main (влита не main; или нужен git fetch)"
        return second, None
    return main, None


def evaluate_review(repo: Path, head: str, receipts: list[dict]) -> Part:
    for receipt in receipts:
        if receipt["sha"] == head and receipt.get("verdict") == "return":
            return Part(False, [f"ревью {head}: ВОЗВРАТ блокирует слияние"], reviewer=_reviewer_of(receipt))
    for receipt in receipts:
        if receipt["sha"] == head and receipt.get("verdict") == "accept":
            return Part(True, [], basis={"kind": "head", "sha": head}, reviewer=_reviewer_of(receipt))
    reasons = [f"нет квитанции ревью с ACCEPT/ПРИНЯТО для head {head}"]
    compared = 0
    base, why = merge_base_for_head(repo, head)
    head_tree = _try_git(repo, "rev-parse", f"{head}^{{tree}}")
    if base is None or head_tree is None:
        reasons.append(f"не выбрана база для merge-tree: {why or 'нет дерева головы'}")
        return Part(False, reasons)
    for receipt in receipts:
        reviewed = receipt["sha"]
        if reviewed == head or receipt.get("verdict") != "accept" or "review_context" in receipt:
            continue  # квитанции Wave C переносит только _carried_review ниже; merge-tree — как раньше
        if _try_git(repo, "merge-base", "--is-ancestor", reviewed, head) is None:
            continue  # ревью не этой ветки
        compared += 1
        merged = _merge_tree(repo, reviewed, base)
        if merged is None or merged.split()[0] != head_tree:
            continue
        return Part(True, [], basis={"kind": "merge-tree", "sha": reviewed}, base=base,
                    reviewer=_reviewer_of(receipt))
    carried = _carried_review(repo, head, receipts)
    if carried is not None:
        return carried
    if compared:
        reasons.append("голова отличается от дерева механического слияния main после ревью (ручная правка)")
    return Part(False, reasons)


def count_returns(repo: Path, head: str, receipts: list[dict]) -> int:
    """Сколько разных SHA этой ветки (строго origin/main..head) получили ВОЗВРАТ. ВОЗВРАТ в
    истории origin/main — база, голова родительской ветки в стопке, первый родитель
    головы-слияния, уже влитый в main, — не считается (review184; находка Codex на #647)."""
    base, _ = merge_base_for_head(repo, head)
    if base is None:
        return 0  # база недопустима (второй родитель вне origin/main и т. п.) — override нет
    main = _main_sha(repo)
    if not main:
        return 0  # ветку выделить нельзя — override не разрешается
    listed = _try_git(repo, "rev-list", f"{main}..{head}")
    if listed is None:
        return 0
    branch = set(listed.split())
    shas = {r["sha"] for r in receipts if r.get("verdict") == "return"}
    return sum(1 for sha in shas if sha == head or sha in branch)


# --- override --------------------------------------------------------------------------------------

def override_path(state_dir: Path, repo: Path, head: str) -> Path:
    return hw_review.receipt_path(state_dir, repo, head).with_name(f"{head}.override.json")


def write_override(state_dir: Path, repo: Path, head: str, pr: int, reason: str) -> dict:
    data = {
        "schema": hw_review.SCHEMA,
        "kind": "override",
        "sha": head,
        "pr": pr,
        "reason": reason,
        "reviewed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    hw_review.write_receipt(override_path(state_dir, repo, head), data)
    return data


# --- решение ---------------------------------------------------------------------------------------

@dataclass
class Decision:
    head: str
    ci: Part
    review: Part
    overrides: list[str]
    merge_state: str
    reasons: list[str] = field(default_factory=list)
    override_reason: str | None = None  # квитанцию обхода пишет только путь --apply
    notes: list[str] = field(default_factory=list)  # файлы квитанций, которые не засчитаны
    manifest_notes: list[str] = field(default_factory=list)  # заметки доверенной проверки манифеста
    background: bool = False
    deferred: set[str] = field(default_factory=set)
    manifest_base: str | None = None  # SHA origin/main на момент доверенной проверки (для --apply)

    @property
    def allowed(self) -> bool:
        return not self.reasons


BACKGROUND_JOBS = {"tests", "tested-receipt", "check", "public-ci", "wait-preview"}


MATRIX_TESTS = frozenset({"test (3.12)", "test (3.13)"})
MATRIX_POLICIES = (MATRIX_TESTS | {"security"}, frozenset({"test (3.13)", "security"}))


def _ordinary_matrix_change(repo: Path, base: str, head: str) -> bool:
    """Only trusted, unmodified class lists may defer matrix tests."""
    if not _is_ancestor(repo, base, head):
        return False
    # Read the classifier from the installed tool, never from the candidate.
    source = Path(__file__).resolve().parents[1] / "orchestration" / "ci_decision.py"
    spec = importlib.util.spec_from_file_location("hw_merge_ci_decision", source)
    try:
        classifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(classifier)
        rules = classifier.parse_classes(_try_git(repo, "show", f"{base}:ci_classes.txt"))
        if not rules or not rules["risky"]:
            return False
        proc = subprocess.run(_git_argv("diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                                        "--ignore-submodules=none", "--name-only", "-z", base, head, "--"),
                              cwd=repo, capture_output=True)
        if proc.returncode or not proc.stdout.endswith(b"\0"):
            return False
        files = proc.stdout[:-1].decode("utf-8").split("\0")
        return all(path != "ci_classes.txt" and not path.startswith(".github/")
                   and classifier._path_class(path, rules) == "ordinary" for path in files)
    except (OSError, ValueError, ImportError):
        return False


def background_tests(repo: Path, base: str | None, head: str) -> bool:
    """Only the integration branch can enable asynchronous test results."""
    if not base:
        return False
    raw = _try_git(repo, "show", f"{base}:{GATE_CONFIG}")
    try:
        config = tomllib.loads(raw or "")
        required = config.get("required")
        return (config.get("background_tests") is True and isinstance(required, list)
                and raw == _try_git(repo, "show", f"{head}:{GATE_CONFIG}")
                and required == load_required(repo)
                and ("guards" in required or (set(required) in MATRIX_POLICIES
                                              and _ordinary_matrix_change(repo, base, head))))
    except (tomllib.TOMLDecodeError, MergeError):
        return False


def background_jobs(required: list[str]) -> set[str]:
    """Preview preparation is advisory only with a separate mandatory export guard."""
    if set(required) in MATRIX_POLICIES:
        return set(required) & MATRIX_TESTS
    if "export-guard" in required and "push-preview" not in required:
        return BACKGROUND_JOBS | {"push-preview"}
    return BACKGROUND_JOBS


def blocking_ci(rows: list, required: list[str], background: bool) -> Part:
    deferred = background_jobs(required) if background else set()
    return evaluate_ci([row for row in rows if row[0] not in deferred],
                       [name for name in required if name not in deferred])


def decide(repo: Path, pr: int, *, state_dir: Path, rollup: list, head: str, merge_state: str,
           override: str | None = None, expected: dict | None = None, apply: bool = False,
           full_ci: bool = False) -> Decision:
    """Решение по данным gh pr view (rollup сырой либо уже пропущенный через check_state) и квитанциям; git — чтение."""
    if not isinstance(head, str) or not hw_review.FULL_SHA_RE.fullmatch(head):
        raise MergeError("PR head не полный SHA")
    if _try_git(repo, "cat-file", "-t", head) != "commit":
        raise MergeError("PR head отсутствует в проверяемом репозитории")
    receipts, notes = list_receipts(state_dir, repo, head, expected=expected)
    review = evaluate_review(repo, head, receipts)
    local_base = _main_sha(repo)
    background = not full_ci and review.ok and background_tests(repo, local_base, head)
    required = []
    rows = [row if isinstance(row, tuple) else check_state(row) for row in rollup]
    try:
        required = load_required(repo)
        ci = evaluate_ci(rows, required)
        reasons = blocking_ci(rows, required, background).reasons
    except MergeError as exc:
        ci = Part(False, [str(exc)], states={})
        reasons = list(ci.reasons)
    reasons += review.reasons
    overrides = []
    override_reason = None
    if override and override.strip() and not review.ok:
        # решение координатора после второго возврата (решение владельца 27.11): нужны минимум две
        # квитанции ВОЗВРАТ на этой ветке (origin/main..head); красный CI override не прячет.
        # Квитанция обхода пишется не здесь, а на пути --apply после окончательного решения
        # (review184: --observe ничего не пишет)
        returns = count_returns(repo, head, receipts)
        if returns < 2:
            reasons.append(f"override только после второго ВОЗВРАТ: на ветке квитанций ВОЗВРАТ {returns}")
        elif ci.ok:
            override_reason = override.strip()
            overrides.append(f"{override_reason} (ВОЗВРАТ на ветке: {returns})")
            reasons = list(ci.reasons)
    m_reasons, m_notes = [], []
    checked_base = None
    if apply and local_base and _private_manifest_applies(repo, head, local_base):
        # сверка с сервером нужна только там, где без неё возможен вред — решение о слиянии
        # (--apply) с применимым закрытым манифестом; --observe и репо без закрытого
        # манифеста на сервер не ходят (ревью круга 3 #902, п. 2; ls-remote в decide попал
        # безусловно в prev-rev, добавлен был ранее для base перед --apply)
        remote_base = _remote_main_sha(repo)
        if not remote_base or remote_base != local_base:
            m_reasons.append("локальный origin/main не совпадает с сервером: git fetch origin")
        else:
            _ok, m_reasons, m_notes, checked_base = check_private_manifest(repo, head)
            if _main_sha(repo) != local_base or (checked_base is not None and checked_base != remote_base):
                m_reasons.append("локальный origin/main не совпадает с сервером: git fetch origin")
    else:
        _ok, m_reasons, m_notes, checked_base = check_private_manifest(repo, head)
    if merge_state == "BEHIND":
        reasons.append("BEHIND: refresh the PR against main inside the merge queue")
    reasons += m_reasons  # после override-блока: обход не прячет отказ доверенной проверки
    if background and apply and not checked_base:
        if _remote_main_sha(repo) != local_base:
            reasons.append("background tests require current origin/main")
        checked_base = local_base
    return Decision(head, ci, review, overrides, merge_state, reasons, override_reason, notes,
                    manifest_notes=m_notes, manifest_base=checked_base, background=background,
                    deferred=background_jobs(required) if background else set())


def _gh(repo: Path, *args: str, **kwargs):
    env = os.environ.copy()
    env.pop("GH_REPO", None)  # gh must select the remote from --repo's checkout, not from caller state
    return subprocess.run(["gh", *args], cwd=repo, env=env, **kwargs)


def gh_pr_view(repo: Path, pr: int) -> tuple[str, str, list, str]:
    proc = _gh(repo, "pr", "view", str(pr), "--json", PR_VIEW_FIELDS, capture_output=True, text=True)
    if proc.returncode != 0:
        raise MergeError(f"gh pr view: {proc.stderr.strip()[:200]}")
    try:
        data = json.loads(proc.stdout)
        head, rollup = data["headRefOid"], data["statusCheckRollup"]
        if not isinstance(head, str) or not hw_review.FULL_SHA_RE.fullmatch(head) or not isinstance(rollup, list):
            raise ValueError("invalid PR head or CI rollup")
        return (head, str(data["baseRefName"]), rollup, str(data.get("mergeStateStatus", "")))
    except (ValueError, KeyError, TypeError) as exc:
        raise MergeError(f"gh pr view: неожиданный JSON ({exc})") from exc


# --- очередь на слияние -----------------------------------------------------------------------------

def queue_lock_path(repo: Path) -> Path:
    """Один замок на «владелец/репозиторий» из origin, как бы адрес ни был записан."""
    url = (_try_git(repo, "remote", "get-url", "origin") or "").strip().lower().rstrip("/")
    parts = [part for part in re.split(r"[/:]", url.removesuffix(".git")) if part]
    key = "/".join(parts[-2:]) or hw_review.repo_name(repo)
    return QUEUE_DIR / (hashlib.sha256(key.encode("utf-8")).hexdigest()[:16] + ".lock")


def _open_lock(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return open(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+", encoding="utf-8", errors="replace")


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise MergeError("finalization timed out")
    return left


def _wait_lock(lock, deadline: float | None):
    if deadline is None:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            time.sleep(min(1, _remaining(deadline)))


@contextmanager
def applying(repo: Path, *, deadline: float | None = None):
    """Второй замок — само слияние. Берётся всегда после места; его наследует gh pr merge, поэтому
    он занят, пока слияние идёт, даже если hw-merge убит. Новый держатель места его дожидается."""
    with _open_lock(queue_lock_path(repo).with_suffix(".apply")) as lock:
        _wait_lock(lock, deadline)
        yield lock.fileno()


def _holder(lock) -> dict | None:
    """Кто записан в файле места; None — ещё никто или запись негодна."""
    try:
        lock.seek(0)
        row = json.load(lock)
        return row if row["turn"] and {"pr", "at", "pid"} <= row.keys() else None
    except (ValueError, KeyError, TypeError):
        return None


def still_ours(repo: Path, turn: str) -> bool:
    """Место не перешло другому, пока ждали замок слияния (держателя --hold могли убить)."""
    with _open_lock(queue_lock_path(repo)) as lock:
        return (_holder(lock) or {}).get("turn") == turn


@contextmanager
def merge_turn(repo: Path, pr: int, *, wait: bool, deadline: float | None = None):
    """Место в очереди: flock, который ядро снимает со смертью процесса; дочерние его не наследуют.
    Отдаёт метку места; None — занято другим (только при wait=False)."""
    with _open_lock(queue_lock_path(repo)) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = _holder(lock)
            who = f"PR {holder['pr']} с {holder['at']}, процесс {holder['pid']}" if holder else "другой PR"
            if not wait:
                if holder and (holder["turn"], holder["pr"]) == (os.environ.get(TURN_ENV), pr):
                    yield holder["turn"]  # мы внутри --hold этого же PR
                    return
                print(f"нельзя: очередь на слияние держит {who}; встать в очередь: hw-merge --repo . --pr {pr} --hold КОМАНДА")
                yield None
                return
            print(f"жду очередь на слияние: держит {who}", flush=True)
            _wait_lock(lock, deadline)
        turn = uuid.uuid4().hex
        lock.seek(0)
        lock.truncate()
        json.dump({"pr": pr, "at": datetime.now().strftime("%H:%M"), "pid": os.getpid(), "turn": turn}, lock)
        lock.flush()
        yield turn


def hold(repo: Path, pr: int, command: list[str]) -> int:
    with merge_turn(repo, pr, wait=True) as turn:
        with applying(repo):
            pass  # чужое слияние, начатое до нас, закончилось
        print(f"очередь на слияние: место занял PR {pr}", flush=True)
        code = subprocess.run(command, env={**os.environ, TURN_ENV: turn}).returncode
    return code if code >= 0 else 128 - code  # убита сигналом — код как у shell


def _final_candidate(repo: Path) -> tuple[str, str]:
    head = _git(repo, "rev-parse", "--verify", "HEAD")
    base = _main_sha(repo)
    if not base or base != _remote_main_sha(repo) or not _is_ancestor(repo, base, head):
        raise MergeError("refresh the checkout and PR against the latest origin/main")
    # Never accept a local edit to the list of required checks.
    policy = _blob(repo, f"{base}:{GATE_CONFIG}")
    path = repo / GATE_CONFIG
    if (path.resolve() != path or not path.is_file() or policy != _blob(repo, f"{head}:{GATE_CONFIG}")
            or policy != path.read_bytes()):
        raise MergeError("finalization requires the unchanged trusted merge policy")
    return head, base


def finalize(args) -> int:
    deadline = time.monotonic() + 60 * (args.timeout_min or 90)
    env = os.environ.copy()
    env.pop("GH_REPO", None)
    env.pop(TURN_ENV, None)
    with merge_turn(args.repo, args.pr, wait=True, deadline=deadline) as turn:
        with applying(args.repo, deadline=deadline) as merging:
            print(f"Finalizing PR {args.pr} inside the repository queue", flush=True)
            initial_head, target, _, state = gh_pr_view(args.repo, args.pr)
            if target != TARGET_BRANCH:
                raise MergeError("PR must target main")
            if args.prepare:
                prep = subprocess.run(args.prepare, cwd=args.repo, env=env, timeout=_remaining(deadline))
                if prep.returncode:
                    raise MergeError(f"PR preparation failed (exit {prep.returncode})")
            candidate = _final_candidate(args.repo)
            # After an explicit refresh, GitHub may still show the previous head.
            # Pin the local commit and verify it against the PR twice after CI.
            head = candidate[0]
            if not args.prepare and (initial_head != head or state == "BEHIND"):
                raise MergeError("PR head or base does not match the prepared checkout")
            # Use the installed, budget-aware CI client. Its exit status alone is
            # never merge evidence. Require the complete rollup on both final reads.
            left = _remaining(deadline)
            waiter = subprocess.run([sys.executable, "-I", "-B", str(CI_WAITER), "wait", "--sha", head,
                                     "--timeout-min", str(left / 60)], cwd=args.repo, env=env, timeout=left)
            if waiter.returncode:
                raise MergeError(f"CI wait failed for {head} (exit {waiter.returncode})")
            if not still_ours(args.repo, turn):
                raise MergeError("lost merge turn")
            _remaining(deadline)
            return decide_and_merge(args, merging, candidate=candidate, deadline=deadline)


def format_decision(decision: Decision) -> str:
    lines = [f"PR head {decision.head} · mergeStateStatus {decision.merge_state or '—'}"]
    lines.append("CI: " + (", ".join(f"{k}={v}" for k, v in sorted(decision.ci.states.items())) or "проверок нет"))
    if decision.background:
        active = sorted(decision.deferred.intersection(decision.ci.states))
        lines.append("Background jobs observed: " + (", ".join(active) or "none"))
        lines.append("Failed or missing background tests require follow-up and do not block merge.")
    basis = decision.review.basis
    reviewer = f" ({decision.review.reviewer})" if decision.review.reviewer else ""
    if basis and basis["kind"] == "head":
        lines.append(f"ревью: ACCEPT/ПРИНЯТО на head {decision.head}{reviewer}")
    elif basis and basis["kind"] == "main-merges":
        lines.append(f"ревью перенесено с {basis['sha']} на {decision.head}: "
                     f"после него только механические слияния main{reviewer}")
    elif basis:
        lines.append(f"ревью: ACCEPT/ПРИНЯТО на {basis['sha']}{reviewer}; после него только механическое слияние {decision.review.base}")
    for line in decision.overrides:
        lines.append("OVERRIDE: " + line)
    for note in decision.notes:
        lines.append("ревью, не засчитано: " + note)
    for note in decision.manifest_notes:
        lines.append("примечание: " + note)
    if decision.allowed:
        lines.append("можно слить")
    else:
        lines.append("нельзя: " + ("; ".join(decision.reasons) or "причины не названы"))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="решение о слиянии PR по квитанции ревью и CI итогового SHA")
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--pr", required=True, type=int)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--observe", action="store_true", help="только решение (по умолчанию)")
    mode.add_argument("--apply", action="store_true", help="выполнить gh pr merge --squash при положительном решении")
    mode.add_argument("--finalize", action="store_true",
                      help="queue, prepare, wait for full CI and apply only the exact reviewed PR head")
    parser.add_argument("--timeout-min", type=int, help="queue, preparation and CI time budget (default 90)")
    parser.add_argument("--prepare", nargs=argparse.REMAINDER, help="explicit finalization command, must be last")
    mode.add_argument("--hold", action="store_true",
                      help="дождаться места в очереди и держать его, пока работает КОМАНДА — всё после --hold")
    parser.add_argument("--override", default=None, metavar="ПРИЧИНА", help="решение координатора после второго возврата")
    parser.add_argument("--state", type=Path, default=None, help="папка квитанций hw-review")
    hw_review.add_author_args(parser)
    argv = sys.argv[1:] if argv is None else list(argv)
    command: list[str] = []
    if "--hold" in argv and ("--prepare" not in argv or argv.index("--hold") < argv.index("--prepare")):  # команда — дословно: argparse забрал бы её «--» и ключи
        cut = argv.index("--hold") + 1
        argv, command = argv[:cut], argv[cut:]
    args = parser.parse_args(argv)
    args.repo = args.repo.resolve()
    if args.finalize:
        if args.override is not None or args.prepare == [] or args.pr <= 0:
            parser.error("--finalize requires a positive PR, no override and a nonempty preparation command if given")
        if args.timeout_min is not None and not 1 <= args.timeout_min <= 240:
            parser.error("--timeout-min must be between 1 and 240")
        try:
            return finalize(args)
        except subprocess.TimeoutExpired:
            print("Finalization timed out")
            return 1
        except (MergeError, OSError, hw_review.ReviewError) as exc:
            print(f"Finalization refused: {exc}")
            return 1
    if args.prepare is not None or args.timeout_min is not None:
        parser.error("--prepare and --timeout-min require --finalize")
    if args.hold:
        if not command:
            parser.error("--hold: нужна команда")
        try:
            return hold(args.repo, args.pr, command)
        except (OSError, hw_review.ReviewError) as exc:
            print(f"нельзя: {exc}")
            return 1
    if not args.apply:
        return decide_and_merge(args)
    try:
        with merge_turn(args.repo, args.pr, wait=False) as turn:
            if not turn:
                return 1
            with applying(args.repo) as merging:
                if still_ours(args.repo, turn):
                    return decide_and_merge(args, merging)
                print("нельзя: место в очереди на слияние перешло другому PR")
                return 1
    except (OSError, hw_review.ReviewError) as exc:
        print(f"нельзя: {exc}")
        return 1


def decide_and_merge(args, merging: int | None = None, *, candidate: tuple[str, str] | None = None,
                     deadline: float | None = None) -> int:
    state = args.state or hw_review.default_state_dir()
    try:
        head, target, rollup, merge_state = gh_pr_view(args.repo, args.pr)
        if target != TARGET_BRANCH:
            raise MergeError(f"PR направлен в {target!r}, ворота поддерживают только {TARGET_BRANCH!r}")
        if candidate and (head != candidate[0] or merge_state != "CLEAN"):
            raise MergeError("PR changed or not CLEAN after CI")
        authorship = hw_review.context_args(args)
        expected = hw_review.review_context(args.repo, head, **authorship) if any(authorship.values()) else None
        decision = decide(args.repo, args.pr, state_dir=state, rollup=rollup, head=head,
                          merge_state=merge_state, override=args.override, expected=expected,
                          apply=args.apply or candidate is not None, full_ci=candidate is not None)
    except (OSError, hw_review.ReviewError, MergeError) as exc:
        print(f"нельзя: {exc}")
        return 1
    print(format_decision(decision))
    if not decision.allowed:
        return 1
    if not args.apply and not candidate:
        return 0
    # повторный взгляд прямо перед слиянием: сужает окно, в котором CI того же SHA успел покраснеть
    try:
        head2, target2, rollup2, state2 = gh_pr_view(args.repo, args.pr)
        if state2 == "BEHIND":
            raise MergeError("BEHIND: base changed before merge")
        if candidate and (state2 != "CLEAN" or candidate != _final_candidate(args.repo)):
            raise MergeError("PR or checkout changed before merge")
        ci2 = blocking_ci([check_state(row) for row in rollup2], load_required(args.repo), decision.background)
    except MergeError as exc:
        print(f"нельзя: повторная проверка перед слиянием: {exc}")
        return 1
    if head2 != decision.head or (decision.manifest_base is not None
                                  and _remote_main_sha(args.repo) != decision.manifest_base):
        print("нельзя: base или head изменились после проверки")
        return 1
    if head2 != decision.head or target2 != TARGET_BRANCH or not ci2.ok:
        print("нельзя: перед слиянием изменилось: " + "; ".join(
            ([f"head {head2}"] if head2 != decision.head else []) + ([f"цель {target2}"] if target2 != TARGET_BRANCH else [])
            + ci2.reasons))
        return 1
    if decision.override_reason:  # решение окончательно: квитанция обхода пишется перед слиянием
        write_override(state, args.repo, decision.head, args.pr, decision.override_reason)
    if deadline is not None:
        _remaining(deadline)
    proc = _gh(args.repo, "pr", "merge", str(args.pr), "--squash", "--match-head-commit", decision.head,
               pass_fds=() if merging is None else (merging,))
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
