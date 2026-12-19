#!/usr/bin/env python3
"""install/install_mcp_base.py — база инструментов кода (serena, graphify, gbrain)
во все клиенты hw-run одним шаблоном templates/mcp-base.json, РОДНЫМИ командами клиентов.

Только ДОБАВЛЯЕТ отсутствующие серверы. Ничего не заменяет и не снимает: если сервер с нашим
именем уже есть, а команда другая, он не трогается, выводится «РАСХОЖДЕНИЕ клиент имя: есть X,
ждём Y» и код возврата 1. После каждого add печатается строка отката (родная команда remove).

  клиент    список                  добавить                              откат
  codex     codex mcp list --json   codex mcp add N -- cmd args...         codex mcp remove N
  pi        pi mcp list --json      pi mcp add N -- cmd args...           pi mcp remove N
  agy       agy mcp list            agy mcp add N -- cmd args...          agy mcp remove N
  opencode  opencode2 mcp list      opencode2 mcp add --global N -- ...   remove нет: правка файла
  cursor    у cursor-agent нет add/remove: единственное исключение — ~/.cursor/mcp.json правится
            стандартным json, только ключи mcpServers.<наши>; перед записью копия рядом
            mcp.json.bak-<время>; висячий симлинк — отказ.

Сверка команды — списком аргументов, где клиент его отдаёт (codex, cursor); pi и agy отдают
строку, её сверка надёжна, пока в аргументах шаблона нет пробелов (иначе статус «команда не
проверена»). opencode2 команду не показывает: «есть, команда не проверена», без изменений.
Нераспознанный вывод `mcp list` — отказ без единого изменения (не «серверов нет»). Клиент без
CLI в PATH пропускается. Явный --home изолирует каталоги клиентов и подстановку ${HOME};
без --home унаследованные настройки каталогов клиентов сохраняются.

  без флагов  показать план   --apply  добавить. Код 1 — расхождение или отказ."""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CLIENTS = ("codex", "pi", "agy", "opencode", "cursor")
EXE = {"codex": "codex", "pi": "pi", "agy": "agy", "opencode": "opencode2"}
TIMEOUT = 180  # pi mcp list запускает серверы, serena стартует до нескольких секунд


class Refuse(Exception):
    pass


def expand_home(servers: dict, home: Path | None = None) -> dict:
    """Подставить ${HOME} выбранного дома; абсолютные пути в шаблоне запрещены CI."""
    home = str(home if home is not None else Path.home())
    sub = lambda t: t.replace("${HOME}", home)  # noqa: E731
    return {n: {**s, "command": sub(s["command"]), "args": [sub(a) for a in s.get("args", [])]}
            for n, s in servers.items()}


def load_template(path: Path, home: Path | None = None) -> dict:
    try:
        servers = json.loads(path.read_text(encoding="utf-8"))["servers"]
    except (OSError, ValueError, KeyError) as e:
        raise Refuse(f"шаблон не читается: {e}")
    if not isinstance(servers, dict) or not servers:
        raise Refuse("шаблон: servers пуст")
    for name, spec in servers.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or not isinstance(spec.get("command"), str) \
                or not isinstance(spec.get("args", []), list) or not all(isinstance(a, str) for a in spec.get("args", [])):
            raise Refuse(f"шаблон: сервер {name!r} задан неверно")
    return expand_home(servers, home)


def want(spec) -> list:
    return [spec["command"], *spec.get("args", [])]


def run(argv, home, check=True, isolated=False):
    env = dict(os.environ, HOME=str(home))
    if isolated or Path(home).resolve() != Path.home().resolve():
        env.update(CODEX_HOME=str(home / ".codex"), PI_CODING_AGENT_DIR=str(home / ".pi/agent"),
                   XDG_CONFIG_HOME=str(home / ".config"), XDG_DATA_HOME=str(home / ".local/share"),
                   XDG_STATE_HOME=str(home / ".local/state"), XDG_CACHE_HOME=str(home / ".cache"),
                   OPENCODE_CONFIG_DIR=str(home / ".config/opencode"))
        for key in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_CONTENT", "OPENCODE_CLI_CONFIG_CONTENT",
                    "OPENCODE_TEST_HOME"):
            env.pop(key, None)
    try:
        r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refuse(f"{' '.join(argv[:3])}: {e}")
    if check and r.returncode != 0:
        raise Refuse(f"{' '.join(argv[:3])}: код {r.returncode}: {(r.stderr or r.stdout).strip()[:200]}")
    return r


# ---------- list: имя -> команда (список аргументов | строка | None, если клиент её не показывает) ----------
def list_codex(home, isolated=False):
    try:
        data = json.loads(run(["codex", "mcp", "list", "--json"], home, isolated=isolated).stdout)
        assert isinstance(data, list)
        return {s["name"]: [s["transport"]["command"], *(s["transport"].get("args") or [])]
                if s["transport"].get("type") == "stdio" else s["transport"].get("url", "") for s in data}
    except (ValueError, AssertionError, KeyError, TypeError):
        raise Refuse("codex mcp list --json: нераспознанный формат")


