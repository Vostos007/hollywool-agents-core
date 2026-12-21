"""Маршрут скилла (шаг 4b/J4, docs/JEV_SYSTEM_ONE.md): по тексту задачи пользователя
Jev выбирает топ-3 скилла и отдаёт их подсказкой агенту (pi — before_agent_start,
Claude Code — хук UserPromptSubmit из skill_route_hook.py).

Детерминированный предфильтр ДО модели (правило «сначала скриптом, модели —
остаток»): пустой/короткий текст, слэш-команда или один `<pasted_content…>` блок —
запроса нет. Недоступность Jev/таймаут — fail-open: top=[], degraded=True,
подсказки нет. Реестр — каталоги с SKILL.md (никакого леджера: источник — сам
SKILL.md, описание из frontmatter `description:`). CLI: rc 0 всегда; ключ —
из окружения OPENROUTER_API_KEY либо один re-exec под обёрткой по флагу --keyed.
"""
import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from orchestration import agents_home, state_paths

from . import client, keyed, rules

BATCH_MAX = 255            # предел Jev: choice не больше 255 вариантов за запрос
PER_BATCH_TOP = 3         # сколько брать из каждого батча в объединение
CANDIDATES_MAX = 5        # потолок кандидатов после слияния батчей
MAX_CRITERIA = 255          # совместимость: константа была публичной, батчи ниже
DESC_MAX_CHARS = 160
TIMEOUT_S = 5               # общий бюджет HTTP маршрута; внешний хук — 8 с
PASTED_RE = re.compile(r"<pasted_content\b.*?</pasted_content>", re.DOTALL)
# Наряд v2 Task 9: автоматика полос — не задача владельца. «Каталог задачи»,
# вердикты, сторож, unlazy-гейты уже несут свой протокол (наряд правит работой),
# совет скилла поверх — шум (замер 07.10: 17 ложных из 18 советов).
LANE_PLUMBING = (
    "[автоматически", "Каталог задачи:", "Сторож координатора", "Координатор:",
    "Координатор (", "COORDINATOR", "Coordinator", "unlazy:", "orca-gc:",
    "Ты полоса", "Ты воркер", "Ты новый воркер", "Ты продолжаешь полосу",
    "You are the", "You are visible", "REVIEWER:", "Владелец сказал",
    "Владелец 0", "Поправка координатора", "Поправка владельца",
)
HOOK_DIRS = ("~/.agents/skills", "~/.pi/agent/skills", "./.agents/skills")
# Каталоги реестра как у pi-хука (pi_jev.ts): global + pi + проект. ~/.claude/skills
# остался только совместимости — роутер обязан видеть те же скиллы, что агент.
SELECTIONS_LOG = "skill_selections.jsonl"  # журнал исходов (a) хука
SELECTIONS_DAYS = 7         # окно --stats: это читает skill-health


@dataclass
class Route:
    top: list = field(default_factory=list)   # [(имя скилла, p)] по убыванию p
    degraded: bool = False
    reason: str = ""
    need: float = 0.0        # noul «нужен ли скилл» (stage 1, наряд v2)
    confirm: float = 0.0     # подтверждение победителя (stage 2, Task 6 плана)


def prefiltered(prompt: str) -> bool:
    """Короткий, пустой, слэш-команда или один сплошной pasted-блок — модели не нужен."""
    if not prompt or len(prompt) < rules.SKILL_ROUTE_MIN_PROMPT or prompt.startswith("/"):
        return True
    if prompt.startswith(LANE_PLUMBING):
        return True
    return len(PASTED_RE.sub("", prompt)) < rules.SKILL_ROUTE_MIN_PROMPT


def _description(skill_md: Path, fallback: str) -> str:
    """Описание из frontmatter `description:` (≤ 160 знаков); нет — имя каталога."""
    try:
        text = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return fallback
    if not text.startswith("---"):
        return fallback
    for line in text.splitlines()[1:]:
        if line.strip() == "---":
            break
        if line.startswith("description:"):
            value = line.split(":", 1)[1].strip().strip("\"'")[:DESC_MAX_CHARS]
            return value or fallback
    return fallback


DESC_FULL_CHARS = 500      # полное описание для stage 2 (наряд v2 Task 6)
BODY_PREFIX_CHARS = 300    # и начало тела SKILL.md — progressive disclosure
PATHS: dict = {}           # {имя: Path(SKILL.md)} — пишет skill_registry()


