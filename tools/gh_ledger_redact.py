#!/usr/bin/env python3
"""Чистый разбор слов команды gh: только имена, никогда значения.

Автономная половина gh_ledger: ни окружения, ни файлов, ни процессов —
только эти константы и функции над списками слов. gh_ledger импортирует
отсюда вырезку команды для строки журнала (redact_cmd/redact_repo_flag);
detect_repo и всё, что ходит в /proc, git или окружение, остаётся там.
"""
from __future__ import annotations

import re

HTTP_VERBS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD")
SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
DIGITS_RE = re.compile(r"^[0-9]+$")
OWNER_NAME_RE = re.compile(r"^[\w.-]+/[\w.-]+$")
# глобальные флаги gh до подкоманды, требующие отдельного значения
GH_GLOBAL_VALUE_FLAGS = {"--repo", "-R", "--hostname", "-h"}
# флаги api со значением (значения в журнал не попадают никогда); -i/--include,
# --silent, --verbose, --paginate — булевы и значения не едят
API_VALUE_FLAGS = {"-X", "--method", "-H", "--header", "-F", "-f", "--field",
                   "--raw-field", "--input", "--cache", "--hostname", "-h",
                   "-q", "--jq", "-t", "--template", "--slug",
                   "-p", "--preview"}
# булевы длинные флаги api: значения не едят; неизвестный длинный флаг без «=»
# считается флагом со значением (лучше потерять путь, чем записать значение)
API_BOOL_LONG = {"--include", "--paginate", "--silent", "--slurp", "--verbose"}
# флаги, при которых gh api по умолчанию шлёт POST
API_BODY_FLAGS = {"-F", "-f", "--field", "--raw-field", "--input"}
# короткие буквы флагов со значением (из API_VALUE_FLAGS): в кластере -iH
# буква H съедает остаток кластера или следующее слово как значение
API_SHORT_VALUE = frozenset(flag[1:] for flag in API_VALUE_FLAGS
                            if len(flag) == 2 and flag.startswith("-"))
# барьер пути api: без пробелов, «=» и прочих посторонних знаков; иначе `<?>`
API_PATH_RE = re.compile(r"^/?[A-Za-z0-9_.:{}-]+(/[A-Za-z0-9_.:{}-]+)*$")
# белые списки слов gh: команды и их подкоманды; второе слово вне списка — <?>
GH_TOP_COMMANDS = frozenset({
    "alias", "api", "attestation", "auth", "browse", "cache", "codespace",
    "completion", "config", "extension", "format", "gist", "gpg-key",
    "help", "issue", "label", "org", "pr", "project", "release", "repo",
    "ruleset", "run", "search", "secret", "ssh-key", "status", "variable",
    "workflow",
})
GH_SUBCOMMANDS = frozenset({
    "add", "apply", "archive", "browse", "cancel", "check", "checks",
    "clear-cache", "clone", "close", "code", "comment", "commits", "copy",
    "cp", "create", "delete", "delete-asset", "deploy-key", "develop",
    "diff", "disable", "download", "edit", "enable", "exec", "field-create",
    "field-delete", "field-list", "fork", "get", "import", "install",
    "issues", "jupyter", "link", "list", "lock", "login", "logout", "logs",
    "mark-template", "merge", "pin", "prs", "ready", "refresh", "rename",
    "reopen", "repos", "rerun", "review", "rm", "run", "search", "set",
    "set-default", "setup-git", "ssh", "stop", "sync", "token", "transfer",
    "trusted-root", "unlock", "unarchive", "unlink", "unpin", "upgrade",
    "upload", "verify", "view", "watch",
})
GH_KNOWN_WORDS = GH_TOP_COMMANDS | GH_SUBCOMMANDS


def normalize_api_path(path: str) -> str:
    path = path.split("?", 1)[0].split("#", 1)[0]
    segs = path.split("/")
    out: list[str] = []
    i = 0
    while i < len(segs):
        seg = segs[i]
        if seg == "repos" and i + 2 < len(segs):
            out += ["repos", ":o", ":r"]  # владелец и имя не пишем и здесь
            i += 3
            continue
        if DIGITS_RE.match(seg):
            out.append(":n")
        elif len(seg) >= 7 and SHA_RE.match(seg):
            out.append(":sha")
        else:
            out.append(seg)
        i += 1
    return "/".join(out)


def strip_query(word: str) -> str:
    return word.split("?", 1)[0].split("#", 1)[0]


def api_method_word(value: str) -> str:
    """Метод — только из белого списка HTTP_VERBS; иначе заглушка `<?>`."""
    upper = value.upper()
    return upper if upper in HTTP_VERBS else "<?>"