def list_pi(home, isolated=False):
    r = run(["pi", "mcp", "list", "--json"], home, check=False, isolated=isolated)  # код 1 при упавшем сервере — не сбой списка
    try:
        servers = json.loads(r.stdout)["servers"]
        assert isinstance(servers, list)
        return {s["name"]: s["transport"] for s in servers if s.get("scope", "global") == "global"}
    except (ValueError, AssertionError, KeyError, TypeError):
        raise Refuse(f"pi mcp list --json: нераспознанный формат (код {r.returncode})")


def list_agy(home, isolated=False):
    text = run(["agy", "mcp", "list"], home, isolated=isolated).stdout
    out, header = {}, False
    for ln in text.splitlines():
        if ln.startswith("NAME"):
            header = True
            continue
        parts = ln.split(None, 3)
        if header and ln.strip():
            if len(parts) < 3:
                raise Refuse(f"agy mcp list: нераспознанная строка {ln.strip()[:60]!r}")
            out[parts[0]] = parts[3].strip() if len(parts) == 4 else ""
    if not header and not re.search(r"no mcp servers configured", text, re.I):
        raise Refuse("agy mcp list: нераспознанный формат (нет таблицы и нет «No MCP servers configured»)")
    return out


def list_opencode(home, isolated=False):
    text = run(["opencode2", "mcp", "list"], home, isolated=isolated).stdout
    if not text.strip():
        raise Refuse("opencode2 mcp list: пустой вывод (ожидали список или «No MCP servers configured»)")
    out = {}
    for ln in text.splitlines():
        m = re.match(r"^\S\s+(\S+)\s+\S+", ln)  # "✓ gbrain  connected"
        if m:
            out[m.group(1)] = None
        elif ln.strip() and not re.search(r"no mcp servers configured", ln, re.I):
            raise Refuse(f"opencode2 mcp list: нераспознанная строка {ln.strip()[:60]!r}")
    return out


LISTERS = {"codex": list_codex, "pi": list_pi, "agy": list_agy, "opencode": list_opencode}


def compare(have, spec):
    """'ok' | 'differs' | 'unverified'."""
    w = want(spec)
    if have is None:
        return "unverified"
    if isinstance(have, list):
        return "ok" if have == w else "differs"
    if any(re.search(r"\s", t) for t in w):
        return "unverified"  # строка теряет границы аргументов
    return "ok" if have.strip() == " ".join(w) else "differs"


def add_argv(client, name, spec):
    tail = ["--", *want(spec)]
    return {"codex": ["codex", "mcp", "add", name] + tail,
            "pi": ["pi", "mcp", "add", name] + tail,
            "agy": ["agy", "mcp", "add", name] + tail,
            "opencode": ["opencode2", "mcp", "add", "--global", name] + tail}[client]


def rollback_hint(client, name):
    if client == "opencode":
        return f"откат opencode2: команды remove нет; удали запись {name} в ~/.config/opencode/opencode.json"
    return f"откат {client}: {EXE[client]} mcp remove {name}"


# ---------- cursor: ~/.cursor/mcp.json ----------
def cursor_path(home):
    return home / ".cursor/mcp.json"


def plan_cursor(home, servers):
    path = cursor_path(home)
    if not path.parent.is_dir():
        return {"client": "cursor", "skip": "нет ~/.cursor", "status": {}}
    if os.path.islink(path) and not os.path.exists(path):
        raise Refuse("cursor: ~/.cursor/mcp.json — висячий симлинк, починить вручную")
    raw = path.read_bytes() if path.exists() else None
    try:
        data = json.loads(raw) if raw and raw.strip() else {}
    except ValueError as e:
        raise Refuse(f"cursor: ~/.cursor/mcp.json — битый JSON: {e}")
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
        raise Refuse("cursor: mcpServers не объект")
    block = data.get("mcpServers", {})
    status = {}
    for name, spec in servers.items():
        cur = block.get(name)
        if cur is None:
            status[name] = ("add", None)
        elif not isinstance(cur, dict):
            raise Refuse(f"cursor: mcpServers.{name} не объект")
        else:
            have = [cur.get("command"), *cur.get("args", [])]
            status[name] = ("ok", None) if have == want(spec) else ("differs", have)
    return {"client": "cursor", "status": status, "raw": raw, "data": data, "path": path}


