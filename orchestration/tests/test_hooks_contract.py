"""Отрицательный прогон на каждый хук (Р5 + P1 круга 4): норма -> код 0 и пустой stdout;
сломанный вход -> код 0 без трейсбея (хуки 1c неблокирующие - сессию не валят);
контракт итерирует hooks/ - новый хук попадает автоматически.
А также тесты launchd_check (Sol-P1: откат при сбое, проверка plist)."""
import hashlib
import json
import os
import plistlib
import re
import pytest
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
HOOKS = REPO / "hooks"
sys.path.insert(0, str(REPO / "install"))
from manifest_io import read_manifest_texts  # noqa: E402


def _manifest_union_text(root: Path = REPO) -> str:
    """Объединённый текст манифестов (manifest.yaml + manifest.private.yaml) по правилу
    PUBLIC_SNAPSHOT — та же общая функция install/manifest_io.py, что у гейта и хука."""
    public, private = read_manifest_texts(root)
    return public + "\n" + (private or "")
def _entries(text: str) -> list:
    """Записи manifest.yaml как [{name, path, sha256}], без yaml-библиотеки.

    Строки-комментарии отбрасываются ДО разбора: в конце файла лежит
    закомментированный пример записи vendor, и разбор по `split("- name:")`
    принимал его за настоящую запись.
    """
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("- name:"):
            out.append({"name": s.split("- name:", 1)[1].strip()})
        elif out:
            for key in ("path", "sha256", "output"):
                if s.startswith(key + ":"):
                    out[-1][key] = s.split(":", 1)[1].strip().strip('"\'')
    return out


def _manifest_files() -> dict:
    """Список файлов манифеста читается из поля path: самих записей (объединение обоих файлов
    в закрытом репо, manifest.yaml в открытом снимке).

    Свой словарь здесь был вторым местом одного знания: новый хук попадал в
    manifest.yaml и не попадал сюда, а тест объявлял его «хуком без записи».
    """
    text = (_manifest_union_text() if (REPO / "manifest.private.yaml").exists()
            else (REPO / "manifest.yaml").read_text(encoding="utf-8"))
    return {e["name"]: e["path"] for e in _entries(text) if e.get("path")}


MANIFEST_FILES = _manifest_files()
# План 6: контракт stdout хука задаётся полем output записи манифеста; отсутствие
# поля = silent, json - хук отвечает JSON. Своего словаря здесь нет намеренно:
# синтезированный манифест не знал бы про output новых записей и объявлял бы
# отвечающий JSON хук нарушителем молчания.


def hook_files():
    return sorted(HOOKS.glob("*.py"))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def manifest_shas(text: str) -> dict:
    """Записи hooks: manifest.yaml -> {name: sha256} без yaml-библиотеки (тот же разбор, что в хуке)."""
    out = {}
    for chunk in text.split("- name:")[1:]:
        lines = chunk.splitlines()
        name = lines[0].strip()
        for line in lines[1:]:
            if line.strip().startswith("sha256:"):
                out[name] = line.split("sha256:", 1)[1].strip().strip('"\'')
    return out


def manifest_output_for(path: Path, manifest_text: str) -> str:
    """Контракт stdout хука по записи манифеста: output json или silent (умолчание).
    Файл ищется по MANIFEST_FILES (source в каноне - происхождение, не путь)."""
    name = next((n for n, rel in MANIFEST_FILES.items() if Path(rel).name == path.name), None)
    assert name is not None, f"{path.name}: файла нет в MANIFEST_FILES - хук без записи манифеста"
    for chunk in manifest_text.split("- name:")[1:]:
        lines = chunk.splitlines()
        if lines[0].strip() != name:
            continue
        for line in lines[1:]:
            if line.strip().startswith("output:"):
                return line.split("output:", 1)[1].strip()
        return "silent"
    raise AssertionError(f"manifest.yaml: записи {name} нет")


