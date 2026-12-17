#!/usr/bin/env python3
"""Бриф ревьюера: порог из одного источника и метка строгого пути (TruthSource #186).

`hw-run review-brief --workdir W --base B --sha S [--level strict|normal] [--json]`
печатает бриф: уровень пути («строгий»|«обычный») с причинами, порог из
config/review-threshold.md этого чекаута и строку «Кандидат» с SHA, базой и командой
диффа. Уровень вычисляется по изменённым путям (`git -C W diff --no-renames --name-only B...S`: при переименовании —
и старый, и новый путь, иначе перенос строгого файла снимал бы строгость)
против config/strict-paths.yaml: совпал glob или слово в пути — строгий (полная
проверка: любой воспроизводимый дефект — возврат). Координатор может только поднять
уровень (--level strict на обычном); понижение (--level normal на строгом) — отказ
с кодом 3 и без брифа (ADR 0001 TruthSource). Ошибка git — код 2 и тоже без брифа:
считать изменения «обычным путём» молча нельзя.

Текст порога и правила лежат в config/ корня этого чекаута — так же, как hw_duties
находит config/regular-duties.yaml. Улучшитель запросов своего текста порога не
держит и ссылается на эту команду. Формат ответа в брифе — та же грамматика, которую
разбирает hw_verdict.parse_verdict: тест подставляет SHA в пример из брифа и
проверяет разбор, чтобы эти два места не разошлись.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path, PurePosixPath

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
THRESHOLD_PATH = REPO_ROOT / "config" / "review-threshold.md"
RULES_PATH = REPO_ROOT / "config" / "strict-paths.yaml"
MAX_REASONS = 10       # причин в брифе не больше: остальное ревьюер увидит в диффе
GIT_TIMEOUT_S = 60.0   # дочерний git всегда под таймаутом
LEVELS = ("strict", "normal")
# Слова пути: части между / _ . - и прочими не-буквами, плюс границы camelCase и после
# аббревиатур (AuthService → auth, service; APIToken → api, token). Слово правил ловит
# слово пути, которое с него НАЧИНАЕТСЯ (payments, authz, tokenCache → token), кроме
# известных ложных друзей — product, author: пропуск строгого пути опаснее лишней
# строгости, поэтому исключения — явный список.
CAMEL_RE = re.compile(r"(?<=[a-zа-яё0-9])(?=[A-ZА-ЯЁ])")
# Граница после аббревиатуры (API|Token) — отдельным проходом, слова добавляются к прежним:
# одна она режет checkAUTHz → aut, hz и getTOKENs → toke, ns (строгость терялась бы, ревью #841).
ACRONYM_RE = re.compile(r"(?<=[A-ZА-ЯЁ])(?=[A-ZА-ЯЁ][a-zа-яё])")
TOKEN_SPLIT_RE = re.compile(r"[^0-9a-zа-яё]+")
FALSE_FRIENDS = frozenset({"product", "products", "productid", "productlist", "producer",
                           "produce", "produced", "author", "authors", "authored", "authorship"})


def path_tokens(path: str) -> set[str]:
    """Слова пути в нижнем регистре, без ложных друзей."""
    raw = TOKEN_SPLIT_RE.split(path.casefold())  # без разбиения camelCase: SandBox → sandbox
    camel_path = CAMEL_RE.sub("_", path)
    camel = TOKEN_SPLIT_RE.split(camel_path.casefold())  # AuthService → auth
    camel += TOKEN_SPLIT_RE.split(ACRONYM_RE.sub("_", camel_path).casefold())  # APIToken → token
    # Слово, начинающееся с ложного друга, не берётся, когда camel его делит: части уже есть
    # (ProductList → productlist → product, list) — иначе каждая правка ProductList.tsx в
    # магазинах шла бы строгим путём. Строчная склейка (productlist.tsx) camel-границ не
    # даёт и возвращается из camel как есть, поэтому склейки ложных друзей — в самом
    # списке (productid, productlist). Слово camel отсекается только точным совпадением
    # с ложным другом, поэтому production, authorization остаются строгими.
    raw_kept = (w for w in raw if not any(w.startswith(f) for f in FALSE_FRIENDS))
    return {w for w in (*raw_kept, *camel) if w and w not in FALSE_FRIENDS}


class BriefError(Exception):
    """Изменения не вычислить или конфиг плох: понятный отказ до брифа (код 2)."""


class LevelDemoted(BriefError):
    """Координатор попросил normal на строгом пути: понижение запрещено (код 3)."""


def load_rules(path: Path = RULES_PATH) -> dict:
    """Правила строгого пути: {paths: [...], words: [...]}, списки непустых строк."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise BriefError(f"правила строгого пути не читаются ({path.name}): {exc}") from exc
    if not isinstance(raw, dict):
        raise BriefError(f"{path.name}: ожидается YAML-объект с ключами paths и words")
    unknown = sorted(set(raw) - {"paths", "words"})
    if unknown:
        raise BriefError(f"{path.name}: неизвестные ключи {', '.join(unknown)}")
    rules: dict[str, list[str]] = {}
    for key in ("paths", "words"):
        value = raw.get(key, [])
        if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
            raise BriefError(f"{path.name}: {key} — список непустых строк")
        rules[key] = value
    return rules


