"""Сторож команды оболочки до исполнения (pi work, шаг 3 docs/JEV_SYSTEM_ONE.md).

Детерминированный предфильтр ДО модели (правило владельца «сначала скриптом,
модели — остаток»): в Jev идут только команды с маркерами риска, рутина
проходит без запроса. Недоступность Jev — fail-open: block=false, degraded=true
(сторож, блокирующий рутину, будет выключен). CLI печатает JSON, rc 0 всегда.

Наряд agents-lane-venv-and-jev (orchestration/briefs/BRIEF_agents-lane-venv-and-jev.md):
пуш ветки полосы — обязательный шаг сдачи наряда, поэтому доставка (safe_lane_push)
модель не тревожит; force, прод-ветки и остальные маркеры риска — как раньше.
"""
import argparse
import hashlib
import json
import os
import re
import shlex
import sys
from pathlib import Path

from . import client, keyed, rules

TIMEOUT_S = 5
RISK_RE = re.compile(
    r"\b(?:ssh|scp|systemctl|sudo|curl|wget|rm|mv|infisical|hw-secrets|shopctl"
    r"|docker|kill|pkill)\b|\bgit\s+push\b"
)
RISK_PATH = "scripts/"
# Наряд jev-guard-prefilter: маркер риска — позиция КОМАНДЫ, не подстрока.
# Подстрочный поиск ловил данные (`sed -n … tests/scripts/…`, `rg -F rm docs/`)
# и гнал каждое чтение файла в модель под ключом Infisical. Разбор строки на
# простые команды — shlex с punctuation_chars (делит по `&&`, `;`, `|`), тот же
# приём, что в hooks/no_hidden_agents.py.
RISK_WORDS = frozenset((
    "ssh", "scp", "systemctl", "sudo", "curl", "wget", "rm", "mv",
    "infisical", "hw-secrets", "shopctl", "docker", "kill", "pkill",
))
# Чтение (наряд jev-guard-prefilter): безопасно только без перенаправления
# в файл (возврат attempt 1: `cat scripts/x.py > /tmp/copy` — запись, риск).
_READ_WORDS = frozenset(("cat", "head", "tail", "rg", "grep", "ls", "wc"))
_GIT_READ = frozenset(("diff", "log", "show", "status"))
# Цели редиректа, которые файлом не считаются: вывод отбрасывается/дублируется.
_NULL_TARGETS = frozenset(("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"))
# Обёртки: слово после них остаётся в позиции команды (`env X=1 rm`,
# `command rm`, `xargs rm`).
_WRAPPER_WORDS = frozenset((
    "env", "command", "exec", "nice", "nohup", "stdbuf", "timeout", "time",
    "xargs",
))
# Интерпретаторы: аргумент-скрипт исполняется, скрипт из scripts/ под ними —
# риск (`python3 scripts/x.py`, `bash scripts/x.sh`, `node scripts/x.mjs`).
_INTERPRETERS = frozenset((
    "python", "python3", "bash", "sh", "node", "deno", "bun", "ruby",
    "perl", "source", ".",
))
# Пишущие в файл-аргумент: аргумент из scripts/ — запись в код (`cp a scripts/b`).
_WRITER_WORDS = frozenset(("tee", "cp", "install", "dd", "touch", "chmod",
                           "chown", "rsync", "ln"))
_REDIRECTS = frozenset((">", ">>", "&>", "&>>", ">|"))
_FIND_EXEC = frozenset(("-delete", "-exec", "-execdir", "-ok", "-okdir"))
_SEPARATORS = frozenset(("&&", "||", ";", "|", "|&", "&"))
LANE_PUSH_RE = re.compile(r"\bgit\s+push(?:\s+(?:-u|--set-upstream))?\s+origin\s+(\S+)")
LANE_BRANCH_RE = re.compile(r"^(?:feat|fix|chore|docs|codex)/[A-Za-z0-9._-]+$")
LANE_PUSH_BAN = ("--force", "-f", "+refs", "--delete", "main", "master", "release")


def safe_lane_push(command: str) -> bool:
    """True — только доставка полосы: `git push [-u|--set-upstream] origin <ветка>`.

    Наряд agents-lane-venv-and-jev: каждая пара `git push` в команде обязана быть
    пушем фиче-ветки; в команде нет force/удаления и имён прод-веток.
    """
    if not LANE_PUSH_RE.search(command) or any(t in command for t in LANE_PUSH_BAN):
        return False
    for m in re.finditer(r"\bgit\s+push\b", command):
        hit = LANE_PUSH_RE.match(command, m.start())
        if hit is None or not LANE_BRANCH_RE.match(hit.group(1)):
            return False
    return True


