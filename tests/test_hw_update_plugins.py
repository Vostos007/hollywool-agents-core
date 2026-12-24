"""Шаг plugins в hw-update: маркетплейс Claude hw-run-tools указывает на релиз.

Фикстура updater повторяет tests/test_hw_update_review.py: HOME и ссылка hw-run
живут во временном каталоге, настоящий ~/.claude не трогается. Все пути и
значения в фикстурах вымышленные.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def updater(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HW_RUN_LINK", str(tmp_path / "bin" / "hw-run"))
    monkeypatch.setenv("HW_RUN_RELEASES", str(tmp_path / "releases"))
    script = Path(__file__).resolve().parents[1] / "bin" / "hw-update"
    loader = importlib.machinery.SourceFileLoader("hw_update_plugins", str(script))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module, module.Updater(tmp_path)


def make_release(tmp_path: Path) -> Path:
    """Релиз hw-run с плагинами внутри и ссылкой ~/.local/bin/hw-run на него."""
    release = tmp_path / "releases" / "hw-run-release-0123abcd-20260101"
    marketplace = release / "tools" / "claude-plugins" / ".claude-plugin"
    marketplace.mkdir(parents=True)
    (marketplace / "marketplace.json").write_text('{"name": "hw-run-tools"}\n',
                                                  encoding="utf-8")
    link = Path(os.environ["HW_RUN_LINK"])
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(release / "bin" / "hw-run")
    return release


def make_release_at(tmp_path: Path, name: str) -> Path:
    """Ещё один релиз с плагинами, без переключения ссылки на него."""
    release = tmp_path / "releases" / name
    marketplace = release / "tools" / "claude-plugins" / ".claude-plugin"
    marketplace.mkdir(parents=True)
    (marketplace / "marketplace.json").write_text('{"name": "hw-run-tools"}\n',
                                                  encoding="utf-8")
    return release


def stable_link(tmp_path: Path) -> Path:
    """Постоянная ссылка <релизы>/hw-run-current, которую переставляет выпуск."""
    return tmp_path / "releases" / "hw-run-current"


def stable_path(tmp_path: Path) -> str:
    return str(stable_link(tmp_path) / "tools" / "claude-plugins")


def old_marketplace(tmp_path: Path) -> str:
    return str(tmp_path / "old-place" / "tools" / "claude-plugins")


def write_claude_files(tmp_path: Path, path: str) -> tuple[Path, Path]:
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({
        "enabledPlugins": {"hw-run@hw-run-tools": True},
        "extraKnownMarketplaces": {"hw-run-tools": {
            "source": {"source": "directory", "path": path}}},
        "model": "opusplan",
    }, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    settings.chmod(0o600)
    known = tmp_path / ".claude" / "plugins" / "known_marketplaces.json"
    known.parent.mkdir(parents=True, exist_ok=True)
    known.write_text(json.dumps({
        "hw-run-tools": {
            "source": {"source": "directory", "path": path},
            "installLocation": path,
            "lastUpdated": "2026-10-31T15:50:51.883Z",
        },
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    known.chmod(0o600)
    return settings, known


def test_plugins_step_points_marketplace_at_release(updater, tmp_path, capsys):
    module, instance = updater
    release = make_release(tmp_path)
    old = old_marketplace(tmp_path)
    settings, known = write_claude_files(tmp_path, old)
    instance.step_plugins()
    new = stable_path(tmp_path)
    sdata = json.loads(settings.read_text(encoding="utf-8"))
    assert sdata["extraKnownMarketplaces"]["hw-run-tools"]["source"]["path"] == new
    assert sdata["enabledPlugins"] == {"hw-run@hw-run-tools": True}  # прочие ключи целы
    assert sdata["model"] == "opusplan"
    kdata = json.loads(known.read_text(encoding="utf-8"))
    assert kdata["hw-run-tools"]["source"]["path"] == new
    assert kdata["hw-run-tools"]["installLocation"] == new
    assert kdata["hw-run-tools"]["lastUpdated"] == "2026-10-31T15:50:51.883Z"
    assert settings.stat().st_mode & 0o777 == 0o600  # права сохранены
    link = stable_link(tmp_path)
    assert link.is_symlink() and os.readlink(link) == str(release)
    assert (link / "tools" / "claude-plugins" / ".claude-plugin" / "marketplace.json").is_file()
    assert link.lstat().st_uid == release.parent.stat().st_uid  # владелец как у соседних ссылок
    backups = list((tmp_path / ".claude" / "backups").glob("hw-update-plugins-*"))
    assert len(backups) == 1
    assert backups[0].stat().st_mode & 0o777 == 0o700
    assert json.loads((backups[0] / "settings.json").read_text())[
        "extraKnownMarketplaces"]["hw-run-tools"]["source"]["path"] == old
    assert json.loads((backups[0] / "known_marketplaces.json").read_text())[
        "hw-run-tools"]["source"]["path"] == old
    instance.summary()
    out = capsys.readouterr().out
    assert old in out and new in out  # старый путь -> новый
    assert "/reload-plugins" in out
    assert "откат: копии старых файлов" in out
    assert "откат выпуска:" in out
    assert instance.rollback_release(instance.release_receipt) == 0
    assert not link.is_symlink()
    assert "opusplan" not in out  # содержимое настроек не печатается


def test_backups_are_unique_in_same_second(updater, tmp_path, monkeypatch):
    module, instance = updater
    make_release(tmp_path)
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    original = {p.name: p.read_bytes() for p in (settings, known)}
    monkeypatch.setattr(module.time, "strftime", lambda *args: "20260101T000000")
    instance.step_plugins()
    first = next((tmp_path / ".claude" / "backups").iterdir())
    write_claude_files(tmp_path, "another-old-path")
    instance.step_plugins()
    backups = list((tmp_path / ".claude" / "backups").iterdir())
    assert len(backups) == 2 and first in backups
    assert all((first / name).read_bytes() == raw for name, raw in original.items())


def test_plugins_step_skips_when_already_at_stable_path(updater, tmp_path, capsys):
    """Файлы уже указывают на hw-run-current и ссылка уже на нужном выпуске —
    шаг пишет «уже указывает» и ничего не меняет."""
    module, instance = updater
    release = make_release(tmp_path)
    settings, known = write_claude_files(tmp_path, stable_path(tmp_path))
    stable_link(tmp_path).symlink_to(release)
    before = [(p, p.stat().st_mtime_ns, p.read_bytes()) for p in (settings, known)]
    instance.step_plugins()
    out = capsys.readouterr().out
    assert "SKIP plugins" in out and "уже указывает" in out
    for path, mtime, content in before:  # файлы не тронуты (mtime и байты)
        assert path.stat().st_mtime_ns == mtime
        assert path.read_bytes() == content
    assert os.readlink(stable_link(tmp_path)) == str(release)  # ссылка не тронута
    assert not (tmp_path / ".claude" / "backups").exists()


def test_plugins_step_skips_without_hw_run_tools_entry(updater, tmp_path, capsys):
    module, instance = updater
    make_release(tmp_path)
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    sdata = json.loads(settings.read_text(encoding="utf-8"))
    del sdata["extraKnownMarketplaces"]["hw-run-tools"]
    settings.write_text(json.dumps(sdata, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
    kdata = json.loads(known.read_text(encoding="utf-8"))
    del kdata["hw-run-tools"]
    known.write_text(json.dumps(kdata, indent=2, ensure_ascii=False), encoding="utf-8")
    before = [(p, p.read_bytes()) for p in (settings, known)]
    instance.step_plugins()
    out = capsys.readouterr().out
    assert out.count("SKIP plugins") == 3  # по строке на каждый файл и итог
    assert "нет записи" in out
    for path, content in before:  # ничего не создали и не изменили
        assert path.read_bytes() == content
    assert not (tmp_path / ".claude" / "backups").exists()


def test_stale_install_location_is_updated(updater, tmp_path, capsys):
    _, instance = updater
    release = make_release(tmp_path)
    new = stable_path(tmp_path)
    stable_link(tmp_path).symlink_to(release)
    _, known = write_claude_files(tmp_path, new)
    data = json.loads(known.read_text())
    data["hw-run-tools"]["installLocation"] = old_marketplace(tmp_path)
    known.write_text(json.dumps(data))
    instance.step_plugins()
    data = json.loads(known.read_text())["hw-run-tools"]
    assert data["source"]["path"] == data["installLocation"] == new
    assert "OK plugins" in capsys.readouterr().out


def test_no_entries_without_release_link(updater, tmp_path, capsys):
    _, instance = updater
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    settings.write_text('{}')
    known.write_text('{}')
    before = [p.read_bytes() for p in (settings, known)]
    instance.step_plugins()
    assert "SKIP plugins" in capsys.readouterr().out
    assert [p.read_bytes() for p in (settings, known)] == before


def test_dry_run_uses_planned_release_without_link(updater, tmp_path, monkeypatch, capsys):
    module, _ = updater
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    before = [p.read_bytes() for p in (settings, known)]
    instance = module.Updater(tmp_path, apply_changes=False)
    monkeypatch.setattr(module, "git", lambda *args: "a" * 40)
    instance.step_hw_run()
    instance.step_plugins()
    out = capsys.readouterr().out
    assert "dry-run" in out and "FAIL" not in out
    assert "hw-run-release-aaaaaaaa" in out
    assert [p.read_bytes() for p in (settings, known)] == before
    assert not Path(os.environ["HW_RUN_LINK"]).exists()
    assert not stable_link(tmp_path).is_symlink()  # и постоянную ссылку не создали


def test_plugins_step_skips_when_claude_not_installed(updater, tmp_path, capsys):
    module, instance = updater
    make_release(tmp_path)
    instance.step_plugins()
    assert "SKIP plugins" in capsys.readouterr().out
    assert not (tmp_path / ".claude").exists()  # ничего не создали


def test_plugins_step_refuses_symlinked_settings(updater, tmp_path):
    module, instance = updater
    make_release(tmp_path)
    old = old_marketplace(tmp_path)
    settings, known = write_claude_files(tmp_path, old)
    real = tmp_path / "elsewhere-settings.json"
    real.write_bytes(settings.read_bytes())
    settings.unlink()
    settings.symlink_to(real)
    with pytest.raises(module.StepFail):
        instance.step_plugins()
    assert json.loads(real.read_text(encoding="utf-8"))[
        "extraKnownMarketplaces"]["hw-run-tools"]["source"]["path"] == old
    assert json.loads(known.read_text(encoding="utf-8"))[
        "hw-run-tools"]["source"]["path"] == old  # второй файл тоже не тронут
    assert not (tmp_path / ".claude" / "backups").exists()


@pytest.mark.parametrize("filename", ["settings.json", "known_marketplaces.json"])
def test_claude_file_recovery_keeps_original_guard(updater, tmp_path, filename):
    """Жёсткая ссылка по-прежнему останавливает шаг для обоих файлов Claude."""
    module, instance = updater
    make_release(tmp_path)
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    private_claude_dirs(settings, known)
    path = settings if filename == settings.name else known
    raw = path.read_bytes()
    alias = tmp_path / "shared-copy"
    os.link(path, alias)
    info = path.stat()
    with pytest.raises(module.StepFail, match="жёстких ссылок"):
        instance.step_plugins()
    assert not stable_link(tmp_path).exists()
    assert (path.stat().st_ino, path.stat().st_mode, path.read_bytes()) == (info.st_ino, info.st_mode, raw)
    replacement = path.with_suffix(".private")
    replacement.write_bytes(raw)
    replacement.chmod(0o600)
    replacement.replace(path)
    instance.step_plugins()
    assert stable_link(tmp_path).is_symlink() and path.read_bytes() != raw
    assert alias.read_bytes() == raw and alias.stat().st_ino == info.st_ino


class FakePwd:
    """Подменённый pwd: uid → первичная группа primary, прочие записи — extra."""

    def __init__(self, uid, primary, extra=()):
        self.uid, self.primary, self.extra = uid, primary, list(extra)

    def getpwuid(self, value):
        if value != self.uid:
            raise KeyError(value)
        return SimpleNamespace(pw_uid=self.uid, pw_gid=self.primary)

    def getpwall(self):
        return [SimpleNamespace(pw_uid=self.uid, pw_gid=self.primary), *(
            SimpleNamespace(pw_uid=uid, pw_gid=gid) for uid, gid in self.extra)]


class FakeGrp:
    """Подменённый grp: у любой группы перечисленные члены."""

    def __init__(self, members=()):
        self.members = list(members)

    def getgrgid(self, gid):
        return SimpleNamespace(gr_gid=gid, gr_mem=list(self.members))


def pretend_private_group(module, monkeypatch, path, *, members=(), extra_users=()):
    """Детерминированные pwd/grp: первичная группа текущего пользователя равна
    группе файла path; у группы — перечисленные члены, среди пользователей passwd
    — лишние записи (uid, gid). Независимо от реальных групп хоста."""
    uid = os.getuid()
    gid = path.stat().st_gid
    monkeypatch.setattr(module, "pwd", FakePwd(uid, gid, extra_users))
    monkeypatch.setattr(module, "grp", FakeGrp(members))
    return gid


def private_claude_dirs(settings, known):
    """write_claude_files создаёт каталоги по umask; _safe_dir требует личные."""
    settings.parent.chmod(0o700)
    known.parent.chmod(0o700)


def test_settings_group_mode_is_still_refused(updater, tmp_path):
    """settings.json с записью группы по-прежнему отказ: права не трогаем."""
    module, instance = updater
    make_release(tmp_path)
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    private_claude_dirs(settings, known)
    settings.chmod(0o664)
    info = settings.stat()
    with pytest.raises(module.StepFail, match="группы"):
        instance.step_plugins()
    assert not stable_link(tmp_path).exists()
    assert settings.stat().st_mode == info.st_mode


def test_known_marketplaces_group_mode_is_tightened(updater, tmp_path, capsys, monkeypatch):
    """known_marketplaces.json 664 личной первичной группы сужается до 644 на
    открытом дескрипторе, шаг продолжается и при записи оставляет 644."""
    module, instance = updater
    make_release(tmp_path)
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    private_claude_dirs(settings, known)
    known.chmod(0o664)
    pretend_private_group(module, monkeypatch, known)
    instance.step_plugins()
    out = capsys.readouterr().out
    assert "права " in out and "сужены" in out and "664" in out and "644" in out
    assert known.stat().st_mode & 0o777 == 0o644
    assert settings.stat().st_mode & 0o777 == 0o600
    assert stable_link(tmp_path).is_symlink()
    assert json.loads(known.read_text())["hw-run-tools"]["source"]["path"] == stable_path(tmp_path)


def plugin_state_file(tmp_path, name="known_marketplaces.json"):
    path = tmp_path / ".claude" / "plugins" / name
    path.parent.mkdir(parents=True)
    for part in (path.parent, path.parent.parent):  # mkdir по umask 002 даёт 775: _safe_dir требует личные
        part.chmod(0o700)
    path.write_text("{}", encoding="utf-8")
    return path


@pytest.mark.parametrize("mode", [0o666, 0o606])
def test_plugin_state_other_write_is_refused(updater, tmp_path, mode, monkeypatch):
    """Запись остальных не сужается никогда, даже у личной группы: отказ прежний."""
    module, _ = updater
    path = plugin_state_file(tmp_path)
    path.chmod(mode)
    pretend_private_group(module, monkeypatch, path)
    with pytest.raises(module.StepFail, match="не читаю"):
        module.Updater._read_json_file(path, claude_state=True)
    assert path.stat().st_mode & 0o777 == mode


def test_plugin_state_group_with_member_is_refused(updater, tmp_path, monkeypatch):
    """Группа с другим членом не личная: 664 остаётся отказом."""
    module, _ = updater
    path = plugin_state_file(tmp_path)
    path.chmod(0o664)
    pretend_private_group(module, monkeypatch, path, members=("alice",))
    with pytest.raises(module.StepFail, match="не читаю"):
        module.Updater._read_json_file(path, claude_state=True)
    assert path.stat().st_mode & 0o777 == 0o664


def test_plugin_state_other_user_with_same_primary_gid_is_refused(updater, tmp_path, monkeypatch):
    """Чужой пользователь с той же первичной группой: 664 остаётся отказом."""
    module, _ = updater
    path = plugin_state_file(tmp_path)
    path.chmod(0o664)
    gid = pretend_private_group(module, monkeypatch, path,
                                extra_users=((os.getuid() + 1, path.stat().st_gid),))
    with pytest.raises(module.StepFail, match="не читаю"):
        module.Updater._read_json_file(path, claude_state=True)
    assert gid == path.stat().st_gid and path.stat().st_mode & 0o777 == 0o664


def test_installed_plugins_json_is_tightened(updater, tmp_path, capsys, monkeypatch):
    """Второй файл состояния Claude (installed_plugins.json) сужается так же,
    хотя вызовов чтения в hw-update пока нет — поведение за именем файла."""
    module, _ = updater
    path = plugin_state_file(tmp_path, "installed_plugins.json")
    path.chmod(0o664)
    pretend_private_group(module, monkeypatch, path)
    raw, mode = module.Updater._read_json_file(path, claude_state=True)
    assert (raw, mode) == (b"{}", 0o644)
    assert path.stat().st_mode & 0o777 == 0o644
    assert "сужены" in capsys.readouterr().out


def test_release_file_and_config_toml_keep_refusal(updater, tmp_path, monkeypatch):
    """Файл выпуска (release_file) и Codex config.toml сужению не поддаются
    даже при личной группе: 664 остаётся отказом, права не трогаем."""
    module, _ = updater
    for name, kwargs in (("known_marketplaces.json", {"release_file": True}),
                         ("config.toml", {"claude_state": True})):
        path = tmp_path / name
        path.write_text("{}", encoding="utf-8")
        path.chmod(0o664)
        pretend_private_group(module, monkeypatch, path)
        with pytest.raises(module.StepFail, match="не читаю"):
            module.Updater._read_json_file(path, **kwargs)
        assert path.stat().st_mode & 0o777 == 0o664


def test_plugins_step_fails_without_marketplace_in_release(updater, tmp_path):
    module, instance = updater
    release = make_release(tmp_path)
    (release / "tools" / "claude-plugins" / ".claude-plugin" / "marketplace.json").unlink()
    write_claude_files(tmp_path, old_marketplace(tmp_path))
    with pytest.raises(module.StepFail, match="маркетплейс"):
        instance.step_plugins()


def test_plugins_step_fails_without_release_link(updater, tmp_path):
    module, instance = updater
    write_claude_files(tmp_path, old_marketplace(tmp_path))
    with pytest.raises(module.StepFail, match="релиз"):
        instance.step_plugins()


def test_plugins_step_dry_run_writes_nothing(updater, tmp_path, capsys):
    module, _ = updater
    release = make_release(tmp_path)
    old = old_marketplace(tmp_path)
    settings, known = write_claude_files(tmp_path, old)
    before = [(p, p.stat().st_mtime_ns, p.read_bytes()) for p in (settings, known)]
    instance = module.Updater(tmp_path, apply_changes=False)
    instance.step_plugins()
    out = capsys.readouterr().out
    assert "dry-run" in out and old in out
    assert stable_path(tmp_path) in out  # стабильный путь в плане
    assert str(stable_link(tmp_path)) in out and str(release) in out  # и план ссылки
    for path, mtime, content in before:
        assert path.stat().st_mtime_ns == mtime and path.read_bytes() == content
    assert not stable_link(tmp_path).is_symlink()  # ссылку в dry-run не создали
    assert not (tmp_path / ".claude" / "backups").exists()


def test_plugins_step_preserves_indent_and_trailing_newline(updater, tmp_path):
    module, instance = updater
    make_release(tmp_path)
    new = stable_path(tmp_path)
    old = old_marketplace(tmp_path)
    payload = {
        "enabledPlugins": {"hw-run@hw-run-tools": True},
        "extraKnownMarketplaces": {"hw-run-tools": {
            "source": {"source": "directory", "path": old}}},
    }
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps(payload, indent=4, ensure_ascii=False) + "\n",
                        encoding="utf-8")  # чужой отступ
    known = tmp_path / ".claude" / "plugins" / "known_marketplaces.json"
    known.parent.mkdir(parents=True)
    known.write_text(json.dumps({"hw-run-tools": {
        "source": {"source": "directory", "path": old},
        "installLocation": old}}, indent=2, ensure_ascii=False),
        encoding="utf-8")  # без перевода строки в конце
    instance.step_plugins()
    stext = settings.read_text(encoding="utf-8")
    assert stext.startswith('{\n    "enabledPlugins"')  # отступ 4 сохранён
    assert json.loads(stext)["extraKnownMarketplaces"]["hw-run-tools"]["source"]["path"] == new
    ktext = known.read_text(encoding="utf-8")
    assert not ktext.endswith("\n")  # перевод строки в конце не появился
    assert ktext == json.dumps(json.loads(ktext), indent=2, ensure_ascii=False)
    assert json.loads(ktext)["hw-run-tools"]["installLocation"] == new


def test_plugins_step_restores_files_when_second_write_fails(
        updater, tmp_path, monkeypatch, capsys):
    """Сбой второй записи не оставляет settings.json изменённым: копии сделаны до
    первой записи, путь отката напечатан до записей, уже записанный файл
    восстановлен байт в байт, шаг — FAIL с путём копий."""
    module, instance = updater
    make_release(tmp_path)
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    before = {p: p.read_bytes() for p in (settings, known)}
    real_write = module.Updater._atomic_write

    def failing_write(path, content, mode):
        if path == known:  # имитация сбоя второй записи
            raise OSError("имитация сбоя второй записи")
        real_write(path, content, mode)

    monkeypatch.setattr(module.Updater, "_atomic_write", staticmethod(failing_write))
    with pytest.raises(module.StepFail, match="копи"):
        instance.step_plugins()
    assert settings.read_bytes() == before[settings]  # байт в байт как до шага
    assert known.read_bytes() == before[known]  # до неё дело не дошло
    out = capsys.readouterr().out
    assert "откат: копии старых файлов в" in out  # путь напечатан до записей
    backups = list((tmp_path / ".claude" / "backups").iterdir())
    assert len(backups) == 1
    assert str(backups[0]) in out  # путь копий виден в выводе
    assert {p.name for p in backups[0].iterdir()} == {settings.name, known.name}
    assert settings.stat().st_mode & 0o777 == 0o600  # права не пострадали


def test_json_only_manual_rollback_preserves_unrelated_changes(updater, tmp_path, capsys):
    import shlex

    module, instance = updater
    release = make_release(tmp_path)
    stable_link(tmp_path).symlink_to(release)
    old = old_marketplace(tmp_path)
    settings, known = write_claude_files(tmp_path, old)
    old_known = known.read_bytes()
    instance.step_plugins()
    instance.summary()
    out = capsys.readouterr().out
    assert "изменений нет" not in out
    command = next(line for line in out.splitlines() if line.startswith("откат выпуска:"))
    parts = shlex.split(command.split(": ", 1)[1])
    assert parts[-2] == "--rollback-release"
    current = json.loads(settings.read_text())
    current["new-setting"] = "keep"
    settings.write_text(json.dumps(current))
    receipt = Path(parts[-1])
    assert module.Updater(tmp_path).rollback_release(receipt) == 0
    assert module.Updater(tmp_path).rollback_release(receipt) == 0
    current = json.loads(settings.read_text())
    assert current["new-setting"] == "keep"
    assert current["extraKnownMarketplaces"]["hw-run-tools"]["source"]["path"] == str(old)
    assert known.read_bytes() == old_known
    assert stable_link(tmp_path).resolve() == release


def test_failed_stable_replace_does_not_publish_release_rollback(updater, tmp_path, monkeypatch, capsys):
    module, instance = updater
    release = make_release(tmp_path)
    link = stable_link(tmp_path)
    old = make_release_at(tmp_path, "hw-run-release-deadbeef-old")
    link.symlink_to(old)
    write_claude_files(tmp_path, str(release / "tools/claude-plugins"))
    replace = module.os.replace

    def fail_before_replace(src, dst):
        if Path(dst) == link:
            raise OSError("before stable replace")
        replace(src, dst)

    monkeypatch.setattr(module.os, "replace", fail_before_replace)
    with pytest.raises(OSError, match="before stable replace"):
        instance.step_plugins()
    instance.summary()
    assert "откат выпуска:" not in capsys.readouterr().out
    assert os.readlink(link) == str(old)


def test_second_run_after_transition_changes_nothing(updater, tmp_path, capsys):
    """Повторный запуск после перехода: файлы не тронуты, ссылка на месте,
    новых копий нет — шаг пишет «уже указывает»."""
    module, instance = updater
    release = make_release(tmp_path)
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    instance.step_plugins()  # первый переход
    capsys.readouterr()
    stable = stable_link(tmp_path)
    before = [(p, p.stat().st_mtime_ns, p.read_bytes()) for p in (settings, known)]
    instance.step_plugins()
    out = capsys.readouterr().out
    assert "SKIP plugins" in out and "уже указывает" in out
    for path, mtime, content in before:
        assert path.stat().st_mtime_ns == mtime and path.read_bytes() == content
    assert os.readlink(stable) == str(release)
    assert len(list((tmp_path / ".claude" / "backups").iterdir())) == 1  # новых копий нет


def test_new_release_moves_only_the_link(updater, tmp_path, capsys):
    """Новый выпуск: пути в JSON не меняются, переставляется только ссылка
    hw-run-current, печатается строка отката со старой целью."""
    module, instance = updater
    release_a = make_release(tmp_path)
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    instance.step_plugins()  # переход на стабильный путь
    capsys.readouterr()
    release_b = make_release_at(tmp_path, "hw-run-release-456789ab-20260102")
    bin_link = Path(os.environ["HW_RUN_LINK"])
    bin_link.unlink()
    bin_link.symlink_to(release_b / "bin" / "hw-run")  # как после шага hw-run
    before = [(p, p.stat().st_mtime_ns, p.read_bytes()) for p in (settings, known)]
    instance.step_plugins()
    out = capsys.readouterr().out
    assert os.readlink(stable_link(tmp_path)) == str(release_b)
    for path, mtime, content in before:  # json не менялись
        assert path.stat().st_mtime_ns == mtime and path.read_bytes() == content
    assert "OK plugins" in out
    assert instance.rollback_release(instance.release_receipt) == 0
    assert stable_link(tmp_path).resolve() == release_a
    assert len(list((tmp_path / ".claude" / "backups").iterdir())) == 1  # новых копий нет


@pytest.mark.parametrize("kind", ["dir", "file"])
def test_refuses_non_symlink_at_stable_link(updater, tmp_path, kind):
    """Не-симлинк на месте hw-run-current: отказ с понятной причиной,
    ничего не удаляется и не переписывается."""
    module, instance = updater
    make_release(tmp_path)
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    blocker = stable_link(tmp_path)
    if kind == "dir":
        blocker.mkdir()
        (blocker / "keep").write_text("чужие данные")
    else:
        blocker.write_text("чужие данные")
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in (settings, known)}
    with pytest.raises(module.StepFail, match="не симлинк"):
        instance.step_plugins()
    assert blocker.exists() and not blocker.is_symlink()
    if kind == "dir":
        assert (blocker / "keep").read_text() == "чужие данные"  # ничего не удалено
    else:
        assert blocker.read_text() == "чужие данные"
    for path, (mtime, content) in before.items():
        assert path.stat().st_mtime_ns == mtime and path.read_bytes() == content
    assert not (tmp_path / ".claude" / "backups").exists()


def test_switch_stable_link_refuses_target_without_marketplace(updater, tmp_path):
    """Маркетплейс новой цели проверяется ДО замены: неверный выпуск вообще
    не ставится, прежняя ссылка не тронута."""
    module, instance = updater
    (tmp_path / "releases").mkdir()
    link = stable_link(tmp_path)
    old = make_release_at(tmp_path, "hw-run-release-0123abcd-20260101")
    link.symlink_to(old)
    bad = tmp_path / "releases" / "hw-run-release-badbadba-20260102"
    bad.mkdir()
    with pytest.raises(module.StepFail, match="маркетплейс"):
        instance._switch_stable_link(link, str(bad), str(old))
    assert os.readlink(link) == str(old)  # прежняя цель на месте
    assert not (tmp_path / ".claude" / "backups").exists()


def test_stable_link_has_private_preimage_before_replace(updater, tmp_path, monkeypatch, capsys):
    module, instance = updater
    release = make_release(tmp_path)
    link = stable_link(tmp_path)
    write_claude_files(tmp_path, old_marketplace(tmp_path))
    replace = module.os.replace

    def failing_replace(src, dst):
        if Path(dst) == link:
            receipts = list(tmp_path.rglob("rollback.json"))
            assert len(receipts) == 1
            assert receipts[0].stat().st_mode & 0o777 == 0o600
            assert json.loads(receipts[0].read_text())["stable"] == [str(link), "", str(release)]
            raise OSError("имитация сбоя замены ссылки")
        replace(src, dst)

    monkeypatch.setattr(module.os, "replace", failing_replace)
    with pytest.raises(OSError, match="замены"):
        instance.step_plugins()
    assert instance.release_receipt is None
    assert not link.is_symlink() and not link.exists()
    assert "rm -f" not in capsys.readouterr().out


@pytest.mark.parametrize("foreign", ["wrong-name", "elsewhere", "dangling", "sibling-symlink"])
def test_foreign_stable_link_refused_without_changes(updater, tmp_path, foreign):
    """Чужая ссылка hw-run-current (цель не папка hw-run-release-* рядом):
    шаг отказывает целиком и ничего не меняет."""
    module, instance = updater
    make_release(tmp_path)
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    link = stable_link(tmp_path)
    if foreign == "wrong-name":
        target = link.parent / "not-a-release"
        target.mkdir()
    elif foreign == "elsewhere":
        target = tmp_path / "elsewhere" / "hw-run-release-99999999-20260103"
        target.mkdir(parents=True)
    elif foreign == "sibling-symlink":  # релизное имя рядом, но это ссылка наружу
        outside = tmp_path / "outside"
        outside.mkdir()
        target = link.parent / "hw-run-release-77777777-20260103"
        target.symlink_to(outside)
    else:  # dangling: имя релизное, цели нет
        target = link.parent / "hw-run-release-gone-gone-20260103"
    link.symlink_to(target)
    before = {p: p.read_bytes() for p in (settings, known)}
    with pytest.raises(module.StepFail, match="чужая ссылка"):
        instance.step_plugins()
    assert os.readlink(link) == str(target)  # ссылка не тронута
    assert settings.read_bytes() == before[settings]
    assert known.read_bytes() == before[known]
    assert not (tmp_path / ".claude" / "backups").exists()


def test_insecure_releases_parent_blocks_json_migration(updater, tmp_path):
    """Права родителя ссылки проверяются и когда замена ссылки не нужна
    (миграция JSON): небезопасный каталог — отказ без изменений."""
    module, instance = updater
    release = make_release(tmp_path)
    stable_link(tmp_path).symlink_to(release)
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    releases = tmp_path / "releases"
    releases.chmod(0o777)
    before = {p: p.read_bytes() for p in (settings, known)}
    try:
        with pytest.raises(module.StepFail, match="небезопасный каталог"):
            instance.step_plugins()
    finally:
        releases.chmod(0o755)
    for path, content in before.items():
        assert path.read_bytes() == content
    assert os.readlink(stable_link(tmp_path)) == str(release)  # ссылка не тронута
    assert not (tmp_path / ".claude" / "backups").exists()


def test_second_write_failure_restores_files_and_stable_link(updater, tmp_path, monkeypatch, capsys):
    """Сбой второй записи после создания ссылки: JSON восстановлен из копий
    И созданная ссылка удалена — шаг не оставляет нового выпуска."""
    module, instance = updater
    make_release(tmp_path)
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    before = {p: p.read_bytes() for p in (settings, known)}
    real_write = module.Updater._atomic_write

    def failing_write(path, content, mode):
        if path == known:
            raise OSError("имитация сбоя второй записи")
        real_write(path, content, mode)

    monkeypatch.setattr(module.Updater, "_atomic_write", staticmethod(failing_write))
    with pytest.raises(module.StepFail, match="копи"):
        instance.step_plugins()
    link = stable_link(tmp_path)
    assert not link.is_symlink() and not link.exists()  # ссылки не было — удалили
    assert settings.read_bytes() == before[settings]
    assert known.read_bytes() == before[known]
    assert f"ссылка {link} удалена" in capsys.readouterr().out


def test_failure_after_switch_restores_link_to_previous_target(updater, tmp_path, monkeypatch, capsys):
    """Ссылка уже на старом релизе, выпуск нового: при сбое записи JSON
    ссылка атомарно возвращается на прежнюю цель."""
    module, instance = updater
    release_a = make_release(tmp_path)
    stable_link(tmp_path).symlink_to(release_a)
    release_b = make_release_at(tmp_path, "hw-run-release-456789ab-20260102")
    bin_link = Path(os.environ["HW_RUN_LINK"])
    bin_link.unlink()
    bin_link.symlink_to(release_b / "bin" / "hw-run")  # как после шага hw-run
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    before = {p: p.read_bytes() for p in (settings, known)}
    real_write = module.Updater._atomic_write

    def failing_write(path, content, mode):
        if path == known:
            raise OSError("имитация сбоя второй записи")
        real_write(path, content, mode)

    monkeypatch.setattr(module.Updater, "_atomic_write", staticmethod(failing_write))
    with pytest.raises(module.StepFail, match="копи"):
        instance.step_plugins()
    assert os.readlink(stable_link(tmp_path)) == str(release_a)  # вернули на прежнюю цель
    assert settings.read_bytes() == before[settings]
    assert known.read_bytes() == before[known]
    assert f"возвращена на прежнюю цель {release_a}" in capsys.readouterr().out


@pytest.mark.parametrize("old_target", ["", "/fiction/releases/hw-run-release-aaaaaaaa-20260101"])
def test_rollback_command_is_valid_shell(updater, tmp_path, old_target):
    """Строку отката можно выполнить как есть: и когда ссылки не было, и когда была."""
    import subprocess
    module, instance = updater
    command = instance._rollback_command(old_target, tmp_path / "releases" / "hw-run-current")
    assert subprocess.run(["bash", "-n", "-c", command]).returncode == 0, command


def test_unencodable_json_refused_before_any_change(updater, tmp_path):
    """Непарный суррогат в постороннем поле: отказ шага до замены ссылки и до записи JSON."""
    module, instance = updater
    make_release(tmp_path)
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    raw = known.read_text(encoding="utf-8").replace('"lastUpdated"', '"x": "\\udcff", "lastUpdated"')
    known.write_text(raw, encoding="utf-8")
    before = {p: p.read_bytes() for p in (settings, known)}
    with pytest.raises(module.StepFail, match="не могу записать"):
        instance.step_plugins()
    assert not os.path.lexists(stable_link(tmp_path))
    assert {p: p.read_bytes() for p in (settings, known)} == before


def test_early_plugins_failure_explains_hw_run_rollback(updater, tmp_path, monkeypatch, capsys):
    """Шаг plugins упал рано (до замены ссылки), а hw-run уже переключён: сводка
    всё равно объясняет рассогласование и даёт команду отката hw-run."""
    module, instance = updater
    make_release(tmp_path)
    settings, known = write_claude_files(tmp_path, old_marketplace(tmp_path))
    raw = known.read_text(encoding="utf-8").replace('"lastUpdated"', '"x": "\\udcff", "lastUpdated"')
    known.write_text(raw, encoding="utf-8")
    monkeypatch.setattr(module, "STEPS", ("plugins",))
    instance.hw_run_rollback = ("/fiction/old/bin/hw-run", tmp_path / "bin" / "hw-run")
    assert instance.run() == 1
    out = capsys.readouterr().out
    assert "шаг plugins не выполнен, а hw-run уже на новом выпуске" in out
    assert "ln -sfn /fiction/old/bin/hw-run" in out


def test_early_failure_with_interrupted_motor_rollback_keeps_guarded_receipt(updater, tmp_path, monkeypatch, capsys):
    module, instance = updater
    release = make_release(tmp_path)
    settings, _ = write_claude_files(tmp_path, old_marketplace(tmp_path))
    settings.write_text("invalid JSON")
    motor = Path(os.environ["HW_RUN_LINK"])
    old = "../releases/hw-run-release-previous/bin/hw-run"
    new = str(release / "bin/hw-run")
    instance.hw_run_rollback = (old, motor)
    instance.hw_run_new_target = new
    monkeypatch.setattr(module, "STEPS", ("plugins",))
    move = os.replace

    def fail_motor(src, dst):
        if dst == motor:
            assert src.name.startswith(".hw-update-rollback-link-")
            raise OSError("temporary motor rollback failure")
        move(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(module.os, "replace", fail_motor)
        assert instance.run() == 1
    output = capsys.readouterr().out
    assert "temporary motor rollback failure" in output
    assert "откат выпуска:" in output and "откат: ln" not in output
    assert os.readlink(motor) == new and not stable_link(tmp_path).exists()
    receipt, = (tmp_path / "state/hw-update").glob("release-*/rollback.json")
    assert str(receipt) in output
    assert receipt.stat().st_mode & 0o777 == 0o600
    motor.unlink()
    motor.write_text("foreign")
    assert module.Updater(tmp_path).rollback_release(receipt) == 1
    assert motor.read_text() == "foreign"
    motor.unlink()
    motor.symlink_to(new)
    assert module.Updater(tmp_path).rollback_release(receipt) == 0
    assert os.readlink(motor) == old


def test_broken_output_after_switch_still_restores_link(updater, tmp_path, monkeypatch):
    """Обрыв вывода (BrokenPipeError) после замены ссылки: ссылка всё равно
    возвращается — восстановление идёт раньше любой печати в обработчике."""
    module, instance = updater
    make_release(tmp_path)
    write_claude_files(tmp_path, old_marketplace(tmp_path))
    instance.hw_run_rollback = ("/fiction/old/bin/hw-run", tmp_path / "bin" / "hw-run")
    real_print = print
    closed = []

    def fragile_print(*args, **kwargs):
        # После обрыва вывод закрыт насовсем: падает каждая следующая печать.
        if closed or str(args[0]).startswith("откат: копии старых файлов"):
            closed.append(True)
            raise BrokenPipeError("stdout closed")
        real_print(*args, **kwargs)

    monkeypatch.setattr(module, "print", fragile_print, raising=False)
    with pytest.raises(BrokenPipeError):
        instance.step_plugins()
    assert not os.path.lexists(stable_link(tmp_path))  # ссылки не было — созданная убрана


def test_foreign_temp_link_with_same_name_is_kept(updater, tmp_path, monkeypatch):
    """Совпало имя временной ссылки (EEXIST): чужую ссылку под этим именем не удаляем."""
    module, instance = updater
    release = make_release(tmp_path)
    link = stable_link(tmp_path)
    monkeypatch.setattr(module.secrets, "token_hex", lambda n: "f" * (2 * n))
    foreign = link.parent / (".hw-run-current-" + "f" * 16)
    foreign.symlink_to("/fiction/foreign")
    with pytest.raises(FileExistsError):
        instance._switch_stable_link(link, str(release), "")
    assert os.readlink(foreign) == "/fiction/foreign"
    link.symlink_to(release)
    foreign_rollback = link.parent / (".hw-update-rollback-link-" + "f" * 16)
    foreign_rollback.symlink_to("/fiction/foreign-rollback")
    with pytest.raises(FileExistsError):
        instance._restore_stable_link(link, "/fiction/old", str(release))
    assert os.readlink(foreign_rollback) == "/fiction/foreign-rollback"
    assert os.readlink(link) == str(release)


def test_release_left_by_a_rollback_does_not_block_the_next_run(updater, tmp_path, monkeypatch):
    """#946: откат вернул ссылку, а каталог выпуска остался. Следующий запуск ставит выпуск рядом и
    прежний каталог не трогает: из него ещё может работать процесс."""
    module, _ = updater
    head = "a" * 40
    old = make_release_at(tmp_path, "hw-run-release-previous")
    (old / "RELEASE_SHA").write_text("b" * 40 + "\n")
    monkeypatch.setattr(module.time, "strftime", lambda *args: "20261224")  # полночь между вызовами не мешает
    left = old.parent / f"hw-run-release-{head[:8]}-20261224"
    left.mkdir()
    (left / "keep").write_text("x")
    motor = Path(os.environ["HW_RUN_LINK"])
    motor.parent.mkdir(exist_ok=True)
    motor.unlink(missing_ok=True)
    motor.symlink_to(old / "bin" / "hw-run")
    monkeypatch.setattr(module, "git", lambda *args: head)
    made = []
    instance = module.Updater(tmp_path, skips=("plugins",))
    monkeypatch.setattr(instance, "extract_release", lambda sha, path: made.append(path))
    monkeypatch.setattr(instance, "switch_link", lambda *args: None)
    instance.step_hw_run()
    assert made[0].parent == left.parent and made[0].name.startswith(left.name + "-")
    assert (left / "keep").read_text() == "x"