def load_threshold(path: Path = THRESHOLD_PATH) -> str:
    """Текст порога: один источник для ревью hw-run и улучшителя запросов."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BriefError(f"порог ревьюера не читается ({path.name}): {exc}") from exc
    if not text.strip():
        raise BriefError(f"{path.name} пуст: брифа без порога не бывает")
    return text


def changed_paths(workdir: str | Path, base: str, sha: str) -> list[str]:
    """Изменённые пути между base и sha; отказ git — BriefError, молча «обычный» нельзя."""
    argv = ["git", "-C", str(workdir), "-c", "core.quotePath=false",
            "diff", "--no-renames", "--name-only", "-z", f"{base}...{sha}"]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=GIT_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise BriefError(f"git diff не уложился в {GIT_TIMEOUT_S:g} с") from exc
    except OSError as exc:
        raise BriefError(f"git не запустить: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        why = detail[-1][:200] if detail else "без сообщения"
        raise BriefError(f"git diff не выполнился (код {proc.returncode}): {why}")
    return sorted({line for line in proc.stdout.split("\0") if line})


def _glob_hit(path: str, pattern: str) -> bool:
    """Glob по пути: ** — любое число сегментов, включая ноль (Python 3.13 full_match,
    как в CI: .github/workflows/ci.yml)."""
    return PurePosixPath(path).full_match(pattern)


def classify(paths: list[str], rules: dict) -> tuple[str, list[str]]:
    """Уровень пути и причины «путь → правило» (до MAX_REASONS). Для одного пути
    берётся первое совпадение: glob-правила проверяются раньше слова."""
    reasons: list[str] = []
    for path in paths:
        for pattern in rules["paths"]:
            if _glob_hit(path, pattern):
                reasons.append(f"{path} → {pattern}")
                break
        else:
            tokens = path_tokens(path)
            for word in rules["words"]:
                if any(tok.startswith(word.casefold()) for tok in tokens):
                    reasons.append(f"{path} → слово {word}")
                    break
        if len(reasons) >= MAX_REASONS:
            break
    return ("строгий" if reasons else "обычный"), reasons[:MAX_REASONS]


def build_brief(level: str, reasons: list[str], threshold: str, sha: str, base: str) -> str:
    """Текст брифа: уровень и причины, пустая строка, порог, строка кандидата."""
    lines = [f"Путь: {level}", *(f"- {reason}" for reason in reasons), "", threshold.rstrip("\n")]
    lines += ["", f"Кандидат: SHA {sha}, база {base}, дифф: git diff {base}...{sha}"]
    return "\n".join(lines) + "\n"


def compute(workdir: str | Path, base: str, sha: str, level: str | None = None,
            rules_path: Path = RULES_PATH, threshold_path: Path = THRESHOLD_PATH) -> dict:
    """{level, reasons, paths, brief}: вычисленный уровень поверх — решение координатора."""
    if level not in (None, *LEVELS):
        raise BriefError(f"уровень — strict|normal, а не {level!r}")
    rules = load_rules(rules_path)
    paths = changed_paths(workdir, base, sha)
    computed, reasons = classify(paths, rules)
    if level == "normal" and computed == "строгий":
        raise LevelDemoted("понизить строгий путь нельзя: изменённые файлы попали в правила строгого пути")
    if level == "strict" and computed == "обычный":
        computed, reasons = "строгий", ["поднято координатором"]
    return {"level": computed, "reasons": reasons, "paths": paths,
            "brief": build_brief(computed, reasons, load_threshold(threshold_path), sha, base)}


def cmd_brief(workdir: str | Path, base: str, sha: str, level: str | None = None, as_json: bool = False,
              rules_path: Path = RULES_PATH, threshold_path: Path = THRESHOLD_PATH) -> None:
    """Печатает бриф сама: текст по умолчанию, {level, reasons, paths, brief} при --json."""
    out = compute(workdir, base, sha, level=level, rules_path=rules_path, threshold_path=threshold_path)
    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        print(out["brief"], end="")