def assert_stdout_contract(path: Path, stdout: str, manifest_text: str) -> None:
    if manifest_output_for(path, manifest_text) == "json":
        json.loads(stdout or "{}")  # переписывающий хук: валидный JSON или ничего
    else:
        assert stdout == "", f"{path}: stdout не пуст - check-хук добавил бы текст в контекст сессии"


def minimal_private() -> str:
    """Валидный закрытый манифест для мини-чекаутов (одна запись на CANON.md). Пустой
    закрытый манифест обязаны отказывать все три читателя (ревью круга 3 #902, п. 4),
    поэтому прежние фикстуры с private="" заменены на этот текст."""
    digest = hashlib.sha256(b"# CANON\n").hexdigest()
    return ("canon:\n"
            "  - name: canon-marker\n    path: CANON.md\n    kind: own\n"
            f'    sha256: "{digest}"\n')


def mini_checkout(tmp: Path, *, corrupt_sha: bool = False) -> tuple[Path, Path]:
    """P0 (Opus, пост-проверка Фазы A): хук резолвит корень от __file__, поэтому тесты
    запускают КОПИЮ чекаута в tmp - живой корень репозитория не получает ни state, ни lock."""
    import shutil as _sh
    root = tmp / "agents"
    home = tmp / "home"
    (root / "hooks").mkdir(parents=True)
    (root / "install").mkdir()
    (root / "adapters").mkdir()
    (root / "orchestration").mkdir()  # enh-aa3198: owner_question_gate импортирует orchestration/
    (home / ".claude").mkdir(parents=True)
    for f in HOOKS.glob("*.py"):
        _sh.copy2(f, root / "hooks" / f.name)
    for f in (REPO / "install").glob("*.py"):
        _sh.copy2(f, root / "install" / f.name)
    for f in (REPO / "orchestration").glob("*.py"):
        _sh.copy2(f, root / "orchestration" / f.name)
    (root / "CANON.md").write_text("# CANON\n")
    # Манифест КОПИРУЕТСЯ, а не синтезируется: синтез был третьим местом одного
    # знания и молча терял поля новых записей (output, path). Файлы скопированы
    # побайтно, поэтому sha сходятся сами.
    manifest = (REPO / "manifest.yaml").read_text(encoding="utf-8")
    if corrupt_sha:
        manifest = re.sub(r"(sha256:\s*\"?)[0-9a-f]{64}", r"\g<1>" + "0" * 64, manifest)
    (root / "manifest.yaml").write_text(manifest)
    # мини-чекаут — закрытый репо (нет PUBLIC_SNAPSHOT): правило признака требует
    # manifest.private.yaml; пустой закрытый манифест читатели отказывают (круг 3, п. 4).
    (root / "manifest.private.yaml").write_text(minimal_private())
    return root, home


def run_hook(path: Path, stdin_text: str, env: dict | None = None):
    with tempfile.TemporaryDirectory() as td:
        root, home = mini_checkout(Path(td))
        if env is None:
            env = {**os.environ, "HOME": str(home), "AGENTS_HOME": str(root)}
        r = subprocess.run([sys.executable, str(root / "hooks" / path.name)], input=stdin_text,
                           capture_output=True, text=True, timeout=30, env=env)
        r.manifest_text = _manifest_union_text(root)
    return r






def test_hook_untrusted_manifest_skips_check(tmp_path):
    """Отрицательный прогон provenance-гейта: испорченный SHA -> строка «не считается
    доверенной» в журнале И check не выполнялся (state в корне не создан)."""
    root, home = mini_checkout(tmp_path, corrupt_sha=True)
    env = {**os.environ, "HOME": str(home), "AGENTS_HOME": str(root)}
    r = subprocess.run([sys.executable, str(root / "hooks" / "instructions_check.py")],
                       input='{"source": "CLAUDE.md"}', capture_output=True, text=True, env=env)
    assert r.returncode == 0 and r.stdout == ""
    log = (home / ".local" / "state" / "hollywool-agents" / "instructions-check.log").read_text()
    assert "не считается доверенной" in log
    assert not (root / ".contour-state.json").exists(), "check выполнился при недоверенном manifest"


