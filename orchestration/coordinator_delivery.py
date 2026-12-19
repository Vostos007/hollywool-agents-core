#!/usr/bin/env python3
"""Доставка одного события координатору Run по поддерживаемой очереди (unit 3).

Перенос проверенной реализации из Shopware `scripts/coordinator_delivery.py`
(раунд 3, live-инцидент run_b60dca9411d4) в общий пакет orchestration/ — с тем же
контрактом и двумя расширениями наряда unit 3:

  - дедупликация события по `task + transition + attempt + result_hash`
    (event_id): повтор той же сдачи не будит координатора снова; новая попытка
    или новый result_hash — новое событие. Прежняя форма вызова (только --run и
    --text) сохранена как контракт совместимости: Shopware-шим до юнита 4 зовёт
    именно её, event_id тогда считается от run+text;
  - статус `acknowledged`: у продюсера НЕТ запроса квитанции потребителя
    (ack — сторона потребителя, `orchestration check --ack`), поэтому отправка в
    очередь никогда не считается доставкой; `--ack <event_id>` помечает событие
    подтверждённым (идемпотентно), и повторный прогон по нему молчит (rc 0,
    suppressed) вместо повторной отправки.

Что перенесено дословно (проверенное):

  - транспорт: ТОЛЬКО очередь `orchestration send --to run:<id>`;
  - привязка: `orchestration run-show` — истина; Run, чей зарегистрированный
    coordinator_handle расходится с заявленным или является ручкой пары
    (дефект run_b60dca9411d4), отказывает до любой отправки (rc 2);
  - дедуп очереди: message_id хранится в состоянии; pending-повтор НЕ шлёт
    второе сообщение (новое — только если прошлую отправку очередь отвергла);
  - целостность: ограниченные по времени подпроцессы, атомарная запись
    состояния, битое состояние — fail closed (rc 4) без перезаписи;
  - краш-семантика: AT-LEAST-ONCE, явно. У `orchestration send` нет ключа
    идемпотентности: краш между приёмом очередью и save_state теряет message_id,
    повтор шлёт дубль. Exactly-once не заявляется; потребитель обязан терпеть
    дубль события ПРИНЯТО.

Коды выхода: 0 доставлено/подавлено · 2 блок · 3 честный pending · 4 битое
состояние. Запуск команды — не квитанция: rc 0 от обёртки вызова не означает
доставку, только rc 0 этого скрипта с подтверждённым статусом — квитанция.

Использование:

    python3 orchestration/coordinator_delivery.py --run <id> --coordinator <term> \
        --worker <term> --reviewer <term> --text "<событие>" \
        [--task <task>] [--transition <имя>] [--attempt N] [--result-hash <sha>] \
        [--state-file <путь>] [--orca-cmd …]
    python3 orchestration/coordinator_delivery.py --ack <event_id> --state-file <путь>
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

SUBPROCESS_TIMEOUT = 60.0
EVENT_FIELDS = ("task", "transition", "attempt", "result_hash")
EVENT_TYPES = {
    "DRAFT_READY", "REVIEW_VERDICT", "PROBE_REQUEST", "ACCEPTED",
    "CI_RED", "ASK", "OWNER_DECISION",
}


def fingerprint(run: str, text: str) -> str:
    return hashlib.sha256(f"{run}\n{text}".encode()).hexdigest()[:16]


def event_id(task: str | None, transition: str | None, attempt: str | None,
             result_hash: str | None, run: str | None, text: str | None) -> str:
    """Идентичность события: `task + transition + attempt + result_hash`.

    Поля наряда unit 3 — первичны; пустой набор (контракт совместимости
    Shopware-шима) считает по run+text, как раунд 3.
    """
    if task or transition or attempt or result_hash:
        core = json.dumps(
            {name: (value or "") for name, value in
             zip(EVENT_FIELDS, (task, transition, attempt, result_hash))},
            ensure_ascii=False, sort_keys=True,
        )
        return hashlib.sha256(core.encode()).hexdigest()[:16]
    return fingerprint(run or "", text or "")


def nonce_line(fp: str) -> str:
    return f"[coordinator-delivery {fp}]"


def canonical_event_id(repo: str, task: str, transition: str, attempt: str,
                       sha: str, fingerprint_value: str) -> str:
    """Identity in the v2 journal; never depends on timestamps or mtime."""
    fields = {
        "repo": repo, "task": task, "type": transition,
        "attempt": attempt, "sha": sha, "fingerprint": fingerprint_value,
    }
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def artifact_header(path: Path) -> dict[str, str]:
    """Read identity fields only from the response artifact's header."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()[:40]
    except OSError:
        return {}
    fields: dict[str, str] = {}
    for line in lines:
        if not line.strip() and fields:
            break
        key, sep, value = line.partition(":")
        if sep and key.strip() in {"event_id", "attempt", "fingerprint", "repo", "task", "sha"}:
            fields[key.strip()] = value.strip().strip("`\"'")
    return fields


