import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("mcpbase", ROOT / "install/install_mcp_base.py")
mb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mb)

TEMPLATE = mb.expand_home(json.loads((ROOT / "templates/mcp-base.json").read_text())["servers"])
NAMES = ["serena", "graphify", "gbrain"]

# Фейковый клиент: пишет argv в $FAKE_LOG, держит серверы в $FAKE_STATE_<КЛИЕНТ> и печатает
# list в формате настоящего клиента (форматы сняты с pi 1.4.0, codex 0.162.0, agy 1.4.9, opencode2 2.0.32).
FAKE = '''#!%(py)s
import json, os, sys
cli = os.path.basename(sys.argv[0])
argv = sys.argv[1:]
open(os.environ["FAKE_LOG"], "a").write(json.dumps([cli] + argv) + "\\n")
open(os.environ["FAKE_LOG"] + ".env", "w").write(os.environ["HOME"] + "|" + os.environ.get("CODEX_HOME", ""))
sf = os.environ["FAKE_STATE_" + cli.upper()]
state = json.load(open(sf)) if os.path.exists(sf) else {}
if os.environ.get("FAKE_FAIL") == cli + ":" + (argv[1] if len(argv) > 1 else ""):
    print("boom", file=sys.stderr); sys.exit(3)
sub = argv[1] if len(argv) > 1 else ""
if argv[:1] != ["mcp"]: sys.exit(2)
if sub == "list":
    if os.environ.get("FAKE_GARBAGE") == cli and cli != "agy": print("<<garbage>>"); sys.exit(0)
    if cli == "codex":
        print(json.dumps([{"name": n, "transport": {"type": "stdio", "command": c[0], "args": c[1:]}} for n, c in state.items()]))
    elif cli == "pi":
        print(json.dumps({"servers": [{"name": n, "scope": "global", "transport": " ".join(c)} for n, c in state.items()], "errors": []}))
    elif cli == "agy":
        if os.environ.get("FAKE_GARBAGE") == "agy": print("something unexpected"); sys.exit(0)
        if not state: print("No MCP servers configured.")
        else:
            print("NAME  TYPE   STATUS   COMMAND/URL")
            for n, c in state.items(): print(n + "  stdio  enabled  " + " ".join(c))
    else:
        if not state: print("No MCP servers configured")
        for n in state: print("\\u2713 " + n + "  connected")
elif sub == "add":
    rest = argv[2:]
    if cli == "opencode2": assert rest[0] == "--global"; rest = rest[1:]
    name = rest[0]; assert rest[1] == "--", rest
    if cli == "codex" and name in state: sys.exit(1)
    state[name] = rest[2:]
    json.dump(state, open(sf, "w"))
elif sub == "remove":
    if cli == "opencode2": sys.exit(2)
    sys.exit(2)  # установщик remove не вызывает
'''


