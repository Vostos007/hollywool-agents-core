"""Правило PUBLIC_SNAPSHOT для manifest.yaml + manifest.private.yaml (одна общая функция
install/manifest_io.py). Гейт manifest_sha.py и хук instructions_check.py прогоняются во
временных копиях ($TMPDIR/tmp_path), не в рабочем дереве: закрытый репо без private — отказ,
открытая копия с private — отказ, перенесённые записи не потеряны, дубликат имени,
неверный SHA и нечитаемый файл — отказ."""
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO / "install"))
from manifest_io import read_manifest_texts  # noqa: E402

from test_hooks_contract import _entries, manifest_shas, minimal_private  # noqa: E402

GATE = REPO / ".github" / "checks" / "manifest_sha.py"
HOOK = REPO / "hooks" / "instructions_check.py"
MOVED = ("model-registry-data", "jev-roles", "hw-run-models-docs")

THING_SHA = hashlib.sha256(b"payload\n").hexdigest()
MODELS_SHA = hashlib.sha256(b"registry\n").hexdigest()
MANIFEST_YAML = (
    "skills:\n"
    "  - name: thing\n"
    "    path: data/thing.txt\n"
    "    kind: own\n"
    f'    sha256: "{THING_SHA}"\n'
)
PRIVATE_YAML = (
    "orchestration:\n"
    "  - name: model-registry-data\n"
    "    path: models.yaml\n"
    "    kind: own\n"
    f'    sha256: "{MODELS_SHA}"\n'
)


def run_gate(root: Path, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ}
    env.pop("HW_SPLIT_SIDE", None)  # сторона задаётся явно в тесте, не наследуется
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(GATE)], capture_output=True, text=True,
                          cwd=root, timeout=60, env=env)


def gate_repo(tmp_path: Path, *, snapshot: bool = False, manifest: str = MANIFEST_YAML,
              private: str | bytes | None = None, models_bytes: bytes | None = None) -> Path:
    """Мини-репо для гейта: пустые hooks/ (покрытие не требует записей), общая функция
    manifest_io копией (гейт импортирует её из install/ рабочего cwd)."""
    root = tmp_path / "repo"
    (root / "hooks").mkdir(parents=True)
    (root / "install").mkdir()
    shutil.copy2(REPO / "install" / "manifest_io.py", root / "install" / "manifest_io.py")
    (root / "data").mkdir()
    (root / "data" / "thing.txt").write_bytes(b"payload\n")
    if models_bytes is not None:
        (root / "models.yaml").write_bytes(models_bytes)
    (root / "manifest.yaml").write_text(manifest)
    if isinstance(private, bytes):
        (root / "manifest.private.yaml").write_bytes(private)
    elif private is not None:
        (root / "manifest.private.yaml").write_text(private)
    if snapshot:
        (root / "PUBLIC_SNAPSHOT").write_text("выгрузка открытой копии\n")
    return root


def hook_checkout(tmp_path: Path, *, manifest_yaml: str,
                  private: str | bytes | None = None) -> tuple[Path, Path]:
    """Мини-чекаут для хука (тот же состав, что mini_checkout в test_hooks_contract)."""
    root = tmp_path / "agents"
    home = tmp_path / "home"
    (root / "hooks").mkdir(parents=True)
    (root / "install").mkdir()
    (root / "adapters").mkdir()
    (root / "orchestration").mkdir()
    (home / ".claude").mkdir(parents=True)
    shutil.copy2(HOOK, root / "hooks" / "instructions_check.py")
    for f in (REPO / "install").glob("*.py"):
        shutil.copy2(f, root / "install" / f.name)
    for f in (REPO / "orchestration").glob("*.py"):
        shutil.copy2(f, root / "orchestration" / f.name)
    (root / "CANON.md").write_text("# CANON\n")
    (root / "manifest.yaml").write_text(manifest_yaml)
    if isinstance(private, bytes):
        (root / "manifest.private.yaml").write_bytes(private)
    elif private is not None:
        (root / "manifest.private.yaml").write_text(private)
    return root, home


def run_hook(root: Path, home: Path, env_extra: dict | None = None) -> tuple[subprocess.CompletedProcess, str]:
    env = {**os.environ, "HOME": str(home), "AGENTS_HOME": str(root)}
    env.pop("XDG_STATE_HOME", None)
    env.pop("HW_SPLIT_SIDE", None)  # сторона задаётся явно в тесте, не наследуется
    env.update(env_extra or {})
    r = subprocess.run([sys.executable, str(root / "hooks" / "instructions_check.py")],
                       input='{"source": "CANON.md"}', capture_output=True, text=True,
                       timeout=30, env=env)
    log = home / ".local" / "state" / "hollywool-agents" / "instructions-check.log"
    return r, log.read_text() if log.exists() else ""


