"""Реестр hooks/registry.json не расходится с файлами hooks/ и установщиками (issue #576).

Списки хуков берутся из самих установщиков: register_hook импортируется (merge во
временный home), остальные запускаются с --home; записи разбираются из настроек,
которые установщики реально написали. Сверка вынесена в registry_problems(), чтобы
отрицательные прогоны могли подать изменённую копию данных."""
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
HOOKS = REPO / "hooks"
REGISTRY = HOOKS / "registry.json"
TEMPLATE = REPO / "templates" / "settings.hooks.json"

INSTALLERS = (
    "install/register_hook.py",
    "install/wire_jev_route.py",
    "install/wire_claim_gate.py",
    "install/wire_chat_assist.py",
    "install/wire_heavy_test_guard.py",
    "install/wire_peers_radar.py",
)
PROGRAM_SETTINGS = {
    "claude": ".claude/settings.json",
    "codex": ".codex/hooks.json",
    "agy": ".gemini/config/hooks.json",
}
# hooks/<имя файла> в строке команды; «hollywool-hooks/missing.log» не матчится (дефис перед hooks/).
HOOK_IN_COMMAND = re.compile(r"(?<![A-Za-z0-9_-])hooks/([A-Za-z0-9_.\-/]+)")

sys.path.insert(0, str(REPO / "install"))
import register_hook  # noqa: E402


def hook_names_in_settings(data) -> set:
    """Имена файлов hooks/ из всех строк-«command» настроек (любая форма записи)."""
    out = set()

    def walk(obj):
        if isinstance(obj, dict):
            for key, value in obj.items():
                if key == "command" and isinstance(value, str):
                    out.update(HOOK_IN_COMMAND.findall(value))
                else:
                    walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)

    walk(data)
    return out


def _names(path: Path) -> set:
    if not path.is_file():
        return set()
    text = path.read_text(encoding="utf-8")
    if path.suffix != ".json":
        return set(HOOK_IN_COMMAND.findall(text))
    return hook_names_in_settings(json.loads(text))


def installer_programs(home: Path, installer: str) -> dict:
    """{program: {имя хука}} — что установщик вписал во временный home."""
    if installer == "install/register_hook.py":
        result = register_hook.merge(home)
        assert result.get("ok"), f"{installer}: {result}"
    else:
        run = subprocess.run([sys.executable, str(REPO / installer), "--home", str(home)],
                             capture_output=True, text=True, timeout=60, cwd=str(REPO))
        assert run.returncode == 0, f"{installer}: rc={run.returncode} {run.stderr[-300:]}"
    out = {}
    known = {rel: program for program, rel in PROGRAM_SETTINGS.items()}
    # все настройки, что установщик написал: программа вне списка видна по имени файла
    for path in sorted(p for p in home.rglob("*") if p.suffix in (".json", ".yaml", ".toml")):
        rel = path.relative_to(home).as_posix()
        names = _names(path)
        if names:
            out[known.get(rel, rel)] = names
    return out


