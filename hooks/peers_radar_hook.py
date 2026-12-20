#!/usr/bin/env python3
"""Optional PreInvocation / UserPromptSubmit hook: compact peer orchestrator radar.

Rules (ECC + astra-pi review 09.12.2026):
- Strictly read-only, zero untrusted free text (no title / lastAssistantMessage / board task).
- Exits immediately (no-op) inside hw-run workers or bwrap sandboxes.
- 30s per-repo cache + per-session last-emitted hash:
  - No peers/jobs/claims/other projects -> 0 added tokens (and resets last hash).
  - Unchanged since last emission -> 0 added tokens (preserves Prompt Cache).
- Total UTF-8 payload capped <= 700 bytes; AGY always receives valid JSON (`{}` on no-op).
- Snapshot build failure (including an unexpected Orca reply shape) never escapes the
  hook: AGY gets `{}`, Claude/Codex get empty output (review PR #796).
- Place card first: [Ты] <shell> | <repo> | <branch> | claims; live hw-board sessions of
  other repos follow under [Другие проекты] (incident 10.12: a Shopware kits query was
  started by a hollywool-agents orchestrator that structurally did not see the kits
  sessions). Self is excluded by the payload session key when ORCA_SESSION_ID is empty.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools/hw-peers"))

try:
    import hw_peers  # noqa: E402
except Exception:  # сломанная установка (нет tools/hw-peers рядом с хуком): радар молчит
    hw_peers = None  # noqa: E402

CACHE_TTL_S = 30.0
CACHE_DIR = pathlib.Path(os.environ.get("XDG_CACHE_HOME") or (pathlib.Path.home() / ".cache")) / "hw-peers"
# Локальная копия hw_peers.MAX_RADAR_BYTES: дефолт аргумента вычисляется на импорте,
# а при сломанной установке (hw_peers is None) ссылаться на модуль нельзя.
RADAR_MAX_BYTES = 700


def _is_worker_or_sandbox(env: dict[str, str]) -> bool:
    return bool(env.get("HW_RUN_JOB_ID") or env.get("HW_RUN_CONFINEMENT") or env.get("HW_PEERS_RADAR_OFF"))


def _session_key(data: dict, env: dict[str, str]) -> tuple[str, bool]:
    """Return (hw-board session key, is_agy); the key is the one session_hook registers."""
    is_agy = "hookEventName" in data or bool(env.get("ANTIGRAVITY_CONVERSATION_ID"))
    skey = hw_peers.board_session_key(data, env)
    return skey, is_agy or skey.startswith("agy:")


def _extract_cwd(data: dict) -> str:
    cwd = data.get("cwd")
    if isinstance(cwd, str) and cwd:
        return cwd
    wpaths = data.get("workspacePaths")
    if isinstance(wpaths, list) and wpaths and isinstance(wpaths[0], str) and wpaths[0]:
        return wpaths[0]
    return os.getcwd()


def _cache_path(kind: str, key: str) -> pathlib.Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return CACHE_DIR / f"{kind}-{digest}.json"


def _read_json(path: pathlib.Path) -> dict:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
            return {}
        val = json.loads(path.read_text(encoding="utf-8"))
        return val if isinstance(val, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: pathlib.Path, obj: dict) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(path)
    except OSError:
        pass


def _get_radar_text(cwd: str, self_orca_id: str, self_session_key: str = "", *, is_agy: bool = False) -> str:
    common = hw_peers._git_common_dir(cwd)
    cache_key = f"{common or cwd}|{self_orca_id}|{self_session_key}|{is_agy}"
    cpath = _cache_path("snap", cache_key)
    now = time.time()
    cached = _read_json(cpath)
    if cached and isinstance(cached.get("ts"), (int, float)) and 0 <= now - cached["ts"] <= CACHE_TTL_S:
        return str(cached.get("text") or "")

    snap = hw_peers.collect_snapshot(
        cwd,
        self_orca_id=self_orca_id,
        self_session_key=self_session_key,
        include_done_s=0,
        orca_timeout_s=1.2,
    )
    budget = hw_peers.MAX_RADAR_BYTES
    text = ""
    while budget > 0:
        text = hw_peers.format_radar(snap, max_bytes=budget)
        wrapped = json.dumps({"systemMessage": text} if is_agy else
                             {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                     "additionalContext": text}}, ensure_ascii=False)
        excess = len(wrapped.encode("utf-8")) + 1 - hw_peers.MAX_RADAR_BYTES
        if excess <= 0 or not text:
            break
        budget -= max(excess, 1)
    _write_json(cpath, {"ts": now, "text": text})
    return text


def _serialize_payload(text: str, *, is_agy: bool, max_bytes: int = RADAR_MAX_BYTES) -> str:
    def wrap(t: str) -> str:
        if is_agy:
            return json.dumps({"systemMessage": t}, ensure_ascii=False)
        return json.dumps(
            {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": t}},
            ensure_ascii=False,
        )

    lines = text.splitlines()
    while lines:
        payload = wrap("\n".join(lines))
        if len(payload.encode("utf-8")) + 1 <= max_bytes:
            return payload
        removable = next((i for i in range(len(lines) - 1, -1, -1)
                          if lines[i].startswith(("- msg:", "- новый запрос"))), None)
        if removable is None:
            removable = next((i for i in range(len(lines) - 1, -1, -1)
                              if lines[i].startswith("- ") and not lines[i].startswith("- claims:")), None)
        if removable is None:
            removable = next((i for i in range(len(lines) - 1, -1, -1)
                              if lines[i].startswith(("+", "- claims:", "[Peers in"))), None)
        lines.pop(removable if removable is not None else -1)
    return "{}" if is_agy else ""


def main(argv: list[str] | None = None) -> int:
    cli_args = sys.argv[1:] if argv is None else argv
    env = dict(os.environ)
    is_agy = ("--agy" in cli_args) or bool(env.get("ANTIGRAVITY_CONVERSATION_ID"))
    raw = ""  # при OSError чтения ниже raw всё равно определена (ревью #796, заметка)
    try:
        raw = sys.stdin.read(65537)
        if len(raw) > 65536 or len(raw.encode("utf-8")) > 65536:
            if is_agy or '"conversationId"' in raw or '"hookEventName"' in raw:
                print("{}")
            return 0
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}

    if hw_peers is None:
        # Нет tools/hw-peers рядом с хуком (мини-чекаут/битая установка): сессию
        # не валятся, радар просто молчит (контракт test_hooks_contract).
        if is_agy:
            print("{}")
        return 0

    # AGY-форма может определиться и позже (payload), но при сбое до этого места
    # всё равно нужен валидный JSON — берем запасной признак из сырой строки.
    agish = is_agy or '"conversationId"' in raw or '"hookEventName"' in raw
    try:
        skey, detected_agy = _session_key(data, env)
        is_agy = is_agy or detected_agy
        if _is_worker_or_sandbox(env) or not skey:
            if is_agy:
                print("{}")
            return 0

        cwd = _extract_cwd(data)
        self_orca = hw_peers._self_orca_id(env)
        text = _get_radar_text(cwd, self_orca, skey, is_agy=is_agy)

        state_path = _cache_path("seen", skey)
        prev = _read_json(state_path)
        prev_hash = str(prev.get("hash") or "")

        if not text:
            # Reset marker on empty peer set so returning peers are shown again.
            if prev_hash:
                _write_json(state_path, {"hash": ""})
            if is_agy:
                print("{}")
            return 0

        cur_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        if cur_hash == prev_hash:
            if is_agy:
                print("{}")
            return 0

        _write_json(state_path, {"hash": cur_hash})

        payload = _serialize_payload(text, is_agy=is_agy, max_bytes=hw_peers.MAX_RADAR_BYTES)
        if payload:
            print(payload)
    except Exception:
        # Сбой сборки снимка (включая неожиданную форму ответа Orca) не должен
        # валить хук и оставлять AGY без JSON (ревью PR #796, п.7): AGY получает
        # `{}`, Claude/Codex — пустой вывод.
        if agish:
            print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