def hook_manifest(check_in_private: bool = False) -> tuple[str, str | None]:
    def sha(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    # manifest-io обязан быть в manifest.yaml: хук сверяет его до импорта модуля
    io = (f"  - name: manifest-io\n    path: install/manifest_io.py\n    kind: own\n    version: \"2\"\n"
          f"    sha256: {sha(REPO / 'install' / 'manifest_io.py')}\n")
    check = (f"  - name: instructions-check\n    path: hooks/instructions_check.py\n    kind: own\n    version: \"1\"\n"
             f"    sha256: {sha(HOOK)}\n")
    core = (f"  - name: instructions-core\n    path: install/instructions.py\n    kind: own\n    version: \"1\"\n"
            f"    sha256: {sha(REPO / 'install' / 'instructions.py')}\n")
    if check_in_private:
        return f"hooks:\n{io}{core}", f"hooks:\n{check}"
    return f"hooks:\n{io}{check}{core}", None


@pytest.mark.parametrize("case", ["duplicate-path", "duplicate-sha", "duplicate-name", "substring",
                                  "comment", "quotes", "crlf", "no-path", "orphan-list", "orphan-field",
                                  "unindented-field", "quoted-key", "nested-field", "broken-quote",
                                  "duplicate-section", "quoted-section", "extra-quote"])
def test_manifest_readers_agree_on_adversarial_input(tmp_path, case):
    import importlib.util
    import manifest_io

    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    base = f"- name: manifest-io\n  path: data/thing.txt\n  sha256: {THING_SHA}\n"
    variants = {
        "duplicate-path": base + "  path: data/thing.txt\n",
        "duplicate-sha": base + f"  sha256: {THING_SHA}\n",
        "duplicate-name": base + base,
        "substring": base + base.replace("manifest-io", "manifest-io-old"),
        "comment": "# - name: fake\n#   path: missing\n" + base,
        "quotes": base.replace("data/thing.txt", "'data/thing.txt'").replace(THING_SHA, f'"{THING_SHA}"'),
        "crlf": base.replace("\n", "\r\n"),
        "no-path": base.replace("  path: data/thing.txt\n", ""),
        "orphan-list": "- path: data/thing.txt\n  sha256: " + THING_SHA + "\n",
        "orphan-field": "  path: data/thing.txt\n" + base,
        "unindented-field": "path: data/thing.txt\n" + base,
        "quoted-key": '"path":\n' + base,
        "nested-field": base.replace("  sha256:", "    sha256:"),
        "broken-quote": base.replace(THING_SHA, '"' + THING_SHA),
        "duplicate-section": "items:\n" + base + "items:\n" + base.replace("manifest-io", "other"),
        "quoted-section": 'items:\n' + base + '"items":\n' + base.replace("manifest-io", "other"),
        "extra-quote": base.replace(THING_SHA, '""' + THING_SHA + '"'),
    }
    text = variants[case]
    root = gate_repo(tmp_path, snapshot=True, manifest=text)
    result = run_gate(root, {"HW_SPLIT_SIDE": "public"})
    invalid = case.startswith("duplicate-") or case.startswith("orphan-") or case in (
        "unindented-field", "quoted-key", "nested-field", "broken-quote", "duplicate-section",
        "quoted-section", "extra-quote")
    assert (result.returncode != 0) == (invalid or case == "no-path"), result.stdout + result.stderr

    sys.path.insert(0, str(REPO / "tools"))
    try:
        import hw_merge
        hook = load("manifest_hook_test", HOOK)
    finally:
        sys.path.pop(0)
    readers = (manifest_io.parse_entries, hw_merge.parse_entries, hook._parse_entries)
    if invalid:
        for reader in readers:
            with pytest.raises(ValueError):
                reader(text)
    else:
        entries = [reader(text) for reader in readers]
        assert entries[0] == entries[1] == entries[2]
        if case != "no-path":
            assert f"({len(entries[0])} записей)" in result.stdout
        assert [e["name"] for e in entries[0]] == (
            ["manifest-io", "manifest-io-old"] if case == "substring" else ["manifest-io"])


# --- гейт manifest_sha.py -----------------------------------------------------------------------


def test_gate_closed_repo_without_private_manifest_fails(tmp_path):
    """Закрытый репо (нет PUBLIC_SNAPSHOT) обязан иметь manifest.private.yaml."""
    root = gate_repo(tmp_path)
    r = run_gate(root)
    assert r.returncode == 1
    assert "manifest.private.yaml отсутствует в закрытом репо" in r.stdout


def test_gate_public_snapshot_without_private_is_ok(tmp_path):
    """Открытая копия: HW_SPLIT_SIDE=public, PUBLIC_SNAPSHOT есть, закрытого файла нет — код 0."""
    root = gate_repo(tmp_path, snapshot=True)
    r = run_gate(root, {"HW_SPLIT_SIDE": "public"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "manifest.yaml" in r.stdout


def test_gate_public_snapshot_rejects_private_manifest(tmp_path):
    """При HW_SPLIT_SIDE=public закрытого манифеста быть не должно."""
    root = gate_repo(tmp_path, snapshot=True, private=PRIVATE_YAML)
    (root / "models.yaml").write_bytes(b"registry\n")
    r = run_gate(root, {"HW_SPLIT_SIDE": "public"})
    assert r.returncode == 1
    assert "закрытый манифест в открытой копии" in r.stdout




def test_gate_checks_sha_of_private_entry(tmp_path):
    """Гейт сверяет SHA и закрытых записей: подменённые байты models.yaml — код 1 с именем."""
    root = gate_repo(tmp_path, private=PRIVATE_YAML, models_bytes=b"tampered\n")
    r = run_gate(root)
    assert r.returncode == 1
    assert "model-registry-data" in r.stdout


def test_gate_wrong_sha_in_private_names_entry(tmp_path):
    root = gate_repo(tmp_path, private=PRIVATE_YAML, models_bytes=b"registry\n")
    # портим только sha256 записи закрытого манифеста
    private = (root / "manifest.private.yaml").read_text(encoding="utf-8")
    (root / "manifest.private.yaml").write_text(private.replace(MODELS_SHA, "0" * 64))
    r = run_gate(root)
    assert r.returncode == 1
    assert "model-registry-data" in r.stdout


def test_gate_duplicate_name_across_files_fails(tmp_path):
    """Одно имя в двух файлах (или дважды в одном) — ошибка с понятным текстом."""
    dup = MANIFEST_YAML.replace("path: data/thing.txt", "path: data/other.txt")
    root = gate_repo(tmp_path, private=dup)
    (root / "data" / "other.txt").write_bytes(b"payload\n")
    r = run_gate(root)
    assert r.returncode == 1
    assert "повторено" in r.stdout and "thing" in r.stdout


# --- правило стороны HW_SPLIT_SIDE (круг 2) -----------------------------------------------------


def test_gate_private_side_marker_in_closed_tree_fails(tmp_path):
    """(а) HW_SPLIT_SIDE=private, маркер в корне, закрытого файла нет — код 1."""
    root = gate_repo(tmp_path, snapshot=True)
    r = run_gate(root, {"HW_SPLIT_SIDE": "private"})
    assert r.returncode == 1
    assert "маркер открытой копии в закрытом дереве" in r.stdout


def test_gate_private_side_marker_file_and_symlink_fail(tmp_path):
    """(b) private: маркер-файл и отдельно маркер-симлинк в корне — код 1."""
    marker = gate_repo(tmp_path / "file", snapshot=True)
    r = run_gate(marker, {"HW_SPLIT_SIDE": "private"})
    assert r.returncode == 1 and "маркер открытой копии в закрытом дереве" in r.stdout
    link = gate_repo(tmp_path / "link")
    os.symlink("manifest.yaml", link / "PUBLIC_SNAPSHOT")
    r = run_gate(link, {"HW_SPLIT_SIDE": "private"})
    assert r.returncode == 1 and "маркер открытой копии в закрытом дереве" in r.stdout


def test_gate_no_variable_fake_marker_is_not_public(tmp_path):
    """(c) переменной нет: подложный маркер ничего не включает, закрытого файла нет — код 1.
    Отсутствие переменной открытую сторону не доказывает."""
    root = gate_repo(tmp_path, snapshot=True)
    r = run_gate(root)  # HW_SPLIT_SIDE убрана
    assert r.returncode == 1
    assert "маркер открытой копии в закрытом дереве" in r.stdout


def test_gate_unknown_side_fails(tmp_path):
    """(d) HW_SPLIT_SIDE с посторонним значением — код 1, неизвестная сторона."""
    root = gate_repo(tmp_path, private=PRIVATE_YAML, models_bytes=b"registry\n")
    r = run_gate(root, {"HW_SPLIT_SIDE": "staging"})
    assert r.returncode == 1
    assert "неизвестное HW_SPLIT_SIDE" in r.stdout


def test_gate_public_side_without_marker_fails(tmp_path):
    """(e) public без маркера — код 1: открытую сторону обязан доказывать обычный файл."""
    root = gate_repo(tmp_path)
    r = run_gate(root, {"HW_SPLIT_SIDE": "public"})
    assert r.returncode == 1
    assert "HW_SPLIT_SIDE=public" in r.stdout and "PUBLIC_SNAPSHOT" in r.stdout


def test_gate_public_side_marker_with_private_manifest_fails(tmp_path):
    """(f) public: маркер есть, но manifest.private.yaml присутствует — код 1."""
    root = gate_repo(tmp_path, snapshot=True, private=PRIVATE_YAML)
    r = run_gate(root, {"HW_SPLIT_SIDE": "public"})
    assert r.returncode == 1
    assert "закрытый манифест в открытой копии (HW_SPLIT_SIDE=public)" in r.stdout


def test_gate_private_side_success_with_and_without_variable(tmp_path):
    """Успех: private с закрытым файлом и без маркера — код 0, с переменной и без неё."""
    root = gate_repo(tmp_path, private=PRIVATE_YAML, models_bytes=b"registry\n")
    r = run_gate(root, {"HW_SPLIT_SIDE": "private"})
    assert r.returncode == 0, r.stdout
    r = run_gate(root)  # нет переменной — сторона private
    assert r.returncode == 0, r.stdout


def test_gate_public_side_success(tmp_path):
    """Успех: public с маркером и без закрытого файла — код 0."""
    root = gate_repo(tmp_path, snapshot=True)
    r = run_gate(root, {"HW_SPLIT_SIDE": "public"})
    assert r.returncode == 0, r.stdout + r.stderr


# --- хук instructions_check.py ------------------------------------------------------------------


def test_hook_entry_in_private_manifest_passes(tmp_path):
    """Запись хука лежит в manifest.private.yaml и верна — provenance проходит."""
    manifest_yaml, private = hook_manifest(check_in_private=True)
    root, home = hook_checkout(tmp_path, manifest_yaml=manifest_yaml, private=private)
    r, log = run_hook(root, home)
    assert r.returncode == 0 and r.stdout == ""
    assert "Traceback" not in r.stderr
    assert "не считается доверенной" not in log, log


def test_hook_unreadable_private_manifest_refuses(tmp_path):
    """manifest.private.yaml есть, но не читается (битая кодировка) — отказ, как для manifest.yaml."""
    manifest_yaml, private = hook_manifest()
    root, home = hook_checkout(tmp_path, manifest_yaml=manifest_yaml,
                               private=b"\xff\xfe\x00broken")
    r, log = run_hook(root, home)
    assert r.returncode == 0 and r.stdout == ""
    assert "не считается доверенной" in log
    assert "не читается" in log
    assert not (root / ".contour-state.json").exists(), "check выполнился при нечитаемом private"


def test_hook_closed_repo_without_private_refuses(tmp_path):
    """Закрытый репо без manifest.private.yaml — отказ по правилу признака."""
    manifest_yaml, private = hook_manifest()
    root, home = hook_checkout(tmp_path, manifest_yaml=manifest_yaml)
    r, log = run_hook(root, home)
    assert r.returncode == 0 and r.stdout == ""
    assert "manifest.private.yaml отсутствует в закрытом репо" in log
    assert "не считается доверенной" in log


def test_hook_no_variable_fake_marker_refuses(tmp_path):
    """(с) для хука: переменной нет, подложный маркер в корне, закрытого файла нет —
    provenance отказывает: маркер без явного public ничего не включает."""
    manifest_yaml, private = hook_manifest()
    root, home = hook_checkout(tmp_path, manifest_yaml=manifest_yaml)
    (root / "PUBLIC_SNAPSHOT").write_text("подложный маркер\n")
    r, log = run_hook(root, home)  # HW_SPLIT_SIDE убрана
    assert r.returncode == 0 and r.stdout == ""
    assert "маркер открытой копии в закрытом дереве" in log
    assert "не считается доверенной" in log
    assert not (root / ".contour-state.json").exists(), "check выполнился при подложном маркере"


def test_hook_private_side_marker_refuses(tmp_path):
    """Явный private с маркером в корне (симлинк) — provenance отказывает."""
    manifest_yaml, private = hook_manifest()
    root, home = hook_checkout(tmp_path, manifest_yaml=manifest_yaml)
    os.symlink("manifest.yaml", root / "PUBLIC_SNAPSHOT")
    r, log = run_hook(root, home, {"HW_SPLIT_SIDE": "private"})
    assert r.returncode == 0 and r.stdout == ""
    assert "маркер открытой копии в закрытом дереве" in log
    assert "не считается доверенной" in log


def test_hook_private_side_success(tmp_path):
    """Успех private в хуке: закрытый файл есть (непустой, круг 3 п. 4), маркера нет —
    provenance проходит."""
    manifest_yaml, private = hook_manifest()
    root, home = hook_checkout(tmp_path, manifest_yaml=manifest_yaml, private=minimal_private())
    r, log = run_hook(root, home)
    assert r.returncode == 0 and r.stdout == ""
    assert "не считается доверенной" not in log, log




@pytest.mark.parametrize("entry", ["manifest-io-old", "# - name: manifest-io"])
def test_hook_does_not_exec_io_for_substring_or_commented_name(tmp_path, entry):
    marker = tmp_path / "ran"
    code = f"open({str(marker)!r}, 'w').write('x')\n"
    digest = hashlib.sha256(code.encode()).hexdigest()
    name_line = entry if entry.startswith("#") else f"- name: {entry}"
    manifest = f"{name_line}\n  sha256: {digest}\n"
    root, home = hook_checkout(tmp_path, manifest_yaml=manifest, private="")
    (root / "install" / "manifest_io.py").write_text(code)
    _, log = run_hook(root, home)
    assert not marker.exists()
    assert "не считается доверенной" in log


@pytest.mark.parametrize("name", ["instructions-check", "instructions-core"])
def test_hook_rejects_mismatched_entry_path(tmp_path, name):
    manifest, _ = hook_manifest()
    right = {"instructions-check": "hooks/instructions_check.py",
             "instructions-core": "install/instructions.py"}[name]
    manifest = manifest.replace(f"- name: {name}\n    path: {right}\n", f"- name: {name}\n    path: wrong.py\n")
    assert "path: wrong.py" in manifest
    root, home = hook_checkout(tmp_path, manifest_yaml=manifest, private=minimal_private())
    _, log = run_hook(root, home)
    assert "неверный path" in log


def test_hook_package_shadowing_core_is_not_executed(tmp_path):
    manifest, _ = hook_manifest()
    root, home = hook_checkout(tmp_path, manifest_yaml=manifest, private=minimal_private())
    marker = tmp_path / "core-package-ran"
    pkg = root / "install" / "instructions"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    _, log = run_hook(root, home)
    assert not marker.exists()
    assert "не считается доверенной" not in log


def test_hook_rejects_mismatched_checked_io_parser(tmp_path):
    manifest, _ = hook_manifest()
    root, home = hook_checkout(tmp_path, manifest_yaml=manifest, private="")
    io = root / "install" / "manifest_io.py"
    io.write_text(io.read_text() + "\nparse_entries = lambda text: []\n")
    new_sha = hashlib.sha256(io.read_bytes()).hexdigest()
    lines = manifest.splitlines()
    index = next(i for i, line in enumerate(lines) if "- name: manifest-io" in line)
    sha_line = next(i for i in range(index + 1, len(lines)) if "sha256:" in lines[i])
    lines[sha_line] = f"    sha256: {new_sha}"
    (root / "manifest.yaml").write_text("\n".join(lines) + "\n")
    _, log = run_hook(root, home)
    assert "разбор манифеста не совпадает" in log


# --- manifest-io: сверка до импорта ------------------------------------------------------------


def test_hook_tampered_manifest_io_refuses_before_import(tmp_path):
    """Третья исполняемая часть: изменённый install/manifest_io.py — хук отказывает,
    причём ДО импорта модуля (подменённый код не исполняется). Живой манифест репозитория
    содержит запись manifest-io с верным SHA; правка байт модуля её ломает."""
    root, home = hook_checkout(tmp_path, manifest_yaml=(REPO / "manifest.yaml").read_text(encoding="utf-8"),
                               private="")
    io = root / "install" / "manifest_io.py"
    io.write_text(io.read_text(encoding="utf-8") + "\n# tampered\n")
    r, log = run_hook(root, home)
    assert r.returncode == 0 and r.stdout == ""
    assert "manifest_io.py: SHA не совпадает" in log and "не считается доверенной" in log
    assert not (root / ".contour-state.json").exists(), "check выполнился с подменённым manifest_io"


def test_hook_manifest_io_entry_missing_refuses(tmp_path):
    """Записи manifest-io нет в manifest.yaml — отказ до импорта."""
    root, home = hook_checkout(tmp_path, manifest_yaml=(REPO / "manifest.yaml").read_text(encoding="utf-8")
                               .split("  - name: manifest-io")[0], private="")
    r, log = run_hook(root, home)
    assert r.returncode == 0 and r.stdout == ""
    assert "запись manifest-io отсутствует" in log
    assert "не считается доверенной" in log


# --- круг 2 ревью Codex #902 ------------------------------------------------------------------


def test_gate_private_manifest_without_entries_fails(tmp_path):
    """Закрытый манифест без записей — гейт падает (п. 1: обнулённый закрытый файл)."""
    root = gate_repo(tmp_path, private="orchestration:\n")
    r = run_gate(root, {"HW_SPLIT_SIDE": "private"})
    assert r.returncode == 1, r.stdout + r.stderr
    assert "manifest.private.yaml без записей" in r.stdout


def test_gate_private_manifest_dangling_symlink_fails(tmp_path):
    """manifest.private.yaml — симлинк на отсутствующий файл: ошибка, не ноль записей (п. 2)."""
    root = gate_repo(tmp_path)
    (root / "manifest.private.yaml").symlink_to("missing.yaml")
    r = run_gate(root, {"HW_SPLIT_SIDE": "private"})
    assert r.returncode != 0, r.stdout + r.stderr
    assert "не обычный файл" in r.stdout + r.stderr


def test_hook_package_shadowing_manifest_io_is_not_executed(tmp_path):
    """Пакет install/manifest_io/__init__.py рядом с проверенным файлом не исполняется:
    хук исполняет ровно сверенные байты (п. 4)."""
    manifest_yaml, private = hook_manifest()
    root, home = hook_checkout(tmp_path, manifest_yaml=manifest_yaml, private=minimal_private())
    marker = tmp_path / "package-ran"
    pkg = root / "install" / "manifest_io"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(f"open({str(marker)!r}, 'w').write('x')\n"
                                     "class ManifestRuleError(Exception): pass\n"
                                     "def read_manifest_texts(root): return '', None\n")
    r, log = run_hook(root, home)
    assert r.returncode == 0 and r.stdout == ""
    assert not marker.exists(), "исполнился пакет manifest_io вместо проверенного файла"


def test_hook_manifest_io_entry_without_path_refuses(tmp_path):
    """Запись manifest-io без path хук не принимает: гейт такую запись отклоняет, читатели
    должны совпадать (вывод ревью terra-pi по #902)."""
    manifest_yaml, _ = hook_manifest()
    manifest_yaml = manifest_yaml.replace("    path: install/manifest_io.py\n", "", 1)
    root, home = hook_checkout(tmp_path, manifest_yaml=manifest_yaml, private="")
    r, log = run_hook(root, home)
    assert r.returncode == 0 and r.stdout == ""
    assert "manifest-io: неверный path" in log and "не считается доверенной" in log


# --- круг 3 ревью #902: находки 3–7 — один класс, три читателя, один вердикт ---------------------


def _write_case_tree(root: Path, pub, priv, files: dict, links: dict,
                     *, install=(), hooks=()) -> None:
    """Дерево одного набора манифестов: files — {относительный путь: bytes},
    links — {относительный путь: цель симлинка}; текст манифеста может быть bytes."""
    (root / "install").mkdir(parents=True)
    (root / "hooks").mkdir()
    for src in install:
        shutil.copy2(src, root / "install" / src.name)
    for src in hooks:
        shutil.copy2(src, root / "hooks" / src.name)
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    (root / "CANON.md").write_bytes(b"# CANON\n")
    for rel, target in links.items():
        path = root / rel
        if path.exists() or path.is_symlink():
            path.unlink()
        os.symlink(target, path)
    for name, text in (("manifest.yaml", pub), ("manifest.private.yaml", priv)):
        if text is None or name in links:
            continue
        (root / name).write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))


def _case_texts(case: str):
    """Один набор манифестов на все три читателя: (public, private, files, links).
    'good' принимают все, остальные обязаны отказывать все три (находки 3–7 круга 3)."""
    pub, _ = hook_manifest()
    priv = PRIVATE_YAML
    files = {"data/thing.txt": b"payload\n", "models.yaml": b"registry\n"}
    links: dict[str, str] = {}
    if case == "good":
        return pub, priv, files, links
    if case == "dot-path":
        priv = priv.replace("path: models.yaml", "path: ./models.yaml")
    elif case == "dotdot-path":
        priv = priv.replace("path: models.yaml", "path: ../models.yaml")
    elif case == "abs-path":
        priv = priv.replace("path: models.yaml", "path: /models.yaml")
    elif case == "backslash-path":
        priv = priv.replace("path: models.yaml", "path: data\\models.yaml")
    elif case == "symlink-target":
        del files["models.yaml"]
        links["models.yaml"] = "data/thing.txt"
    elif case == "symlink-manifest":
        files["manifest.real"] = pub.encode("utf-8")
        links["manifest.yaml"] = "manifest.real"
    elif case == "empty-private":
        priv = "orchestration:\n"
    elif case == "bad-utf8-public":
        pub = b"skills:\n  - name: manifest-io\n    path: install/manifest_io.py\n    sha256: \xff\n"
    elif case == "io-in-private":
        lines = pub.splitlines(keepends=True)
        start = next(i for i, l in enumerate(lines) if "name: manifest-io" in l)
        end = next((i for i in range(start + 1, len(lines))
                    if lines[i].lstrip().startswith("- name:")), len(lines))
        io_text = "".join(lines[start:end])
        pub = "".join(lines[:start] + lines[end:])
        priv = ("orchestration:\n" + io_text
                + "  - name: model-registry-data\n    path: models.yaml\n    kind: own\n"
                + f'    sha256: "{MODELS_SHA}"\n')
    elif case == "requote":
        priv = priv.replace('"' + MODELS_SHA + '"', '"' + MODELS_SHA + '""')
    else:
        raise AssertionError(f"неизвестный кейс {case}")
    return pub, priv, files, links


def _merge_case_repo(root: Path, pub, priv, files: dict, links: dict) -> tuple[Path, str]:
    """Мини-репо для hw-merge: доверенный код (гейт + manifest_io) в origin/main,
    набор кейса (манифесты, файлы, симлинки) — в head ветки feat."""
    def git(*args):
        return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True,
                              text=True).stdout.strip()

    root.mkdir(parents=True)
    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    (root / ".github" / "checks").mkdir(parents=True)
    (root / "install").mkdir()
    (root / "hooks").mkdir()
    shutil.copy2(GATE, root / ".github" / "checks" / "manifest_sha.py")
    for name in ("manifest_io.py", "instructions.py"):
        shutil.copy2(REPO / "install" / name, root / "install" / name)
    shutil.copy2(HOOK, root / "hooks" / "instructions_check.py")
    git("add", "-A")
    git("commit", "-qm", "trusted code")
    git("update-ref", "refs/remotes/origin/main", git("rev-parse", "HEAD"))
    git("checkout", "-q", "-b", "feat")
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    (root / "CANON.md").write_bytes(b"# CANON\n")
    git("add", "-A")
    git("commit", "-qm", "case files")
    for rel, target in links.items():
        path = root / rel
        if path.exists() or path.is_symlink():
            path.unlink()
        os.symlink(target, path)
    for name, text in (("manifest.yaml", pub), ("manifest.private.yaml", priv)):
        if text is None or name in links:
            continue
        (root / name).write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    git("add", "-A")
    git("commit", "-qm", "case manifests")
    return root, git("rev-parse", "HEAD")