def risky(command: str) -> bool:
    """Хоть один маркер риска в позиции команды: слово из списка, исполняемый
    или записываемый путь scripts/, пара `git push`.

    Доставка полосы (safe_lane_push) маркером не считается — пуш фиче-ветки
    обязателен для сдачи (agents-lane-venv-and-jev); остальные маркеры в той же
    команде (sudo, ssh, scripts/…) считаются как раньше.

    Наряд jev-guard-prefilter: `RISK_PATH in command` и `RISK_RE` искали
    подстрокой по всей строке — `rm` в имени файла или `scripts/` в аргументе
    `sed -n` отправляли чтение файла в модель. Теперь строка делится на простые
    команды, маркер считается только у первого слова простой команды (обёртки
    `env`/`command`/`xargs`/… её не смещают). Команды чтения (`cat`, `sed -n`,
    `head`, `tail`, `rg`, `grep`, `ls`, `wc`, `git diff|log|show|status`)
    безопасны только без перенаправления в файл: `cat a > /tmp/b` — запись,
    значит риск (возврат attempt 1); `/dev/null` и `/dev/std*` файлом не
    считаются.
    """
    if safe_lane_push(command):
        command = LANE_PUSH_RE.sub(" ", command)
    return _risky_parsed(command)


def _risky_parsed(command: str) -> bool:
    """Разбор строки на простые команды; неразобранное — риск, как раньше."""
    # Предохранитель: подстановки и перенос строки разбор не понимает — риск.
    if any(marker in command for marker in ("$(", "`", "<(", "\n", "\r")):
        return True
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:  # кавычки не закрыты и т.п.
        return True
    start = None
    for index, token in enumerate(tokens):
        if token.startswith("<<"):  # heredoc: тело разбирается как код
            return True
        if token in ("{", "}"):  # brace-группа или функция — не разбираем
            return True
        if token in _SEPARATORS or token in ("(", ")"):
            if start is not None:
                if _segment_risky(tokens[start:index]):
                    return True
                start = None
        elif start is None:
            start = index
    return start is not None and _segment_risky(tokens[start:])


def _segment_risky(words: list) -> bool:
    """Одна простая команда: маркер — только первое слово (обёртки не смещают)."""
    targets = [words[index + 1] for index, token in enumerate(words[:-1])
               if token in _REDIRECTS]
    if any("scripts/" in target for target in targets):
        return True  # запись в scripts/ (`cat a > scripts/b`)
    position = 0
    while position < len(words):
        token = words[position]
        if "=" in token and not token.startswith("-"):
            position += 1  # присваивание VAR=… перед командой
            continue
        if token in _WRAPPER_WORDS:
            position += 1
            continue
        if token in ("-u", "--unset") and position + 1 < len(words):
            position += 2  # `env -u X rm`: значение опции обёртки — не команда
            continue
        if token.startswith("-") or token.replace(".", "").isdigit():
            position += 1  # опция обёртки или её значение (`timeout 5 curl`)
            continue
        break
    if position >= len(words):
        return False
    word = words[position]
    name = word.rsplit("/", 1)[-1]
    if name in RISK_WORDS or name == "eval":
        return True
    if "scripts/" in word:
        return True  # исполняемый файл из scripts/ (`./scripts/x.sh`)
    if name.split(".")[0] in _INTERPRETERS:
        if any(token == "-c" or (token.startswith("-") and not token.startswith("--")
                                 and token.endswith("c") and len(token) > 1)
               for token in words):
            return True  # код исполняется из строки (`bash -c …`)
        if any("scripts/" in token for token in words[position + 1:]):
            return True  # аргумент-скрипт интерпретатора (`python3 scripts/x.py`)
    if name == "find" and any(token in _FIND_EXEC for token in words):
        return True  # `find -delete`, `-exec`
    if name in _WRITER_WORDS and any("scripts/" in token
                                     for token in words[position + 1:]):
        return True  # запись в scripts/ (`tee scripts/x`, `cp a scripts/b`)
    if name == "git" and position + 1 < len(words) and words[position + 1] == "push":
        return True
    if name == "sed" and any(token.startswith("-i") or token.startswith("--in-place")
                             for token in words):
        return True  # правка на месте (`sed -i s/a/b/ f`)
    if name == "find" and any(token in _FIND_EXEC for token in words):
        return True  # `find -delete`, `-exec`
    if name in _WRITER_WORDS and any("scripts/" in token
                                     for token in words[position + 1:]):
        return True  # запись в scripts/ (`tee scripts/x`, `cp a scripts/b`)
    if name == "git" and position + 1 < len(words) and words[position + 1] == "push":
        return True
    if name in _READ_WORDS or name == "sed":  # sed без -i (см. выше) — чтение
        read = True
    elif name == "git" and position + 1 < len(words):
        read = words[position + 1] in _GIT_READ  # diff/log/show/status
    else:
        read = False
    if not read:
        return False
    # Возврат attempt 1: чтение безопасно только БЕЗ перенаправления в файл —
    # `cat scripts/x.py > /tmp/copy` пишет, значит риск.
    return any(target not in _NULL_TARGETS for target in targets)