@pytest.fixture
def rig(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for cli in ("codex", "pi", "agy", "opencode2"):
        p = bin_dir / cli
        p.write_text(FAKE % {"py": sys.executable})
        p.chmod(0o755)
        monkeypatch.setenv("FAKE_STATE_" + cli.upper(), str(tmp_path / f"state-{cli}.json"))
    home = tmp_path / "home"
    (home / ".cursor").mkdir(parents=True)
    log = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.defpath}")
    monkeypatch.delenv("FAKE_FAIL", raising=False)
    monkeypatch.delenv("FAKE_GARBAGE", raising=False)

    class Rig:
        pass
    r = Rig()
    r.home, r.tmp, r.log = home, tmp_path, log
    r.template = mb.load_template(ROOT / "templates/mcp-base.json", home)
    r.calls = lambda: [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
    r.mutating = lambda: [c for c in r.calls() if c[2] in ("add", "remove")]
    r.adds = lambda cli: [c for c in r.calls() if c[0] == cli and c[2] == "add"]
    r.state = lambda cli: json.loads((tmp_path / f"state-{cli}.json").read_text()) if (tmp_path / f"state-{cli}.json").exists() else {}
    r.seed = lambda cli, d: (tmp_path / f"state-{cli}.json").write_text(json.dumps(d))
    r.run = lambda *a: mb.main(["--home", str(home), *a])
    return r


def add_call(cli, name, spec, glob=False):
    return [cli, "mcp", "add", *(["--global"] if glob else []), name, "--", spec["command"], *spec["args"]]


def test_retired_codegraph_is_not_installed_or_removed(rig):
    rig.seed("codex", {"codegraph": ["old", "--keep"]})
    assert rig.run("--apply", "--clients", "codex") == 0
    assert rig.state("codex")["codegraph"] == ["old", "--keep"]
    assert not any("codegraph" in call for call in rig.mutating())
    assert "codegraph" not in mb.load_template(ROOT / "templates/mcp-base.json", rig.home)


def test_template_has_exactly_the_three_servers():
    assert list(TEMPLATE) == NAMES




def test_plan_only_lists_and_never_mutates(rig):
    assert rig.run() == 0
    assert rig.mutating() == []
    assert all(c[2] == "list" for c in rig.calls())


def test_apply_calls_native_add_for_each_client_with_exact_argv(rig):
    assert rig.run("--apply") == 0
    for cli, glob in (("codex", False), ("pi", False), ("agy", False), ("opencode2", True)):
        assert [c for c in rig.mutating() if c[0] == cli] == [add_call(cli, n, rig.template[n], glob) for n in NAMES], cli
    cur = json.loads((rig.home / ".cursor/mcp.json").read_text())["mcpServers"]
    assert set(cur) == set(NAMES) and cur["gbrain"] == rig.template["gbrain"]


def test_every_add_prints_native_rollback_line(rig, capsys):
    rig.run("--apply")
    out = capsys.readouterr().out
    for cli in ("codex", "pi", "agy"):
        assert f"откат {cli}: {cli} mcp remove serena" in out
    assert "откат opencode2: команды remove нет" in out
    assert "откат cursor: rm " in out


def test_matching_existing_servers_are_not_touched(rig):
    GB = rig.template["gbrain"]["command"]
    for cli in ("codex", "pi", "agy"):
        rig.seed(cli, {"gbrain": [GB]})
    rig.seed("opencode2", {"gbrain": [GB]})
    (rig.home / ".cursor/mcp.json").write_text(json.dumps({"mcpServers": {"gbrain": {"command": GB, "args": [], "env": {"X": "1"}}}}))
    assert rig.run("--apply") == 0
    assert not any("gbrain" in c[:6] for c in rig.mutating())
    assert json.loads((rig.home / ".cursor/mcp.json").read_text())["mcpServers"]["gbrain"]["env"] == {"X": "1"}


def test_differing_server_is_reported_not_changed_and_rc_is_1(rig, capsys):
    GB = rig.template["gbrain"]["command"]
    for cli in ("codex", "pi", "agy"):
        rig.seed(cli, {"serena": ["old"], "gbrain": [GB]})
    assert rig.run("--apply") == 1
    out = capsys.readouterr().out
    assert out.count("РАСХОЖДЕНИЕ") == 3 and "РАСХОЖДЕНИЕ codex serena" in out
    assert not any(c[2] == "remove" for c in rig.calls())
    assert all(c[3] != "serena" for c in rig.mutating() if c[0] in ("codex", "pi", "agy"))
    assert rig.state("codex")["serena"] == ["old"]
    assert len(rig.adds("codex")) == 1


def test_argument_boundaries_are_compared_as_lists(rig, capsys):
    full = {n: [rig.template[n]["command"], *rig.template[n]["args"]] for n in NAMES}
    full["serena"] = ["uvx", " ".join(full["serena"][1:])]  # один аргумент вместо нескольких
    rig.seed("codex", full)
    assert rig.run("--clients", "codex") == 1
    assert "РАСХОЖДЕНИЕ codex serena" in capsys.readouterr().out
    assert rig.mutating() == []


def test_string_clients_with_spaces_in_template_args_are_unverified(rig, tmp_path):
    tpl = tmp_path / "t.json"
    tpl.write_text(json.dumps({"servers": {"x": {"command": "c", "args": ["a b"]}}}))
    rig.seed("pi", {"x": ["c", "a", "b"]})
    assert rig.run("--template", str(tpl), "--clients", "pi", "--apply") == 0
    assert rig.mutating() == []


def test_second_run_is_idempotent(rig):
    rig.run("--apply")
    n = len(rig.mutating())
    assert rig.run("--apply") == 0
    assert len(rig.mutating()) == n


@pytest.mark.parametrize("cli", ["codex", "pi", "agy", "opencode2"])
def test_unrecognised_list_format_refuses_before_any_change(rig, monkeypatch, cli, capsys):
    monkeypatch.setenv("FAKE_GARBAGE", "opencode2" if cli == "opencode2" else cli)
    assert rig.run("--apply") == 1
    assert rig.mutating() == []
    assert not (rig.home / ".cursor/mcp.json").exists()
    assert "нераспознанн" in capsys.readouterr().err


def test_truncated_agy_row_and_empty_opencode_output_refuse(rig, monkeypatch):
    rig.seed("agy", {"x": ["c"]})
    agy = rig.tmp / "bin/agy"
    agy.write_text(agy.read_text().replace('print("NAME  TYPE   STATUS   COMMAND/URL")', 'print("NAME  TYPE   STATUS   COMMAND/URL"); print("serena")'))
    assert rig.run("--clients", "agy", "--apply") == 1 and rig.mutating() == []
    oc = rig.tmp / "bin/opencode2"
    oc.write_text(oc.read_text().replace('if not state: print("No MCP servers configured")', 'if not state: pass'))
    assert rig.run("--clients", "opencode", "--apply") == 1 and rig.mutating() == []


def test_cursor_backup_keeps_source_permissions(rig):
    p = rig.home / ".cursor/mcp.json"
    p.write_text("{}")
    p.chmod(0o600)
    old = os.umask(0o022)
    try:
        rig.run("--apply", "--clients", "cursor")
    finally:
        os.umask(old)
    bak = list(p.parent.glob("mcp.json.bak-*"))[0]
    assert stat.S_IMODE(bak.stat().st_mode) == 0o600


def test_opencode_existing_name_is_unverified_and_unchanged(rig, capsys):
    rig.seed("opencode2", {n: ["whatever"] for n in NAMES})
    assert rig.run("--apply", "--clients", "opencode") == 0
    assert rig.adds("opencode2") == []
    assert "команда не проверена" in capsys.readouterr().out


def test_list_failure_refuses_without_any_mutation(rig, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL", "agy:list")
    assert rig.run("--apply") == 1
    assert rig.mutating() == []
    assert not (rig.home / ".cursor/mcp.json").exists()


def test_missing_cli_is_skipped(rig):
    os.remove(rig.tmp / "bin/pi")
    assert rig.run("--apply") == 0
    assert not any(c[0] == "pi" for c in rig.calls())


def test_add_failure_returns_1_after_printing_earlier_rollbacks(rig, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_FAIL", "pi:add")
    assert rig.run("--apply", "--clients", "codex,pi") == 1
    assert len(rig.state("codex")) == 3
    assert "откат codex: codex mcp remove serena" in capsys.readouterr().out




def test_cursor_keeps_foreign_keys_fields_and_symlink_and_makes_backup(rig, capsys):
    real = rig.tmp / "dotfiles/mcp.json"
    real.parent.mkdir()
    real.write_text(json.dumps({"theme": "x", "mcpServers": {"mine": {"command": "m", "env": {"A": "1"}}}}))
    link = rig.home / ".cursor/mcp.json"
    link.symlink_to(real)
    assert rig.run("--apply", "--clients", "cursor") == 0
    assert link.is_symlink() and os.readlink(link) == str(real)
    d = json.loads(real.read_text())
    assert d["theme"] == "x" and d["mcpServers"]["mine"]["env"] == {"A": "1"} and set(d["mcpServers"]) == set(NAMES) | {"mine"}
    baks = list(real.parent.glob("mcp.json.bak-*"))
    assert len(baks) == 1 and json.loads(baks[0].read_text())["mcpServers"] == {"mine": {"command": "m", "env": {"A": "1"}}}
    assert f"откат cursor: cp {baks[0]} {real}" in capsys.readouterr().out


def test_cursor_backup_keeps_exact_bytes_including_crlf(rig):
    p = rig.home / ".cursor/mcp.json"
    before = b'{\r\n  "mcpServers": {"mine": {"command": "m"}}\r\n}\r\n'
    p.write_bytes(before)
    rig.run("--apply", "--clients", "cursor")
    assert list(p.parent.glob("mcp.json.bak-*"))[0].read_bytes() == before


def test_cursor_differing_entry_is_reported_and_left_alone(rig, capsys):
    p = rig.home / ".cursor/mcp.json"
    p.write_text(json.dumps({"mcpServers": {"serena": {"command": "old", "env": {"B": "2"}},
                                             "codegraph": {"command": "legacy"}}}))
    assert rig.run("--apply", "--clients", "cursor") == 1
    assert "РАСХОЖДЕНИЕ cursor serena" in capsys.readouterr().out
    d = json.loads(p.read_text())["mcpServers"]
    assert d["serena"] == {"command": "old", "env": {"B": "2"}} and "gbrain" in d
    assert d["codegraph"] == {"command": "legacy"}


def test_cursor_edit_between_plan_and_write_keeps_both_changes(rig, capsys):
    p = rig.home / ".cursor/mcp.json"
    p.write_text(json.dumps({"mcpServers": {"mine": {"command": "m"}}}))
    plan = mb.plan_cursor(rig.home, TEMPLATE)  # снимок плана: только mine
    p.write_text(json.dumps({"theme": "dark", "mcpServers": {"mine": {"command": "m"}, "late": {"command": "x", "env": {"T": "1"}},
                                                            "serena": {"command": "someone-else"}}}))  # чужая правка после плана
    mb.apply_cursor(plan, TEMPLATE)
    assert plan["diff"] is True and "РАСХОЖДЕНИЕ cursor serena" in capsys.readouterr().out
    d = json.loads(p.read_text())
    assert d["theme"] == "dark" and d["mcpServers"]["late"] == {"command": "x", "env": {"T": "1"}}
    assert d["mcpServers"]["serena"] == {"command": "someone-else"}  # появился после плана: не затёрт
    assert {"graphify", "gbrain", "mine"} <= set(d["mcpServers"])
    bak = list(p.parent.glob("mcp.json.bak-*"))[0]
    assert "late" in json.loads(bak.read_text())["mcpServers"]  # копия из того же свежего чтения


def test_cursor_difference_appearing_after_plan_makes_exit_code_1(rig, monkeypatch):
    p = rig.home / ".cursor/mcp.json"
    p.write_text("{}")
    real_plan = mb.plan_cursor

    def plan_then_edit(home, servers):
        r = real_plan(home, servers)
        p.write_text(json.dumps({"mcpServers": {"serena": {"command": "someone-else"}}}))
        return r
    monkeypatch.setattr(mb, "plan_cursor", plan_then_edit)
    assert rig.run("--apply", "--clients", "cursor") == 1
    assert json.loads(p.read_text())["mcpServers"]["serena"] == {"command": "someone-else"}


def test_cursor_dangling_symlink_refuses(rig):
    (rig.home / ".cursor/mcp.json").symlink_to(rig.tmp / "nowhere.json")
    assert rig.run("--apply") == 1
    assert rig.mutating() == [] and not (rig.tmp / "nowhere.json").exists()


def test_cursor_broken_json_refuses_and_changes_nothing(rig):
    p = rig.home / ".cursor/mcp.json"
    p.write_text("{ broken")
    assert rig.run("--apply") == 1
    assert p.read_text() == "{ broken" and rig.mutating() == []




def test_isolated_home_controls_template_and_all_client_destinations(rig, monkeypatch):
    seen = []
    for key in ("CODEX_HOME", "PI_CODING_AGENT_DIR", "XDG_CONFIG_HOME", "OPENCODE_CONFIG_DIR",
                "OPENCODE_CONFIG", "OPENCODE_CONFIG_CONTENT", "OPENCODE_CLI_CONFIG_CONTENT", "OPENCODE_TEST_HOME"):
        monkeypatch.setenv(key, str(rig.tmp / "outside" / key))
    monkeypatch.setattr(mb.subprocess, "run", lambda argv, env=None, **kw:
                        seen.append(env) or subprocess.CompletedProcess(argv, 0, "", ""))
    for cli in ("codex", "pi", "agy", "opencode2"):
        mb.run([cli, "mcp", "list"], rig.home)
    for env in seen:
        assert env["HOME"] == str(rig.home)
        assert env["CODEX_HOME"] == str(rig.home / ".codex")
        assert env["PI_CODING_AGENT_DIR"] == str(rig.home / ".pi/agent")
        assert env["XDG_CONFIG_HOME"] == str(rig.home / ".config")
        assert env["OPENCODE_CONFIG_DIR"] == str(rig.home / ".config/opencode")
        assert not any(key in env for key in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_CONTENT",
                                               "OPENCODE_CLI_CONFIG_CONTENT", "OPENCODE_TEST_HOME"))
    assert mb.load_template(ROOT / "templates/mcp-base.json", rig.home)["gbrain"]["command"] == str(
        rig.home / ".local/bin/gbrain-mcp-remote")


def test_explicit_home_isolates_even_when_equal_to_current_home(rig, monkeypatch):
    monkeypatch.setenv("HOME", str(rig.home))
    monkeypatch.setenv("CODEX_HOME", str(rig.tmp / "outside"))
    assert rig.run("--clients", "codex") == 0
    assert Path(str(rig.log) + ".env").read_text() == f"{rig.home}|{rig.home}/.codex"


def test_home_and_codex_home_reach_the_child_process(rig):
    rig.run("--clients", "codex")
    seen = Path(str(rig.log) + ".env").read_text()
    assert seen == f"{rig.home}|{rig.home}/.codex"


def test_bad_template_refused(rig):
    bad = rig.tmp / "bad.json"
    bad.write_text(json.dumps({"servers": {"bad name": {"command": "x"}}}))
    assert rig.run("--apply", "--template", str(bad)) == 1
    assert rig.calls() == []




def test_template_has_no_absolute_home_path():
    raw = (ROOT / "templates/mcp-base.json").read_text()
    assert "${HOME}" in raw and not json.loads(raw.replace("${HOME}", "X"))["servers"]["gbrain"]["command"].startswith("/")
    assert TEMPLATE["gbrain"]["command"] == str(Path.home() / ".local/bin/gbrain-mcp-remote")


def test_real_home_keeps_inherited_codex_home(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(mb.subprocess, "run", lambda argv, env=None, **kw: seen.update(env) or subprocess.CompletedProcess(argv, 0, "", ""))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "custom"))
    mb.run(["x"], Path.home())
    assert seen["CODEX_HOME"] == str(tmp_path / "custom")
    monkeypatch.delenv("CODEX_HOME")
    seen.clear()
    mb.run(["x"], Path.home())
    assert "CODEX_HOME" not in seen
    seen.clear()
    mb.run(["x"], tmp_path)
    assert seen["CODEX_HOME"] == str(tmp_path / ".codex")