def registry_problems(records, hooks_files, installer_sets, retired, root=REPO):
    """Расхождения реестра с файлами hooks/, установщиками и снятыми хуками.

    Отдельная функция: отрицательные прогоны подают изменённую копию records.
    """
    problems = []
    files = []
    for rec in records:
        if not isinstance(rec, dict) or not isinstance(rec.get("file"), str):
            problems.append("запись без file")
            continue
        name = rec["file"]
        files.append(name)
        if name in retired:
            problems.append(f"{name}: снятый хук числится в реестре подключаемым")
        if rec.get("kind") not in ("hook", "library", "data"):
            problems.append(f"{name}: kind не hook/library/data")
            continue
        if rec["kind"] != "hook":
            continue
        for field in ("protects", "layer", "installer", "programs", "test"):
            if field not in rec:
                problems.append(f"{name}: нет поля {field}")
        if rec.get("layer") not in ("coordinator", "any-agent"):
            problems.append(f"{name}: layer не coordinator/any-agent")
        if rec.get("installer") is None and not rec.get("reason"):
            problems.append(f"{name}: installer null без reason")
        test = rec.get("test")
        if isinstance(test, str):
            path = root / test
            if not path.is_file():
                problems.append(f"{name}: теста {test} нет")
            elif name not in path.read_text(encoding="utf-8"):
                problems.append(f"{name}: тест {test} не упоминает имя хука")
    duplicates = sorted({name for name in files if files.count(name) > 1})
    if duplicates:
        problems.append(f"дубликаты записей: {', '.join(duplicates)}")
    missing = sorted(hooks_files - set(files))
    if missing:
        problems.append(f"файлов hooks/ нет в реестре: {', '.join(missing)}")
    extra = sorted(set(files) - hooks_files)
    if extra:
        problems.append(f"в реестре нет таких файлов hooks/: {', '.join(extra)}")

    claimed = {}
    for rec in records:
        if (isinstance(rec, dict) and rec.get("kind") == "hook"
                and isinstance(rec.get("installer"), str)):
            claimed.setdefault(rec["installer"], {})[rec["file"]] = rec.get("programs")
    for installer, programs_by_hook in installer_sets.items():
        wired = {}
        for program, names in programs_by_hook.items():
            for name in names:
                wired.setdefault(name, set()).add(program)
        records_ = claimed.get(installer, {})
        if set(records_) != set(wired):
            only_registry = sorted(set(records_) - set(wired))
            only_installer = sorted(set(wired) - set(records_))
            problems.append(f"{installer}: реестр и установщик расходятся "
                            f"(в реестре: {only_registry}, ставит: {only_installer})")
        for name in sorted(set(records_) & set(wired)):
            if set(records_[name] or ()) != wired[name]:
                problems.append(f"{installer}/{name}: программы {sorted(records_[name] or ())} "
                                f"!= {sorted(wired[name])}")
    for installer in sorted(set(claimed) - set(installer_sets)):
        problems.append(f"{installer}: установщика нет среди проверяемых")
    return problems


def load_registry():
    return json.loads(REGISTRY.read_text(encoding="utf-8"))


def hook_files(root: Path) -> set:
    return {p.relative_to(root).as_posix() for p in root.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts}


def hooks_dir_files():
    return hook_files(HOOKS) - {"registry.json"}


@pytest.fixture(scope="module")
def installer_sets(tmp_path_factory):
    base = tmp_path_factory.mktemp("installers")
    return {inst: installer_programs(base / inst.replace("/", "_"), inst) for inst in INSTALLERS}


def _problems(records, installer_sets):
    return registry_problems(records, hooks_dir_files(), installer_sets,
                             set(register_hook.RETIRED_HOOK_NAMES))


def test_registry_matches_files_and_installers(installer_sets):
    problems = _problems(load_registry(), installer_sets)
    assert not problems, "\n".join(problems)


def test_template_hooks_are_in_registry():
    files = {rec["file"] for rec in load_registry()}
    template_hooks = hook_names_in_settings(json.loads(TEMPLATE.read_text(encoding="utf-8")))
    assert template_hooks, "в шаблоне не найдено ни одного хука"
    missing = template_hooks - files
    assert not missing, f"шаблон ставит хуки, которых нет в реестре: {sorted(missing)}"


def test_retired_hooks_are_not_wired():
    records = load_registry()
    assert not any(rec["file"] in set(register_hook.RETIRED_HOOK_NAMES) for rec in records), \
        "снятые хуки числятся в реестре"


def test_extra_hook_record_is_reported(installer_sets):
    records = [dict(rec) for rec in load_registry()]
    records.append({**records[0], "file": "zzz_hook.py"})
    problems = _problems(records, installer_sets)
    assert any("zzz_hook.py" in problem for problem in problems), problems


