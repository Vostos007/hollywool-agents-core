#!/usr/bin/env python3
"""Утренние страницы: одна на оркестратора за сутки и одна на ночную смену.

Команда для утра. Читает только то, что уже пишут существующие механизмы
хоста, ничего своего состояния не заводит и ничего не запускает:

- задания hw-run: `$XDG_STATE_HOME/hw-run/jobs/<задание>/` — request.json
  (кто запустил: поле owner), status.json (state, started_at), result.json
  (status, reason). Оркестратор — это owner задания; за сутки берутся задания
  с started_at не старше 24 часов;
- журнал hw-board: `$HW_BOARD_DB`, иначе `$XDG_STATE_HOME/hw-board/board.db`
  (нет базы — молча пропускаем): записи claude-session, codex-session и agy-session с
  живым пульсом за сутки;
- итог ночной смены: JSON-файл, переданный аргументом `--night`. Это словарь,
  который возвращает orchestration/night_shift.run_shift (repo, sha, observe,
  steps с квитанциями, debt, backlog, would), с необязательным полем
  shop_down: true — «витрина упала». Пока исполнитель ночной смены не пишет
  итог на диск, итог передают явно; отдельной проверки доступности витрины
  в репозитории нет.

Страницы пишет в Markdown по-русски, простыми короткими фразами, без веток,
хэшей и кодов в первой строке. Каталог: `--out`, иначе
`$XDG_STATE_HOME/hw-morning/<дата>/`.

Сигнал владельцу — только когда магазин упал (shop_down в итоге ночи).
Своего канала нет: при падении магазина генератор пишет файл ALERT рядом со
страницами, отметку в странице и выходит с кодом 3. Юнит падает, и его
OnFailure=hollywool-hw-work-failure@ (контур хоста, как у hw-run-night) будит
владельца. Без падения магазина файла ALERT нет и код выхода 0.

Таймеры и юниты systemd не ставит и не хранит: включение — отдельное
решение владельца. Только stdlib, только чтение чужого состояния и запись
в свой каталог вывода. Переменные окружения не печатает.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

WINDOW_S = 24 * 3600
NIGHT_PAGE = "night.md"
ALERT_NAME = "ALERT"
SHOP_DOWN_RC = 3  # магазин упал: юнит падает, контур OnFailure будит владельца
BOARD_KINDS = ("claude-session", "codex-session", "agy-session")
RU_MONTHS = ("", "января", "февраля", "марта", "апреля", "мая", "июня",
             "июля", "августа", "сентября", "октября", "ноября", "декабря")
# читаемое имя оркестратора по префиксу идентификатора; сам идентификатор
# остаётся в теле страницы, первая строка без кодов
_NAME_BY_PREFIX = (
    ("claude:", "Клод"),
    ("codex:", "Кодекс"),
    ("agy:", "Антигравити"),
    ("pi:", "Пи"),
    ("night:", "ночной цикл"),
)

_STEP_DONE = {
    "backup": "Сделана резервная копия.",
    "full": "Полный набор проверок зелёный.",
    "record": "Итоги ночи записаны в бэклог.",
}
_STEP_BROKEN = {
    "backup": "Резервная копия не удалась.",
    "full": "Полный набор проверок красный.",
    "repair": "Починка не удалась.",
    "rollback": "Откат не удался.",
    "record": "Записать итоги в бэклог не удалось.",
}
_STEP_FIXED = {
    "repair": "Поломку починили с одной попытки.",
    "rollback": "Сделан откат.",
}


def _state_base() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME")
                or Path.home() / ".local" / "state")


def _jobs_root(explicit: str | None) -> Path:
    return Path(explicit) if explicit else _state_base() / "hw-run" / "jobs"


def _board_db(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    return Path(os.environ.get("HW_BOARD_DB")
                or _state_base() / "hw-board" / "board.db")


def _default_out(now: float) -> Path:
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    return _state_base() / "hw-morning" / day


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _owner_name(owner: str) -> str:
    for prefix, name in _NAME_BY_PREFIX:
        if owner.startswith(prefix):
            return name
    return "оркестратор"


def _safe_stem(owner: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]", "-", owner).strip("-.")
    return stem[:64] or "orchestrator"


def load_jobs(root: Path, now: float) -> dict:
    """Задания hw-run за сутки, сгруппированные по запустившему (owner)."""
    owners: dict[str, dict] = {}
    try:
        entries = sorted(p for p in root.glob("job-*") if p.is_dir())
    except OSError:
        return owners
    for job in entries:
        status = _read_json(job / "status.json")
        request = _read_json(job / "request.json")
        if not isinstance(status, dict) and not isinstance(request, dict):
            continue
        source = status if isinstance(status, dict) else request
        request = request if isinstance(request, dict) else {}
        owner = source.get("owner")
        started = source.get("started_at")
        if not isinstance(owner, str) or not owner:
            continue
        if not isinstance(started, (int, float)) or not (
                now - WINDOW_S <= started <= now):
            continue
        result = _read_json(job / "result.json")
        result = result if isinstance(result, dict) else {}
        state = status.get("state") if isinstance(status, dict) else None
        label = request.get("task_id") or job.name
        note = result.get("reason")
        workdir = request.get("workdir")
        owners.setdefault(owner, {"jobs": [], "board": None})
        owners[owner]["jobs"].append({
            "label": str(label),
            "state": str(state or ""),
            "ok": result.get("status") == "ok",
            "reason": note if isinstance(note, str) and note else "",
            "folder": Path(str(workdir)).name if workdir else "",
        })
    return owners


def load_board(db_path: Path, now: float) -> dict:
    """Сессии оркестраторов с доски hw-board с пульсом за сутки.

    Базы нет или она не читается — пусто: доска источник необязательный.
    """
    if not db_path.is_file():
        return {}
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"SELECT * FROM entries WHERE kind IN ({','.join('?' * len(BOARD_KINDS))})",
            BOARD_KINDS).fetchall()
        con.close()
    except sqlite3.Error:
        return {}
    out = {}
    for row in rows:
        heartbeat = row["heartbeat"]
        if not isinstance(heartbeat, (int, float)) or heartbeat < now - WINDOW_S:
            continue
        out[str(row["id"])] = {
            "repo": row["repo"] or "",
            "task": row["task"] or "",
            "status": row["status"] or "",
            "jobs": [],
            "board": True,
        }
    return out


def _merge(jobs: dict, board: dict) -> dict:
    merged = dict(board)
    for owner, data in jobs.items():
        if owner in merged:
            merged[owner]["jobs"] = data["jobs"]
        else:
            merged[owner] = {"jobs": data["jobs"], "board": None,
                             "repo": "", "task": "", "status": ""}
    return merged


def _morning_line(now: float) -> str:
    moment = datetime.fromtimestamp(now)
    return f"Утро {moment.day} {RU_MONTHS[moment.month]} {moment.year}."


def _section(title: str, lines: list[str]) -> list[str]:
    if not lines:
        return []
    return ["", f"## {title}"] + [f"- {line}" for line in lines]


def night_page(night, now: float) -> tuple[str, bool]:
    """Текст страницы ночной смены и признак «магазин упал»."""
    shop_down = isinstance(night, dict) and night.get("shop_down") is True
    head = ["# Ночная смена", "", _morning_line(now), ""]
    if not isinstance(night, dict):
        return "\n".join(head + ["Итога ночной смены за эту ночь нет.",
                                 "Итог не передан или непонятен."]), False

    done, broken, fixed = [], [], []
    steps = night.get("steps")
    for receipt in steps if isinstance(steps, list) else []:
        if not isinstance(receipt, dict):
            continue
        step, ok = receipt.get("step"), receipt.get("result") is True
        if ok:
            if step in _STEP_FIXED:
                fixed.append(_STEP_FIXED[step])
            elif step in _STEP_DONE:
                done.append(_STEP_DONE[step])
        elif step in _STEP_BROKEN:
            broken.append(_STEP_BROKEN[step])

    lines = list(head)
    if night.get("observe") is True:
        lines.append("Смена шла в режиме наблюдения: смотрела, но ничего не меняла.")
    repo = night.get("repo")
    if isinstance(repo, str) and repo:
        lines.append(f"Смена работала с репозиторием {repo}.")
    lines += _section("Что сделано", done)
    lines += _section("Что сломалось и починено", broken + fixed)

    debt = night.get("debt")
    debt_note = None
    if isinstance(debt, list):
        debt_note = ("Список долга пуст." if not debt
                     else f"В списке долга осталось записей: {len(debt)}.")

    waiting = []
    backlog = night.get("backlog")
    if isinstance(backlog, list):
        waiting += [t for t in backlog if isinstance(t, str) and t]
    would = night.get("would")
    if isinstance(would, list) and would:
        waiting += ["Без наблюдения сделала бы: " + w
                    for w in would if isinstance(w, str) and w]
    if shop_down:
        waiting.append("Магазин упал. Генератор вышел с кодом 3: юнит упал, контур оповещений хоста будит владельца; файл ALERT лежит рядом.")
    if not waiting:
        waiting = ["Ничего срочного. Владельцу ничего не нужно."]
    lines += _section("Что ждёт владельца", waiting)
    if debt_note:
        lines += ["", debt_note]
    return "\n".join(lines), shop_down


def orchestrator_page(owner: str, data: dict, now: float) -> str:
    jobs = data.get("jobs") or []
    lines = ["# Оркестратор " + _owner_name(owner).capitalize(),
             "", _morning_line(now), "", f"Идентификатор: {owner}."]
    if data.get("board"):
        repo = data.get("repo")
        if repo:
            lines.append(f"Следил за репозиторием {repo}.")
        if data.get("status") == "closed":
            lines.append("Сессия на доске закрыта.")

    done, broken, waiting, folders = [], [], [], []
    ok_count = running = 0
    for job in jobs:
        if job["state"] in ("running", "starting"):
            running += 1
            done.append(f"Задание {job['label']} ещё работает.")
        elif job["ok"]:
            ok_count += 1
        else:
            note = f": {job['reason']}" if job["reason"] else "."
            broken.append(f"Задание {job['label']} сломалось{note}")
            waiting.append(f"Глянь, почему задание {job['label']} не прошло.")
        if job["folder"] and job["folder"] not in folders:
            folders.append(job["folder"])
    total = len(jobs)
    if total:
        lines.append(f"Запустил заданий за сутки: {total}. "
                     f"Закончились хорошо: {ok_count}. "
                     f"Работают сейчас: {running}.")
    else:
        lines.append("Заданий hw-run за сутки не запускал.")
    if folders:
        lines.append("Папки работы: " + ", ".join(folders[:3]) + ".")

    lines += _section("Что сделано", done)
    lines += _section("Что сломалось и починено", broken)
    if not waiting:
        waiting = ["Ничего. Владельцу ничего не нужно."]
    lines += _section("Что ждёт владельца", waiting)
    return "\n".join(lines)


def _unique_stem(stem: str, taken: set) -> str:
    name, n = stem, 1
    while name in taken:
        n += 1
        name = f"{stem}-{n}"
    taken.add(name)
    return name


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Утренние страницы: по одной на оркестратора за сутки "
                    "и одна на ночную смену.")
    parser.add_argument("--out", help="каталог вывода; по умолчанию "
                        "$XDG_STATE_HOME/hw-morning/<дата>/")
    parser.add_argument("--night", help="JSON с итогом ночной смены "
                        "(результат night_shift.run_shift, поле shop_down — "
                        "витрина упала)")
    parser.add_argument("--jobs", help="каталог заданий hw-run "
                        "(по умолчанию $XDG_STATE_HOME/hw-run/jobs)")
    parser.add_argument("--board", help="база hw-board (по умолчанию "
                        "$HW_BOARD_DB или $XDG_STATE_HOME/hw-board/board.db)")
    parser.add_argument("--now", type=float, default=time.time(),
                        help="какое «сейчас» брать (эпоха); для повторимых "
                        "прогонов")
    args = parser.parse_args(argv)

    now = args.now
    night = _read_json(Path(args.night)) if args.night else None
    orchestrators = _merge(load_jobs(_jobs_root(args.jobs), now),
                           load_board(_board_db(args.board), now))
    out_dir = Path(args.out) if args.out else _default_out(now)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"ОТКАЗ: каталог вывода не создан ({type(e).__name__})",
              file=sys.stderr)
        return 2

    night_text, shop_down = night_page(night, now)
    (out_dir / NIGHT_PAGE).write_text(night_text + "\n", encoding="utf-8")
    print(f"страница: {out_dir / NIGHT_PAGE}")

    taken = {Path(NIGHT_PAGE).stem}  # владелец «night» не затрёт страницу ночи
    for owner in sorted(orchestrators):
        stem = _unique_stem(_safe_stem(owner), taken)
        page = out_dir / f"{stem}.md"
        page.write_text(
            orchestrator_page(owner, orchestrators[owner], now) + "\n",
            encoding="utf-8")
        print(f"страница: {page}")

    alert = out_dir / ALERT_NAME
    if not shop_down:
        # Повторный запуск в тот же каталог: прошлый сигнал больше не правда.
        try:
            alert.unlink()
        except FileNotFoundError:
            pass
    if shop_down:
        alert.write_text(
            "Магазин упал. Ночная смена сообщила о падении витрины. "
            f"{_morning_line(now)}\n", encoding="utf-8")
        print(f"сигнал: {alert}")
        # Код выхода SHOP_DOWN_RC роняет юнит: OnFailure= зовёт контур хоста
        # hollywool-hw-work-failure@, он и будит владельца. Файл ALERT — улика.
        return SHOP_DOWN_RC
    return 0


if __name__ == "__main__":
    sys.exit(main())