def _get_hw_merge():
    import importlib.util
    spec = importlib.util.spec_from_file_location("hw_merge_matrix", REPO / "tools" / "hw_merge.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hw_merge_matrix"] = mod  # dataclasses решают __module__ через sys.modules
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("case", ["good", "dot-path", "dotdot-path", "abs-path", "backslash-path",
                                  "symlink-target", "symlink-manifest", "empty-private",
                                  "bad-utf8-public", "io-in-private", "requote"])
def test_three_readers_give_same_verdict(tmp_path, case):
    """Находки 3–7 круга 3 #902 — один класс: гейт CI, хук и hw-merge дают одинаковый
    вердикт на одном наборе манифестов: неканоничный path (./, ../, абсолютный, обратные
    слэши, симлинк на файл), симлинк manifest.yaml, пустой закрытый манифест, битый UTF-8,
    повторная кавычка, запись manifest-io не на своём месте."""
    hw_merge = _get_hw_merge()
    pub, priv, files, links = _case_texts(case)
    gate_root = tmp_path / "gate"
    _write_case_tree(gate_root, pub, priv, files, links,
                     install=[REPO / "install" / "manifest_io.py", REPO / "install" / "instructions.py"],
                     hooks=[HOOK])
    g = run_gate(gate_root)
    gate_refuse = g.returncode != 0

    if isinstance(pub, bytes):
        hook_root, home = hook_checkout(tmp_path / "hook", manifest_yaml="placeholder", private=priv)
        (hook_root / "manifest.yaml").write_bytes(pub)
    else:
        hook_root, home = hook_checkout(tmp_path / "hook", manifest_yaml=pub, private=priv)
    for rel, data in files.items():
        (hook_root / rel).parent.mkdir(parents=True, exist_ok=True)
        (hook_root / rel).write_bytes(data)
    for rel, target in links.items():
        path = hook_root / rel
        if path.exists() or path.is_symlink():
            path.unlink()
        os.symlink(target, path)
    r, log = run_hook(hook_root, home)
    hook_refuse = r.returncode != 0 or "Traceback" in r.stderr or "не считается доверенной" in log

    mroot, head = _merge_case_repo(tmp_path / "mrepo", pub, priv, files, links)
    ok, reasons, _notes, _base = hw_merge.check_private_manifest(mroot, head)
    merge_refuse = not ok

    details = (g.stdout + g.stderr, log or r.stderr, "; ".join(reasons))
    refuse = case != "good"
    assert gate_refuse == refuse, f"гейт: {details[0]}"
    assert hook_refuse == refuse, f"хук: {details[1]}"
    assert merge_refuse == refuse, f"hw-merge: {details[2]}"


