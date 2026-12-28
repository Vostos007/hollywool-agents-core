#!/usr/bin/env python3
"""hw-merge: машинное решение о слиянии PR — ревью Codex с квитанцией + CI итогового SHA.

  hw_merge.py --repo DIR --pr N [--apply] [--wait] [--override "причина"] [--state DIR]

По умолчанию наблюдение (--observe): печатает «можно слить» или «нельзя: причины» и код 0/1,
ничего не сливает и ничего не пишет. --apply при положительном решении выполняет
`gh pr merge N --squash --match-head-commit <SHA>`.

Очередь на слияние: все сессии сливают через --apply на одном хосте, а main требует
свежести ветки — параллельные слияния ломают CI друг друга. --apply берёт без ожидания
замок flock (один файл на репозиторий GitHub в ~/.local/state/hw-merge-queue;
одинаковый для всех worktree и клонов, от --state не зависит). Занято —
отказ «добавьте --wait», ничего не сливается. --apply --wait сначала без замка проверяет
PR (ревью, доверенная проверка манифеста, цель main, открыт, без конфликта и красного CI;
идущий CI и BEHIND — не отказ), потом ждёт замок и под ним делает до 5 попыток:
fetch main и головы PR, при BEHIND — gh pr update-branch и новая голова, ожидание CI
именно этой головы существующим tools/hw_ci.py (до 60 минут), полное решение decide и
повторная проверка перед слиянием; main ушла вперёд — следующая попытка. Замок снимает
ядро при завершении или убийстве процесса; дочерние процессы его не наследуют.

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

GATE_CONFIG = ".github/merge-gate.toml"
PR_VIEW_FIELDS = "headRefOid,baseRefName,statusCheckRollup,mergeStateStatus,state,isDraft"
TARGET_BRANCH = "main"  # перенос ревью сверяется с историей origin/main — другие цели не поддерживаются
# Очередь на слияние: папка замков одна на пользователя хоста — не от --state, HOME или окружения,
# иначе две сессии с разными папками состояния получили бы два замка
QUEUE_DIR = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "state" / "hw-merge-queue"
QUEUE_ATTEMPTS = 5  # попыток обновиться и слить, пока main уходит вперёд
CI_WAIT_MIN = 60  # предел ожидания CI одной попытки (hw-ci wait)
HEAD_WAIT_SEC = 600  # сколько ждать новую голову PR после gh pr update-branch
HEAD_POLL_SEC = 5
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
    manifest_base: str | None = None  # SHA origin/main на момент доверенной проверки (для --apply)

    @property
    def allowed(self) -> bool:
        return not self.reasons


def decide(repo: Path, pr: int, *, state_dir: Path, rollup: list, head: str, merge_state: str,
           override: str | None = None, expected: dict | None = None, apply: bool = False) -> Decision:
    """Решение по данным gh pr view (rollup сырой либо уже пропущенный через check_state) и квитанциям; git — чтение."""
    if not isinstance(head, str) or not hw_review.FULL_SHA_RE.fullmatch(head):
        raise MergeError("PR head не полный SHA")
    if _try_git(repo, "cat-file", "-t", head) != "commit":
        raise MergeError("PR head отсутствует в проверяемом репозитории")
    reasons = []
    try:
        ci = evaluate_ci([row if isinstance(row, tuple) else check_state(row) for row in rollup], load_required(repo))
    except MergeError as exc:
        ci = Part(False, [str(exc)], states={})
    reasons += ci.reasons
    receipts, notes = list_receipts(state_dir, repo, head, expected=expected)
    review = evaluate_review(repo, head, receipts)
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
    local_base = _main_sha(repo)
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
    reasons += m_reasons  # после override-блока: обход не прячет отказ доверенной проверки
    return Decision(head, ci, review, overrides, merge_state, reasons, override_reason, notes,
                    manifest_notes=m_notes, manifest_base=checked_base)


def _gh(repo: Path, *args: str, **kwargs):
    env = os.environ.copy()
    env.pop("GH_REPO", None)  # gh must select the remote from --repo's checkout, not from caller state
    return subprocess.run(["gh", *args], cwd=repo, env=env, **kwargs)


def gh_pr_view(repo: Path, pr: int) -> tuple[str, str, list, str, str]:
    proc = _gh(repo, "pr", "view", str(pr), "--json", PR_VIEW_FIELDS, capture_output=True, text=True)
    if proc.returncode != 0:
        raise MergeError(f"gh pr view: {proc.stderr.strip()[:200]}")
    try:
        data = json.loads(proc.stdout)
        head, rollup = data["headRefOid"], data["statusCheckRollup"]
        if not isinstance(head, str) or not hw_review.FULL_SHA_RE.fullmatch(head) or not isinstance(rollup, list):
            raise ValueError("invalid PR head or CI rollup")
        return (head, str(data["baseRefName"]), rollup, str(data.get("mergeStateStatus", "")),
                "DRAFT" if data.get("isDraft") else str(data.get("state", "")).upper())
    except (ValueError, KeyError, TypeError) as exc:
        raise MergeError(f"gh pr view: неожиданный JSON ({exc})") from exc


# --- очередь на слияние -------------------------------------------------------------------------

def _queue_key(repo: Path) -> str:
    """Ключ очереди — «владелец/репозиторий» из origin, как бы адрес ни был записан (SSH, HTTPS,
    имя пользователя, порт, «.git», «/» в конце). Нет удалённика — имя репозитория."""
    url = (_try_git(repo, "remote", "get-url", "origin") or "").strip().lower().rstrip("/")
    parts = [part for part in re.split(r"[/:]", url.removesuffix(".git")) if part]
    return "/".join(parts[-2:]) or hw_review.repo_name(repo)


def queue_lock_path(repo: Path) -> Path:
    digest = hashlib.sha256(_queue_key(repo).encode("utf-8")).hexdigest()[:16]
    return QUEUE_DIR / f"{digest}.lock"


def _lock_holder(fd: int) -> dict:
    """Содержимое файла замка (номер PR, время) — только для сообщений: пустое или битое
    содержимое не мешает работе, занятость решает flock."""
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 4096).decode("utf-8", errors="replace")
        data = json.loads(raw) if raw.strip() else {}
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _holder_text(holder: dict) -> str:
    text = ""
    pr = holder.get("pr")
    if isinstance(pr, int) and pr > 0:
        text = f"PR {pr}"
    try:
        moment = datetime.fromisoformat(str(holder.get("at", "")))
        text += f" с {moment.strftime('%H:%M')}"
    except ValueError:
        pass
    return text


def _write_holder(fd: int, pr: int) -> None:
    try:
        os.ftruncate(fd, 0)
        os.write(fd, json.dumps({"pr": pr, "at": datetime.now().isoformat(timespec="seconds")}).encode("utf-8"))
    except OSError:
        pass  # содержимое нужно только для сообщений очереди


@contextmanager
def merge_queue_lock(repo: Path, pr: int, wait: bool):
    """Замок очереди на слияние: flock на файл (папка 0700, файл 0600). Ядро снимает замок,
    когда процесс закончился или убит; O_CLOEXEC — дочерние процессы (gh, hw-ci) его не
    наследуют. wait=False: занят — сообщение и yield False; wait=True: печатает, кого ждёт,
    и ждёт освобождения."""
    path = queue_lock_path(repo)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    held = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held = True
        except OSError:
            if not wait:
                text = _holder_text(_lock_holder(fd))
                print((f"нельзя: очередь на слияние держит {text}; " if text
                       else "нельзя: очередь на слияние занята; ") + "встать в очередь: добавьте --wait")
                yield False
                return
            text = _holder_text(_lock_holder(fd))
            print("ждёт очередь на слияние: " + text if text else "ждёт очередь на слияние (держатель неизвестен)",
                  flush=True)
            fcntl.flock(fd, fcntl.LOCK_EX)
            held = True
        _write_holder(fd, pr)
        yield True
    finally:
        if held:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _fetch(repo: Path, *refs: str) -> None:
    """git fetch origin без замка: обновляет локальные объекты и origin/main, параллельные
    сессии ему не мешают (в отличие от слияния)."""
    for ref in refs:
        _git(repo, "fetch", "-q", "origin", ref)


def _expected_context(args, head: str) -> dict | None:
    authorship = hw_review.context_args(args)
    return hw_review.review_context(args.repo, head, **authorship) if any(authorship.values()) else None


def _behind(repo: Path, head: str) -> bool:
    """Отстала ли голова от полученной origin/main. По git, а не по mergeStateStatus: сразу после
    чужого слияния GitHub ещё отвечает UNKNOWN."""
    return not _is_ancestor(repo, MAIN_REF, head)


def queue_admission(args, state: Path) -> str | None:
    """Допуск (--apply --wait) до замка и в начале каждой попытки; голова PR или None: PR открыт, цель main, нет конфликта
    (mergeStateStatus DIRTY) и красного CI, ревью и доверенная проверка манифеста проходят.
    Идущий CI (PENDING) и BEHIND — не отказ: их дождётся попытка под замком. Негодный PR
    очередь не занимает. С --override вместо ACCEPT нужны два ВОЗВРАТ, как в decide."""
    head, target, rollup, merge_state, pr_state = gh_pr_view(args.repo, args.pr)
    reasons = []
    if pr_state != "OPEN":
        reasons.append(f"PR не открыт ({pr_state or '—'})")
    if target != TARGET_BRANCH:
        reasons.append(f"PR направлен в {target!r}, ворота поддерживают только {TARGET_BRANCH!r}")
    if merge_state == "DIRTY":
        reasons.append("конфликт с main (mergeStateStatus DIRTY)")
    required = load_required(args.repo)
    states = evaluate_ci([check_state(row) for row in rollup], required).states
    bad = [f"{name}={state}" for name, state in sorted(states.items())
           if state == FAILURE or (state == SKIPPED and name in required)]
    if bad:
        reasons.append("CI не пройдёт: " + ", ".join(bad))
    _fetch(args.repo, "main", head)  # свежие объекты для ревью и проверки манифеста
    receipts, _ = list_receipts(state, args.repo, head, expected=_expected_context(args, head))
    review = evaluate_review(args.repo, head, receipts)
    if not review.ok and not (args.override and args.override.strip()
                              and count_returns(args.repo, head, receipts) >= 2):
        reasons += review.reasons
    _ok, manifest_reasons, _, _ = check_private_manifest(args.repo, head)
    reasons += manifest_reasons
    if reasons:
        print("нельзя: " + "; ".join(reasons))
        return None
    return head


def update_branch_head(repo: Path, pr: int, old_head: str) -> str | None:
    """gh pr update-branch и ожидание новой головы PR с начатым CI; None — отказ с причиной."""
    proc = _gh(repo, "pr", "update-branch", str(pr))
    if proc.returncode != 0:
        print(f"нельзя: gh pr update-branch: код {proc.returncode}")
        return None
    deadline = time.monotonic() + HEAD_WAIT_SEC
    while True:
        head, _, rollup, _, _ = gh_pr_view(repo, pr)
        # CI новой головы появляется с задержкой, а hw-ci при пустом списке спит 10 минут
        if head != old_head and any(row.get("workflowName") for row in rollup):
            _fetch(repo, head)
            return head
        if time.monotonic() >= deadline:
            print(f"нельзя: за {HEAD_WAIT_SEC // 60} минут после update-branch нет новой головы PR или её CI")
            return None
        time.sleep(HEAD_POLL_SEC)


def wait_for_ci(repo: Path, head: str) -> None:
    """Только дождаться конца CI этой головы (tools/hw_ci.py). Код hw-ci не решает: он помнит и
    отменённые старые запуски. Зелёный ли CI, судит decide по rollup, как и без очереди."""
    argv = [sys.executable, str(Path(__file__).resolve().parent / "hw_ci.py"),
            "wait", "--sha", head, "--timeout-min", str(CI_WAIT_MIN)]
    env = {k: v for k, v in os.environ.items() if k != "GH_REPO"}  # как _gh: репозиторий — из --repo
    subprocess.run(argv, cwd=repo, env=env)


def merge_in_queue(args, state: Path) -> int:
    """Слияние под замком очереди: до QUEUE_ATTEMPTS попыток. Каждая: допуск заново (пока ждали
    замок, PR мог измениться); BEHIND — update-branch и новая голова; CI именно этой головы
    (hw-ci); полное решение decide(apply=True), прежняя повторная проверка и gh pr merge. Отказ,
    за время попытки main или голова PR сменились — следующая попытка; иначе код 1 с причиной."""
    repo, pr = args.repo, args.pr
    for _attempt in range(QUEUE_ATTEMPTS):
        head = queue_admission(args, state)
        if head is None:
            return 1
        if _behind(repo, head):
            head = update_branch_head(repo, pr, head)
            if head is None:
                return 1
        wait_for_ci(repo, head)
        _fetch(repo, "main")
        head_now, _target, rollup, merge_state, _ = gh_pr_view(repo, pr)
        if head_now != head or _behind(repo, head):
            continue  # CI проверил уже не то, что сливалось бы
        decision = decide(repo, pr, state_dir=state, rollup=rollup, head=head,
                          merge_state=merge_state, override=args.override,
                          expected=_expected_context(args, head), apply=True)
        print(format_decision(decision))
        rc = recheck_and_merge(args, state, decision) if decision.allowed else 1
        if rc == 0:
            return 0
        _fetch(repo, "main")
        if not _behind(repo, head) and gh_pr_view(repo, pr)[0] == head:
            return rc  # ничего не сменилось: причина уже напечатана, повтор не поможет
    print(f"нельзя: main или голова PR менялись в каждой из {QUEUE_ATTEMPTS} попыток слияния")
    return 1


def format_decision(decision: Decision) -> str:
    lines = [f"PR head {decision.head} · mergeStateStatus {decision.merge_state or '—'}"]
    lines.append("CI: " + (", ".join(f"{k}={v}" for k, v in sorted(decision.ci.states.items())) or "проверок нет"))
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


def _decide_current(args, state: Path) -> Decision:
    """Полное прежнее решение по текущему PR: наблюдение и путь --apply без --wait."""
    head, target, rollup, merge_state, _ = gh_pr_view(args.repo, args.pr)
    if target != TARGET_BRANCH:
        raise MergeError(f"PR направлен в {target!r}, ворота поддерживают только {TARGET_BRANCH!r}")
    return decide(args.repo, args.pr, state_dir=state, rollup=rollup, head=head,
                  merge_state=merge_state, override=args.override,
                  expected=_expected_context(args, head), apply=args.apply)


def recheck_and_merge(args, state: Path, decision: Decision) -> int:
    """Прежняя повторная проверка прямо перед слиянием и само gh pr merge (код возврата gh)."""
    # повторный взгляд прямо перед слиянием: сужает окно, в котором CI того же SHA успел покраснеть
    try:
        head2, target2, rollup2, _, _ = gh_pr_view(args.repo, args.pr)
        ci2 = evaluate_ci([check_state(row) for row in rollup2], load_required(args.repo))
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
    proc = _gh(args.repo, "pr", "merge", str(args.pr), "--squash", "--match-head-commit", decision.head)
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="решение о слиянии PR по квитанции ревью и CI итогового SHA")
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--pr", required=True, type=int)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--observe", action="store_true", help="только решение (по умолчанию)")
    mode.add_argument("--apply", action="store_true", help="выполнить gh pr merge --squash при положительном решении")
    parser.add_argument("--wait", action="store_true", help="с --apply: ждать замок очереди на слияние вместо отказа")
    parser.add_argument("--override", default=None, metavar="ПРИЧИНА", help="решение координатора после второго возврата")
    parser.add_argument("--state", type=Path, default=None, help="папка квитанций hw-review")
    hw_review.add_author_args(parser)
    args = parser.parse_args(argv)
    if args.wait and not args.apply:
        parser.error("--wait применяется только вместе с --apply")
    args.repo = args.repo.resolve()
    state = args.state or hw_review.default_state_dir()
    try:
        if not args.apply:  # наблюдение: замок не берёт, ничего не пишет
            decision = _decide_current(args, state)
            print(format_decision(decision))
            return 0 if decision.allowed else 1
        if args.wait and queue_admission(args, state) is None:
            return 1  # отказ до очереди: замок не занимался
        with merge_queue_lock(args.repo, args.pr, wait=args.wait) as held:
            if not held:
                return 1  # очередь занята: сообщение уже напечатано, ничего не слито
            if args.wait:
                return merge_in_queue(args, state)
            decision = _decide_current(args, state)
            print(format_decision(decision))
            if not decision.allowed:
                return 1
            rc = recheck_and_merge(args, state, decision)
            if rc and decision.merge_state == "BEHIND":
                print("ветка отстала от main: с --wait hw-merge сам обновит её, дождётся CI и сольёт")
            return rc
    except (OSError, hw_review.ReviewError, MergeError) as exc:
        print(f"нельзя: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
