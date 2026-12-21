import importlib.machinery
import importlib.util
import os
from pathlib import Path
import subprocess

import pytest


@pytest.fixture
def updater(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HW_RUN_LINK", str(tmp_path / "bin" / "hw-run"))
    monkeypatch.setenv("HW_RUN_RELEASES", str(tmp_path / "releases"))
    script = Path(__file__).resolve().parents[1] / "bin" / "hw-update"
    loader = importlib.machinery.SourceFileLoader("hw_update_review", str(script))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module, module.Updater(tmp_path)


def executable(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(0o755)


def test_health_only_help_and_timeout(updater, tmp_path, monkeypatch):
    module, instance = updater
    marker = tmp_path / "marker"
    binary = tmp_path / "rel" / "bin" / "hw-run"
    executable(binary, f'#!/bin/sh\n[ "$1" = --help ] && exit 0\ntouch "{marker}"\nexit 1\n')
    assert instance.healthy(binary)
    assert not marker.exists()
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 30)
    monkeypatch.setattr(module.subprocess, "run", timeout)
    assert not instance.healthy(binary)


@pytest.mark.parametrize("kind", ["writable", "symlink"])
def test_unsafe_ancestor_refused(updater, tmp_path, kind):
    module, _ = updater
    parent = tmp_path / "parent"
    parent.mkdir()
    if kind == "writable":
        parent.chmod(0o777)
        path = parent
    else:
        path = tmp_path / "alias"
        path.symlink_to(parent, target_is_directory=True)
    with pytest.raises(module.StepFail, match="небезопасн"):
        module._safe_dir(path)


def test_race_regular_file_is_preserved(updater, tmp_path):
    module, instance = updater
    link = tmp_path / "bin" / "hw-run"
    link.parent.mkdir()
    link.write_text("keep")
    with pytest.raises(module.StepFail, match="обычный файл"):
        instance.switch_link(link, tmp_path / "release", "")
    assert link.read_text() == "keep"
    assert not list(link.parent.glob(".hw-run-link-*"))


@pytest.mark.parametrize("old_ok", [True, False])
def test_rollback_is_checked(updater, tmp_path, old_ok):
    module, instance = updater
    link = tmp_path / "bin" / "hw-run"
    link.parent.mkdir()
    old = tmp_path / "oldrel" / "bin" / "hw-run"
    executable(old, "#!/bin/sh\nexit " + ("0" if old_ok else "1") + "\n")
    link.symlink_to(old)
    release = tmp_path / "new"
    executable(release / "bin" / "hw-run", "#!/bin/sh\nexit 1\n")
    with pytest.raises(module.StepFail) as error:
        instance.switch_link(link, release, str(old))
    assert os.readlink(link) == str(old)
    assert ("восстановлена и проверена" if old_ok else "проверка упала — разбери руками") in str(error.value)
    assert not list(link.parent.glob(".hw-run-link-*"))


def test_failed_bootstrap_output_only_in_private_log(updater, tmp_path, monkeypatch, capsys):
    module, instance = updater
    script = tmp_path / "bootstrap"
    script.write_text("echo fictional-secret-value >&2\nexit 3\n")
    monkeypatch.setenv("HW_UPDATE_BOOTSTRAP", str(script))
    with pytest.raises(module.StepFail) as error:
        instance.step_bootstrap()
    instance.fail_step("bootstrap", str(error.value))
    output = capsys.readouterr().out
    assert "fictional-secret-value" not in output
    logs = list((tmp_path / "state" / "hw-update").glob("fail-*-bootstrap.log"))
    assert len(logs) == 1
    assert "fictional-secret-value" in logs[0].read_text()
    assert logs[0].stat().st_mode & 0o777 == 0o600


def test_fast_path_checks_link_dir_before_running(updater, tmp_path):
    module, instance = updater
    marker = tmp_path / "ran"
    release = tmp_path / "releases" / "r1"
    executable(release / "bin" / "hw-run", f'#!/bin/sh\ntouch "{marker}"\nexit 0\n')
    link = tmp_path / "bin" / "hw-run"
    link.parent.mkdir()
    link.symlink_to(release / "bin" / "hw-run")
    link.parent.chmod(0o777)
    try:
        with pytest.raises(module.StepFail, match="небезопасн"):
            instance.step_hw_run()
    finally:
        link.parent.chmod(0o755)
    assert not marker.exists()


def test_interrupt_after_publish_rolls_back(updater, tmp_path, monkeypatch):
    module, instance = updater
    link = tmp_path / "bin" / "hw-run"
    link.parent.mkdir()
    old = tmp_path / "oldrel" / "bin" / "hw-run"
    executable(old, "#!/bin/sh\nexit 0\n")
    link.symlink_to(old)
    release = tmp_path / "new"
    executable(release / "bin" / "hw-run", "#!/bin/sh\nexit 0\n")
    calls = []
    def interrupted(path):
        calls.append(path)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return True
    monkeypatch.setattr(instance, "healthy", interrupted)
    with pytest.raises(module.StepFail, match="восстановлена и проверена"):
        instance.switch_link(link, release, str(old))
    assert os.readlink(link) == str(old)
    assert not list(link.parent.glob(".hw-run-link-*"))


def test_rollback_skips_foreign_link(updater, tmp_path, monkeypatch):
    module, instance = updater
    link = tmp_path / "bin" / "hw-run"
    link.parent.mkdir()
    old = tmp_path / "oldrel" / "bin" / "hw-run"
    executable(old, "#!/bin/sh\nexit 0\n")
    link.symlink_to(old)
    release = tmp_path / "new"
    executable(release / "bin" / "hw-run", "#!/bin/sh\nexit 0\n")
    foreign = tmp_path / "foreign"
    def someone_switched(path):
        link.unlink()
        link.symlink_to(foreign)
        return False
    monkeypatch.setattr(instance, "healthy", someone_switched)
    with pytest.raises(module.StepFail, match="кто-то другой"):
        instance.switch_link(link, release, str(old))
    assert os.readlink(link) == str(foreign)


def test_interrupt_right_after_replace_rolls_back(updater, tmp_path, monkeypatch):
    module, instance = updater
    link = tmp_path / "bin" / "hw-run"
    link.parent.mkdir()
    old = tmp_path / "oldrel" / "bin" / "hw-run"
    executable(old, "#!/bin/sh\nexit 0\n")
    link.symlink_to(old)
    release = tmp_path / "new"
    executable(release / "bin" / "hw-run", "#!/bin/sh\nexit 0\n")
    real_replace = os.replace
    def replace_then_interrupt(src, dst):
        real_replace(src, dst)
        if Path(dst) == link and os.readlink(link) != str(old):
            raise KeyboardInterrupt
    monkeypatch.setattr(module.os, "replace", replace_then_interrupt)
    with pytest.raises(module.StepFail, match="восстановлена"):
        instance.switch_link(link, release, str(old))
    assert os.readlink(link) == str(old)


@pytest.mark.parametrize("weak", ["bin_dir", "file"])
def test_fast_path_checks_release_chain(updater, tmp_path, weak):
    module, instance = updater
    marker = tmp_path / "ran"
    release = tmp_path / "releases" / "r1"
    binary = release / "bin" / "hw-run"
    executable(binary, f'#!/bin/sh\ntouch "{marker}"\nexit 0\n')
    link = tmp_path / "bin" / "hw-run"
    link.parent.mkdir()
    link.symlink_to(binary)
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env=env)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-q", "--allow-empty", "-m", "x"], check=True, env=env)
    head = subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], check=True, env=env,
                          capture_output=True, text=True).stdout.strip()
    (release / "RELEASE_SHA").write_text(head + "\n")
    weak_path = binary.parent if weak == "bin_dir" else binary
    weak_path.chmod(0o777)
    try:
        with pytest.raises(module.StepFail, match="небезопасн"):
            instance.step_hw_run()
    finally:
        weak_path.chmod(0o755)
    assert not marker.exists()


