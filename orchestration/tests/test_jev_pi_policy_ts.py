"""pi_jev.ts: политика полосы (GUARD_POLICY.json) до выключателя JEV_PI=off.

Наряд l138-pi-guard-policy: deny-правила наряда должны блокировать команды
в pi даже при JEV_PI=off — локальный запуск полосы ставит его всегда, и раньше
советник с политикой гасился целиком. E2E как в test_jev_pi_ts.py: настоящий
orchestration/jev/pi_jev.ts под node, python3 на PATH подменён скриптом,
который отвечает раздельно на `--policy-only` (политика), советника и сторож
полосы no_hidden_agents.py.

Fail-open решён по п.4 наряда: python не ответил — явные мутации блокируются
(fail-closed), рутина проходит с видимой строкой в stderr.

Мутационный гейт (G3 наряда): поставь `if (jevOff()) return undefined` ДО
блока политики в pi_jev.ts — эти тесты обязаны покраснеть.
"""
import functools
import hashlib
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TS = REPO / "orchestration" / "jev" / "pi_jev.ts"

# Драйвер bash-события pi (та же форма, что в test_jev_pi_ts.py).
DRIVER = """import { createRequire } from "module";
import { pathToFileURL } from "url";
globalThis.require = createRequire(import.meta.url);
const mod = await import(pathToFileURL(process.argv[2]).href);
const handlers = [];
mod.default({ on: (_name, fn) => handlers.push(fn) });
const toolName = process.argv[4] || "bash";
const input = toolName === "write" || toolName === "edit"
  ? { path: process.argv[5] } : { command: process.argv[3] };
const event = { toolName, input };
const verdict = handlers[0](event);
console.log("PROBE " + JSON.stringify(verdict === undefined ? null : verdict));
"""

# Подложный python3: каждый вызов пишется в FAKE_ARGS; --policy-only отвечает
# FAKE_POLICY_JSON (или падает с FAKE_POLICY_RC), советник — FAKE_GUARD_JSON,
# сторож полосы — FAKE_HARD_RC/FAKE_HARD_ERR.
FAKE_PY = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_ARGS"
cat > "$FAKE_STDIN"
policy=0
for arg in "$@"; do
  [ "$arg" = "--policy-only" ] && policy=1
done
for arg in "$@"; do
  case "$arg" in
    *no_hidden_agents.py)
      printf '%s\\n' "$FAKE_HARD_ERR" >&2
      exit "${FAKE_HARD_RC:-0}"
      ;;
    orchestration.jev.guard)
      if [ "$policy" = "1" ]; then
        if [ -n "${FAKE_POLICY_RC:-}" ]; then
          printf '%s\\n' "${FAKE_POLICY_ERR:-python3: политика упала}" >&2
          exit "$FAKE_POLICY_RC"
        fi
        printf '%s\\n' "$FAKE_POLICY_JSON"
        exit 0
      fi
      printf '%s\\n' "$FAKE_GUARD_JSON"
      exit 0
      ;;
  esac