def complete_from_artifact(state_path: Path, artifact: Path) -> bool:
    """Set done only when the response header proves the same event identity."""
    fields = artifact_header(artifact)
    fp = fields.get("event_id", "")
    if not fp:
        return False
    state = load_state(state_path)
    entry = state.get(fp)
    if not isinstance(entry, dict):
        return False
    identity = entry.get("identity") or {}
    if any(fields.get(key) != str(identity.get(source, "")) for key, source in (
        ("attempt", "attempt"), ("fingerprint", "fingerprint"),
    )):
        return False
    if any(key in fields and fields[key] != str(identity.get(key, ""))
           for key in ("repo", "task", "sha")):
        return False
    entry["notified"] = True
    entry["done"] = True
    entry["done_artifact"] = str(artifact)
    entry["done_at"] = datetime.now(timezone.utc).isoformat()
    entry["status"] = "acknowledged"
    for alias in entry.get("aliases", []):
        state[alias] = dict(entry)
    save_state(state_path, state)
    return True


def load_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        print(f"BLOCKED: corrupt coordinator-delivery state {path}: {exc}", file=sys.stderr)
        raise SystemExit(4)
    if not isinstance(state, dict):
        print(f"BLOCKED: corrupt coordinator-delivery state {path}: not an object", file=sys.stderr)
        raise SystemExit(4)
    return state


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_fallback(state_dir: Path, fp: str, payload: dict) -> Path:
    path = state_dir / "fallback" / f"{fp}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(f"{key}: {value}" for key, value in payload.items()) + "\n",
        encoding="utf-8",
    )
    return path


def run_cmd(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=SUBPROCESS_TIMEOUT)


def json_result(proc: subprocess.CompletedProcess) -> dict:
    try:
        return json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {}


