"""21:00 MSK wrap-up: one resumed turn per profile, then the day is closed.

Run by hh-wrapup.timer. A profile whose session is open today gets a final
`--resume` turn (summarize the day, hand the summary to the coordinator
inbox through hh-say --owner-dm; owner decision 17.12.2026 — no DM to the
owner). The wrap-up takes the same per-profile lock as the turns, so it
never runs inside a working turn. The day is marked closed only after the
turn succeeded AND its summary actually went out through the listener socket
(counted by the listener): a failed wrap-up leaves the day open for the
after-midnight catch-up. Profiles are derived from the routes file, no second
list to maintain.
"""
from __future__ import annotations

import datetime
import json
import logging
import shutil
import uuid
from pathlib import Path

from tools.hh import failure, lock, orchestrator
from tools.hh.safelog import log_exc

logger = logging.getLogger("hh")

WRAPUP_PROMPT = (
    "Рабочий день по этой сессии заканчивается. Подведи итог: что было сделано "
    "и что осталось открытым. Отправь итог координатору в папку входящих: "
    "`hh-say --owner-dm --summary \"итог…\"` (замени текст на свой итог; флаг теперь "
    "означает «итог координатору», не личку владельца). По-русски, кратко. "
    "Абзацы итога передавай отдельными аргументами в кавычках; в командах Bash не "
    "используй знаки доллара и перевод строки — хук их запрещает."
)


def audit_counts(state_dir: Path, profile: str, day: str) -> str:
    day = datetime.date.fromisoformat(day).isoformat()
    counts = {"task": 0, "report": 0}
    path = state_dir / f"audit-{day}.jsonl"
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and record.get("kind") == "routed" and record.get("profile") == profile:
                    authority = record.get("authority")
                    if isinstance(authority, str) and authority in counts:
                        counts[authority] += 1
    except FileNotFoundError:
        pass
    except OSError:
        return "Счётчики аудита недоступны."
    return f"Счётчики входящих обращений: task: {counts['task']}, report: {counts['report']}."


def profiles_from_routes(routes: dict) -> set[str]:
    profiles = set(routes.get("defaults", {}).values())
    profiles.update(routes.get("channels", {}).values())
    return profiles