def apply_cursor(p, servers):
    """Слияние по СВЕЖЕМУ содержимому файла: снимок из плана не используется, добавляются только
    сервера, которых сейчас нет; всё остальное, что успели записать другие, сохраняется."""
    real = Path(os.path.realpath(p["path"]))  # симлинк остаётся симлинком: пишем в его цель
    raw = real.read_bytes() if real.exists() else None
    try:
        data = json.loads(raw) if raw and raw.strip() else {}
    except ValueError as e:
        raise Refuse(f"cursor: ~/.cursor/mcp.json — битый JSON: {e}")
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
        raise Refuse("cursor: mcpServers не объект")
    block = data.setdefault("mcpServers", {})
    todo = [n for n, (st, _) in p["status"].items() if st == "add" and n not in block]
    late = [n for n, (st, _) in p["status"].items() if st == "add" and n in block]  # появились после плана
    for n in late:
        cur = block[n]
        have = [cur.get("command"), *cur.get("args", [])] if isinstance(cur, dict) else cur
        if have != want(servers[n]):
            print(f"РАСХОЖДЕНИЕ cursor {n}: есть {have}, ждём {want(servers[n])}")
            p["diff"] = True
    if not todo:
        return "cursor: все нужные серверы уже есть"
    mode = (real.stat().st_mode & 0o777) if raw is not None else 0o600
    bak = None
    if raw is not None:
        bak = real.with_name(f"{real.name}.bak-{time.strftime('%Y%m%dT%H%M%S')}")
        fd = os.open(bak, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)  # права как у исходника
        with os.fdopen(fd, "wb") as bf:
            bf.write(raw)
        os.chmod(bak, mode)  # umask мог урезать права
    for name in todo:
        block[name] = {"command": servers[name]["command"], "args": list(servers[name].get("args", []))}
    fd, tmp = tempfile.mkstemp(prefix=real.name + ".", dir=real.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        os.chmod(tmp, mode)
        os.replace(tmp, real)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return f"откат cursor: cp {bak} {real}" if bak else f"откат cursor: rm {real} (файла до установки не было)"


# ---------- план и применение ----------
def classify(client, servers, home, isolated=False):
    have = LISTERS[client](home, isolated=isolated)
    return {n: ("add", None) if n not in have else (compare(have[n], s), have[n]) for n, s in servers.items()}


def make_plan(home, servers, clients, isolated=False):
    plan = []
    for client in CLIENTS:
        if client not in clients:
            continue
        if client == "cursor":
            plan.append(plan_cursor(home, servers))
        elif not shutil.which(EXE[client]):
            plan.append({"client": client, "skip": f"{EXE[client]} нет в PATH", "status": {}})
        else:
            plan.append({"client": client, "status": classify(client, servers, home, isolated=isolated)})
    return plan


def show(plan, servers):
    """Печать плана; -> (есть что добавлять, есть расхождение)."""
    adds = diff = False
    for p in plan:
        if p.get("skip"):
            print(f"SKIP    {p['client']:9} {p['skip']}")
            continue
        parts = []
        for name, (st, have) in p["status"].items():
            if st == "add":
                adds = True
                parts.append(f"add {name}")
            elif st == "differs":
                diff = True
                print(f"РАСХОЖДЕНИЕ {p['client']} {name}: есть {have}, ждём {want(servers[name])}")
            elif st == "unverified":
                parts.append(f"{name}: есть, команда не проверена")
        print(f"{'UPDATE' if any(s[0] == 'add' for s in p['status'].values()) else 'OK':7} {p['client']:9} {', '.join(parts)}")
    return adds, diff


def apply(plan, servers, home, isolated=False):
    for p in plan:
        client = p["client"]
        todo = [n for n, (st, _) in p["status"].items() if st == "add"]
        if p.get("skip") or not todo:
            continue
        if client == "cursor":
            print(apply_cursor(p, servers))
            continue
        for name in todo:
            run(add_argv(client, name, servers[name]), home, isolated=isolated)
            print(rollback_hint(client, name))


def main(argv=None) -> int:
    root = Path(__file__).resolve().parents[1]
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--home", type=Path)
    ap.add_argument("--template", type=Path, default=root / "templates/mcp-base.json")
    ap.add_argument("--clients", default=",".join(CLIENTS))
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    isolated = a.home is not None
    a.home = (a.home or Path.home()).expanduser().resolve()
    try:
        clients = set(a.clients.split(","))
        if clients - set(CLIENTS):
            print(f"неизвестные клиенты: {sorted(clients - set(CLIENTS))}", file=sys.stderr)
            return 2
        servers = load_template(a.template, a.home)
        plan = make_plan(a.home, servers, clients, isolated=isolated)  # любой отказ здесь — до первого изменения
        adds, diff = show(plan, servers)
        if a.apply and adds:
            apply(plan, servers, a.home, isolated=isolated)
        return 1 if (diff or any(p.get("diff") for p in plan)) else 0
    except Refuse as e:
        print(f"отказ: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