def test_hooks_normal_input_passes():
    assert hook_files(), "в hooks/ нет исполняемых хуков"
    for path in hook_files():
        r = run_hook(path, '{"hook_event_name": "InstructionsLoaded", "session_id": "t1"}\n')
        assert r.returncode == 0, f"{path}: rc={r.returncode} stderr={r.stderr[-300:]}"
        assert_stdout_contract(path, r.stdout, r.manifest_text)
        assert "Traceback" not in r.stderr, f"{path}: трейсбек на валидном входе"


def test_hook_instructions_check_negative_paths(tmp_path, monkeypatch):
    """Sol-P2: отрицательные исходы хука проверяются точно - not ok пишется в журнал с
    source payload; исключение - строкой с типом; команда шаблона исполняется от
    resolved-пути без $AGENTS_HOME."""
    import hashlib
    import shutil as _sh
    import subprocess
    import sys as _sys
    home = tmp_path / "home"
    root = tmp_path / "agents"
    (root / "adapters").mkdir(parents=True)
    (root / "CANON.md").write_text("# CANON\n")
    (home / ".zcode").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    # мини-чекаут: хук+install+manifest в tmp-корне (хук резолвит корень от __file__, не от env)
    (root / "hooks").mkdir()
    (root / "install").mkdir()
    hook = root / "hooks" / "instructions_check.py"
    _sh.copy2(REPO / "hooks" / "instructions_check.py", hook)
    for f in (REPO / "install").glob("*.py"):
        _sh.copy2(f, root / "install" / f.name)
    sha = hashlib.sha256(hook.read_bytes()).hexdigest()
    core_sha = hashlib.sha256((root / "install" / "instructions.py").read_bytes()).hexdigest()
    io_sha = hashlib.sha256((root / "install" / "manifest_io.py").read_bytes()).hexdigest()
    (root / "manifest.yaml").write_text(
        f"hooks:\n  - name: instructions-check\n    path: hooks/instructions_check.py\n    kind: own\n    version: \"1\"\n    sha256: {sha}\n"
        f"  - name: instructions-core\n    path: install/instructions.py\n    kind: own\n    version: \"1\"\n    sha256: {core_sha}\n"
        f"  - name: manifest-io\n    path: install/manifest_io.py\n    kind: own\n    version: \"2\"\n    sha256: {io_sha}\n")
    # закрытый репо по правилу признака: закрытый манифест обязателен и непуст
    (root / "manifest.private.yaml").write_text(minimal_private())
    (root / "CANON.md").write_text("# CANON\n")
    env = {**os.environ, "HOME": str(home), "PATH": "/usr/bin:/bin"}
    env.pop("AGENTS_HOME", None)  # Sol-P1: переменная НЕ задана - команда шаблона всё равно работает
    r = subprocess.run([_sys.executable, str(hook)],
                       input=json.dumps({"source": "CLAUDE.md"}), capture_output=True, text=True,
                       env=env, cwd=str(root))
    assert r.returncode == 0 and r.stdout == ""
    log = home / ".local" / "state" / "hollywool-agents" / "instructions-check.log"
    assert log.exists() and "not ok" in log.read_text() and "source=CLAUDE.md" in log.read_text()


