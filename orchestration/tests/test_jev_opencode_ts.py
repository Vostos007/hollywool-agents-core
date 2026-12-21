"""Тесты OpenCode-плагина opencode_jev.ts (наряд jev-route-more-clis, п.1/п.4).

Статика: файл на месте, не длиннее 60 строк, несёт выключатель JEV_ROUTE,
вызов skill_route и строку подсказки. E2E: node (type-stripping) грузит
настоящий плагин, python3 на PATH подменён скриптом с контрактом CLI —
проверяем synthetic-часть с подсказкой, «только первое сообщение сессии»,
выключатель и реестр JEV_SKILL_DIRS (дом + каталог проекта).
"""
import functools
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TS = REPO / "orchestration" / "jev" / "opencode_jev.ts"

DRIVER = """import { pathToFileURL } from "url";
const mod = await import(pathToFileURL(process.argv[2]).href);
const hooks = await mod.default({ directory: process.argv[3] });
const parts1 = [{ type: "text", text: "сделай SEO-аудит категории пряжи на немецкой локали" }];
const parts1b = [{ type: "text", text: "второе сообщение той же сессии" }];
const parts2 = [{ type: "text", text: "первое сообщение второй сессии" }];
await hooks["chat.message"]({ sessionID: "s1" }, { message: { id: "m1" }, parts: parts1 });
await hooks["chat.message"]({ sessionID: "s1" }, { message: { id: "m1b" }, parts: parts1b });
await hooks["chat.message"]({ sessionID: "s2" }, { message: { id: "m2" }, parts: parts2 });
console.log("PROBE " + JSON.stringify({ parts1, parts1b, parts2 }));
"""

FAKE_PY = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_ARGS"
cat >> "$FAKE_STDIN"
printenv JEV_SKILL_DIRS >> "$FAKE_ENV"
printf '%s\\n' "$FAKE_JSON"
exit 0
"""

ROUTE_TOP = '{"top": [["seo-audit", 0.61], ["flatsome-designer", 0.20], ["tdd", 0.08]], "degraded": false, "reason": ""}'


def test_file_static_contract():
    text = TS.read_text(encoding="utf-8")
    assert len(text.splitlines()) <= 60, "плагин длиннее 60 строк"
    for needle in ("JEV_ROUTE", "skill_route", "Jev подсказывает скиллы"):
        assert needle in text, needle


@functools.lru_cache(maxsize=1)
def _node_runs_ts() -> bool:
    node = shutil.which("node")
    if node is None:
        return False
    probe = Path(os.environ.get("TMPDIR", "/tmp")) / "jev-oc-ts-capability.ts"
    probe.write_text("export const x: number = 1\n", encoding="utf-8")
    script = f"import({json.dumps(str(probe))}).then(() => 0, () => process.exit(4))"
    try:
        done = subprocess.run([node, "--input-type=module", "-e", script],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


pytestmark = pytest.mark.skipif(not _node_runs_ts(), reason="node с type-stripping недоступен")


def _run_driver(tmp_path: Path, *, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    node = shutil.which("node")
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir(exist_ok=True)
    fake_python = fake_bin / "python3"
    fake_python.write_text(FAKE_PY, encoding="utf-8")
    fake_python.chmod(fake_python.stat().st_mode | stat.S_IEXEC)
    driver = tmp_path / "driver.mjs"
    driver.write_text(DRIVER, encoding="utf-8")
    project = tmp_path / "proj"
    project.mkdir()
    env = {k: v for k, v in os.environ.items()
           if k not in ("JEV_ROUTE", "JEV_BACKEND", "AGENTS_HOME", "OPENROUTER_API_KEY")}
    env.update({"PATH": f"{fake_bin}{os.pathsep}{env.get('PATH', '')}",
                "HOME": str(tmp_path),
                "FAKE_ARGS": str(tmp_path / "py_args.txt"),
                "FAKE_STDIN": str(tmp_path / "py_stdin.txt"),
                "FAKE_ENV": str(tmp_path / "py_env.txt"),
                "FAKE_JSON": ROUTE_TOP})
    env.update(env_extra or {})
    return subprocess.run([node, str(driver), str(TS), str(project)],
                          capture_output=True, text=True, env=env, timeout=120)


def _probe(done: subprocess.CompletedProcess) -> list:
    lines = [ln for ln in done.stdout.splitlines() if ln.startswith("PROBE ")]
    assert lines, f"нет строки PROBE; stdout={done.stdout!r} stderr={done.stderr!r}"
    return json.loads(lines[-1][len("PROBE "):])


def test_first_message_gets_synthetic_hint_part(tmp_path):
    """(+) топ непуст: к сообщению дописана synthetic-часть с «Jev подсказывает
    скиллы»; python3 зван 2 раза на 3 события (s1 повторно — мимо)."""
    done = _run_driver(tmp_path)
    assert done.returncode == 0, done.stderr
    verdict = _probe(done)
    parts, parts1b, parts2 = verdict["parts1"], verdict["parts1b"], verdict["parts2"]
    assert len(parts) == 2 and parts[1]["type"] == "text" and parts[1]["synthetic"] is True
    assert parts[1]["text"].startswith("Jev подсказывает скиллы: seo-audit")
    assert parts[1]["sessionID"] == "s1" and parts[1]["messageID"] == "m1"
    assert len(parts1b) == 1, "второе сообщение сессии не маршрутизируется"
    assert len(parts2) == 2 and parts2[1]["sessionID"] == "s2", "новая сессия — свой первый ход"
    argv = (tmp_path / "py_args.txt").read_text(encoding="utf-8")
    assert argv.count("orchestration.jev.skill_route") == 2 and "--keyed" in argv
    stdin = (tmp_path / "py_stdin.txt").read_text(encoding="utf-8")
    assert "SEO-аудит" in stdin and "первое сообщение второй сессии" in stdin, \
        "текст задачи идёт на stdin CLI каждый первый ход"
    assert "второе сообщение той же сессии" not in stdin, "повторный ход сессии не маршрутизируется"
    skill_dirs = (tmp_path / "py_env.txt").read_text(encoding="utf-8").strip().splitlines()
    assert skill_dirs and skill_dirs[0].split(":") == [
        f"{tmp_path}/.claude/skills", f"{tmp_path}/proj/.claude/skills"]


def test_route_off_skips_python_entirely(tmp_path):
    """(-) JEV_ROUTE=off: подложный python3 не вызван ни разу, части не добавлены."""
    done = _run_driver(tmp_path, env_extra={"JEV_ROUTE": "off"})
    assert done.returncode == 0, done.stderr
    verdict = _probe(done)
    assert len(verdict["parts1"]) == 1 and len(verdict["parts2"]) == 1
    assert not (tmp_path / "py_args.txt").exists(), "python3 не должен зваться"