def test_rollback_does_not_run_untrusted_old_binary(updater, tmp_path):
    module, instance = updater
    marker = tmp_path / "ran"
    link = tmp_path / "bin" / "hw-run"
    link.parent.mkdir()
    old = tmp_path / "oldrel" / "bin" / "hw-run"
    executable(old, f'#!/bin/sh\ntouch "{marker}"\nexit 0\n')
    old.chmod(0o777)
    link.symlink_to(old)
    release = tmp_path / "new"
    executable(release / "bin" / "hw-run", "#!/bin/sh\nexit 1\n")
    try:
        with pytest.raises(module.StepFail, match="не запускаю"):
            instance.switch_link(link, release, str(old))
    finally:
        old.chmod(0o755)
    assert os.readlink(link) == str(old)
    assert not marker.exists()


@pytest.mark.parametrize("kind", ["module", "escape_link", "inner_link"])
def test_release_tree_is_checked(updater, tmp_path, kind):
    module, _ = updater
    release = tmp_path / "rel"
    binary = release / "bin" / "hw-run"
    executable(binary, "#!/bin/sh\nexit 0\n")
    code = release / "tools" / "hw-run" / "hw_run.py"
    code.parent.mkdir(parents=True)
    code.write_text("print(1)\n")
    assert module.trusted_binary(binary)
    if kind == "module":
        code.chmod(0o666)
    elif kind == "escape_link":
        (release / "tools" / "out").symlink_to(tmp_path)
    else:  # даже ссылка, которая сейчас ведёт внутрь, может пройти через чужую папку
        (release / "tools" / "alias.py").symlink_to(code)
    with pytest.raises(module.StepFail, match="релиз"):
        module.trusted_binary(binary)


