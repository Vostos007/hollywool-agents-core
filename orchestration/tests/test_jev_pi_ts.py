"""E2E pi_jev.ts: обработчик через node с подложным python3 (наряд jev-astra-fixes, п.1).

Сквозная проба события write в RESULT.md: node (type-stripping) грузит настоящий
orchestration/jev/pi_jev.ts, python3 на PATH подменён скриптом, который честно
эмулирует контракт self_check: с --json печатает JSON, без --json — таблицу.
Поэтому мутация «вернуть вызов без --json» красит эти тесты тем же путём, каким
ломалась живая самопроверка (review Astra A: JSON.parse таблицы — всегда пропуск).
Репозиторий пробы — временный git с origin/main, живой сети нет.
"""
import functools
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TS = REPO / "orchestration" / "jev" / "pi_jev.ts"

# Драйвер: глобальный require (внутри TS-модуля require() зовут из ESM-скопа),
# регистрация обработчика, одно событие write в RESULT.md, вердикт строкой PROBE.
DRIVER = """import { createRequire } from "module";
import { pathToFileURL } from "url";
globalThis.require = createRequire(import.meta.url);
const mod = await import(pathToFileURL(process.argv[2]).href);
const handlers = [];
mod.default({ on: (_name, fn) => handlers.push(fn) });
const event = { toolName: "write", input: { path: process.argv[3], content: "" } };
const verdict = handlers[0](event);
console.log("PROBE " + JSON.stringify(verdict === undefined ? null : verdict));
"""

# Наряд jev-skill-route: драйвер маршрута — handlers[1] (before_agent_start),
# событие {prompt, systemPrompt}, вердикт строкой PROBE.
DRIVER_ROUTE = """import { createRequire } from "module";
import { pathToFileURL } from "url";
globalThis.require = createRequire(import.meta.url);
const mod = await import(pathToFileURL(process.argv[2]).href);
const handlers = [];
mod.default({ on: (_name, fn) => handlers.push(fn) });
const event = { prompt: "добавь тест на расчёт маржи", systemPrompt: "базовый промпт",
  systemPromptOptions: { skills: ["tdd", "cursor-tdd", "pytest", "unlazy", "unrelated"].map(name => ({name})) } };
const verdict = handlers[1](event);
console.log("PROBE " + JSON.stringify(verdict === undefined ? null : verdict));
console.log("SKILLS " + JSON.stringify(event.systemPromptOptions.skills.map(skill => skill.name)));
"""

# Наряд unit1_common_guard: драйвер bash-события pi (реальная форма события —
# toolName/input). Обязательный сторож полосы идёт до советника Jev.
DRIVER_BASH = """import { createRequire } from "module";
import { pathToFileURL } from "url";
globalThis.require = createRequire(import.meta.url);
const mod = await import(pathToFileURL(process.argv[2]).href);
const handlers = [];
mod.default({ on: (_name, fn) => handlers.push(fn) });
const event = { toolName: "bash", input: { command: process.argv[3] } };
const verdict = handlers[0](event);
console.log("PROBE " + JSON.stringify(verdict === undefined ? null : verdict));
"""

# Подложный python3: argv в файл, по --json — JSON из $FAKE_JSON, иначе таблица.
# Наряд unit1_common_guard: вызов обязательного сторожа полосы (argv несёт
# no_hidden_agents.py) отвечает rc из $FAKE_HARD_RC и текстом $FAKE_HARD_ERR.
# Наряд l138-pi-guard-policy: guard с --policy-only (политика полосы) отвечает
# FAKE_POLICY_JSON, советник (без флага) — FAKE_GUARD_JSON; умолчание политики —
# block=false, чтобы старые тесты советника не ловили его вердиктом.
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
        printf '%s\\n' "$FAKE_POLICY_JSON"
        exit 0
      fi
      printf '%s\\n' "$FAKE_GUARD_JSON"
      exit 0
      ;;
  esac
done
for arg in "$@"; do
  if [ "$arg" = "--json" ]; then
    printf '%s\\n' "$FAKE_JSON"
    exit 0
  fi