def skill_registry(dirs=None) -> dict:
    """{имя: описание} по каталогам с SKILL.md (симлинки разыменуются).

    dirs по умолчанию — $JEV_SKILL_DIRS (разделитель «:») или
    [~/.claude/skills, <cwd>/.claude/skills]. Попутно заполняет PATHS для
    stage 2 (полные описания). Реестр не режется: батчи в route().
    """
    if dirs is None:
        env = os.environ.get("JEV_SKILL_DIRS")
        dirs = [Path(p) for p in env.split(":") if p] if env \
            else [Path(d).expanduser() for d in HOOK_DIRS]
    registry: dict = {}
    for directory in dirs:
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                if not entry.is_dir() or not (entry / "SKILL.md").is_file():
                    continue
                registry.setdefault(entry.name, _description(entry / "SKILL.md", entry.name))
                PATHS.setdefault(entry.name, entry / "SKILL.md")
            except OSError:
                continue
    return registry


def _batches(registry: dict, prompt: str):
    """Реестр кусками ≤ BATCH_MAX: Jev видит ВСЕ скиллы (наряд v2 Task 4);
    порядок имён — детерминированное перемешивание (Task 5, jaggedness #8)."""
    names = _seed_order(list(registry), prompt)
    for i in range(0, len(names), BATCH_MAX):
        yield {name: registry[name] for name in names[i:i + BATCH_MAX]}


def _seed_order(names: list, prompt: str) -> list:
    """Порядок вариантов от sha256(промпт): воспроизводимо и не по алфавиту
    (jaggedness #8: choice смещён к первому варианту списка)."""
    import hashlib
    digest = hashlib.sha256(prompt.encode("utf-8")).digest()
    return sorted(names, key=lambda n: (hashlib.sha256(digest + n.encode("utf-8")).digest(), n))


def _full_desc(name: str, registry: dict) -> str:
    """Полное описание + начало тела SKILL.md (progressive disclosure cookbook):
    stage 1 ранжирует по короткой строке, stage 2 перечитывает подробно."""
    text = str(registry.get(name, ""))[:DESC_FULL_CHARS]
    md = PATHS.get(name)
    if md is not None:
        try:
            body = md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            body = ""
        if body:
            text += f"\nopening: {body[:BODY_PREFIX_CHARS]}"
    return text


def _recheck(prompt, candidates, registry, *, backend, timeout=TIMEOUT_S):
    """Stage 2 (cookbook «Skill suggestion»): choice по ≤CANDIDATES_MAX кандидатам
    с полными описаниями + noul «действительно подходит?» на каждого; может
    отклонить всех. Возврат (имя, p, fits)."""
    from . import registry as jev_registry
    questions = _recheck_questions(candidates, registry)
    answers, _usage = jev_registry.ask(
        "skill_route", prompt, questions, backend=backend, timeout=timeout)
    pick = answers["recheck"]["choice"]
    p = float(answers["recheck"]["probabilities"][pick])
    fits = client.answer_value(answers, f"fits_{pick}")
    return pick, p, fits


def _recheck_questions(candidates, registry):
    criteria = {name: _full_desc(name, registry) for name, _ in candidates}
    questions = {"recheck": {"type": "choice",
                             "instructions": rules.SKILL_ROUTE_RECHECK["instructions"],
                             "criteria": criteria}}
    questions.update({
        f"fits_{name}": {
            "type": "noul",
            "instructions": f"Skill `{name}` truly fits the task in the state.",
            "true_when": "its description matches what the task asks for",
            "false_when": "it is about something else",
        } for name in criteria})
    return questions


CACHE_TTL_S = 7 * 24 * 3600   # TTL записи кэша маршрута (наряд v2 Task 7)
CACHE_MAX_ENTRIES = 1000


def _cache_path() -> Path:
    """Журнал кэша — рядом с jev_cost.jsonl (orchestration/state)."""
    return Path(__file__).resolve().parents[1] / "state" / "skill_route_cache.json"


