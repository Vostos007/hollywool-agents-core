"""Наряд #701: путь hw-update → bootstrap → register_hook сквозным тестом.

PR #701 убрал hooks:$HOME/.claude/hooks из карты bootstrap (install/bootstrap.sh):
каталог ~/.claude/hooks остаётся живыми хуками машины, а регистрация сторожей
идёт через install/register_hook.py (bootstrap.sh: сбой регистрации -
предупреждение, не отказ). Прогон полного bootstrap во временном HOME с
register_hook.py и обязательными для него файлами хуков в чекауте проверяет:
(а) каталог ~/.claude/hooks не создаётся заново и не подменяется ссылкой;
(б) записи сторожей появились в ~/.claude/settings.json с путями в этот чекаут
(merge() отказывает без instructions_check.py, no_hidden_agents.py,
no_named_subagents.py, поэтому они скопированы в фикстурный чекаут);
(в) чужой файл в существующем каталоге hooks остаётся нетронутым.
"""
import json
import shutil
from pathlib import Path

from test_bootstrap import make_checkout, run_bootstrap

REPO = Path(__file__).resolve().parents[2]
REQUIRED_HOOKS = ("instructions_check.py", "no_hidden_agents.py", "no_named_subagents.py")


def test_bootstrap_registers_guards_and_leaves_claude_hooks_alone(tmp_path):
    root = tmp_path / "agents"
    home = tmp_path / "home"
    make_checkout(root)
    shutil.copy2(REPO / "install" / "register_hook.py", root / "install" / "register_hook.py")
    for name in REQUIRED_HOOKS:
        shutil.copy2(REPO / "hooks" / name, root / "hooks" / name)
    hooks = home / ".claude" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "x.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (home / ".zcode").mkdir(parents=True)  # sync создаёт .zcode только поверх существующего каталога
    r = run_bootstrap(root, home)
    assert r.returncode == 0, r.stderr
    # (а) каталог hooks не подменён ссылкой; (в) чужой файл на месте, лишнего нет
    assert hooks.is_dir() and not hooks.is_symlink()
    assert sorted(p.name for p in hooks.iterdir()) == ["x.sh"]
    assert (hooks / "x.sh").read_text(encoding="utf-8") == "#!/bin/sh\nexit 0\n"
    # (б) register_hook отработал: сторожа в настройках Claude, пути в этот чекаут
    settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    commands = [
        hook.get("command", "")
        for groups in settings.get("hooks", {}).values()
        for g in groups if isinstance(g, dict)
        for hook in g.get("hooks", []) if isinstance(hook, dict)
    ]
    for guard in ("instructions_check.py", "no_hidden_agents.py"):
        assert any(guard in c and str(root) in c for c in commands), commands