done
printf '%s\\n' "$FAKE_TABLE"
exit 0
"""

JSON_OK_FALSE = '[{"n": 1, "score": 3, "ok": false, "degraded": false}]'
TABLE = "критерий\tбалл\tok\n1\t3.0\tниже порога\nself-check: 1 из 1 ниже порога"


@functools.lru_cache(maxsize=1)
def _node_runs_ts() -> bool:
    """Node есть и снимает типы с .ts (>= 22.18 / 23.6 из коробки)."""
    node = shutil.which("node")
    if node is None:
        return False
    probe_dir = Path(os.environ.get("TMPDIR", "/tmp")) / "jev-pi-ts-capability"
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


def _probe_repo(tmp_path: Path) -> Path:
    """Git-репозиторий с origin/main: закоммиченный наряд, правка и новый файл сверх."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> None:
        done = subprocess.run(("git", *args), cwd=repo, capture_output=True, text=True)
        assert done.returncode == 0, f"git {args}: {done.stderr}"

    git("init", "-q")
    git("config", "user.email", "probe@local")
    git("config", "user.name", "probe")
    (repo / "НАРЯД.md").write_text(
        "# Наряд\n\n## Objective\n\n1. Критерий.\n", encoding="utf-8")
    git("add", "НАРЯД.md")
    git("commit", "-qm", "init")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    # Снимок сдачи: незакоммиченная правка + новый untracked-файл.
    (repo / "НАРЯД.md").write_text(
        "# Наряд\n\n## Objective\n\n1. Критерий.\n2. Второй.\n", encoding="utf-8")
    (repo / "new.py").write_text("print('новый файл')\n", encoding="utf-8")
    return repo


def _repo_with_advanced_main(tmp_path: Path) -> Path:
    """Репозиторий, где main ушёл вперёд чужим коммитом, а ветка несёт свою работу.

    A (база, = origin/main) -> ветка feature: коммит B «наша работа»;
    отдельная ветка вперёд: коммит C с чужой файл, origin/main переставлен на C.
    Сверху — незакоммиченная правка и untracked, как в _probe_repo.
    """
    repo = _probe_repo(tmp_path)

    def git(*args: str) -> None:
        done = subprocess.run(("git", *args), cwd=repo, capture_output=True, text=True)
        assert done.returncode == 0, f"git {args}: {done.stderr}"

    git("checkout", "-q", "--detach", "origin/main")
    (repo / "ours.py").write_text("print('наша работа')\n", encoding="utf-8")
    git("add", "ours.py")
    git("commit", "-qm", "наша работа")
    git("branch", "feature")
    base = subprocess.run(("git", "rev-parse", "origin/main"), cwd=repo,
                          capture_output=True, text=True).stdout.strip()
    git("checkout", "-q", "--detach", base)
    (repo / "чужой.py").write_text("print('чужой коммит main')\n", encoding="utf-8")
    git("add", "чужой.py")
    git("commit", "-qm", "чужой коммит main")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("checkout", "-q", "feature")
    return repo


def _run_probe(tmp_path: Path, *, repo: Path | None = None, jev_json: str = JSON_OK_FALSE,
               jev_table: str = TABLE, clean: bool = False) -> subprocess.CompletedProcess:
    repo = repo or _probe_repo(tmp_path)
    return _run_driver(tmp_path, DRIVER, [str(TS), str(repo / "RESULT.md")],
                       repo=repo, jev_json=jev_json, jev_table=jev_table, clean=clean)


