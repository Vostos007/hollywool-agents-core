"""Страница здоровья агентной системы (задача TruthSource #192).

`hw-run health` раз в сутки собирает источники, каждый со своим as_of (время
данных, не время сбора) и статусом ok | нет данных (причина) | устарело (as_of
старше предела):

  1. Возвраты ревью — $XDG_STATE_HOME/hw-run/review-measure/last.json
     (return_share, blocking_share_of_returns, copies_3plus, медиана,
     post_merge_breaks; отдельное поле null — «нет данных»); as_of = measured_at,
     устарело > 16 дней.
  2. Долг заметок по репозиториям — notes_debt.py count --repo R --json для
     каждого из --repos; подменяется --notes-cmd. rc ≠ 0, таймаут или не JSON —
     «нет данных» для этого репозитория, НЕ 0; предел открытых — max_open
     накопителя notes-debt реестра: больше предела — строка «над пределом N»
     и статус источника alert; реестр не читается — прежние строки, причина
     в reason. as_of = время вызова.
  3. Просрочки реестра — load_registry + load_state + check() из hw_duties
     (только чтение, без стока): число дел с тревогами и имена (до 10);
     ошибка реестра — «нет данных»; as_of = время вызова.
  4. Размер памяти — строки «- [» в MEMORY.md каждой папки
     ~/.claude/projects/*/memory/ (сколько папок, сколько над пределом 60,
     максимум) и число *.md верхнего уровня ~/.claude/skill-observations/
     observation-log/; as_of = время сбора.
  5. gbrain — gbrain-maintain/last.json (page_count.after,
     missing_embeddings); as_of = поле time, устарело > 8 дней.

Корни подменяются для тестов: ~/.claude — флагом --home, состояние — XDG_STATE_HOME,
реестр — --registry, notes_debt — --notes-cmd. Пустой или недоступный источник
показывается как «нет данных: <причина>», никогда как 0; устаревший — значение
плюс «устарело с <дата>».

Выход: index.html и health.json в $XDG_STATE_HOME/hw-run/health/ (атомарно,
tmp + os.replace) и краткий дайджест (≤ 1500 знаков, простыми словами) —
по умолчанию в карточку Orca папки выпуска
`orca worktree set --worktree path:~/Dev/hollywool-agents-main-tools --comment <дайджест>`
(БЕЗ --unread: это не тревога); --card-cmd подменяет команду целиком,
--no-card не трогает карточку. Сбой записи карточки — код 1, но HTML и JSON
уже записаны. --json печатает тот же отчёт, что health.json, вместо дайджеста.
"""

from __future__ import annotations

import html
import json
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import hw_duties  # тот же каталог: load_registry, load_state, check (только чтение)
import hw_events  # тот же каталог: scrub_secrets — чистка хвоста stderr карточки

PARIS = ZoneInfo("Europe/Paris")
REPO_ROOT = Path(__file__).resolve().parents[2]

DIGEST_MAX = 1500                  # дайджест карточки — жёсткий потолок знаков
CARD_TIMEOUT_S = 60.0              # одна команда карточки
STDERR_TAIL_CHARS = 120             # хвост stderr в причине сбоя карточки
NOTES_TIMEOUT_S = 60.0             # один notes_debt count (внутри gh до 30 с на вызов)
REVIEW_STALE_S = 16 * 86400        # замер ревью раз в 14 дней: запас — один пропущенный такт
GBRAIN_STALE_S = 8 * 86400         # уборка gbrain раз в 7 дней: тот же запас
MEMORY_LINE_LIMIT = 60             # предел строк «- [» в MEMORY.md проекта
REGISTRY_NAMES_MAX = 10            # имён дел с тревогами в дайджесте — не больше
DEFAULT_REPOS = "Vostos007/hollywool-agents,Vostos007/TruthSource,Vostos007/claude-mods"
CARD_SELECTOR = "path:~/Dev/hollywool-agents-main-tools"

STATUS_OK, STATUS_NODATA, STATUS_STALE, STATUS_ALERT = "ok", "nodata", "stale", "alert"
STATUS_RU = {STATUS_OK: "ок", STATUS_NODATA: "нет данных", STATUS_STALE: "устарело",
             STATUS_ALERT: "тревога"}