def fetch_run_handle(args: argparse.Namespace) -> str:
    """НАСТОЯЩАЯ ручка координатора из метаданных Run (не доверяем argv)."""
    proc = run_cmd([*args.orca_cmd, "orchestration", "run-show", "--id", args.run, "--json"])
    handle = (json_result(proc).get("result") or {}).get("run", {}).get("coordinator_handle")
    if proc.returncode != 0 or not handle:
        print(
            f"BLOCKED: run metadata unavailable for {args.run} (rc={proc.returncode}); "
            "refusing to deliver against unverified binding.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return str(handle)


def queue_send(args: argparse.Namespace, text: str) -> str:
    """Отправить в поддерживаемую очередь; id сообщения ('' при отказе).

    AT-LEAST-ONCE по крашам: этот вызов и позднейший save_state не атомарны
    вместе; краш между ними теряет message_id, и повтор шлёт заново. Ключа
    идемпотентности в документированной очереди нет."""

    proc = run_cmd(
        [
            *args.orca_cmd, "orchestration", "send",
            "--to", f"run:{args.run}",
            "--subject", f"coordinator-delivery {args.run}",
            "--body", text,
            "--type", "status",
            "--from", args.coordinator if args.coordinator.startswith("term_") else "coordinator-delivery",
            "--json",
        ]
    )
    message = (json_result(proc).get("result") or {}).get("message") or {}
    if proc.returncode != 0 or not message.get("id"):
        print(
            f"queue refused the event (rc={proc.returncode}): "
            f"{(proc.stderr or proc.stdout or '')[:200]}",
            file=sys.stderr,
        )
        return ""
    return str(message["id"])


def acknowledge(state_path: Path, fp: str) -> int:
    """Mark notification only; completion is a separate artifact-backed step."""
    state = load_state(state_path)
    alias_entry = state.get(fp) if isinstance(state.get(fp), dict) else {}
    canonical_fp = str(alias_entry.get("event_id") or fp)
    entry = state.get(canonical_fp)
    if not isinstance(entry, dict):
        entry = dict(alias_entry)
    now = datetime.now(timezone.utc).isoformat()
    entry.update({"status": "acknowledged", "notified": True,
                  "notified_at": entry.get("notified_at") or now})
    aliases = list(dict.fromkeys([*entry.get("aliases", []),
                                  *([fp] if fp != canonical_fp else [])]))
    entry["event_id"] = canonical_fp
    entry["aliases"] = aliases
    state[canonical_fp] = entry
    for alias in aliases:
        state[alias] = dict(entry)
    save_state(state_path, state)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", help="Run координатора (при доставке)")
    parser.add_argument("--coordinator", help="ручка, которую вызывающий СЧИТАЕТ координатором")
    parser.add_argument("--worker")
    parser.add_argument("--reviewer")
    parser.add_argument("--text", help="тело события; отпечаток-нонс дописывается")
    parser.add_argument("--task", help="задача события (дедуп unit 3)")
    parser.add_argument("--transition", help="переход события: accepted, canceled_duplicate…")
    parser.add_argument("--attempt", help="номер доставленной попытки")
    parser.add_argument("--result-hash", dest="result_hash", help="sha256 байтов RESULT")
    parser.add_argument("--repo", default="", help="устойчивая идентичность репозитория")
    parser.add_argument("--event-type", default="", help="тип события таблицы переходов")
    parser.add_argument("--sha", default="", help="SHA коммита, если событие привязано к HEAD")
    parser.add_argument("--fingerprint", default="", help="отпечаток артефакта/перехода")
    parser.add_argument("--ack-artifact", type=Path,
                        help="ответный артефакт с event_id/attempt/fingerprint в шапке")
    parser.add_argument("--confirm-absent", help="доказать отсутствие эффекта uncertain-события")
    parser.add_argument(
        "--state-file", type=Path, default=Path("state/coordinator_delivery_state.json")
    )
    parser.add_argument("--orca-cmd", nargs="+", default=["orca"], help="orca replacement (tests)")
    parser.add_argument("--ack", help="не доставлять: пометить event_id подтверждённым")
    args = parser.parse_args(argv)

    lock_path = args.state_file.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.ack:
            return acknowledge(args.state_file, args.ack)
        if args.ack_artifact:
            return 0 if complete_from_artifact(args.state_file, args.ack_artifact) else 2
        if args.confirm_absent:
            return confirm_absent(args.state_file, args.confirm_absent)
        return _deliver(args, lock_path)


def confirm_absent(state_path: Path, fp: str) -> int:
    state = load_state(state_path)
    alias_entry = state.get(fp) if isinstance(state.get(fp), dict) else {}
    canonical_fp = str(alias_entry.get("event_id") or fp)
    entry = state.get(canonical_fp)
    if not isinstance(entry, dict) or entry.get("status") != "uncertain":
        return 2
    entry.update({"status": "pending", "message_id": "", "absence_confirmed": True})
    state[canonical_fp] = entry
    for alias in entry.get("aliases", []):
        state[alias] = dict(entry)
    save_state(state_path, state)
    return 0


def _deliver(args: argparse.Namespace, lock_path: Path) -> int:
    for required in ("run", "coordinator", "worker", "reviewer", "text"):
        if not getattr(args, required, None):
            print(f"BLOCKED: --{required.replace('_', '-')} обязателен при доставке", file=sys.stderr)
            raise SystemExit(2)
    args.state_file.parent.mkdir(parents=True, exist_ok=True)
    transition = args.event_type or args.transition or ""
    normalized_transition = transition.upper() if transition else ""
    if transition and normalized_transition not in EVENT_TYPES:
        print(f"BLOCKED: unsupported event type {transition}", file=sys.stderr)
        return 2
    fingerprint_value = args.fingerprint or args.result_hash or ""
    is_v2 = bool(args.repo or args.event_type or args.sha or args.fingerprint)
    fp = (canonical_event_id(
        args.repo, args.task or "", normalized_transition, args.attempt or "",
        args.sha or "", fingerprint_value,
    ) if is_v2 else event_id(args.task, args.transition, args.attempt, args.result_hash,
                            args.run, args.text))
    state = load_state(args.state_file)
    legacy = fingerprint(args.run or "", args.text or "")
    entry = state.get(fp) if isinstance(state.get(fp), dict) else {}
    if is_v2 and not entry:
        incoming_identity = {
            "repo": args.repo, "task": args.task or "", "type": normalized_transition,
            "attempt": args.attempt or "", "sha": args.sha or "",
            "fingerprint": fingerprint_value,
        }
        old_v1_id = event_id(args.task, args.transition or transition, args.attempt,
                             args.result_hash, args.run, args.text)
        for old_key in dict.fromkeys((legacy, old_v1_id)):
            candidate = state.get(old_key)
            if not isinstance(candidate, dict):
                continue
            old = dict(candidate)
            old_event = str(old.get("event_id") or old_key)
            old_identity = old.get("identity")
            if isinstance(old_identity, dict):
                identity_matches = all(
                    str(old_identity.get(key) or "") == str(value)
                    for key, value in incoming_identity.items()
                )
            else:
                # A v1 key proves only its encoded task/transition/attempt/result.
                # Run/text aliases alone carry no authority to suppress a new v2 event.
                identity_matches = (old_event == old_v1_id or (
                    old_key == legacy and old.get("status") == "pending"
                    and bool(old.get("message_id"))
                ) or (
                    old_key == legacy and old.get("status") == "uncertain"
                    and not old.get("message_id")
                ))
            if not identity_matches:
                continue
            aliases = list(dict.fromkeys([*old.get("aliases", []), legacy,
                                          old_key, old_event]))
            entry = {**old, "event_id": fp, "identity": incoming_identity,
                     "aliases": aliases}
            state[fp] = entry
            for alias in aliases:
                state[alias] = dict(entry)
            save_state(args.state_file, state)
            break
    if entry.get("status") in ("acknowledged", "done"):
        # Единственный честный «больше не слать»: событие подтверждено
        # потребителем (--ack), а не фактом запуска этой команды.
        print(f"SUPPRESSED {fp}: acknowledged", file=sys.stderr)
        return 0
    if entry.get("status") == "delivered":
        # Раунды 1–3 фабриковали этот статус; это НЕ квитанция. Миграция в
        # честный pending С СОХРАНЕНИЕМ message_id очереди: повтор не шлёт
        # второе сообщение, обновляет fallback и выходит 3.
        entry = {**entry, "status": "pending"}
        state[fp] = entry
        save_state(args.state_file, state)

    if (entry.get("status") == "pending" and entry.get("message_id")
            and entry.get("fallback") and Path(str(entry["fallback"])).is_file()):
        print(f"PENDING {fp}: retaining queued message {entry['message_id']}; no duplicate send; "
              f"attempt {int(entry.get('attempts') or 1) + 1}", file=sys.stderr)
        return 3

    # Привязка к НАСТОЯЩИМ метаданным Run, до любой отправки.
    real_handle = fetch_run_handle(args)
    if real_handle != args.coordinator:
        print(
            f"BLOCKED: run {args.run} registers coordinator_handle={real_handle}, "
            f"caller claimed {args.coordinator} — refusing to deliver against a "
            "binding the metadata does not confirm.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if real_handle in (args.worker, args.reviewer):
        print(
            f"BLOCKED: run {args.run} is MIS-BOUND — its registered coordinator "
            f"handle {real_handle} is the worker/reviewer pair handle (the "
            "run_b60dca9411d4 defect). Fix the run binding; queue delivery to a "
            "mis-bound run would wake the wrong pane again.",
            file=sys.stderr,
        )
        raise SystemExit(2)

    # Дедуп очереди: незакрытый message_id ОЖИДАЕТСЯ, повторно не шлётся.
    if entry.get("status") == "uncertain" and not entry.get("absence_confirmed"):
        state_dir = args.state_file.parent
        fallback = write_fallback(state_dir, fp, {
            "event_id": fp, "run": args.run, "task": args.task or "",
            "transition": transition, "attempt": args.attempt or "",
            "reason": "uncertain external send; repeat prohibited",
        })
        state[fp] = {**entry, "fallback": str(fallback)}
        save_state(args.state_file, state)
        print(f"UNCERTAIN {fp}: no repeat without proof of absence", file=sys.stderr)
        return 3
    message_id = str(entry.get("message_id") or "")
    if message_id:
        send_note = f"retaining queued message {message_id}; no duplicate send"
    else:
        if is_v2:
            entry = {
                **entry, "event_id": fp, "status": "uncertain", "notified": False,
                "done": bool(entry.get("done", False)),
                "first_seen": entry.get("first_seen") or datetime.now(timezone.utc).isoformat(),
                "identity": {
                    "repo": args.repo, "task": args.task or "", "type": transition,
                    "attempt": args.attempt or "", "sha": args.sha or "",
                    "fingerprint": fingerprint_value,
                },
            }
            entry.pop("absence_confirmed", None)
            entry["aliases"] = list(dict.fromkeys([*entry.get("aliases", []), legacy]))
            state[fp] = entry
            state[legacy] = dict(entry)
            save_state(args.state_file, state)
        text = f"{args.text}\n{nonce_line(fp)}"
        try:
            message_id = queue_send(args, text)
        except (OSError, subprocess.SubprocessError) as exc:
            if is_v2:
                entry = {**entry, "status": "uncertain", "send_error": type(exc).__name__}
                state[fp] = entry
                for alias in entry.get("aliases", []):
                    state[alias] = dict(entry)
                save_state(args.state_file, state)
                print(f"UNCERTAIN {fp}: {type(exc).__name__}; no repeat", file=sys.stderr)
                return 3
            raise
        send_note = f"queued as {message_id}" if message_id else "queue refused"

    now = datetime.now(timezone.utc).isoformat()
    state_dir = args.state_file.parent

    attempts = int(entry.get("attempts") or 0) + 1
    reason = "queue refused (no message id)" if not message_id else (
        f"{send_note}; producer has no supported consumer-receipt query — "
        "stays pending until the consumer acks"
    )
    fallback = write_fallback(
        state_dir,
        fp,
        {
            "event_id": fp,
            "run": args.run,
            "task": args.task or "",
            "transition": args.transition or "",
            "attempt": args.attempt or "",
            "result_hash": args.result_hash or "",
            "coordinator_handle": real_handle,
            "at": now,
            "attempt_n": attempts,
            "reason": reason,
            "message_id": message_id,
            "event": f"{args.text}\n{nonce_line(fp)}",
        },
    )
    prior = state.get(fp) if isinstance(state.get(fp), dict) else entry
    if is_v2 and not message_id:
        status = "uncertain"
    else:
        status = "pending"
    row = {
        **prior,
        "status": status,
        "event_id": fp,
        "coordinator_handle": real_handle,
        "message_id": message_id,
        "attempts": attempts,
        "first_seen": prior.get("first_seen") or now,
        "fallback": str(fallback),
        "notified": bool(prior.get("notified", False)),
        "done": bool(prior.get("done", False)),
    }
    if is_v2:
        aliases = list(dict.fromkeys([*row.get("aliases", []), legacy]))
        row["aliases"] = aliases
        for alias in aliases:
            state[alias] = dict(row)
    state[fp] = row
    save_state(args.state_file, state)
    print(
        f"FALLBACK {fp} attempt {attempts} -> {fallback} ({reason}); "
        "pending is retryable, NOT delivered",
        file=sys.stderr,
    )
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