def test_missing_hook_record_is_reported(installer_sets):
    records = [dict(rec) for rec in load_registry() if rec["file"] != "no_named_subagents.py"]
    problems = _problems(records, installer_sets)
    assert any("no_named_subagents.py" in problem for problem in problems), problems
    assert any("register_hook.py" in problem for problem in problems), problems


def test_foreign_program_is_reported(installer_sets):
    records = [dict(rec) for rec in load_registry()]
    for rec in records:
        if rec["file"] == "no_named_subagents.py":
            rec["programs"] = ["codex"]
    problems = _problems(records, installer_sets)
    assert any("no_named_subagents.py" in problem for problem in problems), problems


def plugin_hooks(bootstrap: str, read) -> dict:
    """{(program, плагин): {хук}} — плагины программ, которые ставит bootstrap.sh и
    которые сами запускают файл из hooks/ (имя в кавычках, не в комментарии)."""
    out = {}
    for source, home_dir in re.findall(r'"(orchestration/jev/[^:"]+):\$HOME/([^/"]+(?:/[^/"]+)?)', bootstrap):
        program = home_dir.removeprefix(".config/").split("/")[0].lstrip(".")
        code = "\n".join(line for line in read(source).splitlines()
                         if not line.lstrip().startswith(("//", "#", "*")))
        for name in hooks_dir_files():
            if re.search(rf"[\"'/]{re.escape(name)}[\"']", code):
                out.setdefault((program, source), set()).add(name)
    return out


def _read_source(source: str) -> str:
    path = REPO / source
    files = sorted(path.rglob("*.py")) if path.is_dir() else [path]
    return "\n".join(f.read_text(encoding="utf-8") for f in files)


def _registry_plugins() -> dict:
    out = {}
    for rec in load_registry():
        for program, source in rec.get("plugins", {}).items():
            out.setdefault((program, source), set()).add(rec["file"])
    return out


def test_program_plugins_match_registry():
    bootstrap = (REPO / "install" / "bootstrap.sh").read_text(encoding="utf-8")
    wired = plugin_hooks(bootstrap, _read_source)
    assert wired == _registry_plugins()
    # снятая ссылка bootstrap или убранный вызов в плагине — расхождение
    assert plugin_hooks(bootstrap.replace("pi_jev.ts:", "gone.txt "), _read_source) != wired
    assert plugin_hooks(bootstrap, lambda source: "") != wired


def test_nested_hook_file_is_seen(tmp_path):
    (tmp_path / "helpers" / "__pycache__").mkdir(parents=True)
    (tmp_path / "helpers" / "new_guard.py").write_text("")
    (tmp_path / "helpers" / "__pycache__" / "new_guard.pyc").write_text("")
    assert hook_files(tmp_path) == {"helpers/new_guard.py"}


@pytest.mark.parametrize("name, text", [
    ("extra.json", '{"hooks": {"PreToolUse": [{"command": "python3 /r/hooks/peers_radar_hook.py"}]}}'),
    ("config.yaml", "hooks:\n  - command: python3 /r/hooks/peers_radar_hook.py\n"),
])
def test_program_outside_the_list_is_reported(tmp_path, monkeypatch, name, text):
    def run(argv, **_):
        target = Path(argv[argv.index("--home") + 1]) / ".grok" / "hooks" / name
        target.parent.mkdir(parents=True)
        target.write_text(text, encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    installer = "install/wire_peers_radar.py"
    wired = installer_programs(tmp_path, installer)
    assert wired == {f".grok/hooks/{name}": {"peers_radar_hook.py"}}
    problems = _problems(load_registry(), {installer: wired})
    assert any(installer in problem and "программы" in problem for problem in problems), problems


def test_retired_name_in_records_is_reported(installer_sets):
    records = [dict(rec) for rec in load_registry()]
    for rec in records:
        if rec["file"] == "compact_after_dispatch.py":
            rec["file"] = "worker_lane_contract.py"  # снятое имя (RETIRED_HOOK_NAMES)
    problems = _problems(records, installer_sets)
    assert any("снятый хук" in problem for problem in problems), problems