NOTES_ACCUMULATOR = "notes-debt"  # имя накопителя реестра с пределом открытых заметок


class HealthError(Exception):
    """Команда задана неверно: понятный отказ до любых действий."""


# --- время ---------------------------------------------------------------------------------------


def _now() -> float:
    return time.time()


def _parse_iso(value) -> datetime | None:
    """ISO-строка → datetime; наивная считается UTC. Не строка/не разбирается — None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _fmt_moment(moment: datetime) -> str:
    return moment.astimezone(PARIS).strftime("%d.%m.%Y %H:%M")


def _fmt_date(moment: datetime) -> str:
    return moment.astimezone(PARIS).strftime("%d.%m.%Y")


def _iso(moment: float | datetime) -> str:
    if isinstance(moment, (int, float)):
        moment = datetime.fromtimestamp(moment, timezone.utc)
    return moment.isoformat(timespec="seconds")


# --- чтение чужих данных (граница — здесь, дальше код доверяет полям) ----------------------------


def _load_json(path: Path) -> tuple[dict | None, str]:
    """(объект, "") либо (None, причина): файла нет, не читается, пустой, битый JSON."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "файла нет"
    except UnicodeDecodeError:
        return None, "не UTF-8"
    except OSError as exc:
        return None, f"не читается ({exc.strerror or type(exc).__name__})"
    if not text.strip():
        return None, "файл пустой"
    try:
        data = json.loads(text)
    except ValueError:
        return None, "битый JSON"
    if not isinstance(data, dict):
        return None, "ожидался JSON-объект"
    return data, ""