def _cache_key(prompt: str, registry: dict, backend: str = "real") -> str:
    """Отпечаток «промпт + реестр + правила + бэкенд»: смена любого — другой ключ.
    Бэкенд в ключе: mock-ответ не подменяет real-калибровку (review P1)."""
    import hashlib
    roster = hashlib.sha256("\n".join(f"{k}\t{v}" for k, v in sorted(registry.items()))
                            .encode("utf-8")).hexdigest()[:16]
    probe = rules.skill_route_question({"__probe__": "x"}) | rules.skill_route_need_question()
    stage_two = _recheck_questions([(name, 0.0) for name in sorted(registry)], registry)
    rules_fp = hashlib.sha256(json.dumps([probe, stage_two], sort_keys=True,
                                        ensure_ascii=False).encode("utf-8")).hexdigest()
    thresholds = f"{rules.NEED_SKILL_THRESHOLD}/{rules.CONFIRM_THRESHOLD}"
    return hashlib.sha256(f"{prompt}\n{roster}\n{rules_fp}\n{thresholds}\n{backend}"
                          .encode("utf-8")).hexdigest()


def _cache_read(key: str):
    """Route из кэша или None; битый/просроченный файл — просто нет попадания."""
    import time
    try:
        data = json.loads(_cache_path().read_text(encoding="utf-8"))
        rec = data.get(key)
        if not isinstance(rec, dict):
            return None
        if time.time() - float(rec.get("ts", 0)) > CACHE_TTL_S:
            return None
        return Route(top=[(str(n), float(p)) for n, p in rec.get("top", [])],
                     degraded=False, reason=str(rec.get("reason", "")),
                     need=float(rec.get("need", 0.0)), confirm=float(rec.get("confirm", 0.0)))
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _cache_write(key: str, route: Route) -> None:
    """Атомарно (tmp + os.replace); ≤CACHE_MAX_ENTRIES свежих по ts."""
    import time
    path = _cache_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[key] = {"ts": time.time(), "top": [list(pair) for pair in route.top],
                 "reason": route.reason, "need": route.need, "confirm": route.confirm}
    if len(data) > CACHE_MAX_ENTRIES:
        for k, _ in sorted(data.items(), key=lambda kv: kv[1].get("ts", 0))[:len(data) - CACHE_MAX_ENTRIES]:
            data.pop(k, None)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass  # кэш не распоряжается запросом


def route(prompt: str, registry: dict, *, backend: str | None = None) -> Route:
    """Максимум один подтверждённый скилл: батчи + гейт + stage 2 + кэш (v2)."""
    if prefiltered(prompt):
        return Route([], False, "предфильтр")
    cache_key = _cache_key(prompt, registry, backend or os.environ.get("JEV_BACKEND", "real"))
    cached = _cache_read(cache_key)
    if cached is not None:
        return cached
    try:
        from . import registry as jev_registry
        deadline = time.monotonic() + TIMEOUT_S

        def remaining():
            budget = deadline - time.monotonic()
            if budget <= 0:
                raise client.JevUnavailable("skill route deadline exceeded")
            return budget

        need = 0.0
        union = []
        for part in _batches(registry, prompt):
            answers, _usage = jev_registry.ask(
                "skill_route", prompt, rules.skill_route_question(part),
                backend=backend, timeout=remaining())
            need = max(need, client.answer_value(answers, "need_skill"))
            probs = answers["skill_route"]["probabilities"]
            scored = [(str(name), float(p)) for name, p in probs.items()
                      if not isinstance(p, bool) and isinstance(p, (int, float))
                      and 0.0 <= float(p) <= 1.0]
            union.extend(sorted(scored, key=lambda kv: (-kv[1], kv[0]))[:PER_BATCH_TOP])
    except client.JevUnavailable as exc:
        from . import fallback
        return fallback.apply("skill_route", exc)
    need = need or 0.0
    if need < rules.NEED_SKILL_THRESHOLD:
        verdict = Route([], False, "скилл не нужен", need=need)
        _cache_write(cache_key, verdict)
        return verdict
    union.sort(key=lambda kv: (-kv[1], kv[0]))
    if not union:
        return Route([], False, "кандидатов нет", need=need)
    try:
        pick, p, fits = _recheck(prompt, union[:CANDIDATES_MAX], registry,
                                backend=backend, timeout=remaining())
    except client.JevUnavailable as exc:
        from . import fallback
        return fallback.apply("skill_route", exc)
    # CONFIRM гейтит fits-noul («действительно подходит»); p — choice-вероятность
    # среди ≤5 кандидатов, она размазана и в гейт не идёт (замер 07.10: p≥0.8
    # недостижим, победитель честный умирал на нём).
    if fits >= rules.CONFIRM_THRESHOLD:
        verdict = Route([(pick, p)], False, "", need=need, confirm=fits)
    else:
        verdict = Route([], False, "stage 2 отклонил", need=need, confirm=fits)
    _cache_write(cache_key, verdict)
    return verdict