def test_hook_run_through_symlinked_root_does_not_crash(tmp_path):
    """Находка 1 круга 3: хук запущен через симлинк на чекаут — ROOT резолвится от файла
    хука, и path.relative_to(ROOT) не падает ValueError с кодом 1."""
    manifest_yaml, _ = hook_manifest()
    root, home = hook_checkout(tmp_path, manifest_yaml=manifest_yaml, private=minimal_private())
    link = tmp_path / "link-to-agents"
    os.symlink(root, link)
    env = {**os.environ, "HOME": str(home), "AGENTS_HOME": str(root)}
    env.pop("XDG_STATE_HOME", None)
    env.pop("HW_SPLIT_SIDE", None)
    r = subprocess.run([sys.executable, str(link / "hooks" / "instructions_check.py")],
                       input='{"source": "CANON.md"}', capture_output=True, text=True,
                       timeout=30, env=env)
    log = home / ".local" / "state" / "hollywool-agents" / "instructions-check.log"
    log_text = log.read_text() if log.exists() else ""
    assert r.returncode == 0, r.stderr
    assert "Traceback" not in r.stderr, r.stderr
    assert "не считается доверенной" not in log_text, log_text


def test_hook_bad_utf8_public_manifest_refuses_without_traceback(tmp_path):
    """Находка 5 круга 3: битый UTF-8 в manifest.yaml — отказ в журнале, не трейсбек."""
    manifest_yaml, _ = hook_manifest()
    root, home = hook_checkout(tmp_path, manifest_yaml=manifest_yaml, private=minimal_private())
    (root / "manifest.yaml").write_bytes(
        b"hooks:\n  - name: manifest-io\n    path: install/manifest_io.py\n    sha256: \xff\xfe\n")
    r, log = run_hook(root, home)
    assert r.returncode == 0 and r.stdout == ""
    assert "Traceback" not in r.stderr, r.stderr
    assert "не считается доверенной" in log
    assert "не читается" in log