def close_profile(
    profile: str,
    *,
    store,
    claude,
    owner_id: str,
    state_dir: Path,
    socket_path: str,
    day,
    audit,
    lock_wait_s: float = 120.0,
    notify_failure: bool = True,
    authority: str = "task",
) -> str:
    if authority != "task":
        return "skipped"
    day_str = day()
    status, turns_done = store.day_status(profile, day_str, authority=authority)
    if status != "open" or turns_done == 0:
        audit.record("wrapup-skipped", profile=profile, day=day_str, reason=status)
        return "skipped"
    try:
        lock_fd = lock.acquire(state_dir / f"turn-{profile}.lock", wait_s=lock_wait_s)
    except lock.LockBusy:
        # A turn is still running; closing the day now would swallow its queue.
        audit.record("wrapup-skipped", profile=profile, day=day_str, reason="lock")
        return "skipped"
    turn_id = uuid.uuid4().hex
    try:
        if store.day_status(profile, day_str, authority=authority)[0] != "open":
            return "skipped"
        store.open_turn(turn_id, profile, [], now=day_str, authority="wrapup")  # owner DM only
        turn_dir = state_dir / f"turn-wrapup-{profile}-{day_str}"
        turn_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        settings_path = turn_dir / "settings.json"
        settings_path.write_text(
            json.dumps(orchestrator.settings_for("report"), ensure_ascii=False), encoding="utf-8"
        )
        env = orchestrator.child_env(turn_dir=str(turn_dir), socket_path=socket_path, turn_id=turn_id)
        missing_binary = False
        try:
            response = claude(
                turn_dir=turn_dir,
                prompt=WRAPUP_PROMPT + "\n" + audit_counts(state_dir, profile, day_str),
                session_id=orchestrator.session_id(profile, day_str, authority),
                first=False,
                authority="report",
                # The wrap-up resumes the task conversation: it keeps opus
                # even though its tool allowlist is the report one.
                model=orchestrator.CLAUDE_MODEL,
                settings_path=str(settings_path),
                env=env,
            )
            rc, stdout = response[:2]
            stderr = response[2] if len(response) > 2 else ""
        except Exception as exc:  # noqa: BLE001
            log_exc(logger, "wrapup turn", exc)
            missing_binary = isinstance(exc, FileNotFoundError)
            rc, stdout, stderr = 1, "", ""
        result, is_json = failure.parse_result(stdout)
        failed = rc != 0 or not is_json or result.get("is_error") is True
        info = store.turn_info(turn_id)
        posted = bool(info and info["summary_delivered"])
        if not failed and posted:
            store.close_day(profile, day_str, authority)
            audit.record("wrapup", profile=profile, day=day_str, turn_rc=rc)
            return "closed"
        # A failed or silent wrap-up does NOT close the day: the catch-up
        # timer will close it after midnight instead of losing the summary.
        details = failure.failure_fields(rc, result, stdout, stderr, is_json, missing_binary)
        audit.record("wrapup-failed", profile=profile, day=day_str, turn_rc=rc, posted=posted, **details)
        if notify_failure and not store.wrapup_notified(f"{profile}/{authority}", day_str):
            from tools.hh import hh_say

            message = f"Не удалось отправить итог профиля {profile} ({authority}) за {day_str}. Сессия остаётся открытой."
            if hh_say.run(["--owner-dm", message], stdin="", env=env) == 0:
                store.mark_wrapup_notified(f"{profile}/{authority}", day_str)
        return "failed"
    finally:
        store.close_turn(turn_id)
        shutil.rmtree(state_dir / f"turn-wrapup-{profile}-{day_str}", ignore_errors=True)
        lock.release(lock_fd)


def catch_up(store, today: str, *, claude, owner_id, state_dir, socket_path, audit) -> list[tuple[str, str, str, str]]:
    results = []
    for profile, authority, day in store.open_previous_days(today):
        result = close_profile(profile, store=store, claude=claude, owner_id=owner_id,
                               state_dir=state_dir, socket_path=socket_path, day=lambda: day,
                               audit=audit, notify_failure=True, authority=authority)
        results.append((profile, authority, day, result))
    return results


def main() -> int:
    import pathlib

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    from tools.hh import audit
    from tools.hh import store as store_mod
    from tools.hh.routing import load_routes

    state_dir = pathlib.Path.home() / ".local" / "state" / "hh"
    socket_path = state_dir / "runtime" / "hh-say.sock"
    routes = load_routes(Path(__file__).resolve().parent / "routes.toml")
    store = store_mod.Store(state_dir / "state.db")
    audit_writer = audit.Audit(state_dir)
    from tools.hh import orchestrator

    today = audit.msk_now().date().isoformat()
    claude = orchestrator.ClaudeCli()
    stale_results = catch_up(store, today, claude=claude, owner_id=orchestrator.OWNER_USER_ID,
                             state_dir=state_dir, socket_path=str(socket_path), audit=audit_writer)
    results = {}
    for profile, authority in ((p, a) for p in sorted(profiles_from_routes(routes)) for a in ("task",)):
        results[(profile, authority)] = close_profile(
            profile,
            authority=authority,
            store=store,
            claude=claude,
            owner_id=orchestrator.OWNER_USER_ID,
            state_dir=state_dir,
            socket_path=str(socket_path),
            day=lambda: audit.msk_now().date().isoformat(),
            audit=audit_writer,
        )
    logger.info("wrap-up done: %s", results)
    return 0 if all(result != "failed" for result in results.values()) and all(r[3] != "failed" for r in stale_results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