def api_words(rest: list[str]) -> list[str]:
    """«api МЕТОД ПУТЬ»: только белые методы и путь за барьером API_PATH_RE.

    Значения флагов не пишутся никогда: длинные --flag=val несут значение
    внутри, отдельные — в следующем слове; короткий кластер -abc разбирается
    по буквам, и первая буква-флаг-со-значением съедает остаток кластера
    (-iH X: y, -XPOST, -fbody=x) или следующее слово (-q .x).
    """
    method = None
    path = None
    has_body = False
    k = 1  # само слово api — не путь
    while k < len(rest):
        tok = rest[k]
        if tok == "--":
            k += 1
            continue
        if tok.startswith("--"):
            name, eq, val = tok.partition("=")
            if name == "--method":
                method = api_method_word(val if eq
                                         else (rest[k + 1] if k + 1 < len(rest) else ""))
            elif name in API_VALUE_FLAGS:
                if name in API_BODY_FLAGS:
                    has_body = True
                # значение (внутри или следующим словом) не пишется
            k += 1 if (eq or name in API_BOOL_LONG) else 2
            continue
        if tok.startswith("-") and len(tok) > 1:
            cluster = tok[1:]
            li = 0
            while li < len(cluster):
                ch = cluster[li]
                if ch not in API_SHORT_VALUE:
                    li += 1  # булева буква (-i и т.п.)
                    continue
                if f"-{ch}" in API_BODY_FLAGS:
                    has_body = True
                tail = cluster[li + 1:]
                if tail:  # значение склеено с флагом: -XPOST, -fbody=x
                    if ch == "X":
                        method = api_method_word(tail)
                elif k + 1 < len(rest):  # значение — следующее слово: -iH 'X: y'
                    if ch == "X":
                        method = api_method_word(rest[k + 1])
                    k += 1
                li = len(cluster)  # кластер разобран
            k += 1
            continue
        # позиционное слово: первое либо задаёт метод, либо кандидат в путь
        if path is None:
            upper = tok.upper()
            if method is None and upper in HTTP_VERBS:
                method = upper
            elif API_PATH_RE.fullmatch(strip_query(tok)):
                path = strip_query(tok)
            else:
                path = "<?>"  # не похоже на путь api — заглушка вместо значения
        k += 1
    if method is None:
        method = "POST" if has_body else "GET"
    if path is None:
        return ["api"]
    if path == "<?>":
        return ["api", method, "<?>"]  # заглушка — normalize срежет её по «?»
    return ["api", method, normalize_api_path(path)]


def redact_cmd(args: list) -> str:
    """«pr checks», «run list», «api GET /repos/:o/:r/actions/runs» — без значений."""
    tokens = [a for a in args if isinstance(a, str)]
    i = 0
    # пропустить глобальные флаги gh до подкоманды (repo пишется отдельным полем)
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if tok in ("--repo", "-R"):
            i += 2
            continue
        if tok.startswith("--repo="):
            i += 1
            continue
        if tok in GH_GLOBAL_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    rest = tokens[i:]
    words: list[str] = []
    j = 0
    while j < len(rest) and j < 2 and not rest[j].startswith("-") and rest[j] != "--":
        words.append(strip_query(rest[j]))
        j += 1
    if words and words[0] == "api":
        # api — только метод и нормализованный путь; значения флагов не пишутся
        words = api_words(rest)
    elif len(words) > 1 and words[1] not in GH_KNOWN_WORDS:
        words[1] = "<?>"  # неизвестное второе слово: имя расширения или значение
    return " ".join(words)


def _repo_value(tokens: list, idx: int) -> tuple[str | None, int]:
    """(значение, шаг) для -R/--repo в позиции idx, иначе (None, 0)."""
    tok = tokens[idx]
    if tok in ("--repo", "-R"):
        return (tokens[idx + 1] if idx + 1 < len(tokens) else None), 2
    if tok.startswith("--repo="):
        return tok[7:], 1
    return None, 0


def _basename_if_repo(value: str | None) -> str | None:
    if value and OWNER_NAME_RE.match(value):
        return value.rsplit("/", 1)[-1]
    return "<?>" if value else None


def redact_repo_flag(argv: list) -> str | None:
    """--repo/-R только как настоящий флаг: глобальный до подкоманды или флаг
    подкоманды, который не может быть значением соседнего флага. Пишется
    только basename при формате owner/name, иначе «<?>»."""
    tokens = [a for a in argv if isinstance(a, str)]
    i = 0
    while i < len(tokens):  # глобальные флаги до подкоманды
        tok = tokens[i]
        if tok == "--":
            return None
        value, step = _repo_value(tokens, i)
        if step:
            return _basename_if_repo(value)
        if tok in GH_GLOBAL_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    if i >= len(tokens) or tokens[i] == "api":
        return None  # у gh api нет --repo: всё после api — путь и значения полей
    prev = tokens[i]
    for k in range(i + 1, len(tokens)):
        tok = tokens[k]
        if tok == "--":
            return None
        value, step = _repo_value(tokens, k)
        # флаг без «=» перед нами мог взять это слово своим значением — не верим
        maybe_value = prev.startswith("-") and "=" not in prev and prev != "-"
        if step and not maybe_value:
            return _basename_if_repo(value)
        prev = tok
    return None