def test_hooks_broken_input_rejected_without_traceback():
    """Сломанный вход не должен ронять хуки трейсбеком.

    Контракт stdout/rc у хуков разный: check-хуки неблокирующие (rc 0), а
    `no_hidden_agents.py` — блокирующий гейт: неразобранный payload означает, что
    проверки защиты (GUARD_POLICY, orca terminal send) выполнить нельзя, и гейт
    обязан отказать (rc 2). Запуск агентов снят 26.10.2026, fail-closed остался.
    Трейсбека нет ни у одного.
    """
    blocking = {"no_hidden_agents.py"}
    for path in hook_files():
        r = run_hook(path, "это не json {{{")
        expected = 2 if path.name in blocking else 0
        assert r.returncode == expected, (
            f"{path}: rc={r.returncode}, ожидался {expected}: {r.stderr[-300:]}"
        )
        assert "Traceback" not in r.stderr and "Traceback" not in r.stdout, f"{path}: трейсбек на сломанном входе"
        assert_stdout_contract(path, r.stdout, r.manifest_text)


def test_launchd_check_install_failure_rolls_back(tmp_path, monkeypatch):
    """Sol-P1: сбой bootstrap -> ненулевой код, plist откачен из бэкапа, прежний юнит поднят."""
    import json as _json
    sys.path.insert(0, str(REPO / "install"))
    import launchd_check as LC
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    target = tmp_path / "Library" / "LaunchAgents" / f"{LC.LABEL}.plist"
    target.parent.mkdir(parents=True)
    target.write_bytes(LC.plist_content(["/old/check"], "/old/agents"))  # прежний юнит
    calls = {"n": 0}

    def fake_launchctl(*args):
        calls["n"] += 1
        rc = 1 if (args[0] == "bootstrap") else 0  # bootstrap всегда падает
        return subprocess.CompletedProcess(args, rc, "", "")

    monkeypatch.setattr(LC, "_launchctl", fake_launchctl)
    res = LC.install()
    assert res["failed"] is True
    plist = plistlib.loads(target.read_bytes())
    assert plist["ProgramArguments"] == ["/old/check"]  # rollback: прежний plist возвращён