def test_unreadable_release_dir_refused(updater, tmp_path):
    module, _ = updater
    release = tmp_path / "rel"
    binary = release / "bin" / "hw-run"
    executable(binary, "#!/bin/sh\nexit 0\n")
    hidden = release / "tools" / "hw-run"
    hidden.mkdir(parents=True)
    (hidden / "hw_run.py").write_text("print(1)\n")
    (hidden / "hw_run.py").chmod(0o666)
    hidden.chmod(0o111)
    try:
        with pytest.raises(module.StepFail, match="не могу прочитать"):
            module.trusted_binary(binary)
    finally:
        hidden.chmod(0o755)


@pytest.mark.parametrize("kind", ["symlink", "text", "fifo", "long"])
def test_release_marker_only_sha(updater, tmp_path, kind):
    module, _ = updater
    release = tmp_path / "hw-run-release-0123abcd-20260101"
    release.mkdir()
    marker = release / "RELEASE_SHA"
    if kind == "symlink":
        secret = tmp_path / "secret.txt"
        secret.write_text("fictional-secret-value\n")
        marker.symlink_to(secret)
    elif kind == "text":
        marker.write_text("fictional-secret-value\n")
    elif kind == "long":
        marker.write_text("a" * 40 + " " * 60 + "fictional-secret-value\n")
    else:
        os.mkfifo(marker)
    # маркер не принят — SHA берётся из имени каталога, секрет не читается
    assert module.release_sha(release) == "0123abcd"


def test_release_marker_valid_sha(updater, tmp_path):
    module, _ = updater
    release = tmp_path / "rel"
    release.mkdir()
    (release / "RELEASE_SHA").write_text("a" * 40 + "\n")
    assert module.release_sha(release) == "a" * 40


@pytest.mark.parametrize("content, expected", [
    (b"a" * 40 + b" " * 60, "a" * 40),        # ровно 100 байт — принимается
    (b"a" * 40 + b" " * 61, "0123abcd"),      # 101 байт — отклоняется
    (b"a" * 40 + b" " * 59 + b"\n", "a" * 40),  # перевод строки на 100-й позиции
    (b"a" * 40 + b" " * 60 + b"\n", "0123abcd"),  # на 101-й — уже больше лимита
    (b"", "0123abcd"),                         # пустой маркер — имя каталога
    (b"a" * 40, "a" * 40),                     # SHA без перевода строки
])
def test_release_marker_size_boundary(updater, tmp_path, content, expected):
    module, _ = updater
    release = tmp_path / "hw-run-release-0123abcd-20260101"
    release.mkdir()
    (release / "RELEASE_SHA").write_bytes(content)
    assert module.release_sha(release) == expected
