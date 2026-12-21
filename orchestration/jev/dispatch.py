"""Local worker/reviewer selection and durable lane admission.

The roster, launch-policy allowlist, role, cost permission, availability, limits
and dossier exclusions determine eligibility. Selection ranks declared task fit,
cost class, role priority and registry order. No TypeSafe/Jev/network request,
credential lookup or key-wrapper subprocess occurs on this path. JEV_PI remains
off; JEV_BACKEND does not reactivate it. Explicit remote backend requests refuse.

Legacy CLI names and JSON fields remain compatible: probabilities is empty,
model_call is false and selection cost is zero (not worker execution cost).
Admission bindings, resource reservations, live model proof and independent
acceptance remain separate requirements; selection is not launch authorization.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

try:  # соседи по orchestration/ при прямом запуске
    import agents_home
    import launch_menu
    import state_paths
    import temp_records
    import model_limits
except ImportError:  # импорт как orchestration.* из тестов
    from orchestration import agents_home, launch_menu, state_paths, temp_records, model_limits

from . import client, keyed, rules

# Наряд refactor/model-limits-store: хранилище лимитов моделей живёт в
# orchestration/model_limits.py — движок hw-run импортирует его без Jev. Здесь
# прежние имена: существующие вызовы dispatch.mark и подмены в тестах
# (monkeypatch.setattr(dispatch, "mark")) работают как раньше.
LIMITS_RELATIVE = model_limits.LIMITS_RELATIVE
limits_path = model_limits.limits_path
_limits = model_limits.load_limits
_write_atomic = model_limits.write_atomic
_locked_limits_update = model_limits.locked_limits_update
mark = model_limits.mark
unmark = model_limits.unmark

DISPATCH_MIN_P = 0.5          # ниже — слабый выбор не исполняется
TIMEOUT_S = 20                # бюджет одного choice-запроса
REEXEC_TIMEOUT_S = 90         # потолок перезапуска под обёрткой ключа
COST_LOG_RELATIVE = Path("orchestration/state/jev_cost.jsonl")
PAID_ALLOWANCE = "платно разрешено"   # слово наряда, открывающее cost: paid
DECISION_SCHEMA = 1           # версия записи решения допуска
ADMISSIONS_RELATIVE = Path("state/admissions")

DISPATCH_INSTRUCTIONS = (
    "The state is a task brief for a coding agent. Which worker fits it best "
    "given the descriptions: cheap/free workers for small bounded tasks, "
    "mid-cost only when the brief needs architecture, security or a large "
    "multi-file change. " + rules.DISPATCH_PRIORITY_NOTE
)

REVIEW_INSTRUCTIONS = (
    "The state is a task brief for a coding agent. Which reviewer fits it "
    "best as an independent reviewer of the finished result: reviewers strong "
    "on money, secrets and irreversible changes for such tasks, cheap "
    "everyday reviewers for small diffs. " + rules.DISPATCH_PRIORITY_NOTE
)

# Дом агентов по умолчанию: AGENTS_HOME, затем лестница agents_home (наряд
# jev-one-source) — тот же порядок, что у relay и шимов.
_ROSTER_PARSER = None


@dataclass
class Verdict:
    worker: str | None
    probabilities: dict = field(default_factory=dict)
    excluded: dict = field(default_factory=dict)
    cost_usd: float = 0.0
    degraded: bool = False
    reason: str = ""
    model_call: bool = False   # choice-запрос действительно уходил (mock тоже)


@dataclass
class Decision:
    """Решение допуска полосы (наряд unit 2): один путь для auto и явного воркера.

    Явный запрос — ограничение: отказ называет причину, другого воркера не
    подставляем. Поля probabilities/excluded/cost_usd/degraded наследуют смысл
    Verdict диспетчера (auto-маршрут), binding — идентичность решения.
    """
    admitted: bool
    worker: str | None = None
    reviewer: str | None = None
    probabilities: dict = field(default_factory=dict)
    excluded: dict = field(default_factory=dict)
    cost_usd: float = 0.0
    degraded: bool = False
    reason: str = ""
    model_call: bool = False
    binding: dict = field(default_factory=dict)
    decision_id: str = ""
    created_at: str = ""
    path: Path | None = None


def _roster_parser():
    """Парсер roster.yaml — install/roster.py этого чекаута (второй копии не заводим)."""
    global _ROSTER_PARSER
    if _ROSTER_PARSER is None:
        source = Path(__file__).resolve().parents[2] / "install" / "roster.py"
        spec = importlib.util.spec_from_file_location("hollywool_agents_roster", source)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _ROSTER_PARSER = module
    return _ROSTER_PARSER


def _roster_models(home: Path) -> list[dict]:
    """Записи моделей реестра в порядке файла; битый реестр — RuntimeError."""
    try:
        data = _roster_parser().load_roster(Path(home) / "roster.yaml")
    except OSError as exc:
        raise RuntimeError(f"реестр {Path(home) / 'roster.yaml'} не читается: {exc}") from exc
    except Exception as exc:  # RosterError парсера
        raise RuntimeError(f"реестр {Path(home) / 'roster.yaml'} не разбирается: {exc}") from exc
    models = data.get("models") if isinstance(data, dict) else None
    return models if isinstance(models, list) else []


def _limit_reason(model_id: str, limits: dict, now: datetime) -> str | None:
    """«лимит до HH:MM», если until в будущем; None — лимита нет, истёк или битый."""
    raw = limits.get(model_id)
    if not isinstance(raw, dict):
        return None
    try:
        until = datetime.fromisoformat(raw["until"])
    except ValueError:
        return None
    if until.tzinfo is None:
        until = until.astimezone()
    if until <= now:
        return None
    return f"лимит до {until.strftime('%H:%M')}"


TASK_TYPE_RE = re.compile(
    r"^\s*(?:task\s*type|тип\s*задачи|тип)\s*:\s*(.+?)\s*$", re.IGNORECASE)
DOSSIER_BLOCK_CAP = 2000
DOSSIER_LINE_CAP = 120


def _declared_task_type(brief_text: str | None) -> str | None:
    """Тип задачи из наряда: строка «Task type: …» / «Тип задачи: …»; None — нет."""
    for line in (brief_text or "").splitlines():
        match = TASK_TYPE_RE.match(line)
        if match:
            value = match.group(1).strip().lower()
            if value:
                return value
    return None


def _dossier_entries(home) -> dict:
    """Досье дома или пусто: нет файла/битое — исключения не применяем, не падаем."""
    try:
        from . import dossier
    except ImportError:
        return {}
    try:
        return dossier.load(Path(home))
    except (dossier.DossierError, OSError, RuntimeError, ValueError):
        return {}


def _not_for_reason(entry, task_type: str | None) -> str | None:
    """Причина исключения по ``not_for`` досье; None — нет совпадения/типа."""
    if not task_type or entry is None:
        return None
    for item in entry.not_for:
        normalized = item.strip().lower()
        if normalized and (normalized in task_type or task_type in normalized):
            return f"досье not_for: {item}"
    return None


def _dossier_block(home, ids, now: datetime | None = None, role: str = "worker") -> str:
    """Компактный блок досье для state Jev: id · priority · fit · not_for · улика.

    ≤120 знаков на модель, весь блок ≤2000. Текст улик не входит — только даты;
    окно ×3 показывается пометкой peak. Нет досье — пустая строка. Роль задаёт
    приоритет реестра: w<N> воркера, r<N> проверяющего (наряд jev-dispatch-fix:
    досье используется для обеих ролей).
    """
    try:
        from . import dossier
        entries = dossier.load(Path(home))
    except (ImportError, OSError, RuntimeError, ValueError):
        return ""
    if not entries:
        return ""
    try:
        index = _roster_index(Path(home))
    except RuntimeError:
        index = {}
    lines = []
    for mid in ids:
        entry = entries.get(mid)
        if entry is None:
            continue
        priority = _role_priority(index.get(mid, {}), role)
        prio = "—" if priority == 99 else f"{role[0]}{priority}"
        last = max((row.date for row in entry.evidence), default="—")
        peak = " · peak ×3" if dossier.peak_now(entry, now) == 3 else ""
        line = (f"{mid} · {prio} · fit: {', '.join(entry.fit) or '—'} · "
                f"not_for: {', '.join(entry.not_for) or '—'} · {last}{peak}")
        lines.append(line[:DOSSIER_LINE_CAP])
    if not lines:
        return ""
    return ("Модели (досье):\n" + "\n".join(lines))[:DOSSIER_BLOCK_CAP]


def menu(brief_text: str, *, home, role: str = "worker",
         now: datetime | None = None) -> tuple[dict, dict]:
    """(options, excluded): меню строит код, не модель.

    options — {id: «note (или «без описания»); cost: …»} в порядке реестра;
    excluded — {id: причина}, каждая причина своей строкой формата CLI.
    Правила наряда: роль в can (worker|reviewer, наряд jev-dispatch-fix);
    есть строка в launch_menu.LAUNCH; CLI запуска на PATH; нет действующего
    лимита; cost: paid только со словом «платно разрешено» в наряде; модель с
    status: disabled в models.yaml исключена причиной реестра, с auto_pick: false —
    не в авто-меню (явный запрос проходит). Наряд agents-model-dossier: модель, у которой ``not_for``
    досье называет объявленный тип задачи наряда, — жёсткое исключение до
    вопроса Jev.
    """
    home = Path(home)
    limits = _limits(home)
    now = now or datetime.now(timezone.utc)
    options: dict[str, str] = {}
    excluded: dict[str, str] = {}
    dossier_entries = _dossier_entries(home)
    task_type = _declared_task_type(brief_text)
    for model in _roster_models(home):
        mid = model.get("id") if isinstance(model, dict) else None
        if not isinstance(mid, str):
            continue
        if role not in (model.get("can") or []):
            continue
        reason = _worker_gate_reason(model, brief_text, home=home, limits=limits, now=now)
        if reason is not None:
            excluded[mid] = reason
            continue
        not_for = _not_for_reason(dossier_entries.get(mid), task_type)
        if not_for is not None:
            excluded[mid] = not_for
            continue
        no_pick = _registry_ids_no_auto_pick(model)
        if no_pick:
            excluded[mid] = f"{no_pick}: auto_pick: false в models.yaml — только по явной просьбе"
            continue
        note = model.get("note") or "без описания"
        options[mid] = f"{note}; cost: {model.get('cost')}"
    return options, excluded


_MODEL_REGISTRY = None


def _model_registry():
    """orchestration/model_registry.py этого чекаута — единый канон статусов моделей."""
    global _MODEL_REGISTRY
    if _MODEL_REGISTRY is None:
        source = Path(__file__).resolve().parents[1] / "model_registry.py"
        spec = importlib.util.spec_from_file_location("model_registry_module", source)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _MODEL_REGISTRY = module
    return _MODEL_REGISTRY


_LAUNCH_MODEL = re.compile(r"(?:--model|-m)[ =](\S+)")


def _registry_routes(model: dict) -> list[tuple[str, str]]:
    """Модели, которые запускает запись реестра ролей: модель из её launch (--model / -m) и
    модель по умолчанию её hw_run-блока. Сопоставление явное: по id записи и по proof
    (подпись на экране) ничего не решается."""
    routes: list[tuple[str, str]] = []
    mid = model.get("id")
    launch = launch_menu.LAUNCH.get(mid) if isinstance(mid, str) else None
    found = _LAUNCH_MODEL.search(launch[0]) if launch else None
    if found:
        routes.append((found.group(1), launch_menu.launch_client(launch[0])))
    block = model.get("hw_run")
    if isinstance(block, dict) and isinstance(block.get("default_model"), str):
        spec = (block.get("models") or {}).get(block["default_model"])
        default = spec.get("id") if isinstance(spec, dict) and isinstance(spec.get("id"), str) \
            else block["default_model"]
        cli = block.get("cli")
        if not isinstance(cli, str) or not cli:
            return routes + [(default, "")]
        if (default, cli) not in routes:
            routes.append((default, cli))
    return routes


def _registry_ids(model: dict) -> list[str]:
    return [mid for mid, _runtime in _registry_routes(model)]


def _registry_gate_reason(model: dict, *, allow_paid: bool = False) -> str | None:
    """Причина отказа по models.yaml: модель неизвестна, выключена, денежный маршрут, реестр не
    читается или модель записи определить нельзя. None — все её модели известны и включены."""
    registry = _model_registry()
    routes = _registry_routes(model)
    if not routes:
        return "модель записи не определена (нет --model в launch и hw_run.default_model)"
    for mid, runtime in routes:
        try:
            registry.check(mid, runtime, allow_paid=allow_paid)
        except registry.ModelRefused as exc:
            return exc.message
        except registry.RegistryError as exc:
            return f"реестр моделей не читается: {exc}"
    return None


def _registry_ids_no_auto_pick(model: dict) -> str | None:
    """Модель записи с auto_pick: false в models.yaml (в авто-меню не ставится); иначе None."""
    registry = _model_registry()
    for mid in _registry_ids(model):
        try:
            if not registry.auto_pick(mid):
                return mid
        except registry.RegistryError:
            return None
    return None


def _worker_gate_reason(model: dict, brief_text: str | None, *, home, limits: dict,
                        now: datetime) -> str | None:
    """Почему модель НЕ может быть воркером; None — может.

    Один источник правил для меню (auto) и явного запроса (наряд unit 2):
    гейт, выведенный из меню, и гейт допуска — один и тот же код, поэтому
    «явный воркер обходит политику» невозможен без правки этой функции.
    brief_text=None не даёт разрешения на платный маршрут реестра.
    """
    mid = model.get("id")
    if isinstance(mid, str) and mid.startswith("openrouter"):
        # Наряд lanes-B (B3, владелец 21.09): OpenRouter не зовём никогда.
        return "openrouter запрещён (владелец 21.09)"
    if mid not in launch_menu.LAUNCH:
        return "запуск не описан (нет launch: в roster.yaml)"
    issues = launch_menu.launch_policy_issues(launch_menu.LAUNCH[mid][0])
    if issues:
        return "unsafe launch route: " + "; ".join(issues)
    cli = launch_menu.launch_client(launch_menu.LAUNCH[mid][0])
    if shutil.which(cli) is None:
        return f"CLI {cli} не на PATH"
    limit = _limit_reason(mid, limits, now)
    if limit is not None:
        return limit
    if model.get("deprecated"):
        return "deprecated в реестре"
    if model.get("available") is False:
        return "недоступна в реестре (available: false)"
    allow_paid = brief_text is not None and PAID_ALLOWANCE.casefold() in brief_text.casefold()
    off = _registry_gate_reason(model, allow_paid=allow_paid)
    if off is not None:
        return off
    if brief_text is not None and model.get("cost") == "paid" \
            and PAID_ALLOWANCE.casefold() not in brief_text.casefold():
        return f"cost: paid — нужно «{PAID_ALLOWANCE}» в наряде"
    return None


# Порядок предпочтения (наряд agents-model-dossier, владелец 21.09 23:50):
# умолчаний нет, только приоритеты. priority.<роль> — место среди равных
# (1 = первый), затем стоимость; дешёвые/бесплатные первыми, дорогие и paid —
# последними. Роль без priority или с ним вне словаря — после всех
# приоритетных (99), затем по стоимости. Приоритет весом не служит: модель
# отфильтрована до сортировки (наряд agents-roster-default-reviewer).
_COST_RANK = {"free": 0, "cheap": 0, "mid": 1, "expensive": 2, "paid": 2}


def _role_priority(model: dict, role: str) -> int:
    """Приоритет роли из ``priority`` реестра; нет/некорректен — 99 (после всех)."""
    priority = model.get("priority")
    value = priority.get(role) if isinstance(priority, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        return 99
    return value


def _preference_key(model: dict, role: str) -> tuple[int, int]:
    return (
        _role_priority(model, role),
        _COST_RANK.get(model.get("cost"), 3),
    )


def available(home, role: str, now: datetime | None = None, *,
              brief_text: str | None = None) -> tuple[list[str], dict[str, str]]:
    """Доступные модели роли СЕЙЧАС (наряд agents-brief-template-and-dynamic-models):
    роль в can, запись запуска в LAUNCH, CLI на PATH, без живого лимита
    worker_limits.json (temp_records), не deprecated и не available: false.
    Возврат — (ids в порядке предпочтения реестра, {id: почему исключена}).

    Записей мёртвого провайдера пастух в state/ не пишет (детект есть, записи
    нет) — проверять нечего, формат не выдумываем; когда запись появится,
    её фильтр встаёт сюда перед возвратом.
    """
    home = Path(home)
    now = now or datetime.now(timezone.utc)
    limits = _limits(home)
    ok: list[tuple[tuple[int, int], int, str]] = []
    excluded: dict[str, str] = {}
    for index, model in enumerate(_roster_models(home)):
        if not isinstance(model, dict):
            continue
        mid = model.get("id")
        if not isinstance(mid, str) or role not in (model.get("can") or []):
            continue
        reason = _worker_gate_reason(model, brief_text, home=home, limits=limits, now=now)
        if reason is not None:
            excluded[mid] = reason
            continue
        ok.append((_preference_key(model, role), index, mid))
    ok.sort()
    return [mid for _, _, mid in ok], excluded


def choose_reviewer_verdict(home, worker: str | None, *, preferred: str | None = None,
                            now: datetime | None = None, brief_text: str | None = None,
                            backend: str | None = None,
                            ) -> tuple[str | None, dict[str, str], Verdict | None]:
    """Select an eligible independent reviewer locally; revalidate preferred choices.

    Current limits, task exclusions and the safe launch contract apply before
    retaining a preferred reviewer. Multiple candidates use the same local rank.
    """
    if backend not in (None, "local", "mock"):
        return None, {}, Verdict(None, {}, {}, 0.0, True, "external selection disabled")
    now = now or datetime.now(timezone.utc)
    reviewers, excluded = available(home, "reviewer", now, brief_text=brief_text)
    eligible, task_excluded = menu(brief_text or "", home=home, role="reviewer", now=now)
    excluded.update(task_excluded)
    reviewers = [mid for mid in reviewers if mid in eligible]
    family = (worker or "").split("-")[0]
    independent = [
        model for model in reviewers
        if model != worker and (not family or model.split("-")[0] != family)
    ]
    for model in reviewers:
        if model not in independent:
            excluded.setdefault(
                model,
                "совпадает с воркером — нет независимости"
                if model == worker
                else f"семья воркера ({family}) — нет независимости",
            )
    if preferred in independent:
        return preferred, excluded, None
    if preferred:
        excluded.setdefault(preferred, "недоступен к моменту проверки")
    if not independent:
        return None, excluded, None
    if len(independent) == 1:
        return independent[0], excluded, None
    options = _reviewer_options(home, independent)
    verdict = dispatch(brief_text or "", home=home, role="reviewer",
                       options=options, excluded=excluded,
                       backend=backend, now=now)
    return verdict.worker, excluded, verdict


def _reviewer_options(home, ids: list[str]) -> dict:
    """{id: «note; cost: …»} меню проверяющих — в порядке предпочтения."""
    index = {m.get("id"): m for m in _roster_models(home) if isinstance(m, dict)}
    options: dict[str, str] = {}
    for mid in ids:
        model = index.get(mid, {})
        note = model.get("note") or "без описания"
        options[mid] = f"{note}; cost: {model.get('cost')}"
    return options


def choose_reviewer(home, worker: str | None, preferred: str | None = None,
                    now: datetime | None = None) -> tuple[str | None, dict[str, str]]:
    """Choose a reviewer from current facts at review time.

    Lane admission can happen hours before RESULT.  Limits and provider
    availability are therefore re-read when the reviewer terminal is actually
    needed.  A still-available preferred reviewer wins; otherwise the choice
    uses the deterministic local rank when more than one candidate remains.
    """
    chosen, excluded, _verdict = choose_reviewer_verdict(
        home, worker, preferred=preferred, now=now)
    return chosen, excluded


def _policy_refusal(worker: str) -> str | None:
    """Жёсткий отказ по имени только для денег: openrouter не зовём никогда (владелец 21.09).
    Остальное решает реестр (status, auto_pick) и лимиты; прежнее правило «запасной» снято."""
    if worker.startswith("openrouter"):
        return "openrouter запрещён (владелец 21.09)"
    return None


def dispatch_question(options: dict, role: str = "worker") -> dict:
    """Один choice-вопрос по меню; форма — criteria-запись (client._checked).

    Инструкции по роли: воркер — DISPATCH_INSTRUCTIONS, проверяющий —
    REVIEW_INSTRUCTIONS (наряд jev-dispatch-fix: один клиент Jev, роль —
    параметр, без второго клиента).
    """
    return {
        "dispatch": {
            "type": "choice",
            "instructions": DISPATCH_INSTRUCTIONS if role == "worker"
            else REVIEW_INSTRUCTIONS,
            "criteria": dict(options),
        }
    }


def _local_rank(home, options: dict, brief_text: str, role: str) -> list[str]:
    """Task fit, economics, existing role priority, then stable registry order.

    Fit is a declared task-type/dossier match, not inferred model capability.
    Stale dossier evidence never promotes a model. No desired-model IDs here.
    """
    index = _roster_index(Path(home))
    entries = _dossier_entries(home)
    task_type = _declared_task_type(brief_text)
    order = {mid: n for n, mid in enumerate(index)}

    def key(mid):
        entry = entries.get(mid)
        fit = bool(task_type and entry and not entry.stale and any(
            item.strip().lower() and (item.strip().lower() in task_type
                                     or task_type in item.strip().lower())
            for item in entry.fit))
        model = index[mid]
        return (not fit, _COST_RANK.get(model.get("cost"), 3),
                _role_priority(model, role), order[mid])

    return sorted(options, key=key)


def dispatch(brief_text: str, *, home, role: str = "worker",
             options: dict | None = None, excluded: dict | None = None,
             backend: str | None = None, now: datetime | None = None) -> Verdict:
    """Deterministic local selection; no external model or credential access.

    Legacy JEV_BACKEND environment does not reactivate routing. Explicit remote
    backends are refused. `mock` remains a local-only compatibility spelling.
    Supplied options may narrow the eligible menu, never expand it.
    """
    excluded = dict(excluded or {})
    if backend not in (None, "local", "mock"):
        return Verdict(None, {}, excluded, 0.0, True, "external selection disabled")
    try:
        eligible, rejected = menu(brief_text, home=home, role=role, now=now)
        excluded.update(rejected)
        if options is not None:
            for mid in options:
                if mid not in eligible:
                    excluded.setdefault(mid, "not in eligible local menu")
            eligible = {mid: note for mid, note in eligible.items() if mid in options}
        if not eligible:
            return Verdict(None, {}, excluded, 0.0, True, "local selection: no eligible route")
        ranked = _local_rank(home, eligible, brief_text, role)
    except RuntimeError as exc:
        return Verdict(None, {}, excluded, 0.0, True, str(exc))
    return Verdict(ranked[0], {}, excluded, 0.0, False,
                   "local selection: task fit, cost, role priority, registry order; "
                   + " > ".join(ranked), model_call=False)


# --- Допуск полосы (наряд unit 2): один путь для auto и явного воркера ---------


def project_identity(project) -> str:
    """Идентичность проекта для привязки: верх git-дерева, иначе абсолютный путь.

    Допуск и проверка решения считают её одной функцией: проект без git в
    тестах и git-репозиторий в бою сравниваются одинаково с обеих сторон.
    """
    project = Path(project)
    try:
        proc = subprocess.run(
            ("git", "-C", str(project), "rev-parse", "--show-toplevel"),
            capture_output=True, text=True, check=False)
    except OSError:  # git недоступен (тестовый PATH) — проект без git
        proc = None
    top = (proc.stdout or "").strip() if proc is not None else ""
    return top if proc is not None and proc.returncode == 0 and top else str(project.resolve())


def _orca_registered_project(project) -> bool:
    """Recognize existing local installation metadata; never register or grant.

    Project membership is not task authority. All normal role, cost, ownership,
    phase, permission and capacity gates still apply after this identity check.
    """
    try:
        root = Path(project_identity(project)).resolve(strict=True)
        if not root.is_dir():
            return False
        responses = []
        for args in (("list",), ("setups", "--host", "local")):
            proc = subprocess.run(
                ("orca", "project", *args, "--json"),
                capture_output=True, text=True, timeout=10, check=False,
            )
            if proc.returncode != 0:
                return False
            data = json.loads(proc.stdout)
            if not isinstance(data, dict) or data.get("ok") is not True:
                return False
            responses.append(data)
        projects, setups = responses
        runtime = projects.get("_meta", {}).get("runtimeId")
        if not isinstance(runtime, str) or not runtime.strip():
            return False
        if setups.get("_meta", {}).get("runtimeId") != runtime:
            return False
        project_rows = projects.get("result", {}).get("projects")
        setup_rows = setups.get("result", {}).get("setups")
        if not isinstance(project_rows, list) or not isinstance(setup_rows, list):
            return False
        matches = []
        for setup in setup_rows:
            if not isinstance(setup, dict):
                return False
            if setup.get("hostId") != "local" or setup.get("setupState") != "ready":
                continue
            path = setup.get("path")
            if not isinstance(path, str) or not Path(path).is_absolute():
                continue
            if Path(path).resolve() == root:
                matches.append(setup)
        if len(matches) != 1:
            return False
        setup = matches[0]
        matched_projects = [row for row in project_rows if isinstance(row, dict)
                            and row.get("id") == setup.get("projectId")]
        if len(matched_projects) != 1:
            return False
        project_id, repo_id = setup.get("projectId"), setup.get("repoId")
        source_ids = matched_projects[0].get("sourceRepoIds")
        return (isinstance(project_id, str) and bool(project_id)
                and isinstance(repo_id, str) and bool(repo_id)
                and isinstance(source_ids, list) and repo_id in source_ids)
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        # No raw transport output: it can contain sensitive diagnostics.
        return False


def _registered_reason(project, home: Path) -> str | None:
    """Почему проект не может поднимать полосы; None — зарегистрирован.

    Зарегистрирован — это: сам дом hollywool-agents (репо с roster.yaml, здесь
    ходят полосы разработки самого контура), либо каталог верхнего уровня с
    именем из install/projects.json дома (потребители контура), либо сам дом.
    """
    home = Path(home)
    project = Path(project)
    if project.resolve() == home.resolve():
        return None
    if (project / "roster.yaml").is_file():
        return None
    try:
        data = json.loads((home / "install" / "projects.json").read_text(encoding="utf-8"))
        names = {c.get("dir_name") for c in (data.get("consumers") or {}).values()
                 if isinstance(c, dict)}
    except (OSError, json.JSONDecodeError, AttributeError):
        names = set()
    if project.resolve().name in names or Path(project_identity(project)).name in names:
        return None
    if _orca_registered_project(project):
        return None
    return (f"проект {project_identity(project)} не зарегистрирован: "
            "инсталляция контура полос — install/projects.json или точная ready-регистрация локального Orca")


def _roster_index(home: Path) -> dict[str, dict]:
    """{id: модель} реестра дома; пустой реестр — исключение RuntimeError."""
    models = _roster_models(home)
    index = {m.get("id"): m for m in models if isinstance(m, dict) and isinstance(m.get("id"), str)}
    if not index:
        raise RuntimeError(f"реестр {Path(home) / 'roster.yaml'} не содержит моделей")
    return index


def _refused(reason: str, *, excluded: dict | None = None, worker=None,
             reviewer=None, binding: dict | None = None, context: dict) -> Decision:
    """Отказ допуска: причина названа, решения нет, подмены нет.

    Отказ тоже пишется в state/admissions (аудит), но admitted=False: запись
    никогда не авторизует запуск — запуск требует admitted=True и
    пересчитывает факты (check_decision)."""
    created_at = datetime.now(timezone.utc).isoformat()
    binding = dict(binding or {})
    decision = Decision(False, worker=worker, reviewer=reviewer,
                        excluded=excluded or {}, reason=reason, binding=binding,
                        decision_id=decision_id(binding, created_at), created_at=created_at)
    return _persist(decision, Path(context["project"]))


def _persist(decision: Decision, project) -> Decision:
    """Запись решения в durable state проекта; авария диска — decision без пути.

    Решения допуска — durable state `state_paths`
    (${XDG_STATE_HOME:-~/.local/state}/hollywool-agents/<project_id>/decisions),
    не `state/admissions` репозитория: репозиторий может сменить чекаут, дерево
    полосы — снято. Наследие из state/admissions переносится копией при первой
    записи (считаемо, с хэшем в журнале), старые абсолютные пути из реестра
    продолжают читаться как есть.
    """
    record = decision_record(decision)
    try:
        state_paths.migrate_decisions(project)
        path = state_paths.decisions_dir(project) / f"{decision.decision_id or 'refused'}.json"
        _write_atomic(path, record)
        decision.path = path
    except (OSError, state_paths.StateError):
        decision.path = None
    return decision


def decision_id(binding: dict, created_at: str) -> str:
    """Идентичность решения: sha256 привязки (без task — он дописывается позже)
    и метки времени. Пересчёт в check_decision ловит пересобранную запись."""
    core = {k: v for k, v in binding.items() if k != "task"}
    return hashlib.sha256(
        (json.dumps(core, ensure_ascii=False, sort_keys=True) + created_at).encode("utf-8")
    ).hexdigest()[:16]


def decision_record(decision: Decision) -> dict:
    return {
        "schema": DECISION_SCHEMA,
        "decision_id": decision.decision_id,
        "created_at": decision.created_at,
        "admitted": decision.admitted,
        "worker": decision.worker,
        "reviewer": decision.reviewer,
        "probabilities": decision.probabilities,
        "excluded": decision.excluded,
        "cost_usd": decision.cost_usd,
        "degraded": decision.degraded,
        "reason": decision.reason,
        "model_call": decision.model_call,
        "binding": decision.binding,
    }


def make_record(*, worker: str | None, reviewer: str | None, project, brief,
                lane: str | None = None, run: str | None = None,
                coordinator: str | None = None, task: str | None = None,
                admitted: bool = True, degraded: bool = False, reason: str = "",
                excluded: dict | None = None, probabilities: dict | None = None,
                cost_usd: float = 0.0, model_call: bool = False,
                created_at: str | None = None) -> tuple[dict, str]:
    """Собрать запись решения из фактов; тот же сборщик для admit и проверок.

    Факты (brief_sha, project) берутся из живых файлов — вызовющий не может
    «написать» их руками: они вычисляются здесь и пересчитываются
    check_decision на стороне запуска.
    """
    brief = Path(brief)
    binding = {
        "project": project_identity(project),
        "lane": lane,
        "brief": str(brief.resolve()),
        "brief_sha": hashlib.sha256(brief.read_bytes()).hexdigest(),
        "task": task,
        "run": run,
        "coordinator": coordinator,
        "worker": worker,
        "reviewer": reviewer,
    }
    created_at = created_at or datetime.now(timezone.utc).isoformat()
    did = decision_id(binding, created_at)
    record = {
        "schema": DECISION_SCHEMA, "decision_id": did, "created_at": created_at,
        "admitted": admitted, "worker": worker, "reviewer": reviewer,
        "probabilities": probabilities or {}, "excluded": excluded or {},
        "cost_usd": cost_usd, "degraded": degraded, "reason": reason,
        "model_call": model_call, "binding": binding,
    }
    return record, did


def admit(brief, *, requested_worker: str | None = None,
          requested_reviewer: str | None = None, context: dict) -> Decision:
    """Единый допуск полосы: admit(brief, worker, reviewer, context) -> Decision.

    Оба маршрута — `--worker auto` и явный запрос — проходят ОДНИ правила до
    выделения ресурсов Orca: зарегистрированный проект, роль реестра, строка
    запуска, CLI на PATH, лимит, cost: paid только со словом наряда, status/auto_pick
    из models.yaml, независимость проверяющего. Явный воркер — ограничение:
    запрещён или недоступен → отказ с причиной, подмены нет. Один допустимый
    маршрут — вопрос Jev не нужен (нет вызова модели).
    """
    brief = Path(brief)
    project = Path(context["project"])
    home = Path(context["home"])
    try:
        brief_text = brief.read_text(encoding="utf-8")
    except OSError as exc:
        return _refused(f"наряд не читается: {exc}", context=context)
    lane = context.get("lane")
    binding_base = dict(project=None, lane=lane, brief=str(brief.resolve()),
                        brief_sha=None, task=context.get("task"),
                        run=context.get("run"), coordinator=context.get("coordinator"),
                        worker=requested_worker, reviewer=requested_reviewer)

    def refused(reason: str, excluded: dict | None = None) -> Decision:
        binding = dict(binding_base)
        return _refused(reason, excluded=excluded, worker=requested_worker,
                        reviewer=requested_reviewer, binding=binding, context=context)

    if context.get("backend") not in (None, "local", "mock"):
        return refused("external selection disabled")

    try:
        index = _roster_index(home)
    except RuntimeError as exc:
        return refused(str(exc))
    registered = _registered_reason(project, home)
    if registered is not None:
        return refused(registered)

    explicit = requested_worker is not None and requested_worker != "auto"
    excluded: dict[str, str] = {}
    now = datetime.now(timezone.utc)
    # «auto» у проверяющего — выбирается ниже из ДОСТУПНЫХ проверяющих без семьи
    # воркера (наряд agents-brief-template-and-dynamic-models); зашитой модели нет.
    auto_reviewer = requested_reviewer == "auto"
    reviewer = None if auto_reviewer else requested_reviewer
    if explicit:
        limits = _limits(home)
        policy_reason = _policy_refusal(requested_worker)
        if policy_reason is not None:
            return refused(policy_reason)
        model = index.get(requested_worker)
        if model is None:
            return refused(f"неизвестная модель реестра: {requested_worker}")
        if model.get("deprecated"):
            return refused(f"{requested_worker} — deprecated в реестре")
        if model.get("available") is False:
            return refused(f"{requested_worker} — недоступна в реестре")
        if "worker" not in (model.get("can") or []):
            return refused(f"{requested_worker} — не воркер (can: {model.get('can')})")
        reason = _worker_gate_reason(model, brief_text, home=home,
                                     limits=limits, now=now)
        if reason is not None:
            return refused(reason)
        not_for = _not_for_reason(_dossier_entries(home).get(requested_worker),
                                  _declared_task_type(brief_text))
        if not_for:
            return refused(not_for)
        chosen, probabilities, cost_usd, degraded, why, model_call = (
            requested_worker, {}, 0.0, False, "", False)
    else:
        try:
            options, excluded = menu(brief_text, home=home)
        except RuntimeError as exc:
            return refused(str(exc))
        reasons = "; ".join(f"{mid} — {r}" for mid, r in excluded.items())
        if not options:
            return refused("Локальный выбор не нашёл воркера: меню пустое"
                           + (f"; исключены: {reasons}" if reasons else ""), excluded)
        if len(options) == 1:
            # Единственный допустимый маршрут — вопрос Jev не нужен: решения
            # кода достаточно, вызова модели нет (наряд unit 2, Positive).
            chosen = next(iter(options))
            probabilities, cost_usd, degraded, why, model_call = {}, 0.0, False, "", False
        else:
            verdict = dispatch(brief_text, home=home, backend=context.get("backend"))
            excluded = dict(verdict.excluded)
            if verdict.worker is None:
                reasons = "; ".join(f"{mid} — {r}" for mid, r in verdict.excluded.items())
                return refused(f"Локальный выбор не нашёл воркера: {verdict.reason or 'меню пустое'}"
                               + (f"; исключены: {reasons}" if reasons else ""), excluded)
            chosen = verdict.worker
            probabilities = dict(verdict.probabilities)
            cost_usd, degraded, why, model_call = (
                verdict.cost_usd, verdict.degraded, verdict.reason, verdict.model_call)

    if auto_reviewer:
        # Авто-проверяющий (наряд agents-brief-template-and-dynamic-models):
        # из available(reviewer), без семьи воркера (расширение правила
        # независимости: равенство воркеру запрещено и раньше); порядок —
        # предпочтение реестра. Никого — отказ со списком причин, подмены нет.
        # Наряд jev-dispatch-fix: выбор при меню больше одной модели делает
        # Jev (та же dispatch(), роль reviewer); сбой или уверенность ниже
        # порога — первый допустимый по priority.reviewer, причина degraded
        # идёт в решение допуска, как у воркера.
        try:
            reviewer, reviewer_excluded, reviewer_verdict = choose_reviewer_verdict(
                home, chosen, now=now, brief_text=brief_text,
                backend=context.get("backend"))
        except RuntimeError as exc:
            return refused(str(exc))
        for mid, why_excluded in reviewer_excluded.items():
            excluded.setdefault(mid, why_excluded)
        if reviewer is None:
            reasons_map = dict(reviewer_excluded)
            reasons = "; ".join(f"{mid} — {r}" for mid, r in reasons_map.items())
            return refused(
                "Локальный выбор не нашёл проверяющего: доступных проверяющих нет"
                + (f"; исключены: {reasons}" if reasons else ""), excluded)
        if reviewer_verdict is not None:
            cost_usd += reviewer_verdict.cost_usd
            probabilities.update(reviewer_verdict.probabilities)
            degraded = degraded or reviewer_verdict.degraded
            why = "; ".join(dict.fromkeys(
                piece for piece in (why, reviewer_verdict.reason) if piece))
            model_call = model_call or reviewer_verdict.model_call
    elif reviewer is not None:
        model = index.get(reviewer)
        if model is None:
            return refused(f"неизвестная модель реестра проверяющего: {reviewer}")
        family = chosen.split("-")[0]
        if reviewer == chosen or reviewer.split("-")[0] == family:
            return refused(f"reviewer {reviewer}: worker family {family} — no independence")
        if "reviewer" not in (model.get("can") or []):
            return refused(f"{reviewer} — не проверяющий (can: {model.get('can')})")
        reason = _worker_gate_reason(model, brief_text, home=home,
                                     limits=_limits(home), now=now)
        if reason:
            return refused(f"reviewer {reviewer}: {reason}")
        not_for = _not_for_reason(_dossier_entries(home).get(reviewer),
                                  _declared_task_type(brief_text))
        if not_for:
            return refused(f"reviewer {reviewer}: {not_for}")

    record, did = make_record(
        worker=chosen, reviewer=reviewer, project=project, brief=brief, lane=lane,
        run=context.get("run"), coordinator=context.get("coordinator"),
        task=context.get("task"), degraded=degraded, reason=why,
        excluded=excluded, probabilities=probabilities, cost_usd=cost_usd,
        model_call=model_call)
    binding = record["binding"]
    decision = Decision(
        True, worker=chosen, reviewer=reviewer, probabilities=probabilities,
        excluded=excluded, cost_usd=cost_usd, degraded=degraded, reason=why,
        model_call=model_call, binding=binding, decision_id=did,
        created_at=record["created_at"])
    return _persist(decision, project)


def decision_to_json(decision: Decision) -> dict:
    payload = decision_record(decision)
    if decision.path is not None:
        payload["path"] = str(decision.path)
    return payload


def admit_keyed(brief, *, requested_worker: str | None = None,
                requested_reviewer: str | None = None, context: dict) -> Decision:
    """Compatibility entrypoint: local admission never reads/reexecutes a key."""
    return admit(brief, requested_worker=requested_worker,
                 requested_reviewer=requested_reviewer, context=context)


def _same_project(bound, actual) -> bool:
    """Один проект — один git common dir: основное дерево и его linked worktree
    сравниваются по идентичности репозитория, а не по строке пути (09.10,
    badge-cheapest-1009: «другой проект» на алиасы одного репозитория)."""
    if bound == actual:
        return True
    if not isinstance(bound, str) or not bound:
        return False
    return state_paths.project_id(bound) == state_paths.project_id(actual)


def check_decision(path, *, brief, project, worker: str, reviewer: str | None = None,
                   lane: str | None = None, run: str | None = None,
                   coordinator: str | None = None,
                   task: str | None = None) -> tuple[bool, str]:
    """Решение допуска против ТЕКУЩИХ фактов; JSON сам себе не авторизация.

    Пересчитываются: байты наряда (brief_sha), идентичность проекта, воркер,
    проверяющий, полоса, run, координатор, идентичность записи (decision_id от
    привязки и метки времени), членство в LAUNCH. Любое расхождение — отказ с
    именем поля; запись с admitted=False авторизацией не является.
    """
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"решение допуска не читается: {exc}"
    if not isinstance(record, dict) or record.get("schema") != DECISION_SCHEMA:
        return False, "решение допуска чужой схемы"
    if record.get("admitted") is not True:
        return False, "решение допуска не является допуском (admitted != true)"
    binding = record.get("binding")
    if not isinstance(binding, dict):
        return False, "в решении допуска нет привязки"
    if not record.get("decision_id") or not record.get("created_at"):
        return False, "в решении допуска нет идентичности"
    if decision_id(binding, record["created_at"]) != record["decision_id"]:
        return False, "идентичность решения не сходится с привязкой — запись пересобрана"
    brief = Path(brief)
    try:
        brief_sha = hashlib.sha256(brief.read_bytes()).hexdigest()
    except OSError as exc:
        return False, f"наряд не читается: {exc}"
    facts = {
        "brief_sha": ("наряд изменился после допуска", brief_sha),
        "project": ("другой проект", project_identity(project)),
        "worker": ("другой воркер", worker),
        "reviewer": ("другой проверяющий", reviewer),
        "lane": ("другая полоса", lane),
        "run": ("другой run", run),
        "coordinator": ("другой координатор", coordinator),
    }
    for field, (why, actual) in facts.items():
        if field == "project" and _same_project(binding.get(field), actual):
            continue
        if binding.get(field) != actual:
            return False, f"{why}: решение связано с {binding.get(field)!r}, запуск — с {actual!r}"
    if task is not None and binding.get("task") not in (None, task):
        return False, (f"решение связано с задачей {binding.get('task')!r}, "
                       f"запуск — с {task!r}")
    recorded_worker = record.get("worker")
    if recorded_worker != worker or recorded_worker not in launch_menu.LAUNCH:
        return False, f"воркер решения {recorded_worker!r} не совпадает с запуском или LAUNCH"
    if reviewer is not None and reviewer not in launch_menu.LAUNCH:
        return False, f"проверяющий {reviewer} без строки запуска в LAUNCH"
    return True, "решение допуска сходится с фактом"


def amend_decision(path, *, task: str) -> None:
    """Дописать задачу в решение после task-create; сбой диска — RuntimeError."""
    path = Path(path)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"решение допуска не читается для дописки задачи: {exc}") from exc
    if not isinstance(record, dict) or not isinstance(record.get("binding"), dict):
        raise RuntimeError("решение допуска без привязки — задачу дописать нельзя")
    record["binding"]["task"] = task
    _write_atomic(path, record)


def format_decision(decision: Decision) -> list[str]:
    """Строки CLI допуска: выбор/отказ, исключения, ЯВНАЯ degraded, файл решения."""
    if decision.admitted and decision.worker:
        p = decision.probabilities.get(decision.worker)
        head = f"Локально выбран {decision.worker}"
        if isinstance(p, (int, float)) and not isinstance(p, bool):
            head += f" (p={float(p):.2f})"
        if decision.reviewer:
            head += f", проверяющий {decision.reviewer}"
            rp = decision.probabilities.get(decision.reviewer)
            if isinstance(rp, (int, float)) and not isinstance(rp, bool):
                head += f" (p={float(rp):.2f})"
        head += " — допуск дан"
    else:
        head = f"Локальный допуск отклонён для {decision.worker or '(без воркера)'}: {decision.reason}"
    excluded = "; ".join(f"{mid} — {reason}" for mid, reason in decision.excluded.items())
    lines = [head + (f"; исключены: {excluded}" if excluded else ""),
             f"degraded={decision.degraded}"]
    if decision.reason and decision.admitted:
        lines.append(f"причина: {decision.reason}")
    lines.append(f"расход: ${decision.cost_usd:.6f}")
    lines.append(f"решение допуска: {decision.path or 'не записано (отказ)'}")
    return lines


def dispatch_keyed(brief, *, home) -> Verdict:
    """Compatibility entrypoint; selection is local even with --keyed."""
    return dispatch(Path(brief).read_text(encoding="utf-8"), home=home)


def cost_by_task(log_path) -> dict:
    """{задача: сумма $} по строкам JEV_COST_LOG; битые строки пропускаются."""
    path = Path(log_path) if log_path else None
    if path is None or not path.is_file():
        return {}
    totals: dict[str, float] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            task = row.get("task") or "(без задачи)"
            totals[task] = totals.get(task, 0.0) + float(row.get("cost") or 0.0)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
    return totals


def format_verdict(verdict: Verdict) -> list[str]:
    """Строки CLI: выбор с исключёнными и ЯВНАЯ строка degraded (тихий отказ запрещён)."""
    if verdict.worker:
        p = verdict.probabilities.get(verdict.worker)
        head = f"Локально выбран {verdict.worker}"
        if isinstance(p, (int, float)) and not isinstance(p, bool):
            head += f" (p={float(p):.2f})"
    else:
        head = "Локальный выбор: нет воркера"
    excluded = "; ".join(f"{mid} — {reason}" for mid, reason in verdict.excluded.items())
    lines = [f"{head}, исключены: {excluded or '—'}",
             f"degraded={verdict.degraded}"]
    if verdict.reason:
        lines.append(f"причина: {verdict.reason}")
    lines.append(f"расход: ${verdict.cost_usd:.6f}")
    return lines


def _home():
    """Дом агентов: AGENTS_HOME, затем лестница agents_home (roster.yaml — маркер)."""
    if os.environ.get("AGENTS_HOME"):
        return Path(os.environ["AGENTS_HOME"]).expanduser()
    home = agents_home.resolve("roster.yaml")
    if home is None:
        raise RuntimeError(
            "дом hollywool-agents не найден: задайте AGENTS_HOME (нужен roster.yaml)")
    return home



def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--brief", type=Path, help="файл наряда: текст — state выбора")
    parser.add_argument("--admit", type=Path, help="допуск полосы (наряд unit 2): brief + роли")
    parser.add_argument("--worker", help="при --admit: явный воркер или auto")
    parser.add_argument("--reviewer", help="при --admit: проверяющий из реестра")
    parser.add_argument("--project", help="при --admit: каталог проекта полосы")
    parser.add_argument("--lane", default="", help="при --admit: имя полосы")
    parser.add_argument("--run", default="", help="при --admit: Run координатора")
    parser.add_argument("--coordinator", default="", help="при --admit: терминал координатора")
    parser.add_argument("--json", action="store_true", help="вердикт одним JSON")
    parser.add_argument("--keyed", action="store_true",
                        help="совместимость: локальный выбор без ключа и перезапуска")
    parser.add_argument("--mark", help="поставить лимит: id модели из roster.yaml")
    parser.add_argument("--until", help="метка ISO, до которой действует --mark")
    parser.add_argument("--unmark", help="снять лимит: id модели")
    parser.add_argument("--cost", action="store_true",
                        help="сумма расхода по задачам из JEV_COST_LOG")
    parser.add_argument("--task", help="при --cost: сумма только этой задачи")
    args = parser.parse_args(argv)

    # --cost с JEV_COST_LOG не требует дома: на CI дома нет, лог назван явно
    # (тест раньше зависел от машины, где дом есть).
    if args.cost and os.environ.get("JEV_COST_LOG"):
        home = None
    else:
        try:
            home = _home()
        except RuntimeError as exc:
            print(f"dispatch: {exc}", file=sys.stderr)
            return 1

    if args.cost:
        log = os.environ.get("JEV_COST_LOG") or (Path(home) / COST_LOG_RELATIVE)
        totals = cost_by_task(log)
        if args.task:
            print(f"{args.task}\t{totals.get(args.task, 0.0):.6f}")
        elif totals:
            for task in sorted(totals):
                print(f"{task}\t{totals[task]:.6f}")
            print(f"итого\t{sum(totals.values()):.6f}")
        else:
            print(f"расходов нет: {log}")
        return 0

    if args.mark or args.unmark:
        if args.mark and not args.until:
            parser.error("--mark требует --until")
        if args.mark:
            mark(home, args.mark, args.until)
            print(f"лимит поставлен: {args.mark} до {args.until}")
        if args.unmark:
            removed = unmark(home, args.unmark)
            print(f"лимит снят: {args.unmark}" if removed
                  else f"лимита не было: {args.unmark}")
        return 0

    if args.admit is not None:
        if args.worker is None or args.project is None:
            parser.error("--admit требует --worker и --project")
        decision = admit(
            args.admit, requested_worker=args.worker,
            requested_reviewer=args.reviewer,
            context={"project": Path(args.project), "home": home, "lane": args.lane or None,
                     "run": args.run or None, "coordinator": args.coordinator or None})
        if args.json:
            print(json.dumps(decision_to_json(decision), ensure_ascii=False))
        else:
            for line in format_decision(decision):
                print(line)
        return 0 if decision.admitted else 1

    if args.brief is None:
        parser.error("нужен --brief (или --cost / --mark / --unmark)")
    try:
        brief_text = args.brief.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"dispatch: наряд не читается: {exc}", file=sys.stderr)
        return 1
    # Validate the local menu without loading credentials or a remote backend.
    try:
        options, _excluded = menu(brief_text, home=home)
    except RuntimeError as exc:
        print(f"dispatch: {exc}", file=sys.stderr)
        return 1
    # --keyed is retained as a no-op compatibility spelling; no credential path.
    verdict = dispatch(brief_text, home=home)
    if args.json:
        print(json.dumps({"worker": verdict.worker,
                          "probabilities": verdict.probabilities,
                          "excluded": verdict.excluded,
                          "cost_usd": verdict.cost_usd,
                          "degraded": verdict.degraded,
                          "reason": verdict.reason}, ensure_ascii=False))
    else:
        for line in format_verdict(verdict):
            print(line)
    return 0 if verdict.worker is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