def test_launchd_check_plist_unit_of_canon_repo(tmp_path, monkeypatch):
    sys.path.insert(0, str(REPO / "install"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    import launchd_check as LC
    data = plistlib.loads(LC.plist_content(["/usr/bin/python3", "/x/install/check"], "/x/agents"))
    assert data["Label"] == "com.hollywool-agents.check"
    assert data["ProgramArguments"] == ["/usr/bin/python3", "/x/install/check"]
    assert data["EnvironmentVariables"]["AGENTS_HOME"] == "/x/agents"
    assert data["StartInterval"] == 1800 and data["RunAtLoad"] is True
    assert data["Label"] != "com.token-contour.collect"  # юнит счётчика не дублируется


def test_register_hook_merges_and_command_runs_without_env(tmp_path):
    """Sol-P1 (перепроверка 3): merge с бэкапом; ТОЧНАЯ команда из settings исполняется
    при отсутствующем AGENTS_HOME; повтор - идемпотентен; --restore удаляет блок."""
    import json as _json
    import os as _os
    import shutil as _sh
    root, home = mini_checkout(tmp_path)  # P0 (Opus): register_hook и хук - из КОПИИ, не из живого корня
    INSTALL = root / "install"
    sp = home / ".claude" / "settings.json"
    sp.write_text('{"model": "m"}\n')
    r = subprocess.run([sys.executable, str(INSTALL / "register_hook.py"), "--home", str(home)],
                       capture_output=True, text=True)
    assert r.returncode == 0
    data = _json.loads(sp.read_text())
    block = data["hooks"]["InstructionsLoaded"][0]["hooks"][0]
    assert "instructions_check.py" in block["command"] and "exec python3" in block["command"]
    assert list(sp.parent.glob("settings.json.contour-bak-*"))  # бэкап сделан
    # Sol-P1: ТОЧНАЯ команда из settings, env без AGENTS_HOME, cwd вне чекаута
    env = {**_os.environ, "HOME": str(home), "PATH": "/usr/bin:/bin"}
    env.pop("AGENTS_HOME", None)
    rr = subprocess.run(block["command"], shell=True, input='{"source": "CLAUDE.md"}',
                        capture_output=True, text=True, env=env)
    assert rr.returncode == 0 and rr.stdout == ""
    # идемпотентность и restore
    r2 = subprocess.run([sys.executable, str(INSTALL / "register_hook.py"), "--home", str(home)],
                        capture_output=True, text=True)
    assert _json.loads(r2.stdout)["already"] is True
    r3 = subprocess.run([sys.executable, str(INSTALL / "register_hook.py"), "--home", str(home), "--restore"],
                        capture_output=True, text=True)
    assert r3.returncode == 0 and "InstructionsLoaded" not in _json.loads(sp.read_text()).get("hooks", {})


HOOK_NOISE = REPO / "hooks" / "noise_rewrite.py"
NOISE_CASES = ["pytest tests/", "tail /var/log/system.log", "journalctl -u nginx", "log show",
               "cat /tmp/run.log", "git log --oneline", "git diff", "printenv"]


def run_noise(cmd: str) -> dict:
    payload = {"tool_name": "Bash", "tool_input": {"command": cmd}}
    res = subprocess.run([sys.executable, str(HOOK_NOISE)], input=json.dumps(payload),
                         text=True, capture_output=True, check=True)
    out = res.stdout.strip()
    return json.loads(out) if out else {}


def test_canon_restriction_single_rewriting_hook():
    """Переписывающий вход хук один: noise_rewrite.

    Наряд task_example_hook добавил в регистрацию второй PreToolUse-хук —
    сторож lane-пути no_hidden_agents.py. Он только разрешает/блокирует
    (rc 0/2) и не трогает вход, поэтому инвариант канона цел: переписывающих
    ПО-ПРЕЖНЕМУ ровно один. Проверка поведенческая, а не «записей одна»:
    каждый зарегистрированный PreToolUse-хук, кроме noise_rewrite, обязан
    ответить на benign-команду БЕЗ updatedInput — второй переписыватель
    не пролезет и под другим именем файла.
    """
    sys.path.insert(0, str(REPO / "install"))
    from register_hook import get_expected_entries
    pre_entries = [e for name, e in get_expected_entries() if name == "PreToolUse"]
    rewriters = [h["command"] for e in pre_entries for h in e["hooks"]
                 if "noise_rewrite.py" in h["command"]]
    assert len(rewriters) == 1, f"переписывающий хук один, а не {len(rewriters)}"
    bash_entries = [entry for entry in pre_entries if entry.get("matcher") == "Bash"]
    assert any(entry.get("matcher") == "Agent" for entry in pre_entries)
    for entry in bash_entries:
        for hook in entry["hooks"]:
            if "noise_rewrite.py" in hook["command"]:
                continue
            from register_hook import hook_file_of
            path = str(hook_file_of(hook["command"]))
            payload = {"tool_name": "Bash", "tool_input": {"command": "git status"}}
            interpreter = "bash" if path.endswith(".sh") else sys.executable
            res = subprocess.run([interpreter, path], input=json.dumps(payload),
                                 text=True, capture_output=True)
            assert res.returncode in (0, 2), f"{path}: крах ({res.returncode}) — не гейт"
            out = res.stdout.strip()
            assert not (out and "updatedInput" in out), f"{path}: второй переписывающий хук"


def test_canon_restriction_announcement_required():
    for cmd in NOISE_CASES:
        hook_out = run_noise(cmd)["hookSpecificOutput"]
        assert "updatedInput" in hook_out, f"{cmd}: не переписана"
        ann = hook_out["additionalContext"]
        assert "команда переписана: было" in ann and "стало" in ann, f"{cmd}: не объявила изменение"


def test_canon_restriction_idempotency_required():
    for cmd in NOISE_CASES:
        rewritten = run_noise(cmd)["hookSpecificOutput"]["updatedInput"]["command"]
        rep2 = run_noise(rewritten)
        assert "updatedInput" not in rep2.get("hookSpecificOutput", {}), f"{rewritten}: не идемпотентно: {rep2}"