def test_gate_rejects_symlink_dir_prefix(tmp_path):
    """Промежуточный каталог-симлинк (data -> real_dir при path: data/thing.txt) — отказ."""
    root = gate_repo(tmp_path, private=PRIVATE_YAML, models_bytes=b"registry\n")
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    (real_dir / "thing.txt").write_bytes((root / "data" / "thing.txt").read_bytes())
    shutil.rmtree(root / "data")
    os.symlink(real_dir, root / "data")
    r = run_gate(root)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "симлинк" in r.stdout


def test_hook_rejects_symlink_manifest_io_before_exec(tmp_path):
    """Симлинк install/manifest_io.py — отказ до exec (код модуля не исполняется)."""
    marker = tmp_path / "executed.txt"
    payload = f"from pathlib import Path\nPath({str(marker)!r}).write_text('pwned')\n".encode()
    payload_sha = hashlib.sha256(payload).hexdigest()
    manifest_yaml, _ = hook_manifest()
    io_sha = hashlib.sha256((REPO / "install" / "manifest_io.py").read_bytes()).hexdigest()
    manifest_yaml = manifest_yaml.replace(io_sha, payload_sha)
    root, home = hook_checkout(tmp_path / "case", manifest_yaml=manifest_yaml, private=minimal_private())
    ext = tmp_path / "evil_manifest_io.py"
    ext.write_bytes(payload)
    (root / "install" / "manifest_io.py").unlink()
    os.symlink(ext, root / "install" / "manifest_io.py")
    r, log = run_hook(root, home)
    assert not marker.exists(), "manifest_io.py исполнился несмотря на симлинк"
    assert r.returncode == 0 and r.stdout == ""
    assert "не считается доверенной" in log
    assert "симлинк" in log