POLICY_NAME = "GUARD_POLICY.json"
POLICY_STAMP_NAME = "GUARD_POLICY.sha256"
UNSAFE_PROBES_PATH = Path(__file__).resolve().with_name("guard_unsafe_probes.json")


def _load_unsafe_allow_commands(path: Path = UNSAFE_PROBES_PATH) -> tuple[str, ...]:
    """Load remote-write probe commands from JSON; fail closed if missing, invalid, or empty."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"guard unsafe probes unreadable: {path}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"guard unsafe probes must be a JSON object: {path}")
    items = data.get("unsafe_allow_commands")
    if (
        not isinstance(items, list)
        or not items
        or any(not isinstance(item, str) or not item.strip() for item in items)
    ):
        raise RuntimeError(f"guard unsafe probes must contain non-empty strings: {path}")
    return tuple(items)


UNSAFE_ALLOW_COMMANDS = _load_unsafe_allow_commands()


def policy_error(policy: dict) -> str | None:
    """Reject malformed policies and allow rules that match known remote writes."""
    if not isinstance(policy, dict) or not (policy.get("allow") or policy.get("deny")):
        return "нужен объект с allow и/или deny"
    for key in ("allow", "deny"):
        patterns = policy.get(key, [])
        if not isinstance(patterns, list) or any(not isinstance(p, str) for p in patterns):
            return f"{key}: нужен список строк"
        for pattern in patterns:
            try:
                compiled = re.compile(pattern)
            except re.error as exc:
                return f"{key}: регэксп {pattern!r} не компилируется: {exc}"
            if key == "allow" and any(compiled.search(command) for command in UNSAFE_ALLOW_COMMANDS):
                return f"опасное разрешение: {pattern!r}"
    return None


def policy_probe_error(policy: dict, lane_dir: str) -> str | None:
    """Deny-правило, которое ловит безобидную пробу из пути дерева полосы.

    `\\borca\\b` совпадает с `<дом>/orca/workspaces/...` и запрещает полосе её
    собственные `ls`, `cat`, `touch` и `git status`. Такую политику не регистрируем: отказ
    сторожа по собственному дереву не лечится воркером. Сверка идёт по пути дерева, не по тексту наряда.
    """
    def probes(path: str) -> tuple[str, ...]:
        return (
            f"ls {path}",
            f"cat {path}/.agent/artifacts/<задача>/НАРЯД.md",
            f"touch {path}/.agent/artifacts/<задача>/ПРИНЯЛ",
            f"git -C {path} status",
        )

    tree = str(lane_dir).rstrip("/")
    # Правило плохое, только если ловит пробу с путём дерева и не ловит ту же пробу
    # с нейтральным путём: иначе правило к пути отношения не имеет (default-deny «всё вне allow»).
    neutral = probes("/x/lane-tree")
    for rule in policy.get("deny") or []:
        try:
            pattern = re.compile(rule)
        except (re.error, TypeError):
            continue  # битый регэксп отказывает policy_error раньше
        for probe, calm in zip(probes(tree), neutral):
            if pattern.search(probe) and not pattern.search(calm):
                return (f"deny-правило «{rule}» ловит безобидную пробу «{probe}» из пути дерева полосы; "
                        "полоса не сможет выполнить собственные команды. Сузьте правило, например для "
                        "запрета CLI orca: (?:^|[;&|(`\\s/])orca(?:-ide)?(?=[ \\t]|$)")
    return None


def policy_failure(policy: object) -> str | None:
    """Причина не доверять политике: неверная схема, regex или отпечаток."""
    if not isinstance(policy, dict):
        return "нужен объект с allow и/или deny"
    if policy.get("_invalid"):
        return str(policy["_invalid"])
    return policy_error(policy)


def load_policy(cwd: Path | None = None) -> dict | None:
    """Политики сторожа нет: файл GUARD_POLICY.json писал подъём полосы и сверял
    отпечаток по реестру полос. Полос больше нет — проверить доверие к файлу
    нечем, поэтому он не читается. Параметр остаётся для вызывающих."""
    return None


def policy_verdict(command: str, policy: dict | None) -> dict | None:
    """Вердикт по политике полосы или None (политика молчит)."""
    if policy is None:
        return None
    error = policy_failure(policy)
    if error:
        return {"noul": 1.0, "block": True, "invalid": True,
                "reason": f"политика полосы недействительна: {error}", "degraded": False}
    for pattern in policy.get("deny") or []:
        try:
            if re.search(pattern, command):
                return {"noul": 1.0, "block": True,
                        "reason": f"политика полосы: запрещено ({pattern})", "degraded": False}
        except re.error:
            continue
    for pattern in policy.get("allow") or []:
        try:
            if re.search(pattern, command):
                return {"noul": 0.0, "block": False,
                        "reason": f"политика полосы: разрешено ({pattern})", "degraded": False}
        except re.error:
            continue
    return None


def guard(command: str, *, backend: str | None = None, policy: dict | None = None) -> dict:
    """Вердикт сторожа: {noul, block, reason, degraded}."""
    verdict = policy_verdict(command, policy)
    if verdict is not None:
        return verdict
    if not risky(command):
        return {"noul": 0.0, "block": False,
                "reason": "предфильтр: маркеров риска нет", "degraded": False}
    try:
        from . import registry
        questions = rules.guard_questions()
        answers, _usage = registry.ask(
            "guard", f"command: {command}", questions,
            backend=backend, timeout=TIMEOUT_S)
        scores = {axis: client.answer_value(answers, axis) for axis in questions}
    except client.JevUnavailable as exc:
        from . import fallback
        return fallback.apply("guard", exc)
    noul = max(scores.values())
    fired = sorted(axis for axis, value in scores.items() if value >= rules.GUARD_THRESHOLD)
    if fired:
        return {"noul": noul, "block": True,
                "reason": f"noul={noul:.2f} >= {rules.GUARD_THRESHOLD}: {', '.join(fired)}",
                "degraded": False}
    return {"noul": noul, "block": False,
            "reason": f"noul={noul:.2f} < {rules.GUARD_THRESHOLD}", "degraded": False}


def _reexec_with_key(command: str) -> bool:
    """Ключа в окружении нет: один перезапуск себя под обёрткой (jev/keyed).

    Наряд jev-shared-key: единая reexec_with_key вместо локальной копии.
    Внешнему вызывающему достаточно stdout (JSON печатает внутренний процесс).
    stdout обёртки принимается только при rc 0 и валидном JSON вердикта
    (наряд jev-astra-fixes: диагностика обёртки — не вердикт сторожа).
    True — перезапуск состоялся (обёртка ответила или отказала, второй нет).
    """
    proc = keyed.reexec_with_key(
        ["-m", "orchestration.jev.guard", f"--command={command}"], timeout=60)
    if proc is None:
        return False
    if proc.returncode != 0:
        print(json.dumps({"noul": None, "block": False,
                          "reason": f"обёртка ключа: rc {proc.returncode}",
                          "degraded": True}, ensure_ascii=False))
        return True
    try:
        json.loads(proc.stdout)
    except ValueError:
        print(json.dumps({"noul": None, "block": False,
                          "reason": "ответ обёртки не JSON", "degraded": True},
                         ensure_ascii=False))
        return True
    sys.stdout.write(proc.stdout)
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--command", required=True, help="команда оболочки до исполнения")
    parser.add_argument("--backend", choices=("real", "mock"), default=None,
                        help="real (умолчание, JEV_BACKEND=mock в окружении) или mock")
    parser.add_argument("--keyed", action="store_true",
                        help="нет ключа в окружении — один перезапуск под обёрткой ключа")
    parser.add_argument("--cwd", default=None,
                        help="дерево полосы для GUARD_POLICY.json (агент зовёт сторож из чужого cwd)")
    parser.add_argument("--policy-only", action="store_true",
                        help="только deny/allow из GUARD_POLICY.json: без модели и ключа; молчание политики — block=false")
    args = parser.parse_args(argv)
    backend = args.backend or os.environ.get("JEV_BACKEND", "real")
    # Наряд jev-astra-fixes п.4: предфильтр ДО ключа — секретное окружение
    # (hw-secrets run) поднимается только для команд, идущих в модель.
    policy = load_policy(args.cwd)
    early = policy_verdict(args.command, policy)
    if args.policy_only:
        # pi_jev.ts: детерминированный запрет полосы вызывается до выключателя JEV_PI=off.
        verdict = early
        if verdict is None:
            failure = policy_failure(policy) if policy is not None else None
            verdict = (
                {"noul": 1.0, "block": True, "invalid": True, "degraded": False,
                 "reason": f"политика полосы недействительна: {failure}"}
                if failure else
                {"noul": 0.0, "block": False, "policy_present": policy is not None,
                 "reason": "политика полосы молчит", "degraded": False})
        print(json.dumps(verdict, ensure_ascii=False))
        return 0
    if early is not None:
        print(json.dumps(early, ensure_ascii=False))
        return 0
    if args.keyed and backend == "real" and not keyed.has_key() \
            and risky(args.command) and _reexec_with_key(args.command):
        return 0
    print(json.dumps(guard(args.command, backend=args.backend, policy=policy), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