def _run_driver(tmp_path: Path, driver_text: str, driver_args: list, *,
                repo: Path | None = None, jev_json: str = JSON_OK_FALSE,
                jev_table: str = TABLE, clean: bool = False,
                env_extra: dict | None = None) -> subprocess.CompletedProcess:
    """Общий прогон драйвера: подложный python3 на PATH, env из окружения минус JEV-переменные."""
    node = shutil.which("node")
    repo = repo or _probe_repo(tmp_path)
    if clean:  # дифф пуст: снять правки и untracked
        subprocess.run(("git", "checkout", "--", "."), cwd=repo,
                       capture_output=True, text=True, check=True)
        (repo / "new.py").unlink()
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir(exist_ok=True)
    fake_python = fake_bin / "python3"
    fake_python.write_text(FAKE_PY, encoding="utf-8")
    fake_python.chmod(fake_python.stat().st_mode | stat.S_IEXEC)
    driver = tmp_path / "driver.mjs"
    driver.write_text(driver_text, encoding="utf-8")
    args_file, stdin_file = tmp_path / "py_args.txt", tmp_path / "py_stdin.txt"
    env = {k: v for k, v in os.environ.items()
           if k not in ("JEV_PI", "JEV_ROUTE", "JEV_BACKEND", "AGENTS_HOME", "OPENROUTER_API_KEY")}
    env.update({
        "PATH": f"{fake_bin}{os.pathsep}{env.get('PATH', '')}",
        "FAKE_ARGS": str(args_file), "FAKE_STDIN": str(stdin_file),
        "FAKE_JSON": jev_json, "FAKE_TABLE": jev_table,
        "FAKE_HARD_RC": "0", "FAKE_HARD_ERR": "",
        "FAKE_GUARD_JSON": '{"block": false, "reason": "noul=0.1 < 0.8"}',
        "FAKE_POLICY_JSON": '{"noul": 0.0, "block": false, "reason": "политика полосы молчит", "degraded": false}',
    })
    env.update(env_extra or {})
    return subprocess.run(
        [node, str(driver), *driver_args],
        cwd=repo, capture_output=True, text=True, env=env, timeout=120)


def _verdict(done: subprocess.CompletedProcess) -> dict | None:
    lines = [ln for ln in done.stdout.splitlines() if ln.startswith("PROBE ")]
    assert lines, f"нет строки PROBE; stdout={done.stdout!r} stderr={done.stderr!r}"
    return json.loads(lines[-1][len("PROBE "):])


pytestmark = pytest.mark.skipif(
    not _node_runs_ts(), reason="node с type-stripping недоступен")


def test_low_score_advises_but_does_not_block_the_write(tmp_path):
    """(+) ok=false по --json (наряд jev-advisor, п.2): запись НЕ заблокирована,
    номер критерия, балл и порог видны в stderr и в JEV_ADVICE.log; в argv
    подложного python3 есть --json и абсолютный путь наряда; дифф на stdin
    включает правку и untracked.
    Мутационный гейт: верни в pi_jev.ts `block: true` при bad — тест обязан
    покраснеть."""
    done = _run_probe(tmp_path)
    assert done.returncode == 0, done.stderr
    verdict = _verdict(done)
    assert verdict is None, "запись RESULT.md не блокируется"
    assert "критерий 1" in done.stderr and "3" in done.stderr and "порога 6" in done.stderr
    log = tmp_path / "repo" / ".agent" / "artifacts" / "JEV_ADVICE.log"
    assert "критерий 1" in log.read_text(encoding="utf-8")
    argv = (tmp_path / "py_args.txt").read_text(encoding="utf-8")
    assert "orchestration.jev.self_check" in argv and "--json" in argv
    assert f"--brief {tmp_path}/repo/НАРЯД.md" in argv, "наряд обязан идти абсолютным путём"
    stdin = (tmp_path / "py_stdin.txt").read_text(encoding="utf-8")
    # Незакоммиченная правка (строка «2. Второй.») и untracked-файл new.py
    # обязаны войти в снимок (git квотит кириллицу в пути — сверяем по телу).
    assert "2. Второй." in stdin and "new.py" in stdin and "+print" in stdin
    assert "не состоялась" not in done.stderr


def test_table_answer_fails_open_with_stderr_line(tmp_path):
    """(-) Таблица вместо JSON (так выглядел вызов без --json): block=false
    и видимая строка «ответ не JSON» в stderr."""
    done = _run_probe(tmp_path, jev_json=TABLE)  # подложка отвечает таблицей всегда
    assert done.returncode == 0, done.stderr
    assert _verdict(done) is None
    assert "[jev-pi] ответ не JSON, пропуск (fail-open)" in done.stderr


