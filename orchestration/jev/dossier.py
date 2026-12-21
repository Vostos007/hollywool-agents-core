"""Досье моделей: что модель умеет, что нет, чем подтверждено (наряд agents-model-dossier).

Данные — ``orchestration/models/dossier.yaml`` (конденсат
``orchestration/docs/MODEL_DOSSIER_SEED_2026-09-22.md``). Загрузчик:

- ``load(home)`` — ``{id: Entry}``; id сверяются с реестром дома (неизвестный —
  ``DossierError``), улики старше 60 дней помечаются ``stale``;
- ``peak_now(entry, now)`` — коэффициент дорогого окна (×3) для opencode-модели
  внутри её ``peak_window``, иначе ``None``.

CLI: ``python3 -m orchestration.jev.dossier [--json] [--stale]`` — rc 0.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from . import dispatch

DOSSIER_RELATIVE = Path("orchestration/models/dossier.yaml")
STALE_DAYS = 60
SOURCE_KINDS = ("own", "near", "web")
PROVIDERS = ("codex", "anthropic", "opencode", "antigravity", "grok", "pi")


class DossierError(RuntimeError):
    """Досье не читается, не разбирается или расходится с реестром."""


@dataclass
class Evidence:
    date: str
    source: str
    text: str
    url: str | None = None
    lane: str | None = None
    stale: bool = False


@dataclass
class Entry:
    id: str
    provider: str
    strengths: list = field(default_factory=list)
    weaknesses: list = field(default_factory=list)
    fit: list = field(default_factory=list)
    not_for: list = field(default_factory=list)
    evidence: list = field(default_factory=list)
    updated: str = ""
    reasoning: dict = field(default_factory=dict)
    peak_window: dict | None = None
    stale: bool = False


def dossier_path(home) -> Path:
    return Path(home) / DOSSIER_RELATIVE


def _as_date(text) -> date | None:
    try:
        return date.fromisoformat(str(text)[:10])
    except (TypeError, ValueError):
        return None


def _is_stale(text, now: datetime | None = None) -> bool:
    """Улика старше 60 дней; нераспознанная дата stale не делает."""
    parsed = _as_date(text)
    if parsed is None:
        return False
    current = now or datetime.now(timezone.utc)
    today = current.date() if isinstance(current, datetime) else current
    return (today - parsed).days > STALE_DAYS


def _string_list(raw, where: str) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise DossierError(f"досье: {where} — ожидался список строк")
    return list(raw)


def _entry(raw, now: datetime | None) -> Entry:
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
        raise DossierError(f"досье: запись без id: {raw!r}")
    model_id = raw["id"]
    provider = raw.get("provider")
    if provider not in PROVIDERS:
        raise DossierError(f"досье: {model_id}: provider {provider!r} вне {PROVIDERS}")
    reasoning = raw.get("reasoning")
    if not isinstance(reasoning, dict):
        raise DossierError(f"досье: {model_id}: нет reasoning {{min, max, typical}}")
    evidence_raw = raw.get("evidence") or []
    if not isinstance(evidence_raw, list):
        raise DossierError(f"досье: {model_id}: evidence не список")
    evidence = []
    for row in evidence_raw:
        if not isinstance(row, dict) or not isinstance(row.get("date"), str):
            raise DossierError(f"досье: {model_id}: улика без date: {row!r}")
        source = row.get("source")
        if source not in SOURCE_KINDS:
            raise DossierError(f"досье: {model_id}: source {source!r} вне {SOURCE_KINDS}")
        if not row.get("url") and not row.get("lane"):
            raise DossierError(f"досье: {model_id}: улика без url и lane")
        evidence.append(Evidence(
            date=row["date"], source=source, text=str(row.get("text") or ""),
            url=row.get("url"), lane=row.get("lane"), stale=_is_stale(row["date"], now)))
    return Entry(
        id=model_id, provider=provider,
        strengths=_string_list(raw.get("strengths"), f"{model_id}.strengths"),
        weaknesses=_string_list(raw.get("weaknesses"), f"{model_id}.weaknesses"),
        fit=_string_list(raw.get("fit"), f"{model_id}.fit"),
        not_for=_string_list(raw.get("not_for"), f"{model_id}.not_for"),
        evidence=evidence, updated=str(raw.get("updated") or ""),
        reasoning=dict(reasoning), peak_window=raw.get("peak_window"),
        stale=not evidence or all(row.stale for row in evidence))


def _roster_ids(home: Path) -> set:
    try:
        models = dispatch._roster_models(home)
    except RuntimeError as exc:
        raise DossierError(str(exc)) from exc
    return {m.get("id") for m in models if isinstance(m, dict)}


def load(home, now: datetime | None = None) -> dict:
    """Досье дома: ``{id: Entry}``; id сверяются с реестром, улики — со сроком."""
    home = Path(home)
    path = dossier_path(home)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise DossierError(f"досье {path} не читается: {exc}") from exc
    except yaml.YAMLError as exc:
        raise DossierError(f"досье {path} не разбирается: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise DossierError(f"досье {path}: нет списка models")
    roster = _roster_ids(home)
    entries = {}
    for raw in data["models"]:
        entry = _entry(raw, now)
        if entry.id not in roster:
            raise DossierError(f"досье: неизвестный реестру id {entry.id!r}")
        entries[entry.id] = entry
    return entries


def peak_now(entry, now: datetime | None = None) -> int | None:
    """Коэффициент дорогого окна (×3) внутри ``peak_window``; None — нет окна.

    ``entry`` — ``Entry`` или сырой словарь записи. ``now`` — момент в любой
    зоне (naive трактуется как UTC); окно сравнивается в зоне ``tz`` по HH:MM.
    """
    window = getattr(entry, "peak_window", None)
    if window is None and isinstance(entry, dict):
        window = entry.get("peak_window")
    if not isinstance(window, dict):
        return None
    try:
        zone = ZoneInfo(str(window.get("tz") or "Europe/Paris"))
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        hhmm = moment.astimezone(zone).strftime("%H:%M")
        if str(window.get("from", "")) <= hhmm < str(window.get("to", "")):
            return int(window.get("cost_factor") or 1)
    except (ValueError, TypeError, OSError):
        return None
    return None


def _serialize(entries: dict) -> dict:
    out = {}
    for model_id, entry in entries.items():
        out[model_id] = {
            "id": entry.id,
            "provider": entry.provider,
            "strengths": entry.strengths,
            "weaknesses": entry.weaknesses,
            "fit": entry.fit,
            "not_for": entry.not_for,
            "reasoning": entry.reasoning,
            "peak_window": entry.peak_window,
            "updated": entry.updated,
            "stale": entry.stale,
            "evidence": [
                {"date": row.date, "source": row.source, "text": row.text,
                 "url": row.url, "lane": row.lane, "stale": row.stale}
                for row in entry.evidence
            ],
        }
    return out


def _default_home() -> Path:
    return Path(__file__).resolve().parents[2]


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--home", type=Path, default=None,
                        help="чекаут hollywool-agents с досье и реестром (по умолчанию этот)")
    parser.add_argument("--json", action="store_true", help="вывести объект JSON")
    parser.add_argument("--stale", action="store_true",
                        help="только модели без свежих улик (>60 дней)")
    args = parser.parse_args(argv)
    try:
        entries = load(args.home or _default_home())
    except DossierError as exc:
        print(f"досье: {exc}", file=sys.stderr)
        return 2
    if args.stale:
        entries = {mid: entry for mid, entry in entries.items() if entry.stale}
    if args.json:
        print(json.dumps(_serialize(entries), ensure_ascii=False, indent=2))
        return 0
    if not entries:
        print("устаревших улик нет" if args.stale else "досье пустое")
        return 0
    for model_id, entry in entries.items():
        fresh = sum(1 for row in entry.evidence if not row.stale)
        marker = " STALE" if entry.stale else ""
        print(f"{model_id:<14} {entry.provider:<12} улик {len(entry.evidence)} "
              f"(свежих {fresh}) обновлено {entry.updated}{marker}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