done
printf '%s\\n' 'неожиданный вызов подложного python3' >&2
exit 9
"""

POLICY_BLOCK = ('{"noul": 1.0, "block": true, '
                '"reason": "политика полосы: запрещено (gh pr merge)", "degraded": false}')
POLICY_PASS = ('{"noul": 0.0, "block": false, '
               '"reason": "политика полосы: разрешено", "degraded": false}')


@functools.lru_cache(maxsize=1)
def _node_runs_ts() -> bool:
    """Node есть и снимает типы с .ts (как в test_jev_pi_ts.py)."""
    node = shutil.which("node")
    if node is None:
        return False
    probe_dir = Path(os.environ.get("TMPDIR", "/tmp")) / "jev-pi-policy-capability"
    probe_dir.mkdir(parents=True, exist_ok=True)
    ts_file = probe_dir / "capability.ts"
    ts_file.write_text("export const x: number = 1\n", encoding="utf-8")
    script = f"import({json.dumps(str(ts_file))}).then(() => 0, () => process.exit(4))"
    try:
        done = subprocess.run([node, "--input-type=module", "-e", script],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _write_policy(lane: Path, policy: dict) -> None:
    """Политика + отпечаток lane up: после l139 сторож верит только паре файлов."""
    artifacts = lane / ".agent" / "artifacts"
    artifacts.mkdir(parents=True)
    raw = json.dumps(policy, ensure_ascii=False)
    (artifacts / "GUARD_POLICY.json").write_text(raw, encoding="utf-8")
    (artifacts / "GUARD_POLICY.sha256").write_text(
        hashlib.sha256(raw.encode("utf-8")).hexdigest() + "\n", encoding="utf-8")


def _run_driver(tmp_path, command, *, policy_json=POLICY_PASS, env_extra=None,
                lane: Path | None = None, tool_name="bash", target=None):
    """Один bash-evt в дереве «полосы» tmp_path/lane; подложный python3 на PATH."""
    node = shutil.which("node")
    assert node, "node обязан существовать (pytestmark отсекает обратное)"
    lane = lane or (tmp_path / "lane")
    lane.mkdir(exist_ok=True)
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir(exist_ok=True)
    fake_python = fake_bin / "python3"
    fake_python.write_text(FAKE_PY, encoding="utf-8")
    fake_python.chmod(fake_python.stat().st_mode | stat.S_IEXEC)
    driver = tmp_path / "driver.mjs"
    driver.write_text(DRIVER, encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if k not in ("JEV_PI", "JEV_ROUTE", "JEV_BACKEND", "AGENTS_HOME",
                        "OPENROUTER_API_KEY")}
    env.update({
        "PATH": f"{fake_bin}{os.pathsep}{env.get('PATH', '')}",
        "FAKE_ARGS": str(tmp_path / "py_args.txt"),
        "FAKE_STDIN": str(tmp_path / "py_stdin.txt"),
        "FAKE_POLICY_JSON": policy_json,
        "FAKE_GUARD_JSON": '{"block": false, "reason": "noul=0.1 < 0.8"}',
        "FAKE_HARD_RC": "0",
        "FAKE_HARD_ERR": "",
    })
    env.update(env_extra or {})
    return subprocess.run([node, str(driver), str(TS), command, tool_name, target or ""],
                          cwd=lane, capture_output=True, text=True, env=env,
                          timeout=120)


def _verdict(done):
    lines = [ln for ln in done.stdout.splitlines() if ln.startswith("PROBE ")]
    assert lines, f"нет строки PROBE; stdout={done.stdout!r} stderr={done.stderr!r}"
    return json.loads(lines[-1][len("PROBE "):])


pytestmark = pytest.mark.skipif(
    not _node_runs_ts(), reason="node с type-stripping недоступен")


def test_lane_deny_blocks_even_when_jev_off(tmp_path):
    """(+) deny GUARD_POLICY.json — запрет, не совет, ДО выключателя: при
    JEV_PI=off `gh pr merge … --admin` всё равно block=true.
    Мутация «if (jevOff()) return undefined до блока политики» красит тест."""
    done = _run_driver(tmp_path, "gh pr merge 1 --squash --admin",
                       policy_json=POLICY_BLOCK, env_extra={"JEV_PI": "off"})
    assert done.returncode == 0, done.stderr
    verdict = _verdict(done)
    assert verdict is not None and verdict["block"] is True
    assert "Политика полосы" in verdict["reason"]
    argv = (tmp_path / "py_args.txt").read_text(encoding="utf-8")
    assert "--policy-only" in argv, "политика зовётся флагом --policy-only"


@pytest.mark.parametrize("command", [
    "git push origin feat/x --force", "gh  pr merge 1",
    "git push origin +main", "git worktree  prune", "rm -fr /x",
    "sudo systemctl status x", "/usr/bin/ssh prod-host.example true",
])
def test_unverifiable_policy_blocks_explicit_mutation(tmp_path, command):
    """(+) п.4 наряда: python не ответил (rc 3) — команда из явно мутирующего
    списка блокируется без политики (fail-closed)."""
    done = _run_driver(tmp_path, command,
                       env_extra={"JEV_PI": "off", "FAKE_POLICY_RC": "3"})
    assert done.returncode == 0, done.stderr
    verdict = _verdict(done)
    assert verdict is not None and verdict["block"] is True
    assert "не проверена" in verdict["reason"]


@pytest.mark.parametrize("command", ["ls -la", "git status", "git diff", "python3 -m pytest"])
def test_unverifiable_policy_lets_routine_pass_with_stderr_line(tmp_path, command):
    """(+) п.4 наряда: python не ответил — рутина проходит, но пропуск виден
    строкой `[pi-jev] политика не проверена (python rc …)` в stderr."""
    done = _run_driver(tmp_path, command,
                       env_extra={"JEV_PI": "off", "FAKE_POLICY_RC": "3"})
    assert done.returncode == 0, done.stderr
    assert _verdict(done) is None
    assert "[pi-jev] политика не проверена (python rc 3)" in done.stderr


def test_policy_pass_with_jev_off_calls_no_advisor(tmp_path):
    """(+) политика разрешила при JEV_PI=off: вердикт null, советник не зовётся —
    guard-подпроцесс ровно один, с --policy-only."""
    done = _run_driver(tmp_path, "git status", policy_json=POLICY_PASS,
                       env_extra={"JEV_PI": "off"})
    assert done.returncode == 0, done.stderr
    assert _verdict(done) is None
    argv = (tmp_path / "py_args.txt").read_text(encoding="utf-8")
    guard_lines = [l for l in argv.splitlines() if "orchestration.jev.guard" in l]
    assert len(guard_lines) == 1 and "--policy-only" in guard_lines[0]


# ---- Наряд l139-pi-guard-holes: 4 дыры сторожа после l138 -------------------

@pytest.mark.parametrize("tool_name", ["write", "edit"])
def test_pi_file_events_cannot_change_lane_policy(tmp_path, tool_name):
    target = ".agent/./artifacts/GUARD_POLICY.json"
    done = _run_driver(tmp_path, "", tool_name=tool_name, target=target)
    assert done.returncode == 0, done.stderr
    verdict = _verdict(done)
    assert verdict is not None and verdict["block"] is True
    assert "запись или правка" in verdict["reason"]


def test_leading_dash_command_reaches_policy_as_value(tmp_path):
    """(-) п.1 наряда l139: команда, начинающаяся с «-», обязана дойти до guard.py
    как ЗНАЧЕНИЕ `--command=<cmd>`: настоящему argparse форма `--command -rf`
    отвечала «expected one argument», проверки политики не было — deny наряда
    не срабатывал и `-rf` проходил без вердикта.
    Мутационный гейт: верни в pi_jev.ts раздельные `--command`, cmd — тест красный."""
    done = _run_driver(tmp_path, "-rf", policy_json=POLICY_BLOCK,
                       env_extra={"JEV_PI": "off"})
    assert done.returncode == 0, done.stderr
    verdict = _verdict(done)
    assert verdict is not None and verdict["block"] is True
    assert "запрещено" in verdict["reason"], done.stderr
    argv = (tmp_path / "py_args.txt").read_text(encoding="utf-8")
    assert "--command=-rf" in argv, "команда обязана идти значением --command=<cmd>"


def test_broken_policy_is_invalid_and_blocks_in_pi(tmp_path):
    """(-) п.3 наряда l139: политика в дереве не JSON — --policy-only отвечает
    вердиктом invalid, pi_jev.ts направляет его в блок. До правки вердикт был
    «политика полосы молчит» и `ls -la` проходила — тест красный."""
    invalid = ('{"noul": 1.0, "block": false, "invalid": true, '
               '"reason": "политика недействительна", "degraded": false}')
    done = _run_driver(tmp_path, "ls -la", policy_json=invalid,
                       env_extra={"JEV_PI": "off"})
    assert done.returncode == 0, done.stderr
    verdict = _verdict(done)
    assert verdict is not None and verdict["block"] is True
    assert "недействительна" in verdict["reason"], done.stderr


@pytest.mark.parametrize("failure", [
    {"FAKE_POLICY_RC": "3"},
    {"FAKE_POLICY_JSON": ""},
    {"FAKE_POLICY_JSON": '{"block":false}'},
    {"FAKE_POLICY_JSON": '{"block":false,"degraded":true}'},
])
def test_policy_present_but_unverified_blocks_routine_too(tmp_path, failure):
    """(-) п.2 наряда l139: GUARD_POLICY.json в дереве есть, python не ответил —
    блокируется ВСЁ, а не только явно мутирующее: `ls -la` не выполняется.
    До правки рутина проходила мимо неполного MUTATING_RE — тест красный."""
    lane = tmp_path / "lane"
    _write_policy(lane, {"allow": [], "deny": ["никогда не встретится"]})
    done = _run_driver(tmp_path, "ls -la", lane=lane,
                       env_extra={"JEV_PI": "off", **failure})
    assert done.returncode == 0, done.stderr
    verdict = _verdict(done)
    assert verdict is not None and verdict["block"] is True
    assert "не проверена" in verdict["reason"]


@pytest.mark.parametrize("command", [
    "mkdir -p out", "touch f.txt",
    "gh api repos/r/pulls/1/merge -X PUT",
    "ssh 192.0.2.10 true", "git push origin main",
])
def test_no_policy_fallback_blocks_non_read_only(tmp_path, command):
    """(-) п.5 наряда l139: политики в дереве нет, python не ответил — запасной
    путь: всё вне белого списка только на чтение блокируется (fail-closed,
    «любое неизвестное = блок»). До правки mkdir/touch/gh api merge/ssh по IP
    проходили мимо неполного MUTATING_RE — тест красный."""
    done = _run_driver(tmp_path, command,
                       env_extra={"JEV_PI": "off", "FAKE_POLICY_RC": "3"})
    assert done.returncode == 0, done.stderr
    verdict = _verdict(done)
    assert verdict is not None and verdict["block"] is True
    assert "не проверена" in verdict["reason"]


@pytest.mark.parametrize("command", [
    "git status --porcelain", "git log -5", "git diff HEAD", "git show abc",
    "git fetch origin", "git rev-parse HEAD", "ls -la", "cat README.md",
    "rg pattern file.py", "sed -n 1,20p file.py", "python3 -m pytest -q",
    "pytest -q", "node --check script.js",
])
def test_no_policy_fallback_keeps_read_only_working(tmp_path, command):
    """(+) п.5 наряда l139: чтение без политики проходит и видно строкой в stderr."""
    done = _run_driver(tmp_path, command,
                       env_extra={"JEV_PI": "off", "FAKE_POLICY_RC": "3"})
    assert done.returncode == 0, done.stderr
    assert _verdict(done) is None
    assert "[pi-jev] политика не проверена" in done.stderr


@pytest.mark.parametrize("command", [
    "sed -n -i s/a/b/ victim", 'sed -n "w victim" source',
    "git diff --output=out.patch", "rg --pre ./payload pattern file",
    'sed -n "1w victim" source', "git show --output=out", "git log --output=out",
])
@pytest.mark.parametrize("policy_reply", [{"FAKE_POLICY_RC": "3"}, {
    "FAKE_POLICY_JSON": '{"block":false,"policy_present":false}',
}])
def test_fallback_rejects_writing_options(tmp_path, command, policy_reply):
    done = _run_driver(tmp_path, command, env_extra={"JEV_PI": "off", **policy_reply})
    assert done.returncode == 0, done.stderr
    assert _verdict(done) is not None and _verdict(done)["block"] is True