def test_empty_diff_skips_visibly_without_calling_python(tmp_path):
    """(-) Дифф пуст: одна строка «самопроверка не состоялась: дифф пуст» в stderr,
    подложный python3 не вызван ни разу."""
    done = _run_probe(tmp_path, clean=True)
    assert done.returncode == 0, done.stderr
    assert _verdict(done) is None
    assert "[jev-pi] самопроверка не состоялась: дифф пуст" in done.stderr
    assert not (tmp_path / "py_args.txt").exists(), "python3 не должен зваться"


def test_no_criteria_skips_visibly(tmp_path):
    """(-) Наряд без нумерованных критериев: self_check вернул [] — видимый пропуск,
    не пустой «успех»."""
    repo = _probe_repo(tmp_path)
    (repo / "НАРЯД.md").write_text("# Наряд без критериев\n\n## Сдача\n", encoding="utf-8")
    done = _run_probe(tmp_path, repo=repo, jev_json="[]")
    assert done.returncode == 0, done.stderr
    assert _verdict(done) is None
    assert "самопроверка не состоялась: в наряде нет нумерованных критериев" in done.stderr


def test_all_ok_does_not_block(tmp_path):
    """(+) Все критерии ok=true: записи не мешает, stderr чист от пропусков."""
    done = _run_probe(
        tmp_path, jev_json='[{"n": 1, "score": 9, "ok": true, "degraded": false}]')
    assert done.returncode == 0, done.stderr
    verdict = _verdict(done)
    assert verdict is None
    assert "не состоялась" not in done.stderr


# Наряд jev-shared-key п.5: строки самопроверки проверяются по форме;
# degraded=true — видимый пропуск, не блок и не пустой «успех».

def test_malformed_row_is_missed_self_check(tmp_path):
    """(+) строка без формы (нет ok/degraded): block=false и строка
    «самопроверка не состоялась: строки без формы» в stderr."""
    done = _run_probe(tmp_path, jev_json='[{"n": 1, "score": 3}]')
    assert done.returncode == 0, done.stderr
    assert _verdict(done) is None
    assert "[jev-pi] самопроверка не состоялась: строки без формы (n/score/ok/degraded)" in done.stderr


def test_string_n_is_malformed(tmp_path):
    """(+) n строкой / score строкой — тоже без формы, пропуск виден."""
    done = _run_probe(
        tmp_path, jev_json='[{"n": "1", "score": 3, "ok": false, "degraded": false}]')
    assert done.returncode == 0, done.stderr
    assert _verdict(done) is None
    assert "строки без формы" in done.stderr


def test_degraded_row_skips_visibly_without_blocking(tmp_path):
    """(+) degraded=true (score null — честный ответ fail-open): block=false и
    строка «самопроверка degraded: критерии 1» в stderr."""
    done = _run_probe(
        tmp_path, jev_json='[{"n": 1, "score": null, "ok": true, "degraded": true}]')
    assert done.returncode == 0, done.stderr
    assert _verdict(done) is None
    assert "[jev-pi] самопроверка degraded: критерии 1" in done.stderr
    assert "не состоялась: строки без формы" not in done.stderr


# Pi route is advisory (владелец 07.10): подсказка строкой в stderr, список скиллов не сужается.

ROUTE_TOP = '{"top": [["tdd", 0.61]], "degraded": false, "reason": "", "need": 0.9, "confirm": 0.84}'
ROUTE_DEGRADED = '{"top": [], "degraded": true, "reason": "jev недоступен: нет ключа"}'


def test_route_advisory_hint_keeps_all_skills(tmp_path):
    """(+) маршрут советует строкой в stderr и НЕ сужает список скиллов.
    Мутация «вернуть фильтр списка» красит этот тест (список обязан остаться полным)."""
    done = _run_driver(tmp_path, DRIVER_ROUTE, [str(TS)], jev_json=ROUTE_TOP)
    assert done.returncode == 0, done.stderr
    assert _verdict(done) is None
    assert 'SKILLS ["tdd","cursor-tdd","pytest","unlazy","unrelated"]' in done.stdout
    assert "[jev-pi] скиллы: tdd (p=0.61, fits=0.84)" in done.stderr
    argv = (tmp_path / "py_args.txt").read_text(encoding="utf-8")
    assert "orchestration.jev.skill_route" in argv and "--keyed" in argv
    stdin = (tmp_path / "py_stdin.txt").read_text(encoding="utf-8")
    assert "добавь тест на расчёт маржи" in stdin, "текст задачи идёт на stdin CLI"