def _reexec_with_key(argv: list) -> bool:
    """Ключа в окружении нет: один перезапуск себя под обёрткой (jev/keyed),
    stdin — насквозь. True — перезапуск состоялся и ответил (rc 0, stdout есть);
    отказ обёртки — причина в stderr, вызывающий работает сам."""
    proc = keyed.reexec_with_key(
        ["-m", "orchestration.jev.skill_route", *argv], timeout=60)
    if proc is None:
        return False
    if proc.returncode == 0 and proc.stdout.strip():
        sys.stdout.write(proc.stdout)
        return True
    reason = (f"обёртка ключа: rc {proc.returncode}" if proc.returncode != 0
              else "ответ обёртки не JSON")
    print(f"skill_route: {reason}, работаю без ключа", file=sys.stderr)
    return False


def _selections_log() -> Path:
    """Журнал выборов хука: тот же project_dir(дом), куда пишет hook."""
    anchor = agents_home.resolve() or Path.cwd()
    return state_paths.project_dir(anchor) / SELECTIONS_LOG


def selections_stats(*, days: int = SELECTIONS_DAYS,
                     now: datetime | None = None) -> dict:
    """Выборы за `days` дней: {skill: число}, только исходы (a) из журнала."""
    now = now or datetime.now(timezone.utc)
    counts: dict = {}
    try:
        lines = _selections_log().read_text(encoding="utf-8").splitlines()
    except OSError:
        return counts
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        try:
            ts = datetime.fromisoformat(str(row.get("ts", "")))
        except ValueError:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if now - ts <= timedelta(days=days) and row.get("skill"):
            counts[str(row["skill"])] = counts.get(str(row["skill"]), 0) + 1
    return counts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prompt", required=False, default=None,
                        help="текст задачи или - для stdin")
    parser.add_argument("--json", action="store_true", help="маршрут одним JSON")
    parser.add_argument("--stats", action="store_true",
                        help=f"выборы по скиллам за {SELECTIONS_DAYS} дней из журнала хука")
    parser.add_argument("--backend", choices=("real", "mock"), default=None,
                        help="real (умолчание, JEV_BACKEND=mock в окружении) или mock")
    parser.add_argument("--keyed", action="store_true",
                        help="нет ключа в окружении — один перезапуск под обёрткой ключа")
    args = parser.parse_args(argv)
    if args.stats:
        counts = selections_stats()
        total = sum(counts.values())
        if args.json:
            print(json.dumps({"days": SELECTIONS_DAYS, "total": total,
                              "skills": counts}, ensure_ascii=False))
            return 0
        if counts:
            for name, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
                print(f"{name}: {n}")
        print(f"всего: {total} за {SELECTIONS_DAYS} дней")
        return 0
    if args.prompt is None:
        parser.error("--prompt обязателен без --stats")
    backend = args.backend or os.environ.get("JEV_BACKEND", "real")
    # Ключ подводит один re-exec ДО чтения stdin (ночь читает его в дочернем);
    # для литерального --prompt предфильтр раньше ключа — обёртка не поднимается
    # для коротких текстов (как guard.py, review B:3).
    literal = None if args.prompt == "-" else args.prompt
    if args.keyed and backend == "real" and not os.environ.get("OPENROUTER_API_KEY") \
            and (literal is None or not prefiltered(literal)) \
            and _reexec_with_key([a for a in (argv if argv is not None else sys.argv[1:])
                                  if a != "--keyed"]):
        return 0
    prompt = sys.stdin.read() if args.prompt == "-" else args.prompt
    result = route(prompt, skill_registry(), backend=args.backend)
    if args.json:
        print(json.dumps({"top": [[name, p] for name, p in result.top],
                          "degraded": result.degraded, "reason": result.reason,
                          "need": result.need, "confirm": result.confirm},
                         ensure_ascii=False))
        return 0
    if result.top:
        line = ", ".join(f"{name} ({p:.2f})" for name, p in result.top)
        print(f"jev-route: {line}")
    else:
        print(f"jev-route: —  ({result.reason})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
