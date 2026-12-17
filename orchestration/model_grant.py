#!/usr/bin/env python3
"""Выдача допуска на дорогую модель субагента (наряд tokens-agents-1010, М1).

Минимальный CLI в стиле lane: пишет подписанный допуск в каталог состояния
($HW_MODEL_GRANTS_DIR или ~/.local/state/hollywool-agents/model-grants/,
файлы 0600, владелец — пользователь) и строку в overrides.log. Ключ подписи
(.key, 0600) создаётся при первом выпуске и живёт в том же каталоге; пишет его
только этот скрипт — конфигурация, доступная агенту на запись, допуски не
содержит, простой переменной окружения разрешения нет.

Хук-потребитель — hooks/subagent_model_gate.py: он проверяет подпись и срок,
расходует допуск атомарно (flock + os.replace в consumed/) и пишет
аудит-строку в grants.log.

Примеры:
    python3 orchestration/model_grant.py issue --task tokens-agents-1010 \\
        --model opus --agent code-reviewer --hours 4
    python3 orchestration/model_grant.py list
"""

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


def grants_dir() -> Path:
    env = os.environ.get("HW_MODEL_GRANTS_DIR")
    if env:
        return Path(env)
    return Path.home() / ".local" / "state" / "hollywool-agents" / "model-grants"


def overrides_log() -> Path:
    env = os.environ.get("OVERRIDES_LOG")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent / "state" / "overrides.log"


def ensure_key(directory: Path) -> bytes:
    """Ключ подписи 0600; создаётся один раз, дальше читается."""
    path = directory / ".key"
    try:
        return path.read_bytes().strip()
    except FileNotFoundError:
        pass
    key = hashlib.sha256(os.urandom(32)).hexdigest().encode("ascii")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(key)
    return key


def signature(key: bytes, body: dict) -> str:
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False)
    return hmac.new(key, canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def issue(args) -> int:
    model = args.model.strip().lower()
    if not model:
        print("issue: --model пуст", file=sys.stderr)
        return 2
    directory = grants_dir()
    directory.mkdir(parents=True, exist_ok=True)
    key = ensure_key(directory)
    now = datetime.now(timezone.utc)
    body = {
        "task": args.task,
        "model": model,
        "agent": args.agent,
        "issued": now.isoformat(),
        "expires": (now + timedelta(hours=args.hours)).isoformat(),
    }
    grant = {**body, "sig": signature(key, body)}
    safe_task = re.sub(r"[^A-Za-z0-9_.-]", "_", args.task)[:60] or "grant"
    name = f"{safe_task}-{now.strftime('%Y%m%dT%H%M%S')}.json"
    target = directory / name
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(grant, fh, ensure_ascii=False, indent=1)
    try:
        log = overrides_log()
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(f"{now.isoformat()} GRANT_ISSUED task={args.task} model={model} "
                     f"agent={args.agent or '-'} expires={body['expires']} file={name}\n")
    except OSError as exc:
        print(f"issue: overrides.log не записан: {exc}", file=sys.stderr)
    print(target)
    return 0


def list_grants(args) -> int:
    directory = grants_dir()
    try:
        names = sorted(p for p in directory.glob("*.json") if p.is_file())
    except OSError:
        names = []
    now = datetime.now(timezone.utc)
    for path in names:
        try:
            grant = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            print(f"{path.name}: не разобран")
            continue
        expires = str(grant.get("expires", ""))
        state = "истёк" if expires and _expired(expires, now) else "действует"
        print(f"{path.name} task={grant.get('task')} model={grant.get('model')} "
              f"agent={grant.get('agent')} expires={expires} {state}")
    return 0


def _expired(expires: str, now: datetime) -> bool:
    try:
        moment = datetime.fromisoformat(expires)
    except ValueError:
        return True
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment <= now


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="model_grant", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_issue = sub.add_parser("issue", help="выдать допуск на модель субагента")
    p_issue.add_argument("--task", required=True, help="задача/полоса допуска")
    p_issue.add_argument("--model", required=True, help="дорогая модель: opus | fable | claude-opus-*")
    p_issue.add_argument("--agent", default="", help="агент, которому выдан допуск")
    p_issue.add_argument("--hours", type=int, default=4, help="срок действия в часах")
    p_issue.set_defaults(func=issue)
    p_list = sub.add_parser("list", help="список допусков в каталоге состояния")
    p_list.set_defaults(func=list_grants)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