def test_route_degraded_changes_nothing_but_logs_one_line(tmp_path):
    """(-) degraded: system prompt не меняется (вердикт null), в stderr одна
    строка про degraded."""
    done = _run_driver(tmp_path, DRIVER_ROUTE, [str(TS)], jev_json=ROUTE_DEGRADED)
    assert done.returncode == 0, done.stderr
    assert _verdict(done) is None
    assert 'SKILLS ["tdd","cursor-tdd","pytest","unlazy","unrelated"]' in done.stdout
    lines = [ln for ln in done.stderr.splitlines() if "маршрут" in ln]
    assert len(lines) == 1 and "degraded: jev недоступен" in lines[0]


def test_route_off_switch_skips_python_entirely(tmp_path):
    """(-) JEV_ROUTE=off: подложный python3 не вызван ни разу, вердикт null."""
    done = _run_driver(tmp_path, DRIVER_ROUTE, [str(TS)], jev_json=ROUTE_TOP,
                       env_extra={"JEV_ROUTE": "off"})
    assert done.returncode == 0, done.stderr
    assert _verdict(done) is None
    assert not (tmp_path / "py_args.txt").exists(), "python3 не должен зваться"


# Наряд unit1_common_guard: обязательный сторож полосы до советника Jev.

BLOCKED_REASON = "ЗАПРЕЩЕНО (канон владельца, lanes): ручной подъём агента/полосы вне lane up"


def test_hard_guard_blocks_raw_launch_and_pi_shape_reaches_it(tmp_path):
    """(+) реальное bash-событие pi: сторож полосы получает форму pi
    (toolName/input) и при rc 2 блокирует команду; советник Jev не зовётся."""
    done = _run_driver(tmp_path, DRIVER_BASH, [str(TS), "pi --provider deepseek"],
                       env_extra={"FAKE_HARD_RC": "2", "FAKE_HARD_ERR": BLOCKED_REASON})
    assert done.returncode == 0, done.stderr
    verdict = _verdict(done)
    assert verdict is not None and verdict["block"] is True
    assert "lane up" in verdict["reason"] and "Сторож полосы" in verdict["reason"]
    stdin = (tmp_path / "py_stdin.txt").read_text(encoding="utf-8")
    assert '"toolName":"bash"' in stdin and "pi --provider deepseek" in stdin
    argv = (tmp_path / "py_args.txt").read_text(encoding="utf-8")
    assert "no_hidden_agents.py" in argv
    assert "orchestration.jev.guard" not in argv, "при запрете советник не зовётся"


def test_hard_guard_runs_when_advisory_is_unavailable(tmp_path):
    """(+) советник Jev недоступен (таблица вместо JSON): это не отключает
    обязательный сторож — команда с rc 2 блокируется."""
    done = _run_driver(tmp_path, DRIVER_BASH, [str(TS), "agy --dangerously"],
                       jev_json=TABLE,
                       env_extra={"FAKE_HARD_RC": "2", "FAKE_HARD_ERR": BLOCKED_REASON})
    assert done.returncode == 0, done.stderr
    verdict = _verdict(done)
    assert verdict is not None and verdict["block"] is True
    assert "Сторож полосы" in verdict["reason"]


def test_hard_guard_failure_is_fail_closed(tmp_path):
    """(-) сторож полосы упал (rc 1): команда не выполняется, причина видима."""
    done = _run_driver(tmp_path, DRIVER_BASH, [str(TS), "git status"],
                       env_extra={"FAKE_HARD_RC": "1"})
    assert done.returncode == 0, done.stderr
    verdict = _verdict(done)
    assert verdict is not None and verdict["block"] is True
    assert "не отработал" in verdict["reason"]