def _num(value):
    """Число (не булево) или None: поле null и не-число неотличимы — оба «нет данных»."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _fmt_pct(share) -> str:
    return "нет данных" if share is None else f"{round(share * 100)}%"


# --- источники -----------------------------------------------------------------------------------


def _src(key: str, title: str, status: str, *, as_of: str | None = None, reason: str | None = None,
         lines: list[str] | None = None, fields: dict | None = None) -> dict:
    return {"key": key, "title": title, "status": status, "as_of": as_of, "reason": reason,
            "lines": lines or [], "fields": fields or {}}


def _mark_stale(source: dict, as_of: datetime, now: float, limit_s: int) -> dict:
    """Данные есть, но старше предела: статус «устарело», значение остаётся с датой."""
    if now - as_of.timestamp() > limit_s:
        source["status"] = STATUS_STALE
        source["lines"].append(f"устарело с {_fmt_date(as_of)} (предел {limit_s // 86400} дн.)")
    return source


def review_source(state_root: Path, now: float) -> dict:
    """Возвраты ревью из review-measure/last.json; поле null — «нет данных», не 0."""
    path = Path(state_root) / "review-measure" / "last.json"
    data, reason = _load_json(path)
    if data is None:
        return _src("review", "Возвраты ревью", STATUS_NODATA, reason=f"{path.name}: {reason}")
    as_of = _parse_iso(data.get("measured_at"))
    if as_of is None:
        return _src("review", "Возвраты ревью", STATUS_NODATA,
                    reason=f"{path.name}: нет корректного поля measured_at")
    share = _num(data.get("return_share"))
    blocking = _num(data.get("blocking_share_of_returns"))
    copies = _num(data.get("copies_3plus"))
    median = _num(data.get("median_returns_per_copy"))
    breaks = _num(data.get("post_merge_breaks"))
    verdicts = _num(data.get("verdicts"))
    if not verdicts:  # пустая выборка: доли и копии не «0», а нет данных (находка Codex)
        # ноль ответов в окне: «нет данных»; старый замер всё равно «устарело» —
        # иначе остановившийся сбор не виден (#639, заметка к #839)
        lines = ["вердиктов в окне нет — доли и копии не считаются",
                 "поломок после слияния " + ("нет данных" if breaks is None else str(breaks))]
        fields = {"verdicts": verdicts, "post_merge_breaks": breaks, "as_of_text": _fmt_moment(as_of)}
        return _mark_stale(_src("review", "Возвраты ревью", STATUS_NODATA, as_of=_iso(as_of),
                                reason="вердиктов в окне нет", lines=lines, fields=fields),
                           as_of, now, REVIEW_STALE_S)
    parts = [
        f"доля возвратов {_fmt_pct(share)}",
        f"блокирующие среди них {_fmt_pct(blocking)}",
        "копий с 3+ возвратами " + ("нет данных" if copies is None else str(copies)),
        "медиана возвратов на копию " + ("нет данных" if median is None else str(median)),
        "поломок после слияния " + ("нет данных" if breaks is None else str(breaks)),
    ]
    lines = ["; ".join(parts)]
    fields = {"return_share": share, "blocking_share_of_returns": blocking, "copies_3plus": copies,
              "median_returns_per_copy": median, "post_merge_breaks": breaks,
              "as_of_text": _fmt_moment(as_of)}
    alert = data.get("alert")
    if isinstance(alert, str) and alert.strip():
        lines.append("тревога: " + alert.strip())
    return _mark_stale(_src("review", "Возвраты ревью", STATUS_OK, as_of=_iso(as_of),
                            lines=lines, fields=fields), as_of, now, REVIEW_STALE_S)


def notes_count(notes_base: list[str], repo: str) -> tuple[int | None, int | None, str | None]:
    """(открытых, задача|None, причина|None). Любой сбой — причина, НЕ ноль."""
    argv = [str(a) for a in notes_base] + ["count", "--repo", repo, "--json"]
    try:
        proc = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL,
                              timeout=NOTES_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return None, None, f"таймаут после {NOTES_TIMEOUT_S:g} с"
    except OSError as exc:
        return None, None, f"запуск не состоялся ({exc.strerror or type(exc).__name__})"
    if proc.returncode != 0:
        return None, None, f"код {proc.returncode}"
    try:
        data = json.loads(proc.stdout.decode("utf-8", errors="replace"))
    except (UnicodeDecodeError, ValueError):
        return None, None, "не JSON"
    value = data.get("open") if isinstance(data, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        return None, None, "нет числа open"
    issue = data.get("issue") if isinstance(data, dict) else None
    return value, (issue if isinstance(issue, int) and not isinstance(issue, bool) else None), None


def notes_max_open(registry) -> int | None:
    """Предел открытых записей долга заметок — max_open накопителя notes-debt
    реестра; накопителя нет или предел не число — None (пометок не будет)."""
    for acc in (registry or {}).get("accumulators") or []:
        if acc.get("name") == NOTES_ACCUMULATOR:
            value = (acc.get("limit") or {}).get("max_open")
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


def notes_source(repos: list[str], notes_base: list[str], now: float, *,
                 max_open: int | None = None, registry_reason: str | None = None) -> dict:
    """Долг заметок по каждому репозиторию; сбой одного не прячет числа других.
    Открытых больше max_open — пометка «над пределом N» и статус alert; реестр
    не читается — прежнее поведение, его причина попадает в reason."""
    fields, lines, failures, over = {}, [], [], []
    for repo in repos:
        value, issue, error = notes_count(notes_base, repo)
        fields[repo] = {"open": value, "issue": issue, "error": error}
        if error is None and issue is None:
            # задачи долга ещё нет: заметок не записано, но это не «0 открытых» (находка Codex)
            lines.append(f"{repo} — задачи долга нет")
            fields[repo]["open"] = None
        elif error is None:
            if max_open is not None and value > max_open:
                lines.append(f"{repo} — {value}, над пределом {max_open}")
                over.append(repo)
            else:
                lines.append(f"{repo} — {value}")
        else:
            lines.append(f"{repo} — нет данных ({error})")
            failures.append(repo)
    ok = not failures
    reasons = []
    if registry_reason:
        reasons.append(f"реестр не читается ({registry_reason})")
    if failures:
        reasons.append("ни один репозиторий не ответил" if len(failures) == len(repos)
                       else "не ответили: " + ", ".join(failures))
    if over:
        status = STATUS_ALERT
    else:
        status = STATUS_NODATA if not ok and len(failures) == len(repos) else STATUS_OK
    return _src("notes", "Долг заметок", status, as_of=_iso(now),
                reason="; ".join(reasons) or None, lines=lines, fields=fields)


def registry_source(registry, state_dir: Path, now: float,
                    error: str | None = None) -> dict:
    """Просрочки реестра: дела с тревогами сторожа (только чтение, без стока).
    Реестр не прочитан — «нет данных» с его причиной."""
    if registry is None:
        return _src("registry", "Реестр дел", STATUS_NODATA,
                    reason=error or "реестр не прочитан")
    state = hw_duties.load_state(Path(state_dir))
    alerts = hw_duties.check(registry, state, now)
    names: list[str] = []
    for alert in alerts:
        if alert["duty"] not in names:
            names.append(alert["duty"])
    if names:
        shown = ", ".join(names[:REGISTRY_NAMES_MAX]) + (", …" if len(names) > REGISTRY_NAMES_MAX else "")
        lines = [f"дел с тревогами {len(names)}: {shown}"]
    else:
        lines = ["тревог нет"]
    return _src("registry", "Реестр дел", STATUS_OK, as_of=_iso(now), lines=lines,
                fields={"duties_with_alerts": names, "alerts_total": len(alerts),
                        "as_of_text": _fmt_moment(datetime.fromtimestamp(now, PARIS))})


def _checklist_lines(path: Path) -> int:
    """Число строк «- [» (чек-лист памяти) в файле; нечитаемый — OSError наверх."""
    count = 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith("- ["):
                count += 1
    return count


def memory_source(home: Path, now: float) -> dict:
    """Размер памяти: чек-листы проектов, журнал наблюдений. Пропавший кусок —
    «нет данных» своей строкой, остальные числа не прячутся."""
    lines, fields, got = [], {}, False
    projects = Path(home) / ".claude" / "projects"
    counts: dict[str, int] = {}
    try:
        for mem in sorted(projects.glob("*/memory/MEMORY.md")):
            counts[mem.parent.parent.name] = _checklist_lines(mem)
    except OSError as exc:
        lines.append(f"память проектов: нет данных ({exc.strerror or type(exc).__name__})")
        fields["memory_error"] = type(exc).__name__
    if counts:
        over = [name for name, value in counts.items() if value > MEMORY_LINE_LIMIT]
        biggest = max(counts.values())
        lines.append(f"папок памяти {len(counts)}, над пределом {MEMORY_LINE_LIMIT} строк "
                     f"{len(over)}, самая большая {biggest}")
        fields.update({"memory_folders": len(counts), "over_limit": len(over),
                       "max_lines": biggest})
        got = True
    elif not fields.get("memory_error"):
        lines.append(f"память проектов: нет данных (нет файлов MEMORY.md в {projects})")
        fields["memory_error"] = "нет файлов MEMORY.md"
    obs_dir = Path(home) / ".claude" / "skill-observations" / "observation-log"
    try:
        with os.scandir(obs_dir) as entries:
            files = sum(1 for e in entries if e.is_file(follow_symlinks=False)
                        and e.name.endswith(".md"))
        lines.append(f"журнал наблюдений: {files} файлов")
        fields["obs_log_files"] = files
        got = got or files > 0  # пустой журнал без памяти проектов — не «всё в порядке»
    except OSError as exc:
        lines.append(f"журнал наблюдений: нет данных ({exc.strerror or 'каталога нет'})")
        fields["obs_log_error"] = type(exc).__name__
    if got:
        source = _src("memory", "Память", STATUS_OK, as_of=_iso(now), lines=lines, fields=fields)
    else:
        source = _src("memory", "Память", STATUS_NODATA, reason="нет ни памяти проектов, "
                                                                "ни журнала наблюдений",
                      lines=lines, fields=fields)
    source["fields"]["as_of_text"] = _fmt_moment(datetime.fromtimestamp(now, PARIS))
    return source


def gbrain_source(state_root: Path, now: float) -> dict:
    """gbrain из gbrain-maintain/last.json: страницы и дыры в эмбеддингах."""
    path = Path(state_root) / "gbrain-maintain" / "last.json"
    data, reason = _load_json(path)
    if data is None:
        return _src("gbrain", "gbrain", STATUS_NODATA, reason=f"{path.name}: {reason}")
    as_of = _parse_iso(data.get("time"))
    if as_of is None:
        return _src("gbrain", "gbrain", STATUS_NODATA,
                    reason=f"{path.name}: нет корректного поля time")
    page_count = data.get("page_count")
    pages = page_count.get("after") if isinstance(page_count, dict) else None
    if isinstance(pages, bool) or not isinstance(pages, int):
        return _src("gbrain", "gbrain", STATUS_NODATA,
                    reason=f"{path.name}: нет числа page_count.after")
    missing = _num(data.get("missing_embeddings"))
    lines = [f"страниц {pages}, без эмбеддингов " + ("нет данных" if missing is None else str(missing))]
    fields = {"pages": pages, "missing_embeddings": missing, "as_of_text": _fmt_moment(as_of)}
    return _mark_stale(_src("gbrain", "gbrain", STATUS_OK, as_of=_iso(as_of),
                            lines=lines, fields=fields), as_of, now, GBRAIN_STALE_S)


def auth_source(state_root: Path, now: float) -> dict:
    """Агенты со сбоем входа (auth) без успешного запуска после него: не советуются
    авто-подбором 12 ч (правило — hw_scores.auth_failed_without_success, здесь только
    показ). Читает scores.jsonl тем же читателем, что подбор (hw_scores.read_records):
    битые строки и корректный JSON не-словарь (null) пропускаются, одна строка не скрывает
    остальных. Каждое имя агента вымышленным не гарантируется — только уже записанные id.
    Список пуст — порядок; файла нет — «нет данных» с причиной."""
    import hw_scores  # лениво: правило и читатель живут там одни, без второй копии

    path = Path(state_root) / "scores.jsonl"
    if not path.exists():
        return _src("auth", "Сбой входа (auth)", STATUS_NODATA, reason=f"{path.name}: не читается")
    try:
        records = hw_scores.read_records(path)
    except (OSError, hw_scores.ScoresError, UnicodeDecodeError):
        return _src("auth", "Сбой входа (auth)", STATUS_NODATA, reason=f"{path.name}: не читается")
    aliases = hw_scores._auth_aliases()
    agents = sorted({aliases.get(record["agent"], record["agent"]) for record in records
                     if isinstance(record.get("agent"), str) and record.get("agent")})
    excluded: dict[str, float] = {}
    for agent in agents:
        if hw_scores.auth_failed_without_success(records, agent, now):
            failed = max((record.get("ts") for record in records
                          if record.get("kind") == "run" and record.get("agent") in hw_scores.auth_agent_names(agent)
                          and record.get("status") == "failed" and record.get("reason") == "auth"
                          and isinstance(record.get("ts"), (int, float))
                          and not isinstance(record.get("ts"), bool)), default=0.0)
            excluded[agent] = float(failed)
    if not excluded:
        return _src("auth", "Сбой входа (auth)", STATUS_OK, as_of=_iso(now),
                    lines=["агентов со сбоем входа нет"], fields={"excluded": []})
    lines = [", ".join(f"{agent} (с {_fmt_moment(datetime.fromtimestamp(ts, timezone.utc))})"
                       for agent, ts in sorted(excluded.items(), key=lambda kv: -kv[1]))]
    fields = {"excluded": sorted(excluded),
              **{f"failed_{agent}": ts for agent, ts in excluded.items()}}
    return _src("auth", "Сбой входа (auth)", STATUS_ALERT, as_of=_iso(now),
                lines=lines, fields=fields)


# --- дайджест ------------------------------------------------------------------------------------


def digest_line(source: dict) -> str:
    """Одна строка источника: значения, либо «нет данных (причина)», либо значения
    плюс «устарело с <дата>» (строка про устаревание уже дописана в lines)."""
    if source["status"] == STATUS_NODATA:
        return f"{source['title']}: нет данных ({source['reason'] or 'причина неизвестна'})"
    return f"{source['title']}: " + "; ".join(source["lines"])


def compose_digest(sources: list[dict], index_html: Path, now: float) -> str:
    """Заголовок, по строке на источник, «подробно: <index.html>»; потолок 1500 знаков
    держится структурно: сначала режутся длинные строки источников, затем источники
    выкидываются с конца; заголовок и указатель на страницу не выкидываются никогда."""
    header = f"Здоровье агентов на {_fmt_moment(datetime.fromtimestamp(now, PARIS))} Paris"
    body = [digest_line(source) for source in sources]
    pointer = f"подробно: {index_html}"
    body = [line if len(line) <= 200 else line[:199] + "…" for line in body]
    lines = [header, *body, pointer]
    dropped = False
    while len("\n".join(lines)) > DIGEST_MAX and len(lines) > 2:
        lines.pop(-2)  # выкидываем источники с конца; заголовок и «подробно» остаются
        dropped = True
    if dropped:
        lines.insert(-1, "…")
    text = "\n".join(lines)
    if len(text) > DIGEST_MAX:  # заголовок+указатель сами не влезают — не бывает, но честно режем
        text = text[:DIGEST_MAX - 1] + "…"
    return text


# --- карточка Orca --------------------------------------------------------------------------------


HEALTH_BEGIN = "▼ сводка здоровья (hw-run health)"
HEALTH_END = "▲ конец сводки"
CARD_COMMENT_MAX = 4000  # как у стока hw_duties


class CardFull(HealthError):
    """Чужой текст карточки и сводка вместе не влезают: не пишем, чтобы не резать чужое."""


def merge_health_section(digest: str, old: str) -> str:
    """Комментарий карточки, где заменена только своя секция между HEALTH_BEGIN и HEALTH_END;
    чужой текст сохраняется целиком (находка Codex: ночной запуск затирал весь комментарий).
    Секции нет — она ставится сверху, прежний текст ниже. Не влезает — CardFull."""
    section = f"{HEALTH_BEGIN}\n{digest}\n{HEALTH_END}"
    # маркеры — только целые строки: цитата маркера внутри чужой строки секцией не считается
    lines = old.split("\n")
    start = next((i for i, line in enumerate(lines) if line.strip() == HEALTH_BEGIN), None)
    end = None if start is None else next(
        (i for i in range(start + 1, len(lines)) if lines[i].strip() == HEALTH_END), None)
    if start is not None and end is not None:
        merged = "\n".join([*lines[:start], section, *lines[end + 1:]])
    else:
        merged = section + ("\n\n" + old if old.strip() else "")
    if len(merged) > CARD_COMMENT_MAX:
        raise CardFull(f"комментарий карточки вышел бы {len(merged)} знаков > {CARD_COMMENT_MAX}")
    return merged


def card_selector() -> str:
    kind, sep, value = CARD_SELECTOR.partition(":")
    if sep and kind == "path" and value.startswith("~"):  # реестр без абсолютных путей
        return "path:" + os.path.expanduser(value)
    return CARD_SELECTOR


def read_card_comment(show_cmd: str | None) -> tuple[str | None, str | None]:
    """(текст, None) либо (None, причина): orca worktree show --json карточки сводки
    (--card-show-cmd подменяет команду для тестов). Нечитаемая карточка — не пишем."""
    argv = shlex.split(show_cmd) if show_cmd else \
        ["orca", "worktree", "show", "--worktree", card_selector(), "--json"]
    try:
        proc = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL, timeout=CARD_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"чтение карточки не выполнено ({exc.__class__.__name__})"
    if proc.returncode != 0:
        return None, f"чтение карточки: код {proc.returncode}"
    try:
        data = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, "чтение карточки: не JSON"
    node = data.get("result") if isinstance(data, dict) else None
    node = node.get("worktree") if isinstance(node, dict) else None
    comment = node.get("comment") if isinstance(node, dict) else None
    if not isinstance(comment, str):
        return None, "чтение карточки: нет result.worktree.comment"
    return comment, None


CARD_ATTEMPTS = 3


def update_card(digest: str, card_cmd: str | None, show_cmd: str | None) -> tuple[bool, str | None]:
    """Прочитать → собрать → перечитать перед записью → записать → прочитать обратно.
    Записи с проверкой версии у orca нет, поэтому окно между перечтением и записью
    сужено до одного вызова: если комментарий сменился за время сборки, сборка повторяется
    (до CARD_ATTEMPTS раз). После записи текст сверяется с отправленным."""
    for _ in range(CARD_ATTEMPTS):
        old, error = read_card_comment(show_cmd)
        if old is None:
            return False, error
        try:
            merged = merge_health_section(digest, old)
        except CardFull as exc:
            return False, str(exc)
        again, error = read_card_comment(show_cmd)
        if again is None:
            return False, error
        if again != old:
            continue  # кто-то правил карточку, пока собиралась сводка: собрать заново
        ok, error = send_card(card_argv(card_cmd, merged))
        if not ok:
            return False, error
        after, error = read_card_comment(show_cmd)
        if after is None:
            return False, error
        if after != merged:
            return False, "после записи комментарий карточки не совпал с отправленным"
        return True, None
    return False, f"карточку правили во время каждой из {CARD_ATTEMPTS} попыток"


def card_argv(card_cmd: str | None, digest: str) -> list[str]:
    """Аргументы записи карточки: --card-cmd сильнее умолчания orca. Дайджест —
    последний аргумент; --unread здесь нет и быть не должно: это не тревога."""
    if card_cmd:
        base = shlex.split(card_cmd)
        if not base:
            raise HealthError("--card-cmd: пустая команда")
        return base + [digest]
    return ["orca", "worktree", "set", "--worktree", card_selector(), "--comment", digest]


def _stderr_tail(stderr: bytes) -> str:
    """Последняя непустая строка stderr, очищенная от секретов и укороченная:
    код возврата сам по себе не объясняет сбой карточки (#639)."""
    # чистка до выбора строки: многострочный секрет (PEM) без заголовка не узнаётся
    text = hw_events.scrub_secrets(stderr.decode("utf-8", errors="replace"))
    last = next((line.strip() for line in reversed(text.splitlines()) if line.strip()), "")
    return last[:STDERR_TAIL_CHARS]


def send_card(argv: list[str]) -> tuple[bool, str | None]:
    """(доставлено, причина). Код 0 — карточка принята. Вывод команды перехватывается:
    orca печатает всю карточку, а stdout сводки — дайджест или JSON (--json); при сбое
    причина несёт и хвост stderr команды (#639)."""
    try:
        proc = subprocess.run(argv, timeout=CARD_TIMEOUT_S, stdin=subprocess.DEVNULL,
                              capture_output=True, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"команда не выполнена ({exc.__class__.__name__})"
    if proc.returncode != 0:
        tail = _stderr_tail(proc.stderr)
        return False, f"код {proc.returncode}" + (f", {tail}" if tail else "")
    return True, None


# --- вывод ----------------------------------------------------------------------------------------


def state_root() -> Path:
    base = os.environ.get("XDG_STATE_HOME") \
        or Path(os.environ.get("HOME") or str(Path.home())) / ".local" / "state"
    return Path(base) / "hw-run"


def write_atomic(path: Path, text: str) -> None:
    """Атомарно (tmp + os.replace), права 0600 — как состояние hw-run."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.parent / f"{path.name}.{os.getpid()}.tmp"  # ручной и ночной запуски не делят tmp
    payload = text.encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    os.replace(tmp, path)


_CSS = """
:root { --bg:#fafafa; --fg:#1a1a1a; --muted:#57606a; --card:#ffffff; --border:#d0d7de;
        --ok:#1a7f37; --nodata:#cf222e; --stale:#9a6700; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#0d1117; --fg:#e6edf3; --muted:#8b949e; --card:#161b22; --border:#30363d;
          --ok:#3fb950; --nodata:#f85149; --stale:#d29922; }
}
body { font-family: system-ui, -apple-system, sans-serif; background: var(--bg);
       color: var(--fg); margin: 2rem; line-height: 1.45; }
h1 { font-size: 1.4rem; margin: 0 0 .25rem; }
p.muted, td.muted { color: var(--muted); }
table { border-collapse: collapse; width: 100%; max-width: 70rem; background: var(--card); }
th, td { border: 1px solid var(--border); padding: .5rem .75rem; text-align: left;
         vertical-align: top; }
th { background: var(--bg); }
td.ok { color: var(--ok); white-space: nowrap; }
td.nodata, td.alert { color: var(--nodata); white-space: nowrap; }
td.stale { color: var(--stale); white-space: nowrap; }
"""


def render_html(report: dict) -> str:
    """Одна страница, встроенный CSS, светлая/тёмная тема; все данные из файлов и gh
    недоверенные — каждое значение через html.escape, внешних скриптов и шрифтов нет."""
    rows = []
    for source in report["sources"]:
        if source["status"] == STATUS_NODATA:
            values = html.escape(source["reason"] or "причина неизвестна")
        else:
            values = "<br>".join(html.escape(line) for line in source["lines"])
        as_of_text = source["fields"].get("as_of_text") or "—"
        rows.append(
            f"<tr><td>{html.escape(source['title'])}</td>"
            f"<td class=\"{source['status']}\">{STATUS_RU[source['status']]}</td>"
            f"<td class=\"muted\">{html.escape(str(as_of_text))}</td>"
            f"<td>{values}</td></tr>")
    return (
        "<!doctype html>\n"
        "<html lang=\"ru\">\n"
        "<head>\n<meta charset=\"utf-8\">\n"
        "<title>Здоровье агентов</title>\n"
        f"<style>{_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        "<h1>Здоровье агентов</h1>\n"
        f"<p class=\"muted\">собрано {html.escape(str(report['generated_at']))} (Paris), "
        f"инструмент hw-run health</p>\n"
        "<table>\n"
        "<tr><th>Источник</th><th>Статус</th><th>Данные на</th><th>Значения</th></tr>\n"
        f"{chr(10).join(rows)}\n"
        "</table>\n"
        "</body>\n"
        "</html>\n")


def notes_base_argv(notes_cmd: str | None) -> list[str]:
    """База команды долга заметок: --notes-cmd целиком заменяет
    `python3 <корень>/tools/hw-run/notes_debt.py`; к базе добавляются count --repo … --json."""
    if notes_cmd:
        base = shlex.split(notes_cmd)
        if not base:
            raise HealthError("--notes-cmd: пустая команда")
        return base
    return [sys.executable or "python3", "-B",
            str(REPO_ROOT / "tools" / "hw-run" / "notes_debt.py")]  # -B: не писать __pycache__ в релиз (issue 918)


def cmd_health(*, json_out: bool = False, no_card: bool = False, card_cmd: str | None = None,
               card_show_cmd: str | None = None,
               notes_cmd: str | None = None, repos: str | None = None, home: str | None = None,
               registry_path=None) -> dict:
    """Собрать источники, записать index.html и health.json, отправить дайджест в карточку.
    Возвращает отчёт; у поля card.ok=False вызывающий ставит код 1 (файлы уже записаны)."""
    now = _now()
    repo_list = [r.strip() for r in (repos or DEFAULT_REPOS).split(",") if r.strip()]
    if not repo_list:
        raise HealthError("--repos: пустой список репозиториев")
    root = state_root()
    index_html = root / "health" / "index.html"
    registry = None
    registry_error = None
    try:
        registry = hw_duties.load_registry(registry_path)
    except hw_duties.DutiesError as exc:
        registry_error = str(exc)
    sources = [
        review_source(root, now),
        notes_source(repo_list, notes_base_argv(notes_cmd), now,
                     max_open=notes_max_open(registry), registry_reason=registry_error),
        registry_source(registry, root / "duties", now, error=registry_error),
        memory_source(Path(os.path.expanduser(home)) if home else Path.home(), now),
        gbrain_source(root, now),
        auth_source(root, now),
    ]
    report = {
        "generated_at": _iso(datetime.fromtimestamp(now, PARIS)),
        "sources": sources,
        "digest": compose_digest(sources, index_html, now),
        "card": {"attempted": False, "ok": None, "error": None},
    }
    write_atomic(index_html, render_html(report))
    write_atomic(root / "health" / "health.json",
                 json.dumps(report, ensure_ascii=False, indent=1) + "\n")
    if no_card:
        report["card"] = {"attempted": False, "ok": True, "error": None}
    else:
        ok, error = update_card(report["digest"], card_cmd, card_show_cmd)
        report["card"] = {"attempted": True, "ok": ok, "error": error}
        if not ok:
            print(f"карточка не принята: {error}", file=sys.stderr)
    write_atomic(root / "health" / "health.json",
                 json.dumps(report, ensure_ascii=False, indent=1) + "\n")
    if json_out:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print(report["digest"])
    return report