def test_jev_off_switch_keeps_the_hard_guard(tmp_path):
    """(-) JEV_PI=off гасит советника, но не сторож полосы: rc 2 всё равно блок."""
    done = _run_driver(tmp_path, DRIVER_BASH, [str(TS), "pi --provider deepseek"],
                       env_extra={"JEV_PI": "off", "FAKE_HARD_RC": "2",
                                  "FAKE_HARD_ERR": BLOCKED_REASON})
    assert done.returncode == 0, done.stderr
    verdict = _verdict(done)
    assert verdict is not None and verdict["block"] is True
    argv = (tmp_path / "py_args.txt").read_text(encoding="utf-8")
    assert "no_hidden_agents.py" in argv
    assert "orchestration.jev.guard" not in argv, "JEV_PI=off гасит только советника"


def test_hard_guard_passes_then_advisory_block_becomes_advice(tmp_path):
    """(+) наряд jev-advisor, п.1: вердикт советника block=true не блокирует
    команду; совет с причиной виден в stderr и в JEV_ADVICE.log.
    Мутационный гейт: верни `block: true` при вердикте советника — тест
    обязан покраснеть, а test_hard_guard_blocks_raw_launch_and_pi_shape_reaches_it
    (жёсткий сторож) остаться зелёным."""
    done = _run_driver(tmp_path, DRIVER_BASH, [str(TS), "echo hi"],
                       env_extra={"FAKE_GUARD_JSON":
                                  '{"block": true, "reason": "noul=0.9 >= 0.8: прод"}'})
    assert done.returncode == 0, done.stderr
    verdict = _verdict(done)
    assert verdict is None, "команда не заблокирована"
    assert "Jev советует" in done.stderr and "noul=0.9" in done.stderr
    log = tmp_path / "repo" / ".agent" / "artifacts" / "JEV_ADVICE.log"
    assert "Jev советует" in log.read_text(encoding="utf-8")
    assert "noul=0.9" in log.read_text(encoding="utf-8")


def test_git_diff_uses_merge_base_not_advanced_main(tmp_path):
    """(г) наряд jev-advisor, п.3: main ушёл вперёд чужим коммитом — дифф
    самопроверки (stdin подложного python3) не содержит файлов чужого коммита,
    но содержит работу ветки.
    Мутационный гейт: верни две точки в gitDiff (`origin/main`) — тест
    обязан покраснеть."""
    repo = _repo_with_advanced_main(tmp_path)
    done = _run_probe(tmp_path, repo=repo)
    assert done.returncode == 0, done.stderr
    stdin = (tmp_path / "py_stdin.txt").read_text(encoding="utf-8")
    assert "наша работа" in stdin, "работа ветки в диффе"
    assert "2. Второй." in stdin and "new.py" in stdin, "правки и untracked в диффе"
    assert "чужой.py" not in stdin and "чужой коммит" not in stdin, "чужое из main не в диффе"


def test_advisor_receives_lane_cwd_for_guard_policy(tmp_path):
    """21.09 (hollywool-ru L1-r2): сторож запускается с cwd=agentsHome, поэтому
    дерево полосы передаётся явно — argv советника несёт --cwd <process.cwd()>."""
    done = _run_driver(tmp_path, DRIVER_BASH, [str(TS), "git status"],
                       env_extra={"FAKE_HARD_RC": "0",
                                  "FAKE_GUARD_JSON": '{"noul":0.0,"block":false,"reason":"ok"}'})
    assert done.returncode == 0, done.stderr
    argv = (tmp_path / "py_args.txt").read_text(encoding="utf-8")
    guard_line = next(l for l in argv.splitlines() if "orchestration.jev.guard" in l
                      and "--policy-only" not in l)
    assert "--cwd" in guard_line and str(tmp_path) in guard_line, guard_line


def test_route_winner_is_single_line_and_silent_when_rejected(tmp_path):
    """(+/−) v2: пустой top (stage 2 отклонил) — строк скиллов нет вовсе;
    победитель печатается один. Мутация «печатать топ-3» красит ожидание."""
    rejected = '{"top": [], "degraded": false, "reason": "stage 2 отклонил", "need": 0.7, "confirm": 0.2}'
    done = _run_driver(tmp_path, DRIVER_ROUTE, [str(TS)], jev_json=rejected)
    assert done.returncode == 0, done.stderr
    assert _verdict(done) is None
    assert "скиллы:" not in done.stderr
    assert 'SKILLS ["tdd","cursor-tdd","pytest","unlazy","unrelated"]' in done.stdout
